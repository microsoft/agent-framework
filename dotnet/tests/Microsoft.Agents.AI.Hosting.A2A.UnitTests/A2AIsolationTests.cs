// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Globalization;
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
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Microsoft.Extensions.Primitives;

namespace Microsoft.Agents.AI.Hosting.A2A.UnitTests;

/// <summary>
/// Verifies caller isolation for A2A HTTP+JSON, JSON-RPC, and detached background executions
/// without depending on <see cref="IHttpContextAccessor"/>.
/// </summary>
public sealed class A2AIsolationTests
{
    private const string AgentName = "isolated-agent";
    private const string TestAuthenticationScheme = "Test";
    private const string UserHeader = "X-Test-User";
    private const string Alice = "alice";
    private const string Bob = "bob";
    private static readonly TimeSpan s_timeout = TimeSpan.FromSeconds(10);

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_DefaultHandler_ClaimsBasedIsolation_WithoutHttpContextAccessor_IsolatesSessionsPerCallerAsync(bool jsonRpc)
    {
        // Arrange
        using var cts = new CancellationTokenSource(s_timeout);
        await using WebApplication app = await StartAppAsync(
            services =>
            {
                AddTestClaimsIsolation(services);
                services.AddAIAgent(AgentName, (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore()
                    .AddA2AServer();
            },
            webApp => MapA2A(webApp, jsonRpc),
            cts.Token);
        using HttpClient client = app.GetTestClient();

        // Act
        string aliceTurn1 = await SendMessageAndReadTextAsync(client, jsonRpc, Alice, "shared-ctx", cts.Token);
        string aliceTurn2 = await SendMessageAndReadTextAsync(client, jsonRpc, Alice, "shared-ctx", cts.Token);
        string bobTurn1 = await SendMessageAndReadTextAsync(client, jsonRpc, Bob, "shared-ctx", cts.Token);

        // Assert
        Assert.Null(app.Services.GetService<IHttpContextAccessor>());
        Assert.Equal("turn 1", aliceTurn1);
        Assert.Equal("turn 2", aliceTurn2);
        Assert.Equal("turn 1", bobTurn1);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_CustomHandler_ClaimsBasedIsolation_WithoutHttpContextAccessor_IsolatesTasksPerCallerAsync(bool jsonRpc)
    {
        // Arrange
        using var cts = new CancellationTokenSource(s_timeout);
        await using WebApplication app = await StartAppAsync(
            services =>
            {
                AddTestClaimsIsolation(services);
                services.AddAIAgent(AgentName, (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore();
                services.AddKeyedSingleton<IAgentHandler>(AgentName, (sp, _) =>
                    new A2AAgentHandler(
                        sp.GetRequiredKeyedService<AIAgent>(AgentName),
                        sp.GetRequiredKeyedService<AgentSessionStore>(AgentName),
                        IsolationKeyScopedAgentSessionStoreFactory.Create(sp, AgentName),
                        AgentRunMode.ReturnTask));
                services.AddA2AServer(AgentName);
            },
            webApp => MapA2A(webApp, jsonRpc),
            cts.Token);
        using HttpClient client = app.GetTestClient();

        // Act
        string taskId = await SendTaskMessageAndReadTaskIdAsync(client, jsonRpc, Alice, "ctx-1", returnImmediately: false, cts.Token);
        using HttpResponseMessage aliceGet = await GetTaskAsync(client, jsonRpc, Alice, taskId, cts.Token);
        using HttpResponseMessage bobGet = await GetTaskAsync(client, jsonRpc, Bob, taskId, cts.Token);
        using JsonDocument aliceList = await ListTasksAsync(client, jsonRpc, Alice, cts.Token);
        using JsonDocument bobList = await ListTasksAsync(client, jsonRpc, Bob, cts.Token);

        // Assert
        Assert.Null(app.Services.GetService<IHttpContextAccessor>());
        Assert.Equal(HttpStatusCode.OK, aliceGet.StatusCode);
        Assert.Contains(taskId, await aliceGet.Content.ReadAsStringAsync(cts.Token), StringComparison.Ordinal);
        await AssertTaskNotFoundAsync(bobGet, jsonRpc, cts.Token);
        Assert.Contains(taskId, aliceList.RootElement.GetRawText(), StringComparison.Ordinal);
        Assert.DoesNotContain(taskId, bobList.RootElement.GetRawText(), StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_ClaimsBasedIsolation_UnauthenticatedCallerFailsClosedAsync(bool jsonRpc)
    {
        // Arrange
        using var cts = new CancellationTokenSource(s_timeout);
        await using WebApplication app = await StartAppAsync(
            services =>
            {
                AddTestClaimsIsolation(services);
                services.AddAIAgent(AgentName, (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore()
                    .AddA2AServer();
            },
            webApp => MapA2A(webApp, jsonRpc),
            cts.Token);
        using HttpClient client = app.GetTestClient();
        var request = new SendMessageRequest
        {
            Message = new Message { MessageId = "m1", ContextId = "ctx", Role = Role.User, Parts = [Part.FromText("hi")] }
        };

        // Act
        using HttpResponseMessage response = await SendMessageRawAsync(client, jsonRpc, streaming: false, user: null, request, cts.Token);

        // Assert - A2A maps unhandled handler errors to protocol error responses or 500 without returning a message.
        string body = await response.Content.ReadAsStringAsync(cts.Token);
        Assert.DoesNotContain("turn 1", body, StringComparison.Ordinal);
        if (jsonRpc)
        {
            using JsonDocument doc = JsonDocument.Parse(body);
            Assert.True(doc.RootElement.TryGetProperty("error", out _));
        }
        else
        {
            Assert.False(response.IsSuccessStatusCode);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_CustomHandler_ReturnImmediately_PreservesCallerIsolationAfterRequestEndsAsync(bool jsonRpc)
    {
        // Arrange
        using var cts = new CancellationTokenSource(s_timeout);
        var executionStarted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var allowCompletion = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var requestCompleted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var recordedSessionKeys = new ConcurrentQueue<AgentSessionStoreKey>();

        await using WebApplication app = await StartAppAsync(
            services =>
            {
                AddTestClaimsIsolation(services);
                services.AddAIAgent(AgentName, (_, name) => new GatedAgent(name, executionStarted, allowCompletion))
                    .WithSessionStore((_, _) => new RecordingAgentSessionStore(new InMemoryAgentSessionStore(), recordedSessionKeys));
                services.AddKeyedSingleton<IAgentHandler>(AgentName, (sp, _) =>
                    new A2AAgentHandler(
                        sp.GetRequiredKeyedService<AIAgent>(AgentName),
                        sp.GetRequiredKeyedService<AgentSessionStore>(AgentName),
                        IsolationKeyScopedAgentSessionStoreFactory.Create(sp, AgentName),
                        AgentRunMode.ReturnTask));
                services.AddA2AServer(AgentName);
            },
            webApp =>
            {
                webApp.Use(async (httpContext, next) =>
                {
                    await next().ConfigureAwait(false);
                    if (httpContext.Request.Path.StartsWithSegments("/a2a", StringComparison.Ordinal) &&
                        httpContext.Request.Method == HttpMethods.Post)
                    {
                        requestCompleted.TrySetResult();
                    }
                });
                MapA2A(webApp, jsonRpc);
            },
            cts.Token);
        using HttpClient client = app.GetTestClient();

        // Act - start a ReturnImmediately task, wait until the HTTP request has fully torn down, then let the agent finish.
        string taskId = await SendTaskMessageAndReadTaskIdAsync(client, jsonRpc, Alice, "ctx-bg", returnImmediately: true, cts.Token);
        await requestCompleted.Task.WaitAsync(cts.Token);
        await executionStarted.Task.WaitAsync(cts.Token);
        allowCompletion.TrySetResult();

        AgentTask completedTask = await WaitForTaskTerminalStateAsync(client, jsonRpc, Alice, taskId, cts.Token);
        using HttpResponseMessage bobGet = await GetTaskAsync(client, jsonRpc, Bob, taskId, cts.Token);

        // Assert - the detached background run completed under Alice's isolation key for both task store and session store.
        Assert.Equal(TaskState.Completed, completedTask.Status.State);
        await AssertTaskNotFoundAsync(bobGet, jsonRpc, cts.Token);
        Assert.NotEmpty(recordedSessionKeys);
        Assert.All(recordedSessionKeys, key =>
        {
            Assert.Equal(AgentName, key.Partitions![AgentSessionStoreKey.AgentIdPartitionName]);
            Assert.Equal(Alice, key.Partitions![IsolationKeyScopedAgentSessionStore.IsolationPartitionName]);
        });
    }

    [Fact]
    public async Task MapA2A_CustomHandler_DisconnectedStream_PreservesCallerIsolationAfterClientDisconnectsAsync()
    {
        // Arrange
        using var cts = new CancellationTokenSource(s_timeout);
        var executionStarted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var allowCompletion = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var streamRequestFinished = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var recordedSessionKeys = new ConcurrentQueue<AgentSessionStoreKey>();

        await using WebApplication app = await StartAppAsync(
            services =>
            {
                AddTestClaimsIsolation(services);
                services.AddAIAgent(AgentName, (_, name) => new GatedAgent(name, executionStarted, allowCompletion))
                    .WithSessionStore((_, _) => new RecordingAgentSessionStore(new InMemoryAgentSessionStore(), recordedSessionKeys));
                services.AddKeyedSingleton<IAgentHandler>(AgentName, (sp, _) =>
                    new A2AAgentHandler(
                        sp.GetRequiredKeyedService<AIAgent>(AgentName),
                        sp.GetRequiredKeyedService<AgentSessionStore>(AgentName),
                        IsolationKeyScopedAgentSessionStoreFactory.Create(sp, AgentName),
                        AgentRunMode.ReturnTask));
                services.AddA2AServer(AgentName);
            },
            webApp =>
            {
                webApp.Use(async (httpContext, next) =>
                {
                    try
                    {
                        await next().ConfigureAwait(false);
                    }
                    finally
                    {
                        if (httpContext.Request.Path.Value?.Contains("message:stream", StringComparison.Ordinal) == true)
                        {
                            streamRequestFinished.TrySetResult();
                        }
                    }
                });
                webApp.MapA2AHttpJson(AgentName, "/a2a");
            },
            cts.Token);
        using HttpClient client = app.GetTestClient();

        var request = new SendMessageRequest
        {
            Message = new Message { MessageId = "m-stream", ContextId = "ctx-stream", Role = Role.User, Parts = [Part.FromText("stream")] }
        };

        // Act - start streaming, cancel the client request once execution has started, wait for request teardown, then complete.
        using (var disconnectCts = CancellationTokenSource.CreateLinkedTokenSource(cts.Token))
        {
            Task sendTask = SendAndSwallowDisconnectAsync(disconnectCts.Token);
            await executionStarted.Task.WaitAsync(cts.Token);
            disconnectCts.Cancel();
            await sendTask;
        }

        async Task SendAndSwallowDisconnectAsync(CancellationToken token)
        {
            using var httpRequest = new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a/message:stream", UriKind.Relative))
            {
                Content = new StringContent(JsonSerializer.Serialize(request, A2AJsonUtilities.DefaultOptions), Encoding.UTF8, "application/a2a+json")
            };
            httpRequest.Headers.Add(UserHeader, Alice);

            try
            {
                using HttpResponseMessage ignored = await client.SendAsync(httpRequest, HttpCompletionOption.ResponseHeadersRead, token);
            }
            catch (OperationCanceledException)
            {
                // Expected when client disconnects mid-stream.
            }
        }

        await streamRequestFinished.Task.WaitAsync(cts.Token);
        allowCompletion.TrySetResult();

        // Poll Alice's task list until the detached run persists its completed task.
        string taskId = await WaitForCompletedTaskInListAsync(client, jsonRpc: false, Alice, cts.Token);
        using HttpResponseMessage bobGet = await GetTaskAsync(client, jsonRpc: false, Bob, taskId, cts.Token);

        // Assert
        await AssertTaskNotFoundAsync(bobGet, jsonRpc: false, cts.Token);
        Assert.NotEmpty(recordedSessionKeys);
        Assert.All(recordedSessionKeys, key =>
            Assert.Equal(Alice, key.Partitions![IsolationKeyScopedAgentSessionStore.IsolationPartitionName]));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_ScopedIsolationKeyProvider_WorksUnderScopeValidationAsync(bool customHandler)
    {
        // Arrange
        using var cts = new CancellationTokenSource(s_timeout);
        int constructions = 0;
        int resolutions = 0;

        await using WebApplication app = await StartAppAsync(
            services =>
            {
                services.AddScoped<IsolationKeyProvider>(_ =>
                {
                    Interlocked.Increment(ref constructions);
                    return new CountingHeaderIsolationKeyProvider(() => Interlocked.Increment(ref resolutions));
                });
                services.AddAIAgent(AgentName, (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore();

                if (customHandler)
                {
                    services.AddKeyedSingleton<IAgentHandler>(AgentName, (sp, _) =>
                        new A2AAgentHandler(
                            sp.GetRequiredKeyedService<AIAgent>(AgentName),
                            sp.GetRequiredKeyedService<AgentSessionStore>(AgentName),
                            IsolationKeyScopedAgentSessionStoreFactory.CreateForDeferredProvider(sp, AgentName, hasIsolationKeyProvider: true),
                            AgentRunMode.ReturnTask));
                }

                services.AddA2AServer(AgentName);
            },
            webApp => webApp.MapA2AHttpJson(AgentName, "/a2a"),
            cts.Token);
        using HttpClient client = app.GetTestClient();

        // Act
        if (customHandler)
        {
            string taskId = await SendTaskMessageAndReadTaskIdAsync(client, jsonRpc: false, Alice, "ctx-scoped", returnImmediately: false, cts.Token);
            using HttpResponseMessage bobGet = await GetTaskAsync(client, jsonRpc: false, Bob, taskId, cts.Token);
            await AssertTaskNotFoundAsync(bobGet, jsonRpc: false, cts.Token);
        }
        else
        {
            string alice1 = await SendMessageAndReadTextAsync(client, jsonRpc: false, Alice, "ctx-scoped", cts.Token);
            string bob1 = await SendMessageAndReadTextAsync(client, jsonRpc: false, Bob, "ctx-scoped", cts.Token);
            Assert.Equal("turn 1", alice1);
            Assert.Equal("turn 1", bob1);
        }

        // Assert - each HTTP request constructed and invoked the scoped provider exactly once.
        Assert.Equal(2, constructions);
        Assert.Equal(2, resolutions);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MapA2A_DisableIsolationKeyProvider_DoesNotInvokeProviderAsync(bool jsonRpc)
    {
        // Arrange
        using var cts = new CancellationTokenSource(s_timeout);
        int resolutions = 0;

        await using WebApplication app = await StartAppAsync(
            services =>
            {
                services.AddSingleton<IsolationKeyProvider>(
                    new CountingHeaderIsolationKeyProvider(() => Interlocked.Increment(ref resolutions)));
                services.AddAIAgent(AgentName, (_, name) => new TurnCountingAgent(name))
                    .WithInMemorySessionStore(configureIsolation: o => o.DisableIsolationKeyProvider = true)
                    .AddA2AServer();
            },
            webApp => MapA2A(webApp, jsonRpc),
            cts.Token);
        using HttpClient client = app.GetTestClient();

        // Act
        string first = await SendMessageAndReadTextAsync(client, jsonRpc, user: null, "shared-ctx", cts.Token);
        string second = await SendMessageAndReadTextAsync(client, jsonRpc, user: null, "shared-ctx", cts.Token);

        // Assert - shared session works and provider was never called.
        Assert.Equal("turn 1", first);
        Assert.Equal("turn 2", second);
        Assert.Equal(0, resolutions);
    }

    [Fact]
    public async Task DirectA2AServer_ReturnImmediately_CapturesIsolationKeyForDetachedRunAsync()
    {
        // Arrange - simulates a non-HTTP host whose provider loses its ambient value after SendMessageAsync returns.
        using var cts = new CancellationTokenSource(s_timeout);
        var executionStarted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var allowCompletion = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        string? currentCaller = Alice;
        var provider = new DelegateIsolationKeyProvider(() => currentCaller);

        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(provider);
        services.AddAIAgent(AgentName, (_, name) => new GatedAgent(name, executionStarted, allowCompletion))
            .WithInMemorySessionStore();
        services.AddKeyedSingleton<IAgentHandler>(AgentName, (sp, _) =>
            new A2AAgentHandler(
                sp.GetRequiredKeyedService<AIAgent>(AgentName),
                sp.GetRequiredKeyedService<AgentSessionStore>(AgentName),
                IsolationKeyScopedAgentSessionStoreFactory.Create(sp, AgentName),
                AgentRunMode.ReturnTask));
        services.AddA2AServer(AgentName);

        await using ServiceProvider serviceProvider = services.BuildServiceProvider(validateScopes: true);
        A2AServer server = serviceProvider.GetRequiredKeyedService<A2AServer>(AgentName);

        // Act
        SendMessageResponse initial = await server.SendMessageAsync(
            new SendMessageRequest
            {
                Message = new Message { MessageId = "m1", ContextId = "ctx-direct", Role = Role.User, Parts = [Part.FromText("hi")] },
                Configuration = new SendMessageConfiguration { ReturnImmediately = true }
            },
            requestContext: null,
            cts.Token);

        string taskId = initial.Task!.Id;
        await executionStarted.Task.WaitAsync(cts.Token);

        // Clear the host caller before letting the detached background work finish.
        currentCaller = null;
        allowCompletion.TrySetResult();

        // Poll as Alice to verify completion, and as Bob to verify isolation.
        currentCaller = Alice;
        AgentTask? completed = null;
        for (int attempt = 0; attempt < 100; attempt++)
        {
            completed = await server.GetTaskAsync(new GetTaskRequest { Id = taskId }, requestContext: null, cts.Token);
            if (completed.Status.State == TaskState.Completed)
            {
                break;
            }

            await Task.Delay(20, cts.Token);
        }

        // Assert
        Assert.NotNull(completed);
        Assert.Equal(TaskState.Completed, completed.Status.State);

        currentCaller = Bob;
        await Assert.ThrowsAsync<A2AException>(() => server.GetTaskAsync(new GetTaskRequest { Id = taskId }, requestContext: null, cts.Token));
    }

    private static void AddTestClaimsIsolation(IServiceCollection services)
    {
        services
            .AddAuthentication(TestAuthenticationScheme)
            .AddScheme<AuthenticationSchemeOptions, TestAuthenticationHandler>(TestAuthenticationScheme, _ => { });
        services.UseClaimsBasedAgentIsolation();
    }

    private static void MapA2A(WebApplication app, bool jsonRpc)
    {
        if (jsonRpc)
        {
            app.MapA2AJsonRpc(AgentName, "/a2a");
        }
        else
        {
            app.MapA2AHttpJson(AgentName, "/a2a");
        }
    }

    private static async Task<WebApplication> StartAppAsync(
        Action<IServiceCollection> configureServices,
        Action<WebApplication> configureApp,
        CancellationToken cancellationToken)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Host.UseDefaultServiceProvider(options =>
        {
            options.ValidateScopes = true;
            options.ValidateOnBuild = true;
        });
        configureServices(builder.Services);

        WebApplication app = builder.Build();
        if (app.Services.GetService<IAuthenticationSchemeProvider>() is not null)
        {
            app.UseAuthentication();
        }

        configureApp(app);
        await app.StartAsync(cancellationToken);
        return app;
    }

    private static async Task<string> SendMessageAndReadTextAsync(
        HttpClient client,
        bool jsonRpc,
        string? user,
        string contextId,
        CancellationToken cancellationToken)
    {
        var request = new SendMessageRequest
        {
            Message = new Message
            {
                MessageId = Guid.NewGuid().ToString("N"),
                ContextId = contextId,
                Role = Role.User,
                Parts = [Part.FromText("hello")]
            }
        };

        using HttpResponseMessage response = await SendMessageRawAsync(client, jsonRpc, streaming: false, user, request, cancellationToken);
        response.EnsureSuccessStatusCode();
        string body = await response.Content.ReadAsStringAsync(cancellationToken);
        using JsonDocument doc = JsonDocument.Parse(body);
        JsonElement payload = jsonRpc ? doc.RootElement.GetProperty("result") : doc.RootElement;
        return payload.GetProperty("message").GetProperty("parts")[0].GetProperty("text").GetString()!;
    }

    private static async Task<string> SendTaskMessageAndReadTaskIdAsync(
        HttpClient client,
        bool jsonRpc,
        string user,
        string contextId,
        bool returnImmediately,
        CancellationToken cancellationToken)
    {
        var request = new SendMessageRequest
        {
            Message = new Message
            {
                MessageId = Guid.NewGuid().ToString("N"),
                ContextId = contextId,
                Role = Role.User,
                Parts = [Part.FromText("hello")]
            },
            Configuration = new SendMessageConfiguration { ReturnImmediately = returnImmediately }
        };

        using HttpResponseMessage response = await SendMessageRawAsync(client, jsonRpc, streaming: false, user, request, cancellationToken);
        response.EnsureSuccessStatusCode();
        string body = await response.Content.ReadAsStringAsync(cancellationToken);
        using JsonDocument doc = JsonDocument.Parse(body);
        JsonElement payload = jsonRpc ? doc.RootElement.GetProperty("result") : doc.RootElement;
        return payload.GetProperty("task").GetProperty("id").GetString()!;
    }

    private static Task<HttpResponseMessage> SendMessageRawAsync(
        HttpClient client,
        bool jsonRpc,
        bool streaming,
        string? user,
        SendMessageRequest request,
        CancellationToken cancellationToken)
    {
        HttpRequestMessage httpRequest;
        if (jsonRpc)
        {
            string payload = JsonSerializer.Serialize(new
            {
                jsonrpc = "2.0",
                id = "1",
                method = streaming ? "SendStreamingMessage" : "SendMessage",
                @params = JsonSerializer.SerializeToElement(request, A2AJsonUtilities.DefaultOptions)
            });
            httpRequest = new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a", UriKind.Relative))
            {
                Content = new StringContent(payload, Encoding.UTF8, "application/json")
            };
        }
        else
        {
            string path = streaming ? "/a2a/message:stream" : "/a2a/message:send";
            string payload = JsonSerializer.Serialize(request, A2AJsonUtilities.DefaultOptions);
            httpRequest = new HttpRequestMessage(HttpMethod.Post, new Uri(path, UriKind.Relative))
            {
                Content = new StringContent(payload, Encoding.UTF8, "application/a2a+json")
            };
        }

        if (user is not null)
        {
            httpRequest.Headers.Add(UserHeader, user);
        }

        return client.SendAsync(httpRequest, cancellationToken);
    }

    private static Task<HttpResponseMessage> GetTaskAsync(
        HttpClient client,
        bool jsonRpc,
        string user,
        string taskId,
        CancellationToken cancellationToken)
    {
        HttpRequestMessage httpRequest;
        if (jsonRpc)
        {
            string payload = JsonSerializer.Serialize(new
            {
                jsonrpc = "2.0",
                id = "2",
                method = "GetTask",
                @params = new { id = taskId }
            });
            httpRequest = new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a", UriKind.Relative))
            {
                Content = new StringContent(payload, Encoding.UTF8, "application/json")
            };
        }
        else
        {
            httpRequest = new HttpRequestMessage(HttpMethod.Get, new Uri($"/a2a/tasks/{taskId}", UriKind.Relative));
        }

        httpRequest.Headers.Add(UserHeader, user);
        return client.SendAsync(httpRequest, cancellationToken);
    }

    private static async Task<JsonDocument> ListTasksAsync(
        HttpClient client,
        bool jsonRpc,
        string user,
        CancellationToken cancellationToken)
    {
        HttpRequestMessage httpRequest;
        if (jsonRpc)
        {
            string payload = JsonSerializer.Serialize(new
            {
                jsonrpc = "2.0",
                id = "3",
                method = "ListTasks",
                @params = new { pageSize = 50 }
            });
            httpRequest = new HttpRequestMessage(HttpMethod.Post, new Uri("/a2a", UriKind.Relative))
            {
                Content = new StringContent(payload, Encoding.UTF8, "application/json")
            };
        }
        else
        {
            httpRequest = new HttpRequestMessage(HttpMethod.Get, new Uri("/a2a/tasks?pageSize=50", UriKind.Relative));
        }

        httpRequest.Headers.Add(UserHeader, user);
        using HttpResponseMessage response = await client.SendAsync(httpRequest, cancellationToken);
        response.EnsureSuccessStatusCode();
        return JsonDocument.Parse(await response.Content.ReadAsStringAsync(cancellationToken));
    }

    private static async Task AssertTaskNotFoundAsync(HttpResponseMessage response, bool jsonRpc, CancellationToken cancellationToken)
    {
        string body = await response.Content.ReadAsStringAsync(cancellationToken);
        if (jsonRpc)
        {
            using JsonDocument doc = JsonDocument.Parse(body);
            Assert.True(doc.RootElement.TryGetProperty("error", out JsonElement error));
            Assert.Equal((int)A2AErrorCode.TaskNotFound, error.GetProperty("code").GetInt32());
        }
        else
        {
            Assert.Equal(HttpStatusCode.NotFound, response.StatusCode);
        }
    }

    private static async Task<AgentTask> WaitForTaskTerminalStateAsync(
        HttpClient client,
        bool jsonRpc,
        string user,
        string taskId,
        CancellationToken cancellationToken)
    {
        for (int attempt = 0; attempt < 100; attempt++)
        {
            using HttpResponseMessage response = await GetTaskAsync(client, jsonRpc, user, taskId, cancellationToken);
            response.EnsureSuccessStatusCode();
            string body = await response.Content.ReadAsStringAsync(cancellationToken);
            using JsonDocument doc = JsonDocument.Parse(body);
            JsonElement payload = jsonRpc ? doc.RootElement.GetProperty("result") : doc.RootElement;
            AgentTask task = JsonSerializer.Deserialize<AgentTask>(payload.GetRawText(), A2AJsonUtilities.DefaultOptions)!;
            if (task.Status.State is TaskState.Completed or TaskState.Failed or TaskState.Canceled)
            {
                return task;
            }

            await Task.Delay(20, cancellationToken);
        }

        throw new TimeoutException($"Task '{taskId}' did not reach a terminal state.");
    }

    private static async Task<string> WaitForCompletedTaskInListAsync(
        HttpClient client,
        bool jsonRpc,
        string user,
        CancellationToken cancellationToken)
    {
        for (int attempt = 0; attempt < 100; attempt++)
        {
            using JsonDocument list = await ListTasksAsync(client, jsonRpc, user, cancellationToken);
            JsonElement payload = jsonRpc ? list.RootElement.GetProperty("result") : list.RootElement;
            if (payload.TryGetProperty("tasks", out JsonElement tasks))
            {
                foreach (JsonElement taskElement in tasks.EnumerateArray())
                {
                    AgentTask task = JsonSerializer.Deserialize<AgentTask>(taskElement.GetRawText(), A2AJsonUtilities.DefaultOptions)!;
                    if (task.Status.State == TaskState.Completed)
                    {
                        return task.Id;
                    }
                }
            }

            await Task.Delay(20, cancellationToken);
        }

        throw new TimeoutException("Detached streaming task did not complete.");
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

    private sealed class CountingHeaderIsolationKeyProvider(Action onResolve) : IsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(
            IsolationKeyContext context,
            CancellationToken cancellationToken = default)
        {
            onResolve();
            string? key = context.GetHttpContext()?.Request.Headers[UserHeader].ToString();
            return new(string.IsNullOrEmpty(key) ? null : key);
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

    private sealed class TurnCountingAgent(string? name) : AIAgent
    {
        public override string? Name => name;

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default) =>
            new(new TestSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default) =>
            new(session.StateBag.Serialize());

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default) =>
            new(new TestSession(AgentSessionStateBag.Deserialize(serializedState)));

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

        private sealed class TestSession : AgentSession
        {
            public TestSession()
            {
            }

            public TestSession(AgentSessionStateBag stateBag)
                : base(stateBag)
            {
            }
        }
    }

    private sealed class GatedAgent(
        string? name,
        TaskCompletionSource executionStarted,
        TaskCompletionSource allowCompletion) : AIAgent
    {
        public override string? Name => name;

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default) =>
            new(new GatedSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default) =>
            new(session.StateBag.Serialize());

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default) =>
            new(new GatedSession(AgentSessionStateBag.Deserialize(serializedState)));

        protected override Task<AgentResponse> RunCoreAsync(IEnumerable<ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, CancellationToken cancellationToken = default) =>
            throw new NotSupportedException();

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            executionStarted.TrySetResult();
            await allowCompletion.Task.WaitAsync(cancellationToken).ConfigureAwait(false);
            session?.StateBag.SetValue("completed", "true");
            yield return new AgentResponseUpdate(ChatRole.Assistant, "done");
        }

        private sealed class GatedSession : AgentSession
        {
            public GatedSession()
            {
            }

            public GatedSession(AgentSessionStateBag stateBag)
                : base(stateBag)
            {
            }
        }
    }
}
