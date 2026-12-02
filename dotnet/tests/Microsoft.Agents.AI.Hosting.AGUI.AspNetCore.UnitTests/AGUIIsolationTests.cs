// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Globalization;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Security.Claims;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Microsoft.Extensions.Primitives;

namespace Microsoft.Agents.AI.Hosting.AGUI.AspNetCore.UnitTests;

/// <summary>
/// Verifies caller-scoped session isolation for AG-UI endpoints without relying on <see cref="IHttpContextAccessor"/>.
/// </summary>
public sealed class AGUIIsolationTests : IAsyncDisposable
{
    private const string TestAuthenticationScheme = "Test";
    private const string UserHeader = "X-Test-User";
    private const string Alice = "alice";
    private const string Bob = "bob";

    private WebApplication? _app;
    private HttpClient? _client;

    [Fact]
    public async Task MapAGUIServer_ClaimsBasedIsolation_WithoutHttpContextAccessor_IsolatesSessionsPerCallerAsync()
    {
        // Arrange - omit AddHttpContextAccessor() to verify explicit claims propagation.
        await this.StartAsync(
            services =>
            {
                services
                    .AddAuthentication(TestAuthenticationScheme)
                    .AddScheme<AuthenticationSchemeOptions, TestAuthenticationHandler>(TestAuthenticationScheme, _ => { });
                services.UseClaimsBasedAgentIsolation();
                services.AddAIAgent("assistant", (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore();
            },
            app =>
            {
                app.UseAuthentication();
                app.MapAGUIServer("assistant", "/ag-ui");
            });

        Assert.Null(this._app!.Services.GetService<IHttpContextAccessor>());

        // Act - Alice and Bob share the same threadId.
        string aliceTurn1 = await this.PostRunAsync("/ag-ui", "shared-thread", Alice);
        string aliceTurn2 = await this.PostRunAsync("/ag-ui", "shared-thread", Alice);
        string bobTurn1 = await this.PostRunAsync("/ag-ui", "shared-thread", Bob);

        // Assert - each caller maintains independent session state.
        Assert.Contains("assistant turn 1", aliceTurn1);
        Assert.Contains("assistant turn 2", aliceTurn2);
        Assert.Contains("assistant turn 1", bobTurn1);
    }

    [Fact]
    public async Task MapAGUIServer_ClaimsBasedIsolation_UnauthenticatedCallerFailsClosedAsync()
    {
        // Arrange
        await this.StartAsync(
            services =>
            {
                services
                    .AddAuthentication(TestAuthenticationScheme)
                    .AddScheme<AuthenticationSchemeOptions, TestAuthenticationHandler>(TestAuthenticationScheme, _ => { });
                services.UseClaimsBasedAgentIsolation();
                services.AddAIAgent("assistant", (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore();
            },
            app =>
            {
                app.UseAuthentication();
                app.MapAGUIServer("assistant", "/ag-ui");
            });

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() =>
            this.SendRunAsync("/ag-ui", "shared-thread", principal: null));
    }

    [Fact]
    public async Task MapAGUIServer_CustomHttpContextProvider_ResolvesOncePerRequestWithoutHttpContextAccessorAsync()
    {
        // Arrange
        var provider = new CountingHeaderIsolationKeyProvider();
        await this.StartAsync(
            services =>
            {
                services.AddSingleton<AgentIsolationKeyProvider>(provider);
                services.AddAIAgent("assistant", (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore();
            },
            app => app.MapAGUIServer("assistant", "/ag-ui"));

        Assert.Null(this._app!.Services.GetService<IHttpContextAccessor>());

        // Act
        string aliceTurn1 = await this.PostRunAsync("/ag-ui", "thread-1", Alice);
        string aliceTurn2 = await this.PostRunAsync("/ag-ui", "thread-1", Alice);

        // Assert - provider was invoked once per request (covering both load and post-stream save).
        Assert.Contains("assistant turn 1", aliceTurn1);
        Assert.Contains("assistant turn 2", aliceTurn2);
        Assert.Equal(2, provider.CallCount);
    }

    public async ValueTask DisposeAsync()
    {
        this._client?.Dispose();
        if (this._app is not null)
        {
            await this._app.DisposeAsync();
        }
    }

    private async Task StartAsync(Action<IServiceCollection> configureServices, Action<WebApplication> configureApp)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Host.UseDefaultServiceProvider(options =>
        {
            options.ValidateScopes = true;
            options.ValidateOnBuild = true;
        });
        builder.Services.AddAGUIServer();
        configureServices(builder.Services);

        this._app = builder.Build();
        configureApp(this._app);
        await this._app.StartAsync();

        this._client = this._app.GetTestClient();
    }

    private async Task<string> PostRunAsync(string path, string threadId, string? principal)
    {
        using HttpResponseMessage response = await this.SendRunAsync(path, threadId, principal);
        response.EnsureSuccessStatusCode();
        return await response.Content.ReadAsStringAsync();
    }

    private async Task<HttpResponseMessage> SendRunAsync(string path, string threadId, string? principal)
    {
        string json = $$$"""
            {"threadId":"{{{threadId}}}","runId":"{{{Guid.NewGuid():N}}}","messages":[{"id":"m1","role":"user","content":"hi"}],"tools":[],"context":[],"state":{}}
            """;
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(path, UriKind.Relative))
        {
            Content = new StringContent(json, Encoding.UTF8, "application/json")
        };
        if (principal is not null)
        {
            request.Headers.Add(UserHeader, principal);
        }

        return await this._client!.SendAsync(request);
    }

    [SuppressMessage("Performance", "CA1812:Avoid uninstantiated internal classes", Justification = "Instantiated via dependency injection")]
    private sealed class TestAuthenticationHandler(
        IOptionsMonitor<AuthenticationSchemeOptions> options,
        ILoggerFactory logger,
        UrlEncoder encoder)
        : AuthenticationHandler<AuthenticationSchemeOptions>(options, logger, encoder)
    {
        protected override Task<AuthenticateResult> HandleAuthenticateAsync()
        {
            if (this.Request.Headers.TryGetValue(UserHeader, out StringValues userHeader) &&
                !StringValues.IsNullOrEmpty(userHeader))
            {
                Claim[] claims = [new(ClaimTypes.NameIdentifier, userHeader.ToString())];
                var identity = new ClaimsIdentity(claims, this.Scheme.Name);
                var principal = new ClaimsPrincipal(identity);
                var ticket = new AuthenticationTicket(principal, this.Scheme.Name);
                return Task.FromResult(AuthenticateResult.Success(ticket));
            }

            return Task.FromResult(AuthenticateResult.NoResult());
        }
    }

    private sealed class CountingHeaderIsolationKeyProvider : AgentIsolationKeyProvider
    {
        private int _callCount;

        public int CallCount => this._callCount;

        public override ValueTask<string?> GetIsolationKeyAsync(
            AgentIsolationContext context,
            CancellationToken cancellationToken = default)
        {
            Interlocked.Increment(ref this._callCount);
            string? value = context.GetHttpContext()?.Request.Headers[UserHeader].ToString();
            return new ValueTask<string?>(string.IsNullOrEmpty(value) ? null : value);
        }
    }

    private sealed class TurnCountingAgent(string? name) : AIAgent
    {
        public override string? Name => name;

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
