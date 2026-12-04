// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.AgentServer.Responses;
using Azure.AI.AgentServer.Responses.Models;
using Microsoft.Agents.AI.Foundry.Hosting.TestUtilities;
using Microsoft.Agents.AI.Hosting;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;
using Moq;

namespace Microsoft.Agents.AI.Foundry.Hosting.Responses.UnitTests;

public sealed class FoundryToolboxResponseContractTests
{
    [Fact]
    public async Task ResponseHandler_ToolboxExecution_EmitsMcpCallContractAsync()
    {
        // Arrange
        await using var toolbox = await ApprovalToolboxLoopbackServer.CreateAsync(metadata: null);
        await using var toolboxService = toolbox.CreateService();
        await toolboxService.StartAsync(CancellationToken.None);
        var callCount = 0;
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> _, ChatOptions? options, CancellationToken _) =>
            {
                var tool = Assert.IsAssignableFrom<AIFunction>(Assert.Single(options!.Tools!));
                var response = ++callCount == 1
                    ? new ChatResponse(new ChatMessage(
                        ChatRole.Assistant,
                        [new FunctionCallContent(
                            "call_weather",
                            tool.Name,
                            new Dictionary<string, object?> { ["city"] = "Amsterdam" })]))
                    : new ChatResponse(new ChatMessage(ChatRole.Assistant, "Done"));
                return ToUpdatesAsync(response);
            });

        var services = new ServiceCollection();
        services.AddSingleton<AgentSessionStore>(new InMemoryAgentSessionStore());
        using var provider = services.BuildServiceProvider();
        using var handler = new AgentFrameworkResponseHandler(
            provider,
            new FoundryHostedAgentSource(new ChatClientAgent(client.Object)),
            NullLogger<AgentFrameworkResponseHandler>.Instance,
            new FoundryResponsesServerOptions(),
            toolboxService);
        var request = new CreateResponse { Model = "test" };
        request.Input = BinaryData.FromObjectAsJson(new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_text", text = "Get the weather" } }
            }
        });
        var context = new Mock<ResponseContext>("resp_" + new string('8', 46)) { CallBase = true };
        context.Setup(x => x.GetHistoryAsync(It.IsAny<CancellationToken>()))
            .ReturnsAsync(Array.Empty<OutputItem>());
        context.Setup(x => x.GetInputItemsAsync(It.IsAny<bool>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(Array.Empty<Item>());

        // Act
        var events = new List<ResponseStreamEvent>();
        await foreach (var responseEvent in handler.CreateAsync(request, context.Object, CancellationToken.None))
        {
            events.Add(responseEvent);
        }

        // Assert
        var mcpCall = Assert.IsType<OutputItemMcpToolCall>(
            Assert.Single(events.OfType<ResponseOutputItemDoneEvent>(), e => e.Item is OutputItemMcpToolCall).Item);
        Assert.Equal("weather", mcpCall.ServerLabel);
        Assert.Equal("get_weather", mcpCall.Name);
        Assert.Contains("Sunny", mcpCall.Output, StringComparison.Ordinal);
        Assert.Equal(1, toolbox.InvocationCount);
        Assert.DoesNotContain(
            events.OfType<ResponseOutputItemDoneEvent>(),
            e => e.Item is OutputItemFunctionToolCall or OutputItemFunctionToolCallOutput);
    }

    [Fact]
    public async Task ResponseHandler_MarkedLocalMcpExecution_EmitsMcpCallContractAsync()
    {
        // Arrange
        AIFunction localMcpTool = AIFunctionFactory
            .Create(() => "local MCP result", name: "local_search")
            .AsLocalMcpTool(serverLabel: "local-mcp");
        var callCount = 0;
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Returns(() => ToUpdatesAsync(++callCount == 1
                ? new ChatResponse(new ChatMessage(
                    ChatRole.Assistant,
                    [new FunctionCallContent("call_local_mcp", "local_search")]))
                : new ChatResponse(new ChatMessage(ChatRole.Assistant, "Done"))));
        var agent = new ChatClientAgent(client.Object, new ChatClientAgentOptions
        {
            ChatOptions = new ChatOptions { Tools = [localMcpTool] },
        });
        var services = new ServiceCollection();
        services.AddSingleton<AgentSessionStore>(new InMemoryAgentSessionStore());
        using var provider = services.BuildServiceProvider();
        using var handler = new AgentFrameworkResponseHandler(
            provider,
            new FoundryHostedAgentSource(agent),
            NullLogger<AgentFrameworkResponseHandler>.Instance);
        var request = new CreateResponse { Model = "test" };
        request.Input = BinaryData.FromObjectAsJson(new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_text", text = "Search locally" } }
            }
        });
        var context = new Mock<ResponseContext>("resp_" + new string('a', 46)) { CallBase = true };
        context.Setup(x => x.GetHistoryAsync(It.IsAny<CancellationToken>()))
            .ReturnsAsync(Array.Empty<OutputItem>());
        context.Setup(x => x.GetInputItemsAsync(It.IsAny<bool>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(Array.Empty<Item>());

        // Act
        var events = new List<ResponseStreamEvent>();
        await foreach (var responseEvent in handler.CreateAsync(request, context.Object, CancellationToken.None))
        {
            events.Add(responseEvent);
        }

        // Assert
        var mcpCall = Assert.IsType<OutputItemMcpToolCall>(
            Assert.Single(events.OfType<ResponseOutputItemDoneEvent>(), e => e.Item is OutputItemMcpToolCall).Item);
        Assert.Equal("local-mcp", mcpCall.ServerLabel);
        Assert.Equal("local_search", mcpCall.Name);
        Assert.Equal("local MCP result", mcpCall.Output);
        Assert.DoesNotContain(
            events.OfType<ResponseOutputItemDoneEvent>(),
            e => e.Item is OutputItemFunctionToolCall or OutputItemFunctionToolCallOutput);
    }

    [Fact]
    public async Task ResponseHandler_AutoApprovedLocalMcpExecution_EmitsMcpCallContractAsync()
    {
        // Arrange
        AIFunction localMcpTool = new ApprovalRequiredAIFunction(
            AIFunctionFactory
                .Create(() => "auto-approved MCP result", name: "local_search")
                .AsLocalMcpTool(serverLabel: "local-mcp", toolName: "remote_search"));
        var callCount = 0;
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Returns(() => ToUpdatesAsync(++callCount == 1
                ? new ChatResponse(new ChatMessage(
                    ChatRole.Assistant,
                    [new FunctionCallContent("call_auto_mcp", "local_search")]))
                : new ChatResponse(new ChatMessage(ChatRole.Assistant, "Done"))));
        AIAgent agent = new ChatClientAgent(client.Object, new ChatClientAgentOptions
        {
            ChatOptions = new ChatOptions { Tools = [localMcpTool] },
        })
            .AsBuilder()
            .UseToolApproval(new ToolApprovalAgentOptions
            {
                AutoApprovalRules = [context => new ValueTask<bool>(
                    context.FunctionCallContent.Name == "local_search")]
            })
            .Build();
        var services = new ServiceCollection();
        services.AddSingleton<AgentSessionStore>(new InMemoryAgentSessionStore());
        using var provider = services.BuildServiceProvider();
        using var handler = new AgentFrameworkResponseHandler(
            provider,
            new FoundryHostedAgentSource(agent),
            NullLogger<AgentFrameworkResponseHandler>.Instance);
        var request = new CreateResponse { Model = "test" };
        request.Input = BinaryData.FromObjectAsJson(new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_text", text = "Search locally" } }
            }
        });
        var context = new Mock<ResponseContext>("resp_" + new string('b', 46)) { CallBase = true };
        context.Setup(x => x.GetHistoryAsync(It.IsAny<CancellationToken>()))
            .ReturnsAsync(Array.Empty<OutputItem>());
        context.Setup(x => x.GetInputItemsAsync(It.IsAny<bool>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(Array.Empty<Item>());

        // Act
        var events = new List<ResponseStreamEvent>();
        await foreach (var responseEvent in handler.CreateAsync(request, context.Object, CancellationToken.None))
        {
            events.Add(responseEvent);
        }

        // Assert
        var mcpCall = Assert.IsType<OutputItemMcpToolCall>(
            Assert.Single(events.OfType<ResponseOutputItemDoneEvent>(), e => e.Item is OutputItemMcpToolCall).Item);
        Assert.Equal("local-mcp", mcpCall.ServerLabel);
        Assert.Equal("remote_search", mcpCall.Name);
        Assert.Equal("auto-approved MCP result", mcpCall.Output);
        Assert.DoesNotContain(
            events.OfType<ResponseOutputItemDoneEvent>(),
            e => e.Item is OutputItemFunctionToolCall or OutputItemFunctionToolCallOutput);
    }

    [Fact]
    public async Task ResponseHandler_ToolboxFunctionNameCollidesWithLocalFunction_RejectsRequestAsync()
    {
        // Arrange
        await using var toolbox = await ApprovalToolboxLoopbackServer.CreateAsync(metadata: null);
        await using var toolboxService = toolbox.CreateService();
        await toolboxService.StartAsync(CancellationToken.None);
        var localInvocationCount = 0;
        AIFunction localTool = AIFunctionFactory.Create(
            () =>
            {
                localInvocationCount++;
                return "local result";
            },
            name: "get_weather");
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Returns(ToUpdatesAsync(new ChatResponse(new ChatMessage(
                ChatRole.Assistant,
                [new FunctionCallContent("call_weather", "get_weather")]))));
        var agent = new ChatClientAgent(client.Object, new ChatClientAgentOptions
        {
            ChatOptions = new ChatOptions { Tools = [localTool] },
        });

        var services = new ServiceCollection();
        services.AddSingleton<AgentSessionStore>(new InMemoryAgentSessionStore());
        using var provider = services.BuildServiceProvider();
        using var handler = new AgentFrameworkResponseHandler(
            provider,
            new FoundryHostedAgentSource(agent),
            NullLogger<AgentFrameworkResponseHandler>.Instance,
            new FoundryResponsesServerOptions(),
            toolboxService);
        var request = new CreateResponse { Model = "test" };
        request.Input = BinaryData.FromObjectAsJson(new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_text", text = "Get the weather" } }
            }
        });
        var context = new Mock<ResponseContext>("resp_" + new string('9', 46)) { CallBase = true };
        context.Setup(x => x.GetHistoryAsync(It.IsAny<CancellationToken>()))
            .ReturnsAsync(Array.Empty<OutputItem>());
        context.Setup(x => x.GetInputItemsAsync(It.IsAny<bool>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(Array.Empty<Item>());

        // Act
        async Task InvokeAsync()
        {
            await foreach (var _ in handler.CreateAsync(request, context.Object, CancellationToken.None))
            {
                // Intentionally empty: enumerate the stream to trigger handler validation.
            }
        }

        var exception = await Assert.ThrowsAsync<InvalidOperationException>(InvokeAsync);

        // Assert
        Assert.Contains("collides", exception.Message, StringComparison.Ordinal);
        Assert.Equal(0, localInvocationCount);
        Assert.Equal(0, toolbox.InvocationCount);
        client.Verify(c => c.GetStreamingResponseAsync(
            It.IsAny<IEnumerable<ChatMessage>>(),
            It.IsAny<ChatOptions>(),
            It.IsAny<CancellationToken>()), Times.Never);
    }

    private static async IAsyncEnumerable<ChatResponseUpdate> ToUpdatesAsync(ChatResponse response)
    {
        await Task.CompletedTask;
        foreach (var update in response.ToChatResponseUpdates())
        {
            yield return update;
        }
    }
}
