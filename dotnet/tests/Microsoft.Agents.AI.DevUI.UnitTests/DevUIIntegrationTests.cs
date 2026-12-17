// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using System.Threading.Tasks;
using Microsoft.Agents.AI.DevUI.Entities;
using Microsoft.Agents.AI.Workflows;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Moq;
using Moq.Protected;

namespace Microsoft.Agents.AI.DevUI.UnitTests;

public class DevUIIntegrationTests
{
    private sealed class NoOpExecutor(string id) : Executor(id)
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder)
            => protocolBuilder.ConfigureRoutes(routeBuilder =>
                                               routeBuilder.AddHandler<object>((msg, ctx) => ctx.SendMessageAsync(msg)));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void WorkflowDump_PreservesConnectionsAndOptionalRoutingMetadata(bool customRouting)
    {
        // Arrange
        var start = new NoOpExecutor("start");
        var split = new NoOpExecutor("split");
        var left = new NoOpExecutor("left");
        var right = new NoOpExecutor("right");
        var join = new NoOpExecutor("join");
        var workflow = new WorkflowBuilder(start)
            .WithName("review")
            .WithDescription("Parallel review")
            .AddEdge<string>(start, split, customRouting ? message => message is not null : null)
            .AddFanOutEdge<string>(split, [left, right], customRouting ? (_, count) => Enumerable.Range(0, count) : null)
            .AddFanInBarrierEdge([left, right], join)
            .Build();

        // Act
        var dump = workflow.ToDevUIDict();

        // Assert
        Assert.Equal("review", dump["id"].GetString());
        Assert.Equal("review", dump["name"].GetString());
        Assert.Equal("Parallel review", dump["description"].GetString());
        Assert.Equal("start", dump["start_executor_id"].GetString());
        var executors = dump["executors"].EnumerateObject().OrderBy(executor => executor.Name, StringComparer.Ordinal).ToArray();
        Assert.Equal(["join", "left", "right", "split", "start"], executors.Select(executor => executor.Name));
        Assert.All(executors, executor => Assert.Equal(executor.Name, executor.Value.GetProperty("id").GetString()));

        var groups = dump["edge_groups"].EnumerateArray().ToLookup(group => group.GetProperty("type").GetString());
        var directEdge = Assert.Single(Assert.Single(groups["SingleEdgeGroup"]).GetProperty("edges").EnumerateArray());
        Assert.Equal("start", directEdge.GetProperty("source_id").GetString());
        Assert.Equal("split", directEdge.GetProperty("target_id").GetString());
        Assert.Equal(customRouting, directEdge.TryGetProperty("condition_name", out var condition));

        var fanOut = Assert.Single(groups["FanOutEdgeGroup"]);
        AssertConnections(fanOut, ("split", "left"), ("split", "right"));
        Assert.Equal(customRouting, fanOut.TryGetProperty("selection_func_name", out var selector));
        if (customRouting)
        {
            Assert.Equal("predicate", condition.GetString());
            Assert.Equal("selector", selector.GetString());
        }

        Assert.NotEmpty(groups["FanInEdgeGroup"]);
        Assert.All(groups["FanInEdgeGroup"], group => AssertConnections(group, ("left", "join"), ("right", "join")));

        static void AssertConnections(JsonElement group, params (string? Source, string? Target)[] expected)
        {
            var actual = group.GetProperty("edges").EnumerateArray()
                .Select(edge => (Source: edge.GetProperty("source_id").GetString(), Target: edge.GetProperty("target_id").GetString()))
                .OrderBy(edge => edge.Source, StringComparer.Ordinal)
                .ThenBy(edge => edge.Target, StringComparer.Ordinal);
            Assert.Equal(expected, actual);
        }
    }

    [Fact]
    public async Task EntityInfo_FindsKeyedAgentByNameAndDefaultAgentByIdAsync()
    {
        // Arrange
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        var providerUri = new Uri("https://chat.example.com/");
        var chatClient = new Mock<IChatClient>();
        chatClient.Setup(client => client.GetService(typeof(ChatClientMetadata), null))
            .Returns(new ChatClientMetadata("test-provider", providerUri, "test-model"));
        var tool = AIFunctionFactory.Create(static () => "ready", "status");
        var namedAgent = new ChatClientAgent(chatClient.Object, "Summarize the result.", "reviewer", tools: [tool, tool]);
        var unnamedAgent = new Mock<AIAgent>();
        unnamedAgent.Protected().SetupGet<string>("IdCore").Returns("fallback-agent");
        builder.Services.AddKeyedSingleton<AIAgent>("review-registration", namedAgent);
        builder.Services.AddSingleton(unnamedAgent.Object);

        await using WebApplication app = builder.Build();
        app.MapEntities();
        await app.StartAsync();
        using var client = app.GetTestClient();

        // Act
        var named = await client.GetFromJsonAsync<EntityInfo>(new Uri("/v1/entities/REVIEWER/info?type=Agent", UriKind.Relative));
        var unnamed = await client.GetFromJsonAsync<EntityInfo>(new Uri("/v1/entities/FALLBACK-AGENT/info", UriKind.Relative));

        // Assert
        Assert.NotNull(named);
        Assert.Equal("reviewer", named.Id);
        Assert.Equal("agent", named.Type);
        Assert.Equal("Summarize the result.", named.Instructions);
        Assert.Equal("test-model", named.ModelId);
        Assert.Equal("status", Assert.Single(named.Tools));
        Assert.Equal("test-provider", named.Metadata["chat_client_provider"].GetString());
        Assert.Equal("test-provider", named.Metadata["provider_name"].GetString());
        Assert.Equal(providerUri.AbsoluteUri, named.Metadata["provider_uri"].GetString());

        Assert.NotNull(unnamed);
        Assert.Equal("fallback-agent", unnamed.Id);
        Assert.Equal(unnamed.Id, unnamed.Name);
        Assert.Null(unnamed.ChatClientType);
        Assert.Empty(unnamed.Tools);
    }

    [Fact]
    public async Task EntityInfo_UsesStartExecutorForUnnamedWorkflowAndHonorsTypeFilterAsync()
    {
        // Arrange
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        var draft = new NoOpExecutor("draft");
        var keyedWorkflow = new WorkflowBuilder(draft)
            .WithName("draft-workflow")
            .AddEdge(draft, new NoOpExecutor("edit"))
            .Build();
        var defaultWorkflow = new WorkflowBuilder(new NoOpExecutor("publish")).Build();
        builder.Services.AddKeyedSingleton("draft-registration", keyedWorkflow);
        builder.Services.AddSingleton(defaultWorkflow);

        await using WebApplication app = builder.Build();
        app.MapEntities();
        await app.StartAsync();
        using var client = app.GetTestClient();

        // Act
        var keyed = await client.GetFromJsonAsync<EntityInfo>(new Uri("/v1/entities/draft-workflow/info", UriKind.Relative));
        var unnamed = await client.GetFromJsonAsync<EntityInfo>(new Uri("/v1/entities/PUBLISH/info?type=Workflow", UriKind.Relative));
        using var wrongType = await client.GetAsync(new Uri("/v1/entities/publish/info?type=agent", UriKind.Relative));

        // Assert
        Assert.NotNull(keyed);
        Assert.Equal("draft-workflow", keyed.Id);
        Assert.Equal("draft", keyed.StartExecutorId);
        Assert.NotNull(keyed.Executors);
        Assert.Equal(["draft", "edit"], keyed.Executors.Order(StringComparer.Ordinal));

        Assert.NotNull(unnamed);
        Assert.Equal("workflow", unnamed.Type);
        Assert.Equal("publish", unnamed.Id);
        Assert.Equal(unnamed.Id, unnamed.Name);
        Assert.Equal("publish", unnamed.StartExecutorId);
        Assert.Equal(["publish"], unnamed.Executors);
        var workflowDump = unnamed.WorkflowDump;
        Assert.NotNull(workflowDump);
        var dump = workflowDump!.Value;
        Assert.True(Guid.TryParse(dump.GetProperty("id").GetString(), out _));
        Assert.False(dump.TryGetProperty("name", out _));
        Assert.False(dump.TryGetProperty("description", out _));
        Assert.Empty(dump.GetProperty("edge_groups").EnumerateArray());
        Assert.Equal(HttpStatusCode.NotFound, wrongType.StatusCode);
    }

    [Fact]
    public async Task TestServerWithDevUI_ResolvesRequestToWorkflow_ByKeyAsync()
    {
        // Arrange
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        var mockChatClient = new Mock<IChatClient>();
        var agent = new ChatClientAgent(mockChatClient.Object, "Test", "agent-name");

        builder.Services.AddKeyedSingleton<AIAgent>("registration-key", agent);
        builder.Services.AddDevUI(o => o.AllowRemoteAccess = true);

        using WebApplication app = builder.Build();
        app.MapDevUI();

        await app.StartAsync();

        // Act
        var resolvedAgent = app.Services.GetKeyedService<AIAgent>("registration-key");
        var client = app.GetTestClient();
        var response = await client.GetAsync(new Uri("/v1/entities", uriKind: UriKind.Relative));

        var discoveryResponse = await response.Content.ReadFromJsonAsync<DiscoveryResponse>();
        Assert.NotNull(discoveryResponse);
        Assert.Single(discoveryResponse.Entities);
        Assert.Equal("agent-name", discoveryResponse.Entities[0].Name);
    }

    [Fact]
    public async Task TestServerWithDevUI_ResolvesMultipleAIAgents_ByKeyAsync()
    {
        // Arrange
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        var mockChatClient = new Mock<IChatClient>();
        var agent1 = new ChatClientAgent(mockChatClient.Object, "Test", "agent-one");
        var agent2 = new ChatClientAgent(mockChatClient.Object, "Test", "agent-two");
        var agent3 = new ChatClientAgent(mockChatClient.Object, "Test", "agent-three");

        builder.Services.AddKeyedSingleton<AIAgent>("key-1", agent1);
        builder.Services.AddKeyedSingleton<AIAgent>("key-2", agent2);
        builder.Services.AddKeyedSingleton<AIAgent>("key-3", agent3);
        builder.Services.AddDevUI(o => o.AllowRemoteAccess = true);

        using WebApplication app = builder.Build();
        app.MapDevUI();

        await app.StartAsync();

        // Act
        var client = app.GetTestClient();
        var response = await client.GetAsync(new Uri("/v1/entities", uriKind: UriKind.Relative));

        var discoveryResponse = await response.Content.ReadFromJsonAsync<DiscoveryResponse>();

        // Assert
        Assert.NotNull(discoveryResponse);
        Assert.Equal(3, discoveryResponse.Entities.Count);
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "agent-one" && e.Type == "agent");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "agent-two" && e.Type == "agent");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "agent-three" && e.Type == "agent");
    }

    [Fact]
    public async Task TestServerWithDevUI_ResolvesAIAgents_WithKeyedAndDefaultRegistrationAsync()
    {
        // Arrange
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        var mockChatClient = new Mock<IChatClient>();
        var agentKeyed1 = new ChatClientAgent(mockChatClient.Object, "Test", "keyed-agent-one");
        var agentKeyed2 = new ChatClientAgent(mockChatClient.Object, "Test", "keyed-agent-two");
        var agentDefault = new ChatClientAgent(mockChatClient.Object, "Test", "default-agent");

        builder.Services.AddKeyedSingleton<AIAgent>("key-1", agentKeyed1);
        builder.Services.AddKeyedSingleton<AIAgent>("key-2", agentKeyed2);
        builder.Services.AddSingleton<AIAgent>(agentDefault);
        builder.Services.AddDevUI(o => o.AllowRemoteAccess = true);

        using WebApplication app = builder.Build();
        app.MapDevUI();

        await app.StartAsync();

        // Act
        var client = app.GetTestClient();
        var response = await client.GetAsync(new Uri("/v1/entities", uriKind: UriKind.Relative));

        var discoveryResponse = await response.Content.ReadFromJsonAsync<DiscoveryResponse>();

        // Assert
        Assert.NotNull(discoveryResponse);
        Assert.Equal(3, discoveryResponse.Entities.Count);
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "keyed-agent-one" && e.Type == "agent");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "keyed-agent-two" && e.Type == "agent");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "default-agent" && e.Type == "agent");
    }

    [Fact]
    public async Task TestServerWithDevUI_ResolvesMultipleWorkflows_ByKeyAsync()
    {
        // Arrange
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        var workflow1 = new WorkflowBuilder("executor-1")
            .WithName("workflow-one")
            .WithDescription("First workflow")
            .BindExecutor(new NoOpExecutor("executor-1"))
            .Build();

        var workflow2 = new WorkflowBuilder("executor-2")
            .WithName("workflow-two")
            .WithDescription("Second workflow")
            .BindExecutor(new NoOpExecutor("executor-2"))
            .Build();

        var workflow3 = new WorkflowBuilder("executor-3")
            .WithName("workflow-three")
            .WithDescription("Third workflow")
            .BindExecutor(new NoOpExecutor("executor-3"))
            .Build();

        builder.Services.AddKeyedSingleton("key-1", workflow1);
        builder.Services.AddKeyedSingleton("key-2", workflow2);
        builder.Services.AddKeyedSingleton("key-3", workflow3);
        builder.Services.AddDevUI(o => o.AllowRemoteAccess = true);

        using WebApplication app = builder.Build();
        app.MapDevUI();

        await app.StartAsync();

        // Act
        var client = app.GetTestClient();
        var response = await client.GetAsync(new Uri("/v1/entities", uriKind: UriKind.Relative));

        var discoveryResponse = await response.Content.ReadFromJsonAsync<DiscoveryResponse>();

        // Assert
        Assert.NotNull(discoveryResponse);
        Assert.Equal(3, discoveryResponse.Entities.Count);
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "workflow-one" && e.Type == "workflow");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "workflow-two" && e.Type == "workflow");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "workflow-three" && e.Type == "workflow");
    }

    [Fact(Skip = "Flaky in merge_group; see https://github.com/microsoft/agent-framework/issues/5845")]
    public async Task TestServerWithDevUI_ResolvesWorkflows_WithKeyedAndDefaultRegistrationAsync()
    {
        // Arrange
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        var workflowKeyed1 = new WorkflowBuilder("executor-1")
            .WithName("keyed-workflow-one")
            .BindExecutor(new NoOpExecutor("executor-1"))
            .Build();

        var workflowKeyed2 = new WorkflowBuilder("executor-2")
            .WithName("keyed-workflow-two")
            .BindExecutor(new NoOpExecutor("executor-2"))
            .Build();

        var workflowDefault = new WorkflowBuilder("executor-default")
            .WithName("default-workflow")
            .BindExecutor(new NoOpExecutor("executor-default"))
            .Build();

        builder.Services.AddKeyedSingleton("key-1", workflowKeyed1);
        builder.Services.AddKeyedSingleton("key-2", workflowKeyed2);
        builder.Services.AddSingleton(workflowDefault);
        builder.Services.AddDevUI(o => o.AllowRemoteAccess = true);

        using WebApplication app = builder.Build();
        app.MapDevUI();

        await app.StartAsync();

        // Act
        var client = app.GetTestClient();
        var response = await client.GetAsync(new Uri("/v1/entities", uriKind: UriKind.Relative));

        var discoveryResponse = await response.Content.ReadFromJsonAsync<DiscoveryResponse>();

        // Assert
        Assert.NotNull(discoveryResponse);
        Assert.Equal(3, discoveryResponse.Entities.Count);
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "keyed-workflow-one" && e.Type == "workflow");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "keyed-workflow-two" && e.Type == "workflow");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "default-workflow" && e.Type == "workflow");
    }

    [Fact(Skip = "Flaky in merge_group; see https://github.com/microsoft/agent-framework/issues/5845")]
    public async Task TestServerWithDevUI_ResolvesMixedAgentsAndWorkflows_AllRegistrationsAsync()
    {
        // Arrange
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        var mockChatClient = new Mock<IChatClient>();

        // Create AIAgents
        var agent1 = new ChatClientAgent(mockChatClient.Object, "Test", "mixed-agent-one");
        var agent2 = new ChatClientAgent(mockChatClient.Object, "Test", "mixed-agent-two");
        var agentDefault = new ChatClientAgent(mockChatClient.Object, "Test", "default-mixed-agent");

        // Create Workflows
        var workflow1 = new WorkflowBuilder("executor-1")
            .WithName("mixed-workflow-one")
            .BindExecutor(new NoOpExecutor("executor-1"))
            .Build();

        var workflow2 = new WorkflowBuilder("executor-2")
            .WithName("mixed-workflow-two")
            .BindExecutor(new NoOpExecutor("executor-2"))
            .Build();

        var workflowDefault = new WorkflowBuilder("executor-default")
            .WithName("default-mixed-workflow")
            .BindExecutor(new NoOpExecutor("executor-default"))
            .Build();

        // Register all
        builder.Services.AddKeyedSingleton<AIAgent>("agent-key-1", agent1);
        builder.Services.AddKeyedSingleton<AIAgent>("agent-key-2", agent2);
        builder.Services.AddSingleton<AIAgent>(agentDefault);
        builder.Services.AddKeyedSingleton("workflow-key-1", workflow1);
        builder.Services.AddKeyedSingleton("workflow-key-2", workflow2);
        builder.Services.AddSingleton(workflowDefault);
        builder.Services.AddDevUI(o => o.AllowRemoteAccess = true);

        using WebApplication app = builder.Build();
        app.MapDevUI();

        await app.StartAsync();

        // Act
        var client = app.GetTestClient();
        var response = await client.GetAsync(new Uri("/v1/entities", uriKind: UriKind.Relative));

        var discoveryResponse = await response.Content.ReadFromJsonAsync<DiscoveryResponse>();

        // Assert
        Assert.NotNull(discoveryResponse);
        Assert.Equal(6, discoveryResponse.Entities.Count);

        // Verify agents
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "mixed-agent-one" && e.Type == "agent");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "mixed-agent-two" && e.Type == "agent");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "default-mixed-agent" && e.Type == "agent");

        // Verify workflows
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "mixed-workflow-one" && e.Type == "workflow");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "mixed-workflow-two" && e.Type == "workflow");
        Assert.Contains(discoveryResponse.Entities, e => e.Name == "default-mixed-workflow" && e.Type == "workflow");
    }
}
