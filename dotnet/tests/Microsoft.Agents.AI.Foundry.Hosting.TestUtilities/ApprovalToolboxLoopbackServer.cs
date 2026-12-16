// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using Azure.Core;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Moq;

namespace Microsoft.Agents.AI.Foundry.Hosting.TestUtilities;

/// <summary>
/// Loopback MCP server exposing a single <c>get_weather</c> tool with configurable approval metadata,
/// list/call errors, and call blocking for Foundry toolbox approval and MCP contract tests.
/// </summary>
internal sealed class ApprovalToolboxLoopbackServer(WebApplication app) : IAsyncDisposable
{
    internal int InvocationCount { get; private set; }
    internal JsonNode? LastArguments { get; private set; }
    internal JsonObject? ListError { get; set; }
    internal JsonObject? CallError { get; set; }
    internal bool BlockCalls { get; set; }
    internal TaskCompletionSource CallStarted { get; } =
        new(TaskCreationOptions.RunContinuationsAsynchronously);

    internal static async Task<ApprovalToolboxLoopbackServer> CreateAsync(string? metadata)
    {
        var builder = WebApplication.CreateBuilder();
        builder.WebHost.UseUrls("http://127.0.0.1:0");
        builder.Logging.ClearProviders();
        builder.Logging.AddConsole();
        builder.Logging.SetMinimumLevel(LogLevel.Warning);
        var app = builder.Build();
        var server = new ApprovalToolboxLoopbackServer(app);
        app.Run(async context =>
        {
            if (!HttpMethods.IsPost(context.Request.Method))
            {
                context.Response.StatusCode = StatusCodes.Status405MethodNotAllowed;
                return;
            }

            var request = (await JsonNode.ParseAsync(context.Request.Body, cancellationToken: context.RequestAborted))!;
            if (request["id"] is null)
            {
                context.Response.StatusCode = StatusCodes.Status202Accepted;
                return;
            }

            JsonNode result;
            switch (request["method"]!.GetValue<string>())
            {
                case "initialize":
                    result = new JsonObject
                    {
                        ["protocolVersion"] = request["params"]!["protocolVersion"]!.DeepClone(),
                        ["capabilities"] = new JsonObject { ["tools"] = new JsonObject() },
                        ["serverInfo"] = new JsonObject { ["name"] = "test-toolbox", ["version"] = "1.0" },
                    };
                    break;
                case "tools/list":
                    if (server.ListError is { } listError)
                    {
                        await WriteErrorAsync(context, request["id"]!, listError);
                        return;
                    }

                    var tool = JsonNode.Parse("""
                        {"name":"get_weather","description":"Gets the weather",
                         "inputSchema":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}
                        """)!;
                    if (metadata is not null)
                    {
                        tool["_meta"] = JsonNode.Parse(metadata);
                    }

                    result = new JsonObject { ["tools"] = new JsonArray(tool) };
                    break;
                case "tools/call":
                    server.InvocationCount++;
                    server.LastArguments = request["params"]!["arguments"]!.DeepClone();
                    server.CallStarted.TrySetResult();
                    if (server.BlockCalls)
                    {
                        await Task.Delay(Timeout.InfiniteTimeSpan, context.RequestAborted);
                    }

                    if (server.CallError is { } callError)
                    {
                        await WriteErrorAsync(context, request["id"]!, callError);
                        return;
                    }

                    result = JsonNode.Parse("""{"content":[{"type":"text","text":"Sunny"}]}""")!;
                    break;
                default:
                    await WriteErrorAsync(context, request["id"]!, new JsonObject { ["code"] = -32601, ["message"] = "Method not found" });
                    return;
            }

            await context.Response.WriteAsJsonAsync(new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = request["id"]!.DeepClone(),
                ["result"] = result,
            }, context.RequestAborted);
        });
        await app.StartAsync();
        return server;
    }

    private static Task WriteErrorAsync(HttpContext context, JsonNode id, JsonObject error) =>
        context.Response.WriteAsJsonAsync(new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = id.DeepClone(),
            ["error"] = error.DeepClone(),
        }, context.RequestAborted);

    internal FoundryToolboxService CreateService()
    {
        var credential = new Mock<TokenCredential>();
        credential.Setup(c => c.GetTokenAsync(It.IsAny<TokenRequestContext>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new AccessToken("test-token", DateTimeOffset.UtcNow.AddHours(1)));
        var options = new FoundryToolboxServiceOptions
        {
            EndpointOverride = app.Urls.Single(),
        };
        options.ToolboxNames.Add("weather");

        return new FoundryToolboxService(
            options,
            credential.Object,
            app.Services.GetRequiredService<ILogger<FoundryToolboxService>>());
    }

    public ValueTask DisposeAsync() => app.DisposeAsync();
}
