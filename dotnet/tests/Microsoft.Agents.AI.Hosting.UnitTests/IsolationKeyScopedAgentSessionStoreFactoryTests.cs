// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.DependencyInjection;

namespace Microsoft.Agents.AI.Hosting.UnitTests;

public class IsolationKeyScopedAgentSessionStoreFactoryTests
{
    private static readonly AgentSessionStoreKey s_key =
        new AgentSessionStoreKey("session-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "agent");

    [Fact]
    public async Task CreateStoreAsync_AsksProviderOnceForAllStoreCallsAsync()
    {
        // Arrange
        var keyProvider = new TestAgentIsolationKeyProvider("alice");
        using ServiceProvider services = CreateServices(keyProvider);
        var inner = new InMemoryAgentSessionStore();
        var agent = new TestEchoAgent(name: "agent");
        var factory = IsolationKeyScopedAgentSessionStoreFactory.Create(services, agentName: null);

        // Act
        AgentSessionStore store = await factory.CreateStoreAsync(inner);
        AgentSession session = await store.GetOrCreateSessionAsync(agent, s_key);
        await store.SaveSessionAsync(agent, s_key, session);
        AgentSession? restored = await store.GetSessionAsync(agent, s_key);
        AgentSession? storedUnderAlice = await inner.GetSessionAsync(agent, s_key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "alice"));
        await store.DeleteSessionAsync(agent, s_key);
        AgentSession? afterDelete = await inner.GetSessionAsync(agent, s_key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "alice"));

        // Assert
        Assert.Equal(1, keyProvider.CallCount);
        Assert.NotNull(restored);
        Assert.NotNull(storedUnderAlice);
        Assert.Null(afterDelete);
    }

    [Fact]
    public async Task CreateStore_WithKey_DoesNotAskProviderAsync()
    {
        // Arrange
        var keyProvider = new TestAgentIsolationKeyProvider("alice");
        using ServiceProvider services = CreateServices(keyProvider);
        var inner = new InMemoryAgentSessionStore();
        var agent = new TestEchoAgent(name: "agent");
        var factory = IsolationKeyScopedAgentSessionStoreFactory.Create(services, agentName: null);

        // Act
        AgentSessionStore store = factory.CreateStore(inner, "captured");
        await store.SaveSessionAsync(agent, s_key, await agent.CreateSessionAsync());

        // Assert
        Assert.Equal(0, keyProvider.CallCount);
        Assert.NotNull(await inner.GetSessionAsync(agent, s_key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "captured")));
    }

    [Fact]
    public async Task CreateStoreAsync_ReplacesIsolationKeySuppliedByCallerAsync()
    {
        // Arrange
        using ServiceProvider services = CreateServices(new TestAgentIsolationKeyProvider("alice"));
        var inner = new InMemoryAgentSessionStore();
        var agent = new TestEchoAgent(name: "agent");
        AgentSessionStore store = await IsolationKeyScopedAgentSessionStoreFactory.Create(services, agentName: null).CreateStoreAsync(inner);

        // Act
        await store.SaveSessionAsync(
            agent,
            s_key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "bob"),
            await agent.CreateSessionAsync());

        // Assert
        Assert.Null(await inner.GetSessionAsync(agent, s_key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "bob")));
        Assert.NotNull(await inner.GetSessionAsync(agent, s_key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "alice")));
    }

    [Fact]
    public async Task CreateStoreAsync_ProviderReturnsNoKey_ThrowsAsync()
    {
        // Arrange
        using ServiceProvider services = CreateServices(new TestAgentIsolationKeyProvider(key: null));
        var factory = IsolationKeyScopedAgentSessionStoreFactory.Create(services, agentName: null);

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() => factory.CreateStoreAsync(new InMemoryAgentSessionStore()).AsTask());
    }

    [Fact]
    public async Task CreateStoreAsync_NoProviderAndNoRegisteredStore_ReturnsInnerStoreAsync()
    {
        // Arrange
        using ServiceProvider services = new ServiceCollection().BuildServiceProvider();
        var inner = new InMemoryAgentSessionStore();

        // Act
        AgentSessionStore store = await IsolationKeyScopedAgentSessionStoreFactory.Create(services, "agent").CreateStoreAsync(inner);

        // Assert
        Assert.Same(inner, store);
    }

    [Fact]
    public void CreateStore_StoreRegisteredWithIsolation_RequiresKeyWithoutProvider()
    {
        // Arrange
        var serviceCollection = new ServiceCollection();
        serviceCollection.AddAIAgent("agent", (_, _) => new TestEchoAgent(name: "agent")).WithInMemorySessionStore();
        using ServiceProvider services = serviceCollection.BuildServiceProvider();
        var factory = IsolationKeyScopedAgentSessionStoreFactory.Create(services, "agent");

        // Act & Assert
        Assert.Throws<InvalidOperationException>(() => factory.CreateStore(new InMemoryAgentSessionStore(), isolationKey: null));
    }

    [Fact]
    public async Task CreateStoreAsync_DisableIsolationKeyProvider_ReturnsInnerStoreWithoutAskingProviderAsync()
    {
        // Arrange
        var keyProvider = new TestAgentIsolationKeyProvider("alice");
        var serviceCollection = new ServiceCollection();
        serviceCollection.AddSingleton<IsolationKeyProvider>(keyProvider);
        serviceCollection.AddAIAgent("agent", (_, _) => new TestEchoAgent(name: "agent"))
            .WithInMemorySessionStore(configureIsolation: o => o.DisableIsolationKeyProvider = true);
        using ServiceProvider services = serviceCollection.BuildServiceProvider();
        var inner = new InMemoryAgentSessionStore();

        // Act
        AgentSessionStore store = await IsolationKeyScopedAgentSessionStoreFactory.Create(services, "agent").CreateStoreAsync(inner);

        // Assert
        Assert.Same(inner, store);
        Assert.Equal(0, keyProvider.CallCount);
    }

    [Fact]
    public void CreateStore_StoresWithDifferentIsolationSettings_ApplyEachAgentsSettings()
    {
        // Arrange
        var serviceCollection = new ServiceCollection();
        serviceCollection.AddAIAgent("lenient", (_, _) => new TestEchoAgent(name: "lenient")).WithInMemorySessionStore(o => o.AllowMissingIsolationKey = true);
        serviceCollection.AddAIAgent("strict", (_, _) => new TestEchoAgent(name: "strict")).WithInMemorySessionStore();
        using ServiceProvider services = serviceCollection.BuildServiceProvider();
        var inner = new InMemoryAgentSessionStore();

        // Act
        AgentSessionStore lenientStore = IsolationKeyScopedAgentSessionStoreFactory.Create(services, "lenient").CreateStore(inner, isolationKey: null);

        // Assert
        Assert.Same(inner, lenientStore);
        Assert.Throws<InvalidOperationException>(() =>
            IsolationKeyScopedAgentSessionStoreFactory.Create(services, "strict").CreateStore(inner, isolationKey: null));
    }

    [Fact]
    public async Task CreateStore_AndScopedStore_ValidateArgumentsAsync()
    {
        // Arrange
        using ServiceProvider services = new ServiceCollection().BuildServiceProvider();
        var factory = IsolationKeyScopedAgentSessionStoreFactory.Create(services, agentName: null);
        var inner = new InMemoryAgentSessionStore();
        var agent = new TestEchoAgent(name: "agent");
        var scopedStore = new IsolationKeyScopedAgentSessionStore(inner, "alice");

        // Act & Assert
        Assert.Throws<ArgumentNullException>(() => IsolationKeyScopedAgentSessionStoreFactory.Create(services: null!, agentName: null));
        Assert.Throws<ArgumentNullException>(() => factory.CreateStore(store: null!, isolationKey: "alice"));
        await Assert.ThrowsAsync<ArgumentNullException>(() => factory.CreateStoreAsync(store: null!).AsTask());
        Assert.Throws<ArgumentException>(() => new IsolationKeyScopedAgentSessionStore(inner, "   "));
        await Assert.ThrowsAsync<ArgumentNullException>(() => scopedStore.GetSessionAsync(agent, key: null!).AsTask());
    }

    [Fact]
    public void CreateStore_StrictAmbientStoreWithoutAgentOptions_FailsClosed()
    {
        // Arrange
        var serviceCollection = new ServiceCollection();
        serviceCollection.AddAIAgent("strict", (_, _) => new TestEchoAgent(name: "strict")).WithInMemorySessionStore();
        using ServiceProvider services = serviceCollection.BuildServiceProvider();
        AgentSessionStore strictStore = services.GetRequiredKeyedService<AgentSessionStore>("strict");

        // Act & Assert - unwrapping a strict ambient store under an agent without its own options must still require a key.
        var unnamedFactory = IsolationKeyScopedAgentSessionStoreFactory.Create(services, agentName: null);
        var aliasFactory = IsolationKeyScopedAgentSessionStoreFactory.Create(services, "alias-without-options");

        Assert.Throws<InvalidOperationException>(() => unnamedFactory.CreateStore(strictStore, isolationKey: null));
        Assert.Throws<InvalidOperationException>(() => aliasFactory.CreateStore(strictStore, isolationKey: null));
    }

    private static ServiceProvider CreateServices(IsolationKeyProvider keyProvider)
        => new ServiceCollection()
            .AddSingleton(keyProvider)
            .BuildServiceProvider();

    private sealed class TestAgentIsolationKeyProvider(string? key) : IsolationKeyProvider
    {
        public int CallCount { get; private set; }

        public override ValueTask<string?> GetIsolationKeyAsync(CancellationToken cancellationToken = default)
        {
            this.CallCount++;
            return new(key);
        }
    }
}
