// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Threading;
using System.Threading.Tasks;
using Azure;
using Azure.Storage.Blobs;
using Azure.Storage.Blobs.Models;
using Microsoft.Extensions.DependencyInjection;
using Moq;

namespace Microsoft.Agents.AI.Hosting.AzureStorage.UnitTests;

/// <summary>
/// Verifies Azure Blob Storage registration for hosted agents.
/// </summary>
public sealed class AzureBlobAgentHostBuilderExtensionsTests
{
    /// <summary>
    /// Verifies that cancelling one read does not cancel shared container creation for another read.
    /// </summary>
    [Fact]
    public async Task WithAzureBlobSessionStore_CancelledReadDoesNotInterruptSharedInitializationAsync()
    {
        // Arrange
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        using var cancelledRead = CancellationTokenSource.CreateLinkedTokenSource(timeout.Token);
        var initialization = new TaskCompletionSource<Response<BlobContainerInfo>>(TaskCreationOptions.RunContinuationsAsynchronously);
        var blobClient = new Mock<BlobClient>(MockBehavior.Strict);
        blobClient.Setup(client => client.DownloadContentAsync(timeout.Token))
            .ThrowsAsync(new RequestFailedException(404, "Session not found", "BlobNotFound", null));
        var containerClient = new Mock<BlobContainerClient>(MockBehavior.Strict);
        containerClient.Setup(client => client.CreateIfNotExistsAsync(PublicAccessType.None, null, null, CancellationToken.None))
            .Returns(initialization.Task);
        containerClient.Setup(client => client.GetBlobClient(It.IsAny<string>())).Returns(blobClient.Object);
        const string AgentName = "assistant";
        AIAgent agent = new ChatClientAgent(new NotInvokedChatClient(), name: AgentName);
        var key = new AgentSessionStoreKey("missing-session").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);
        var services = new ServiceCollection();
        services.AddAIAgent(AgentName, (_, _) => agent)
            .WithAzureBlobSessionStore(
                containerClient.Object,
                new AzureBlobAgentSessionStoreOptions { CreateContainerIfNotExists = true },
                configureIsolation: o => o.AllowMissingIsolationKey = true);
        using var provider = services.BuildServiceProvider();
        var store = provider.GetRequiredKeyedService<AgentSessionStore>(AgentName);

        // Act
        var firstRead = store.GetSessionAsync(agent, key, cancelledRead.Token).AsTask();
        var secondRead = store.GetSessionAsync(agent, key, timeout.Token).AsTask();
        cancelledRead.Cancel();

        // Assert
        try
        {
            Assert.Same(firstRead, await Task.WhenAny(firstRead, Task.Delay(Timeout.Infinite, timeout.Token)));
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => firstRead);
            Assert.False(timeout.IsCancellationRequested);
            Assert.False(secondRead.IsCompleted);
        }
        finally
        {
            initialization.SetResult(Mock.Of<Response<BlobContainerInfo>>());
        }

        Assert.Null(await secondRead);
        containerClient.Verify(client => client.CreateIfNotExistsAsync(PublicAccessType.None, null, null, CancellationToken.None), Times.Once);
        blobClient.Verify(client => client.DownloadContentAsync(timeout.Token), Times.Once);
        timeout.Cancel();
    }

    [Fact]
    public void WithAzureBlobSessionStore_RegistersSingletonStore()
    {
        // Arrange
        var services = new ServiceCollection();
        IAgentHostBuilder builder = services.AddAIAgent(
            "assistant",
            (_, key) => new ChatClientAgent(new NotInvokedChatClient(), name: key));
        BlobContainerClient containerClient = new("UseDevelopmentStorage=true", "agent-sessions");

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
        Assert.NotNull(store.GetService<AzureBlobAgentSessionStore>());
    }

    [Fact]
    public void WithAzureBlobSessionStoreFactory_UsesAgentNameLifetimeAndIsolationOptions()
    {
        // Arrange
        var services = new ServiceCollection();
        IAgentHostBuilder builder = services.AddAIAgent(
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
            configureIsolation: o => o.DisableIsolationKeyProvider = true,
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

    [Fact]
    public async Task WithAzureBlobSessionStore_ConfiguredPrefixQualifiesBlobNameAsync()
    {
        // Arrange
        List<string> blobNames = [];
        var blobClient = new Mock<BlobClient>(MockBehavior.Strict);
        blobClient
            .Setup(client => client.DeleteIfExistsAsync(DeleteSnapshotsOption.IncludeSnapshots, null, It.IsAny<CancellationToken>()))
            .ReturnsAsync(Response.FromValue(true, Mock.Of<Response>()));
        var containerClient = new Mock<BlobContainerClient>(MockBehavior.Strict);
        containerClient
            .Setup(client => client.GetBlobClient(It.IsAny<string>()))
            .Callback((string blobName) => blobNames.Add(blobName))
            .Returns(blobClient.Object);

        const string AgentName = "assistant";
        AIAgent agent = new ChatClientAgent(new NotInvokedChatClient(), name: AgentName);
        var key = new AgentSessionStoreKey("session-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);
        var unprefixedStore = new AzureBlobAgentSessionStore(containerClient.Object);
        var services = new ServiceCollection();
        services.AddAIAgent(AgentName, (_, _) => agent)
            .WithAzureBlobSessionStore(
                containerClient.Object,
                new AzureBlobAgentSessionStoreOptions { BlobNamePrefix = "/tenant/sessions/" },
                configureIsolation: o => o.DisableIsolationKeyProvider = true);
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        AgentSessionStore prefixedStore = serviceProvider.GetRequiredKeyedService<AgentSessionStore>(AgentName);

        // Act
        await unprefixedStore.DeleteSessionAsync(agent, key);
        await prefixedStore.DeleteSessionAsync(agent, key);

        // Assert
        Assert.Equal(2, blobNames.Count);
        Assert.Equal($"tenant/sessions/{blobNames[0]}", blobNames[1]);
    }

    [Fact]
    public async Task WithAzureBlobSessionStore_ResolvedFromDI_AppliesIsolationKeyAndRejectsMissingKeyAsync()
    {
        // Arrange
        List<string> blobNames = [];
        var blobClient = new Mock<BlobClient>(MockBehavior.Strict);
        blobClient
            .Setup(client => client.DeleteIfExistsAsync(DeleteSnapshotsOption.IncludeSnapshots, null, It.IsAny<CancellationToken>()))
            .ReturnsAsync(Response.FromValue(true, Mock.Of<Response>()));
        var containerClient = new Mock<BlobContainerClient>(MockBehavior.Strict);
        containerClient
            .Setup(client => client.GetBlobClient(It.IsAny<string>()))
            .Callback((string blobName) => blobNames.Add(blobName))
            .Returns(blobClient.Object);

        const string AgentName = "assistant";
        AIAgent agent = new ChatClientAgent(new NotInvokedChatClient(), name: AgentName);
        var key = new AgentSessionStoreKey("session-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, AgentName);
        var keyProvider = new SwitchableIsolationKeyProvider("alice");
        var services = new ServiceCollection();
        services.AddSingleton<IsolationKeyProvider>(keyProvider);
        services.AddAIAgent(AgentName, (_, _) => agent)
            .WithAzureBlobSessionStore(containerClient.Object);
        using ServiceProvider serviceProvider = services.BuildServiceProvider(validateScopes: true);
        AgentSessionStore store = serviceProvider.GetRequiredKeyedService<AgentSessionStore>(AgentName);

        // Act
        await store.DeleteSessionAsync(agent, key);
        keyProvider.CurrentKey = "bob";
        await store.DeleteSessionAsync(agent, key);
        keyProvider.CurrentKey = null;

        // Assert
        Assert.Equal(2, blobNames.Count);
        Assert.NotEqual(blobNames[0], blobNames[1]);
        await Assert.ThrowsAsync<InvalidOperationException>(() => store.DeleteSessionAsync(agent, key).AsTask());
        Assert.NotNull(store.GetService<AzureBlobAgentSessionStore>());
    }

    private sealed class SwitchableIsolationKeyProvider(string? currentKey) : IsolationKeyProvider
    {
        public string? CurrentKey { get; set; } = currentKey;

        public override ValueTask<string?> GetIsolationKeyAsync(CancellationToken cancellationToken = default) =>
            new(this.CurrentKey);
    }
}
