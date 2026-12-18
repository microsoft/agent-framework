// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Net;
using System.Net.Http;
using System.Security.Claims;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Microsoft.Extensions.Primitives;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>
/// Verifies caller isolation for response state and for conversation storage accessed through the Responses API.
/// </summary>
public sealed class OpenAIResponsesIsolationTests : IAsyncDisposable
{
    private const string AgentName = "test-agent";
    private const string UserHeader = "X-Test-User";
    private const string Alice = "alice";
    private const string Bob = "bob";

    private WebApplication? _app;
    private HttpClient? _httpClient;
    private readonly ConcurrentQueue<AgentSessionStoreKey> _recordedSaveKeys = new();

    [Fact]
    public async Task ResponseState_IsAccessibleOnlyToItsOwnerAsync()
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync();
        string responseId = await CreateResponseAsync(client, Alice);

        // Act
        using HttpResponseMessage bobGet = await SendAsync(
            client,
            HttpMethod.Get,
            Bob,
            $"/{AgentName}/v1/responses/{responseId}");
        using HttpResponseMessage bobListItems = await SendAsync(
            client,
            HttpMethod.Get,
            Bob,
            $"/{AgentName}/v1/responses/{responseId}/input_items");
        using HttpResponseMessage bobDelete = await SendAsync(
            client,
            HttpMethod.Delete,
            Bob,
            $"/{AgentName}/v1/responses/{responseId}");
        using HttpResponseMessage bobCancel = await SendAsync(
            client,
            HttpMethod.Post,
            Bob,
            $"/{AgentName}/v1/responses/{responseId}/cancel");
        using HttpResponseMessage bobStream = await SendAsync(
            client,
            HttpMethod.Get,
            Bob,
            $"/{AgentName}/v1/responses/{responseId}?stream=true");

        // Assert
        Assert.Equal(HttpStatusCode.NotFound, bobGet.StatusCode);
        Assert.Equal(HttpStatusCode.NotFound, bobListItems.StatusCode);
        Assert.Equal(HttpStatusCode.NotFound, bobDelete.StatusCode);
        Assert.Equal(HttpStatusCode.BadRequest, bobCancel.StatusCode);
        Assert.Contains(
            $"Response '{responseId}' not found.",
            await bobCancel.Content.ReadAsStringAsync(),
            StringComparison.Ordinal);
        Assert.DoesNotContain(
            responseId,
            await bobStream.Content.ReadAsStringAsync(),
            StringComparison.Ordinal);

        using HttpResponseMessage aliceGet = await SendAsync(
            client,
            HttpMethod.Get,
            Alice,
            $"/{AgentName}/v1/responses/{responseId}");
        Assert.Equal(HttpStatusCode.OK, aliceGet.StatusCode);
        Assert.DoesNotContain("::", responseId, StringComparison.Ordinal);
    }

    [Fact]
    public async Task StreamingResponseState_IsAccessibleOnlyToItsOwnerAsync()
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync();
        string body = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Stream this response",
            stream = true
        });

        // Act
        using HttpResponseMessage aliceCreate = await SendAsync(
            client,
            HttpMethod.Post,
            Alice,
            $"/{AgentName}/v1/responses",
            body);
        aliceCreate.EnsureSuccessStatusCode();
        string responseId = GetResponseIdFromSse(await aliceCreate.Content.ReadAsStringAsync());

        using HttpResponseMessage bobGet = await SendAsync(
            client,
            HttpMethod.Get,
            Bob,
            $"/{AgentName}/v1/responses/{responseId}");
        using HttpResponseMessage aliceGet = await SendAsync(
            client,
            HttpMethod.Get,
            Alice,
            $"/{AgentName}/v1/responses/{responseId}");

        // Assert
        Assert.DoesNotContain("::", responseId, StringComparison.Ordinal);
        Assert.Equal(HttpStatusCode.NotFound, bobGet.StatusCode);
        Assert.Equal(HttpStatusCode.OK, aliceGet.StatusCode);
    }

    [Fact]
    public async Task RegisteredResponseService_IsCallerScopedAsync()
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync(mapRegisteredResponseService: true);
        string responseId = await CreateResponseAsync(client, Alice, "/v1/responses");

        // Act
        using HttpResponseMessage bobGet = await SendAsync(
            client,
            HttpMethod.Get,
            Bob,
            $"/v1/responses/{responseId}");
        using HttpResponseMessage aliceGet = await SendAsync(
            client,
            HttpMethod.Get,
            Alice,
            $"/v1/responses/{responseId}");

        // Assert
        Assert.Equal(HttpStatusCode.NotFound, bobGet.StatusCode);
        Assert.Equal(HttpStatusCode.OK, aliceGet.StatusCode);
    }

    [Fact]
    public async Task ConversationReference_IsScopedForResponsesAsync()
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync();
        string conversationId = await CreateConversationAsync(client, Alice);

        // Act - the owner uses the public conversation ID.
        using HttpResponseMessage aliceCreate = await CreateResponseForConversationAsync(
            client,
            Alice,
            conversationId,
            "Alice's message");

        // Assert - the Responses API resolves the owner's scoped storage entry.
        Assert.Equal(HttpStatusCode.OK, aliceCreate.StatusCode);
        using JsonDocument aliceItems = await GetJsonAsync(
            client,
            Alice,
            $"/v1/conversations/{conversationId}/items");
        Assert.Contains("Alice's message", aliceItems.RootElement.GetRawText(), StringComparison.Ordinal);

        // Act - another caller cannot use either the public ID or a derived internal storage ID.
        using HttpResponseMessage bobBareId = await CreateResponseForConversationAsync(
            client,
            Bob,
            conversationId,
            "Bob's message");
        using HttpResponseMessage bobScopedId = await CreateResponseForConversationAsync(
            client,
            Bob,
            $"{Alice}::{conversationId}",
            "Bob's crafted message");

        // Assert
        Assert.Equal(HttpStatusCode.NotFound, bobBareId.StatusCode);
        Assert.Equal(HttpStatusCode.NotFound, bobScopedId.StatusCode);

        using JsonDocument unchangedAliceItems = await GetJsonAsync(
            client,
            Alice,
            $"/v1/conversations/{conversationId}/items");
        string serializedItems = unchangedAliceItems.RootElement.GetRawText();
        Assert.DoesNotContain("Bob's message", serializedItems, StringComparison.Ordinal);
        Assert.DoesNotContain("Bob's crafted message", serializedItems, StringComparison.Ordinal);
    }

    [Fact]
    public async Task BackgroundResponse_UsesCapturedConversationStorageIdAsync()
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync();
        string conversationId = await CreateConversationAsync(client, Alice);
        string requestBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            conversation = conversationId,
            input = "Background message",
            background = true,
            stream = false
        });

        // Act
        using HttpResponseMessage createResponse = await SendAsync(
            client,
            HttpMethod.Post,
            Alice,
            $"/{AgentName}/v1/responses",
            requestBody);
        createResponse.EnsureSuccessStatusCode();

        using JsonDocument created = JsonDocument.Parse(await createResponse.Content.ReadAsStringAsync());
        string responseId = created.RootElement.GetProperty("id").GetString()!;
        await WaitForResponseCompletionAsync(client, Alice, responseId);

        // Assert
        using JsonDocument items = await GetJsonAsync(
            client,
            Alice,
            $"/v1/conversations/{conversationId}/items");
        Assert.Contains("Background message", items.RootElement.GetRawText(), StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task BackgroundResponse_WithSessionStore_PreservesCallerIsolationAsync(
        bool mapRegisteredResponseService)
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync(
            mapRegisteredResponseService,
            withSessionStore: true);
        string requestBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Background session message",
            background = true,
            stream = false
        });

        // Act
        using HttpResponseMessage createResponse = await SendAsync(
            client,
            HttpMethod.Post,
            Alice,
            mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses",
            requestBody);
        createResponse.EnsureSuccessStatusCode();

        using JsonDocument created = JsonDocument.Parse(await createResponse.Content.ReadAsStringAsync());
        string responseId = created.RootElement.GetProperty("id").GetString()!;

        // Assert
        await WaitForResponseCompletionAsync(
            client,
            Alice,
            responseId,
            mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses");
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task BackgroundResponse_SavesSessionWithAgentAndCallerPartitionsAsync(
        bool mapRegisteredResponseService)
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync(
            mapRegisteredResponseService,
            withSessionStore: true,
            recordSessionKeys: true);
        string requestBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Background session message",
            background = true,
            stream = false
        });

        // Act
        using HttpResponseMessage createResponse = await SendAsync(
            client,
            HttpMethod.Post,
            Alice,
            mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses",
            requestBody);
        createResponse.EnsureSuccessStatusCode();

        using JsonDocument created = JsonDocument.Parse(await createResponse.Content.ReadAsStringAsync());
        string responseId = created.RootElement.GetProperty("id").GetString()!;

        // Assert
        await WaitForResponseCompletionAsync(
            client,
            Alice,
            responseId,
            mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses");
        Assert.NotEmpty(this._recordedSaveKeys);
        Assert.All(this._recordedSaveKeys, key =>
        {
            Assert.Equal(AgentName, key.Partitions![AgentSessionStoreKey.AgentIdPartitionName]);
            Assert.Equal(Alice, key.Partitions![IsolationKeyScopedAgentSessionStore.IsolationPartitionName]);
        });
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MissingIsolationKey_FailsClosedAsync(bool mapRegisteredResponseService)
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync(mapRegisteredResponseService);
        string body = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Unauthenticated message",
            stream = false
        });

        // Act & Assert
        await Assert.ThrowsAnyAsync<Exception>(async () =>
        {
            using HttpResponseMessage response = await SendAsync(
                client,
                HttpMethod.Post,
                principal: null,
                mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses",
                body);
            response.EnsureSuccessStatusCode();
        });
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MissingIsolationKey_StreamingAndControlEndpoints_FailClosedAsync(bool mapRegisteredResponseService)
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync(mapRegisteredResponseService);
        string responsesPath = mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses";
        string responseId = await CreateResponseAsync(client, Alice, responsesPath);
        string streamBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Unauthenticated streaming message",
            stream = true
        });

        // Act & Assert - streaming creation, cancel, and input item listing must fail closed before streaming or masking as 400/404.
        await Assert.ThrowsAsync<InvalidOperationException>(() =>
            SendAsync(client, HttpMethod.Post, principal: null, responsesPath, streamBody));
        await Assert.ThrowsAsync<InvalidOperationException>(() =>
            SendAsync(client, HttpMethod.Post, principal: null, $"{responsesPath}/{responseId}/cancel"));
        await Assert.ThrowsAsync<InvalidOperationException>(() =>
            SendAsync(client, HttpMethod.Get, principal: null, $"{responsesPath}/{responseId}/input_items"));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ClaimsBasedIsolation_WithoutHttpContextAccessor_IsolatesResponsesConversationsAndBackgroundSessionsAsync(
        bool mapRegisteredResponseService)
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync(
            mapRegisteredResponseService,
            withSessionStore: true,
            recordSessionKeys: true,
            useClaimsBasedIsolation: true);
        string responsesPath = mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses";
        string conversationId = await CreateConversationAsync(client, Alice);
        string requestBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            conversation = conversationId,
            input = "Claims-isolated background turn",
            background = true,
            stream = false
        });

        // Act
        using HttpResponseMessage createResponse = await SendAsync(client, HttpMethod.Post, Alice, responsesPath, requestBody);
        createResponse.EnsureSuccessStatusCode();
        using JsonDocument created = JsonDocument.Parse(await createResponse.Content.ReadAsStringAsync());
        string responseId = created.RootElement.GetProperty("id").GetString()!;
        await WaitForResponseCompletionAsync(client, Alice, responseId, responsesPath);

        using HttpResponseMessage bobGet = await SendAsync(client, HttpMethod.Get, Bob, $"{responsesPath}/{responseId}");

        // Assert
        Assert.Null(this._app!.Services.GetService<IHttpContextAccessor>());
        Assert.Equal(HttpStatusCode.NotFound, bobGet.StatusCode);
        Assert.NotEmpty(this._recordedSaveKeys);
        Assert.All(this._recordedSaveKeys, key =>
        {
            Assert.Equal(AgentName, key.Partitions![AgentSessionStoreKey.AgentIdPartitionName]);
            Assert.Equal(Alice, key.Partitions![IsolationKeyScopedAgentSessionStore.IsolationPartitionName]);
        });
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ScopedIsolationKeyProvider_WorksUnderScopeValidationAndRunsOncePerBackgroundRequestAsync(
        bool mapRegisteredResponseService)
    {
        // Arrange
        int constructionCount = 0;
        int resolutionCount = 0;
        HttpClient client = await this.CreateTestServerAsync(
            mapRegisteredResponseService,
            withSessionStore: true,
            recordSessionKeys: true,
            configureScopedProvider: services => services.AddScoped<IsolationKeyProvider>(_ =>
            {
                Interlocked.Increment(ref constructionCount);
                return new CountingHeaderIsolationKeyProvider(() => Interlocked.Increment(ref resolutionCount));
            }));
        string responsesPath = mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses";
        string requestBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Scoped provider background turn",
            background = true,
            stream = false
        });

        // Act
        using HttpResponseMessage createResponse = await SendAsync(client, HttpMethod.Post, Alice, responsesPath, requestBody);
        createResponse.EnsureSuccessStatusCode();
        using JsonDocument created = JsonDocument.Parse(await createResponse.Content.ReadAsStringAsync());
        string responseId = created.RootElement.GetProperty("id").GetString()!;

        int constructionsAfterCreate = Volatile.Read(ref constructionCount);
        int resolutionsAfterCreate = Volatile.Read(ref resolutionCount);
        await WaitForResponseCompletionAsync(client, Alice, responseId, responsesPath);

        // Assert - POST resolved the scoped provider once; detached background execution never constructed another instance.
        Assert.Equal(1, constructionsAfterCreate);
        Assert.Equal(1, resolutionsAfterCreate);
        Assert.NotEmpty(this._recordedSaveKeys);
        Assert.All(this._recordedSaveKeys, key =>
            Assert.Equal(Alice, key.Partitions![IsolationKeyScopedAgentSessionStore.IsolationPartitionName]));
    }

    [Theory]
    [InlineData(ServiceLifetime.Singleton)]
    [InlineData(ServiceLifetime.Scoped)]
    [InlineData(ServiceLifetime.Transient)]
    public async Task DirectDIResponsesService_EnforcesRegisteredIsolationKeyProviderAsync(ServiceLifetime providerLifetime)
    {
        // Arrange - direct internal DI calls to IResponsesService without passing ResolvedIsolationKey must still isolate and fail closed.
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.Host.UseDefaultServiceProvider(options =>
        {
            options.ValidateScopes = true;
            options.ValidateOnBuild = true;
        });

        string? currentKey = Alice;
        builder.Services.AddKeyedSingleton<IChatClient>(
            "chat-client",
            new TestHelpers.SimpleMockChatClient("Hello from direct DI"));
        builder.AddChatClientAgent(AgentName, "You are helpful.", chatClientServiceKey: "chat-client")
            .WithInMemorySessionStore();
        builder.Services.Add(new ServiceDescriptor(
            typeof(IsolationKeyProvider),
            _ => new DelegateIsolationKeyProvider(() => currentKey),
            providerLifetime));
        builder.AddOpenAIResponses();

        await using WebApplication app = builder.Build();
        IResponsesService service = app.Services.GetRequiredService<IResponsesService>();
        var request = new Responses.Models.CreateResponse
        {
            Metadata = new() { ["entity_id"] = AgentName },
            Input = Responses.Models.ResponseInput.FromText("hi"),
            Stream = false
        };

        // Act - create as Alice, read as Alice and Bob, then verify missing key fails closed.
        Responses.Models.Response created = await service.CreateResponseAsync(request);
        Responses.Models.Response? aliceResponse = await service.GetResponseAsync(created.Id);
        currentKey = Bob;
        Responses.Models.Response? bobResponse = await service.GetResponseAsync(created.Id);
        currentKey = null;

        // Assert
        Assert.NotNull(aliceResponse);
        Assert.Null(bobResponse);
        await Assert.ThrowsAsync<InvalidOperationException>(() => service.CreateResponseAsync(request));
    }

    [Fact]
    public async Task WithoutIsolationKeyProvider_ResponsesRemainSharedAsync()
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync(withIsolation: false);
        string responseId = await CreateResponseAsync(client, Alice);

        // Act
        using HttpResponseMessage bobGet = await SendAsync(
            client,
            HttpMethod.Get,
            Bob,
            $"/{AgentName}/v1/responses/{responseId}");

        // Assert
        Assert.Equal(HttpStatusCode.OK, bobGet.StatusCode);
    }

    private static async Task<string> CreateConversationAsync(HttpClient client, string principal)
    {
        string body = JsonSerializer.Serialize(new { metadata = new { agent_id = AgentName } });
        using HttpResponseMessage response = await SendAsync(
            client,
            HttpMethod.Post,
            principal,
            "/v1/conversations",
            body);
        response.EnsureSuccessStatusCode();

        using JsonDocument document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        return document.RootElement.GetProperty("id").GetString()!;
    }

    private static async Task<string> CreateResponseAsync(
        HttpClient client,
        string principal,
        string responsesPath = $"/{AgentName}/v1/responses")
    {
        string body = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "What is the capital of France?",
            stream = false
        });

        using HttpResponseMessage response = await SendAsync(
            client,
            HttpMethod.Post,
            principal,
            responsesPath,
            body);
        response.EnsureSuccessStatusCode();

        using JsonDocument document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        return document.RootElement.GetProperty("id").GetString()!;
    }

    private static Task<HttpResponseMessage> CreateResponseForConversationAsync(
        HttpClient client,
        string principal,
        string conversationId,
        string input)
    {
        string body = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            conversation = conversationId,
            input,
            stream = false
        });

        return SendAsync(client, HttpMethod.Post, principal, $"/{AgentName}/v1/responses", body);
    }

    private static async Task WaitForResponseCompletionAsync(
        HttpClient client,
        string principal,
        string responseId,
        string responsesPath = $"/{AgentName}/v1/responses")
    {
        for (int attempt = 0; attempt < 100; attempt++)
        {
            using JsonDocument response = await GetJsonAsync(
                client,
                principal,
                $"{responsesPath}/{responseId}");
            string? status = response.RootElement.GetProperty("status").GetString();

            if (status == "completed")
            {
                return;
            }

            if (status is "failed" or "cancelled" or "incomplete")
            {
                throw new InvalidOperationException($"Background response entered terminal status '{status}'.");
            }

            await Task.Delay(TimeSpan.FromMilliseconds(20));
        }

        throw new TimeoutException("Background response did not complete.");
    }

    private static string GetResponseIdFromSse(string content)
    {
        foreach (string line in content.Split('\n'))
        {
            if (!line.StartsWith("data: ", StringComparison.Ordinal))
            {
                continue;
            }

            using JsonDocument data = JsonDocument.Parse(line.Substring("data: ".Length));
            if (data.RootElement.GetProperty("type").GetString() == "response.created")
            {
                return data.RootElement.GetProperty("response").GetProperty("id").GetString()!;
            }
        }

        throw new InvalidOperationException("The stream did not contain a response.created event.");
    }

    private static async Task<JsonDocument> GetJsonAsync(
        HttpClient client,
        string principal,
        string path)
    {
        using HttpResponseMessage response = await SendAsync(client, HttpMethod.Get, principal, path);
        response.EnsureSuccessStatusCode();
        return JsonDocument.Parse(await response.Content.ReadAsStringAsync());
    }

    private static async Task<HttpResponseMessage> SendAsync(
        HttpClient client,
        HttpMethod method,
        string? principal,
        string path,
        string? body = null)
    {
        using var request = new HttpRequestMessage(method, new Uri(path, UriKind.Relative));
        if (principal is not null)
        {
            request.Headers.Add(UserHeader, principal);
        }

        if (body is not null)
        {
            request.Content = new StringContent(body, Encoding.UTF8, "application/json");
        }

        return await client.SendAsync(request);
    }

    private async Task<HttpClient> CreateTestServerAsync(
        bool mapRegisteredResponseService = false,
        bool withIsolation = true,
        bool withSessionStore = false,
        bool recordSessionKeys = false,
        bool useClaimsBasedIsolation = false,
        Action<IServiceCollection>? configureScopedProvider = null)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Host.UseDefaultServiceProvider(options =>
        {
            options.ValidateScopes = true;
            options.ValidateOnBuild = true;
        });

        builder.Services.AddKeyedSingleton<IChatClient>(
            "chat-client",
            new TestHelpers.SimpleMockChatClient("The capital of France is Paris."));
        var agentBuilder = builder.AddChatClientAgent(
            AgentName,
            "You are a helpful assistant.",
            chatClientServiceKey: "chat-client");
        if (withSessionStore)
        {
            if (recordSessionKeys)
            {
                agentBuilder.WithSessionStore(
                    (_, _) => new RecordingAgentSessionStore(new InMemoryAgentSessionStore(), this._recordedSaveKeys));
            }
            else
            {
                agentBuilder.WithInMemorySessionStore();
            }
        }

        if (configureScopedProvider is not null)
        {
            configureScopedProvider(builder.Services);
        }
        else if (withIsolation && useClaimsBasedIsolation)
        {
            builder.Services
                .AddAuthentication("Test")
                .AddScheme<AuthenticationSchemeOptions, TestAuthenticationHandler>("Test", _ => { });
            builder.Services.UseClaimsBasedAgentIsolation();
        }
        else if (withIsolation)
        {
            builder.Services.AddSingleton<IsolationKeyProvider, HeaderAgentIsolationKeyProvider>();
        }
        builder.AddOpenAIConversations();
        builder.AddOpenAIResponses();

        this._app = builder.Build();

        if (withIsolation && useClaimsBasedIsolation)
        {
            this._app.UseAuthentication();
        }

        AIAgent agent = this._app.Services.GetRequiredKeyedService<AIAgent>(AgentName);
        this._app.MapOpenAIConversations();
        if (mapRegisteredResponseService)
        {
            this._app.MapOpenAIResponses();
        }
        else
        {
            this._app.MapOpenAIResponses(agent);
        }

        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");

        this._httpClient = testServer.CreateClient();
        return this._httpClient;
    }

    public async ValueTask DisposeAsync()
    {
        this._httpClient?.Dispose();

        if (this._app is not null)
        {
            await this._app.DisposeAsync();
        }

        GC.SuppressFinalize(this);
    }

    private sealed class HeaderAgentIsolationKeyProvider : IsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(
            IsolationKeyContext context,
            CancellationToken cancellationToken = default)
        {
            string? key = context.GetHttpContext()?.Request.Headers[UserHeader].ToString();
            return new ValueTask<string?>(string.IsNullOrEmpty(key) ? null : key);
        }
    }

    private sealed class CountingHeaderIsolationKeyProvider(Action onResolve) : IsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(
            IsolationKeyContext context,
            CancellationToken cancellationToken = default)
        {
            onResolve();
            string? key = context.GetHttpContext()?.Request.Headers[UserHeader].ToString();
            return new ValueTask<string?>(string.IsNullOrEmpty(key) ? null : key);
        }
    }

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

    private sealed class DelegateIsolationKeyProvider(Func<string?> keyFactory) : IsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(
            IsolationKeyContext context,
            CancellationToken cancellationToken = default)
            => new(keyFactory());
    }

    private sealed class RecordingAgentSessionStore(AgentSessionStore innerStore, ConcurrentQueue<AgentSessionStoreKey> saveKeys)
        : DelegatingAgentSessionStore(innerStore)
    {
        public override ValueTask SaveSessionAsync(AIAgent agent, AgentSessionStoreKey key, AgentSession session, CancellationToken cancellationToken = default)
        {
            saveKeys.Enqueue(key);
            return base.SaveSessionAsync(agent, key, session, cancellationToken);
        }
    }
}
