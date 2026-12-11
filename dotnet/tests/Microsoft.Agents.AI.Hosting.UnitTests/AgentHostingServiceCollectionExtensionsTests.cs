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

public class AgentHostingServiceCollectionExtensionsTests
{
    /// <summary>
    /// Verifies that providing a null builder to AddChatClientAgent throws an ArgumentNullException.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_NullBuilder_ThrowsArgumentNullException() => Assert.Throws<ArgumentNullException>(
        () => AgentHostingServiceCollectionExtensions.AddChatClientAgent(null!, "agent", "instructions"));

    /// <summary>
    /// Verifies that AddChatClientAgent without chat client key throws ArgumentNullException for null name.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_NullName_ThrowsArgumentNullException()
    {
        var services = new ServiceCollection();

        var exception = Assert.Throws<ArgumentNullException>(() => services.AddChatClientAgent(null!, "instructions"));
        Assert.Equal("name", exception.ParamName);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent without chat client key allows null instructions.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_NullInstructions_AllowsNull()
    {
        var services = new ServiceCollection();
        var result = services.AddChatClientAgent("agentName", instructions: null);
        Assert.NotNull(result);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent with chat client key throws ArgumentNullException for null name.
    /// </summary>
    [Fact]
    public void AddChatClientAgentWithKey_NullName_ThrowsArgumentNullException()
    {
        var services = new ServiceCollection();
        var exception = Assert.Throws<ArgumentNullException>(() => services.AddChatClientAgent(null!, "instructions", chatClientServiceKey: "key"));
        Assert.Equal("name", exception.ParamName);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent with chat client key allows null instructions.
    /// </summary>
    [Fact]
    public void AddChatClientAgentWithKey_NullInstructions_AllowsNull()
    {
        var services = new ServiceCollection();
        var result = services.AddChatClientAgent("agentName", instructions: null, chatClientServiceKey: "key");
        Assert.NotNull(result);
    }

    /// <summary>
    /// Verifies that AddAIAgent with factory delegate throws ArgumentNullException for null builder.
    /// </summary>
    [Fact]
    public void AddAIAgentWithFactory_NullBuilder_ThrowsArgumentNullException() =>
        Assert.Throws<ArgumentNullException>(() =>
            AgentHostingServiceCollectionExtensions.AddAIAgent(null!, "agentName", (sp, key) => new Mock<AIAgent>().Object));

    /// <summary>
    /// Verifies that AddAIAgent with factory delegate throws ArgumentNullException for null name.
    /// </summary>
    [Fact]
    public void AddAIAgentWithFactory_NullName_ThrowsArgumentNullException()
    {
        var services = new ServiceCollection();
        var exception = Assert.Throws<ArgumentNullException>(() => services.AddAIAgent(null!, (sp, key) => new Mock<AIAgent>().Object));
        Assert.Equal("name", exception.ParamName);
    }

    /// <summary>
    /// Verifies that AddAIAgent with factory delegate throws ArgumentNullException for null factory.
    /// </summary>
    [Fact]
    public void AddAIAgentWithFactory_NullFactory_ThrowsArgumentNullException()
    {
        var services = new ServiceCollection();
        var exception = Assert.Throws<ArgumentNullException>(() => services.AddAIAgent("agentName", null!));
        Assert.Equal("createAgentDelegate", exception.ParamName);
    }

    /// <summary>
    /// Verifies that AddAIAgent with factory delegate returns the same builder instance.
    /// </summary>
    [Fact]
    public void AddAIAgentWithFactory_ValidParameters_ReturnsBuilder()
    {
        var services = new ServiceCollection();
        var mockAgent = new Mock<AIAgent>();
        var result = services.AddAIAgent("agentName", (sp, key) => mockAgent.Object);
        Assert.NotNull(result);
    }

    /// <summary>
    /// Verifies that AddAIAgent registers the agent as a keyed singleton service by default.
    /// </summary>
    [Fact]
    public void AddAIAgent_RegistersKeyedSingleton()
    {
        var services = new ServiceCollection();
        var mockAgent = new Mock<AIAgent>();
        const string AgentName = "testAgent";

        services.AddAIAgent(AgentName, (sp, key) => mockAgent.Object);

        var descriptor = services.FirstOrDefault(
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
        var services = new ServiceCollection();

        services.AddChatClientAgent("agent1", "instructions1");
        services.AddChatClientAgent("agent2", "instructions2");
        services.AddChatClientAgent("agent3", "instructions3");

        var agentDescriptors = services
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
        var services = new ServiceCollection();
        Assert.Throws<ArgumentException>(() => services.AddChatClientAgent("", "instructions"));
    }

    /// <summary>
    /// Verifies that AddAIAgent throws ArgumentException for an empty name.
    /// </summary>
    [Fact]
    public void AddAIAgent_EmptyName_ThrowsArgumentException()
    {
        // Arrange
        var services = new ServiceCollection();

        // Act & Assert
        Assert.Throws<ArgumentException>(() => services.AddAIAgent("", (sp, name) => new Mock<AIAgent>().Object));
    }

    /// <summary>
    /// Verifies that AddChatClientAgent allows empty strings for instructions.
    /// </summary>
    [Fact]
    public void AddChatClientAgent_EmptyInstructions_Succeeds()
    {
        var services = new ServiceCollection();
        var result = services.AddChatClientAgent("agentName", "");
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
    /// Verifies that AddAIAgent registers with the specified scoped lifetime.
    /// </summary>
    [Fact]
    public void AddAIAgent_WithScopedLifetime_RegistersKeyedScoped()
    {
        // Arrange
        var services = new ServiceCollection();
        var mockAgent = new Mock<AIAgent>();
        const string AgentName = "scopedAgent";

        // Act
        services.AddAIAgent(AgentName, (sp, key) => mockAgent.Object, ServiceLifetime.Scoped);

        // Assert
        var descriptor = services.FirstOrDefault(
            d => (d.ServiceKey as string) == AgentName &&
                 d.ServiceType == typeof(AIAgent));

        Assert.NotNull(descriptor);
        Assert.Equal(ServiceLifetime.Scoped, descriptor.Lifetime);
    }

    /// <summary>
    /// Verifies that a host-registered agent is created once per scope with the correct registration key.
    /// </summary>
    [Fact]
    public void AddAIAgent_OnHostBuilder_ResolvesWithinEachScope()
    {
        // Arrange
        const string ScopedAgentName = "scoped-agent";
        var builder = Host.CreateApplicationBuilder();
        builder.Services.AddScoped(_ => new ScopeMarker());
        var createdFor = new List<ScopeMarker>();
        builder.AddAIAgent(ScopedAgentName, (services, key) =>
        {
            createdFor.Add(services.GetRequiredService<ScopeMarker>());
            return new ChatClientAgent(Mock.Of<IChatClient>(), name: key);
        }, ServiceLifetime.Scoped);
        using var host = builder.Build();
        using var firstScope = host.Services.CreateScope();
        using var secondScope = host.Services.CreateScope();

        // Act
        var first = firstScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(ScopedAgentName);
        var again = firstScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(ScopedAgentName);
        var second = secondScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(ScopedAgentName);

        // Assert
        Assert.Same(first, again);
        Assert.NotSame(first, second);
        Assert.Equal(ScopedAgentName, first.Name);
        Assert.Equal(ScopedAgentName, second.Name);
        Assert.Collection(createdFor,
            marker => Assert.Same(firstScope.ServiceProvider.GetRequiredService<ScopeMarker>(), marker),
            marker => Assert.Same(secondScope.ServiceProvider.GetRequiredService<ScopeMarker>(), marker));
    }

    /// <summary>
    /// Verifies that AddAIAgent registers with the specified transient lifetime.
    /// </summary>
    [Fact]
    public void AddAIAgent_WithTransientLifetime_RegistersKeyedTransient()
    {
        // Arrange
        var services = new ServiceCollection();
        var mockAgent = new Mock<AIAgent>();
        const string AgentName = "transientAgent";

        // Act
        services.AddAIAgent(AgentName, (sp, key) => mockAgent.Object, ServiceLifetime.Transient);

        // Assert
        var descriptor = services.FirstOrDefault(
            d => (d.ServiceKey as string) == AgentName &&
                 d.ServiceType == typeof(AIAgent));

        Assert.NotNull(descriptor);
        Assert.Equal(ServiceLifetime.Transient, descriptor.Lifetime);
    }

    /// <summary>
    /// Verifies that the builder exposes the agent name and the service collection.
    /// </summary>
    [Fact]
    public void AddAIAgent_ReturnsBuilderWithNameAndServices()
    {
        // Arrange
        var services = new ServiceCollection();
        var mockAgent = new Mock<AIAgent>();

        // Act
        var result = services.AddAIAgent("agentName", (sp, key) => mockAgent.Object);

        // Assert
        Assert.Equal("agentName", result.Name);
        Assert.Same(services, result.Services);
    }

    /// <summary>
    /// Verifies that AddChatClientAgent with instructions overload respects the lifetime parameter.
    /// </summary>
    [Theory]
    [InlineData(ServiceLifetime.Singleton)]
    [InlineData(ServiceLifetime.Scoped)]
    [InlineData(ServiceLifetime.Transient)]
    public void AddChatClientAgent_InstructionsOverload_RespectsLifetime(ServiceLifetime lifetime)
    {
        // Arrange
        var services = new ServiceCollection();

        // Act
        services.AddChatClientAgent("agent", "instructions", lifetime: lifetime);

        // Assert
        var descriptor = services.FirstOrDefault(
            d => (d.ServiceKey as string) == "agent" &&
                 d.ServiceType == typeof(AIAgent));

        Assert.NotNull(descriptor);
        Assert.Equal(lifetime, descriptor.Lifetime);
    }

    /// <summary>
    /// Verifies end-to-end that a tool invoked by an agent registered via <c>AddChatClientAgent</c> receives the
    /// application's <see cref="IServiceProvider"/> in its <see cref="AIFunctionArguments.Services"/>, and can
    /// therefore resolve its dependencies at invocation time.
    /// Regression test for https://github.com/microsoft/agent-framework/issues/4453.
    /// </summary>
    [Theory]
    [InlineData(AddChatClientAgentOverload.Instructions)]
    [InlineData(AddChatClientAgentOverload.Options)]
    [InlineData(AddChatClientAgentOverload.ChatClientServiceKey)]
    [InlineData(AddChatClientAgentOverload.OptionsAndChatClientServiceKey)]
    public async Task AddChatClientAgent_ToolInvocationCanResolveServicesFromDIAsync(AddChatClientAgentOverload overload)
    {
        // Arrange
        var tool = new ServiceCapturingAIFunction();
        var services = new ServiceCollection();
        services.AddSingleton<IMarkerService, MarkerService>();
        RegisterAgent(services, overload, tool);

        using var serviceProvider = services.BuildServiceProvider();
        var agent = serviceProvider.GetRequiredKeyedService<AIAgent>(AgentName);

        // Act
        var response = await agent.RunAsync("call the tool");

        // Assert
        Assert.Equal("done", response.Text);
        Assert.True(tool.WasInvoked);
        Assert.NotNull(tool.ResolvedMarkerService);
    }

    private const string AgentName = "test-agent";
    private const string ChatClientServiceKey = "test-chat-client";

    /// <summary>
    /// Identifies which <c>AddChatClientAgent</c> overload a test exercises.
    /// </summary>
    public enum AddChatClientAgentOverload
    {
        /// <summary>The overload taking individual settings, using the default chat client.</summary>
        Instructions,

        /// <summary>The overload taking options, using the default chat client.</summary>
        Options,

        /// <summary>The overload taking individual settings and a chat client service key.</summary>
        ChatClientServiceKey,

        /// <summary>The overload taking options and a chat client service key.</summary>
        OptionsAndChatClientServiceKey,
    }

    private sealed class ScopeMarker;

    private static IAgentHostBuilder RegisterAgent(IServiceCollection services, AddChatClientAgentOverload overload, AITool tool)
    {
        const string Instructions = "Test instructions";
        var options = new ChatClientAgentOptions { ChatOptions = new ChatOptions { Instructions = Instructions, Tools = [tool] } };
        switch (overload)
        {
            case AddChatClientAgentOverload.Instructions:
                services.AddSingleton<IChatClient>(new ToolCallingChatClient());
                return services.AddChatClientAgent(AgentName, Instructions, tools: [tool]);

            case AddChatClientAgentOverload.Options:
                services.AddSingleton<IChatClient>(new ToolCallingChatClient());
                return services.AddChatClientAgent(AgentName, options);

            case AddChatClientAgentOverload.ChatClientServiceKey:
                services.AddKeyedSingleton<IChatClient>(ChatClientServiceKey, new ToolCallingChatClient());
                return services.AddChatClientAgent(AgentName, Instructions, tools: [tool], chatClientServiceKey: ChatClientServiceKey);

            case AddChatClientAgentOverload.OptionsAndChatClientServiceKey:
                services.AddKeyedSingleton<IChatClient>(ChatClientServiceKey, new ToolCallingChatClient());
                return services.AddChatClientAgent(AgentName, options, chatClientServiceKey: ChatClientServiceKey);

            default:
                throw new ArgumentOutOfRangeException(nameof(overload));
        }
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData(AgentName)]
    public void AddChatClientAgent_WithOptions_UsesRegistrationNameWithoutChangingOptions(string? optionsName)
    {
        // Arrange
        var services = new ServiceCollection().AddSingleton(Mock.Of<IChatClient>());
        var options = new ChatClientAgentOptions { Name = optionsName };

        // Act
        services.AddChatClientAgent(AgentName, options);
        using var serviceProvider = services.BuildServiceProvider();
        var agent = serviceProvider.GetRequiredKeyedService<AIAgent>(AgentName);

        // Assert
        Assert.Equal(AgentName, agent.Name);
        Assert.Equal(optionsName, options.Name);
    }

    [Fact]
    public void AddChatClientAgent_WithConflictingOptionsName_ThrowsAtRegistration()
    {
        // Arrange
        var services = new ServiceCollection();
        var options = new ChatClientAgentOptions { Name = "TEST-AGENT" };

        // Act & Assert
        Assert.Throws<ArgumentException>("options", () => services.AddChatClientAgent(AgentName, options));
    }

    /// <summary>
    /// Marker service used to verify that the application's service provider is reachable from tool invocations.
    /// </summary>
    private interface IMarkerService;

    [System.Diagnostics.CodeAnalysis.SuppressMessage("Performance", "CA1812:Avoid uninstantiated internal classes", Justification = "Instantiated via dependency injection.")]
    private sealed class MarkerService : IMarkerService;

    /// <summary>
    /// An <see cref="AIFunction"/> that records whether it could resolve <see cref="IMarkerService"/> from the
    /// <see cref="AIFunctionArguments.Services"/> supplied at invocation time.
    /// </summary>
    private sealed class ServiceCapturingAIFunction : AIFunction
    {
        public bool WasInvoked { get; private set; }

        public IMarkerService? ResolvedMarkerService { get; private set; }

        public override string Name => "TestTool";

        public override string Description => "A test tool.";

        protected override ValueTask<object?> InvokeCoreAsync(AIFunctionArguments arguments, CancellationToken cancellationToken)
        {
            this.WasInvoked = true;
            this.ResolvedMarkerService = arguments.Services?.GetService<IMarkerService>();
            return new ValueTask<object?>("tool result");
        }
    }

    /// <summary>
    /// A chat client that requests the test tool on the first call and returns a final answer afterwards.
    /// </summary>
    private sealed class ToolCallingChatClient : IChatClient
    {
        private int _callCount;

        public Task<ChatResponse> GetResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default)
        {
            var content = Interlocked.Increment(ref this._callCount) == 1
                ? new FunctionCallContent(callId: "call-1", name: "TestTool", arguments: null)
                : (AIContent)new TextContent("done");

            return Task.FromResult(new ChatResponse(new ChatMessage(ChatRole.Assistant, [content])));
        }

        public IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default)
            => throw new NotImplementedException();

        public object? GetService(Type serviceType, object? serviceKey = null) => null;

        public void Dispose()
        {
        }
    }
}
