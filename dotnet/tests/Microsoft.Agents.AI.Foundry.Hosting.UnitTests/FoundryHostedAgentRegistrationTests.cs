// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Threading.Tasks;
using Microsoft.Extensions.DependencyInjection;
using Moq;

namespace Microsoft.Agents.AI.Foundry.Hosting.UnitTests;

public class FoundryHostedAgentRegistrationTests
{
    [Fact]
    public void RegisterHostedAgent_SameInstanceFromAnotherProtocol_ReusesTheFirstRegistration()
    {
        // Arrange
        var services = new ServiceCollection();
        AIAgent agent = Mock.Of<AIAgent>();
        ServiceCollectionExtensions.RegisterHostedAgent(services, FoundryHostedAgentRegistration.ForInstance(agent, "ProtocolA"));
        int registrations = services.Count;

        // Act
        ServiceCollectionExtensions.RegisterHostedAgent(services, FoundryHostedAgentRegistration.ForInstance(agent, "ProtocolB"));

        // Assert
        Assert.Equal(registrations, services.Count);
        Assert.Single(services, d => d.ServiceType == typeof(FoundryHostedAgentSource));
        Assert.Equal("ProtocolA", GetRegistration(services).RegisteredBy);
    }

    [Theory]
    [InlineData(ServiceLifetime.Singleton)]
    [InlineData(ServiceLifetime.Scoped)]
    [InlineData(ServiceLifetime.Transient)]
    public void RegisterHostedAgent_SameFactoryAndLifetimeFromAnotherProtocol_ReusesTheFirstRegistration(ServiceLifetime lifetime)
    {
        // Arrange
        var services = new ServiceCollection();
        Func<IServiceProvider, AIAgent> factory = CreateAgent;
        ServiceCollectionExtensions.RegisterHostedAgent(services, FoundryHostedAgentRegistration.ForFactory(factory, lifetime, "ProtocolA"));
        int registrations = services.Count;

        // Act
        ServiceCollectionExtensions.RegisterHostedAgent(services, FoundryHostedAgentRegistration.ForFactory(factory, lifetime, "ProtocolB"));

        // Assert
        Assert.Equal(registrations, services.Count);
        Assert.Single(services, d => d.ServiceType == typeof(FoundryHostedAgentSource));
    }

    [Fact]
    public void RegisterHostedAgent_SameMethodGroupFromAnotherProtocol_ReusesTheFirstRegistration()
    {
        // Arrange: a method group creates a new delegate instance for each call, but it names the same agent factory.
        var services = new ServiceCollection();
        ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForFactory(CreateAgent, ServiceLifetime.Scoped, "ProtocolA"));
        int registrations = services.Count;

        // Act
        ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForFactory(CreateAgent, ServiceLifetime.Scoped, "ProtocolB"));

        // Assert
        Assert.Equal(registrations, services.Count);
    }

    [Fact]
    public void RegisterHostedAgent_DifferentInstance_ThrowsAndKeepsTheFirstRegistration()
    {
        // Arrange
        var services = new ServiceCollection();
        ServiceCollectionExtensions.RegisterHostedAgent(services, FoundryHostedAgentRegistration.ForInstance(Mock.Of<AIAgent>(), "ProtocolA"));
        int registrations = services.Count;

        // Act
        var exception = Assert.Throws<InvalidOperationException>(() => ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForInstance(Mock.Of<AIAgent>(), "ProtocolB")));

        // Assert
        Assert.Contains("exactly one agent", exception.Message, StringComparison.Ordinal);
        Assert.Contains("ProtocolA", exception.Message, StringComparison.Ordinal);
        Assert.Contains("ProtocolB", exception.Message, StringComparison.Ordinal);
        Assert.Equal(registrations, services.Count);
    }

    [Fact]
    public void RegisterHostedAgent_DifferentFactory_Throws()
    {
        // Arrange: two separately written lambdas cannot be shown to create the same agent.
        var services = new ServiceCollection();
        ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForFactory(_ => Mock.Of<AIAgent>(), ServiceLifetime.Scoped, "ProtocolA"));

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForFactory(_ => Mock.Of<AIAgent>(), ServiceLifetime.Scoped, "ProtocolB")));
    }

    [Fact]
    public void RegisterHostedAgent_SameFactoryWithDifferentLifetime_Throws()
    {
        // Arrange
        var services = new ServiceCollection();
        Func<IServiceProvider, AIAgent> factory = CreateAgent;
        ServiceCollectionExtensions.RegisterHostedAgent(services, FoundryHostedAgentRegistration.ForFactory(factory, ServiceLifetime.Singleton, "ProtocolA"));

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForFactory(factory, ServiceLifetime.Scoped, "ProtocolB")));
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void RegisterHostedAgent_InstanceAndFactory_Throws(bool instanceFirst)
    {
        // Arrange
        var services = new ServiceCollection();
        AIAgent agent = Mock.Of<AIAgent>();
        FoundryHostedAgentRegistration instance = FoundryHostedAgentRegistration.ForInstance(agent, "ProtocolA");
        FoundryHostedAgentRegistration factory = FoundryHostedAgentRegistration.ForFactory(_ => agent, ServiceLifetime.Singleton, "ProtocolB");
        ServiceCollectionExtensions.RegisterHostedAgent(services, instanceFirst ? instance : factory);

        // Act and assert
        Assert.Throws<InvalidOperationException>(
            () => ServiceCollectionExtensions.RegisterHostedAgent(services, instanceFirst ? factory : instance));
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task RegisterHostedAgent_SingletonFactory_DisposesAgentOnlyAtShutdownAsync(bool disposeAsynchronously)
    {
        // Arrange
        var agent = new Mock<AIAgent>();
        var disposable = agent.As<IDisposable>();
        var asyncDisposable = agent.As<IAsyncDisposable>();
        asyncDisposable.Setup(d => d.DisposeAsync()).Returns(ValueTask.CompletedTask);
        var services = new ServiceCollection();
        ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForFactory(_ => agent.Object, ServiceLifetime.Singleton, "ProtocolA"));
        await using var provider = services.BuildServiceProvider();
        var source = provider.GetRequiredService<FoundryHostedAgentSource>();

        // Act
        var lease = await source.AcquireAsync(provider);
        await lease.DisposeAsync();

        // Assert
        Assert.Same(agent.Object, lease.Agent);
        disposable.Verify(d => d.Dispose(), Times.Never);
        asyncDisposable.Verify(d => d.DisposeAsync(), Times.Never);

        if (disposeAsynchronously)
        {
            await provider.DisposeAsync();
        }
        else
        {
            provider.Dispose();
        }

        disposable.Verify(d => d.Dispose(), disposeAsynchronously ? Times.Never() : Times.Once());
        asyncDisposable.Verify(d => d.DisposeAsync(), disposeAsynchronously ? Times.Once() : Times.Never());
    }

    [Fact]
    public async Task RegisterHostedAgent_TransientFactory_DisposesSynchronousAgentOnlyOncePerLeaseAsync()
    {
        // Arrange
        var agent = new Mock<AIAgent>();
        var disposable = agent.As<IDisposable>();
        var services = new ServiceCollection();
        ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForFactory(_ => agent.Object, ServiceLifetime.Transient, "ProtocolA"));
        await using var provider = services.BuildServiceProvider();
        var source = provider.GetRequiredService<FoundryHostedAgentSource>();

        // Act
        var lease = await source.AcquireAsync(provider);
        await lease.DisposeAsync();
        await lease.DisposeAsync();

        // Assert
        Assert.Same(agent.Object, lease.Agent);
        disposable.Verify(d => d.Dispose(), Times.Once);
    }

    [Fact]
    public async Task RegisterHostedAgent_SingletonFactoryReturningNull_ReportsProtocolAndCanRetryAsync()
    {
        // Arrange
        AIAgent agent = Mock.Of<AIAgent>();
        int attempts = 0;
        var services = new ServiceCollection();
        ServiceCollectionExtensions.RegisterHostedAgent(
            services,
            FoundryHostedAgentRegistration.ForFactory(_ => ++attempts == 1 ? null! : agent, ServiceLifetime.Singleton, "ProtocolA"));
        await using var provider = services.BuildServiceProvider();
        var source = provider.GetRequiredService<FoundryHostedAgentSource>();

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(() => source.AcquireAsync(provider).AsTask());
        await using var lease = await source.AcquireAsync(provider);

        // Assert
        Assert.Contains("ProtocolA returned null", exception.Message, StringComparison.Ordinal);
        Assert.Same(agent, lease.Agent);
        Assert.Equal(2, attempts);
    }

    [Fact]
    public async Task StandaloneSource_SingletonFactory_UsesRootProviderAndDisposesAgentOnceAsync()
    {
        // Arrange
        using var provider = new ServiceCollection().BuildServiceProvider();
        using var scope = provider.CreateScope();
        var agent = new Mock<AIAgent>();
        var disposable = agent.As<IDisposable>();
        var factory = new Mock<Func<IServiceProvider, AIAgent>>(MockBehavior.Strict);
        factory.Setup(f => f(provider)).Returns(agent.Object);
        await using var source = new FoundryHostedAgentSource(factory.Object, ServiceLifetime.Singleton, provider);

        // Act
        await using var first = await source.AcquireAsync(scope.ServiceProvider);
        await using var second = await source.AcquireAsync(scope.ServiceProvider);
        await source.DisposeAsync();
        await source.DisposeAsync();

        // Assert
        Assert.Same(first.Agent, second.Agent);
        factory.Verify(f => f(provider), Times.Once);
        disposable.Verify(d => d.Dispose(), Times.Once);
        await Assert.ThrowsAsync<ObjectDisposedException>(() => source.AcquireAsync(scope.ServiceProvider).AsTask());
    }

    private static AIAgent CreateAgent(IServiceProvider _) => Mock.Of<AIAgent>();

    private static FoundryHostedAgentRegistration GetRegistration(ServiceCollection services) =>
        services
            .Where(d => d.ServiceType == typeof(FoundryHostedAgentRegistration))
            .Select(d => d.ImplementationInstance)
            .OfType<FoundryHostedAgentRegistration>()
            .Single();
}
