// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Moq;

namespace Microsoft.Agents.AI.Hosting.UnitTests;

public class HostApplicationBuilderAgentExtensionsTests
{
    /// <summary>
    /// Verifies that providing a null builder to AddChatClientAgent throws an ArgumentNullException.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_NullBuilder_ThrowsArgumentNullException() =>
        // Act & Assert
        Assert.Throws<ArgumentNullException>(
            () => HostApplicationBuilderAgentExtensions.AddChatClientAgent(null!, "agent", "instructions"));

    /// <summary>
    /// Verifies that AddChatClientAgent without chat client key throws ArgumentNullException for null name.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_NullName_ThrowsArgumentNullException()
    {
        // Arrange
        var builder = new HostApplicationBuilder();

        // Act & Assert
        var exception = Assert.Throws<ArgumentNullException>(() =>
            builder.AddChatClientAgent(null!, "instructions"));
        Assert.Equal("name", exception.ParamName);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent without chat client key allows null instructions.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_NullInstructions_AllowsNull()
    {
        var builder = new HostApplicationBuilder();
        var result = builder.AddChatClientAgent("agentName", instructions: null);
        Assert.NotNull(result);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent with chat client key throws ArgumentNullException for null name.
    /// </summary>
    [Fact]
    public void AddChatClientAgentWithKey_NullName_ThrowsArgumentNullException()
    {
        // Arrange
        var builder = new HostApplicationBuilder();

        // Act & Assert
        var exception = Assert.Throws<ArgumentNullException>(() =>
            builder.AddChatClientAgent(null!, "instructions", chatClientServiceKey: "key"));
        Assert.Equal("name", exception.ParamName);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent with chat client key allows null instructions.
    /// </summary>
    [Fact]
    public void AddChatClientAgentWithKey_NullInstructions_AllowsNull()
    {
        var builder = new HostApplicationBuilder();
        var result = builder.AddChatClientAgent("agentName", instructions: null, chatClientServiceKey: "key");
        Assert.NotNull(result);
    }

    /// <summary>
    /// Verifies that AddAIAgent with factory delegate throws ArgumentNullException for null builder.
    /// </summary>
    [Fact]
    public void AddAIAgentWithFactory_NullBuilder_ThrowsArgumentNullException() =>
        // Act & Assert
        Assert.Throws<ArgumentNullException>(() =>
            HostApplicationBuilderAgentExtensions.AddAIAgent(
                null!,
                "agentName",
                (sp, key) => new Mock<AIAgent>().Object));

    /// <summary>
    /// Verifies that AddAIAgent with factory delegate throws ArgumentNullException for null name.
    /// </summary>
    [Fact]
    public void AddAIAgentWithFactory_NullName_ThrowsArgumentNullException()
    {
        // Arrange
        var builder = new HostApplicationBuilder();

        // Act & Assert
        var exception = Assert.Throws<ArgumentNullException>(() =>
            builder.AddAIAgent(null!, (sp, key) => new Mock<AIAgent>().Object));
        Assert.Equal("name", exception.ParamName);
    }

    /// <summary>
    /// Verifies that AddAIAgent with factory delegate throws ArgumentNullException for null factory.
    /// </summary>
    [Fact]
    public void AddAIAgentWithFactory_NullFactory_ThrowsArgumentNullException()
    {
        // Arrange
        var builder = new HostApplicationBuilder();

        // Act & Assert
        var exception = Assert.Throws<ArgumentNullException>(() =>
            builder.AddAIAgent("agentName", null!));
        Assert.Equal("createAgentDelegate", exception.ParamName);
    }

    /// <summary>
    /// Verifies that AddAIAgent with factory delegate returns the same builder instance.
    /// </summary>
    [Fact]
    public void AddAIAgentWithFactory_ValidParameters_ReturnsBuilder()
    {
        var builder = new HostApplicationBuilder();
        var mockAgent = new Mock<AIAgent>();
        var result = builder.AddAIAgent("agentName", (sp, key) => mockAgent.Object);

        Assert.NotNull(result);
    }

    /// <summary>
    /// Verifies that AddAIAgent registers the agent as a keyed singleton service by default.
    /// </summary>
    [Fact]
    public void AddAIAgent_RegistersKeyedSingleton()
    {
        // Arrange
        var builder = new HostApplicationBuilder();
        var mockAgent = new Mock<AIAgent>();
        const string AgentName = "testAgent";

        // Act
        builder.AddAIAgent(AgentName, (sp, key) => mockAgent.Object);

        // Assert
        var descriptor = builder.Services.FirstOrDefault(
            d => (d.ServiceKey as string) == AgentName &&
                 d.ServiceType == typeof(AIAgent));

        Assert.NotNull(descriptor);
        Assert.Equal(ServiceLifetime.Singleton, descriptor.Lifetime);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent can be called multiple times with different agent names.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_MultipleCalls_RegistersMultipleAgents()
    {
        // Arrange
        var builder = new HostApplicationBuilder();

        // Act
        builder.AddChatClientAgent("agent1", "instructions1");
        builder.AddChatClientAgent("agent2", "instructions2");
        builder.AddChatClientAgent("agent3", "instructions3");

        // Assert
        var agentDescriptors = builder.Services
            .Where(d => d.ServiceType == typeof(AIAgent) && d.ServiceKey is string)
            .ToList();

        Assert.Equal(3, agentDescriptors.Count);
        Assert.Contains(agentDescriptors, d => (string)d.ServiceKey! == "agent1");
        Assert.Contains(agentDescriptors, d => (string)d.ServiceKey! == "agent2");
        Assert.Contains(agentDescriptors, d => (string)d.ServiceKey! == "agent3");
    }

    /// <summary>
    /// Verifies that AddChatClientAgent handles empty strings for name.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_EmptyName_ThrowsArgumentException()
    {
        // Arrange
        var builder = new HostApplicationBuilder();

        // Act & Assert
        Assert.Throws<ArgumentException>(() =>
            builder.AddChatClientAgent("", "instructions"));
    }

    /// <summary>
    /// Verifies that AddChatClientAgent allows empty strings for instructions.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_EmptyInstructions_Succeeds()
    {
        var builder = new HostApplicationBuilder();
        var result = builder.AddChatClientAgent("agentName", "");
        Assert.NotNull(result);
    }
    /// <summary>
    /// Verifies that AddChatClientAgent without chat client key calls the overload with null key.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_WithoutKey_CallsOverloadWithNullKey()
    {
        var builder = new HostApplicationBuilder();
        var result = builder.AddChatClientAgent("agentName", "instructions");

        // The agent should be registered (proving the method chain worked)
        var descriptor = builder.Services.FirstOrDefault(
            d => d.ServiceKey is "agentName" &&
                 d.ServiceType == typeof(AIAgent));
        Assert.NotNull(descriptor);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent with special characters in name works correctly for valid names.
    /// </summary>
    [Theory]
    [InlineData("agent_name")] // underscore is allowed
    [InlineData("Agent123")] // alphanumeric is allowed
    [InlineData("_agent")] // can start with underscore
    [InlineData("agent-name")] // dash is allowed
    [InlineData("agent.name")] // period is allowed
    [InlineData("agent:type")] // colon is allowed
    [InlineData("my.agent_1:type-name")] // complex valid name
    public void AddChatClientAgent_ValidSpecialCharactersInName_Succeeds(string name)
    {
        var builder = new HostApplicationBuilder();
        var result = builder.AddChatClientAgent(name, "instructions");

        var descriptor = builder.Services.FirstOrDefault(
            d => (d.ServiceKey as string) == name &&
                 d.ServiceType == typeof(AIAgent));
        Assert.NotNull(descriptor);
    }

    /// <summary>
    /// Verifies that AddAIAgent registers with the specified scoped lifetime via the host builder.
    /// </summary>
    [Fact]
    public void AddAIAgent_WithScopedLifetime_RegistersKeyedScoped()
    {
        // Arrange
        var builder = new HostApplicationBuilder();
        var mockAgent = new Mock<AIAgent>();
        const string AgentName = "scopedAgent";

        // Act
        builder.AddAIAgent(AgentName, (sp, key) => mockAgent.Object, ServiceLifetime.Scoped);

        // Assert
        var descriptor = builder.Services.FirstOrDefault(
            d => (d.ServiceKey as string) == AgentName &&
                 d.ServiceType == typeof(AIAgent));

        Assert.NotNull(descriptor);
        Assert.Equal(ServiceLifetime.Scoped, descriptor.Lifetime);
    }

    /// <summary>
    /// Verifies that AddAIAgent registers with the specified transient lifetime via the host builder.
    /// </summary>
    [Fact]
    public void AddAIAgent_WithTransientLifetime_RegistersKeyedTransient()
    {
        // Arrange
        var builder = new HostApplicationBuilder();
        var mockAgent = new Mock<AIAgent>();
        const string AgentName = "transientAgent";

        // Act
        builder.AddAIAgent(AgentName, (sp, key) => mockAgent.Object, ServiceLifetime.Transient);

        // Assert
        var descriptor = builder.Services.FirstOrDefault(
            d => (d.ServiceKey as string) == AgentName &&
                 d.ServiceType == typeof(AIAgent));

        Assert.NotNull(descriptor);
        Assert.Equal(ServiceLifetime.Transient, descriptor.Lifetime);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent with instructions overload respects the lifetime parameter via the host builder.
    /// </summary>
    [Theory]
    [InlineData(ServiceLifetime.Singleton)]
    [InlineData(ServiceLifetime.Scoped)]
    [InlineData(ServiceLifetime.Transient)]
    public void AddChatClientAgent_InstructionsOverload_RespectsLifetime(ServiceLifetime lifetime)
    {
        // Arrange
        var builder = new HostApplicationBuilder();

        // Act
        builder.AddChatClientAgent("agent", "instructions", lifetime: lifetime);

        // Assert
        var descriptor = builder.Services.FirstOrDefault(
            d => (d.ServiceKey as string) == "agent" &&
                 d.ServiceType == typeof(AIAgent));

        Assert.NotNull(descriptor);
        Assert.Equal(lifetime, descriptor.Lifetime);
    }

    /// <summary>
    /// Verifies that both registration overloads use the keyed client rather than the default for a scoped agent.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task AddChatClientAgent_WithKeyedClient_ResolvesScopedAgentAsync(bool useOptions)
    {
        // Arrange
        const string AgentName = "assistant";
        const string ClientKey = "assistant-client";
        const string Instructions = "Answer concisely.";
        const string Description = "A scoped assistant.";
        const string Reply = "Configured client response";
        var client = new Mock<IChatClient>();
        client.Setup(c => c.GetResponseAsync(It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions?>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse(new ChatMessage(ChatRole.Assistant, Reply)));
        var builder = Host.CreateEmptyApplicationBuilder(settings: null);
        builder.Services.AddSingleton(Mock.Of<IChatClient>());
        builder.Services.AddKeyedSingleton(ClientKey, client.Object);
        if (useOptions)
        {
            builder.AddChatClientAgent(AgentName, new ChatClientAgentOptions
            {
                Description = Description,
                ChatOptions = new ChatOptions { Instructions = Instructions },
            }, chatClientServiceKey: ClientKey, lifetime: ServiceLifetime.Scoped);
        }
        else
        {
            builder.AddChatClientAgent(AgentName, Instructions, Description, chatClientServiceKey: ClientKey, lifetime: ServiceLifetime.Scoped);
        }

        using IHost host = builder.Build();
        using IServiceScope firstScope = host.Services.CreateScope();
        using IServiceScope secondScope = host.Services.CreateScope();

        // Act
        var agent = firstScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(AgentName);
        AgentResponse response = await agent.RunAsync("Hello");

        // Assert
        Assert.Equal(Reply, response.Text);
        Assert.Equal(AgentName, agent.Name);
        Assert.Equal(Description, agent.Description);
        Assert.Same(agent, firstScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(AgentName));
        Assert.NotSame(agent, secondScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(AgentName));
    }
}
