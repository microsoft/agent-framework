// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Globalization;
using System.Net;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;

namespace Microsoft.Agents.AI.Hosting.AGUI.AspNetCore.UnitTests;

/// <summary>
/// Verifies that AG-UI endpoints resolve hosted agents and their session services for each request.
/// </summary>
public sealed class AGUIRequestScopedAgentTests : IAsyncDisposable
{
    private const string IsolationKeyHeader = "x-test-isolation-key";

    private WebApplication? _app;
    private HttpClient? _client;

    [Fact]
    public async Task MapAGUIServer_WithScopedAgent_ContinuesSessionByRegistrationAsync()
    {
        // Arrange
        ConcurrentQueue<TurnCountingAgent> createdAgents = new();
        await this.StartAsync(
            services =>
            {
                services.AddScoped<RequestDependency>();
                services.AddHttpContextAccessor();
                services.AddScoped<IsolationKeyProvider, HeaderIsolationKeyProvider>();
                services.AddAIAgent(
                    "assistant",
                    (sp, name) =>
                    {
                        TurnCountingAgent agent = new(name, sp.GetRequiredService<RequestDependency>().Id);
                        createdAgents.Enqueue(agent);
                        return agent;
                    },
                    ServiceLifetime.Scoped)
                    .WithInMemorySessionStore();
            },
            app => app.MapAGUIServer("assistant", "/ag-ui"));

        // Act
        string firstResponse = await this.PostRunAsync("/ag-ui", "thread-1", isolationKey: "alice");
        string secondResponse = await this.PostRunAsync("/ag-ui", "thread-1", isolationKey: "alice");

        // Assert
        TurnCountingAgent[] agents = [.. createdAgents];
        Assert.Equal(2, agents.Length);
        Assert.NotEqual(agents[0].Id, agents[1].Id);
        Assert.NotEqual(agents[0].Label, agents[1].Label);
        Assert.Contains("assistant turn 1", firstResponse);
        Assert.Contains("assistant turn 2", secondResponse);
    }

    [Fact]
    public async Task MapAGUIServer_WithAgentHostBuilder_ResolvesTransientAgentPerRequestAsync()
    {
        // Arrange
        int createdAgents = 0;
        IAgentHostBuilder? agentBuilder = null;
        await this.StartAsync(
            services =>
            {
                agentBuilder = services.AddAIAgent(
                    "assistant",
                    (_, name) =>
                    {
                        Interlocked.Increment(ref createdAgents);
                        return new TurnCountingAgent(name);
                    },
                    ServiceLifetime.Transient)
                    .WithInMemorySessionStore(configureIsolation: o => o.DisableIsolationKeyProvider = true);
            },
            app => app.MapAGUIServer(agentBuilder!, "/ag-ui"));

        // Act
        await this.PostRunAsync("/ag-ui", "thread-1");
        string secondResponse = await this.PostRunAsync("/ag-ui", "thread-1");

        // Assert
        Assert.Equal(2, createdAgents);
        Assert.Contains("assistant turn 2", secondResponse);
    }

    [Fact]
    public async Task MapAGUIServer_WithSingletonAgentHostBuilder_ReusesAgentAcrossRequestsAsync()
    {
        // Arrange
        int createdAgents = 0;
        IAgentHostBuilder? agentBuilder = null;
        await this.StartAsync(
            services =>
            {
                agentBuilder = services.AddAIAgent(
                    "assistant",
                    (_, name) =>
                    {
                        Interlocked.Increment(ref createdAgents);
                        return new TurnCountingAgent(name);
                    })
                    .WithInMemorySessionStore(configureIsolation: o => o.DisableIsolationKeyProvider = true);
            },
            app => app.MapAGUIServer(agentBuilder!, "/ag-ui"));

        // Act
        await this.PostRunAsync("/ag-ui", "thread-1");
        string secondResponse = await this.PostRunAsync("/ag-ui", "thread-1");

        // Assert
        Assert.Equal(1, createdAgents);
        Assert.Contains("assistant turn 2", secondResponse);
    }

    [Fact]
    public async Task MapAGUIServer_WithAgent_ResolvesScopedSessionStoreFromRequestScopeAsync()
    {
        // Arrange
        InMemoryAgentSessionStore sharedStore = new();
        int createdStores = 0;
        TurnCountingAgent agent = new("assistant");
        await this.StartAsync(
            services => services.AddKeyedScoped<AgentSessionStore>("assistant", (_, _) =>
            {
                Interlocked.Increment(ref createdStores);
                return sharedStore;
            }),
            app => app.MapAGUIServer("/ag-ui", agent));

        // Act
        await this.PostRunAsync("/ag-ui", "thread-1");
        string secondResponse = await this.PostRunAsync("/ag-ui", "thread-1");

        // Assert
        Assert.Equal(2, createdStores);
        Assert.Contains("assistant turn 2", secondResponse);
    }

    [Fact]
    public async Task MapAGUIServer_WithScopedIsolationKeyProvider_ResolvesProviderFromRequestScopeAsync()
    {
        // Arrange
        TurnCountingAgent agent = new("assistant");
        await this.StartAsync(
            services =>
            {
                services.AddHttpContextAccessor();
                services.AddScoped<IsolationKeyProvider, HeaderIsolationKeyProvider>();
                services.AddKeyedSingleton<AgentSessionStore>("assistant", new InMemoryAgentSessionStore());
            },
            app => app.MapAGUIServer("/ag-ui", agent));

        // Act
        await this.PostRunAsync("/ag-ui", "thread-1", isolationKey: "alice");
        string aliceResponse = await this.PostRunAsync("/ag-ui", "thread-1", isolationKey: "alice");
        string bobResponse = await this.PostRunAsync("/ag-ui", "thread-1", isolationKey: "bob");

        // Assert
        Assert.Contains("assistant turn 2", aliceResponse);
        Assert.Contains("assistant turn 1", bobResponse);
    }

    [Fact]
    public async Task MapAGUIServer_WithSameAgentMappedByNameAndInstance_SharesConversationAsync()
    {
        // Arrange
        TurnCountingAgent agent = new("assistant");
        await this.StartAsync(
            services => services.AddAIAgent("assistant", (_, _) => agent).WithInMemorySessionStore(configureIsolation: o => o.DisableIsolationKeyProvider = true),
            app =>
            {
                app.MapAGUIServer(agentName: "assistant", pattern: "/chat");
                app.MapAGUIServer(pattern: "/chat-alias", aiAgent: agent);
            });

        // Act
        string namedResponse = await this.PostRunAsync("/chat", "thread-1");
        string instanceResponse = await this.PostRunAsync("/chat-alias", "thread-1");
        string namedAgainResponse = await this.PostRunAsync("/chat", "thread-1");

        // Assert
        Assert.Contains("assistant turn 1", namedResponse);
        Assert.Contains("assistant turn 2", instanceResponse);
        Assert.Contains("assistant turn 3", namedAgainResponse);
    }

    [Fact]
    public async Task MapAGUIServer_WithAgentInstances_PartitionsSessionsByAgentNameAndCallerAsync()
    {
        // Arrange
        await this.StartAsync(
            services =>
            {
                services.AddHttpContextAccessor();
                services.AddScoped<IsolationKeyProvider, HeaderIsolationKeyProvider>();
                services.AddKeyedSingleton<AgentSessionStore>(KeyedService.AnyKey, new InMemoryAgentSessionStore());
            },
            app =>
            {
                app.MapAGUIServer("/first", new TurnCountingAgent("assistant"));
                app.MapAGUIServer("/second", new TurnCountingAgent("assistant"));
                app.MapAGUIServer("/other", new TurnCountingAgent("other"));
            });

        // Act
        string firstResponse = await this.PostRunAsync("/first", "thread-1", isolationKey: "alice");
        string sameNameResponse = await this.PostRunAsync("/second", "thread-1", isolationKey: "alice");
        string otherNameResponse = await this.PostRunAsync("/other", "thread-1", isolationKey: "alice");
        string otherCallerResponse = await this.PostRunAsync("/second", "thread-1", isolationKey: "bob");

        // Assert
        Assert.Contains("assistant turn 1", firstResponse);
        Assert.Contains("assistant turn 2", sameNameResponse);
        Assert.Contains("other turn 1", otherNameResponse);
        Assert.Contains("assistant turn 1", otherCallerResponse);
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("   ")]
    public async Task MapAGUIServer_WithUnnamedAgentInstance_ThrowsAtMapTimeAsync(string? name)
    {
        // Arrange
        await using WebApplication app = CreateBuilder().Build();
        TurnCountingAgent agent = new(name);

        // Act & Assert
        Assert.ThrowsAny<ArgumentException>(() => app.MapAGUIServer("/ag-ui", agent));
    }

    [Fact]
    public async Task MapAGUIServer_WithUnregisteredAgentName_ThrowsAtMapTimeAsync()
    {
        // Arrange
        await using WebApplication app = CreateBuilder().Build();

        // Act & Assert
        InvalidOperationException exception = Assert.Throws<InvalidOperationException>(() => app.MapAGUIServer("missing", "/ag-ui"));
        Assert.Contains("missing", exception.Message);
    }

    [Fact]
    public async Task MapAGUIServer_WithAgentSelector_SelectsAgentFromRouteValueAsync()
    {
        // Arrange
        await this.StartAsync(
            services =>
            {
                services.AddAIAgent("alpha", (_, name) => new TurnCountingAgent(name), ServiceLifetime.Scoped);
                services.AddAIAgent("beta", (_, name) => new TurnCountingAgent(name), ServiceLifetime.Scoped);
            },
            app => app.MapAGUIServer("/agents/{agentId}/ag-ui", SelectAgentFromRoute));

        // Act
        string alphaResponse = await this.PostRunAsync("/agents/alpha/ag-ui", "thread-1");
        string betaResponse = await this.PostRunAsync("/agents/beta/ag-ui", "thread-1");

        // Assert
        Assert.Contains("alpha turn 1", alphaResponse);
        Assert.Contains("beta turn 1", betaResponse);
    }

    [Fact]
    public async Task MapAGUIServer_WithAgentSelectorReturningNull_ReturnsNotFoundWithoutLoadingSessionAsync()
    {
        // Arrange
        int sessionStoreResolutions = 0;
        await this.StartAsync(
            services => services.AddKeyedScoped<AgentSessionStore>(KeyedService.AnyKey, (_, _) =>
            {
                Interlocked.Increment(ref sessionStoreResolutions);
                return new InMemoryAgentSessionStore();
            }),
            app => app.MapAGUIServer("/agents/{agentId}/ag-ui", _ => null));

        // Act
        using HttpResponseMessage response = await this.SendRunAsync("/agents/unknown/ag-ui", "thread-1");

        // Assert
        Assert.Equal(HttpStatusCode.NotFound, response.StatusCode);
        Assert.Equal(0, sessionStoreResolutions);
    }

    [Fact]
    public async Task MapAGUIServer_WithAgentSelector_PersistsSessionsAcrossNewAgentInstancesAsync()
    {
        // Arrange
        await this.StartAsync(
            services => services.AddKeyedSingleton<AgentSessionStore>("dynamic", new InMemoryAgentSessionStore()),
            app => app.MapAGUIServer("/ag-ui", _ => new TurnCountingAgent("dynamic")));

        // Act
        string firstResponse = await this.PostRunAsync("/ag-ui", "thread-1");
        string secondResponse = await this.PostRunAsync("/ag-ui", "thread-1");
        string otherThreadResponse = await this.PostRunAsync("/ag-ui", "thread-2");

        // Assert
        Assert.Contains("dynamic turn 1", firstResponse);
        Assert.Contains("dynamic turn 2", secondResponse);
        Assert.Contains("dynamic turn 1", otherThreadResponse);
    }

    [Fact]
    public async Task MapAGUIServer_WithAgentSelectorReturningUnnamedAgent_FailsRequestAsync()
    {
        // Arrange
        await this.StartAsync(
            _ => { },
            app => app.MapAGUIServer("/ag-ui", _ => new TurnCountingAgent(name: null)));

        // Act & Assert
        InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(() => this.SendRunAsync("/ag-ui", "thread-1"));
        Assert.Contains("stable name", exception.Message);
    }

    [Fact]
    public async Task MapAGUIServer_Run_MarksHostedAgentFeatureUsedAsync()
    {
        // Arrange
        await this.StartAsync(_ => { }, app => app.MapAGUIServer("/ag-ui", new TurnCountingAgent("assistant")));

        // Act
        _ = await this.PostRunAsync("/ag-ui", "thread-1");

        // Assert
        AGUIEndpointRouteBuilderExtensionsTests.AssertFeatureUsed(71);
    }

    public async ValueTask DisposeAsync()
    {
        this._client?.Dispose();
        if (this._app is not null)
        {
            await this._app.DisposeAsync();
        }
    }

    private static AIAgent? SelectAgentFromRoute(HttpContext context) =>
        context.GetRouteValue("agentId") is string agentId
            ? context.RequestServices.GetKeyedService<AIAgent>(agentId)
            : null;

    private static WebApplicationBuilder CreateBuilder()
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Host.UseDefaultServiceProvider(options =>
        {
            options.ValidateScopes = true;
            options.ValidateOnBuild = true;
        });
        builder.Services.AddAGUIServer();
        return builder;
    }

    private async Task StartAsync(Action<IServiceCollection> configureServices, Action<WebApplication> mapEndpoints)
    {
        WebApplicationBuilder builder = CreateBuilder();
        configureServices(builder.Services);

        this._app = builder.Build();
        mapEndpoints(this._app);
        await this._app.StartAsync();

        this._client = this._app.GetTestClient();
    }

    private async Task<string> PostRunAsync(string path, string threadId, string? isolationKey = null)
    {
        using HttpResponseMessage response = await this.SendRunAsync(path, threadId, isolationKey);
        response.EnsureSuccessStatusCode();
        return await response.Content.ReadAsStringAsync();
    }

    private async Task<HttpResponseMessage> SendRunAsync(string path, string threadId, string? isolationKey = null)
    {
        string json = $$$"""
            {"threadId":"{{{threadId}}}","runId":"{{{Guid.NewGuid():N}}}","messages":[{"id":"m1","role":"user","content":"hi"}],"tools":[],"context":[],"state":{}}
            """;
        using HttpRequestMessage request = new(HttpMethod.Post, new Uri(path, UriKind.Relative))
        {
            Content = new StringContent(json, Encoding.UTF8, "application/json"),
        };
        if (isolationKey is not null)
        {
            request.Headers.Add(IsolationKeyHeader, isolationKey);
        }

        return await this._client!.SendAsync(request);
    }

    [SuppressMessage("Performance", "CA1812:Avoid uninstantiated internal classes", Justification = "Instantiated via dependency injection")]
    private sealed class HeaderIsolationKeyProvider(IHttpContextAccessor httpContextAccessor) : IsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(CancellationToken cancellationToken = default) =>
            new(httpContextAccessor.HttpContext?.Request.Headers[IsolationKeyHeader].ToString() is { Length: > 0 } key ? key : null);
    }

    [SuppressMessage("Performance", "CA1812:Avoid uninstantiated internal classes", Justification = "Instantiated via dependency injection")]
    private sealed class RequestDependency
    {
        public string Id { get; } = Guid.NewGuid().ToString("N");
    }

    private sealed class TurnCountingAgent(string? name, string? label = null) : AIAgent
    {
        public override string? Name => name;

        public string? Label => label;

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default) =>
            new(new TurnCountingSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default) =>
            new(session.StateBag.Serialize());

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default) =>
            new(new TurnCountingSession(AgentSessionStateBag.Deserialize(serializedState)));

        protected override Task<AgentResponse> RunCoreAsync(IEnumerable<ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, CancellationToken cancellationToken = default) =>
            throw new NotSupportedException();

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            int turn = 1;
            if (session is not null)
            {
                if (session.StateBag.TryGetValue("turn", out string? previousTurn))
                {
                    turn = int.Parse(previousTurn!, CultureInfo.InvariantCulture) + 1;
                }

                session.StateBag.SetValue("turn", turn.ToString(CultureInfo.InvariantCulture));
            }

            await Task.Yield();
            yield return new AgentResponseUpdate
            {
                MessageId = "message-1",
                Role = ChatRole.Assistant,
                Contents = [new TextContent($"{name} turn {turn}")]
            };
        }
    }

    private sealed class TurnCountingSession : AgentSession
    {
        public TurnCountingSession()
        {
        }

        public TurnCountingSession(AgentSessionStateBag stateBag)
            : base(stateBag)
        {
        }
    }
}
