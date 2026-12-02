// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Security.Claims;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using A2A;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Microsoft.Extensions.Primitives;

namespace Microsoft.Agents.AI.Hosting.A2A.UnitTests;

/// <summary>
/// End-to-end tests verifying ASP.NET Core claims-based isolation for A2A endpoints without
/// <see cref="IHttpContextAccessor"/>, including detached runs that outlive the originating HTTP request.
/// </summary>
public sealed class A2AIsolationTests
{
    private const string AgentName = "isolated-a2a-agent";
    private const string TestAuthenticationScheme = "Test";
    private const string UserHeader = "X-Test-User";
    private const string Alice = "alice";
    private const string Bob = "bob";

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_DefaultMessageOnlyHandler_ClaimsBasedIsolationWithoutHttpContextAccessor_IsolatesSessionsAsync(bool jsonRpc)
    {
        // Arrange - omit AddHttpContextAccessor() to verify explicit claims propagation.
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        await using WebApplication app = await CreateMessageOnlyIsolatedHostAsync(jsonRpc, cts.Token);
        using HttpClient client = app.GetTestClient();

        Assert.Null(app.Services.GetService<IHttpContextAccessor>());

        const string SharedContextId = "shared-context";

        // Act
        string aliceTurn1 = await SendMessageAndReadTextAsync(client, jsonRpc, Alice, SharedContextId, "hello 1", cts.Token);
        string aliceTurn2 = await SendMessageAndReadTextAsync(client, jsonRpc, Alice, SharedContextId, "hello 2", cts.Token);
        string bobTurn1 = await SendMessageAndReadTextAsync(client, jsonRpc, Bob, SharedContextId, "hello bob", cts.Token);

        // Assert - Alice and Bob have independent session state under the same contextId.
        Assert.Equal("turn 1", aliceTurn1);
        Assert.Equal("turn 2", aliceTurn2);
        Assert.Equal("turn 1", bobTurn1);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_PerAgentSessionStoreIsolation_WithoutGlobalProvider_IsolatesSessionsAsync(bool jsonRpc)
    {
        // Arrange - agent wraps its session store in IsolationKeyScopedAgentSessionStore directly with no global DI provider.
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Services
            .AddAuthentication(TestAuthenticationScheme)
            .AddScheme<AuthenticationSchemeOptions, TestAuthenticationHandler>(TestAuthenticationScheme, _ => { });
        builder.AddAIAgent(AgentName, (_, name) => new TurnCountingAgent(name))
            .WithSessionStore(
                (_, _) => new IsolationKeyScopedAgentSessionStore(
                    new InMemoryAgentSessionStore(),
                    new ClaimsIdentityAgentIsolationKeyProvider()),
                withIsolation: false)
            .AddA2AServer();

        await using WebApplication app = builder.Build();
        app.UseAuthentication();
        if (jsonRpc)
        {
            app.MapA2AJsonRpc(AgentName, "/a2a");
        }
        else
        {
            app.MapA2AHttpJson(AgentName, "/a2a");
        }

        await app.StartAsync(cts.Token);
        using HttpClient client = app.GetTestClient();

        Assert.Null(app.Services.GetService<AgentIsolationKeyProvider>());
        Assert.Null(app.Services.GetService<IHttpContextAccessor>());

        // Act
        string aliceTurn1 = await SendMessageAndReadTextAsync(client, jsonRpc, Alice, "shared-ctx", "hi 1", cts.Token);
        string aliceTurn2 = await SendMessageAndReadTextAsync(client, jsonRpc, Alice, "shared-ctx", "hi 2", cts.Token);
        string bobTurn1 = await SendMessageAndReadTextAsync(client, jsonRpc, Bob, "shared-ctx", "hi bob", cts.Token);

        // Assert
        Assert.Equal("turn 1", aliceTurn1);
        Assert.Equal("turn 2", aliceTurn2);
        Assert.Equal("turn 1", bobTurn1);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_CustomTaskHandler_ClaimsBasedIsolationWithoutHttpContextAccessor_IsolatesTasksAsync(bool jsonRpc)
    {
        // Arrange
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var innerTaskStore = new InMemoryTaskStore();
        var handler = new ControlledTaskAgentHandler();
        handler.Release();

        await using WebApplication app = await CreateTaskIsolatedHostAsync(jsonRpc, innerTaskStore, handler, cts.Token);
        using HttpClient client = app.GetTestClient();

        Assert.Null(app.Services.GetService<IHttpContextAccessor>());

        // Act - Alice creates a task.
        string taskId = await SendTaskMessageAndReadTaskIdAsync(
            client,
            jsonRpc,
            Alice,
            returnImmediately: false,
            cts.Token);

        // Assert - Alice can fetch and list the task; Bob cannot see or fetch it.
        using HttpResponseMessage aliceGet = await GetTaskAsync(client, jsonRpc, Alice, taskId, cts.Token);
        using HttpResponseMessage bobGet = await GetTaskAsync(client, jsonRpc, Bob, taskId, cts.Token);
        using HttpResponseMessage aliceList = await ListTasksAsync(client, jsonRpc, Alice, cts.Token);
        using HttpResponseMessage bobList = await ListTasksAsync(client, jsonRpc, Bob, cts.Token);

        Assert.Equal(HttpStatusCode.OK, aliceGet.StatusCode);
        Assert.Contains(taskId, await aliceGet.Content.ReadAsStringAsync(cts.Token), StringComparison.Ordinal);
        AssertTaskNotFound(bobGet, jsonRpc, await bobGet.Content.ReadAsStringAsync(cts.Token));

        Assert.Contains(taskId, await aliceList.Content.ReadAsStringAsync(cts.Token), StringComparison.Ordinal);
        Assert.DoesNotContain(taskId, await bobList.Content.ReadAsStringAsync(cts.Token), StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_ReturnImmediately_PreservesClaimsIsolationAfterRequestEndsAsync(bool jsonRpc)
    {
        // Arrange - ReturnImmediately finishes the HTTP request while the background task is still running.
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var innerTaskStore = new InMemoryTaskStore();
        var handler = new ControlledTaskAgentHandler();
        var requestCompleted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);

        await using WebApplication app = await CreateTaskIsolatedHostAsync(
            jsonRpc,
            innerTaskStore,
            handler,
            cts.Token,
            onRequestFinished: () => requestCompleted.TrySetResult());
        using HttpClient client = app.GetTestClient();

        Assert.Null(app.Services.GetService<IHttpContextAccessor>());

        // Act - send ReturnImmediately request and wait until the HTTP request pipeline has completely exited.
        string taskId = await SendTaskMessageAndReadTaskIdAsync(
            client,
            jsonRpc,
            Alice,
            returnImmediately: true,
            cts.Token);
        await handler.Started.WaitAsync(cts.Token);
        await requestCompleted.Task.WaitAsync(cts.Token);

        // Release execution AFTER the originating HTTP request has ended.
        handler.Release();
        await handler.Completed.WaitAsync(cts.Token);

        // Poll until A2AServer persists the terminal Completed state in Alice's partition.
        string aliceBody = await WaitForTaskCompletedAsync(client, jsonRpc, Alice, taskId, cts.Token);
        using HttpResponseMessage bobGet = await GetTaskAsync(client, jsonRpc, Bob, taskId, cts.Token);

        // Assert - task completed in Alice's partition and stays hidden from Bob.
        Assert.Contains("detached result", aliceBody, StringComparison.Ordinal);
        AssertTaskNotFound(bobGet, jsonRpc, await bobGet.Content.ReadAsStringAsync(cts.Token));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_DisconnectedStream_PreservesClaimsIsolationAfterClientDisconnectsAsync(bool jsonRpc)
    {
        // Arrange - streaming client disconnects before the handler finishes.
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var innerTaskStore = new InMemoryTaskStore();
        var handler = new ControlledTaskAgentHandler();
        var requestCompleted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);

        await using WebApplication app = await CreateTaskIsolatedHostAsync(
            jsonRpc,
            innerTaskStore,
            handler,
            cts.Token,
            onRequestFinished: () => requestCompleted.TrySetResult());
        using HttpClient client = app.GetTestClient();

        Assert.Null(app.Services.GetService<IHttpContextAccessor>());

        string taskId;
        using (var disconnectCts = CancellationTokenSource.CreateLinkedTokenSource(cts.Token))
        {
            using HttpRequestMessage streamRequest = CreateStreamingMessageRequest(jsonRpc, Alice);
            using HttpResponseMessage streamResponse = await client.SendAsync(
                streamRequest,
                HttpCompletionOption.ResponseHeadersRead,
                disconnectCts.Token);
            streamResponse.EnsureSuccessStatusCode();

            await using Stream stream = await streamResponse.Content.ReadAsStreamAsync(disconnectCts.Token);
            using var reader = new StreamReader(stream);

            // Read the first SSE event (Submitted/Working task) so we capture taskId, then abort the client.
            taskId = await ReadFirstTaskIdFromSseAsync(reader, disconnectCts.Token);
            await handler.Started.WaitAsync(cts.Token);
            disconnectCts.Cancel();
        }

        await requestCompleted.Task.WaitAsync(cts.Token);

        // Act - allow the detached run to complete after the streaming HTTP request has torn down.
        handler.Release();
        await handler.Completed.WaitAsync(cts.Token);

        string aliceBody = await WaitForTaskCompletedAsync(client, jsonRpc, Alice, taskId, cts.Token);
        using HttpResponseMessage bobGet = await GetTaskAsync(client, jsonRpc, Bob, taskId, cts.Token);

        // Assert
        Assert.Contains("detached result", aliceBody, StringComparison.Ordinal);
        AssertTaskNotFound(bobGet, jsonRpc, await bobGet.Content.ReadAsStringAsync(cts.Token));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_UnauthenticatedCaller_FailsClosedAsync(bool jsonRpc)
    {
        // Arrange
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var innerTaskStore = new InMemoryTaskStore();
        var handler = new ControlledTaskAgentHandler();
        handler.Release();

        await using WebApplication app = await CreateTaskIsolatedHostAsync(jsonRpc, innerTaskStore, handler, cts.Token);
        using HttpClient client = app.GetTestClient();

        // Act
        using HttpResponseMessage response = await GetTaskAsync(client, jsonRpc, principal: null, "task-1", cts.Token);
        string body = await response.Content.ReadAsStringAsync(cts.Token);

        // Assert - A2A returns an internal error (strict isolation rejected missing key).
        if (jsonRpc)
        {
            Assert.Contains("\"error\"", body, StringComparison.Ordinal);
        }
        else
        {
            Assert.Equal(HttpStatusCode.InternalServerError, response.StatusCode);
        }
    }

    [Fact]
    public async Task AddA2AServer_NonHttpDirectCall_WithCustomProvider_PreservesCapturedKeyForDetachedRunAsync()
    {
        // Arrange - simulates a non-HTTP host calling A2AServer directly where the provider key is cleared
        // right after SendMessageAsync returns (before detached task completion).
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        string? currentCaller = Alice;
        var provider = new DelegateAgentIsolationKeyProvider(_ => Volatile.Read(ref currentCaller));
        var innerTaskStore = new InMemoryTaskStore();
        var handler = new ControlledTaskAgentHandler();

        var services = new ServiceCollection();
        services.AddSingleton<AgentIsolationKeyProvider>(provider);
        services.AddKeyedSingleton<AIAgent>(AgentName, (_, _) => new TurnCountingAgent(AgentName));
        services.AddKeyedSingleton<IAgentHandler>(AgentName, handler);
        services.AddKeyedSingleton<ITaskStore>(AgentName, innerTaskStore);
        services.AddA2AServer(AgentName);

        await using ServiceProvider serviceProvider = services.BuildServiceProvider();
        A2AServer server = serviceProvider.GetRequiredKeyedService<A2AServer>(AgentName);

        var sendRequest = new SendMessageRequest
        {
            Message = new Message
            {
                MessageId = "msg-1",
                ContextId = "ctx-1",
                Role = Role.User,
                Parts = [Part.FromText("hello")]
            },
            Configuration = new SendMessageConfiguration { ReturnImmediately = true }
        };

        // Act
        SendMessageResponse initial = await server.SendMessageAsync(sendRequest, requestContext: null, cts.Token);
        string taskId = initial.Task!.Id;
        await handler.Started.WaitAsync(cts.Token);

        // Clear the non-HTTP caller before releasing the detached execution.
        Volatile.Write(ref currentCaller, null);
        handler.Release();
        await handler.Completed.WaitAsync(cts.Token);

        // Assert - restore Alice to verify the completed task was persisted in Alice's partition.
        Volatile.Write(ref currentCaller, Alice);
        AgentTask? completed = null;
        for (int i = 0; i < 100; i++)
        {
            AgentTask candidate = await server.GetTaskAsync(new GetTaskRequest { Id = taskId }, requestContext: null, cts.Token);
            if (candidate.Status.State == TaskState.Completed)
            {
                completed = candidate;
                break;
            }

            await Task.Delay(20, cts.Token);
        }

        Assert.NotNull(completed);
        Assert.Equal(TaskState.Completed, completed.Status.State);

        Volatile.Write(ref currentCaller, Bob);
        await Assert.ThrowsAsync<A2AException>(() =>
            server.GetTaskAsync(new GetTaskRequest { Id = taskId }, requestContext: null, cts.Token));
    }

    private static async Task<WebApplication> CreateMessageOnlyIsolatedHostAsync(bool jsonRpc, CancellationToken cancellationToken)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Services
            .AddAuthentication(TestAuthenticationScheme)
            .AddScheme<AuthenticationSchemeOptions, TestAuthenticationHandler>(TestAuthenticationScheme, _ => { });
        builder.Services.UseClaimsBasedAgentIsolation();
        builder.AddAIAgent(AgentName, (_, name) => new TurnCountingAgent(name))
            .WithInMemorySessionStore()
            .AddA2AServer();

        WebApplication app = builder.Build();
        app.UseAuthentication();
        if (jsonRpc)
        {
            app.MapA2AJsonRpc(AgentName, "/a2a");
        }
        else
        {
            app.MapA2AHttpJson(AgentName, "/a2a");
        }

        await app.StartAsync(cancellationToken);
        return app;
    }

    private static async Task<WebApplication> CreateTaskIsolatedHostAsync(
        bool jsonRpc,
        ITaskStore taskStore,
        IAgentHandler handler,
        CancellationToken cancellationToken,
        Action? onRequestFinished = null)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Services
            .AddAuthentication(TestAuthenticationScheme)
            .AddScheme<AuthenticationSchemeOptions, TestAuthenticationHandler>(TestAuthenticationScheme, _ => { });
        builder.Services.UseClaimsBasedAgentIsolation();
        builder.Services.AddKeyedSingleton<AIAgent>(AgentName, (_, _) => new TurnCountingAgent(AgentName));
        builder.Services.AddKeyedSingleton(AgentName, handler);
        builder.Services.AddKeyedSingleton(AgentName, taskStore);
        builder.Services.AddA2AServer(AgentName);

        WebApplication app = builder.Build();
        if (onRequestFinished is not null)
        {
            app.Use(async (context, next) =>
            {
                try
                {
                    await next(context).ConfigureAwait(false);
                }
                finally
                {
                    if (context.Request.Method == HttpMethods.Post)
                    {
                        onRequestFinished();
                    }
                }
            });
        }

        app.UseAuthentication();
        if (jsonRpc)
        {
            app.MapA2AJsonRpc(AgentName, "/a2a");
        }
        else
        {
            app.MapA2AHttpJson(AgentName, "/a2a");
        }

        await app.StartAsync(cancellationToken);
        return app;
    }

    private static async Task<string> SendMessageAndReadTextAsync(
        HttpClient client,
        bool jsonRpc,
        string principal,
        string contextId,
        string text,
        CancellationToken cancellationToken)
    {
        var sendRequest = new SendMessageRequest
        {
            Message = new Message
            {
                MessageId = Guid.NewGuid().ToString("N"),
                ContextId = contextId,
                Role = Role.User,
                Parts = [Part.FromText(text)]
            }
        };

        using HttpRequestMessage request = CreateMessageRequest(jsonRpc, principal, sendRequest);
        using HttpResponseMessage response = await client.SendAsync(request, cancellationToken);
        response.EnsureSuccessStatusCode();

        string body = await response.Content.ReadAsStringAsync(cancellationToken);
        using JsonDocument doc = JsonDocument.Parse(body);
        JsonElement payload = jsonRpc ? doc.RootElement.GetProperty("result") : doc.RootElement;
        return payload.GetProperty("message").GetProperty("parts")[0].GetProperty("text").GetString()!;
    }

    private static async Task<string> SendTaskMessageAndReadTaskIdAsync(
        HttpClient client,
        bool jsonRpc,
        string principal,
        bool returnImmediately,
        CancellationToken cancellationToken)
    {
        var sendRequest = new SendMessageRequest
        {
            Message = new Message
            {
                MessageId = Guid.NewGuid().ToString("N"),
                ContextId = "ctx-1",
                Role = Role.User,
                Parts = [Part.FromText("run task")]
            },
            Configuration = new SendMessageConfiguration { ReturnImmediately = returnImmediately }
        };

        using HttpRequestMessage request = CreateMessageRequest(jsonRpc, principal, sendRequest);
        using HttpResponseMessage response = await client.SendAsync(request, cancellationToken);
        response.EnsureSuccessStatusCode();

        string body = await response.Content.ReadAsStringAsync(cancellationToken);
        using JsonDocument doc = JsonDocument.Parse(body);
        JsonElement payload = jsonRpc ? doc.RootElement.GetProperty("result") : doc.RootElement;
        return payload.GetProperty("task").GetProperty("id").GetString()!;
    }

    private static HttpRequestMessage CreateMessageRequest(bool jsonRpc, string? principal, SendMessageRequest sendRequest)
    {
        HttpRequestMessage request = jsonRpc
            ? new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a", UriKind.Relative))
            {
                Content = CreateJsonRpcContent("SendMessage", sendRequest)
            }
            : new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a/message:send", UriKind.Relative))
            {
                Content = new StringContent(
                    JsonSerializer.Serialize(sendRequest, A2AJsonUtilities.DefaultOptions),
                    Encoding.UTF8,
                    "application/json")
            };

        AddPrincipalHeader(request, principal);
        return request;
    }

    private static HttpRequestMessage CreateStreamingMessageRequest(bool jsonRpc, string? principal)
    {
        var sendRequest = new SendMessageRequest
        {
            Message = new Message
            {
                MessageId = Guid.NewGuid().ToString("N"),
                ContextId = "ctx-stream",
                Role = Role.User,
                Parts = [Part.FromText("stream task")]
            }
        };

        HttpRequestMessage request = jsonRpc
            ? new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a", UriKind.Relative))
            {
                Content = CreateJsonRpcContent("SendStreamingMessage", sendRequest)
            }
            : new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a/message:stream", UriKind.Relative))
            {
                Content = new StringContent(
                    JsonSerializer.Serialize(sendRequest, A2AJsonUtilities.DefaultOptions),
                    Encoding.UTF8,
                    "application/json")
            };

        AddPrincipalHeader(request, principal);
        return request;
    }

    private static Task<HttpResponseMessage> GetTaskAsync(
        HttpClient client,
        bool jsonRpc,
        string? principal,
        string taskId,
        CancellationToken cancellationToken)
    {
        HttpRequestMessage request = jsonRpc
            ? new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a", UriKind.Relative))
            {
                Content = CreateJsonRpcContent("GetTask", new { id = taskId })
            }
            : new HttpRequestMessage(HttpMethod.Get, new Uri($"/a2a/tasks/{taskId}", UriKind.Relative));

        AddPrincipalHeader(request, principal);
        return client.SendAsync(request, cancellationToken);
    }

    private static Task<HttpResponseMessage> ListTasksAsync(
        HttpClient client,
        bool jsonRpc,
        string? principal,
        CancellationToken cancellationToken)
    {
        HttpRequestMessage request = jsonRpc
            ? new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a", UriKind.Relative))
            {
                Content = CreateJsonRpcContent("ListTasks", new { pageSize = 10 })
            }
            : new HttpRequestMessage(HttpMethod.Get, new Uri("/a2a/tasks", UriKind.Relative));

        AddPrincipalHeader(request, principal);
        return client.SendAsync(request, cancellationToken);
    }

    private static async Task<string> WaitForTaskCompletedAsync(
        HttpClient client,
        bool jsonRpc,
        string principal,
        string taskId,
        CancellationToken cancellationToken)
    {
        for (int i = 0; i < 100; i++)
        {
            using HttpResponseMessage response = await GetTaskAsync(client, jsonRpc, principal, taskId, cancellationToken);
            string body = await response.Content.ReadAsStringAsync(cancellationToken);
            if (response.IsSuccessStatusCode &&
                (body.Contains("TASK_STATE_COMPLETED", StringComparison.OrdinalIgnoreCase) ||
                 body.Contains("\"completed\"", StringComparison.OrdinalIgnoreCase)))
            {
                return body;
            }

            await Task.Delay(20, cancellationToken);
        }

        throw new TimeoutException($"Task '{taskId}' did not reach Completed state in time.");
    }

    private static async Task<string> ReadFirstTaskIdFromSseAsync(StreamReader reader, CancellationToken cancellationToken)
    {
        while (true)
        {
            string? line = await reader.ReadLineAsync(cancellationToken);
            if (line is null)
            {
                throw new InvalidOperationException("SSE stream ended before yielding a task event.");
            }

            if (!line.StartsWith("data:", StringComparison.Ordinal))
            {
                continue;
            }

            string json = line[5..].Trim();
            using JsonDocument doc = JsonDocument.Parse(json);
            JsonElement payload = doc.RootElement.TryGetProperty("result", out JsonElement result) ? result : doc.RootElement;
            if (payload.TryGetProperty("task", out JsonElement task) && task.TryGetProperty("id", out JsonElement id))
            {
                return id.GetString()!;
            }

            if (payload.TryGetProperty("statusUpdate", out JsonElement statusUpdate) && statusUpdate.TryGetProperty("taskId", out JsonElement statusTaskId))
            {
                return statusTaskId.GetString()!;
            }
        }
    }

    private static void AssertTaskNotFound(HttpResponseMessage response, bool jsonRpc, string body)
    {
        if (jsonRpc)
        {
            Assert.Contains("\"error\"", body, StringComparison.Ordinal);
        }
        else
        {
            Assert.Equal(HttpStatusCode.NotFound, response.StatusCode);
        }
    }

    private static StringContent CreateJsonRpcContent(string method, object parameters)
    {
        string json = JsonSerializer.Serialize(
            new { jsonrpc = "2.0", id = "1", method, @params = parameters },
            A2AJsonUtilities.DefaultOptions);
        return new StringContent(json, Encoding.UTF8, "application/json");
    }

    private static void AddPrincipalHeader(HttpRequestMessage request, string? principal)
    {
        if (principal is not null)
        {
            request.Headers.Add(UserHeader, principal);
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
                Claim[] claims = [new(ClaimTypes.NameIdentifier, userHeader.ToString())];
                var identity = new ClaimsIdentity(claims, this.Scheme.Name);
                var principal = new ClaimsPrincipal(identity);
                var ticket = new AuthenticationTicket(principal, this.Scheme.Name);
                return Task.FromResult(AuthenticateResult.Success(ticket));
            }

            return Task.FromResult(AuthenticateResult.NoResult());
        }
    }

    private sealed class DelegateAgentIsolationKeyProvider(Func<AgentIsolationContext, string?> resolve)
        : AgentIsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(
            AgentIsolationContext context,
            CancellationToken cancellationToken = default)
            => new(resolve(context));
    }

    private sealed class ControlledTaskAgentHandler : IAgentHandler
    {
        private readonly TaskCompletionSource _started = new(TaskCreationOptions.RunContinuationsAsynchronously);
        private readonly TaskCompletionSource _release = new(TaskCreationOptions.RunContinuationsAsynchronously);
        private readonly TaskCompletionSource _completed = new(TaskCreationOptions.RunContinuationsAsynchronously);

        public Task Started => this._started.Task;

        public Task Completed => this._completed.Task;

        public void Release() => this._release.TrySetResult();

        public async Task ExecuteAsync(RequestContext context, AgentEventQueue eventQueue, CancellationToken cancellationToken)
        {
            var updater = new TaskUpdater(eventQueue, context.TaskId, context.ContextId);
            await updater.SubmitAsync(cancellationToken: cancellationToken).ConfigureAwait(false);
            await updater.StartWorkAsync(cancellationToken: cancellationToken).ConfigureAwait(false);
            this._started.TrySetResult();

            await this._release.Task.WaitAsync(cancellationToken).ConfigureAwait(false);
            await updater.AddArtifactAsync([Part.FromText("detached result")], cancellationToken: cancellationToken).ConfigureAwait(false);
            await updater.CompleteAsync(cancellationToken: cancellationToken).ConfigureAwait(false);
            this._completed.TrySetResult();
        }

        public async Task CancelAsync(RequestContext context, AgentEventQueue eventQueue, CancellationToken cancellationToken)
        {
            var updater = new TaskUpdater(eventQueue, context.TaskId, context.ContextId);
            await updater.CancelAsync(cancellationToken: cancellationToken).ConfigureAwait(false);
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
                Contents = [new TextContent($"turn {turn}")]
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
