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
/// Regression tests for <see cref="FoundryHostedRequestAgent"/> request preparation hardening,
/// concurrent sticky Foundry hosted session protection, and Foundry hosted session identifier
/// whitespace normalization.
/// </summary>
public sealed class FoundryHostedRequestHardeningTests
{
    #region Finding 1a: Shared CreateResponseOptions isolation

    [Fact]
    public async Task SharedCreateResponseOptions_DoesNotMutateCallerInstanceAcrossRunsAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateEndToEndAgent(handler);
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
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateEndToEndAgent(handler);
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

    #endregion

    #region Finding 1b: Forwarded prepared RunOptions in nested runs

    [Fact]
    public async Task NestedRun_ForwardingPreparedRunOptionsDirectly_DoesNotLeakParentSessionIdAsync()
    {
        // Arrange
        using var innerHandler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent innerAgent, ChatClientAgent innerChatAgent, HttpClient innerHttp) = CreateEndToEndAgent(innerHandler);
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

            var outerAgent = new FoundryHostedRequestAgent(new AsyncCallbackAgent(async (forwardedOptions, ct) =>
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
        (FoundryHostedRequestAgent innerAgent, ChatClientAgent innerChatAgent, HttpClient innerHttp) = CreateEndToEndAgent(innerHandler);
        using (innerHttp)
        {
            AgentSession innerUnpinnedSession = await innerChatAgent.CreateSessionAsync();
            AgentSession innerPinnedSession = await innerChatAgent.CreateSessionAsync();
            innerPinnedSession.FoundryHostedAgentSessionId = "sess-child";
            var outerSession = new TestSession { FoundryHostedAgentSessionId = "sess-parent" };

            var outerAgent = new FoundryHostedRequestAgent(new AsyncCallbackAgent(async (forwardedOptions, ct) =>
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

    #endregion

    #region Finding 1c: Pre-existing $.agent_session_id raw patch validation

    [Theory]
    [InlineData(null)]
    [InlineData("sess-pinned")]
    public async Task RawRepresentationFactory_PreExistingAgentSessionIdPatch_ThrowsBeforeTransportAsync(string? pinnedSessionId)
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateEndToEndAgent(handler);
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
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateEndToEndAgent(handler);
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
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateEndToEndAgent(handler);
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
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateEndToEndAgent(handler);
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

    #endregion

    #region Finding 1d: Foreign RawRepresentationFactory return type

    [Fact]
    public async Task RawRepresentationFactory_ForeignTypeWithPinnedSessionId_ThrowsBeforeTransportAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateEndToEndAgent(handler);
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

        var inner = new AsyncCallbackAgent((opts, _) =>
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

    #endregion

    #region Finding 5: Concurrent ApplySessionSticky first-writer-wins

    [Fact]
    public async Task RunAsync_ConcurrentUnpinnedRunsSharingSession_FirstWriterWinsAndLosingRunThrowsAsync()
    {
        // Arrange
        var run1Entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var run2Entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var releaseRun1 = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var releaseRun2 = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);

        int callNumber = 0;
        var agent = new FoundryHostedRequestAgent(new AsyncCallbackAgent(async (_, _) =>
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
        var agent = new FoundryHostedRequestAgent(new AsyncCallbackAgent(async (_, _) =>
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
        var normalConflictAgent = new FoundryHostedRequestAgent(new StreamingCallbackAgent((_, _) =>
        {
            // Simulate a concurrent run winning the pin before this run's finally executes.
            sessionA.FoundryHostedAgentSessionId = "sess-winner";
            HostedSessionIdCaptureScope.Current!.Value = "sess-loser";
            return Task.CompletedTask;
        }));

        // Arrange: failing losing streaming run should propagate its original failure without masking it.
        var sessionB = new TestSession();
        var failingConflictAgent = new FoundryHostedRequestAgent(new StreamingCallbackAgent((_, _) =>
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
        var agent = new FoundryHostedRequestAgent(new StreamingCallbackAgent((_, _) =>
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

    #endregion

    #region Finding 8: Consistent whitespace trimming of Foundry hosted session ids

    [Fact]
    public async Task PaddedHostedSessionId_TrimmedAcrossSessionOptionsRestoredJsonAndResponseHeaderAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(
            MinimalResponseJson(),
            responseHeaders: new Dictionary<string, string>
            {
                ["x-agent-session-id"] = "  sess-one  ",
            });
        (FoundryHostedRequestAgent agent, ChatClientAgent innerChatAgent, HttpClient http) = CreateEndToEndAgent(handler);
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

    #endregion

    private static (FoundryHostedRequestAgent Agent, ChatClientAgent ChatAgent, HttpClient HttpClient) CreateEndToEndAgent(
        RecordingHandler handler)
    {
#pragma warning disable CA5399
        var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var openAIClient = new OpenAIClient(
            new ApiKeyCredential("fake"),
            new OpenAIClientOptions { Transport = new HttpClientPipelineTransport(http) });
        IChatClient chatClient = openAIClient.GetResponsesClient().AsIChatClient();

        OpenAIRequestPolicies policies = chatClient.GetService<OpenAIRequestPolicies>()!;
        OpenAIRequestPoliciesRegistry.AddPolicyIfMissing(policies, HostedSessionIdCapturePolicy.Instance);

        var chatAgent = new ChatClientAgent(chatClient);
        return (new FoundryHostedRequestAgent(chatAgent), chatAgent, http);
    }

    private static string MinimalResponseJson() => """
        {
          "id":"resp_1","object":"response","created_at":1700000000,"status":"completed",
          "model":"fake","output":[],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}
        }
        """;

    private sealed class ForeignOptions;

    private sealed class TestSession : AgentSession;

    private sealed class AsyncCallbackAgent(Func<AgentRunOptions?, CancellationToken, Task> onRun) : AIAgent
    {
        protected override async Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            await onRun(options, cancellationToken).ConfigureAwait(false);
            return new AgentResponse();
        }

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            await onRun(options, cancellationToken).ConfigureAwait(false);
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

    private sealed class StreamingCallbackAgent(Func<AgentRunOptions?, CancellationToken, Task> onFirstMoveNext) : AIAgent
    {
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
            await onFirstMoveNext(options, cancellationToken).ConfigureAwait(false);
            yield return new AgentResponseUpdate(ChatRole.Assistant, "chunk");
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

    private sealed class RecordingHandler : HttpMessageHandler
    {
        private readonly string _body;
        private readonly Dictionary<string, string> _responseHeaders;

        public RecordingHandler(string body, Dictionary<string, string>? responseHeaders = null)
        {
            this._body = body;
            this._responseHeaders = responseHeaders ?? new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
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

    private sealed class RecordedRequest(Dictionary<string, string> headers, string body)
    {
        public Dictionary<string, string> Headers { get; } = headers;

        public string Body { get; } = body;
    }
}
