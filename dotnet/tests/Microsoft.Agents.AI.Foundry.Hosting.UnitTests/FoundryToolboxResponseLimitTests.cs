// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using Azure.Core;
using Microsoft.Agents.AI.Foundry.Hosting.TestUtilities;
using Microsoft.Agents.AI.Foundry.UnitTests.Hosting;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Moq;

namespace Microsoft.Agents.AI.Foundry.Hosting.UnitTests;

[Collection(FoundryProjectEndpointEnvFixture.Name)]
public sealed class FoundryToolboxResponseLimitTests
{
    private const int DefaultLimitBytes = 4 * 1024 * 1024;

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task ResolveAsync_OversizedDiscoverResponse_RejectsToolboxAsync(
        bool useEventStream,
        bool omitContentLength)
    {
        // Arrange
        var logs = new RecordingLoggerFactory();
        await using var server = await OversizedToolboxLoopbackServer.StartAsync();
        server.OversizedMethod = "server/discover";
        server.OversizedPayloadLength = DefaultLimitBytes + 1;
        server.UseEventStream = useEventStream;
        server.OmitContentLength = omitContentLength;

        var options = new FoundryToolboxServiceOptions { EndpointOverride = server.Endpoint };
        options.ToolboxNames.Add("oversized-discover");
        await using var service = new FoundryToolboxService(
            options,
            CreateCredential(),
            logs.CreateLogger<FoundryToolboxService>());
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: "call-0");
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));

        // Act
        var resolution = await scope.ResolveAsync(timeout.Token);

        // Assert
        Assert.Empty(resolution.Tools);
        Assert.Empty(resolution.Consents);
        Assert.DoesNotContain("initialize", server.RpcMethods);
        Assert.DoesNotContain("tools/list", server.RpcMethods);
        var warning = Assert.Single(logs.Entries, entry => entry.Level == LogLevel.Warning);
        Assert.Equal("LogToolboxUnavailableForResponse", warning.EventId.Name);
        Assert.NotNull(warning.Exception);
        Assert.False(warning.Exception is OperationCanceledException);
        Assert.Contains("limit", warning.Exception.ToString(), StringComparison.OrdinalIgnoreCase);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task ResolveAsync_OversizedInitializeResponse_RejectsToolboxAsync(
        bool useEventStream,
        bool omitContentLength)
    {
        // Arrange
        var logs = new RecordingLoggerFactory();
        await using var server = await OversizedToolboxLoopbackServer.StartAsync();
        server.OversizedMethod = "initialize";
        server.OversizedPayloadLength = DefaultLimitBytes + 1;
        server.UseEventStream = useEventStream;
        server.OmitContentLength = omitContentLength;

        var options = new FoundryToolboxServiceOptions { EndpointOverride = server.Endpoint };
        options.ToolboxNames.Add("oversized-init");
        await using var service = new FoundryToolboxService(
            options,
            CreateCredential(),
            logs.CreateLogger<FoundryToolboxService>());
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: "call-1");
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));

        // Act
        var resolution = await scope.ResolveAsync(timeout.Token);

        // Assert
        Assert.Empty(resolution.Tools);
        Assert.Empty(resolution.Consents);
        Assert.DoesNotContain("tools/list", server.RpcMethods);
        var warning = Assert.Single(logs.Entries, entry => entry.Level == LogLevel.Warning);
        Assert.Equal("LogToolboxUnavailableForResponse", warning.EventId.Name);
        Assert.NotNull(warning.Exception);
        Assert.False(warning.Exception is OperationCanceledException);
        Assert.Contains("limit", warning.Exception.ToString(), StringComparison.OrdinalIgnoreCase);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task ResolveAsync_OversizedToolsListResponse_RejectsToolboxAsync(
        bool useEventStream,
        bool omitContentLength)
    {
        // Arrange
        var logs = new RecordingLoggerFactory();
        await using var server = await OversizedToolboxLoopbackServer.StartAsync();
        server.OversizedMethod = "tools/list";
        server.OversizedPayloadLength = DefaultLimitBytes + 1;
        server.UseEventStream = useEventStream;
        server.OmitContentLength = omitContentLength;

        var options = new FoundryToolboxServiceOptions { EndpointOverride = server.Endpoint };
        options.ToolboxNames.Add("oversized-list");
        await using var service = new FoundryToolboxService(
            options,
            CreateCredential(),
            logs.CreateLogger<FoundryToolboxService>());
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: "call-2");
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));

        // Act
        var resolution = await scope.ResolveAsync(timeout.Token);

        // Assert
        Assert.Empty(resolution.Tools);
        Assert.Empty(resolution.Consents);
        var warning = Assert.Single(logs.Entries, entry => entry.Level == LogLevel.Warning);
        Assert.Equal("LogToolboxUnavailableForResponse", warning.EventId.Name);
        Assert.NotNull(warning.Exception);
        Assert.False(warning.Exception is OperationCanceledException);
        Assert.Contains("limit", warning.Exception.ToString(), StringComparison.OrdinalIgnoreCase);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task InvokeToolAsync_OversizedToolCallResponse_IsRejectedAsync(
        bool useEventStream,
        bool omitContentLength)
    {
        // Arrange
        await using var server = await OversizedToolboxLoopbackServer.StartAsync();
        server.OversizedMethod = "tools/call";
        server.OversizedPayloadLength = DefaultLimitBytes + 1;
        server.UseEventStream = useEventStream;
        server.OmitContentLength = omitContentLength;

        var options = new FoundryToolboxServiceOptions { EndpointOverride = server.Endpoint };
        options.ToolboxNames.Add("oversized-call");
        await using var service = new FoundryToolboxService(options, CreateCredential());
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: "call-3");
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        var resolution = await scope.ResolveAsync(timeout.Token);
        var function = Assert.IsAssignableFrom<AIFunction>(Assert.Single(resolution.Tools));

        // Act
        Exception? error = await Record.ExceptionAsync(
            async () => await function.InvokeAsync(new AIFunctionArguments(), timeout.Token));

        // Assert
        Assert.NotNull(error);
        if (useEventStream)
        {
            Assert.IsType<InvalidDataException>(error);
        }

        Assert.False(error is OperationCanceledException);
        Assert.Contains("limit", error.ToString(), StringComparison.OrdinalIgnoreCase);
    }

    [Theory]
    [InlineData(0, false)]
    [InlineData(-1, false)]
    [InlineData(0, true)]
    [InlineData(-1, true)]
    public void Options_NonPositiveResponseLimits_AreRejected(int limit, bool sseLimit)
    {
        // Arrange
        var options = new FoundryToolboxServiceOptions();

        // Act
        ArgumentOutOfRangeException error = Assert.Throws<ArgumentOutOfRangeException>(() =>
        {
            if (sseLimit)
            {
                options.MaxSseEventBytes = limit;
            }
            else
            {
                options.MaxResponseBodyBytes = limit;
            }
        });

        // Assert
        Assert.Equal("value", error.ParamName);
        Assert.Equal(DefaultLimitBytes, options.MaxResponseBodyBytes);
        Assert.Equal(DefaultLimitBytes, options.MaxSseEventBytes);
    }

    [Theory]
    [InlineData(false, 512, 2048, false)]
    [InlineData(true, 512, 2048, true)]
    [InlineData(false, 2048, 512, true)]
    [InlineData(true, 2048, 512, false)]
    public async Task InvokeToolAsync_ConfiguredResponseLimits_ApplyToSelectedResponseTypeAsync(
        bool useEventStream,
        int bodyLimit,
        int eventLimit,
        bool accepted)
    {
        // Arrange
        await using var server = await OversizedToolboxLoopbackServer.StartAsync();
        server.OversizedMethod = "tools/call";
        server.OversizedPayloadLength = 600;
        server.UseEventStream = useEventStream;

        var options = new FoundryToolboxServiceOptions
        {
            EndpointOverride = server.Endpoint,
            MaxResponseBodyBytes = bodyLimit,
            MaxSseEventBytes = eventLimit,
        };
        options.ToolboxNames.Add("configured-limits");
        await using var service = new FoundryToolboxService(options, CreateCredential());
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: "call-4");
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        var resolution = await scope.ResolveAsync(timeout.Token);
        var function = Assert.IsAssignableFrom<AIFunction>(Assert.Single(resolution.Tools));

        // Act
        if (accepted)
        {
            object? result = await function.InvokeAsync(new AIFunctionArguments(), timeout.Token);

            // Assert
            Assert.NotNull(result);
        }
        else
        {
            Exception? error = await Record.ExceptionAsync(
                async () => await function.InvokeAsync(new AIFunctionArguments(), timeout.Token));

            // Assert
            Assert.NotNull(error);
            Assert.False(error is OperationCanceledException);
            Assert.Contains("limit", error.ToString(), StringComparison.OrdinalIgnoreCase);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task InvokeToolAsync_CompressedToolCallResponse_UsesDecodedSizeAsync(bool useEventStream)
    {
        // Arrange
        await using var server = await OversizedToolboxLoopbackServer.StartAsync();
        server.OversizedMethod = "tools/call";
        server.OversizedPayloadLength = 4096;
        server.UseEventStream = useEventStream;
        server.CompressOversizedResponse = true;

        var options = new FoundryToolboxServiceOptions
        {
            EndpointOverride = server.Endpoint,
            MaxResponseBodyBytes = 1024,
            MaxSseEventBytes = 1024,
        };
        options.ToolboxNames.Add("compressed-call");
        await using var service = new FoundryToolboxService(options, CreateCredential())
        {
            PrimaryHttpMessageHandlerFactory = static () => new HttpClientHandler
            {
                UseCookies = false,
                AllowAutoRedirect = false,
                CheckCertificateRevocationList = true,
                AutomaticDecompression = DecompressionMethods.GZip,
            },
        };
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: "call-5");
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        var resolution = await scope.ResolveAsync(timeout.Token);
        var function = Assert.IsAssignableFrom<AIFunction>(Assert.Single(resolution.Tools));

        // Act
        Exception? error = await Record.ExceptionAsync(
            async () => await function.InvokeAsync(new AIFunctionArguments(), timeout.Token));

        // Assert
        Assert.NotNull(error);
        Assert.False(error is OperationCanceledException);
        Assert.Contains("limit", error.ToString(), StringComparison.OrdinalIgnoreCase);
        Assert.InRange(server.CompressedResponseBytes, 1, 1024);
    }

    /// <summary>Recognizes standard SSE line endings between individually valid events.</summary>
    [Theory]
    [InlineData("\n")]
    [InlineData("\r\n")]
    [InlineData("\r")]
    public async Task InvokeToolAsync_MultiEventSseWithinPerEventLimit_SucceedsAsync(string lineEnding)
    {
        // Arrange: 5 events of ~250 bytes each exceed the 512-byte per-event cap in aggregate,
        // but each individual event stays below 512 bytes.
        await using var server = await OversizedToolboxLoopbackServer.StartAsync();
        server.OversizedMethod = "tools/call";
        server.OversizedPayloadLength = 150;
        server.UseEventStream = true;
        server.ExtraSseEvents = 4;
        server.SseLineEnding = lineEnding;

        var options = new FoundryToolboxServiceOptions
        {
            EndpointOverride = server.Endpoint,
            MaxResponseBodyBytes = 2048,
            MaxSseEventBytes = 512,
        };
        options.ToolboxNames.Add("multi-event-sse");
        await using var service = new FoundryToolboxService(options, CreateCredential());
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: "call-6");
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        var resolution = await scope.ResolveAsync(timeout.Token);
        var function = Assert.IsAssignableFrom<AIFunction>(Assert.Single(resolution.Tools));

        // Act
        object? result = await function.InvokeAsync(new AIFunctionArguments(), timeout.Token);

        // Assert
        Assert.NotNull(result);
    }

    [Fact]
    public async Task CreateToolboxHttpMessageHandler_NonSuccessEventStream_EnforcesBodyLimitAsync()
    {
        // Arrange: a non-2xx response with Content-Type text/event-stream must use MaxResponseBodyBytes,
        // not reset per SSE event boundary.
        var endpoint = new Uri("https://trusted.example.com/toolboxes/test/mcp");
        string multiEventError = string.Concat(Enumerable.Repeat("data: err\n\n", 40));
        using var stubPrimary = new StaticResponseHandler(HttpStatusCode.BadRequest, "text/event-stream", multiEventError);
        using var handler = FoundryToolboxService.CreateToolboxHttpMessageHandler(
            endpoint,
            CreateCredential(),
            FoundryToolboxServiceOptions.DefaultTokenScope,
            featuresHeader: null,
            primaryHandler: stubPrimary,
            maxResponseBodyBytes: 64,
            maxSseEventBytes: 4096);
        using var invoker = new HttpMessageInvoker(handler);
        using var request = new HttpRequestMessage(HttpMethod.Post, endpoint);

        // Act
        HttpRequestException error = await Assert.ThrowsAsync<HttpRequestException>(
            () => invoker.SendAsync(request, CancellationToken.None));

        // Assert
        Assert.Contains("limit", error.Message, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void CreateToolboxHttpMessageHandler_Dispose_DisposesOwnedInnerHandler()
    {
        // Arrange
        var endpoint = new Uri("https://trusted.example.com/toolboxes/test/mcp");
        var trackingPrimary = new StaticResponseHandler(HttpStatusCode.OK, "application/json", "{}");
        var handler = FoundryToolboxService.CreateToolboxHttpMessageHandler(
            endpoint,
            CreateCredential(),
            FoundryToolboxServiceOptions.DefaultTokenScope,
            featuresHeader: null,
            primaryHandler: trackingPrimary);

        // Act
        handler.Dispose();

        // Assert
        Assert.True(trackingPrimary.IsDisposed);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LimitedReadStream_ReadAfterLimitExceeded_ContinuesToThrowAsync(bool isEventStream)
    {
        // Arrange
        using var source = new MemoryStream(Encoding.UTF8.GetBytes(new string('a', 64)));
        using var limited = new McpResponseLimitHandler.LimitedReadStream(source, limit: 16, isEventStream);
        byte[] buffer = new byte[32];
        Type expectedException = isEventStream ? typeof(InvalidDataException) : typeof(HttpRequestException);

        // Act & Assert
        await Assert.ThrowsAsync(expectedException, () => limited.ReadAsync(buffer, CancellationToken.None).AsTask());
        await Assert.ThrowsAsync(expectedException, () => limited.ReadAsync(buffer.AsMemory(0, 1), CancellationToken.None).AsTask());
    }

    private static TokenCredential CreateCredential()
    {
        var credential = new Mock<TokenCredential>();
        credential
            .Setup(c => c.GetTokenAsync(It.IsAny<TokenRequestContext>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new AccessToken("test-token", DateTimeOffset.UtcNow.AddHours(1)));
        return credential.Object;
    }

    private sealed class OversizedToolboxLoopbackServer : IAsyncDisposable
    {
        private readonly WebApplication _app;
        private readonly ConcurrentQueue<string> _rpcMethods = new();
        private int _sessionCount;

        private OversizedToolboxLoopbackServer(WebApplication app)
        {
            this._app = app;
        }

        internal string Endpoint => this._app.Urls.Single();

        internal IReadOnlyList<string> RpcMethods => [.. this._rpcMethods];

        internal string? OversizedMethod { get; set; }

        internal int OversizedPayloadLength { get; set; } = DefaultLimitBytes + 1;

        internal bool UseEventStream { get; set; }

        internal bool OmitContentLength { get; set; }

        internal bool CompressOversizedResponse { get; set; }

        internal int CompressedResponseBytes { get; private set; }

        internal int ExtraSseEvents { get; set; }

        internal string SseLineEnding { get; set; } = "\n";

        internal static async Task<OversizedToolboxLoopbackServer> StartAsync()
        {
            var builder = WebApplication.CreateBuilder();
            builder.WebHost.UseUrls("http://127.0.0.1:0");
            builder.Logging.ClearProviders();
            var app = builder.Build();
            var server = new OversizedToolboxLoopbackServer(app);
            app.Run(server.HandleAsync);
            await app.StartAsync();
            return server;
        }

        public ValueTask DisposeAsync() => this._app.DisposeAsync();

        private async Task HandleAsync(HttpContext context)
        {
            if (!HttpMethods.IsPost(context.Request.Method))
            {
                context.Response.StatusCode = HttpMethods.IsDelete(context.Request.Method)
                    ? StatusCodes.Status200OK
                    : StatusCodes.Status405MethodNotAllowed;
                return;
            }

            var request = (await JsonNode.ParseAsync(context.Request.Body, cancellationToken: context.RequestAborted))!;
            var rpcMethod = request["method"]?.GetValue<string>() ?? string.Empty;
            this._rpcMethods.Enqueue(rpcMethod);

            if (request["id"] is not { } id)
            {
                context.Response.StatusCode = StatusCodes.Status202Accepted;
                return;
            }

            bool isTarget = string.Equals(rpcMethod, this.OversizedMethod, StringComparison.Ordinal);
            JsonObject envelope;
            switch (rpcMethod)
            {
                case "server/discover":
                    envelope = isTarget
                        ? new JsonObject
                        {
                            ["jsonrpc"] = "2.0",
                            ["id"] = id.DeepClone(),
                            ["result"] = this.BuildDiscoverResult(),
                        }
                        : new JsonObject
                        {
                            ["jsonrpc"] = "2.0",
                            ["id"] = id.DeepClone(),
                            ["error"] = new JsonObject { ["code"] = -32601, ["message"] = "Method not found" },
                        };
                    break;

                case "initialize":
                    envelope = new JsonObject
                    {
                        ["jsonrpc"] = "2.0",
                        ["id"] = id.DeepClone(),
                        ["result"] = this.BuildInitializeResult(context, request, isTarget),
                    };
                    break;

                case "tools/list":
                    envelope = new JsonObject
                    {
                        ["jsonrpc"] = "2.0",
                        ["id"] = id.DeepClone(),
                        ["result"] = this.BuildToolsListResult(isTarget),
                    };
                    break;

                case "tools/call":
                    envelope = new JsonObject
                    {
                        ["jsonrpc"] = "2.0",
                        ["id"] = id.DeepClone(),
                        ["result"] = this.BuildToolsCallResult(isTarget),
                    };
                    break;

                default:
                    envelope = new JsonObject
                    {
                        ["jsonrpc"] = "2.0",
                        ["id"] = id.DeepClone(),
                        ["error"] = new JsonObject { ["code"] = -32601, ["message"] = "Method not found" },
                    };
                    break;
            }

            string json = envelope.ToJsonString();

            bool sendSse = isTarget && this.UseEventStream;
            string bodyText;
            if (sendSse)
            {
                var sb = new StringBuilder();
                for (int i = 0; i < this.ExtraSseEvents; i++)
                {
                    sb.Append("event: message\ndata: ");
                    sb.Append(new JsonObject
                    {
                        ["jsonrpc"] = "2.0",
                        ["method"] = "notifications/progress",
                        ["params"] = new JsonObject { ["progress"] = i, ["pad"] = new string('p', this.OversizedPayloadLength) },
                    }.ToJsonString());
                    sb.Append("\n\n");
                }

                sb.Append("event: message\ndata: ");
                sb.Append(json);
                sb.Append("\n\n");
                bodyText = sb.ToString().Replace("\n", this.SseLineEnding, StringComparison.Ordinal);
            }
            else
            {
                bodyText = json;
            }

            byte[] rawBytes = Encoding.UTF8.GetBytes(bodyText);
            byte[] wireBytes = rawBytes;

            context.Response.ContentType = sendSse ? "text/event-stream" : "application/json";
            if (isTarget && this.CompressOversizedResponse)
            {
                using var ms = new MemoryStream();
                using (var gzip = new GZipStream(ms, CompressionLevel.Optimal, leaveOpen: true))
                {
                    gzip.Write(rawBytes, 0, rawBytes.Length);
                }

                wireBytes = ms.ToArray();
                this.CompressedResponseBytes = wireBytes.Length;
                context.Response.Headers.ContentEncoding = "gzip";
            }

            if (isTarget && this.OmitContentLength)
            {
                const int ChunkSize = 65536;
                try
                {
                    for (int offset = 0; offset < wireBytes.Length; offset += ChunkSize)
                    {
                        int count = Math.Min(ChunkSize, wireBytes.Length - offset);
                        await context.Response.Body.WriteAsync(wireBytes.AsMemory(offset, count), context.RequestAborted);
                        await context.Response.Body.FlushAsync(context.RequestAborted);
                    }
                }
                catch (Exception) when (context.RequestAborted.IsCancellationRequested)
                {
                    // Expected when the client aborts an oversized chunked response early.
                }

                return;
            }

            context.Response.ContentLength = wireBytes.Length;
            try
            {
                await context.Response.Body.WriteAsync(wireBytes, context.RequestAborted);
            }
            catch (Exception) when (context.RequestAborted.IsCancellationRequested)
            {
                // Expected when the client rejects the response early.
            }
        }

        private JsonObject BuildDiscoverResult() =>
            new()
            {
                ["supportedVersions"] = new JsonArray("2026-07-28"),
                ["capabilities"] = new JsonObject { ["tools"] = new JsonObject() },
                ["pad"] = new string('a', this.OversizedPayloadLength),
            };

        private JsonObject BuildInitializeResult(HttpContext context, JsonNode request, bool oversized)
        {
            context.Response.Headers["Mcp-Session-Id"] = $"session-{Interlocked.Increment(ref this._sessionCount)}";
            return new JsonObject
            {
                ["protocolVersion"] = request["params"]!["protocolVersion"]!.DeepClone(),
                ["capabilities"] = new JsonObject { ["tools"] = new JsonObject() },
                ["serverInfo"] = new JsonObject
                {
                    ["name"] = oversized ? new string('a', this.OversizedPayloadLength) : "toolbox-loopback",
                    ["version"] = "1.0",
                },
            };
        }

        private JsonObject BuildToolsListResult(bool oversized) =>
            new()
            {
                ["tools"] = new JsonArray(new JsonObject
                {
                    ["name"] = "get_weather",
                    ["description"] = oversized ? new string('a', this.OversizedPayloadLength) : "Returns weather.",
                    ["inputSchema"] = JsonNode.Parse("""{"type":"object","properties":{}}"""),
                }),
            };

        private JsonObject BuildToolsCallResult(bool oversized) =>
            new()
            {
                ["content"] = new JsonArray(new JsonObject
                {
                    ["type"] = "text",
                    ["text"] = oversized ? new string('a', this.OversizedPayloadLength) : "ok",
                }),
            };
    }

    private sealed class StaticResponseHandler(HttpStatusCode statusCode, string mediaType, string body) : HttpMessageHandler
    {
        internal bool IsDisposed { get; private set; }

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken) =>
            Task.FromResult(new HttpResponseMessage(statusCode)
            {
                RequestMessage = request,
                Content = new StringContent(body, Encoding.UTF8, mediaType),
            });

        protected override void Dispose(bool disposing)
        {
            this.IsDisposed = true;
            base.Dispose(disposing);
        }
    }
}
