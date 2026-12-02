// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Security.Claims;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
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
    public async Task BackgroundResponse_WithNestedIsolationStore_PreservesCallerIsolationAsync(
        bool mapRegisteredResponseService)
    {
        // Arrange
        HttpClient client = await this.CreateTestServerAsync(
            mapRegisteredResponseService,
            withSessionStore: true,
            nestIsolationStore: true);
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

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ClaimsBasedIsolation_WithoutHttpContextAccessor_IsolatesForegroundBackgroundAndApprovalSessionsAsync(
        bool mapRegisteredResponseService)
    {
        // Arrange - deliberately omit AddHttpContextAccessor() to verify explicit claims propagation.
        HttpClient client = await this.CreateClaimsBasedApprovalTestServerAsync(mapRegisteredResponseService);
        string responsesPath = mapRegisteredResponseService ? "/v1/responses" : $"/{AgentName}/v1/responses";

        // Verify IHttpContextAccessor is not registered.
        Assert.Null(this._app!.Services.GetService<IHttpContextAccessor>());

        // Act - Alice initiates an approval-required turn.
        string initialBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Run protected action",
            stream = false
        });
        using HttpResponseMessage aliceInitial = await SendAsync(client, HttpMethod.Post, Alice, responsesPath, initialBody);
        aliceInitial.EnsureSuccessStatusCode();
        using JsonDocument initialDoc = JsonDocument.Parse(await aliceInitial.Content.ReadAsStringAsync());
        string responseId = initialDoc.RootElement.GetProperty("id").GetString()!;

        // Bob cannot read Alice's response or approve Alice's pending request.
        using HttpResponseMessage bobGet = await SendAsync(client, HttpMethod.Get, Bob, $"{responsesPath}/{responseId}");
        Assert.Equal(HttpStatusCode.NotFound, bobGet.StatusCode);

        string approvalBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            previous_response_id = responseId,
            stream = false,
            input = new object[]
            {
                new
                {
                    type = "message",
                    role = "user",
                    content = new object[]
                    {
                        new
                        {
                            type = "function_approval_response",
                            request_id = "req-1",
                            approved = true,
                            function_call = new
                            {
                                id = "call-1",
                                name = "protected_action",
                                arguments = new { }
                            }
                        }
                    }
                }
            }
        });

        using HttpResponseMessage bobApproval = await SendAsync(client, HttpMethod.Post, Bob, responsesPath, approvalBody);
        Assert.Equal(HttpStatusCode.BadRequest, bobApproval.StatusCode);

        // Alice can validate and complete her own pending approval without IHttpContextAccessor.
        using HttpResponseMessage aliceApproval = await SendAsync(client, HttpMethod.Post, Alice, responsesPath, approvalBody);
        aliceApproval.EnsureSuccessStatusCode();

        // Background execution with session persistence also succeeds without IHttpContextAccessor.
        string backgroundBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Run background turn",
            background = true,
            stream = false
        });
        using HttpResponseMessage backgroundCreate = await SendAsync(client, HttpMethod.Post, Alice, responsesPath, backgroundBody);
        backgroundCreate.EnsureSuccessStatusCode();
        using JsonDocument backgroundDoc = JsonDocument.Parse(await backgroundCreate.Content.ReadAsStringAsync());
        string backgroundResponseId = backgroundDoc.RootElement.GetProperty("id").GetString()!;
        await WaitForResponseCompletionAsync(client, Alice, backgroundResponseId, responsesPath);
    }

    [Fact]
    public async Task PerAgentSessionStoreIsolation_WithoutGlobalProvider_IsolatesApprovalSessionsAsync()
    {
        // Arrange - agent wraps its session store in IsolationKeyScopedAgentSessionStore directly with no global DI provider.
        const string TestAuthScheme = "Test";
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Services
            .AddAuthentication(TestAuthScheme)
            .AddScheme<AuthenticationSchemeOptions, ClaimsTestAuthenticationHandler>(TestAuthScheme, _ => { });
        builder.Services.AddKeyedSingleton<IChatClient>("chat-client", new ApprovalTestChatClient());
        builder.AddAIAgent(AgentName, "You are a helpful assistant.", chatClientServiceKey: "chat-client")
            .WithSessionStore(
                (_, _) => new IsolationKeyScopedAgentSessionStore(
                    new InMemoryAgentSessionStore(),
                    new ClaimsIdentityAgentIsolationKeyProvider()),
                withIsolation: false);
        builder.AddOpenAIResponses();

        this._app = builder.Build();
        this._app.UseAuthentication();
        this._app.MapOpenAIResponses();
        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");
        this._httpClient = testServer.CreateClient();

        Assert.Null(this._app.Services.GetService<AgentIsolationKeyProvider>());
        Assert.Null(this._app.Services.GetService<IHttpContextAccessor>());

        // Act - Alice triggers an approval-required turn; Bob cannot approve it, Alice can.
        string initialBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            input = "Run protected action",
            stream = false
        });
        using HttpResponseMessage aliceInitial = await SendAsync(this._httpClient, HttpMethod.Post, Alice, "/v1/responses", initialBody);
        aliceInitial.EnsureSuccessStatusCode();
        using JsonDocument initialDoc = JsonDocument.Parse(await aliceInitial.Content.ReadAsStringAsync());
        string responseId = initialDoc.RootElement.GetProperty("id").GetString()!;

        string approvalBody = JsonSerializer.Serialize(new
        {
            metadata = new { entity_id = AgentName },
            previous_response_id = responseId,
            stream = false,
            input = new object[]
            {
                new
                {
                    type = "message",
                    role = "user",
                    content = new object[]
                    {
                        new
                        {
                            type = "function_approval_response",
                            request_id = "req-1",
                            approved = true,
                            function_call = new
                            {
                                id = "call-1",
                                name = "protected_action",
                                arguments = new { }
                            }
                        }
                    }
                }
            }
        });

        using HttpResponseMessage bobApproval = await SendAsync(this._httpClient, HttpMethod.Post, Bob, "/v1/responses", approvalBody);
        using HttpResponseMessage aliceApproval = await SendAsync(this._httpClient, HttpMethod.Post, Alice, "/v1/responses", approvalBody);

        // Assert
        Assert.Equal(HttpStatusCode.BadRequest, bobApproval.StatusCode);
        Assert.Equal(HttpStatusCode.OK, aliceApproval.StatusCode);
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
        bool nestIsolationStore = false)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        builder.Services.AddKeyedSingleton<IChatClient>(
            "chat-client",
            new TestHelpers.SimpleMockChatClient("The capital of France is Paris."));
        var agentBuilder = builder.AddAIAgent(
            AgentName,
            "You are a helpful assistant.",
            chatClientServiceKey: "chat-client");
        if (withSessionStore)
        {
            if (nestIsolationStore)
            {
                agentBuilder.WithSessionStore(
                    (services, _) => new TestDelegatingAgentSessionStore(
                        new IsolationKeyScopedAgentSessionStore(
                            new InMemoryAgentSessionStore(),
                            services.GetRequiredService<AgentIsolationKeyProvider>())));
            }
            else
            {
                agentBuilder.WithInMemorySessionStore();
            }
        }

        if (withIsolation)
        {
            builder.Services.AddSingleton<AgentIsolationKeyProvider, HeaderAgentIsolationKeyProvider>();
        }
        builder.AddOpenAIConversations();
        builder.AddOpenAIResponses();

        this._app = builder.Build();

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

    private async Task<HttpClient> CreateClaimsBasedApprovalTestServerAsync(bool mapRegisteredResponseService)
    {
        const string TestAuthScheme = "Test";
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        builder.Services
            .AddAuthentication(TestAuthScheme)
            .AddScheme<AuthenticationSchemeOptions, ClaimsTestAuthenticationHandler>(TestAuthScheme, _ => { });
        builder.Services.UseClaimsBasedAgentIsolation();

        builder.Services.AddKeyedSingleton<IChatClient>(
            "chat-client",
            new ApprovalTestChatClient());
        builder.AddAIAgent(
            AgentName,
            "You are a helpful assistant.",
            chatClientServiceKey: "chat-client")
            .WithInMemorySessionStore();

        builder.AddOpenAIConversations();
        builder.AddOpenAIResponses();

        this._app = builder.Build();
        this._app.UseAuthentication();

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

    private sealed class ClaimsTestAuthenticationHandler(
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

    private sealed class ApprovalTestChatClient : IChatClient
    {
        public Task<ChatResponse> GetResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            CancellationToken cancellationToken = default)
            => Task.FromResult(new ChatResponse(new ChatMessage(ChatRole.Assistant, "Approved")));

        public async IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            [System.Runtime.CompilerServices.EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            await Task.Yield();
            bool hasApprovalResponse = false;
            bool isProtectedRequest = false;
            foreach (ChatMessage message in messages)
            {
                foreach (AIContent content in message.Contents)
                {
#pragma warning disable MEAI001
                    if (content is ToolApprovalResponseContent)
                    {
                        hasApprovalResponse = true;
                    }
#pragma warning restore MEAI001
                    else if (content is TextContent text && text.Text.Contains("protected action", StringComparison.OrdinalIgnoreCase))
                    {
                        isProtectedRequest = true;
                    }
                }
            }

            if (isProtectedRequest && !hasApprovalResponse)
            {
#pragma warning disable MEAI001
                var approvalRequest = new ToolApprovalRequestContent("req-1", new FunctionCallContent("call-1", "protected_action"));
#pragma warning restore MEAI001
                yield return new ChatResponseUpdate(ChatRole.Assistant, [approvalRequest]);
                yield break;
            }

            yield return new ChatResponseUpdate(ChatRole.Assistant, "Done");
        }

        public object? GetService(Type serviceType, object? serviceKey = null) => null;

        public void Dispose()
        {
        }
    }

    private sealed class HeaderAgentIsolationKeyProvider : AgentIsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(
            AgentIsolationContext context,
            CancellationToken cancellationToken = default)
        {
            string? key = context.GetHttpContext()?.Request.Headers[UserHeader].ToString();
            return new ValueTask<string?>(string.IsNullOrEmpty(key) ? null : key);
        }
    }

    private sealed class TestDelegatingAgentSessionStore(AgentSessionStore innerStore)
        : DelegatingAgentSessionStore(innerStore);
}
