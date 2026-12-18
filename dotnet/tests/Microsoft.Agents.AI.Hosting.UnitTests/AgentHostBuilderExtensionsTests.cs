// Copyright (c) Microsoft. All rights reserved.

using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.DependencyInjection;
using Moq;

namespace Microsoft.Agents.AI.Hosting.UnitTests;

/// <summary>
/// Unit tests for session store extensions on <see cref="IAgentHostBuilder"/>.
/// </summary>
public sealed class AgentHostBuilderExtensionsTests
{
    /// <summary>
    /// Verifies that the WithSessionStore factory method defaults to Singleton regardless of agent lifetime.
    /// </summary>
    [Theory]
    [InlineData(ServiceLifetime.Singleton)]
    [InlineData(ServiceLifetime.Scoped)]
    [InlineData(ServiceLifetime.Transient)]
    public void WithSessionStoreFactory_DefaultsToSingleton(ServiceLifetime agentLifetime)
    {
        // Arrange
        var services = new ServiceCollection();
        var builder = services.AddAIAgent("test-agent", (sp, key) => new Mock<AIAgent>().Object, agentLifetime);

        // Act
        builder.WithSessionStore((sp, name) => new InMemoryAgentSessionStore());

        // Assert
        var storeDescriptor = services.FirstOrDefault(
            d => (d.ServiceKey as string) == "test-agent" &&
                 d.ServiceType == typeof(AgentSessionStore));

        Assert.NotNull(storeDescriptor);
        Assert.Equal(ServiceLifetime.Singleton, storeDescriptor.Lifetime);
    }

    /// <summary>
    /// Verifies that the WithSessionStore factory method accepts an explicit lifetime override.
    /// </summary>
    [Theory]
    [InlineData(ServiceLifetime.Scoped)]
    [InlineData(ServiceLifetime.Transient)]
    public void WithSessionStoreFactory_ExplicitLifetimeOverridesDefault(ServiceLifetime storeLifetime)
    {
        // Arrange
        var services = new ServiceCollection();
        var builder = services.AddAIAgent("test-agent", (sp, key) => new Mock<AIAgent>().Object, ServiceLifetime.Transient);

        // Act
        builder.WithSessionStore((sp, name) => new InMemoryAgentSessionStore(), lifetime: storeLifetime);

        // Assert
        var storeDescriptor = services.FirstOrDefault(
            d => (d.ServiceKey as string) == "test-agent" &&
                 d.ServiceType == typeof(AgentSessionStore));

        Assert.NotNull(storeDescriptor);
        Assert.Equal(storeLifetime, storeDescriptor.Lifetime);
    }

    [Theory]
    [InlineData(ServiceLifetime.Singleton)]
    [InlineData(ServiceLifetime.Scoped)]
    [InlineData(ServiceLifetime.Transient)]
    public void WithInMemorySessionStore_UsesConfiguredLifetime(ServiceLifetime lifetime)
    {
        // Arrange
        const string AgentName = "test-agent";
        var services = new ServiceCollection();
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore(options => options.AllowMissingIsolationKey = true, lifetime);
        using var provider = services.BuildServiceProvider(validateScopes: true);
        using var firstScope = provider.CreateScope();
        using var secondScope = provider.CreateScope();

        // Act
        var firstStore = firstScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var sameScopeStore = firstScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var otherScopeStore = secondScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var isolationOptions = firstScope.ServiceProvider.GetRequiredKeyedService<AgentSessionIsolationOptions>(AgentName);

        // Assert
        Assert.IsType<InMemoryAgentSessionStore>(firstStore);
        Assert.Equal(lifetime != ServiceLifetime.Transient, ReferenceEquals(firstStore, sameScopeStore));
        Assert.Equal(lifetime == ServiceLifetime.Singleton, ReferenceEquals(firstStore, otherScopeStore));
        Assert.True(isolationOptions.AllowMissingIsolationKey);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task WithSessionStore_RegistersConfiguredStoreAndIsolationAsync(bool useFactory)
    {
        // Arrange
        var services = new ServiceCollection();
        var agent = new Mock<AIAgent>().Object;
        var builder = services.AddAIAgent("test-agent", (sp, name) => agent);
        var provider = new Mock<IsolationKeyProvider>();
        provider.Setup(p => p.GetIsolationKeyAsync(It.IsAny<IsolationKeyContext>(), It.IsAny<CancellationToken>())).ReturnsAsync("tenant-1");
        var innerStore = new Mock<AgentSessionStore>();
        var session = new TestAgentSession();
        innerStore.Setup(s => s.GetSessionAsync(agent, It.IsAny<AgentSessionStoreKey>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(session);
        services.AddSingleton(provider.Object);
        var decoratedStore = new TestDelegatingAgentSessionStore(new TestDelegatingAgentSessionStore(innerStore.Object));
        if (useFactory)
        {
            builder.WithSessionStore((sp, name) => decoratedStore);
        }
        else
        {
            builder.WithSessionStore(decoratedStore);
        }

        using var servicesProvider = services.BuildServiceProvider();

        // Act
        var resolvedStore = servicesProvider.GetRequiredKeyedService<AgentSessionStore>("test-agent");
        var key = new AgentSessionStoreKey("session-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "test-agent");
        var runStore = await IsolationKeyScopedAgentSessionStoreFactory.Create(servicesProvider, "test-agent").CreateStoreAsync(resolvedStore);
        var result = await runStore.GetSessionAsync(agent, key);

        // Assert
        Assert.Same(decoratedStore, resolvedStore);
        Assert.Same(session, result);
        innerStore.Verify(s => s.GetSessionAsync(
            agent,
            new AgentSessionStoreKey("session-1")
                .WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "test-agent")
                .WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "tenant-1"),
            It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that in-memory session state is available across scopes for the configured caller.
    /// </summary>
    [Fact]
    public async Task WithInMemorySessionStore_RestoresSessionAcrossScopesAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        const string ConversationId = "conversation";
        var services = new ServiceCollection();
        var isolationKeyProvider = new Mock<IsolationKeyProvider>();
        isolationKeyProvider.Setup(p => p.GetIsolationKeyAsync(It.IsAny<IsolationKeyContext>(), It.IsAny<CancellationToken>())).ReturnsAsync("local-caller");
        services.AddSingleton(isolationKeyProvider.Object);
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name), ServiceLifetime.Scoped)
            .WithInMemorySessionStore();
        using var provider = services.BuildServiceProvider();
        var key = new AgentSessionStoreKey(ConversationId).WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        using (IServiceScope scope = provider.CreateScope())
        {
            var agent = scope.ServiceProvider.GetRequiredKeyedService<AIAgent>(AgentName);
            var store = scope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
            var runStore = await IsolationKeyScopedAgentSessionStoreFactory.Create(scope.ServiceProvider, AgentName).CreateStoreAsync(store);
            AgentSession session = await agent.CreateSessionAsync();
            session.StateBag.SetValue("marker", "persisted");
            await runStore.SaveSessionAsync(agent, key, session);
        }

        // Act
        using IServiceScope nextScope = provider.CreateScope();
        var nextAgent = nextScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(AgentName);
        var nextStore = nextScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var nextRunStore = await IsolationKeyScopedAgentSessionStoreFactory.Create(nextScope.ServiceProvider, AgentName).CreateStoreAsync(nextStore);
        AgentSession? restored = await nextRunStore.GetSessionAsync(nextAgent, key);

        // Assert
        Assert.NotNull(restored);
        Assert.Equal("persisted", restored.StateBag.GetValue<string>("marker"));
    }

    private sealed class TestDelegatingAgentSessionStore(AgentSessionStore innerStore) : DelegatingAgentSessionStore(innerStore);

    private sealed class TestAgentSession : AgentSession;
}
