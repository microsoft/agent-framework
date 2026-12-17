// Copyright (c) Microsoft. All rights reserved.

using System;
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
        Assert.NotNull(firstStore.GetService<InMemoryAgentSessionStore>());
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
        provider.Setup(p => p.GetIsolationKeyAsync(It.IsAny<CancellationToken>())).ReturnsAsync("tenant-1");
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
        var directResult = await resolvedStore.GetSessionAsync(agent, key);
        var runStore = await IsolationKeyScopedAgentSessionStoreFactory.Create(servicesProvider, "test-agent").CreateStoreAsync(resolvedStore);
        var runResult = await runStore.GetSessionAsync(agent, key);

        // Assert
        Assert.Same(decoratedStore, resolvedStore.GetService<TestDelegatingAgentSessionStore>());
        Assert.Same(session, directResult);
        Assert.Same(session, runResult);
        innerStore.Verify(s => s.GetSessionAsync(
            agent,
            new AgentSessionStoreKey("session-1")
                .WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "test-agent")
                .WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "tenant-1"),
            It.IsAny<CancellationToken>()), Times.Exactly(2));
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
        isolationKeyProvider.Setup(p => p.GetIsolationKeyAsync(It.IsAny<CancellationToken>())).ReturnsAsync("local-caller");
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

    [Fact]
    public async Task WithInMemorySessionStore_ResolvedFromDI_IsolatesSessionsPerCallerAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        var keyProvider = new SwitchableIsolationKeyProvider("alice");
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore();
        using var provider = services.BuildServiceProvider(validateScopes: true);

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        // Act
        AgentSession aliceSession = await store.GetOrCreateSessionAsync(agent, key);
        aliceSession.StateBag.SetValue("secret", "ZEBRA-17");
        await store.SaveSessionAsync(agent, key, aliceSession);

        keyProvider.CurrentKey = "bob";
        AgentSession? bobSession = await store.GetSessionAsync(agent, key);
        AgentSession bobCreatedSession = await store.GetOrCreateSessionAsync(agent, key);
        await store.DeleteSessionAsync(agent, key);

        keyProvider.CurrentKey = "alice";
        AgentSession? aliceAfterBobDelete = await store.GetSessionAsync(agent, key);

        // Assert
        Assert.Null(bobSession);
        Assert.False(bobCreatedSession.StateBag.TryGetValue<string>("secret", out _));
        Assert.NotNull(aliceAfterBobDelete);
        Assert.Equal("ZEBRA-17", aliceAfterBobDelete.StateBag.GetValue<string>("secret"));
        Assert.NotNull(store.GetService<InMemoryAgentSessionStore>());
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task WithSessionStore_ResolvedFromDI_IsolatesSessionsPerCallerAsync(bool useFactory)
    {
        // Arrange
        const string AgentName = "test-agent";
        var keyProvider = new SwitchableIsolationKeyProvider("alice");
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        var innerStore = new InMemoryAgentSessionStore();
        var builder = services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name));
        if (useFactory)
        {
            builder.WithSessionStore((_, _) => innerStore);
        }
        else
        {
            builder.WithSessionStore(innerStore);
        }

        using var provider = services.BuildServiceProvider(validateScopes: true);
        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        // Act
        AgentSession aliceSession = await agent.CreateSessionAsync();
        aliceSession.StateBag.SetValue("secret", "ZEBRA-17");
        await store.SaveSessionAsync(agent, key, aliceSession);

        keyProvider.CurrentKey = "bob";
        AgentSession? bobSession = await store.GetSessionAsync(agent, key);

        // Assert
        Assert.Null(bobSession);
        Assert.Same(innerStore, store.GetService<InMemoryAgentSessionStore>());
    }

    [Fact]
    public async Task WithInMemorySessionStore_ResolvedFromDI_OverwritesCallerSuppliedIsolationPartitionAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        var keyProvider = new SwitchableIsolationKeyProvider("alice");
        var innerStore = new InMemoryAgentSessionStore();
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(innerStore);
        using var provider = services.BuildServiceProvider(validateScopes: true);

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        // Act - Alice passes a key claiming "bob"'s isolation partition; the provider's "alice" key must win.
        AgentSession aliceSession = await agent.CreateSessionAsync();
        aliceSession.StateBag.SetValue("secret", "ZEBRA-17");
        await store.SaveSessionAsync(
            agent,
            key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "bob"),
            aliceSession);

        keyProvider.CurrentKey = "bob";
        AgentSession? bobDirect = await store.GetSessionAsync(agent, key);
        AgentSession? bobSpoofingAlice = await store.GetSessionAsync(
            agent,
            key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "alice"));

        // Assert
        Assert.Null(bobDirect);
        Assert.Null(bobSpoofingAlice);
        Assert.NotNull(await innerStore.GetSessionAsync(agent, key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "alice")));
        Assert.Null(await innerStore.GetSessionAsync(agent, key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "bob")));
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("   ")]
    public async Task WithInMemorySessionStore_ResolvedFromDI_MissingOrBlankIsolationKey_ThrowsAsync(string? isolationKey)
    {
        // Arrange
        const string AgentName = "test-agent";
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(new SwitchableIsolationKeyProvider(isolationKey));
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore();
        using var provider = services.BuildServiceProvider(validateScopes: true);

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);
        AgentSession session = await agent.CreateSessionAsync();

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.GetSessionAsync(agent, key).AsTask());
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.GetOrCreateSessionAsync(agent, key).AsTask());
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.SaveSessionAsync(agent, key, session).AsTask());
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.DeleteSessionAsync(agent, key).AsTask());
    }

    [Fact]
    public async Task WithInMemorySessionStore_ResolvedFromDI_NoProviderRegistered_ThrowsByDefaultAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        var services = new ServiceCollection();
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore();
        using var provider = services.BuildServiceProvider(validateScopes: true);

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.GetSessionAsync(agent, key).AsTask());
    }

    [Fact]
    public async Task WithInMemorySessionStore_ResolvedFromDI_AllowMissingIsolationKey_AllowsAnonymousAndIsolatesAuthenticatedAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        var keyProvider = new SwitchableIsolationKeyProvider("alice");
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore(o => o.AllowMissingIsolationKey = true);
        using var provider = services.BuildServiceProvider(validateScopes: true);

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        AgentSession aliceSession = await agent.CreateSessionAsync();
        aliceSession.StateBag.SetValue("owner", "alice");
        await store.SaveSessionAsync(agent, key, aliceSession);

        // Act
        keyProvider.CurrentKey = null;
        AgentSession? anonymousBeforeSave = await store.GetSessionAsync(agent, key);

        AgentSession anonymousSession = await agent.CreateSessionAsync();
        anonymousSession.StateBag.SetValue("owner", "anonymous");
        await store.SaveSessionAsync(agent, key, anonymousSession);

        AgentSession? anonymousRestored = await store.GetSessionAsync(agent, key);

        keyProvider.CurrentKey = "alice";
        AgentSession? aliceRestored = await store.GetSessionAsync(agent, key);

        // Assert - anonymous callers passing a pre-populated isolation partition fail closed across all operations.
        keyProvider.CurrentKey = null;
        var spoofedKey = key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "alice");
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.GetSessionAsync(agent, spoofedKey).AsTask());
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.GetOrCreateSessionAsync(agent, spoofedKey).AsTask());
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.SaveSessionAsync(agent, spoofedKey, anonymousSession).AsTask());
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.DeleteSessionAsync(agent, spoofedKey).AsTask());

        Assert.Null(anonymousBeforeSave);
        Assert.NotNull(anonymousRestored);
        Assert.Equal("anonymous", anonymousRestored.StateBag.GetValue<string>("owner"));
        Assert.NotNull(aliceRestored);
        Assert.Equal("alice", aliceRestored.StateBag.GetValue<string>("owner"));
    }

    [Fact]
    public async Task WithInMemorySessionStore_ResolvedFromDI_DisableIsolationKeyProvider_SharesSessionsWithoutCallingProviderAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        var keyProvider = new SwitchableIsolationKeyProvider("alice");
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore(o => o.DisableIsolationKeyProvider = true);
        using var provider = services.BuildServiceProvider(validateScopes: true);

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        // Act
        AgentSession aliceSession = await agent.CreateSessionAsync();
        aliceSession.StateBag.SetValue("secret", "SHARED");
        await store.SaveSessionAsync(agent, key, aliceSession);

        keyProvider.CurrentKey = "bob";
        AgentSession? bobSession = await store.GetSessionAsync(agent, key);

        // Assert
        Assert.IsType<InMemoryAgentSessionStore>(store);
        Assert.NotNull(bobSession);
        Assert.Equal("SHARED", bobSession.StateBag.GetValue<string>("secret"));
        Assert.Equal(0, keyProvider.CallCount);
    }

    [Fact]
    public async Task WithSessionStore_FactoryUnwrapsDIWrapper_AsksProviderOnceAndSupportsCapturedKeyAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        var keyProvider = new SwitchableIsolationKeyProvider("alice");
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore(o => o.AllowMissingIsolationKey = true);
        using var provider = services.BuildServiceProvider(validateScopes: true);

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var resolvedStore = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);
        var factory = IsolationKeyScopedAgentSessionStoreFactory.Create(provider, AgentName);

        // Act - per-run CreateStoreAsync asks the provider once across multiple operations.
        AgentSessionStore runStore = await factory.CreateStoreAsync(resolvedStore);
        AgentSession session = await runStore.GetOrCreateSessionAsync(agent, key);
        await runStore.SaveSessionAsync(agent, key, session);
        AgentSession? restored = await runStore.GetSessionAsync(agent, key);

        int callsAfterRun = keyProvider.CallCount;

        // Act - background CreateStore with a captured key or null key never queries the provider.
        keyProvider.CurrentKey = null;
        AgentSessionStore capturedStore = factory.CreateStore(resolvedStore, "captured");
        await capturedStore.SaveSessionAsync(agent, key, session);
        AgentSession? capturedRestored = await capturedStore.GetSessionAsync(agent, key);

        AgentSessionStore unisolatedStore = factory.CreateStore(resolvedStore, isolationKey: null);
        await unisolatedStore.SaveSessionAsync(agent, key, session);

        // Assert
        Assert.NotNull(restored);
        Assert.NotNull(capturedRestored);
        Assert.Equal(1, callsAfterRun);
        Assert.Equal(1, keyProvider.CallCount);
    }

    [Fact]
    public async Task WithSessionStore_ScopedIsolationKeyProvider_WorksWithRequestScopeFactoryAndScopedStoreAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        var sharedInnerStore = new InMemoryAgentSessionStore();
        var services = new ServiceCollection();
        services.AddScoped(_ => new ScopedCallerContext());
        services.AddScoped<IsolationKeyProvider>(sp => new ScopedContextIsolationKeyProvider(sp.GetRequiredService<ScopedCallerContext>()));
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore();
        services.AddAIAgent("scoped-agent", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((_, _) => sharedInnerStore, lifetime: ServiceLifetime.Scoped);
        using var provider = services.BuildServiceProvider(validateScopes: true);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        // Act - Singleton store with Scoped provider succeeds when hosting endpoint unwraps via request scope.
        using (IServiceScope scope = provider.CreateScope())
        {
            scope.ServiceProvider.GetRequiredService<ScopedCallerContext>().UserId = "alice";
            var agent = scope.ServiceProvider.GetRequiredKeyedService<AIAgent>(AgentName);
            var singletonStore = scope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
            var runStore = await IsolationKeyScopedAgentSessionStoreFactory.Create(scope.ServiceProvider, AgentName).CreateStoreAsync(singletonStore);
            AgentSession session = await agent.CreateSessionAsync();
            await runStore.SaveSessionAsync(agent, key, session);

            // Direct call on the Singleton store fails closed under ValidateScopes rather than bypassing isolation.
            await Assert.ThrowsAsync<InvalidOperationException>(() => singletonStore.GetSessionAsync(agent, key).AsTask());
        }

        // Act - Scoped store with Scoped provider isolates directly per request scope.
        using (IServiceScope aliceScope = provider.CreateScope())
        {
            aliceScope.ServiceProvider.GetRequiredService<ScopedCallerContext>().UserId = "alice";
            var agent = aliceScope.ServiceProvider.GetRequiredKeyedService<AIAgent>("scoped-agent");
            var scopedStore = aliceScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("scoped-agent");
            AgentSession session = await agent.CreateSessionAsync();
            await scopedStore.SaveSessionAsync(agent, key, session);
        }

        using IServiceScope bobScope = provider.CreateScope();
        bobScope.ServiceProvider.GetRequiredService<ScopedCallerContext>().UserId = "bob";
        var bobAgent = bobScope.ServiceProvider.GetRequiredKeyedService<AIAgent>("scoped-agent");
        var bobStore = bobScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("scoped-agent");
        AgentSession? bobSession = await bobStore.GetSessionAsync(bobAgent, key);

        // Assert
        Assert.Null(bobSession);
    }

    [Theory]
    [InlineData(ServiceLifetime.Singleton)]
    [InlineData(ServiceLifetime.Scoped)]
    [InlineData(ServiceLifetime.Transient)]
    public async Task WithSessionStore_FactoryCreatedDisposableStores_AreDisposedExactlyOnceAsync(ServiceLifetime lifetime)
    {
        // Arrange
        var syncStores = new System.Collections.Generic.List<DisposableSessionStore>();
        var asyncStores = new System.Collections.Generic.List<AsyncDisposableSessionStore>();
        var dualStores = new System.Collections.Generic.List<DualDisposableSessionStore>();
        var services = new ServiceCollection();
        services.AddAIAgent("sync-agent", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((_, _) =>
            {
                var store = new DisposableSessionStore();
                syncStores.Add(store);
                return store;
            }, lifetime: lifetime);
        services.AddAIAgent("async-agent", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((_, _) =>
            {
                var store = new AsyncDisposableSessionStore();
                asyncStores.Add(store);
                return store;
            }, configureIsolation: o => o.AllowMissingIsolationKey = true, lifetime: lifetime);
        services.AddAIAgent("dual-agent", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((_, _) =>
            {
                var store = new DualDisposableSessionStore();
                dualStores.Add(store);
                return store;
            }, lifetime: lifetime);

        // Re-registering an already DI-registered store under another agent must not double-dispose the original store.
        services.AddAIAgent("shared-sync-agent", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((sp, _) => sp.GetRequiredKeyedService<AgentSessionStore>("sync-agent"), lifetime: lifetime);

        // Act
        await using (ServiceProvider provider = services.BuildServiceProvider(validateScopes: true))
        {
            await using AsyncServiceScope scope = provider.CreateAsyncScope();
            _ = scope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("sync-agent");
            _ = scope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("async-agent");
            _ = scope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("dual-agent");
            _ = scope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("shared-sync-agent");
        }

        // Assert - every factory-created store is disposed exactly once, including when re-wrapped by shared-sync-agent.
        Assert.NotEmpty(syncStores);
        Assert.All(syncStores, s => Assert.Equal(1, s.DisposeCount));
        Assert.All(asyncStores, s => Assert.Equal(1, s.DisposeAsyncCount));
        Assert.All(dualStores, s =>
        {
            Assert.Equal(1, s.DisposeAsyncCount);
            Assert.Equal(0, s.DisposeCount);
        });

        // Also verify synchronous ServiceProvider.Dispose() calls Dispose() on dual-disposable stores.
        var syncDisposedDual = new DualDisposableSessionStore();
        var syncServices = new ServiceCollection();
        syncServices.AddAIAgent("dual-sync", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((_, _) => syncDisposedDual, lifetime: lifetime);
        using (ServiceProvider syncProvider = syncServices.BuildServiceProvider(validateScopes: true))
        {
            using IServiceScope scope = syncProvider.CreateScope();
            _ = scope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("dual-sync");
        }

        Assert.Equal(1, syncDisposedDual.DisposeCount);
        Assert.Equal(0, syncDisposedDual.DisposeAsyncCount);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task WithInMemorySessionStore_TransientProviderWithScopedDependency_FailsClosedOnSingletonAndIsolatesInRequestScopeAsync(bool validateScopes)
    {
        // Arrange - a transient provider depending on a scoped snapshot must not reuse a root-captured
        // scoped dependency on a singleton store, even when ValidateScopes is false.
        const string AgentName = "singleton-agent";
        const string ScopedAgentName = "scoped-agent";
        var sharedInnerStore = new InMemoryAgentSessionStore();
        string? ambientCaller = "alice";
        var services = new ServiceCollection();
        services.AddScoped(_ => new ScopedCallerContext { UserId = ambientCaller });
        services.AddTransient<IsolationKeyProvider>(sp => new ScopedContextIsolationKeyProvider(sp.GetRequiredService<ScopedCallerContext>()));
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore();
        services.AddAIAgent(ScopedAgentName, (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((_, _) => sharedInnerStore, lifetime: ServiceLifetime.Scoped);
        await using var provider = services.BuildServiceProvider(validateScopes: validateScopes);

        var singletonAgent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var singletonStore = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, ScopedAgentName);

        // Act & Assert - singleton store rejects non-singleton provider unconditionally.
        await Assert.ThrowsAsync<InvalidOperationException>(() => singletonStore.GetSessionAsync(singletonAgent, key).AsTask());

        // Act & Assert - scoped store resolved from a request scope isolates each caller via that scope.
        await using (AsyncServiceScope aliceScope = provider.CreateAsyncScope())
        {
            var agent = aliceScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(ScopedAgentName);
            var store = aliceScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(ScopedAgentName);
            AgentSession aliceSession = await agent.CreateSessionAsync();
            aliceSession.StateBag.SetValue("secret", "ZEBRA-17");
            await store.SaveSessionAsync(agent, key, aliceSession);
        }

        ambientCaller = "bob";
        await using (AsyncServiceScope bobScope = provider.CreateAsyncScope())
        {
            var agent = bobScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(ScopedAgentName);
            var store = bobScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(ScopedAgentName);
            AgentSession? bobSession = await store.GetSessionAsync(agent, key);
            Assert.Null(bobSession);
        }

        ambientCaller = null;
        await using (AsyncServiceScope anonScope = provider.CreateAsyncScope())
        {
            var agent = anonScope.ServiceProvider.GetRequiredKeyedService<AIAgent>(ScopedAgentName);
            var store = anonScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>(ScopedAgentName);
            await Assert.ThrowsAsync<InvalidOperationException>(() => store.GetSessionAsync(agent, key).AsTask());
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task WithInMemorySessionStore_SingletonStoreWithScopedProvider_FailsClosedWithoutScopeValidationAsync(bool allowMissingIsolationKey)
    {
        // Arrange - simulates ASP.NET Core Production where ValidateScopes is false, including mutating
        // IServiceCollection with a singleton provider after BuildServiceProvider has already captured the snapshot.
        const string AgentName = "test-agent";
        const string AmbientCaller = "alice";
        var services = new ServiceCollection();
        services.AddScoped(_ => new ScopedCallerContext());
        services.AddScoped<IsolationKeyProvider>(sp =>
            allowMissingIsolationKey
                ? new ScopedContextIsolationKeyProvider(sp.GetRequiredService<ScopedCallerContext>())
                : new SnapshotIsolationKeyProvider(AmbientCaller));
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore(o => o.AllowMissingIsolationKey = allowMissingIsolationKey);
        await using var provider = services.BuildServiceProvider(validateScopes: false);

        // Appending a singleton registration after building the container must not fool lifetime detection.
        services.AddSingleton<IsolationKeyProvider>(new SnapshotIsolationKeyProvider("mutated-singleton"));

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);

        // Act & Assert - direct call on singleton store must fail closed instead of caching a root-resolved scoped provider.
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.GetSessionAsync(agent, key).AsTask());

        // Act & Assert - request-scoped hosting factory still unwraps the singleton store cleanly.
        await using AsyncServiceScope scope = provider.CreateAsyncScope();
        scope.ServiceProvider.GetRequiredService<ScopedCallerContext>().UserId = "alice";
        var runStore = await IsolationKeyScopedAgentSessionStoreFactory.Create(scope.ServiceProvider, AgentName).CreateStoreAsync(store);
        AgentSession session = await agent.CreateSessionAsync();
        await runStore.SaveSessionAsync(agent, key, session);
        Assert.NotNull(await runStore.GetSessionAsync(agent, key));
    }

    [Fact]
    public async Task WithSessionStore_DelayedChildTaskCapturedInCustomDecorator_CannotBypassIsolationAfterOuterCallCompletesAsync()
    {
        // Arrange
        var keyProvider = new SwitchableIsolationKeyProvider(currentKey: null);
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent("strict-inner", (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore();

        var gate = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        DelayedChildDelegatingStore? decorator = null;
        services.AddAIAgent("outer-disabled", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => decorator = new DelayedChildDelegatingStore(sp.GetRequiredKeyedService<AgentSessionStore>("strict-inner"), gate.Task),
                configureIsolation: o => o.DisableIsolationKeyProvider = true);

        await using var provider = services.BuildServiceProvider(validateScopes: true);
        var agent = provider.GetRequiredKeyedService<AIAgent>("outer-disabled");
        var store = provider.GetRequiredKeyedService<AgentSessionStore>("outer-disabled");
        var key = new AgentSessionStoreKey("conv-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "outer-disabled");

        // Act - outer disabled call succeeds and spawns a delayed child task that captures ExecutionContext.
        _ = await store.GetSessionAsync(agent, key);
        gate.SetResult();

        // Assert - once the outer operation has disposed its suppression frame, the child task cannot bypass isolation.
        Assert.NotNull(decorator?.DelayedChildTask);
        await Assert.ThrowsAsync<InvalidOperationException>(() => decorator!.DelayedChildTask!);
    }

    [Fact]
    public async Task WithSessionStore_DisabledAliasToDisposableStore_DoesNotDoubleOrPrematurelyDisposeAsync()
    {
        // Arrange
        var syncStore = new DisposableSessionStore();
        var asyncStore = new AsyncDisposableSessionStore();
        var services = new ServiceCollection();
        services.AddAIAgent("owner-sync", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((_, _) => syncStore, lifetime: ServiceLifetime.Singleton);
        services.AddAIAgent("owner-async", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((_, _) => asyncStore, lifetime: ServiceLifetime.Singleton);
        services.AddAIAgent("alias-sync", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => sp.GetRequiredKeyedService<AgentSessionStore>("owner-sync"),
                configureIsolation: o => o.DisableIsolationKeyProvider = true,
                lifetime: ServiceLifetime.Scoped);
        services.AddAIAgent("alias-async", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => sp.GetRequiredKeyedService<AgentSessionStore>("owner-async"),
                configureIsolation: o => o.DisableIsolationKeyProvider = true,
                lifetime: ServiceLifetime.Scoped);

        // Act & Assert
        await using (ServiceProvider provider = services.BuildServiceProvider(validateScopes: true))
        {
            await using (AsyncServiceScope aliasScope = provider.CreateAsyncScope())
            {
                _ = aliasScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("alias-sync");
                _ = aliasScope.ServiceProvider.GetRequiredKeyedService<AgentSessionStore>("alias-async");
            }

            // Disposing the shorter-lived alias scope must not dispose the singleton owners' inner stores.
            Assert.Equal(0, syncStore.DisposeCount);
            Assert.Equal(0, asyncStore.DisposeAsyncCount);
        }

        // Disposing the root provider disposes each owner's inner store exactly once.
        Assert.Equal(1, syncStore.DisposeCount);
        Assert.Equal(1, asyncStore.DisposeAsyncCount);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task WithSessionStore_NestedCustomDecoratorAroundRegisteredStore_PreservesCapturedKeyAndAgentOptionsAsync(bool innerAllowsMissing)
    {
        // Arrange
        var innerRawStore = new InMemoryAgentSessionStore();
        var keyProvider = new SwitchableIsolationKeyProvider("alice");
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent("agent-a", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(innerRawStore, configureIsolation: o => o.AllowMissingIsolationKey = innerAllowsMissing);
        services.AddAIAgent("agent-b", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore((sp, _) => new TestDelegatingAgentSessionStore(sp.GetRequiredKeyedService<AgentSessionStore>("agent-a")));
        services.AddAIAgent("agent-disabled", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => new TestDelegatingAgentSessionStore(sp.GetRequiredKeyedService<AgentSessionStore>("agent-a")),
                configureIsolation: o => o.DisableIsolationKeyProvider = true);

        using var provider = services.BuildServiceProvider(validateScopes: true);
        var agentB = provider.GetRequiredKeyedService<AIAgent>("agent-b");
        var storeB = provider.GetRequiredKeyedService<AgentSessionStore>("agent-b");
        var agentDisabled = provider.GetRequiredKeyedService<AIAgent>("agent-disabled");
        var storeDisabled = provider.GetRequiredKeyedService<AgentSessionStore>("agent-disabled");
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "agent-b");

        // Act - simulate background execution after HTTP request ends (ambient provider returns null).
        keyProvider.CurrentKey = null;
        var factoryB = IsolationKeyScopedAgentSessionStoreFactory.Create(provider, "agent-b");
        AgentSessionStore backgroundStore = factoryB.CreateStore(storeB, "alice");

        AgentSession session = await backgroundStore.GetOrCreateSessionAsync(agentB, key);
        session.StateBag.SetValue("secret", "ZEBRA-17");
        await backgroundStore.SaveSessionAsync(agentB, key, session);
        AgentSession? restored = await backgroundStore.GetSessionAsync(agentB, key);

        // Act - disabled agent wrapping strict/lenient agent-a via custom decorator must not call provider or throw.
        var disabledKey = new AgentSessionStoreKey("shared-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "agent-disabled");
        AgentSession disabledSession = await storeDisabled.GetOrCreateSessionAsync(agentDisabled, disabledKey);
        await storeDisabled.SaveSessionAsync(agentDisabled, disabledKey, disabledSession);
        AgentSession? disabledRestored = await storeDisabled.GetSessionAsync(agentDisabled, disabledKey);

        // Assert
        Assert.Equal(0, keyProvider.CallCount);
        Assert.NotNull(restored);
        Assert.Equal("ZEBRA-17", restored.StateBag.GetValue<string>("secret"));
        Assert.NotNull(await innerRawStore.GetSessionAsync(agentB, key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "alice")));
        Assert.Null(await innerRawStore.GetSessionAsync(agentB, key));
        Assert.NotNull(disabledRestored);
        Assert.NotNull(await innerRawStore.GetSessionAsync(agentDisabled, disabledKey));

        await storeDisabled.DeleteSessionAsync(agentDisabled, disabledKey);
        Assert.Null(await innerRawStore.GetSessionAsync(agentDisabled, disabledKey));

        await backgroundStore.DeleteSessionAsync(agentB, key);
        Assert.Null(await innerRawStore.GetSessionAsync(agentB, key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, "alice")));
        Assert.Equal(0, keyProvider.CallCount);
    }

    [Fact]
    public async Task WithSessionStore_DisabledNestedDisposableDecorators_DisposeAndDoNotSuppressUnrelatedStoresAsync()
    {
        // Arrange
        var keyProvider = new SwitchableIsolationKeyProvider(currentKey: null);
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent("strict-inner", (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore();
        services.AddAIAgent("unrelated-strict", (_, name) => new TestEchoAgent(name: name))
            .WithInMemorySessionStore();

        DisposableDelegatingStore? syncDecorator = null;
        AsyncDisposableDelegatingStore? asyncDecorator = null;
        DualDisposableDelegatingStore? dualDecorator = null;

        services.AddAIAgent("disabled-sync", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => syncDecorator = new DisposableDelegatingStore(sp.GetRequiredKeyedService<AgentSessionStore>("strict-inner")),
                configureIsolation: o => o.DisableIsolationKeyProvider = true);
        services.AddAIAgent("disabled-async", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => asyncDecorator = new AsyncDisposableDelegatingStore(sp.GetRequiredKeyedService<AgentSessionStore>("strict-inner")),
                configureIsolation: o => o.DisableIsolationKeyProvider = true);
        services.AddAIAgent("disabled-dual", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => dualDecorator = new DualDisposableDelegatingStore(sp.GetRequiredKeyedService<AgentSessionStore>("strict-inner")),
                configureIsolation: o => o.DisableIsolationKeyProvider = true);
        services.AddAIAgent("disabled-side-effect", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => new SideEffectDelegatingStore(
                    sp.GetRequiredKeyedService<AgentSessionStore>("strict-inner"),
                    sp.GetRequiredKeyedService<AgentSessionStore>("unrelated-strict")),
                configureIsolation: o => o.DisableIsolationKeyProvider = true);

        // Act
        await using (ServiceProvider provider = services.BuildServiceProvider(validateScopes: true))
        {
            _ = provider.GetRequiredKeyedService<AgentSessionStore>("disabled-sync");
            _ = provider.GetRequiredKeyedService<AgentSessionStore>("disabled-async");
            _ = provider.GetRequiredKeyedService<AgentSessionStore>("disabled-dual");

            // Side-effect call into an unrelated strict store must remain strictly enforced even while strict-inner is suppressed.
            var agent = provider.GetRequiredKeyedService<AIAgent>("disabled-side-effect");
            var sideEffectStore = provider.GetRequiredKeyedService<AgentSessionStore>("disabled-side-effect");
            var key = new AgentSessionStoreKey("k1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "disabled-side-effect");
            await Assert.ThrowsAsync<InvalidOperationException>(() => sideEffectStore.GetSessionAsync(agent, key).AsTask());
        }

        // Also verify synchronous Dispose() on dual-disposable suppression wrapper.
        DualDisposableDelegatingStore? syncDualDecorator = null;
        var syncServices = new ServiceCollection();
        syncServices.AddAIAgent("strict-inner", (_, name) => new TestEchoAgent(name: name)).WithInMemorySessionStore();
        syncServices.AddAIAgent("disabled-dual", (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(
                (sp, _) => syncDualDecorator = new DualDisposableDelegatingStore(sp.GetRequiredKeyedService<AgentSessionStore>("strict-inner")),
                configureIsolation: o => o.DisableIsolationKeyProvider = true);
        using (ServiceProvider syncProvider = syncServices.BuildServiceProvider(validateScopes: true))
        {
            _ = syncProvider.GetRequiredKeyedService<AgentSessionStore>("disabled-dual");
        }

        // Assert
        Assert.Equal(1, syncDecorator!.DisposeCount);
        Assert.Equal(1, asyncDecorator!.DisposeAsyncCount);
        Assert.Equal(1, dualDecorator!.DisposeAsyncCount);
        Assert.Equal(0, dualDecorator.DisposeCount);
        Assert.Equal(1, syncDualDecorator!.DisposeCount);
        Assert.Equal(0, syncDualDecorator.DisposeAsyncCount);
    }

    [Fact]
    public async Task WithInMemorySessionStore_ResolvedFromDI_NullArguments_ThrowBeforeInvokingProviderOrStoreAsync()
    {
        // Arrange
        const string AgentName = "test-agent";
        var keyProvider = new SwitchableIsolationKeyProvider(currentKey: null);
        var innerStore = new Mock<AgentSessionStore>(MockBehavior.Strict);
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent(AgentName, (_, name) => new TestEchoAgent(name: name))
            .WithSessionStore(innerStore.Object);
        using var provider = services.BuildServiceProvider(validateScopes: true);

        var agent = provider.GetRequiredKeyedService<AIAgent>(AgentName);
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);
        var key = new AgentSessionStoreKey("conversation-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);
        AgentSession session = await agent.CreateSessionAsync();

        // Act & Assert
        ArgumentNullException getNullAgent = await Assert.ThrowsAsync<ArgumentNullException>(() => store.GetSessionAsync(null!, key).AsTask());
        ArgumentNullException getNullKey = await Assert.ThrowsAsync<ArgumentNullException>(() => store.GetSessionAsync(agent, null!).AsTask());
        ArgumentNullException getOrCreateNullAgent = await Assert.ThrowsAsync<ArgumentNullException>(() => store.GetOrCreateSessionAsync(null!, key).AsTask());
        ArgumentNullException getOrCreateNullKey = await Assert.ThrowsAsync<ArgumentNullException>(() => store.GetOrCreateSessionAsync(agent, null!).AsTask());
        ArgumentNullException saveNullAgent = await Assert.ThrowsAsync<ArgumentNullException>(() => store.SaveSessionAsync(null!, key, session).AsTask());
        ArgumentNullException saveNullKey = await Assert.ThrowsAsync<ArgumentNullException>(() => store.SaveSessionAsync(agent, null!, session).AsTask());
        ArgumentNullException saveNullSession = await Assert.ThrowsAsync<ArgumentNullException>(() => store.SaveSessionAsync(agent, key, null!).AsTask());
        ArgumentNullException deleteNullAgent = await Assert.ThrowsAsync<ArgumentNullException>(() => store.DeleteSessionAsync(null!, key).AsTask());
        ArgumentNullException deleteNullKey = await Assert.ThrowsAsync<ArgumentNullException>(() => store.DeleteSessionAsync(agent, null!).AsTask());

        Assert.Equal("agent", getNullAgent.ParamName);
        Assert.Equal("key", getNullKey.ParamName);
        Assert.Equal("agent", getOrCreateNullAgent.ParamName);
        Assert.Equal("key", getOrCreateNullKey.ParamName);
        Assert.Equal("agent", saveNullAgent.ParamName);
        Assert.Equal("key", saveNullKey.ParamName);
        Assert.Equal("session", saveNullSession.ParamName);
        Assert.Equal("agent", deleteNullAgent.ParamName);
        Assert.Equal("key", deleteNullKey.ParamName);
        Assert.Equal(0, keyProvider.CallCount);
        innerStore.VerifyNoOtherCalls();
    }

    private sealed class SnapshotIsolationKeyProvider(string? capturedKey) : IsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(CancellationToken cancellationToken = default)
            => new(capturedKey);
    }

    private sealed class DisposableSessionStore : DelegatingAgentSessionStore, IDisposable
    {
        public DisposableSessionStore()
            : base(new InMemoryAgentSessionStore())
        {
        }

        public int DisposeCount { get; private set; }

        public void Dispose() => this.DisposeCount++;
    }

    private sealed class AsyncDisposableSessionStore : DelegatingAgentSessionStore, IAsyncDisposable
    {
        public AsyncDisposableSessionStore()
            : base(new InMemoryAgentSessionStore())
        {
        }

        public int DisposeAsyncCount { get; private set; }

        public ValueTask DisposeAsync()
        {
            this.DisposeAsyncCount++;
            return default;
        }
    }

    private sealed class DualDisposableSessionStore : DelegatingAgentSessionStore, IDisposable, IAsyncDisposable
    {
        public DualDisposableSessionStore()
            : base(new InMemoryAgentSessionStore())
        {
        }

        public int DisposeCount { get; private set; }

        public int DisposeAsyncCount { get; private set; }

        public void Dispose() => this.DisposeCount++;

        public ValueTask DisposeAsync()
        {
            this.DisposeAsyncCount++;
            return default;
        }
    }

    private sealed class DisposableDelegatingStore(AgentSessionStore innerStore) : DelegatingAgentSessionStore(innerStore), IDisposable
    {
        public int DisposeCount { get; private set; }

        public void Dispose() => this.DisposeCount++;
    }

    private sealed class AsyncDisposableDelegatingStore(AgentSessionStore innerStore) : DelegatingAgentSessionStore(innerStore), IAsyncDisposable
    {
        public int DisposeAsyncCount { get; private set; }

        public ValueTask DisposeAsync()
        {
            this.DisposeAsyncCount++;
            return default;
        }
    }

    private sealed class DualDisposableDelegatingStore(AgentSessionStore innerStore) : DelegatingAgentSessionStore(innerStore), IDisposable, IAsyncDisposable
    {
        public int DisposeCount { get; private set; }

        public int DisposeAsyncCount { get; private set; }

        public void Dispose() => this.DisposeCount++;

        public ValueTask DisposeAsync()
        {
            this.DisposeAsyncCount++;
            return default;
        }
    }

    private sealed class SideEffectDelegatingStore(AgentSessionStore innerStore, AgentSessionStore unrelatedStore) : DelegatingAgentSessionStore(innerStore)
    {
        public override async ValueTask<AgentSession?> GetSessionAsync(AIAgent agent, AgentSessionStoreKey key, CancellationToken cancellationToken = default)
        {
            _ = await unrelatedStore.GetSessionAsync(agent, key, cancellationToken).ConfigureAwait(false);
            return await base.GetSessionAsync(agent, key, cancellationToken).ConfigureAwait(false);
        }
    }

    private sealed class DelayedChildDelegatingStore(AgentSessionStore innerStore, Task gate) : DelegatingAgentSessionStore(innerStore)
    {
        public Task? DelayedChildTask { get; private set; }

        public override ValueTask<AgentSession?> GetSessionAsync(AIAgent agent, AgentSessionStoreKey key, CancellationToken cancellationToken = default)
        {
            this.DelayedChildTask = Task.Run(async () =>
            {
                await gate.ConfigureAwait(false);
                _ = await this.InnerStore.GetSessionAsync(agent, key, CancellationToken.None).ConfigureAwait(false);
            }, CancellationToken.None);
            return base.GetSessionAsync(agent, key, cancellationToken);
        }
    }

    private sealed class ScopedCallerContext
    {
        public string? UserId { get; set; }
    }

    private sealed class ScopedContextIsolationKeyProvider(ScopedCallerContext context) : IsolationKeyProvider
    {
        public override ValueTask<string?> GetIsolationKeyAsync(CancellationToken cancellationToken = default)
            => new(context.UserId);
    }

    private sealed class SwitchableIsolationKeyProvider(string? currentKey) : IsolationKeyProvider
    {
        public string? CurrentKey { get; set; } = currentKey;

        public int CallCount { get; private set; }

        public override ValueTask<string?> GetIsolationKeyAsync(CancellationToken cancellationToken = default)
        {
            this.CallCount++;
            return new(this.CurrentKey);
        }
    }

    private sealed class TestDelegatingAgentSessionStore(AgentSessionStore innerStore) : DelegatingAgentSessionStore(innerStore);

    private sealed class TestAgentSession : AgentSession;
}
