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
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Responses;

#pragma warning disable OPENAI001, MEAI001, MAAI001, SCME0001

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Tests for hosted-agent session and delegated user identity sticky behavior.
/// </summary>
public sealed class FoundryHostedRequestTests
{
    [Fact]
    public void WithFoundryHostedAgentSessionId_WritesOptionsCarrier()
    {
        var options = new ChatOptions();
        options.WithFoundryHostedAgentSessionId("sess-1");
        Assert.Equal("sess-1", options.GetFoundryHostedAgentSessionId());
    }

    [Fact]
    public async Task CreateFoundryHostedAgentSessionAsync_PinsHostedConversationAndUserIdentityAsync()
    {
        FoundryAgent agent = CreateFoundryAgent();
        ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync(
            hostedSessionId: "sess-1",
            conversationId: "conv-1",
            userIdentity: "alice");

        Assert.Equal("sess-1", session.FoundryHostedAgentSessionId);
        Assert.Equal("conv-1", session.ConversationId);
        Assert.Equal("alice", session.FoundryHostedAgentUserIdentity);
        Assert.True(session.StateBag.TryGetValue<string>(FoundryAgentSessionExtensions.FoundryHostedAgentSessionIdKey, out var raw));
        Assert.Equal("sess-1", raw);
    }

    [Fact]
    public async Task CreateFoundryHostedAgentSessionAsync_WithoutBindings_LeavesAllEmptyAsync()
    {
        FoundryAgent agent = CreateFoundryAgent();
        ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync();

        Assert.Null(session.FoundryHostedAgentSessionId);
        Assert.Null(session.ConversationId);
        Assert.Null(session.FoundryHostedAgentUserIdentity);
    }

    [Fact]
    public async Task UserIdentity_RoundTripsWithSessionSerializationAsync()
    {
        FoundryAgent agent = CreateFoundryAgent();
        ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync(
            hostedSessionId: "sess-1",
            conversationId: "conv-1",
            userIdentity: "alice");

        JsonElement serialized = await agent.SerializeSessionAsync(session);
        ChatClientAgentSession restored = Assert.IsType<ChatClientAgentSession>(
            await agent.DeserializeSessionAsync(serialized));

        Assert.Equal("sess-1", restored.FoundryHostedAgentSessionId);
        Assert.Equal("conv-1", restored.ConversationId);
        Assert.Equal("alice", restored.FoundryHostedAgentUserIdentity);

        string? seenIdentity = null;
        var requestAgent = new FoundryHostedRequestAgent(
            new ProbeAgent(onRun: _ => seenIdentity = UserIdentityScope.Current));
        await requestAgent.RunAsync("hi", restored);

        Assert.Equal("alice", seenIdentity);
    }

    [Fact]
    public async Task CreateFoundryHostedAgentSessionAsync_WhitespaceHostedId_ThrowsAsync()
    {
        FoundryAgent agent = CreateFoundryAgent();

        await Assert.ThrowsAsync<ArgumentException>(
            () => agent.CreateFoundryHostedAgentSessionAsync(hostedSessionId: "   "));
    }

    [Fact]
    public async Task CreateFoundryHostedAgentSessionAsync_WhitespaceUserIdentity_ThrowsAsync()
    {
        FoundryAgent agent = CreateFoundryAgent();

        await Assert.ThrowsAsync<ArgumentException>(
            () => agent.CreateFoundryHostedAgentSessionAsync(userIdentity: "   "));
    }

    [Theory]
    [InlineData("\0")]
    [InlineData("\r")]
    [InlineData("\n")]
    public async Task CreateFoundryHostedAgentSessionAsync_ProhibitedUserIdentityCharacter_ThrowsAsync(string prohibitedCharacter)
    {
        // Arrange
        FoundryAgent agent = CreateFoundryAgent();

        // Act
        ArgumentException exception = await Assert.ThrowsAsync<ArgumentException>(
            () => agent.CreateFoundryHostedAgentSessionAsync(userIdentity: $"before{prohibitedCharacter}after"));

        // Assert
        Assert.Equal("userIdentity", exception.ParamName);
    }

    [Theory]
    [InlineData("\0")]
    [InlineData("\r")]
    [InlineData("\n")]
    [InlineData("before\0after")]
    [InlineData("before\rafter")]
    [InlineData("before\nafter")]
    [InlineData(" \r ")]
    [InlineData(" \n ")]
    public void UserIdentityPolicy_Process_ProhibitedUserIdentityCharacter_Throws(string invalidIdentity)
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
        PipelineMessage message = CreatePipelineMessage(pipeline);
        UserIdentityScope.Current = invalidIdentity;

        try
        {
            // Act
            ArgumentException exception = Assert.Throws<ArgumentException>(
                () => UserIdentityPolicy.Instance.Process(
                    message,
                    [UserIdentityPolicy.Instance, TerminalPolicy.Instance],
                    0));

            // Assert
            Assert.Equal("userIdentity", exception.ParamName);
        }
        finally
        {
            UserIdentityScope.Current = null;
        }
    }

    [Theory]
    [InlineData("\0")]
    [InlineData("\r")]
    [InlineData("\n")]
    [InlineData("before\0after")]
    [InlineData("before\rafter")]
    [InlineData("before\nafter")]
    [InlineData(" \r ")]
    [InlineData(" \n ")]
    public async Task UserIdentityPolicy_ProcessAsync_ProhibitedUserIdentityCharacter_ThrowsAsync(string invalidIdentity)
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
        PipelineMessage message = CreatePipelineMessage(pipeline);
        UserIdentityScope.Current = invalidIdentity;

        try
        {
            // Act
            ArgumentException exception = await Assert.ThrowsAsync<ArgumentException>(
                async () => await UserIdentityPolicy.Instance.ProcessAsync(
                    message,
                    [UserIdentityPolicy.Instance, TerminalPolicy.Instance],
                    0));

            // Assert
            Assert.Equal("userIdentity", exception.ParamName);
        }
        finally
        {
            UserIdentityScope.Current = null;
        }
    }

    [Theory]
    [InlineData("\0")]
    [InlineData("\r")]
    [InlineData("\n")]
    [InlineData("before\0after")]
    [InlineData("before\rafter")]
    [InlineData("before\nafter")]
    [InlineData(" \r ")]
    [InlineData(" \n ")]
    public async Task RunAsync_RestoredProhibitedUserIdentity_DoesNotReachTransportAsync(string invalidIdentity)
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, AgentSession session, HttpClient http) = await CreateEndToEndAgentAsync(handler);
        using (http)
        {
            SetRawUserIdentity(session, invalidIdentity);

            // Act
            ArgumentException exception = await Assert.ThrowsAsync<ArgumentException>(
                () => agent.RunAsync("hi", session));

            // Assert
            Assert.Equal("userIdentity", exception.ParamName);
            Assert.Empty(handler.Requests);
        }
    }

    [Theory]
    [InlineData("\0")]
    [InlineData("\r")]
    [InlineData("\n")]
    [InlineData("before\0after")]
    [InlineData("before\rafter")]
    [InlineData("before\nafter")]
    [InlineData(" \r ")]
    [InlineData(" \n ")]
    public async Task RunStreamingAsync_RestoredProhibitedUserIdentity_DoesNotReachTransportAsync(string invalidIdentity)
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, AgentSession session, HttpClient http) = await CreateEndToEndAgentAsync(handler);
        using (http)
        {
            SetRawUserIdentity(session, invalidIdentity);

            // Act
            ArgumentException exception = await Assert.ThrowsAsync<ArgumentException>(
                async () =>
                {
                    await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
                    {
                        // Drain the stream so transport validation executes.
                    }
                });

            // Assert
            Assert.Equal("userIdentity", exception.ParamName);
            Assert.Empty(handler.Requests);
        }
    }

    [Fact]
    public async Task Conflict_SessionAndOptionsHostedIdsDiffer_ThrowsAsync()
    {
        var inner = new ProbeAgent();
        var agent = new FoundryHostedRequestAgent(inner);
        var session = new TestSession();
        session.FoundryHostedAgentSessionId = "sess-A";
        var runOptions = new ChatClientAgentRunOptions(
            new ChatOptions().WithFoundryHostedAgentSessionId("sess-B"));

        InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(
            () => agent.RunAsync("hi", session, runOptions));
        Assert.Contains("hosted-agent session id", ex.Message, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task SameHostedId_OnSessionAndOptions_DoesNotThrowAsync()
    {
        var inner = new ProbeAgent();
        var agent = new FoundryHostedRequestAgent(inner);
        var session = new TestSession();
        session.FoundryHostedAgentSessionId = "sess-A";
        var runOptions = new ChatClientAgentRunOptions(
            new ChatOptions().WithFoundryHostedAgentSessionId("sess-A"));

        await agent.RunAsync("hi", session, runOptions);
        Assert.Equal(1, inner.RunCount);
    }

    [Fact]
    public async Task Sticky_SessionHostedId_IsInjectedIntoCreateResponseOptionsAsync()
    {
        CreateResponseOptions? seen = null;
        var inner = new ProbeAgent(onRun: options =>
        {
            if (options is ChatClientAgentRunOptions { ChatOptions.RawRepresentationFactory: { } factory })
            {
                seen = factory(null!) as CreateResponseOptions;
            }
        });
        var agent = new FoundryHostedRequestAgent(inner);
        var session = new TestSession();
        session.FoundryHostedAgentSessionId = "sess-sticky";

        await agent.RunAsync("hi", session);

        Assert.NotNull(seen);
        Assert.True(seen!.Patch.Contains("$.agent_session_id"u8));
    }

    [Fact]
    public async Task OptionsHostedId_WhenSessionEmpty_IsInjectedAndStickyAfterRunAsync()
    {
        var inner = new ProbeAgent();
        var agent = new FoundryHostedRequestAgent(inner);
        var session = new TestSession();
        var runOptions = new ChatClientAgentRunOptions(
            new ChatOptions().WithFoundryHostedAgentSessionId("sess-options"));

        await agent.RunAsync("hi", session, runOptions);
        Assert.Equal("sess-options", session.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task UserIdentity_SessionValueIsUsedAcrossRunsAsync()
    {
        var seen = new List<string?>();
        var inner = new ProbeAgent(onRun: _ => seen.Add(UserIdentityScope.Current));
        var agent = new FoundryHostedRequestAgent(inner);
        var session = new TestSession();
        session.FoundryHostedAgentSessionId = "sess-shared";
        session.FoundryHostedAgentUserIdentity = "alice";

        await agent.RunAsync("hi", session);
        await agent.RunAsync("hi", session);

        Assert.Equal(["alice", "alice"], seen);
        Assert.Equal("sess-shared", session.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task UserIdentity_OmittedAfterParent_ClearsAsyncLocalScopeAsync()
    {
        var seen = new List<string?>();
        var inner = new ProbeAgent(onRun: _ => seen.Add(UserIdentityScope.Current));
        var agent = new FoundryHostedRequestAgent(inner);
        var sessionWithIdentity = new TestSession();
        sessionWithIdentity.FoundryHostedAgentUserIdentity = "alice";
        var sessionWithoutIdentity = new TestSession();

        await agent.RunAsync("hi", sessionWithIdentity);
        await agent.RunAsync("hi", sessionWithoutIdentity);

        Assert.Equal(["alice", null], seen);
    }

    [Fact]
    public async Task PlainAgentRunOptions_PreservesBasePropertiesAsync()
    {
        AgentRunOptions? seen = null;
        var inner = new ProbeAgent(onRun: o => seen = o);
        var agent = new FoundryHostedRequestAgent(inner);
#pragma warning disable MEAI001
        var plain = new AgentRunOptions
        {
            AllowBackgroundResponses = true,
            ResponseFormat = ChatResponseFormat.Text,
        };
#pragma warning restore MEAI001

        await agent.RunAsync("hi", new TestSession(), plain);

        var cro = Assert.IsType<ChatClientAgentRunOptions>(seen);
        Assert.True(cro.AllowBackgroundResponses);
        Assert.Same(ChatResponseFormat.Text, cro.ResponseFormat);
    }

    [Fact]
    public async Task ReusedRunOptions_DoesNotStackRawRepresentationFactoriesAsync()
    {
        CreateResponseOptions? first = null;
        CreateResponseOptions? second = null;
        int run = 0;
        var inner = new ProbeAgent(onRun: options =>
        {
            if (options is not ChatClientAgentRunOptions { ChatOptions.RawRepresentationFactory: { } factory })
            {
                return;
            }

            var created = factory(null!) as CreateResponseOptions;
            if (run++ == 0)
            {
                first = created;
            }
            else
            {
                second = created;
            }
        });
        var agent = new FoundryHostedRequestAgent(inner);
        var session = new TestSession();
        session.FoundryHostedAgentSessionId = "sess-shared";
        var reused = new ChatClientAgentRunOptions(new ChatOptions());

        await agent.RunAsync("hi", session, reused);
        await agent.RunAsync("hi", session, reused);

        Assert.NotNull(first);
        Assert.NotNull(second);
        Assert.NotSame(first, second);
        Assert.Null(reused.ChatOptions!.RawRepresentationFactory);
    }

    [Fact]
    public async Task EndToEnd_UserIdentity_AndHostedSessionId_ReachWireAsync()
    {
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                ["x-agent-session-id"] = "sess-from-platform",
            });
#pragma warning disable CA5399
        using var http = new HttpClient(handler);
#pragma warning restore CA5399
        var openAIOptions = new OpenAIClientOptions { Transport = new HttpClientPipelineTransport(http) };
        var openAIClient = new OpenAIClient(new ApiKeyCredential("fake"), openAIOptions);
        IChatClient chatClient = openAIClient.GetResponsesClient().AsIChatClient();

#pragma warning disable MEAI001
        var policies = chatClient.GetService<OpenAIRequestPolicies>();
        Assert.NotNull(policies);
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies!, ClientHeadersPolicy.Instance);
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies!, UserIdentityPolicy.Instance);
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies!, HostedSessionIdCapturePolicy.Instance);
#pragma warning restore MEAI001

        var chatAgent = new ChatClientAgent(chatClient);
        AIAgent agent = new FoundryHostedRequestAgent(new ClientHeadersAgent(chatAgent));
        AgentSession session = await chatAgent.CreateSessionAsync();
        session.FoundryHostedAgentSessionId = "sess-pinned";
        session.FoundryHostedAgentUserIdentity = "alice";

        var runOptions = new ChatClientAgentRunOptions(
            new ChatOptions().WithClientHeader("x-client-end-user-id", "alice-app"));

        // Response returns a different hosted session id than the pin → unexpected switch.
        InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(
            () => agent.RunAsync("hi", session, runOptions));
        Assert.Contains("Unexpected Foundry hosted session switch", ex.Message, StringComparison.Ordinal);

        Assert.True(handler.Requests.Count > 0);
        var req = handler.Requests[0];
        Assert.Equal("alice", req.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
        Assert.Equal("alice-app", req.Headers["x-client-end-user-id"]);
        Assert.Contains("\"agent_session_id\":\"sess-pinned\"", req.Body, StringComparison.Ordinal);
        // Sticky pin must not be overwritten by the conflicting response id.
        Assert.Equal("sess-pinned", session.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task EndToEnd_PinnedHostedSessionId_MatchingResponseKeepsStickyAsync()
    {
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                ["x-agent-session-id"] = "sess-pinned",
            });
#pragma warning disable CA5399
        using var http = new HttpClient(handler);
#pragma warning restore CA5399
        var openAIClient = new OpenAIClient(
            new ApiKeyCredential("fake"),
            new OpenAIClientOptions { Transport = new HttpClientPipelineTransport(http) });
        IChatClient chatClient = openAIClient.GetResponsesClient().AsIChatClient();

#pragma warning disable MEAI001
        var policies = chatClient.GetService<OpenAIRequestPolicies>()!;
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies, HostedSessionIdCapturePolicy.Instance);
#pragma warning restore MEAI001

        var chatAgent = new ChatClientAgent(chatClient);
        AIAgent agent = new FoundryHostedRequestAgent(chatAgent);
        AgentSession session = await chatAgent.CreateSessionAsync();
        session.FoundryHostedAgentSessionId = "sess-pinned";

        await agent.RunAsync("hi", session);

        Assert.Equal("sess-pinned", session.FoundryHostedAgentSessionId);
        Assert.Contains("\"agent_session_id\":\"sess-pinned\"", handler.Requests[0].Body, StringComparison.Ordinal);
    }

    [Fact]
    public async Task EndToEnd_ServiceManaged_CapturesHostedSessionIdOntoSessionAsync()
    {
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                ["x-agent-session-id"] = "sess-created",
            });
#pragma warning disable CA5399
        using var http = new HttpClient(handler);
#pragma warning restore CA5399
        var openAIClient = new OpenAIClient(
            new ApiKeyCredential("fake"),
            new OpenAIClientOptions { Transport = new HttpClientPipelineTransport(http) });
        IChatClient chatClient = openAIClient.GetResponsesClient().AsIChatClient();

#pragma warning disable MEAI001
        var policies = chatClient.GetService<OpenAIRequestPolicies>()!;
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies, HostedSessionIdCapturePolicy.Instance);
#pragma warning restore MEAI001

        var chatAgent = new ChatClientAgent(chatClient);
        AIAgent agent = new FoundryHostedRequestAgent(chatAgent);
        AgentSession session = await chatAgent.CreateSessionAsync();

        await agent.RunAsync("hi", session);

        Assert.Equal("sess-created", session.FoundryHostedAgentSessionId);
        Assert.DoesNotContain("agent_session_id", handler.Requests[0].Body, StringComparison.Ordinal);
    }

    [Fact]
    public void Constructor_PreWiresFoundryHostedRequestAgent()
    {
        FoundryAgent agent = CreateFoundryAgent();
        Assert.NotNull(agent.GetService<FoundryHostedRequestAgent>());
        Assert.NotNull(agent.GetService<ClientHeadersAgent>());
    }

    [Fact]
    public async Task RunStreamingAsync_AppliesScopesForEveryUpdateAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-pinned",
            });
        ClientPipeline pipeline = CreateFoundryPolicyPipeline(handler, out HttpClient http);
        using (http)
        {
            var observedIdentities = new List<string?>();
            var observedBoxes = new List<StrongBox<string?>?>();
            var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
                yields: 3,
                onYield: async _ =>
                {
                    observedIdentities.Add(UserIdentityScope.Current);
                    observedBoxes.Add(HostedSessionIdCaptureScope.Current);
                    await SendPipelineRequestAsync(pipeline);
                }));
            var session = new TestSession
            {
                FoundryHostedAgentSessionId = "sess-pinned",
                FoundryHostedAgentUserIdentity = "alice",
            };

            // Act
            await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
            {
                // drain
            }

            // Assert
            Assert.Equal(3, handler.Requests.Count);
            Assert.All(handler.Requests, request =>
            {
                Assert.True(request.Headers.TryGetValue(FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName, out string? value));
                Assert.Equal("alice", value);
            });
            Assert.Equal(["alice", "alice", "alice"], observedIdentities);
            Assert.Equal(3, observedBoxes.Count);
            Assert.All(observedBoxes, box =>
            {
                Assert.NotNull(box);
                Assert.Same(observedBoxes[0], box);
                Assert.Equal("sess-pinned", box!.Value);
            });
            Assert.Equal("sess-pinned", session.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task RunStreamingAsync_CapturesHostedSessionIdOnSubsequentUpdateAsync()
    {
        // Arrange
        using var handler = new ScriptedRecordingHandler(
            new ScriptedResponse(MinimalResponseJson()),
            new ScriptedResponse(
                MinimalResponseJson(),
                new Dictionary<string, string> { [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-from-round-2" }));
        ClientPipeline pipeline = CreateFoundryPolicyPipeline(handler, out HttpClient http);
        using (http)
        {
            var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
                yields: 2,
                onYield: _ => SendPipelineRequestAsync(pipeline)));
            var session = new TestSession
            {
                FoundryHostedAgentUserIdentity = "alice",
            };

            // Act
            await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
            {
                // drain
            }

            // Assert
            Assert.Equal(2, handler.Requests.Count);
            Assert.All(handler.Requests, request => Assert.Equal("alice", request.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]));
            Assert.Equal("sess-from-round-2", session.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task RunStreamingAsync_RejectsHostedSessionSwitchOnSubsequentUpdateAsync()
    {
        // Arrange
        using var handler = new ScriptedRecordingHandler(
            new ScriptedResponse(
                MinimalResponseJson(),
                new Dictionary<string, string> { [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-pinned" }),
            new ScriptedResponse(
                MinimalResponseJson(),
                new Dictionary<string, string> { [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-different" }));
        ClientPipeline pipeline = CreateFoundryPolicyPipeline(handler, out HttpClient http);
        using (http)
        {
            var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
                yields: 2,
                onYield: _ => SendPipelineRequestAsync(pipeline)));
            var session = new TestSession
            {
                FoundryHostedAgentSessionId = "sess-pinned",
                FoundryHostedAgentUserIdentity = "alice",
            };

            // Act
            InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
            {
                await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
                {
                    // drain
                }
            });

            // Assert
            Assert.Contains("Unexpected Foundry hosted session switch", exception.Message, StringComparison.Ordinal);
            Assert.Equal("sess-pinned", session.FoundryHostedAgentSessionId);
        }
    }

    [Theory]
    [InlineData(null)]
    [InlineData("bob")]
    public async Task RunStreamingAsync_NestedInsideOuterRun_IsolatesIdentityAndHostedSessionScopeAsync(string? innerIdentity)
    {
        // Arrange
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-inner",
            });
        ClientPipeline pipeline = CreateFoundryPolicyPipeline(handler, out HttpClient http);
        using (http)
        {
            var innerObservedIdentities = new List<string?>();
            var innerAgent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
                yields: 2,
                onYield: async _ =>
                {
                    innerObservedIdentities.Add(UserIdentityScope.Current);
                    await SendPipelineRequestAsync(pipeline);
                }));
            var innerSession = new TestSession();
            if (innerIdentity is not null)
            {
                innerSession.FoundryHostedAgentUserIdentity = innerIdentity;
            }

            string? outerIdentityAfterInner = null;
            StrongBox<string?>? outerBoxBeforeInner = null;
            StrongBox<string?>? outerBoxAfterInner = null;
            var outerAgent = new FoundryHostedRequestAgent(new AsyncProbeAgent(async () =>
            {
                outerBoxBeforeInner = HostedSessionIdCaptureScope.Current;
                await foreach (AgentResponseUpdate _ in innerAgent.RunStreamingAsync("nested", innerSession))
                {
                    // drain
                }

                outerIdentityAfterInner = UserIdentityScope.Current;
                outerBoxAfterInner = HostedSessionIdCaptureScope.Current;
            }));
            var outerSession = new TestSession
            {
                FoundryHostedAgentUserIdentity = "alice",
            };

            // Act
            await outerAgent.RunAsync("outer", outerSession);

            // Assert
            Assert.Equal(2, handler.Requests.Count);
            Assert.Equal([innerIdentity, innerIdentity], innerObservedIdentities);
            if (innerIdentity is null)
            {
                Assert.All(handler.Requests, request =>
                    Assert.False(request.Headers.ContainsKey(FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName)));
            }
            else
            {
                Assert.All(handler.Requests, request =>
                    Assert.Equal(innerIdentity, request.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]));
            }

            Assert.Equal("sess-inner", innerSession.FoundryHostedAgentSessionId);
            Assert.Equal("alice", outerIdentityAfterInner);
            Assert.NotNull(outerBoxBeforeInner);
            Assert.Same(outerBoxBeforeInner, outerBoxAfterInner);
            Assert.Null(outerBoxAfterInner!.Value);
            Assert.Null(outerSession.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task RunStreamingAsync_NestedInsideOuterPinnedStream_DoesNotConflictWithOuterSessionPinAsync()
    {
        // Arrange
        using var innerHandler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-inner",
            });
        using var outerHandler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-outer",
            });
        ClientPipeline innerPipeline = CreateFoundryPolicyPipeline(innerHandler, out HttpClient innerHttp);
        ClientPipeline outerPipeline = CreateFoundryPolicyPipeline(outerHandler, out HttpClient outerHttp);
        using (innerHttp)
        using (outerHttp)
        {
            var innerAgent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
                yields: 2,
                onYield: _ => SendPipelineRequestAsync(innerPipeline)));
            var innerSession = new TestSession
            {
                FoundryHostedAgentSessionId = "sess-inner",
                FoundryHostedAgentUserIdentity = "bob",
            };

            var outerAgent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
                yields: 2,
                onYield: async _ =>
                {
                    await foreach (AgentResponseUpdate update in innerAgent.RunStreamingAsync("nested", innerSession))
                    {
                        Assert.NotNull(update);
                    }

                    await SendPipelineRequestAsync(outerPipeline);
                }));
            var outerSession = new TestSession
            {
                FoundryHostedAgentSessionId = "sess-outer",
                FoundryHostedAgentUserIdentity = "alice",
            };

            // Act
            await foreach (AgentResponseUpdate _ in outerAgent.RunStreamingAsync("outer", outerSession))
            {
                // drain
            }

            // Assert
            Assert.Equal(4, innerHandler.Requests.Count);
            Assert.All(innerHandler.Requests, request => Assert.Equal("bob", request.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]));
            Assert.Equal(2, outerHandler.Requests.Count);
            Assert.All(outerHandler.Requests, request => Assert.Equal("alice", request.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]));
            Assert.Equal("sess-inner", innerSession.FoundryHostedAgentSessionId);
            Assert.Equal("sess-outer", outerSession.FoundryHostedAgentSessionId);
        }
    }

    [Theory]
    [InlineData(null, false)]
    [InlineData(null, true)]
    [InlineData("bob", false)]
    [InlineData("bob", true)]
    public async Task RunStreamingAsync_EarlyDisposal_UsesRunScopesAndRestoresCallerScopesAsync(string? innerIdentity, bool asyncDisposal)
    {
        // Arrange
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-disposal",
            });
        ClientPipeline pipeline = CreateFoundryPolicyPipeline(handler, out HttpClient http);
        using (http)
        {
            string? previousIdentity = UserIdentityScope.Current;
            StrongBox<string?>? previousBox = HostedSessionIdCaptureScope.Current;
            var callerBox = new StrongBox<string?>("sess-caller");
            bool disposed = false;
            string? observedIdentityAtDisposal = "uninitialized";
            StrongBox<string?>? observedBoxAtDisposal = null;

            var innerAgent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
                yields: 2,
                onYield: _ => Task.CompletedTask,
                onDispose: asyncDisposal
                    ? async () =>
                    {
                        await Task.Yield();
                        observedIdentityAtDisposal = UserIdentityScope.Current;
                        observedBoxAtDisposal = HostedSessionIdCaptureScope.Current;
                        await SendPipelineRequestAsync(pipeline);
                        disposed = true;
                    }
            : () =>
            {
                observedIdentityAtDisposal = UserIdentityScope.Current;
                observedBoxAtDisposal = HostedSessionIdCaptureScope.Current;
                using PipelineMessage message = CreatePipelineMessage(pipeline);
                pipeline.Send(message);
                disposed = true;
                return Task.CompletedTask;
            }));
            var innerSession = new TestSession();
            if (innerIdentity is not null)
            {
                innerSession.FoundryHostedAgentUserIdentity = innerIdentity;
            }

            UserIdentityScope.Current = "alice";
            HostedSessionIdCaptureScope.Current = callerBox;
            try
            {
                // Act
                await foreach (AgentResponseUpdate _ in innerAgent.RunStreamingAsync("hi", innerSession))
                {
                    break;
                }

                // Assert
                Assert.True(disposed);
                Assert.Equal(innerIdentity, observedIdentityAtDisposal);
                Assert.NotNull(observedBoxAtDisposal);
                Assert.NotSame(callerBox, observedBoxAtDisposal);
                Assert.Single(handler.Requests);
                if (innerIdentity is null)
                {
                    Assert.False(handler.Requests[0].Headers.ContainsKey(FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName));
                }
                else
                {
                    Assert.Equal(innerIdentity, handler.Requests[0].Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
                }

                Assert.Equal("sess-disposal", innerSession.FoundryHostedAgentSessionId);
                Assert.Equal("sess-caller", callerBox.Value);
                Assert.Equal("alice", UserIdentityScope.Current);
                Assert.Same(callerBox, HostedSessionIdCaptureScope.Current);
            }
            finally
            {
                UserIdentityScope.Current = previousIdentity;
                HostedSessionIdCaptureScope.Current = previousBox;
            }
        }
    }

    [Fact]
    public async Task RunStreamingAsync_InterleavedEnumerators_IsolateScopesAcrossAdvancesAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        ClientPipeline pipeline = CreateFoundryPolicyPipeline(handler, out HttpClient http);
        using (http)
        {
            var observedSessionIds = new List<string?>();
            var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
                yields: 2,
                onYield: async _ =>
                {
                    observedSessionIds.Add(HostedSessionIdCaptureScope.Current?.Value);
                    await SendPipelineRequestAsync(pipeline);
                }));
            var aliceSession = new TestSession
            {
                FoundryHostedAgentSessionId = "sess-alice",
                FoundryHostedAgentUserIdentity = "alice",
            };
            var bobSession = new TestSession
            {
                FoundryHostedAgentSessionId = "sess-bob",
                FoundryHostedAgentUserIdentity = "bob",
            };

            // Act
            await using IAsyncEnumerator<AgentResponseUpdate> aliceEnumerator = agent.RunStreamingAsync("hi", aliceSession).GetAsyncEnumerator();
            await using IAsyncEnumerator<AgentResponseUpdate> bobEnumerator = agent.RunStreamingAsync("hi", bobSession).GetAsyncEnumerator();

            Assert.True(await aliceEnumerator.MoveNextAsync());
            Assert.True(await bobEnumerator.MoveNextAsync());
            Assert.True(await aliceEnumerator.MoveNextAsync());
            Assert.True(await bobEnumerator.MoveNextAsync());
            Assert.False(await aliceEnumerator.MoveNextAsync());
            Assert.False(await bobEnumerator.MoveNextAsync());

            // Assert
            Assert.Equal(4, handler.Requests.Count);
            Assert.Equal(
                ["alice", "bob", "alice", "bob"],
                handler.Requests.ConvertAll(r => r.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]));
            Assert.Equal(["sess-alice", "sess-bob", "sess-alice", "sess-bob"], observedSessionIds);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunStreamingAsync_RestoresCallerScopesAndPersistsCapturedSessionAfterFailureAsync(bool cancellation)
    {
        // Arrange
        using var cancellationSource = new CancellationTokenSource();
        CancellationToken observedToken = default;
        var failure = new InvalidOperationException("Test failure.");
        var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 2,
            onYield: async (index, ct) =>
            {
                observedToken = ct;
                if (index == 0)
                {
                    HostedSessionIdCaptureScope.Current!.Value = "sess-before-failure";
                    return;
                }

                if (cancellation)
                {
                    await Task.Delay(Timeout.InfiniteTimeSpan, ct).ConfigureAwait(false);
                }

                throw failure;
            }));
        var session = new TestSession
        {
            FoundryHostedAgentUserIdentity = "bob",
        };
        string? previousIdentity = UserIdentityScope.Current;
        StrongBox<string?>? previousBox = HostedSessionIdCaptureScope.Current;
        var callerBox = new StrongBox<string?>("sess-caller");
        UserIdentityScope.Current = "caller-id";
        HostedSessionIdCaptureScope.Current = callerBox;

        try
        {
            // Act
            Exception? exception = await Record.ExceptionAsync(async () =>
            {
                int received = 0;
                await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session, cancellationToken: cancellationSource.Token))
                {
                    if (cancellation && received++ == 0)
                    {
                        cancellationSource.Cancel();
                    }
                }
            });

            // Assert
            if (cancellation)
            {
                OperationCanceledException canceled = Assert.IsAssignableFrom<OperationCanceledException>(exception);
                Assert.Equal(cancellationSource.Token, canceled.CancellationToken);
                Assert.True(observedToken.IsCancellationRequested);
            }
            else
            {
                Assert.Same(failure, exception);
            }

            Assert.Equal("sess-before-failure", session.FoundryHostedAgentSessionId);
            Assert.Equal("caller-id", UserIdentityScope.Current);
            Assert.Same(callerBox, HostedSessionIdCaptureScope.Current);
        }
        finally
        {
            UserIdentityScope.Current = previousIdentity;
            HostedSessionIdCaptureScope.Current = previousBox;
        }
    }

    [Fact]
    public async Task RunStreamingAsync_InnerDisposalThrows_PersistsCapturedSessionAndRestoresCallerScopesAsync()
    {
        // Arrange
        var disposalFailure = new InvalidOperationException("Disposal failed.");
        var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 2,
            onYield: _ =>
            {
                HostedSessionIdCaptureScope.Current!.Value = "sess-before-dispose-failure";
                return Task.CompletedTask;
            },
            onDispose: () => throw disposalFailure));
        var session = new TestSession
        {
            FoundryHostedAgentUserIdentity = "bob",
        };
        string? previousIdentity = UserIdentityScope.Current;
        StrongBox<string?>? previousBox = HostedSessionIdCaptureScope.Current;
        var callerBox = new StrongBox<string?>("sess-caller");
        UserIdentityScope.Current = "alice";
        HostedSessionIdCaptureScope.Current = callerBox;

        try
        {
            // Act
            InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
            {
                await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
                {
                    break;
                }
            });

            // Assert
            Assert.Same(disposalFailure, exception);
            Assert.Equal("sess-before-dispose-failure", session.FoundryHostedAgentSessionId);
            Assert.Equal("alice", UserIdentityScope.Current);
            Assert.Same(callerBox, HostedSessionIdCaptureScope.Current);
        }
        finally
        {
            UserIdentityScope.Current = previousIdentity;
            HostedSessionIdCaptureScope.Current = previousBox;
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunStreamingAsync_ConsumerLoopBodyDoesNotObserveInnerScopesAsync(bool synchronousYield)
    {
        // Arrange
        var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 3,
            onYield: _ => Task.CompletedTask,
            yieldSynchronously: synchronousYield));
        var session = new TestSession
        {
            FoundryHostedAgentSessionId = "sess-inner",
            FoundryHostedAgentUserIdentity = "bob",
        };
        string? previousIdentity = UserIdentityScope.Current;
        StrongBox<string?>? previousBox = HostedSessionIdCaptureScope.Current;
        var callerBox = new StrongBox<string?>("sess-caller");
        UserIdentityScope.Current = "alice";
        HostedSessionIdCaptureScope.Current = callerBox;

        try
        {
            var consumerIdentities = new List<string?>();
            var consumerBoxes = new List<StrongBox<string?>?>();

            // Act
            await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
            {
                consumerIdentities.Add(UserIdentityScope.Current);
                consumerBoxes.Add(HostedSessionIdCaptureScope.Current);
            }

            // Assert
            Assert.Equal(["alice", "alice", "alice"], consumerIdentities);
            Assert.Equal(3, consumerBoxes.Count);
            Assert.All(consumerBoxes, box => Assert.Same(callerBox, box));
            Assert.Equal("alice", UserIdentityScope.Current);
            Assert.Same(callerBox, HostedSessionIdCaptureScope.Current);
        }
        finally
        {
            UserIdentityScope.Current = previousIdentity;
            HostedSessionIdCaptureScope.Current = previousBox;
        }
    }

    [Fact]
    public async Task RunStreamingAsync_ConflictingHostedIds_ThrowsAndLeavesCallerScopesUntouchedAsync()
    {
        // Arrange
        var inner = new ProbeAgent();
        var agent = new FoundryHostedRequestAgent(inner);
        var session = new TestSession
        {
            FoundryHostedAgentSessionId = "sess-A",
            FoundryHostedAgentUserIdentity = "bob",
        };
        var runOptions = new ChatClientAgentRunOptions(
            new ChatOptions().WithFoundryHostedAgentSessionId("sess-B"));
        string? previousIdentity = UserIdentityScope.Current;
        StrongBox<string?>? previousBox = HostedSessionIdCaptureScope.Current;
        var callerBox = new StrongBox<string?>("sess-caller");
        UserIdentityScope.Current = "alice";
        HostedSessionIdCaptureScope.Current = callerBox;

        try
        {
            // Act
            InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
            {
                await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session, runOptions))
                {
                    // unreachable
                }
            });

            // Assert
            Assert.Contains("hosted-agent session id", ex.Message, StringComparison.OrdinalIgnoreCase);
            Assert.Equal(0, inner.RunCount);
            Assert.Equal("alice", UserIdentityScope.Current);
            Assert.Same(callerBox, HostedSessionIdCaptureScope.Current);
        }
        finally
        {
            UserIdentityScope.Current = previousIdentity;
            HostedSessionIdCaptureScope.Current = previousBox;
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task NestedCustomOptionsClone_RunsUnderInnerScopesInsteadOfOuterScopesAsync(bool streaming)
    {
        // Arrange
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-during-clone",
            });
        ClientPipeline pipeline = CreateFoundryPolicyPipeline(handler, out HttpClient http);
        using (http)
        {
            string? identityDuringClone = "uninitialized";
            StrongBox<string?>? boxDuringClone = null;
            var innerOptions = new ChatClientAgentRunOptions(new CloningHookChatOptions(() =>
            {
                identityDuringClone = UserIdentityScope.Current;
                boxDuringClone = HostedSessionIdCaptureScope.Current;
                using PipelineMessage message = CreatePipelineMessage(pipeline);
                pipeline.Send(message);
            }));
            var innerAgent = new FoundryHostedRequestAgent(new ProbeAgent());
            var innerSession = new TestSession
            {
                FoundryHostedAgentUserIdentity = "bob",
            };

            StrongBox<string?>? outerBox = null;
            var outerAgent = new FoundryHostedRequestAgent(new AsyncProbeAgent(async () =>
            {
                outerBox = HostedSessionIdCaptureScope.Current;
                if (streaming)
                {
                    await foreach (AgentResponseUpdate _ in innerAgent.RunStreamingAsync("nested", innerSession, innerOptions))
                    {
                        // drain
                    }
                }
                else
                {
                    await innerAgent.RunAsync("nested", innerSession, innerOptions);
                }
            }));
            var outerSession = new TestSession
            {
                FoundryHostedAgentUserIdentity = "alice",
            };

            // Act
            await outerAgent.RunAsync("outer", outerSession);

            // Assert
            Assert.Equal("bob", identityDuringClone);
            Assert.NotNull(boxDuringClone);
            Assert.NotNull(outerBox);
            Assert.NotSame(outerBox, boxDuringClone);
            Assert.Single(handler.Requests);
            Assert.Equal("bob", handler.Requests[0].Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
            Assert.Equal("sess-during-clone", innerSession.FoundryHostedAgentSessionId);
            Assert.Null(outerSession.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task RunStreamingAsync_OptionsCloneThrows_PersistsCapturedSessionAndRestoresCallerScopesAsync()
    {
        // Arrange
        var failure = new InvalidOperationException("Clone failed.");
        var runOptions = new ChatClientAgentRunOptions(new CloningHookChatOptions(() =>
        {
            HostedSessionIdCaptureScope.Current!.Value = "sess-from-throwing-clone";
            throw failure;
        }));
        var agent = new FoundryHostedRequestAgent(new ProbeAgent());
        var session = new TestSession
        {
            FoundryHostedAgentUserIdentity = "bob",
        };
        string? previousIdentity = UserIdentityScope.Current;
        StrongBox<string?>? previousBox = HostedSessionIdCaptureScope.Current;
        var callerBox = new StrongBox<string?>("sess-caller");
        UserIdentityScope.Current = "alice";
        HostedSessionIdCaptureScope.Current = callerBox;

        try
        {
            // Act
            InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
            {
                await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session, runOptions))
                {
                    // unreachable
                }
            });

            // Assert
            Assert.Same(failure, exception);
            Assert.Equal("sess-from-throwing-clone", session.FoundryHostedAgentSessionId);
            Assert.Equal("sess-caller", callerBox.Value);
            Assert.Equal("alice", UserIdentityScope.Current);
            Assert.Same(callerBox, HostedSessionIdCaptureScope.Current);
        }
        finally
        {
            UserIdentityScope.Current = previousIdentity;
            HostedSessionIdCaptureScope.Current = previousBox;
        }
    }

    [Fact]
    public async Task RunStreamingAsync_NestedNullIdentityStreamAndNonStreamingInsideOuterStream_IsolateScopesAsync()
    {
        // Arrange
        var observedNullStreamIdentities = new List<string?>();
        string? observedNestedNonStreamingIdentity = "uninitialized";
        var innerStreamAgent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 2,
            onYield: _ =>
            {
                observedNullStreamIdentities.Add(UserIdentityScope.Current);
                return Task.CompletedTask;
            }));
        var innerNonStreamingAgent = new FoundryHostedRequestAgent(new ProbeAgent(
            onRun: _ => observedNestedNonStreamingIdentity = UserIdentityScope.Current));

        var outerObservedAfterNested = new List<string?>();
        var outerAgent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 2,
            onYield: async _ =>
            {
                await foreach (AgentResponseUpdate update in innerStreamAgent.RunStreamingAsync("nested-stream", new TestSession()))
                {
                    Assert.NotNull(update);
                }

                await innerNonStreamingAgent.RunAsync("nested-sync", new TestSession());
                outerObservedAfterNested.Add(UserIdentityScope.Current);
            }));
        var outerSession = new TestSession
        {
            FoundryHostedAgentUserIdentity = "alice",
        };

        // Act
        await foreach (AgentResponseUpdate _ in outerAgent.RunStreamingAsync("outer", outerSession))
        {
            // drain
        }

        // Assert
        Assert.Equal([null, null, null, null], observedNullStreamIdentities);
        Assert.Null(observedNestedNonStreamingIdentity);
        Assert.Equal(["alice", "alice"], outerObservedAfterNested);
    }

    [Fact]
    public async Task RunStreamingAsync_ConcurrentRunsSharingOptions_IsolateScopesAcrossTasksAsync()
    {
        // Arrange
        var sharedOptions = new ChatClientAgentRunOptions(new ChatOptions());
        var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 3,
            onYield: async _ =>
            {
                string? id = UserIdentityScope.Current;
                await Task.Delay(5).ConfigureAwait(false);
                Assert.Equal(id, UserIdentityScope.Current);
                HostedSessionIdCaptureScope.Current!.Value = $"sess-{id}";
            }));

        async Task RunForUserAsync(string user)
        {
            var session = new TestSession { FoundryHostedAgentUserIdentity = user };
            await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session, sharedOptions))
            {
                // drain
            }

            Assert.Equal($"sess-{user}", session.FoundryHostedAgentSessionId);
        }

        // Act
        await Task.WhenAll(RunForUserAsync("alice"), RunForUserAsync("bob"), RunForUserAsync("carol"));

        // Assert
        Assert.Null(sharedOptions.ChatOptions!.RawRepresentationFactory);
    }

    [Fact]
    public async Task RunStreamingAsync_MidStreamSessionIdentityMutation_PreservesInitialSnapshotAsync()
    {
        // Arrange
        var observedIdentities = new List<string?>();
        var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 2,
            onYield: _ =>
            {
                observedIdentities.Add(UserIdentityScope.Current);
                return Task.CompletedTask;
            }));
        var session = new TestSession
        {
            FoundryHostedAgentUserIdentity = "alice",
        };

        // Act
        int count = 0;
        await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
        {
            if (count++ == 0)
            {
                SetRawUserIdentity(session, "mutated-mid-stream");
            }
        }

        // Assert
        Assert.Equal(["alice", "alice"], observedIdentities);
    }

    [Fact]
    public async Task RunStreamingAsync_FirstAdvanceSynchronousSetupFailure_UsesRunScopesAndRestoresCallerScopesAsync()
    {
        // Arrange
        var failure = new InvalidOperationException("Stream setup failed.");
        string? observedIdentityDuringSetup = null;
        StrongBox<string?>? observedBoxDuringSetup = null;
        var agent = new FoundryHostedRequestAgent(new ThrowingStreamSetupAgent(() =>
        {
            observedIdentityDuringSetup = UserIdentityScope.Current;
            observedBoxDuringSetup = HostedSessionIdCaptureScope.Current;
            if (observedBoxDuringSetup is not null)
            {
                observedBoxDuringSetup.Value = "sess-during-setup";
            }

            throw failure;
        }));
        var session = new TestSession
        {
            FoundryHostedAgentUserIdentity = "bob",
        };
        string? previousIdentity = UserIdentityScope.Current;
        StrongBox<string?>? previousBox = HostedSessionIdCaptureScope.Current;
        var callerBox = new StrongBox<string?>("sess-caller");
        UserIdentityScope.Current = "alice";
        HostedSessionIdCaptureScope.Current = callerBox;

        try
        {
            // Act
            InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
            {
                await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
                {
                    // unreachable
                }
            });

            // Assert
            Assert.Same(failure, exception);
            Assert.Equal("bob", observedIdentityDuringSetup);
            Assert.NotNull(observedBoxDuringSetup);
            Assert.NotSame(callerBox, observedBoxDuringSetup);
            Assert.Equal("sess-during-setup", session.FoundryHostedAgentSessionId);
            Assert.Equal("sess-caller", callerBox.Value);
            Assert.Equal("alice", UserIdentityScope.Current);
            Assert.Same(callerBox, HostedSessionIdCaptureScope.Current);
        }
        finally
        {
            UserIdentityScope.Current = previousIdentity;
            HostedSessionIdCaptureScope.Current = previousBox;
        }
    }

    [Fact]
    public async Task EndToEnd_RunStreamingAsync_MultiRoundFunctionLoop_PreservesUserIdentityAndHostedSessionAsync()
    {
        // Arrange
        using var handler = new ScriptedRecordingHandler(
            new ScriptedResponse(
                StreamingFunctionCallSse("resp_r1", "call_1", "get_value"),
                new Dictionary<string, string> { [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-e2e-stream" },
                contentType: "text/event-stream"),
            new ScriptedResponse(
                StreamingTextSse("resp_r2", "Done"),
                new Dictionary<string, string> { [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-e2e-stream" },
                contentType: "text/event-stream"));
#pragma warning disable CA5399
        using var http = new HttpClient(handler);
#pragma warning restore CA5399
        using var transport = new HttpClientPipelineTransport(http);
        var openAIOptions = new OpenAIClientOptions { Transport = transport };
        var openAIClient = new OpenAIClient(new ApiKeyCredential("fake"), openAIOptions);
        IChatClient chatClient = openAIClient.GetResponsesClient().AsIChatClient("gpt-4o-mini");

#pragma warning disable MEAI001
        OpenAIRequestPolicies policies = chatClient.GetService<OpenAIRequestPolicies>()!;
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies, ClientHeadersPolicy.Instance);
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies, UserIdentityPolicy.Instance);
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies, HostedSessionIdCapturePolicy.Instance);
#pragma warning restore MEAI001

        bool toolInvoked = false;
        AIFunction tool = AIFunctionFactory.Create(() =>
        {
            toolInvoked = true;
            return "tool-result";
        }, "get_value");

        var chatAgent = new ChatClientAgent(chatClient, tools: [tool]);
        AIAgent agent = new FoundryHostedRequestAgent(new ClientHeadersAgent(chatAgent));
        AgentSession session = await chatAgent.CreateSessionAsync();
        session.FoundryHostedAgentUserIdentity = "alice";

        var runOptions = new ChatClientAgentRunOptions(
            new ChatOptions().WithClientHeader("x-client-end-user-id", "alice-app"));

        // Act
        var updates = new List<AgentResponseUpdate>();
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("hi", session, runOptions))
        {
            updates.Add(update);
        }

        // Assert
        Assert.True(toolInvoked);
        Assert.NotEmpty(updates);
        Assert.Equal(2, handler.Requests.Count);
        Assert.All(handler.Requests, request =>
        {
            Assert.True(request.Headers.TryGetValue(FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName, out string? identity));
            Assert.Equal("alice", identity);
            Assert.True(request.Headers.TryGetValue("x-client-end-user-id", out string? clientEndUser));
            Assert.Equal("alice-app", clientEndUser);
        });
        Assert.DoesNotContain("agent_session_id", handler.Requests[0].Body, StringComparison.Ordinal);
        Assert.Contains("\"agent_session_id\":\"sess-e2e-stream\"", handler.Requests[1].Body, StringComparison.Ordinal);
        Assert.Equal("sess-e2e-stream", session.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task EndToEnd_FoundryAgent_AgentEndpoint_StreamingMultiRoundFunctionLoop_PreservesUserIdentityAndHostedSessionAsync()
    {
        // Arrange
        using var handler = new ScriptedRecordingHandler(
            new ScriptedResponse(
                StreamingFunctionCallSse("resp_ep_r1", "call_ep_1", "get_ep_value"),
                new Dictionary<string, string> { [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-ep-stream" },
                contentType: "text/event-stream"),
            new ScriptedResponse(
                StreamingTextSse("resp_ep_r2", "Done"),
                new Dictionary<string, string> { [HostedSessionIdCapturePolicy.SessionIdHeader] = "sess-ep-stream" },
                contentType: "text/event-stream"));
#pragma warning disable CA5399
        using var http = new HttpClient(handler);
#pragma warning restore CA5399
        using var transport = new HttpClientPipelineTransport(http);
        var clientOptions = new Azure.AI.Extensions.OpenAI.ProjectOpenAIClientOptions
        {
            Transport = transport,
        };
        bool toolInvoked = false;
        AIFunction tool = AIFunctionFactory.Create(() =>
        {
            toolInvoked = true;
            return "ep-tool-result";
        }, "get_ep_value");
        var agent = new FoundryAgent(
            new Uri("https://test.services.ai.azure.com/api/projects/test-project/agents/my-agent/endpoint/protocols/openai"),
            new FakeAuthenticationTokenProvider(),
            clientOptions: clientOptions,
            tools: [tool]);
        ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync(userIdentity: "alice");

        // Act
        await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
        {
            // drain
        }

        // Assert
        Assert.True(toolInvoked);
        Assert.Equal(2, handler.Requests.Count);
        Assert.All(handler.Requests, request =>
        {
            Assert.True(request.Headers.TryGetValue(FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName, out string? identity));
            Assert.Equal("alice", identity);
        });
        Assert.DoesNotContain("agent_session_id", handler.Requests[0].Body, StringComparison.Ordinal);
        Assert.Contains("\"agent_session_id\":\"sess-ep-stream\"", handler.Requests[1].Body, StringComparison.Ordinal);
        Assert.Equal("sess-ep-stream", session.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task SharedCreateResponseOptions_DoesNotMutateCallerInstanceAcrossRunsAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateHostedSessionEndToEndAgent(handler);
        using (http)
        {
            var sharedOptions = new CreateResponseOptions
            {
                StoredOutputEnabled = false,
            };
            sharedOptions.Metadata["tenant"] = "contoso";
            sharedOptions.IncludedProperties.Add(IncludedResponseProperty.ReasoningEncryptedContent);
            sharedOptions.Patch.Set("$.structured_inputs"u8, BinaryData.FromString("""{"city":"Seattle"}"""));

            var runOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                RawRepresentationFactory = _ => sharedOptions,
            });

            AgentSession pinnedSessionA = await innerChatAgent.CreateSessionAsync();
            pinnedSessionA.FoundryHostedAgentSessionId = "sess-A";

            AgentSession unpinnedSession = await innerChatAgent.CreateSessionAsync();

            AgentSession pinnedSessionB = await innerChatAgent.CreateSessionAsync();
            pinnedSessionB.FoundryHostedAgentSessionId = "sess-B";

            // Act
            await agent.RunAsync("turn 1", pinnedSessionA, runOptions);
            bool callerMutatedAfterRun1 = sharedOptions.Patch.Contains("$.agent_session_id"u8);

            await agent.RunAsync("turn 2", unpinnedSession, runOptions);
            await agent.RunAsync("turn 3", pinnedSessionB, runOptions);
            bool callerMutatedAfterRun3 = sharedOptions.Patch.Contains("$.agent_session_id"u8);

            // Assert
            Assert.False(callerMutatedAfterRun1);
            Assert.False(callerMutatedAfterRun3);
            Assert.Equal(3, handler.Requests.Count);

            Assert.Contains("\"agent_session_id\":\"sess-A\"", handler.Requests[0].Body, StringComparison.Ordinal);
            Assert.Contains("\"structured_inputs\":{\"city\":\"Seattle\"}", handler.Requests[0].Body, StringComparison.Ordinal);
            Assert.Contains("\"store\":false", handler.Requests[0].Body, StringComparison.Ordinal);
            Assert.Contains("\"tenant\":\"contoso\"", handler.Requests[0].Body, StringComparison.Ordinal);
            Assert.Contains("reasoning.encrypted_content", handler.Requests[0].Body, StringComparison.Ordinal);

            Assert.DoesNotContain("agent_session_id", handler.Requests[1].Body, StringComparison.Ordinal);
            Assert.Contains("\"structured_inputs\":{\"city\":\"Seattle\"}", handler.Requests[1].Body, StringComparison.Ordinal);

            Assert.Contains("\"agent_session_id\":\"sess-B\"", handler.Requests[2].Body, StringComparison.Ordinal);
            Assert.Contains("\"structured_inputs\":{\"city\":\"Seattle\"}", handler.Requests[2].Body, StringComparison.Ordinal);
        }
    }

    [Fact]
    public async Task SharedCreateResponseOptions_PinnedClonePreservesPatchRemoveAndSetNullOverridesAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateHostedSessionEndToEndAgent(handler);
        using (http)
        {
            AgentSession pinnedSession = await innerChatAgent.CreateSessionAsync();
            pinnedSession.FoundryHostedAgentSessionId = "sess-pinned";

            var removeOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                Temperature = 0.7f,
                RawRepresentationFactory = _ =>
                {
                    var opts = new CreateResponseOptions();
                    opts.Patch.Remove("$.temperature"u8);
                    return opts;
                },
            });

            var setNullOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                Temperature = 0.7f,
                RawRepresentationFactory = _ =>
                {
                    var opts = new CreateResponseOptions();
                    opts.Patch.SetNull("$.temperature"u8);
                    return opts;
                },
            });

            // Act
            await agent.RunAsync("remove test", pinnedSession, removeOptions);
            await agent.RunAsync("setnull test", pinnedSession, setNullOptions);

            // Assert
            Assert.Equal(2, handler.Requests.Count);
            Assert.Contains("\"agent_session_id\":\"sess-pinned\"", handler.Requests[0].Body, StringComparison.Ordinal);
            Assert.DoesNotContain("\"temperature\"", handler.Requests[0].Body, StringComparison.Ordinal);

            Assert.Contains("\"agent_session_id\":\"sess-pinned\"", handler.Requests[1].Body, StringComparison.Ordinal);
            Assert.Contains("\"temperature\":null", handler.Requests[1].Body, StringComparison.Ordinal);
        }
    }

    [Fact]
    public async Task NestedRun_ForwardingPreparedRunOptionsDirectly_DoesNotLeakParentSessionIdAsync()
    {
        // Arrange
        using var innerHandler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent innerAgent, ChatClientAgent innerChatAgent, HttpClient innerHttp) = CreateHostedSessionEndToEndAgent(innerHandler);
        using (innerHttp)
        {
            AgentSession innerUnpinnedSession = await innerChatAgent.CreateSessionAsync();
            var outerSession = new TestSession { FoundryHostedAgentSessionId = "sess-parent" };
            int callerFactoryInvocations = 0;

            var outerRunOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                RawRepresentationFactory = _ =>
                {
                    callerFactoryInvocations++;
                    var opts = new CreateResponseOptions();
                    opts.Patch.Set("$.custom_marker"u8, "from-caller");
                    return opts;
                },
            });

            var outerAgent = new FoundryHostedRequestAgent(new AsyncProbeAgent(async (forwardedOptions, ct) =>
            {
                // Simulate a tool or middleware forwarding prepared RunOptions directly (and cloned) to a nested run.
                await innerAgent.RunAsync("nested direct", innerUnpinnedSession, forwardedOptions, ct).ConfigureAwait(false);
                await innerAgent.RunAsync("nested cloned", innerUnpinnedSession, forwardedOptions?.Clone(), ct).ConfigureAwait(false);
            }));

            // Act
            await outerAgent.RunAsync("outer", outerSession, outerRunOptions);

            // Assert
            Assert.Equal(2, innerHandler.Requests.Count);
            Assert.DoesNotContain("agent_session_id", innerHandler.Requests[0].Body, StringComparison.Ordinal);
            Assert.Contains("\"custom_marker\":\"from-caller\"", innerHandler.Requests[0].Body, StringComparison.Ordinal);
            Assert.DoesNotContain("agent_session_id", innerHandler.Requests[1].Body, StringComparison.Ordinal);
            Assert.Contains("\"custom_marker\":\"from-caller\"", innerHandler.Requests[1].Body, StringComparison.Ordinal);
            Assert.Equal(2, callerFactoryInvocations);
        }
    }

    [Fact]
    public async Task NestedRun_ForwardingMiddlewareWrappedRunOptions_DoesNotLeakParentSessionIdAsync()
    {
        // Arrange
        using var innerHandler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent innerAgent, ChatClientAgent innerChatAgent, HttpClient innerHttp) = CreateHostedSessionEndToEndAgent(innerHandler);
        using (innerHttp)
        {
            AgentSession innerUnpinnedSession = await innerChatAgent.CreateSessionAsync();
            AgentSession innerPinnedSession = await innerChatAgent.CreateSessionAsync();
            innerPinnedSession.FoundryHostedAgentSessionId = "sess-child";
            var outerSession = new TestSession { FoundryHostedAgentSessionId = "sess-parent" };

            var outerAgent = new FoundryHostedRequestAgent(new AsyncProbeAgent(async (forwardedOptions, ct) =>
            {
                // Simulate an intermediate layer (like ChatClientAgent or custom middleware) wrapping
                // the prepared RawRepresentationFactory in another delegate before forwarding downstream.
                var wrappedUnpinned = (ChatClientAgentRunOptions)forwardedOptions!.Clone();
                Func<IChatClient, object?>? prior = wrappedUnpinned.ChatOptions!.RawRepresentationFactory;
                wrappedUnpinned.ChatOptions.RawRepresentationFactory = client => prior?.Invoke(client);

                var wrappedPinned = (ChatClientAgentRunOptions)wrappedUnpinned.Clone();

                await innerAgent.RunAsync("nested unpinned", innerUnpinnedSession, wrappedUnpinned, ct).ConfigureAwait(false);
                await innerAgent.RunAsync("nested pinned", innerPinnedSession, wrappedPinned, ct).ConfigureAwait(false);
            }));

            // Act
            await outerAgent.RunAsync("outer", outerSession, new ChatClientAgentRunOptions(new ChatOptions()));

            // Assert
            Assert.Equal(2, innerHandler.Requests.Count);
            Assert.DoesNotContain("agent_session_id", innerHandler.Requests[0].Body, StringComparison.Ordinal);
            Assert.Contains("\"agent_session_id\":\"sess-child\"", innerHandler.Requests[1].Body, StringComparison.Ordinal);
            Assert.DoesNotContain("sess-parent", innerHandler.Requests[1].Body, StringComparison.Ordinal);
        }
    }

    [Theory]
    [InlineData(null)]
    [InlineData("sess-pinned")]
    public async Task RawRepresentationFactory_PreExistingAgentSessionIdPatch_ThrowsBeforeTransportAsync(string? pinnedSessionId)
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateHostedSessionEndToEndAgent(handler);
        using (http)
        {
            AgentSession session = await innerChatAgent.CreateSessionAsync();
            if (pinnedSessionId is not null)
            {
                session.FoundryHostedAgentSessionId = pinnedSessionId;
            }

            var runOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                RawRepresentationFactory = _ =>
                {
                    var opts = new CreateResponseOptions();
                    opts.Patch.Set("$.agent_session_id"u8, "sess-raw-bypass");
                    return opts;
                },
            });

            // Act
            InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(
                () => agent.RunAsync("hi", session, runOptions));

            // Assert
            Assert.Contains("agent_session_id", ex.Message, StringComparison.Ordinal);
            Assert.Empty(handler.Requests);
        }
    }

    [Fact]
    public async Task RawRepresentationFactory_SeedJsonContainingAgentSessionId_ThrowsBeforeTransportAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateHostedSessionEndToEndAgent(handler);
        using (http)
        {
            AgentSession session = await innerChatAgent.CreateSessionAsync();
            var runOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                RawRepresentationFactory = _ => ModelReaderWriter.Read<CreateResponseOptions>(
                    BinaryData.FromString("""{"agent_session_id":"sess-from-seed"}"""),
                    ModelReaderWriterOptions.Json,
                    OpenAIContext.Default),
            });

            // Act
            InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(
                () => agent.RunAsync("hi", session, runOptions));

            // Assert
            Assert.Contains("agent_session_id", ex.Message, StringComparison.Ordinal);
            Assert.Empty(handler.Requests);
        }
    }

    [Theory]
    [InlineData("root-plain")]
    [InlineData("root-unicode")]
    [InlineData("append")]
    public async Task RawRepresentationFactory_AlternateAgentSessionIdPatchForms_ThrowsBeforeTransportAsync(string form)
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateHostedSessionEndToEndAgent(handler);
        using (http)
        {
            AgentSession session = await innerChatAgent.CreateSessionAsync();
            var runOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                RawRepresentationFactory = _ =>
                {
                    var opts = new CreateResponseOptions();
                    if (string.Equals(form, "root-plain", StringComparison.Ordinal))
                    {
                        opts.Patch.Set("$"u8, BinaryData.FromString("""{"model":"gpt-4o-mini","input":[],"agent_session_id":"sess-spoof"}"""));
                    }
                    else if (string.Equals(form, "root-unicode", StringComparison.Ordinal))
                    {
                        opts.Patch.Set("$"u8, BinaryData.FromString("""{"model":"gpt-4o-mini","input":[],"\u0061gent_session_id":"sess-spoof"}"""));
                    }
                    else
                    {
                        opts.Patch.Append("$.agent_session_id"u8, "sess-spoof");
                    }

                    return opts;
                },
            });

            // Act
            InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(
                () => agent.RunAsync("hi", session, runOptions));

            // Assert
            Assert.Contains("agent_session_id", ex.Message, StringComparison.Ordinal);
            Assert.Empty(handler.Requests);
        }
    }

    [Fact]
    public async Task RawRepresentationFactory_RemovedAgentSessionIdPatch_SucceedsAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateHostedSessionEndToEndAgent(handler);
        using (http)
        {
            AgentSession session = await innerChatAgent.CreateSessionAsync();
            session.FoundryHostedAgentSessionId = "sess-pinned";
            var runOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                RawRepresentationFactory = _ =>
                {
                    var opts = new CreateResponseOptions();
                    opts.Patch.Set("$.agent_session_id"u8, "sess-old");
                    opts.Patch.Remove("$.agent_session_id"u8);
                    return opts;
                },
            });

            // Act
            await agent.RunAsync("hi", session, runOptions);

            // Assert
            RecordedRequest request = Assert.Single(handler.Requests);
            Assert.Contains("\"agent_session_id\":\"sess-pinned\"", request.Body, StringComparison.Ordinal);
        }
    }

    [Fact]
    public async Task RawRepresentationFactory_ForeignTypeWithPinnedSessionId_ThrowsBeforeTransportAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateHostedSessionEndToEndAgent(handler);
        using (http)
        {
            AgentSession session = await innerChatAgent.CreateSessionAsync();
            session.FoundryHostedAgentSessionId = "sess-pinned";
            var runOptions = new ChatClientAgentRunOptions(new ChatOptions
            {
                RawRepresentationFactory = _ => new ForeignOptions(),
            });

            // Act
            InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(
                () => agent.RunAsync("hi", session, runOptions));

            // Assert
            Assert.Contains(nameof(ForeignOptions), ex.Message, StringComparison.Ordinal);
            Assert.Empty(handler.Requests);
        }
    }

    [Fact]
    public async Task RawRepresentationFactory_ForeignTypeUnpinned_ReturnsForeignObjectUntilSessionCapturedAsync()
    {
        // Arrange
        var sentinel = new ForeignOptions();
        object? firstRoundResult = null;
        InvalidOperationException? secondRoundException = null;

        var inner = new AsyncProbeAgent((opts, _) =>
        {
            Func<IChatClient, object?> factory = ((ChatClientAgentRunOptions)opts!).ChatOptions!.RawRepresentationFactory!;
            firstRoundResult = factory(null!);

            // Simulate Foundry returning x-agent-session-id on round 1 before round 2 executes.
            HostedSessionIdCaptureScope.Current!.Value = "sess-mid-run";
            secondRoundException = Assert.Throws<InvalidOperationException>(() => factory(null!));
            return Task.CompletedTask;
        });

        var agent = new FoundryHostedRequestAgent(inner);
        var session = new TestSession();
        var runOptions = new ChatClientAgentRunOptions(new ChatOptions
        {
            RawRepresentationFactory = _ => sentinel,
        });

        // Act
        await agent.RunAsync("hi", session, runOptions);

        // Assert
        Assert.Same(sentinel, firstRoundResult);
        Assert.NotNull(secondRoundException);
        Assert.Contains(nameof(ForeignOptions), secondRoundException!.Message, StringComparison.Ordinal);
        Assert.Equal("sess-mid-run", session.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task RunAsync_ConcurrentUnpinnedRunsSharingSession_FirstWriterWinsAndLosingRunThrowsAsync()
    {
        // Arrange
        var run1Entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var run2Entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var releaseRun1 = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var releaseRun2 = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);

        int callNumber = 0;
        var agent = new FoundryHostedRequestAgent(new AsyncProbeAgent(async (_, _) =>
        {
            int current = Interlocked.Increment(ref callNumber);
            if (current == 1)
            {
                HostedSessionIdCaptureScope.Current!.Value = "sess-first";
                run1Entered.TrySetResult(true);
                await releaseRun1.Task.ConfigureAwait(false);
            }
            else
            {
                HostedSessionIdCaptureScope.Current!.Value = "sess-second";
                run2Entered.TrySetResult(true);
                await releaseRun2.Task.ConfigureAwait(false);
            }
        }));

        var sharedSession = new TestSession();

        // Act
        Task<AgentResponse> run1 = agent.RunAsync("first", sharedSession);
        Task<AgentResponse> run2 = agent.RunAsync("second", sharedSession);
        await Task.WhenAll(run1Entered.Task, run2Entered.Task);

        releaseRun1.TrySetResult(true);
        await run1;

        releaseRun2.TrySetResult(true);
        InvalidOperationException conflictEx = await Assert.ThrowsAsync<InvalidOperationException>(() => run2);

        // Assert
        Assert.Equal("sess-first", sharedSession.FoundryHostedAgentSessionId);
        Assert.Contains("sess-first", conflictEx.Message, StringComparison.Ordinal);
        Assert.Contains("sess-second", conflictEx.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task RunAsync_ConcurrentUnpinnedRunsReturningSameSessionId_BothSucceedAsync()
    {
        // Arrange
        var bothEntered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        int entered = 0;
        var agent = new FoundryHostedRequestAgent(new AsyncProbeAgent(async (_, _) =>
        {
            HostedSessionIdCaptureScope.Current!.Value = "sess-same";
            if (Interlocked.Increment(ref entered) == 2)
            {
                bothEntered.TrySetResult(true);
            }

            await bothEntered.Task.ConfigureAwait(false);
        }));

        var sharedSession = new TestSession();

        // Act
        await Task.WhenAll(
            agent.RunAsync("one", sharedSession),
            agent.RunAsync("two", sharedSession));

        // Assert
        Assert.Equal("sess-same", sharedSession.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task RunStreamingAsync_ConcurrentUnpinnedConflict_ThrowsOnNormalExitAndDoesNotMaskInnerFailureAsync()
    {
        // Arrange: normal losing streaming run should throw conflict and keep first-pinned id.
        var sessionA = new TestSession();
        var normalConflictAgent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 1,
            onYield: _ =>
            {
                // Simulate a concurrent run winning the pin before this run's finally executes.
                sessionA.FoundryHostedAgentSessionId = "sess-winner";
                HostedSessionIdCaptureScope.Current!.Value = "sess-loser";
                return Task.CompletedTask;
            }));

        // Arrange: failing losing streaming run should propagate its original failure without masking it.
        var sessionB = new TestSession();
        var failingConflictAgent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 1,
            onYield: _ =>
            {
                sessionB.FoundryHostedAgentSessionId = "sess-winner";
                HostedSessionIdCaptureScope.Current!.Value = "sess-loser";
                throw new FormatException("primary streaming failure");
            }));

        // Act
        InvalidOperationException conflictEx = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
        {
            await foreach (AgentResponseUpdate _ in normalConflictAgent.RunStreamingAsync("hi", sessionA))
            {
                // Drain the stream so sticky-session conflict detection executes on completion.
            }
        });

        FormatException primaryEx = await Assert.ThrowsAsync<FormatException>(async () =>
        {
            await foreach (AgentResponseUpdate _ in failingConflictAgent.RunStreamingAsync("hi", sessionB))
            {
                // Drain the stream so the primary streaming failure propagates.
            }
        });

        // Assert
        Assert.Contains("sess-winner", conflictEx.Message, StringComparison.Ordinal);
        Assert.Equal("sess-winner", sessionA.FoundryHostedAgentSessionId);
        Assert.Equal("primary streaming failure", primaryEx.Message);
        Assert.Equal("sess-winner", sessionB.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task RunStreamingAsync_ConsumerExceptionWithConcurrentConflict_DoesNotMaskConsumerExceptionAsync()
    {
        // Arrange
        var session = new TestSession();
        var agent = new FoundryHostedRequestAgent(new ProbeStreamingAgent(
            yields: 1,
            onYield: _ =>
            {
                session.FoundryHostedAgentSessionId = "sess-winner";
                HostedSessionIdCaptureScope.Current!.Value = "sess-loser";
                return Task.CompletedTask;
            }));

        // Act
        FormatException consumerEx = await Assert.ThrowsAsync<FormatException>(async () =>
        {
            await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", session))
            {
                throw new FormatException("consumer processing failure");
            }
        });

        // Assert
        Assert.Equal("consumer processing failure", consumerEx.Message);
        Assert.Equal("sess-winner", session.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task PaddedHostedSessionId_TrimmedAcrossSessionOptionsRestoredJsonAndResponseHeaderAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                [HostedSessionIdCapturePolicy.SessionIdHeader] = "  sess-one  ",
            });
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateHostedSessionEndToEndAgent(handler);
        using (http)
        {
            AgentSession session = await innerChatAgent.CreateSessionAsync();
            session.FoundryHostedAgentSessionId = "  sess-one  ";

            var runOptions = new ChatClientAgentRunOptions(
                new ChatOptions().WithFoundryHostedAgentSessionId(" sess-one "));

            // Also test a session whose StateBag was restored from JSON with surrounding whitespace
            // and raw AdditionalProperties containing whitespace.
            AgentSession restoredSession = await innerChatAgent.CreateSessionAsync();
            restoredSession.StateBag.SetValue(
                FoundryAgentSessionExtensions.FoundryHostedAgentSessionIdKey,
                "  sess-one  ");
            var whitespaceRawOptions = new ChatOptions
            {
                AdditionalProperties = new AdditionalPropertiesDictionary
                {
                    [FoundryChatOptionsExtensions.FoundryHostedAgentSessionIdKey] = "   ",
                },
            };

            // Act
            await agent.RunAsync("pinned with spaces", session, runOptions);
            await agent.RunAsync("restored with spaces", restoredSession);

            // Assert
            Assert.Equal("sess-one", session.FoundryHostedAgentSessionId);
            Assert.Equal("sess-one", runOptions.ChatOptions!.GetFoundryHostedAgentSessionId());
            Assert.Null(whitespaceRawOptions.GetFoundryHostedAgentSessionId());
            Assert.Equal("sess-one", restoredSession.FoundryHostedAgentSessionId);
            Assert.Equal(2, handler.Requests.Count);
            Assert.Contains("\"agent_session_id\":\"sess-one\"", handler.Requests[0].Body, StringComparison.Ordinal);
            Assert.Contains("\"agent_session_id\":\"sess-one\"", handler.Requests[1].Body, StringComparison.Ordinal);
        }
    }

    private static ClientPipeline CreateFoundryPolicyPipeline(HttpMessageHandler handler, out HttpClient httpClient)
    {
#pragma warning disable CA5399
        httpClient = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        return ClientPipeline.Create(
            new ClientPipelineOptions { Transport = new HttpClientPipelineTransport(httpClient) },
            perCallPolicies: [UserIdentityPolicy.Instance, HostedSessionIdCapturePolicy.Instance],
            perTryPolicies: default,
            beforeTransportPolicies: default);
    }

    private static async Task SendPipelineRequestAsync(ClientPipeline pipeline)
    {
        using PipelineMessage message = CreatePipelineMessage(pipeline);
        await pipeline.SendAsync(message).ConfigureAwait(false);
    }

    private static string StreamingFunctionCallSse(string responseId, string callId, string toolName) =>
        "event: response.created\n" +
        $"data: {{\"type\":\"response.created\",\"response\":{{\"id\":\"{responseId}\",\"object\":\"response\",\"created_at\":1700000000,\"status\":\"in_progress\",\"model\":\"gpt-4o-mini\",\"output\":[]}}}}\n\n" +
        "event: response.output_item.added\n" +
        $"data: {{\"type\":\"response.output_item.added\",\"output_index\":0,\"item\":{{\"id\":\"fc_1\",\"type\":\"function_call\",\"status\":\"in_progress\",\"call_id\":\"{callId}\",\"name\":\"{toolName}\",\"arguments\":\"\"}}}}\n\n" +
        "event: response.function_call_arguments.delta\n" +
        "data: {\"type\":\"response.function_call_arguments.delta\",\"item_id\":\"fc_1\",\"output_index\":0,\"delta\":\"{}\"}\n\n" +
        "event: response.output_item.done\n" +
        $"data: {{\"type\":\"response.output_item.done\",\"output_index\":0,\"item\":{{\"id\":\"fc_1\",\"type\":\"function_call\",\"status\":\"completed\",\"call_id\":\"{callId}\",\"name\":\"{toolName}\",\"arguments\":\"{{}}\"}}}}\n\n" +
        "event: response.completed\n" +
        $"data: {{\"type\":\"response.completed\",\"response\":{{\"id\":\"{responseId}\",\"object\":\"response\",\"created_at\":1700000000,\"status\":\"completed\",\"model\":\"gpt-4o-mini\",\"output\":[{{\"id\":\"fc_1\",\"type\":\"function_call\",\"status\":\"completed\",\"call_id\":\"{callId}\",\"name\":\"{toolName}\",\"arguments\":\"{{}}\"}}],\"usage\":{{\"input_tokens\":1,\"output_tokens\":1,\"total_tokens\":2}}}}}}\n\n";

    private static string StreamingTextSse(string responseId, string text) =>
        "event: response.created\n" +
        $"data: {{\"type\":\"response.created\",\"response\":{{\"id\":\"{responseId}\",\"object\":\"response\",\"created_at\":1700000000,\"status\":\"in_progress\",\"model\":\"gpt-4o-mini\",\"output\":[]}}}}\n\n" +
        "event: response.output_item.added\n" +
        "data: {\"type\":\"response.output_item.added\",\"output_index\":0,\"item\":{\"id\":\"msg_1\",\"type\":\"message\",\"status\":\"in_progress\",\"role\":\"assistant\",\"content\":[]}}\n\n" +
        "event: response.content_part.added\n" +
        "data: {\"type\":\"response.content_part.added\",\"item_id\":\"msg_1\",\"output_index\":0,\"content_index\":0,\"part\":{\"type\":\"output_text\",\"text\":\"\",\"annotations\":[]}}\n\n" +
        "event: response.output_text.delta\n" +
        $"data: {{\"type\":\"response.output_text.delta\",\"item_id\":\"msg_1\",\"output_index\":0,\"content_index\":0,\"delta\":\"{text}\"}}\n\n" +
        "event: response.output_item.done\n" +
        $"data: {{\"type\":\"response.output_item.done\",\"output_index\":0,\"item\":{{\"id\":\"msg_1\",\"type\":\"message\",\"status\":\"completed\",\"role\":\"assistant\",\"content\":[{{\"type\":\"output_text\",\"text\":\"{text}\",\"annotations\":[]}}]}}}}\n\n" +
        "event: response.completed\n" +
        $"data: {{\"type\":\"response.completed\",\"response\":{{\"id\":\"{responseId}\",\"object\":\"response\",\"created_at\":1700000000,\"status\":\"completed\",\"model\":\"gpt-4o-mini\",\"output\":[{{\"id\":\"msg_1\",\"type\":\"message\",\"status\":\"completed\",\"role\":\"assistant\",\"content\":[{{\"type\":\"output_text\",\"text\":\"{text}\",\"annotations\":[]}}]}}],\"usage\":{{\"input_tokens\":1,\"output_tokens\":1,\"total_tokens\":2}}}}}}\n\n";

    private static FoundryAgent CreateFoundryAgent() =>
        new(
            new Uri("https://test.services.ai.azure.com/api/projects/test-project"),
            new FakeAuthenticationTokenProvider(),
            model: "gpt-4o-mini",
            instructions: "Test");

    private static PipelineMessage CreatePipelineMessage(ClientPipeline pipeline)
    {
        PipelineMessage message = pipeline.CreateMessage();
        message.Request.Method = "POST";
        message.Request.Uri = new Uri("https://example.test/");
        return message;
    }

    private static (FoundryHostedRequestAgent Agent, ChatClientAgent ChatAgent, HttpClient HttpClient) CreateHostedSessionEndToEndAgent(
        RecordingHandler handler)
    {
#pragma warning disable CA5399
        var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var openAIClient = new OpenAIClient(
            new ApiKeyCredential("fake"),
            new OpenAIClientOptions { Transport = new HttpClientPipelineTransport(http) });
        IChatClient chatClient = openAIClient.GetResponsesClient().AsIChatClient();

#pragma warning disable MEAI001
        OpenAIRequestPolicies policies = chatClient.GetService<OpenAIRequestPolicies>()!;
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies, HostedSessionIdCapturePolicy.Instance);
#pragma warning restore MEAI001

        var chatAgent = new ChatClientAgent(chatClient);
        return (new FoundryHostedRequestAgent(chatAgent), chatAgent, http);
    }

    private static async Task<(FoundryHostedRequestAgent Agent, AgentSession Session, HttpClient HttpClient)> CreateEndToEndAgentAsync(
        RecordingHandler handler)
    {
#pragma warning disable CA5399
        var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var openAIClient = new OpenAIClient(
            new ApiKeyCredential("fake"),
            new OpenAIClientOptions { Transport = new HttpClientPipelineTransport(http) });
        IChatClient chatClient = openAIClient.GetResponsesClient().AsIChatClient();

#pragma warning disable MEAI001
        OpenAIRequestPolicies policies = chatClient.GetService<OpenAIRequestPolicies>()!;
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies, UserIdentityPolicy.Instance);
#pragma warning restore MEAI001

        var chatAgent = new ChatClientAgent(chatClient);
        AgentSession session = await chatAgent.CreateSessionAsync();
        return (new FoundryHostedRequestAgent(chatAgent), session, http);
    }

    private static void SetRawUserIdentity(AgentSession session, string userIdentity)
    {
        // Session deserialization writes state directly, so the final transport boundary must
        // reject invalid restored values even when the public session factory was not used.
        session.StateBag.SetValue("Microsoft.Agents.AI.Foundry.UserIdentity", userIdentity);
    }

    private static string MinimalResponseJson() => """
        {
          "id":"resp_1","object":"response","created_at":1700000000,"status":"completed",
          "model":"fake","output":[],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}
        }
        """;

    private sealed class ForeignOptions;

    private sealed class TestSession : AgentSession;

    private sealed class TerminalPolicy : PipelinePolicy
    {
        public static TerminalPolicy Instance { get; } = new();

        public override void Process(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
        {
        }

        public override ValueTask ProcessAsync(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex) =>
            default;
    }

    private sealed class ProbeAgent : AIAgent
    {
        private readonly Action<AgentRunOptions?>? _onRun;

        public ProbeAgent(Action<AgentRunOptions?>? onRun = null)
        {
            this._onRun = onRun;
        }

        public int RunCount { get; private set; }

        protected override Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            this.RunCount++;
            this._onRun?.Invoke(options);
            return Task.FromResult(new AgentResponse());
        }

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            this.RunCount++;
            this._onRun?.Invoke(options);
            await Task.Yield();
            yield break;
        }

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default) =>
            new(new TestSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(
            AgentSession session,
            JsonSerializerOptions? jsonSerializerOptions,
            CancellationToken cancellationToken = default) =>
            new(JsonDocument.Parse("{}").RootElement);

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(
            JsonElement serializedState,
            JsonSerializerOptions? jsonSerializerOptions,
            CancellationToken cancellationToken = default) =>
            new(new TestSession());
    }

    private sealed class RecordingHandler : HttpClientHandler
    {
        private readonly string _body;
        private readonly Dictionary<string, string> _responseHeaders;

        public RecordingHandler(string body, Dictionary<string, string>? responseHeaders = null)
        {
            this._body = body;
            this._responseHeaders = responseHeaders ?? new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        }

        public List<RecordedRequest> Requests { get; } = [];

#if NET
        protected override HttpResponseMessage Send(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var h in request.Headers)
            {
                headers[h.Key] = string.Join(",", h.Value);
            }

            this.Requests.Add(new RecordedRequest(headers, string.Empty));
            return this.CreateResponse(request);
        }
#endif

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var h in request.Headers)
            {
                headers[h.Key] = string.Join(",", h.Value);
            }

            string body;
            if (request.Content is null)
            {
                body = string.Empty;
            }
            else
            {
#if NET
                body = await request.Content.ReadAsStringAsync(cancellationToken).ConfigureAwait(false);
#else
                body = await request.Content.ReadAsStringAsync().ConfigureAwait(false);
#endif
            }

            this.Requests.Add(new RecordedRequest(headers, body));
            return this.CreateResponse(request);
        }

        private HttpResponseMessage CreateResponse(HttpRequestMessage request)
        {
            var resp = new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(this._body, Encoding.UTF8, "application/json"),
                RequestMessage = request,
            };
            foreach (var kvp in this._responseHeaders)
            {
                resp.Headers.TryAddWithoutValidation(kvp.Key, kvp.Value);
            }

            return resp;
        }
    }

    private sealed class AsyncProbeAgent : AIAgent
    {
        private readonly Func<AgentRunOptions?, CancellationToken, Task> _onRun;

        public AsyncProbeAgent(Func<Task> onRun)
            : this((_, _) => onRun())
        {
        }

        public AsyncProbeAgent(Func<AgentRunOptions?, CancellationToken, Task> onRun)
        {
            this._onRun = onRun;
        }

        protected override async Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            await this._onRun(options, cancellationToken).ConfigureAwait(false);
            return new AgentResponse();
        }

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            await this._onRun(options, cancellationToken).ConfigureAwait(false);
            yield break;
        }

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default) =>
            new(new TestSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(
            AgentSession session,
            JsonSerializerOptions? jsonSerializerOptions,
            CancellationToken cancellationToken = default) =>
            new(JsonDocument.Parse("{}").RootElement);

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(
            JsonElement serializedState,
            JsonSerializerOptions? jsonSerializerOptions,
            CancellationToken cancellationToken = default) =>
            new(new TestSession());
    }

    private sealed class CloningHookChatOptions : ChatOptions
    {
        private readonly Action _onClone;

        public CloningHookChatOptions(Action onClone)
        {
            this._onClone = onClone;
        }

        public override ChatOptions Clone()
        {
            this._onClone();
            return base.Clone();
        }
    }

    private sealed class ProbeStreamingAgent : AIAgent
    {
        private readonly int _yields;
        private readonly Func<int, CancellationToken, Task> _onYield;
        private readonly Func<Task>? _onDispose;
        private readonly bool _yieldSynchronously;

        public ProbeStreamingAgent(
            int yields,
            Func<int, Task> onYield,
            Func<Task>? onDispose = null,
            bool yieldSynchronously = false)
            : this(yields, (index, _) => onYield(index), onDispose, yieldSynchronously)
        {
        }

        public ProbeStreamingAgent(
            int yields,
            Func<int, CancellationToken, Task> onYield,
            Func<Task>? onDispose = null,
            bool yieldSynchronously = false)
        {
            this._yields = yields;
            this._onYield = onYield;
            this._onDispose = onDispose;
            this._yieldSynchronously = yieldSynchronously;
        }

        protected override Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            CancellationToken cancellationToken = default) =>
            Task.FromResult(new AgentResponse());

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            try
            {
                for (int i = 0; i < this._yields; i++)
                {
                    await this._onYield(i, cancellationToken).ConfigureAwait(false);
                    if (!this._yieldSynchronously)
                    {
                        await Task.Yield();
                    }

                    yield return new AgentResponseUpdate();
                }
            }
            finally
            {
                if (this._onDispose is not null)
                {
                    await this._onDispose().ConfigureAwait(false);
                }
            }
        }

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default) =>
            new(new TestSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(
            AgentSession session,
            JsonSerializerOptions? jsonSerializerOptions,
            CancellationToken cancellationToken = default) =>
            new(JsonDocument.Parse("{}").RootElement);

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(
            JsonElement serializedState,
            JsonSerializerOptions? jsonSerializerOptions,
            CancellationToken cancellationToken = default) =>
            new(new TestSession());
    }

    private sealed class ScriptedResponse(
        string body,
        Dictionary<string, string>? headers = null,
        string contentType = "application/json")
    {
        public string Body { get; } = body;
        public Dictionary<string, string> Headers { get; } = headers ?? new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        public string ContentType { get; } = contentType;
    }

    private sealed class ScriptedRecordingHandler : HttpClientHandler
    {
        private readonly Queue<ScriptedResponse> _responses;

        public ScriptedRecordingHandler(params ScriptedResponse[] responses)
        {
            this._responses = new Queue<ScriptedResponse>(responses);
        }

        public List<RecordedRequest> Requests { get; } = [];

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var h in request.Headers)
            {
                headers[h.Key] = string.Join(",", h.Value);
            }

#if NET
            string body = request.Content is null
                ? string.Empty
                : await request.Content.ReadAsStringAsync(cancellationToken).ConfigureAwait(false);
#else
            string body = request.Content is null
                ? string.Empty
                : await request.Content.ReadAsStringAsync().ConfigureAwait(false);
#endif

            this.Requests.Add(new RecordedRequest(headers, body));

            ScriptedResponse next = this._responses.Count > 0
                ? this._responses.Dequeue()
                : throw new InvalidOperationException("No scripted HTTP responses remaining.");

            var resp = new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(next.Body, Encoding.UTF8, next.ContentType),
                RequestMessage = request,
            };
            foreach (var kvp in next.Headers)
            {
                resp.Headers.TryAddWithoutValidation(kvp.Key, kvp.Value);
            }

            return resp;
        }
    }

    private sealed class ThrowingStreamSetupAgent : AIAgent
    {
        private readonly Action _onSetup;

        public ThrowingStreamSetupAgent(Action onSetup)
        {
            this._onSetup = onSetup;
        }

        protected override Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            CancellationToken cancellationToken = default) =>
            Task.FromResult(new AgentResponse());

        protected override IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            this._onSetup();
            return EmptyAsync();

            static async IAsyncEnumerable<AgentResponseUpdate> EmptyAsync()
            {
                await Task.CompletedTask.ConfigureAwait(false);
                yield break;
            }
        }

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default) =>
            new(new TestSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(
            AgentSession session,
            JsonSerializerOptions? jsonSerializerOptions,
            CancellationToken cancellationToken = default) =>
            new(JsonDocument.Parse("{}").RootElement);

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(
            JsonElement serializedState,
            JsonSerializerOptions? jsonSerializerOptions,
            CancellationToken cancellationToken = default) =>
            new(new TestSession());
    }

    private sealed class RecordedRequest(Dictionary<string, string> headers, string body)
    {
        public Dictionary<string, string> Headers { get; } = headers;
        public string Body { get; } = body;
    }
}
