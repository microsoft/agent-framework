// Copyright (c) Microsoft. All rights reserved.

using Azure.Storage.Blobs;
using Microsoft.Extensions.DependencyInjection;
using Moq;

namespace Microsoft.Agents.AI.Hosting.AzureStorage.UnitTests;

/// <summary>
/// Verifies Azure Blob Storage registration for hosted agents.
/// </summary>
public sealed class AzureBlobHostedAgentBuilderExtensionsTests
{
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void WithAzureBlobSessionStore_RegistersSingletonWithIsolationOnlyWhenProviderIsRegistered(bool registerProvider)
    {
        // Arrange
        var services = new ServiceCollection();
        IHostedAgentBuilder builder = services.AddAIAgent(
            "assistant",
            (_, key) => new ChatClientAgent(new NotInvokedChatClient(), name: key));
        BlobContainerClient containerClient = new("UseDevelopmentStorage=true", "agent-sessions");
        if (registerProvider)
        {
            services.AddSingleton(Mock.Of<AgentIsolationKeyProvider>());
        }

        // Act
        builder.WithAzureBlobSessionStore(containerClient);
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        AgentSessionStore store = serviceProvider.GetRequiredKeyedService<AgentSessionStore>("assistant");

        // Assert
        ServiceDescriptor descriptor = Assert.Single(
            services,
            service =>
                service.ServiceType == typeof(AgentSessionStore) &&
                service.ServiceKey as string == "assistant");
        Assert.Equal(ServiceLifetime.Singleton, descriptor.Lifetime);
        if (registerProvider)
        {
            Assert.IsType<IsolationKeyScopedAgentSessionStore>(store);
        }
        else
        {
            Assert.IsType<AzureBlobAgentSessionStore>(store);
        }
    }

    [Fact]
    public void WithAzureBlobSessionStoreFactory_UsesAgentNameAndLifetime()
    {
        // Arrange
        var services = new ServiceCollection();
        IHostedAgentBuilder builder = services.AddAIAgent(
            "assistant",
            (_, key) => new ChatClientAgent(new NotInvokedChatClient(), name: key));
        BlobContainerClient containerClient = new("UseDevelopmentStorage=true", "agent-sessions");
        string? receivedAgentName = null;

        // Act
        builder.WithAzureBlobSessionStore(
            (_, agentName) =>
            {
                receivedAgentName = agentName;
                return containerClient;
            },
            lifetime: ServiceLifetime.Scoped);
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        AgentSessionStore store = serviceProvider.GetRequiredKeyedService<AgentSessionStore>("assistant");

        // Assert
        ServiceDescriptor descriptor = Assert.Single(
            services,
            service =>
                service.ServiceType == typeof(AgentSessionStore) &&
                service.ServiceKey as string == "assistant");
        Assert.Equal("assistant", receivedAgentName);
        Assert.Equal(ServiceLifetime.Scoped, descriptor.Lifetime);
        Assert.IsType<AzureBlobAgentSessionStore>(store);
    }
}
