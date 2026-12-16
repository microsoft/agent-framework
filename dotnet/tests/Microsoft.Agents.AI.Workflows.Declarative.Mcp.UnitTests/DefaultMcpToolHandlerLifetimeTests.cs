// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Dynamic;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using ModelContextProtocol;
using ModelContextProtocol.Client;
using Moq;
using Moq.Protected;

namespace Microsoft.Agents.AI.Workflows.Declarative.Mcp.UnitTests;

/// <summary>
/// Functional session-lifetime tests using in-memory and loopback HTTP transports and inert tool results.
/// </summary>
public sealed class DefaultMcpToolHandlerLifetimeTests
{
    [Fact]
    public async Task ResponseLimits_BodylessResponse_IsReturnedUnchangedAsync()
    {
        // Arrange
        using HttpRequestMessage request = new(HttpMethod.Post, "https://mcp.example/api");
        using HttpResponseMessage response = new(HttpStatusCode.Accepted);
        Mock<HttpMessageHandler> inner = new() { CallBase = true };
        inner.Protected()
            .Setup<Task<HttpResponseMessage>>("SendAsync", ItExpr.IsAny<HttpRequestMessage>(), ItExpr.IsAny<CancellationToken>())
            .ReturnsAsync(response);
        using McpResponseLimitHandler handler = new(inner.Object, 1024, 1024);
        using HttpMessageInvoker client = new(handler);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        HttpResponseMessage result = await client.SendAsync(request, timeout.Token);

        // Assert
        Assert.Same(response, result);
#if !NET
        Assert.Null(result.Content);
#endif
    }

    /// <summary>
    /// Normal consumers can buffer the complete response without losing its headers or payload.
    /// </summary>
    [Fact]
    public async Task ResponseLimits_CopyToAsyncPreservesResponseBodyAndHeadersAsync()
    {
        // Arrange
        const string Payload = """{"label":"café"}""";
        using HttpRequestMessage request = new(HttpMethod.Post, "https://mcp.example/api");
        using HttpResponseMessage response = new(HttpStatusCode.OK)
        {
            Content = new StringContent(Payload, Encoding.UTF8, "application/json")
        };
        response.Content.Headers.Add("X-Example", "value");
        Mock<HttpMessageHandler> inner = new() { CallBase = true };
        inner.Protected()
            .Setup<Task<HttpResponseMessage>>("SendAsync", ItExpr.IsAny<HttpRequestMessage>(), ItExpr.IsAny<CancellationToken>())
            .ReturnsAsync(response);
        using McpResponseLimitHandler handler = new(inner.Object, Encoding.UTF8.GetByteCount(Payload), 1024);
        using HttpMessageInvoker client = new(handler);
        using MemoryStream buffer = new();
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        HttpResponseMessage result = await client.SendAsync(request, timeout.Token);
#if NET
        await result.Content.CopyToAsync(buffer, timeout.Token);
#else
        await result.Content.CopyToAsync(buffer);
#endif

        // Assert
        Assert.Equal("application/json", result.Content.Headers.ContentType?.MediaType);
        Assert.Equal("value", Assert.Single(result.Content.Headers.GetValues("X-Example")));
        Assert.Equal(Payload, Encoding.UTF8.GetString(buffer.ToArray()));
    }

#if NET
    /// <summary>
    /// Span-based reads honor the caller's slice and report EOF at the exact body size.
    /// </summary>
    [Fact]
    public void ResponseLimits_SpanReadWritesOnlyWithinRequestedSlice()
    {
        // Arrange
        using Stream stream = new McpResponseLimitHandler.LimitedReadStream(
            new MemoryStream(Encoding.UTF8.GetBytes("abc")), limit: 3, isEventStream: false);
        byte[] buffer = Encoding.UTF8.GetBytes(".....");

        // Act
        int first = stream.Read(buffer.AsSpan(1, 2));
        int second = stream.Read(buffer.AsSpan(3, 1));
        int eof = stream.Read(buffer.AsSpan(4, 1));

        // Assert
        Assert.Equal(2, first);
        Assert.Equal(1, second);
        Assert.Equal(0, eof);
        Assert.Equal(".abc.", Encoding.UTF8.GetString(buffer));
    }
#endif

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task ResponseLimits_OversizedToolResult_IsRejectedAsync(bool useEventStream, bool omitContentLength)
    {
        // Arrange
        using ProtocolStub stub = new()
        {
            UseEventStreamResult = useEventStream,
            ToolResultText = new string('a', (4 * 1024 * 1024) + 1),
            OmitContentLength = omitContentLength
        };
        DefaultMcpToolHandler handler = CreateHandler(stub, "2025-11-25");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(15));

        // Act
        Exception? error = await Record.ExceptionAsync(() => InvokeAsync(handler, "ping", timeout.Token));

        // Assert
        Assert.NotNull(error);
        if (useEventStream)
        {
            Assert.IsType<InvalidDataException>(error);
        }

        Assert.Contains("limit", error.ToString(), StringComparison.OrdinalIgnoreCase);
        Assert.False(error is OperationCanceledException);
        Assert.Equal(1, stub.Initializations);
    }

    [Theory]
    [InlineData(false, 512, 2048, false)]
    [InlineData(true, 512, 2048, true)]
    [InlineData(false, 2048, 512, true)]
    [InlineData(true, 2048, 512, false)]
    public async Task ResponseLimits_Configuration_AppliesToSelectedResponseTypeAsync(
        bool useEventStream, int bodyLimit, int eventLimit, bool accepted)
    {
        // Arrange
        using ProtocolStub stub = new() { UseEventStreamResult = useEventStream, ToolResultText = new string('a', 600) };
        DefaultMcpToolHandler handler = CreateHandler(stub, "2025-11-25", bodyLimit: bodyLimit, eventLimit: eventLimit);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        if (accepted)
        {
            McpServerToolResultContent result = await InvokeAsync(handler, "ping", timeout.Token);

            // Assert
            Assert.NotNull(result.Outputs);
            Assert.Equal(stub.ToolResultText, Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        }
        else
        {
            Exception? error = await Record.ExceptionAsync(() => InvokeAsync(handler, "ping", timeout.Token));

            // Assert
            Assert.NotNull(error);
            Assert.Contains("limit", error.ToString(), StringComparison.OrdinalIgnoreCase);
            Assert.False(error is OperationCanceledException);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ResponseLimits_CompressedToolResult_UsesDecodedSizeAsync(bool useEventStream)
    {
        // Arrange
        using ProtocolStub stub = new()
        {
            UseEventStreamResult = useEventStream,
            ToolResultText = new string('a', 4096),
            CompressToolResult = true
        };
        await using LoopbackMcpServer server = new(stub);
        ServiceCollection services = new();
        services.AddHttpClient("workflow-mcp")
            .ConfigurePrimaryHttpMessageHandler(() => new HttpClientHandler
            {
                AllowAutoRedirect = false,
                UseCookies = false,
                CheckCertificateRevocationList = true,
                AutomaticDecompression = DecompressionMethods.GZip
            });
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        DefaultMcpToolHandler handler = new(
            [new Uri(server.Endpoint).Authority], serviceProvider.GetRequiredService<IHttpMessageHandlerFactory>(), "workflow-mcp")
        {
            ProtocolVersion = "2025-11-25",
            MaxResponseBodyBytes = 1024,
            MaxSseEventBytes = 1024
        };
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        Exception? error = await Record.ExceptionAsync(() => handler.InvokeToolAsync(
            server.Endpoint, null, "ping", null, null, null, timeout.Token));

        // Assert
        Assert.NotNull(error);
        Assert.Contains("limit", error.ToString(), StringComparison.OrdinalIgnoreCase);
        Assert.False(error is OperationCanceledException);
        Assert.InRange(stub.CompressedToolResultBytes, 1, 1024);
    }

    [Theory]
    [InlineData("\n", false)]
    [InlineData("\r", false)]
    [InlineData("\r\n", false)]
    [InlineData("\n", true)]
    [InlineData("\r", true)]
    [InlineData("\r\n", true)]
    public async Task ResponseLimits_EventBoundaries_ResetAcrossFragmentedReadsAsync(string newline, bool useAsync)
    {
        // Arrange
        string first = $"data: first{newline}{newline}";
        string second = $"data: other{newline}{newline}";
        byte[] bytes = Encoding.UTF8.GetBytes(first + second);
        using MemoryStream source = new(bytes);
        using McpResponseLimitHandler.LimitedReadStream limited = new(source, Encoding.UTF8.GetByteCount(first), isEventStream: true);
        using MemoryStream result = new();
        byte[] buffer = new byte[1];
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        int read;
        while ((read = useAsync
#if NET
            ? await limited.ReadAsync(buffer, timeout.Token)
#else
            ? await limited.ReadAsync(buffer, 0, buffer.Length, timeout.Token)
#endif
            : limited.Read(buffer, 0, buffer.Length)) > 0)
        {
            result.Write(buffer, 0, read);
        }

        // Assert
        Assert.Equal(bytes, result.ToArray());
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ResponseLimits_ByteBoundary_AllowsExactSizeAndRejectsNextByteAsync(bool useEventStream)
    {
        // Arrange
        byte[] bytes = Encoding.UTF8.GetBytes(useEventStream ? "data: \u00e9\ndata: b\n\n" : "\u00e9abc");
        using MemoryStream source = new(bytes);
        using McpResponseLimitHandler.LimitedReadStream limited = new(source, bytes.Length - 1, useEventStream);
        byte[] buffer = new byte[bytes.Length - 1];
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
#if NET
        int read = await limited.ReadAsync(buffer, timeout.Token);
        Exception error = await Assert.ThrowsAsync(useEventStream ? typeof(InvalidDataException) : typeof(HttpRequestException),
            () => limited.ReadAsync(buffer.AsMemory(0, 1), timeout.Token).AsTask());
#else
        int read = await limited.ReadAsync(buffer, 0, buffer.Length, timeout.Token);
        Exception error = await Assert.ThrowsAsync(useEventStream ? typeof(InvalidDataException) : typeof(HttpRequestException),
            () => limited.ReadAsync(buffer, 0, 1, timeout.Token));
#endif

        // Assert
        Assert.Equal(buffer.Length, read);
        Assert.Contains("limit", error.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(false, 0)]
    [InlineData(true, 0)]
    [InlineData(false, 20)]
    [InlineData(true, 20)]
    public async Task ResponseLimits_UnknownLength_StopsReadingAtFirstExcessByteAsync(bool useEventStream, int initialReadCount)
    {
        // Arrange
        using MemoryStream source = new(Encoding.UTF8.GetBytes(new string('a', 500)));
        using McpResponseLimitHandler.LimitedReadStream limited = new(source, 32, useEventStream);
        byte[] buffer = new byte[500];
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
#if NET
        int read = await limited.ReadAsync(buffer.AsMemory(0, initialReadCount), timeout.Token);
        await Assert.ThrowsAsync(useEventStream ? typeof(InvalidDataException) : typeof(HttpRequestException),
            () => limited.ReadAsync(buffer, timeout.Token).AsTask());
#else
        int read = await limited.ReadAsync(buffer, 0, initialReadCount, timeout.Token);
        await Assert.ThrowsAsync(useEventStream ? typeof(InvalidDataException) : typeof(HttpRequestException),
            () => limited.ReadAsync(buffer, 0, buffer.Length, timeout.Token));
#endif

        // Assert
        Assert.Equal(initialReadCount, read);
        Assert.Equal(33, source.Position);
    }

    [Theory]
    [InlineData(0, false)]
    [InlineData(-1, false)]
    [InlineData(0, true)]
    [InlineData(-1, true)]
    public void ResponseLimits_NonPositiveConfiguration_IsRejected(int limit, bool eventLimit)
    {
        // Arrange
        using ProtocolStub stub = new();

        // Act
        ArgumentOutOfRangeException error = Assert.Throws<ArgumentOutOfRangeException>(() =>
            CreateHandler(stub, bodyLimit: eventLimit ? 1024 : limit, eventLimit: eventLimit ? limit : 1024));

        // Assert
        Assert.Equal("value", error.ParamName);
        Assert.Empty(stub.Handlers);
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, true)]
    public async Task Factory_InvalidTransportSettings_RejectBeforeInitializationAsync(bool allowAutoRedirect, bool useCookies)
    {
        // Arrange
        using ProtocolStub stub = new();
        await using LoopbackMcpServer server = new(stub);
        ServiceCollection services = new();
        services.AddHttpClient("workflow-mcp")
            .ConfigurePrimaryHttpMessageHandler(() => new HttpClientHandler
            {
                AllowAutoRedirect = allowAutoRedirect,
                UseCookies = useCookies,
                CheckCertificateRevocationList = true
            });
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        DefaultMcpToolHandler handler = new(
            [new Uri(server.Endpoint).Authority], serviceProvider.GetRequiredService<IHttpMessageHandlerFactory>(), "workflow-mcp");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        Exception? error = await Record.ExceptionAsync(() => handler.InvokeToolAsync(
            server.Endpoint, null, "ping", null, null, null, timeout.Token));

        // Assert
        Assert.IsType<InvalidOperationException>(error);
        Assert.Equal(0, stub.Initializations);
        Assert.Equal(0, server.RequestCount);
    }

    [Theory]
    [InlineData(307)]
    [InlineData(308)]
    public async Task Factory_RedirectResponse_DoesNotContactOtherDestinationAsync(int statusCode)
    {
        // Arrange
        using ProtocolStub destinationStub = new();
        await using LoopbackMcpServer destination = new(destinationStub);
        using ProtocolStub originStub = new()
        {
            RedirectEndpoint = new Uri(destination.Endpoint),
            RedirectStatusCode = (HttpStatusCode)statusCode
        };
        await using LoopbackMcpServer origin = new(originStub);
        ServiceCollection services = new();
        services.AddHttpClient("workflow-mcp")
            .ConfigurePrimaryHttpMessageHandler(() => new HttpClientHandler
            {
                AllowAutoRedirect = false,
                UseCookies = false,
                CheckCertificateRevocationList = true
            });
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        DefaultMcpToolHandler handler = new(
            [new Uri(origin.Endpoint).Authority], serviceProvider.GetRequiredService<IHttpMessageHandlerFactory>(), "workflow-mcp");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        Exception? error = await Record.ExceptionAsync(() => handler.InvokeToolAsync(
            origin.Endpoint, null, "ping", null, null, null, timeout.Token));

        // Assert
        Assert.NotNull(error);
        Assert.True(origin.RequestCount > 0);
        Assert.Equal(0, destination.RequestCount);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Factory_UnsupportedPipeline_RejectsBeforeSendingAsync(bool incomplete)
    {
        // Arrange
        using HttpMessageHandler pipeline = incomplete
            ? new Mock<DelegatingHandler> { CallBase = true }.Object
            : new Mock<HttpMessageHandler> { CallBase = true }.Object;
        Mock<IHttpMessageHandlerFactory> factory = new();
        factory.Setup(f => f.CreateHandler("workflow-mcp")).Returns(pipeline);
        DefaultMcpToolHandler handler = new(["mcp.example"], factory.Object, "workflow-mcp");

        // Act
        await Assert.ThrowsAsync<InvalidOperationException>(() => handler.InvokeToolAsync(
            "https://mcp.example/api", null, "ping", null, null, null));

        // Assert
        factory.Verify(f => f.CreateHandler("workflow-mcp"), Times.Once);
    }

    [Theory]
    [InlineData(null)]
    [InlineData("2025-11-25")]
    public async Task Factory_LoopbackInvocations_ReuseHandlerAndDisposeSeparateSessionsBeforeReturningAsync(string? protocolVersion)
    {
        // Arrange
        using ProtocolStub stub = new();
        await using LoopbackMcpServer server = new(stub);
        int primaryHandlersCreated = 0;
        ServiceCollection services = new();
        services.AddHttpClient("workflow-mcp")
            .ConfigurePrimaryHttpMessageHandler(() =>
            {
                Interlocked.Increment(ref primaryHandlersCreated);
                return new HttpClientHandler
                {
                    UseCookies = false,
                    AllowAutoRedirect = false,
                    CheckCertificateRevocationList = true
                };
            });
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        DefaultMcpToolHandler handler = new([new Uri(server.Endpoint).Authority], serviceProvider.GetRequiredService<IHttpMessageHandlerFactory>(), "workflow-mcp")
        {
            ProtocolVersion = protocolVersion
        };
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(30));

        // Act
        McpServerToolResultContent first = await handler.InvokeToolAsync(
            server.Endpoint, null, "session", null, null, null, timeout.Token);

        // Assert
        Assert.NotNull(first.Outputs);
        string firstSession = Assert.IsType<TextContent>(Assert.Single(first.Outputs)).Text;
        Assert.Equal(1, stub.Initializations);
        Assert.Equal(1, stub.Terminations);
        Assert.Equal(firstSession, Assert.Single(server.TerminatedSessions));

        // Act
        McpServerToolResultContent second = await handler.InvokeToolAsync(
            server.Endpoint, null, "session", null, null, null, timeout.Token);

        // Assert
        Assert.NotNull(second.Outputs);
        string secondSession = Assert.IsType<TextContent>(Assert.Single(second.Outputs)).Text;
        Assert.NotEqual(firstSession, secondSession);
        Assert.Equal(2, stub.Initializations);
        Assert.Equal(2, stub.Terminations);
        Assert.Equal(new[] { firstSession, secondSession }, server.TerminatedSessions);
        Assert.Equal(1, primaryHandlersCreated);
    }

    [Fact]
    public async Task LoopbackServer_RequestFailureDuringShutdown_IsNotSuppressedAsync()
    {
        // Arrange
        InvalidOperationException failure = new("request processing failed");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));
        using SemaphoreSlim started = new(0);
        TaskCompletionSource<bool> shutdown = new(TaskCreationOptions.RunContinuationsAsynchronously);
        ProtocolStub stub = new()
        {
            BeforeOperationAsync = async token =>
            {
                using CancellationTokenRegistration registration = token.Register(() => shutdown.SetResult(true));
                started.Release();
                await shutdown.Task;
                throw failure;
            }
        };

        // Act
        InvalidOperationException error = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
        {
            await using LoopbackMcpServer server = new(stub);
            using TcpClient client = new();
            await client.ConnectAsync(IPAddress.Loopback, new Uri(server.Endpoint).Port);
            using NetworkStream stream = client.GetStream();
            const string Body = """{"jsonrpc":"2.0","id":1,"method":"tools/list"}""";
            byte[] request = Encoding.ASCII.GetBytes(
                $"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: {Body.Length}\r\n\r\n{Body}");
#if NET
            await stream.WriteAsync(request, timeout.Token);
#else
            await stream.WriteAsync(request, 0, request.Length, timeout.Token);
#endif
            await started.WaitAsync(timeout.Token);
        });

        // Assert
        Assert.Same(failure, error);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Factory_CyclicPipeline_RejectsBeforeSendingAsync(bool multipleHandlers)
    {
        // Arrange
        using HttpMessageHandler primary = Mock.Of<HttpMessageHandler>();
        using DelegatingHandler first = new Mock<DelegatingHandler> { CallBase = true }.Object;
        using DelegatingHandler second = new Mock<DelegatingHandler> { CallBase = true }.Object;
        first.InnerHandler = multipleHandlers ? second : first;
        second.InnerHandler = first;
        Mock<IHttpMessageHandlerFactory> factory = new();
        factory.Setup(f => f.CreateHandler("workflow-mcp")).Returns(first);
        DefaultMcpToolHandler handler = new(["mcp.example"], factory.Object, "workflow-mcp");

        // Act
        Task<Exception?> invocation = Task.Run(async () => await Record.ExceptionAsync(() => handler.InvokeToolAsync(
            "https://mcp.example/api", null, "ping", null, null, null, TestContext.Current.CancellationToken)));
        try
        {
            // Assert
            Task completed = await Task.WhenAny(invocation, Task.Delay(TimeSpan.FromSeconds(5), TestContext.Current.CancellationToken));
            Assert.True(ReferenceEquals(invocation, completed), "Cyclic pipeline validation did not complete.");
            InvalidOperationException exception = Assert.IsType<InvalidOperationException>(await invocation);
            Assert.Contains("cycle", exception.Message, StringComparison.Ordinal);
            factory.Verify(f => f.CreateHandler("workflow-mcp"), Times.Once);
        }
        finally
        {
            // Break the cycle before disposing the handlers.
            first.InnerHandler = primary;
            second.InnerHandler = primary;
            await invocation;
        }
    }

    [Theory]
    [InlineData(null, 2)]
    [InlineData("2025-11-25", 0)]
    public async Task ProtocolSelection_PreservesPerInvocationInitializationAsync(string? protocolVersion, int expectedDiscoveries)
    {
        // Arrange
        using ProtocolStub stub = new();
        DefaultMcpToolHandler handler = CreateHandler(stub, protocolVersion);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent first = await InvokeAsync(handler, "session", timeout.Token);
        McpServerToolResultContent second = await InvokeAsync(handler, "session", timeout.Token);

        // Assert
        Assert.NotNull(first.Outputs);
        Assert.NotNull(second.Outputs);
        Assert.NotEqual(
            Assert.IsType<TextContent>(Assert.Single(first.Outputs)).Text,
            Assert.IsType<TextContent>(Assert.Single(second.Outputs)).Text);
        Assert.Equal(expectedDiscoveries, stub.DiscoverRequests);
        Assert.Equal(2, stub.Initializations);
        Assert.Equal(2, stub.Terminations);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task ExplicitNewProtocol_DiscoversWithoutLegacyFallbackAsync(bool supportsDiscovery)
    {
        // Arrange
        using ProtocolStub stub = new() { SupportsDiscovery = supportsDiscovery };
        DefaultMcpToolHandler handler = CreateHandler(stub, "2026-07-28");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        if (supportsDiscovery)
        {
            McpServerToolResultContent result = await InvokeAsync(handler, "ping", timeout.Token);
            Assert.NotNull(result.Outputs);
            Assert.Equal("ok", Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        }
        else
        {
            await Assert.ThrowsAsync<McpException>(() => InvokeAsync(handler, "ping", timeout.Token));
        }

        // Assert
        Assert.Equal(1, stub.DiscoverRequests);
        Assert.Equal(0, stub.Initializations);
        Assert.Equal(0, stub.Terminations);
        Assert.Single(stub.Handlers).Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
    }

    [Fact]
    public async Task ExplicitLegacyProtocol_RejectsVersionMismatchAndDisposesResourcesAsync()
    {
        // Arrange
        using ProtocolStub stub = new()
        {
            InitializationProtocolVersion = "2025-06-18",
            OnOperation = _ => Assert.Fail("A tool must not run after a protocol version mismatch.")
        };
        DefaultMcpToolHandler handler = CreateHandler(stub, "2025-11-25");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpException exception = await Assert.ThrowsAsync<McpException>(() => InvokeAsync(handler, "ping", timeout.Token));

        // Assert
        Assert.Contains("protocol version mismatch", exception.Message);
        Assert.Equal(0, stub.DiscoverRequests);
        Assert.Equal(1, stub.Initializations);
        Assert.Equal(1, stub.Terminations);
        Assert.Single(stub.Handlers).Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RequestOnlyInvocation_DoesNotOpenStandaloneStreamAsync(bool useEventStream)
    {
        // Arrange
        using ProtocolStub stub = new() { UseEventStreamResult = useEventStream };
        DefaultMcpToolHandler handler = CreateHandler(stub);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent result = await InvokeAsync(handler, "ping", timeout.Token);

        // Assert
        Assert.NotNull(result.Outputs);
        Assert.Equal("ok", Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        Assert.Equal(0, stub.StandaloneGetRequests);
        Assert.Equal(1, stub.Initializations);
        Assert.Equal(1, stub.Terminations);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ToolCall_ForwardsArgumentsFromEitherDictionaryShapeAsync(bool useMutableOnlyDictionary)
    {
        // Arrange
        IDictionary<string, object?> arguments = useMutableOnlyDictionary
            ? new ExpandoObject()
            : new Dictionary<string, object?>();
        arguments["query"] = "gardening";
        arguments["limit"] = 2;
        using ProtocolStub stub = new()
        {
            CreateOperationResult = message =>
            {
                Assert.Equal("tools/call", message.GetProperty("method").GetString());
                JsonElement parameters = message.GetProperty("params");
                Assert.Equal("search", parameters.GetProperty("name").GetString());
                JsonElement sentArguments = parameters.GetProperty("arguments");
                Assert.Equal("gardening", sentArguments.GetProperty("query").GetString());
                Assert.Equal(2, sentArguments.GetProperty("limit").GetInt32());
                return """{"content":[{"type":"text","text":"Garden guide"}]}""";
            }
        };
        DefaultMcpToolHandler handler = CreateHandler(stub, "2025-11-25");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent result = await handler.InvokeToolAsync(
            "https://mcp.example/api", "Search", "search", arguments, null, null, timeout.Token);

        // Assert
        Assert.NotNull(result.Outputs);
        Assert.Equal("Garden guide", Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        Assert.Equal(1, stub.Terminations);
    }

    [Theory]
    [InlineData("""{"isError":true,"content":[{"type":"text","text":"Search unavailable"},{"type":"resource_link","name":"Help","uri":"https://mcp.example/help"},{"type":"text","text":"Please retry."}]}""",
        "Error: Search unavailable\nPlease retry.")]
    [InlineData("""{"isError":true,"content":[{"type":"resource_link","name":"Help","uri":"https://mcp.example/help"}]}""",
        "Error: Unknown error from MCP Server call")]
    [InlineData("""{"isError":false,"content":[]}""", null)]
    public async Task ToolCall_FormatsErrorTextOrReturnsEmptySuccessAsync(string resultJson, string? expectedText)
    {
        // Arrange
        using ProtocolStub stub = new() { CreateOperationResult = _ => resultJson };
        DefaultMcpToolHandler handler = CreateHandler(stub, "2025-11-25");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent result = await InvokeAsync(handler, "search", timeout.Token);

        // Assert
        Assert.NotNull(result.Outputs);
        if (expectedText is null)
        {
            Assert.Empty(result.Outputs);
        }
        else
        {
            Assert.Equal(expectedText, Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        }

        Assert.Equal(1, stub.Terminations);
    }

    [Fact]
    public async Task ListTools_WithEmptyArguments_ReturnsToolDefinitionsAndClosesSessionAsync()
    {
        // Arrange
        using ProtocolStub stub = new()
        {
            CreateOperationResult = message =>
            {
                Assert.Equal("tools/list", message.GetProperty("method").GetString());
                return """{"tools":[{"name":"search","description":"Searches the catalog.","inputSchema":{"type":"object"}}]}""";
            }
        };
        DefaultMcpToolHandler handler = CreateHandler(stub, "2025-11-25");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent result = await handler.InvokeToolAsync(
            "https://mcp.example/api", null, DefaultMcpToolHandler.ListToolsToolName,
            new Dictionary<string, object?>(), null, null, timeout.Token);

        // Assert
        Assert.NotNull(result.Outputs);
        using JsonDocument document = JsonDocument.Parse(Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        JsonElement tool = Assert.Single(document.RootElement.GetProperty("tools").EnumerateArray());
        Assert.Equal("search", tool.GetProperty("name").GetString());
        Assert.Equal("Searches the catalog.", tool.GetProperty("description").GetString());
        Assert.Equal("object", tool.GetProperty("inputSchema").GetProperty("type").GetString());
        Assert.Equal(1, stub.Terminations);
    }

    /// <summary>
    /// Listing tools follows the continuation cursor and returns every page before ending the session.
    /// </summary>
    [Fact]
    public async Task ListTools_PaginatedResultsPreserveOrderAndCloseSessionAsync()
    {
        // Arrange
        int calls = 0;
        using ProtocolStub stub = new()
        {
            CreateOperationResult = message =>
            {
                Assert.Equal("tools/list", message.GetProperty("method").GetString());
                if (Interlocked.Increment(ref calls) == 1)
                {
                    return """{"tools":[{"name":"search","inputSchema":{"type":"object"}}],"nextCursor":"page-2"}""";
                }

                Assert.Equal("page-2", message.GetProperty("params").GetProperty("cursor").GetString());
                return """{"tools":[{"name":"lookup","inputSchema":{"type":"object"}}]}""";
            }
        };
        DefaultMcpToolHandler handler = CreateHandler(stub, "2025-11-25");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent result = await handler.InvokeToolAsync(
            "https://mcp.example/api", null, DefaultMcpToolHandler.ListToolsToolName, null, null, null, timeout.Token);

        // Assert
        Assert.NotNull(result.Outputs);
        using JsonDocument document = JsonDocument.Parse(Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        Assert.Collection(document.RootElement.GetProperty("tools").EnumerateArray(),
            tool => Assert.Equal("search", tool.GetProperty("name").GetString()),
            tool => Assert.Equal("lookup", tool.GetProperty("name").GetString()));
        Assert.Equal(2, calls);
        Assert.Equal(1, stub.Terminations);
    }

    [Fact]
    public async Task SequentialInvocations_UseSeparateSessionsAsync()
    {
        // Arrange
        using ProtocolStub stub = new();
        DefaultMcpToolHandler handler = CreateHandler(stub);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent first = await InvokeAsync(handler, "session", timeout.Token);
        McpServerToolResultContent second = await InvokeAsync(handler, "session", timeout.Token);

        // Assert
        Assert.NotNull(first.Outputs);
        Assert.NotNull(second.Outputs);
        Assert.NotEqual(
            Assert.IsType<TextContent>(Assert.Single(first.Outputs)).Text,
            Assert.IsType<TextContent>(Assert.Single(second.Outputs)).Text);
        Assert.Equal(2, stub.Initializations);
        Assert.Equal(2, stub.Terminations);
    }

    [Theory]
    [InlineData("ftp://mcp.example/api")]
    [InlineData("ws://mcp.example/api")]
    public async Task UnsupportedScheme_DoesNotAcquireHttpClientAsync(string serverUrl)
    {
        // Arrange
        Mock<IHttpMessageHandlerFactory> factory = new(MockBehavior.Strict);
        DefaultMcpToolHandler handler = new(["mcp.example"], factory.Object, "workflow-mcp");

        // Act
        await Assert.ThrowsAsync<ArgumentException>(() => handler.InvokeToolAsync(
            serverUrl, null, "ping", null, null, null));

        // Assert
        factory.Verify(f => f.CreateHandler(It.IsAny<string>()), Times.Never);
    }

    [Fact]
    public async Task DiscoveryAndToolCalls_DisposeSessionsWithoutDisposingFactoryHandlersAsync()
    {
        // Arrange
        using ProtocolStub stub = new();
        DefaultMcpToolHandler handler = CreateHandler(stub);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        await InvokeAsync(handler, "ping", timeout.Token);
        await InvokeAsync(handler, DefaultMcpToolHandler.ListToolsToolName, timeout.Token);

        // Assert
        Assert.Equal(2, stub.Initializations);
        Assert.Equal(2, stub.Terminations);
        Assert.Equal(2, stub.Handlers.Count);
        foreach (Mock<DelegatingHandler> transport in stub.Handlers)
        {
            transport.Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
        }
    }

    [Fact]
    public async Task DifferentConnectionNames_DoNotRetainSessionsAsync()
    {
        // Arrange
        using ProtocolStub stub = new();
        DefaultMcpToolHandler handler = CreateHandler(stub);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        foreach (string connectionName in new[] { "first", "second", "first" })
        {
            await handler.InvokeToolAsync(
                "https://mcp.example/api", null, "ping", null, null, connectionName, timeout.Token);
        }

        // Assert
        Assert.Equal(3, stub.Initializations);
        Assert.Equal(3, stub.Handlers.Count);
        Assert.Equal(3, stub.Terminations);
    }

    [Fact]
    public async Task DifferentOrigins_KeepRequestConfigurationAsync()
    {
        // Arrange
        using ProtocolStub stub = new();
        DefaultMcpToolHandler handler = CreateHandler(stub, allowedHosts: ["first.example", "second.example"]);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        foreach (string name in new[] { "first", "second" })
        {
            Uri endpoint = new($"https://{name}.example/mcp");
            string headerValue = $"Bearer {name}";
            stub.OnOperation = request =>
            {
                Assert.Equal(endpoint, request.RequestUri);
                Assert.Equal(headerValue, Assert.Single(request.Headers.GetValues("Authorization")));
            };
            await handler.InvokeToolAsync(
                endpoint.AbsoluteUri, name, "ping", null,
                new Dictionary<string, string> { ["Authorization"] = headerValue }, name, timeout.Token);
        }

        // Assert
        Assert.Equal(2, stub.Initializations);
        Assert.Equal(2, stub.Terminations);
        Assert.Equal(2, stub.Handlers.Count);
    }

    [Theory]
    [InlineData("session")]
    [InlineData(DefaultMcpToolHandler.ListToolsToolName)]
    public async Task Factory_SequentialInvocations_ReusePooledHandlersAndConfigurationAsync(string toolName)
    {
        // Arrange
        const string ClientName = "workflow-mcp";
        using ProtocolStub stub = new();
        ServiceCollection services = new();
        services.AddHttpClient(ClientName, client => client.DefaultRequestHeaders.Add("X-Client-Configuration", "client-only"))
            .ConfigurePrimaryHttpMessageHandler(stub.CreateMessageHandler);
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        IHttpMessageHandlerFactory applicationFactory = serviceProvider.GetRequiredService<IHttpMessageHandlerFactory>();
        stub.OnOperation = request => Assert.False(request.Headers.Contains("X-Client-Configuration"));
        Mock<IHttpMessageHandlerFactory> factory = new();
        Mock<IDisposable> factoryOwner = factory.As<IDisposable>();
        factory.Setup(f => f.CreateHandler(ClientName)).Returns(() => applicationFactory.CreateHandler(ClientName));
        DefaultMcpToolHandler handler = new(["mcp.example"], factory.Object, ClientName);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent first = await InvokeAsync(handler, toolName, timeout.Token);
        McpServerToolResultContent second = await InvokeAsync(handler, toolName, timeout.Token);

        // Assert
        if (toolName == "session")
        {
            Assert.NotNull(first.Outputs);
            Assert.NotNull(second.Outputs);
            Assert.NotEqual(
                Assert.IsType<TextContent>(Assert.Single(first.Outputs)).Text,
                Assert.IsType<TextContent>(Assert.Single(second.Outputs)).Text);
        }

        Assert.Equal(2, stub.Initializations);
        Assert.Equal(2, stub.Terminations);
        factory.Verify(f => f.CreateHandler(ClientName), Times.Exactly(2));
        factoryOwner.Verify(f => f.Dispose(), Times.Never);
        Assert.Single(stub.Handlers).Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
        using HttpClient subsequentClient = new(applicationFactory.CreateHandler(ClientName), disposeHandler: false);
        using HttpResponseMessage response = await subsequentClient.GetAsync(new Uri("https://mcp.example/api"), timeout.Token);
        Assert.Equal(HttpStatusCode.MethodNotAllowed, response.StatusCode);
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(false, false)]
    public async Task InvocationFailure_PreservesFactoryHandlersAndAllowsNextInvocationAsync(bool failInitialization, bool failOperation)
    {
        // Arrange
        using ProtocolStub stub = new() { FailInitialization = failInitialization, FailOperation = failOperation };
        Mock<IHttpMessageHandlerFactory> factory = new();
        factory.Setup(f => f.CreateHandler("workflow-mcp")).Returns(stub.CreateMessageHandler);
        using SemaphoreSlim started = new(0);
        bool cancel = !failInitialization && !failOperation;
        if (cancel)
        {
            stub.BeforeOperationAsync = async token =>
            {
                started.Release();
                await Task.Delay(Timeout.Infinite, token);
            };
        }

        DefaultMcpToolHandler handler = new(["mcp.example"], factory.Object, "workflow-mcp");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));
        using CancellationTokenSource cancellation = CancellationTokenSource.CreateLinkedTokenSource(timeout.Token);

        // Act
        Task<McpServerToolResultContent> invocation = InvokeAsync(handler, "ping", cancellation.Token);
        if (cancel)
        {
            await started.WaitAsync(timeout.Token);
            cancellation.Cancel();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => invocation);
        }
        else
        {
            await Assert.ThrowsAsync<HttpRequestException>(() => invocation);
        }

        Assert.Single(stub.Handlers).Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
        stub.BeforeOperationAsync = null;
        stub.FailInitialization = false;
        stub.FailOperation = false;
        McpServerToolResultContent result = await InvokeAsync(handler, "ping", timeout.Token);

        // Assert
        Assert.NotNull(result.Outputs);
        Assert.Equal("ok", Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        Assert.Equal(2, stub.Handlers.Count);
        Assert.Equal(failInitialization ? 1 : 2, stub.Initializations);
        Assert.Equal(failInitialization ? 1 : 2, stub.Terminations);
        stub.Handlers[1].Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
    }

    [Fact]
    public async Task FactoryFailure_DoesNotPreventNextInvocationAsync()
    {
        // Arrange
        using ProtocolStub stub = new();
        Mock<IHttpMessageHandlerFactory> factory = new();
        factory.SetupSequence(f => f.CreateHandler("workflow-mcp"))
            .Throws(new InvalidOperationException("Factory unavailable."))
            .Returns(stub.CreateMessageHandler);
        DefaultMcpToolHandler handler = new(["mcp.example"], factory.Object, "workflow-mcp");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        InvalidOperationException error = await Assert.ThrowsAsync<InvalidOperationException>(
            () => InvokeAsync(handler, "ping", timeout.Token));
        McpServerToolResultContent result = await InvokeAsync(handler, "ping", timeout.Token);

        // Assert
        Assert.Equal("Factory unavailable.", error.Message);
        Assert.NotNull(result.Outputs);
        Assert.Equal("ok", Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        Assert.Equal(1, stub.Initializations);
        Assert.Equal(1, stub.Terminations);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ConcurrentInvocations_DoNotCoalesceOrSerializeSessionsAsync(bool reuseHandlers)
    {
        // Arrange
        using ProtocolStub stub = new();
        using ServiceProvider? serviceProvider = reuseHandlers
            ? new ServiceCollection().AddHttpClient("workflow-mcp")
                .ConfigurePrimaryHttpMessageHandler(stub.CreateMessageHandler).Services.BuildServiceProvider()
            : null;
        using SemaphoreSlim started = new(0);
        using SemaphoreSlim finish = new(0);
        stub.BeforeOperationAsync = async token =>
        {
            started.Release();
            await finish.WaitAsync(token);
        };
        DefaultMcpToolHandler handler = serviceProvider is not null
            ? new(["mcp.example"], serviceProvider.GetRequiredService<IHttpMessageHandlerFactory>(), "workflow-mcp")
            : CreateHandler(stub);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        Task<McpServerToolResultContent> first = InvokeAsync(handler, "session", timeout.Token);
        Task<McpServerToolResultContent> second = InvokeAsync(handler, "session", timeout.Token);
        await started.WaitAsync(timeout.Token);
        await started.WaitAsync(timeout.Token);
        finish.Release();
        Task<McpServerToolResultContent> completed = await Task.WhenAny(first, second);
        await completed;
        Assert.False((completed == first ? second : first).IsCompleted);
        Assert.Equal(1, stub.Terminations);
        if (reuseHandlers)
        {
            Assert.Single(stub.Handlers).Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
        }

        finish.Release();
        McpServerToolResultContent[] results = await Task.WhenAll(first, second);

        // Assert
        Assert.Equal(2, stub.Initializations);
        Assert.Equal(2, stub.Terminations);
        IList<AIContent>? firstOutputs = results[0].Outputs;
        IList<AIContent>? secondOutputs = results[1].Outputs;
        Assert.NotNull(firstOutputs);
        Assert.NotNull(secondOutputs);
        Assert.NotEqual(
            Assert.IsType<TextContent>(Assert.Single(firstOutputs)).Text,
            Assert.IsType<TextContent>(Assert.Single(secondOutputs)).Text);
        Assert.Equal(reuseHandlers ? 1 : 2, stub.Handlers.Count);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ActiveInvocation_RetainsResourcesUntilCompletionAsync(bool pauseInitialization)
    {
        // Arrange
        using ProtocolStub stub = new();
        using SemaphoreSlim started = new(0);
        using SemaphoreSlim finish = new(0);
        async Task PauseAsync(CancellationToken token)
        {
            started.Release();
            await finish.WaitAsync(token);
        }

        if (pauseInitialization)
        {
            stub.BeforeInitializationAsync = PauseAsync;
        }
        else
        {
            stub.BeforeOperationAsync = PauseAsync;
        }

        DefaultMcpToolHandler handler = CreateHandler(stub);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        Task<McpServerToolResultContent> invocation = InvokeAsync(handler, "ping", timeout.Token);
        await started.WaitAsync(timeout.Token);
        Mock<DelegatingHandler> transport = Assert.Single(stub.Handlers);
        transport.Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
        finish.Release();
        await invocation;

        // Assert
        Assert.Equal(1, stub.Initializations);
        Assert.Equal(1, stub.Terminations);
        transport.Protected().Verify("Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
    }

    [Theory]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(false, false)]
    public async Task FactoryHandlerCleanup_IsNotPerformedByInvocationAsync(bool failInitialization, bool failOperation)
    {
        // Arrange
        using ProtocolStub stub = new()
        {
            FailInitialization = failInitialization,
            FailOperation = failOperation
        };
        DefaultMcpToolHandler handler = CreateHandler(stub);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));
        using CleanupTraceListener listener = new();
        Trace.Listeners.Add(listener);
        try
        {
            // Act
            if (failInitialization || failOperation)
            {
                await Assert.ThrowsAsync<HttpRequestException>(() => InvokeAsync(handler, "ping", timeout.Token));
            }
            else
            {
                McpServerToolResultContent result = await InvokeAsync(handler, "ping", timeout.Token);
                Assert.NotNull(result.Outputs);
                Assert.Equal("ok", Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
            }

            // Assert
            Assert.Equal(failInitialization ? 0 : 1, stub.Terminations);
            Assert.DoesNotContain("Failed to dispose MCP ", listener.Output);
            Assert.Single(stub.Handlers).Protected().Verify(
                "Dispose", Times.Never(), ItExpr.Is<bool>(disposing => disposing));
        }
        finally
        {
            Trace.Listeners.Remove(listener);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ClientConnection_SessionCleanupFailure_StillCleansUpTransportAsync(bool cancelSessionCleanup)
    {
        // Arrange
        Mock<McpClient> client = new();
        Exception sessionError = cancelSessionCleanup
            ? new OperationCanceledException("session cleanup cancelled")
            : new InvalidOperationException("session cleanup failed");
        client.Setup(c => c.DisposeAsync()).Returns(new ValueTask(Task.FromException(sessionError)));
        Mock<IAsyncDisposable> transport = new();
        transport.Setup(t => t.DisposeAsync()).Returns(new ValueTask(Task.FromException(
            new InvalidOperationException("transport cleanup failed"))));
        DefaultMcpToolHandler.ClientConnection connection = new(client.Object, transport.Object);
        using CleanupTraceListener listener = new();
        Trace.Listeners.Add(listener);
        try
        {
            // Act
            if (cancelSessionCleanup)
            {
                Assert.Same(sessionError, await Assert.ThrowsAsync<OperationCanceledException>(
                    () => connection.DisposeAsync().AsTask()));
            }
            else
            {
                await connection.DisposeAsync();
                Assert.Contains("Failed to dispose MCP session", listener.Output);
            }

            // Assert
            Assert.Contains("Failed to dispose MCP transport", listener.Output);
            client.Verify(c => c.DisposeAsync(), Times.Once);
            transport.Verify(t => t.DisposeAsync(), Times.Once);
        }
        finally
        {
            Trace.Listeners.Remove(listener);
        }
    }

    [Theory]
    [InlineData("mcp.example", "https://mcp.example/api")]
    [InlineData("MCP.EXAMPLE.", "https://mcp.example/api")]
    [InlineData("mcp.example", " https://MCP.EXAMPLE./api ")]
    [InlineData("mcp.example:8443", "https://mcp.example:8443/api")]
    [InlineData("mcp.example:80", "http://mcp.example/api")]
    [InlineData("mcp.example", "http://mcp.example:443/api")]
    [InlineData("127.0.0.1:8080", "http://127.0.0.1:8080/api")]
    [InlineData("[::1]:8080", "http://[::1]:8080/api")]
    [InlineData("xn--bcher-kva.example", "https://b\u00fccher.example/api")]
    [InlineData("b\u00fccher.example", "https://xn--bcher-kva.example/api")]
    public async Task AllowedDestination_PreservesToolInvocationAsync(string allowedHost, string serverUrl)
    {
        // Arrange
        using ProtocolStub stub = new();
        DefaultMcpToolHandler handler = CreateHandler(stub, allowedHosts: [allowedHost]);
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent result = await handler.InvokeToolAsync(
            serverUrl, null, "ping", null, null, null, timeout.Token);

        // Assert
        Assert.NotNull(result.Outputs);
        Assert.Equal("ok", Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        Assert.Equal(1, stub.Initializations);
        Assert.Equal(1, stub.Terminations);
    }

    [Fact]
    public async Task AllowedHosts_AreCopiedAtConstructionAsync()
    {
        // Arrange
        using ProtocolStub stub = new();
        List<string> allowedHosts = ["mcp.example"];
        DefaultMcpToolHandler handler = CreateHandler(stub, allowedHosts: allowedHosts);
        allowedHosts.Clear();
        allowedHosts.Add("other.example");
        using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(10));

        // Act
        McpServerToolResultContent result = await InvokeAsync(handler, "ping", timeout.Token);
        await Assert.ThrowsAsync<HttpRequestException>(() => handler.InvokeToolAsync(
            "https://other.example/api", null, "ping", null, null, null, timeout.Token));

        // Assert
        Assert.NotNull(result.Outputs);
        Assert.Equal("ok", Assert.IsType<TextContent>(Assert.Single(result.Outputs)).Text);
        Assert.Single(stub.Handlers);
    }

    private static DefaultMcpToolHandler CreateHandler(
        ProtocolStub stub, string? protocolVersion = null, IEnumerable<string>? allowedHosts = null,
        int bodyLimit = 4 * 1024 * 1024, int eventLimit = 4 * 1024 * 1024)
    {
        Mock<IHttpMessageHandlerFactory> factory = new();
        factory.Setup(f => f.CreateHandler("workflow-mcp")).Returns(stub.CreateMessageHandler);
        return new(allowedHosts ?? ["mcp.example"], factory.Object, "workflow-mcp")
        {
            ProtocolVersion = protocolVersion,
            MaxResponseBodyBytes = bodyLimit,
            MaxSseEventBytes = eventLimit
        };
    }

    private static Task<McpServerToolResultContent> InvokeAsync(
        DefaultMcpToolHandler handler, string toolName, CancellationToken cancellationToken) =>
        handler.InvokeToolAsync("https://mcp.example/api", null, toolName, null, null, null, cancellationToken);

    private sealed class ProtocolStub : IDisposable
    {
        private int _initializations;
        private int _terminations;
        private int _standaloneGetRequests;
        private int _discoverRequests;

        public int Initializations => this._initializations;
        public int Terminations => this._terminations;
        public int StandaloneGetRequests => this._standaloneGetRequests;
        public int DiscoverRequests => this._discoverRequests;
        public List<Mock<DelegatingHandler>> Handlers { get; } = [];
        public Func<CancellationToken, Task>? BeforeInitializationAsync { get; set; }
        public Func<CancellationToken, Task>? BeforeOperationAsync { get; set; }
        public Action<HttpRequestMessage>? OnOperation { get; set; }
        public Func<JsonElement, string>? CreateOperationResult { get; set; }
        public bool FailInitialization { get; set; }
        public bool FailOperation { get; set; }
        public bool UseEventStreamResult { get; set; }
        public string ToolResultText { get; set; } = "ok";
        public bool OmitContentLength { get; set; }
        public bool CompressToolResult { get; set; }
        public int CompressedToolResultBytes { get; private set; }
        public bool SupportsDiscovery { get; set; }
        public string? InitializationProtocolVersion { get; set; }
        public Uri? RedirectEndpoint { get; set; }
        public HttpStatusCode RedirectStatusCode { get; set; }

        public DelegatingHandler CreateMessageHandler()
        {
            Mock<DelegatingHandler> handler = new() { CallBase = true };
            handler.Object.InnerHandler = new HttpClientHandler
            {
                AllowAutoRedirect = false,
                UseCookies = false,
                CheckCertificateRevocationList = true
            };
            handler.Protected()
                .Setup<Task<HttpResponseMessage>>("SendAsync", ItExpr.IsAny<HttpRequestMessage>(), ItExpr.IsAny<CancellationToken>())
                .Returns<HttpRequestMessage, CancellationToken>(this.SendAsync);
            this.Handlers.Add(handler);
            return handler.Object;
        }

        public void Dispose()
        {
            foreach (Mock<DelegatingHandler> handler in this.Handlers)
            {
                handler.Object.Dispose();
            }
        }

        public async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            if (this.RedirectEndpoint is { } redirectEndpoint)
            {
                HttpResponseMessage redirectResponse = EmptyResponse(this.RedirectStatusCode, request);
                redirectResponse.Headers.Location = redirectEndpoint;
                return redirectResponse;
            }

            if (request.Method == HttpMethod.Get)
            {
                Interlocked.Increment(ref this._standaloneGetRequests);
                return EmptyResponse(HttpStatusCode.MethodNotAllowed, request);
            }

            if (request.Method == HttpMethod.Delete)
            {
                Interlocked.Increment(ref this._terminations);
                return EmptyResponse(HttpStatusCode.OK, request);
            }

            Assert.NotNull(request.Content);
#if NET
            using JsonDocument document = JsonDocument.Parse(await request.Content.ReadAsStringAsync(cancellationToken));
#else
            using JsonDocument document = JsonDocument.Parse(await request.Content.ReadAsStringAsync());
#endif
            JsonElement message = document.RootElement;
            if (!message.TryGetProperty("id", out JsonElement id))
            {
                return EmptyResponse(HttpStatusCode.Accepted, request);
            }

            string? method = message.GetProperty("method").GetString();
            if (method == "server/discover")
            {
                Interlocked.Increment(ref this._discoverRequests);
                const string DiscoverResult = """{"supportedVersions":["2026-07-28"],"capabilities":{"tools":{}}}""";
                string discoverResponse = this.SupportsDiscovery
                    ? $$$"""{"jsonrpc":"2.0","id":{{{id.GetRawText()}}},"result":{{{DiscoverResult}}}}"""
                    : $$$"""{"jsonrpc":"2.0","id":{{{id.GetRawText()}}},"error":{"code":-32601,"message":"Method not found"}}""";
                return new(HttpStatusCode.OK)
                {
                    RequestMessage = request,
                    Content = new StringContent(discoverResponse, Encoding.UTF8, "application/json")
                };
            }

            string result;
            string? sessionId = null;
            if (method == "initialize")
            {
                if (this.BeforeInitializationAsync is not null)
                {
                    await this.BeforeInitializationAsync(cancellationToken);
                }

                if (this.FailInitialization)
                {
                    return EmptyResponse(HttpStatusCode.BadRequest, request);
                }

                sessionId = Interlocked.Increment(ref this._initializations).ToString(CultureInfo.InvariantCulture);
                string protocolVersion = this.InitializationProtocolVersion is null
                    ? message.GetProperty("params").GetProperty("protocolVersion").GetRawText()
                    : JsonSerializer.Serialize(this.InitializationProtocolVersion);
                result = $$$"""{"protocolVersion":{{{protocolVersion}}},"capabilities":{"tools":{}},"serverInfo":{"name":"stub","version":"1.0"}}""";
            }
            else
            {
                this.OnOperation?.Invoke(request);
                if (this.BeforeOperationAsync is not null)
                {
                    await this.BeforeOperationAsync(cancellationToken);
                }

                if (this.FailOperation)
                {
                    return EmptyResponse(HttpStatusCode.BadRequest, request);
                }

                result = this.CreateOperationResult?.Invoke(message) ?? (method switch
                {
                    "tools/list" => """{"tools":[]}""",
                    "tools/call" when message.GetProperty("params").GetProperty("name").GetString() == "session" =>
                        $$$"""{"content":[{"type":"text","text":"{{{Assert.Single(request.Headers.GetValues("Mcp-Session-Id"))}}}"}]}""",
                    "tools/call" => $$$"""{"content":[{"type":"text","text":{{{JsonSerializer.Serialize(this.ToolResultText)}}}}]}""",
                    _ => throw new InvalidOperationException($"Unexpected MCP method: {method}")
                });
            }

            string responseBody = $$$"""{"jsonrpc":"2.0","id":{{{id.GetRawText()}}},"result":{{{result}}}}""";
            bool useEventStream = this.UseEventStreamResult && string.Equals(method, "tools/call", StringComparison.Ordinal);
            HttpResponseMessage response = new(HttpStatusCode.OK)
            {
                RequestMessage = request,
                Content = new StringContent(
                    useEventStream ? $"event: message\ndata: {responseBody}\n\n" : responseBody,
                    Encoding.UTF8, useEventStream ? "text/event-stream" : "application/json")
            };
            if (this.OmitContentLength)
            {
                HttpContent originalContent = response.Content;
#if NET
                byte[] bytes = await originalContent.ReadAsByteArrayAsync(cancellationToken);
#else
                byte[] bytes = await originalContent.ReadAsByteArrayAsync();
#endif
                response.Content = new StreamContent(new UnseekableMemoryStream(bytes));
                response.Content.Headers.ContentType = originalContent.Headers.ContentType;
                response.Content.Headers.ContentLength = null;
                originalContent.Dispose();
            }

            if (this.CompressToolResult && string.Equals(method, "tools/call", StringComparison.Ordinal))
            {
                HttpContent originalContent = response.Content;
#if NET
                byte[] bytes = await originalContent.ReadAsByteArrayAsync(cancellationToken);
#else
                byte[] bytes = await originalContent.ReadAsByteArrayAsync();
#endif
                using MemoryStream compressed = new();
                using (GZipStream gzip = new(compressed, CompressionMode.Compress, leaveOpen: true))
                {
                    gzip.Write(bytes, 0, bytes.Length);
                }

                byte[] compressedBytes = compressed.ToArray();
                this.CompressedToolResultBytes = compressedBytes.Length;
                response.Content = new ByteArrayContent(compressedBytes);
                response.Content.Headers.ContentType = originalContent.Headers.ContentType;
                response.Content.Headers.ContentEncoding.Add("gzip");
                originalContent.Dispose();
            }

            if (sessionId is not null)
            {
                response.Headers.Add("Mcp-Session-Id", sessionId);
            }

            return response;
        }

        private static HttpResponseMessage EmptyResponse(HttpStatusCode statusCode, HttpRequestMessage request) =>
            new(statusCode)
            {
                RequestMessage = request,
                Content = new ByteArrayContent([])
            };
    }

    private sealed class UnseekableMemoryStream(byte[] bytes) : MemoryStream(bytes)
    {
        public override bool CanSeek => false;
    }

    private sealed class LoopbackMcpServer : IAsyncDisposable
    {
        private readonly TcpListener _listener = new(IPAddress.Loopback, 0);
        private readonly CancellationTokenSource _shutdown = new(TimeSpan.FromSeconds(30));
        private readonly Task _requestsTask;
        private int _requestCount;

        public LoopbackMcpServer(ProtocolStub stub)
        {
            this._listener.Start();
            this.Endpoint = $"http://127.0.0.1:{((IPEndPoint)this._listener.LocalEndpoint).Port}/mcp";
            this._requestsTask = this.ProcessRequestsAsync(stub);
        }

        public string Endpoint { get; }
        public int RequestCount => this._requestCount;

        public List<string> TerminatedSessions { get; } = [];

        public async ValueTask DisposeAsync()
        {
            this._shutdown.Cancel();
            this._listener.Stop();
            try
            {
                await this._requestsTask;
            }
            finally
            {
#if NET
                this._listener.Dispose();
#endif
                this._shutdown.Dispose();
            }
        }

        private async Task ProcessRequestsAsync(ProtocolStub stub)
        {
            CancellationToken cancellationToken = this._shutdown.Token;
            using CancellationTokenRegistration stopListener = cancellationToken.Register(this._listener.Stop);
            try
            {
                while (true)
                {
                    TcpClient acceptedClient;
                    try
                    {
                        acceptedClient = await this._listener.AcceptTcpClientAsync();
                    }
                    catch (InvalidOperationException exception) when (cancellationToken.IsCancellationRequested)
                    {
                        // Shutdown can stop the listener before the next accept begins.
                        Trace.WriteLine($"Loopback MCP server stopped: {exception.Message}");
                        return;
                    }

                    using TcpClient client = acceptedClient;
                    using CancellationTokenRegistration closeClient = cancellationToken.Register(client.Close);
                    using NetworkStream stream = client.GetStream();
                    string requestLine = await ReadLineAsync(stream, cancellationToken);
                    Interlocked.Increment(ref this._requestCount);
                    using HttpRequestMessage request = new(new HttpMethod(requestLine.Split(' ')[0]), this.Endpoint);
                    Dictionary<string, string> headers = new(StringComparer.OrdinalIgnoreCase);
                    string header;
                    while ((header = await ReadLineAsync(stream, cancellationToken)).Length > 0)
                    {
                        int separator = header.IndexOf(':');
                        headers.Add(header.Substring(0, separator), header.Substring(separator + 1).Trim());
                    }

                    using MemoryStream body = new();
                    if (headers.TryGetValue("Transfer-Encoding", out string? transferEncoding) &&
                        string.Equals(transferEncoding, "chunked", StringComparison.OrdinalIgnoreCase))
                    {
                        int size;
                        while ((size = int.Parse(await ReadLineAsync(stream, cancellationToken), NumberStyles.HexNumber, CultureInfo.InvariantCulture)) > 0)
                        {
                            byte[] chunk = await ReadBytesAsync(stream, size, cancellationToken);
                            body.Write(chunk, 0, chunk.Length);
                            Assert.Empty(await ReadLineAsync(stream, cancellationToken));
                        }

                        Assert.Empty(await ReadLineAsync(stream, cancellationToken));
                    }
                    else if (headers.TryGetValue("Content-Length", out string? length))
                    {
                        byte[] bytes = await ReadBytesAsync(stream, int.Parse(length, CultureInfo.InvariantCulture), cancellationToken);
                        body.Write(bytes, 0, bytes.Length);
                    }

                    request.Content = new ByteArrayContent(body.ToArray());
                    foreach (KeyValuePair<string, string> pair in headers)
                    {
                        if (!request.Headers.TryAddWithoutValidation(pair.Key, pair.Value))
                        {
                            request.Content.Headers.TryAddWithoutValidation(pair.Key, pair.Value);
                        }
                    }

                    if (request.Method == HttpMethod.Delete)
                    {
                        this.TerminatedSessions.Add(Assert.Single(request.Headers.GetValues("Mcp-Session-Id")));
                    }

                    using HttpResponseMessage response = await stub.SendAsync(request, cancellationToken);
                    byte[] content = await response.Content.ReadAsByteArrayAsync();
                    StringBuilder responseHeaders = new($"HTTP/1.1 {(int)response.StatusCode} {response.ReasonPhrase}\r\n");
                    foreach (KeyValuePair<string, IEnumerable<string>> pair in response.Headers)
                    {
                        responseHeaders.Append($"{pair.Key}: {string.Join(", ", pair.Value)}\r\n");
                    }

                    foreach (KeyValuePair<string, IEnumerable<string>> pair in response.Content.Headers.Where(
                        header => !string.Equals(header.Key, "Content-Length", StringComparison.OrdinalIgnoreCase)))
                    {
                        responseHeaders.Append($"{pair.Key}: {string.Join(", ", pair.Value)}\r\n");
                    }

                    responseHeaders.Append($"Content-Length: {content.Length}\r\nConnection: close\r\n\r\n");
                    byte[] headerBytes = Encoding.ASCII.GetBytes(responseHeaders.ToString());
#if NET
                    await stream.WriteAsync(headerBytes, cancellationToken);
                    await stream.WriteAsync(content, cancellationToken);
#else
                    await stream.WriteAsync(headerBytes, 0, headerBytes.Length, cancellationToken);
                    await stream.WriteAsync(content, 0, content.Length, cancellationToken);
#endif
                }
            }
            catch (Exception exception) when (cancellationToken.IsCancellationRequested &&
                exception is SocketException or ObjectDisposedException or IOException or OperationCanceledException)
            {
                Trace.WriteLine($"Loopback MCP server stopped: {exception.Message}");
            }
        }

        private static async Task<string> ReadLineAsync(NetworkStream stream, CancellationToken cancellationToken)
        {
            StringBuilder line = new();
            byte[] buffer = new byte[1];
#if NET
            while (await stream.ReadAsync(buffer, cancellationToken) > 0)
#else
            while (await stream.ReadAsync(buffer, 0, 1, cancellationToken) > 0)
#endif
            {
                if (buffer[0] == '\n')
                {
                    return line.ToString().TrimEnd('\r');
                }

                line.Append((char)buffer[0]);
            }

            throw new EndOfStreamException("The HTTP request ended before its headers were complete.");
        }

        private static async Task<byte[]> ReadBytesAsync(NetworkStream stream, int count, CancellationToken cancellationToken)
        {
            byte[] buffer = new byte[count];
            int offset = 0;
            while (offset < count)
            {
#if NET
                int read = await stream.ReadAsync(buffer.AsMemory(offset, count - offset), cancellationToken);
#else
                int read = await stream.ReadAsync(buffer, offset, count - offset, cancellationToken);
#endif
                if (read == 0)
                {
                    throw new EndOfStreamException("The HTTP request ended before its body was complete.");
                }

                offset += read;
            }

            return buffer;
        }
    }

    private sealed class CleanupTraceListener : TraceListener
    {
        private readonly StringBuilder _output = new();

        public string Output => this._output.ToString();

        public override void Write(string? message) => this._output.Append(message);

        public override void WriteLine(string? message) => this._output.AppendLine(message);
    }
}
