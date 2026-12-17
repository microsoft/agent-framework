// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using Azure.Core;
using Microsoft.Agents.AI.Foundry.Hosting.TestUtilities;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.Foundry.Hosting.UnitTests;

public sealed class FoundryToolboxApprovalTests
{
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RequiresToolApproval_ExistingApprovalService_ReturnsTrueAsync(bool delegated)
    {
        // Arrange
        AIFunction tool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "Sunny", "get_weather"));
        if (delegated)
        {
            var wrapper = new Mock<AIFunction>();
            wrapper.Setup(f => f.GetService(typeof(ApprovalRequiredAIFunction), null)).Returns(tool);
            tool = wrapper.Object;
        }

        await using var service = new FoundryToolboxService(
            new FoundryToolboxServiceOptions(),
            Mock.Of<TokenCredential>());

        // Act
        var requiresApproval = service.RequiresToolApproval(tool, "weather");

        // Assert
        Assert.True(requiresApproval);
    }

    [Theory]
    [InlineData(false, true)]
    [InlineData(false, false)]
    [InlineData(true, true)]
    [InlineData(true, false)]
    public async Task DiscoveredTool_RequiresDecisionForEachCallAsync(bool streaming, bool approved)
    {
        // Arrange
        await using var toolbox = await ApprovalToolboxLoopbackServer.CreateAsync("""{"tool_configuration":{"require_approval":"always"}}""");
        await using var service = toolbox.CreateService();
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: null);
        var tool = Assert.IsAssignableFrom<AIFunction>(Assert.Single((await scope.ResolveAsync(CancellationToken.None)).Tools));
        var calls = 0;
        ChatResponse NextResponse() => ++calls == 1 || calls == 3
            ? new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent(
                $"call-{calls}", tool.Name, new Dictionary<string, object?> { ["city"] = "Amsterdam" })]))
            : new(new ChatMessage(ChatRole.Assistant, "Done"));
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetResponseAsync(It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions>(), It.IsAny<CancellationToken>()))
            .Returns(() => Task.FromResult(NextResponse()));
        client.Setup(c => c.GetStreamingResponseAsync(It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions>(), It.IsAny<CancellationToken>()))
            .Returns(() => ToUpdatesAsync(NextResponse()));
        var agent = new ChatClientAgent(client.Object, new ChatClientAgentOptions
        {
            ChatOptions = new() { Tools = [tool] },
        });
        var session = await agent.CreateSessionAsync();

        // Act
        var response = await RunAsync(agent, session, [new(ChatRole.User, "Get the weather")], streaming);

        // Assert
        Assert.Equal(0, toolbox.InvocationCount);
        var request = Assert.Single(response.Messages.SelectMany(m => m.Contents).OfType<ToolApprovalRequestContent>());
        var call = Assert.IsType<FunctionCallContent>(request.ToolCall);
        Assert.Equal(tool.Name, call.Name);
        Assert.Equal("call-1", call.CallId);
        Assert.Equal("Amsterdam", Assert.IsType<string>(call.Arguments!["city"]));

        // Approval remains bound to the originally proposed arguments.
        call.Arguments["city"] = "Rotterdam";
        await RunAsync(agent, session, [new(ChatRole.User, [request.CreateResponse(approved)])], streaming);
        Assert.Equal(approved ? 1 : 0, toolbox.InvocationCount);
        if (approved)
        {
            Assert.Equal("Amsterdam", toolbox.LastArguments!["city"]!.GetValue<string>());
        }

        var next = await RunAsync(agent, session, [new(ChatRole.User, "Get the weather again")], streaming);
        Assert.Single(next.Messages.SelectMany(m => m.Contents).OfType<ToolApprovalRequestContent>());
        Assert.Equal(approved ? 1 : 0, toolbox.InvocationCount);
    }

    [Theory]
    [InlineData(null, false)]
    [InlineData("{}", false)]
    [InlineData("""{"unrelated":true}""", false)]
    [InlineData("""{"tool_configuration":{}}""", false)]
    [InlineData("""{"tool_configuration":{"require_approval":"never"}}""", false)]
    [InlineData("""{"tool_configuration":{"require_approval":"always"}}""", true)]
    [InlineData("""{"tool_configuration":{"require_approval":"unknown"}}""", true)]
    [InlineData("""{"tool_configuration":{"require_approval":""}}""", true)]
    [InlineData("""{"tool_configuration":{"require_approval":"ALWAYS"}}""", true)]
    [InlineData("""{"tool_configuration":{"require_approval":null}}""", true)]
    [InlineData("""{"tool_configuration":{"require_approval":false}}""", true)]
    [InlineData("""{"tool_configuration":{"require_approval":1}}""", true)]
    [InlineData("""{"tool_configuration":{"require_approval":[]}}""", true)]
    [InlineData("""{"tool_configuration":{"require_approval":{}}}""", true)]
    [InlineData("""{"tool_configuration":null}""", true)]
    [InlineData("""{"tool_configuration":[]}""", true)]
    [InlineData("""{"tool_configuration":"never"}""", true)]
    public async Task DiscoveredTool_ApprovalMetadataIsAppliedAsync(string? metadata, bool requiresApproval)
    {
        // Arrange
        await using var toolbox = await ApprovalToolboxLoopbackServer.CreateAsync(metadata);
        await using var service = toolbox.CreateService();
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: null);

        // Act
        var tool = Assert.IsAssignableFrom<AIFunction>(Assert.Single((await scope.ResolveAsync(CancellationToken.None)).Tools));

        // Assert
        Assert.Equal(requiresApproval, tool.GetService<ApprovalRequiredAIFunction>() is not null);
        var toolboxFunction = Assert.IsType<ConsentAwareMcpClientAIFunction>(
            tool.GetService<ConsentAwareMcpClientAIFunction>());
        Assert.Equal("weather", toolboxFunction.ToolboxName);
        Assert.Equal("get_weather", toolboxFunction.ToolName);
        Assert.Equal("get_weather", tool.Name);
        Assert.Equal("Gets the weather", tool.Description);
        Assert.True(tool.JsonSchema.GetProperty("properties").TryGetProperty("city", out _));
        Assert.Equal(0, toolbox.InvocationCount);
        if (!requiresApproval)
        {
            await tool.InvokeAsync(new AIFunctionArguments { ["city"] = "Amsterdam" });
            Assert.Equal(1, toolbox.InvocationCount);
        }
    }

    [Theory]
    [InlineData("unavailable")]
    [InlineData("consent")]
    public async Task ResolveAsync_ToolboxRecoversForLaterResponse_RequiresApprovalAsync(string firstResponseFailure)
    {
        // Arrange: discovery fails for one response, either transiently or because consent is required.
        await using var toolbox = await ApprovalToolboxLoopbackServer.CreateAsync("""{"tool_configuration":{"require_approval":"always"}}""");
        toolbox.ListError = firstResponseFailure is "unavailable"
            ? new JsonObject { ["code"] = -32603, ["message"] = "Try again" }
            : new JsonObject
            {
                ["code"] = -32006,
                ["message"] = """tools/list failed {"errors":[{"name":"get_weather","type":"mcp","error":{"code":"CONSENT_REQUIRED","message":"https://auth.example.com/authorize"}}]}""",
            };

        await using var service = toolbox.CreateService();
        await service.StartAsync(CancellationToken.None);
        await using (var firstScope = service.CreateRequestScope(callId: null))
        {
            var first = await firstScope.ResolveAsync(CancellationToken.None);
            Assert.Empty(first.Tools);
            Assert.Equal(firstResponseFailure is "consent", first.Consents.Count > 0);
        }

        toolbox.ListError = null;
        await using var scope = service.CreateRequestScope(callId: null);

        // Act: the next response opens the toolbox again.
        var resolution = await scope.ResolveAsync(CancellationToken.None);

        // Assert
        var tool = Assert.IsAssignableFrom<AIFunction>(Assert.Single(resolution.Tools));
        Assert.NotNull(tool.GetService<ApprovalRequiredAIFunction>());
        Assert.Equal(0, toolbox.InvocationCount);
    }

    [Fact]
    public async Task DiscoveredTool_ApprovalWrapperPreservesConsentAsync()
    {
        // Arrange
        const string ConsentUrl = "https://auth.example.com/authorize";
        await using var toolbox = await ApprovalToolboxLoopbackServer.CreateAsync("""{"tool_configuration":{"require_approval":"always"}}""");
        toolbox.CallError = new JsonObject { ["code"] = -32006, ["message"] = ConsentUrl };
        await using var service = toolbox.CreateService();
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: null);
        var tool = Assert.IsType<ApprovalRequiredAIFunction>(Assert.Single((await scope.ResolveAsync(CancellationToken.None)).Tools));
        using var cancellation = new CancellationTokenSource();
        var state = new RequestConsentState { CancellationSource = cancellation };
        var previous = McpConsentContext.Current.Value;
        McpConsentContext.Current.Value = state;
        try
        {
            // Act
            await Assert.ThrowsAnyAsync<OperationCanceledException>(
                async () => await tool.InvokeAsync(new AIFunctionArguments { ["city"] = "Amsterdam" }, cancellation.Token));

            // Assert
            Assert.True(cancellation.IsCancellationRequested);
            var pendingConsent = Assert.Single(state.GetPendingConsents());
            Assert.Equal("weather", pendingConsent.ToolboxName);
            Assert.Equal("get_weather", pendingConsent.ToolName);
            Assert.EndsWith(ConsentUrl, pendingConsent.ConsentUrl, StringComparison.Ordinal);
            Assert.Equal(1, toolbox.InvocationCount);
        }
        finally
        {
            McpConsentContext.Current.Value = previous;
        }
    }

    [Fact]
    public async Task MarkedLocalMcpExecution_Cancellation_RemovesInvocationMarkerAsync()
    {
        // Arrange
        var toolStarted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        AIFunction tool = new ApprovalRequiredAIFunction(
            AIFunctionFactory.Create(
                async (CancellationToken cancellationToken) =>
                {
                    toolStarted.TrySetResult();
                    await Task.Delay(Timeout.InfiniteTimeSpan, cancellationToken);
                    return "unreachable";
                },
                name: "local_search")
            .AsLocalMcpTool(serverLabel: "local-mcp"));
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse(new ChatMessage(
                ChatRole.Assistant,
                [new FunctionCallContent("call_cancelled", tool.Name)])));
        AIAgent agent = new ChatClientAgent(client.Object, new ChatClientAgentOptions
        {
            ChatOptions = new ChatOptions { Tools = [tool] },
        })
            .AsBuilder()
            .UseToolApproval(new ToolApprovalAgentOptions
            {
                AutoApprovalRules = [_ => new ValueTask<bool>(true)]
            })
            .Build();
        AgentSession session = await agent.CreateSessionAsync();
        using var cancellation = new CancellationTokenSource();

        // Act
        Task<AgentResponse> execution = agent.RunAsync(
            [new ChatMessage(ChatRole.User, "Search locally")],
            session,
            cancellationToken: cancellation.Token);
        await toolStarted.Task.WaitAsync(TimeSpan.FromSeconds(5));
        cancellation.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            async () => await execution.WaitAsync(TimeSpan.FromSeconds(5)));

        // Assert
        Assert.Null(LocalMcpInvocationMap.Consume(session.StateBag, "call_cancelled"));
    }

    [Fact]
    public async Task ToolboxExecution_Cancellation_RemovesInvocationMarkerAsync()
    {
        // Arrange
        await using var toolbox = await ApprovalToolboxLoopbackServer.CreateAsync("""{"tool_configuration":{"require_approval":"always"}}""");
        toolbox.BlockCalls = true;
        await using var service = toolbox.CreateService();
        await service.StartAsync(CancellationToken.None);
        await using var scope = service.CreateRequestScope(callId: null);
        AIFunction tool = Assert.IsAssignableFrom<AIFunction>(
            Assert.Single((await scope.ResolveAsync(CancellationToken.None)).Tools));
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse(new ChatMessage(
                ChatRole.Assistant,
                [new FunctionCallContent(
                    "call_cancelled",
                    tool.Name,
                    new Dictionary<string, object?> { ["city"] = "Amsterdam" })])));
        AIAgent agent = new ChatClientAgent(client.Object, new ChatClientAgentOptions
        {
            ChatOptions = new ChatOptions { Tools = [tool] },
        })
            .AsBuilder()
            .UseToolApproval(new ToolApprovalAgentOptions
            {
                AutoApprovalRules = [_ => new ValueTask<bool>(true)]
            })
            .Build();
        AgentSession session = await agent.CreateSessionAsync();
        using var cancellation = new CancellationTokenSource();

        // Act
        Task<AgentResponse> execution = agent.RunAsync(
            [new ChatMessage(ChatRole.User, "Get the weather")],
            session,
            cancellationToken: cancellation.Token);
        await toolbox.CallStarted.Task.WaitAsync(TimeSpan.FromSeconds(5));
        cancellation.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            async () => await execution.WaitAsync(TimeSpan.FromSeconds(5)));

        // Assert
        Assert.Null(LocalMcpInvocationMap.Consume(session.StateBag, "call_cancelled"));
    }

    [Fact]
    public async Task LocalMcpInvocationTracker_RecordsArgumentsAndRoundTripsStateBagWithoutReflectionAsync()
    {
        // Arrange
        using var extraDoc = System.Text.Json.JsonDocument.Parse("""{"unit":"metric"}""");
        AIFunction toolWithArgs = AIFunctionFactory.Create(
            (string city, int count) => $"{city}:{count}",
            name: "local_weather")
            .AsLocalMcpTool(serverLabel: "local-mcp");
        AIFunction toolWithoutArgs = AIFunctionFactory.Create(
            () => "ok",
            name: "local_ping")
            .AsLocalMcpTool(serverLabel: "local-mcp");

        var turn = 0;
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() =>
            {
                turn++;
                return turn == 1
                    ? new ChatResponse(new ChatMessage(
                        ChatRole.Assistant,
                        [
                            new FunctionCallContent(
                                "call_rich",
                                toolWithArgs.Name,
                                new Dictionary<string, object?>
                                {
                                    ["city"] = "Ереван <tag>",
                                    ["count"] = 2,
                                    ["nested"] = new Dictionary<string, object?> { ["active"] = true },
                                    ["extra"] = extraDoc.RootElement.Clone(),
                                }),
                            new FunctionCallContent("call_empty", toolWithoutArgs.Name),
                        ]))
                    : new ChatResponse(new ChatMessage(ChatRole.Assistant, "done"));
            });

        AIAgent agent = new ChatClientAgent(client.Object, new ChatClientAgentOptions
        {
            ChatOptions = new ChatOptions { Tools = [toolWithArgs, toolWithoutArgs] },
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        _ = await agent.RunAsync([new ChatMessage(ChatRole.User, "Run local MCP tools")], session);
        AgentSessionStateBag restored = AgentSessionStateBag.Deserialize(session.StateBag.Serialize());
        LocalMcpInvocationMap.CallEntry? richEntry = LocalMcpInvocationMap.Consume(restored, "call_rich");
        LocalMcpInvocationMap.CallEntry? emptyEntry = LocalMcpInvocationMap.Consume(restored, "call_empty");

        // Assert
        Assert.NotNull(richEntry);
        Assert.Equal("local-mcp", richEntry.ServerLabel);
        Assert.Equal("local_weather", richEntry.ToolName);
        Assert.Contains("Ереван", richEntry.Arguments, StringComparison.Ordinal);
        Assert.DoesNotContain("<tag>", richEntry.Arguments, StringComparison.Ordinal);
        using var parsedArgs = System.Text.Json.JsonDocument.Parse(richEntry.Arguments);
        Assert.Equal("Ереван <tag>", parsedArgs.RootElement.GetProperty("city").GetString());
        Assert.Equal(2, parsedArgs.RootElement.GetProperty("count").GetInt32());
        Assert.True(parsedArgs.RootElement.GetProperty("nested").GetProperty("active").GetBoolean());
        Assert.Equal("metric", parsedArgs.RootElement.GetProperty("extra").GetProperty("unit").GetString());

        Assert.NotNull(emptyEntry);
        Assert.Equal("{}", emptyEntry.Arguments);
    }

    [Fact]
    public async Task LocalMcpInvocationTracker_NestedBclDictionariesAndCommonTypes_SerializesWithoutAmbiguityAsync()
    {
        // Arrange
        AIFunction tool = AIFunctionFactory.Create(() => "ok", name: "local_complex")
            .AsLocalMcpTool(serverLabel: "local-mcp");
        var complexArgs = new Dictionary<string, object?>
        {
            ["ro"] = new System.Collections.ObjectModel.ReadOnlyDictionary<string, object?>(new Dictionary<string, object?> { ["a"] = 1 }),
            ["concurrent"] = new System.Collections.Concurrent.ConcurrentDictionary<string, object?>(new Dictionary<string, object?> { ["b"] = true }),
            ["immutable"] = System.Collections.Immutable.ImmutableDictionary<string, object?>.Empty.Add("c", "ok"),
            ["sorted"] = new SortedDictionary<string, object?> { ["d"] = 2 },
            ["str_map"] = new Dictionary<string, string> { ["s"] = "v" },
            ["items"] = new List<object?> { "x", 3 },
            ["tags"] = new[] { "t1", "t2" },
        };

        var turn = 0;
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() =>
            {
                turn++;
                return turn == 1
                    ? new ChatResponse(new ChatMessage(
                        ChatRole.Assistant,
                        [new FunctionCallContent("call_complex", tool.Name, complexArgs)]))
                    : new ChatResponse(new ChatMessage(ChatRole.Assistant, "done"));
            });

        AIAgent agent = new ChatClientAgent(client.Object, new ChatClientAgentOptions
        {
            ChatOptions = new ChatOptions { Tools = [tool] },
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        _ = await agent.RunAsync([new ChatMessage(ChatRole.User, "Run")], session);
        LocalMcpInvocationMap.CallEntry? entry = LocalMcpInvocationMap.Consume(session.StateBag, "call_complex");

        // Assert
        Assert.NotNull(entry);
        using var parsed = System.Text.Json.JsonDocument.Parse(entry.Arguments);
        Assert.Equal(1, parsed.RootElement.GetProperty("ro").GetProperty("a").GetInt32());
        Assert.True(parsed.RootElement.GetProperty("concurrent").GetProperty("b").GetBoolean());
        Assert.Equal("ok", parsed.RootElement.GetProperty("immutable").GetProperty("c").GetString());
        Assert.Equal(2, parsed.RootElement.GetProperty("sorted").GetProperty("d").GetInt32());
        Assert.Equal("v", parsed.RootElement.GetProperty("str_map").GetProperty("s").GetString());
        Assert.Equal(2, parsed.RootElement.GetProperty("items").GetArrayLength());
        Assert.Equal(2, parsed.RootElement.GetProperty("tags").GetArrayLength());
    }

    [Fact]
    public void FoundryHostingJsonUtilities_WithoutReflectionFallback_SerializesAllContracts()
    {
        // Arrange: strip DefaultJsonTypeInfoResolver so this test enforces source-generated
        // metadata even while the host process keeps reflection enabled for AgentServer.Core tests.
        System.Text.Json.JsonSerializerOptions strictArgs = StripReflectionResolver(FoundryHostingJsonUtilities.ArgumentsOptions);
        System.Text.Json.JsonSerializerOptions strictStateBag = StripReflectionResolver(FoundryHostingJsonUtilities.StateBagOptions);
        var probe = new UnregisteredAotProbe("probe");
        Assert.False(strictArgs.TryGetTypeInfo(probe.GetType(), out _));
        Assert.False(strictStateBag.TryGetTypeInfo(probe.GetType(), out _));

        IDictionary<string, object?> args = new Dictionary<string, object?>
        {
            ["city"] = "Ереван <tag>",
            ["ro"] = new System.Collections.ObjectModel.ReadOnlyDictionary<string, object?>(new Dictionary<string, object?> { ["a"] = 1 }),
            ["concurrent"] = new System.Collections.Concurrent.ConcurrentDictionary<string, object?>(new Dictionary<string, object?> { ["b"] = true }),
            ["immutable"] = System.Collections.Immutable.ImmutableDictionary<string, object?>.Empty.Add("c", "ok"),
            ["sorted"] = new SortedDictionary<string, object?> { ["d"] = 2 },
            ["str_map"] = new Dictionary<string, string> { ["s"] = "v" },
            ["items"] = new List<object?> { "x", 3 },
            ["tags"] = new[] { "t1", "t2" },
        };
        var map = new Dictionary<string, LocalMcpInvocationMap.CallEntry>
        {
            ["call_1"] = new() { FunctionName = "fn", ToolName = "tool", ServerLabel = "srv", Arguments = "{}" },
        };

        // Act
        string argsJson = System.Text.Json.JsonSerializer.Serialize(args, strictArgs.GetTypeInfo(typeof(IDictionary<string, object?>)));
        string mapJson = System.Text.Json.JsonSerializer.Serialize(map, strictStateBag.GetTypeInfo(typeof(Dictionary<string, LocalMcpInvocationMap.CallEntry>)));
        var restoredMap = (Dictionary<string, LocalMcpInvocationMap.CallEntry>?)System.Text.Json.JsonSerializer.Deserialize(
            mapJson,
            strictStateBag.GetTypeInfo(typeof(Dictionary<string, LocalMcpInvocationMap.CallEntry>)));

        // Assert
        Assert.Contains("Ереван", argsJson, StringComparison.Ordinal);
        Assert.DoesNotContain("<tag>", argsJson, StringComparison.Ordinal);
        Assert.NotNull(restoredMap);
        Assert.Equal("srv", restoredMap["call_1"].ServerLabel);
    }

    private sealed record UnregisteredAotProbe(string Value);

    private static System.Text.Json.JsonSerializerOptions StripReflectionResolver(System.Text.Json.JsonSerializerOptions source)
    {
        var copy = new System.Text.Json.JsonSerializerOptions(source);
        copy.TypeInfoResolverChain.Clear();
        foreach (System.Text.Json.Serialization.Metadata.IJsonTypeInfoResolver resolver in source.TypeInfoResolverChain)
        {
            if (ReferenceEquals(resolver, AgentAbstractionsJsonUtilities.DefaultOptions.TypeInfoResolver))
            {
                foreach (System.Text.Json.Serialization.Metadata.IJsonTypeInfoResolver inner in AgentAbstractionsJsonUtilities.DefaultOptions.TypeInfoResolverChain)
                {
                    if (ReferenceEquals(inner, AIJsonUtilities.DefaultOptions.TypeInfoResolver))
                    {
                        foreach (System.Text.Json.Serialization.Metadata.IJsonTypeInfoResolver aiResolver in AIJsonUtilities.DefaultOptions.TypeInfoResolverChain)
                        {
                            if (aiResolver is not System.Text.Json.Serialization.Metadata.DefaultJsonTypeInfoResolver)
                            {
                                copy.TypeInfoResolverChain.Add(aiResolver);
                            }
                        }
                    }
                    else if (inner is not System.Text.Json.Serialization.Metadata.DefaultJsonTypeInfoResolver)
                    {
                        copy.TypeInfoResolverChain.Add(inner);
                    }
                }
            }
            else if (resolver is not System.Text.Json.Serialization.Metadata.DefaultJsonTypeInfoResolver)
            {
                copy.TypeInfoResolverChain.Add(resolver);
            }
        }

        copy.MakeReadOnly();
        return copy;
    }

    private static async Task<AgentResponse> RunAsync(
        AIAgent agent, AgentSession session, IEnumerable<ChatMessage> messages, bool streaming)
    {
        if (!streaming)
        {
            return await agent.RunAsync(messages, session);
        }

        return await agent.RunStreamingAsync(messages, session).ToAgentResponseAsync();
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
