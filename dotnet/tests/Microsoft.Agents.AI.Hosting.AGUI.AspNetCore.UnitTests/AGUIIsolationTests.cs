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
/// Verifies claims-based and explicit-context caller isolation for AG-UI endpoints without <see cref="IHttpContextAccessor"/>.
/// </summary>
public sealed class AGUIIsolationTests : IAsyncDisposable
{
    private const string TestAuthenticationScheme = "Test";
    private const string UserHeader = "X-Test-User";

    private WebApplication? _app;
    private HttpClient? _client;

    [Fact]
    public async Task MapAGUIServer_WithClaimsBasedIsolation_WithoutHttpContextAccessor_IsolatesSessionsPerCallerAsync()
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

        // Act
        string aliceTurn1 = await this.PostRunAsync("/ag-ui", "shared-thread", user: "alice");
        string aliceTurn2 = await this.PostRunAsync("/ag-ui", "shared-thread", user: "alice");
        string bobTurn1 = await this.PostRunAsync("/ag-ui", "shared-thread", user: "bob");

        // Assert
        Assert.Null(this._app!.Services.GetService<IHttpContextAccessor>());
        Assert.Contains("turn 1", aliceTurn1, StringComparison.Ordinal);
        Assert.Contains("turn 2", aliceTurn2, StringComparison.Ordinal);
        Assert.Contains("turn 1", bobTurn1, StringComparison.Ordinal);
    }

    [Fact]
    public async Task MapAGUIServer_WithClaimsBasedIsolation_UnauthenticatedCallerFailsClosedAsync()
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
        await Assert.ThrowsAsync<InvalidOperationException>(() => this.SendRunAsync("/ag-ui", "shared-thread", user: null));
    }

    [Fact]
    public async Task MapAGUIServer_CustomProvider_ReceivesExplicitContextOncePerRequestAsync()
    {
        // Arrange
        var provider = new CapturingIsolationKeyProvider();
        await this.StartAsync(
            services =>
            {
                services
                    .AddAuthentication(TestAuthenticationScheme)
                    .AddScheme<AuthenticationSchemeOptions, TestAuthenticationHandler>(TestAuthenticationScheme, _ => { });
                services.AddSingleton<IsolationKeyProvider>(provider);
                services.AddAIAgent("assistant", (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore();
            },
            app =>
            {
                app.UseAuthentication();
                app.MapAGUIServer("assistant", "/ag-ui");
            });

        // Act
        string response = await this.PostRunAsync("/ag-ui", "thread-1", user: "alice");

        // Assert
        Assert.Contains("turn 1", response, StringComparison.Ordinal);
        Assert.Equal(1, provider.CallCount);
        Assert.NotNull(provider.LastContext);
        Assert.NotNull(provider.LastContext!.User);
        Assert.NotNull(provider.LastContext.Services);
        Assert.NotNull(provider.LastContext.GetHttpContext());
    }

    [Fact]
    public async Task MapAGUIServer_DisableIsolationKeyProvider_DoesNotInvokeProviderAsync()
    {
        // Arrange
        var provider = new CapturingIsolationKeyProvider();
        await this.StartAsync(
            services =>
            {
                services.AddSingleton<IsolationKeyProvider>(provider);
                services.AddAIAgent("assistant", (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore(configureIsolation: o => o.DisableIsolationKeyProvider = true);
            },
            app => app.MapAGUIServer("assistant", "/ag-ui"));

        // Act
        string response = await this.PostRunAsync("/ag-ui", "thread-1", user: null);

        // Assert
        Assert.Contains("turn 1", response, StringComparison.Ordinal);
        Assert.Equal(0, provider.CallCount);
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

    private async Task<string> PostRunAsync(string path, string threadId, string? user)
    {
        using HttpResponseMessage response = await this.SendRunAsync(path, threadId, user);
        response.EnsureSuccessStatusCode();
        return await response.Content.ReadAsStringAsync();
    }

    private async Task<HttpResponseMessage> SendRunAsync(string path, string threadId, string? user)
    {
        string json = $$$"""
            {"threadId":"{{{threadId}}}","runId":"{{{Guid.NewGuid():N}}}","messages":[{"id":"m1","role":"user","content":"hi"}],"tools":[],"context":[],"state":{}}
            """;
        using HttpRequestMessage request = new(HttpMethod.Post, new Uri(path, UriKind.Relative))
        {
            Content = new StringContent(json, Encoding.UTF8, "application/json"),
        };
        if (user is not null)
        {
            request.Headers.Add(UserHeader, user);
        }

        return await this._client!.SendAsync(request);
    }

    private sealed class CapturingIsolationKeyProvider : IsolationKeyProvider
    {
        public int CallCount { get; private set; }

        public IsolationKeyContext? LastContext { get; private set; }

        public override ValueTask<string?> GetIsolationKeyAsync(
            IsolationKeyContext context,
            CancellationToken cancellationToken = default)
        {
            this.CallCount++;
            this.LastContext = context;
            return new(context.User?.FindFirst(ClaimTypes.NameIdentifier)?.Value);
        }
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
                var identity = new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, userHeader.ToString())], this.Scheme.Name);
                var principal = new ClaimsPrincipal(identity);
                return Task.FromResult(AuthenticateResult.Success(new AuthenticationTicket(principal, this.Scheme.Name)));
            }

            return Task.FromResult(AuthenticateResult.NoResult());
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
                if (session.StateBag.TryGetValue("turn", out string? previousTurn) && previousTurn is not null)
                {
                    turn = int.Parse(previousTurn, CultureInfo.InvariantCulture) + 1;
                }

                session.StateBag.SetValue("turn", turn.ToString(CultureInfo.InvariantCulture));
            }

            await Task.Yield();
            yield return new AgentResponseUpdate(ChatRole.Assistant, $"turn {turn}");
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
}
