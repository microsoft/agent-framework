// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Azure.Core;
using Microsoft.Agents.AI.Workflows;
using Microsoft.Agents.AI.Workflows.Checkpointing;
using Microsoft.Azure.Cosmos;
using Microsoft.Extensions.AI;
using Moq;
using Newtonsoft.Json.Linq;

namespace Microsoft.Agents.AI.CosmosNoSql.UnitTests;

public sealed class CosmosDBExtensionsTests
{
    /// <summary>Both owned-client authentication paths configure the requested chat history container.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void WithCosmosDBChatHistoryProvider_ConfiguresOwnedClientRouting(bool useManagedIdentity)
    {
        // Arrange
        const string AccountEndpoint = "https://cosmos.invalid";
        string connectionString = $"AccountEndpoint={AccountEndpoint};AccountKey={Convert.ToBase64String(new byte[64])}";
        var credential = CreateTestCredential();
        var options = new ChatClientAgentOptions();

        // Act
        var configured = useManagedIdentity
            ? options.WithCosmosDBChatHistoryProviderUsingManagedIdentity(AccountEndpoint, "archive", "messages", credential)
            : options.WithCosmosDBChatHistoryProvider(connectionString, "archive", "messages");
        using var provider = Assert.IsType<CosmosChatHistoryProvider>(configured.ChatHistoryProvider);

        // Assert
        Assert.Same(options, configured);
        Assert.Equal("archive", provider.DatabaseId);
        Assert.Equal("messages", provider.ContainerId);
    }

    /// <summary>Owned-client checkpoint stores are configured consistently for typed and JSON checkpoints.</summary>
    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public void CreateCheckpointStore_ConfiguresOwnedClientRouting(bool useManagedIdentity, bool typed)
    {
        // Arrange
        const string AccountEndpoint = "https://cosmos.invalid";
        string connectionString = $"AccountEndpoint={AccountEndpoint};AccountKey={Convert.ToBase64String(new byte[64])}";
        var credential = CreateTestCredential();

        // Act
        using CosmosCheckpointStore<JsonElement> store = (useManagedIdentity, typed) switch
        {
            (true, true) => CosmosDBWorkflowExtensions.CreateCheckpointStoreUsingManagedIdentity<JsonElement>(AccountEndpoint, "archive", "steps", credential),
            (true, false) => CosmosDBWorkflowExtensions.CreateCheckpointStoreUsingManagedIdentity(AccountEndpoint, "archive", "steps", credential),
            (false, true) => CosmosDBWorkflowExtensions.CreateCheckpointStore<JsonElement>(connectionString, "archive", "steps"),
            (false, false) => CosmosDBWorkflowExtensions.CreateCheckpointStore(connectionString, "archive", "steps"),
        };

        // Assert
        Assert.Equal("archive", store.DatabaseId);
        Assert.Equal("steps", store.ContainerId);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task WithCosmosDBChatHistoryProvider_RoutesWritesBySessionAsync(bool useCustomState)
    {
        // Arrange
        var (client, container) = CreateClient();
        var options = new ChatClientAgentOptions();
        var agent = Mock.Of<AIAgent>();
        var firstSession = Mock.Of<AgentSession>();
        var secondSession = Mock.Of<AgentSession>();
        Func<AgentSession?, CosmosChatHistoryProvider.State>? initializer = useCustomState
            ? session => new CosmosChatHistoryProvider.State(ReferenceEquals(session, firstSession) ? "first" : "second", "tenant", "user")
            : null;

        // Act
        var configured = options.WithCosmosDBChatHistoryProvider(client.Object, "database", "items", initializer);
        using var provider = Assert.IsType<CosmosChatHistoryProvider>(configured.ChatHistoryProvider);
        foreach (var session in new[] { firstSession, firstSession, secondSession })
        {
            await provider.InvokedAsync(new ChatHistoryProvider.InvokedContext(agent, session, [new ChatMessage(ChatRole.User, "Hello")], []));
        }

        // Assert
        Assert.Same(options, configured);
        client.Verify(c => c.GetContainer("database", "items"), Times.Once);
        Assert.Equal(3, container.Invocations.Count);
        var firstId = AssertWriteRoute(0);
        Assert.Equal(firstId, AssertWriteRoute(1));
        var secondId = AssertWriteRoute(2);
        Assert.NotEqual(firstId, secondId);
        if (useCustomState)
        {
            Assert.Equal("first", firstId);
            Assert.Equal("second", secondId);
        }
        else
        {
            Assert.True(Guid.TryParseExact(firstId, "N", out _));
            Assert.True(Guid.TryParseExact(secondId, "N", out _));
        }

        string AssertWriteRoute(int index)
        {
            var invocation = container.Invocations[index];
            Assert.Equal(nameof(Container.CreateItemAsync), invocation.Method.Name);
            var document = JObject.FromObject(invocation.Arguments[0]);
            var conversationId = Assert.IsType<string>((string?)document["conversationId"]);
            var expectedKey = useCustomState
                ? new PartitionKeyBuilder().Add("tenant").Add("user").Add(conversationId).Build()
                : new PartitionKey(conversationId);
            Assert.Equal(expectedKey, invocation.Arguments[1]);
            return conversationId;
        }
    }

    [Fact]
    public void WithCosmosDBChatHistoryProviderUsingManagedIdentity_MissingCredentialKeepsExistingProvider()
    {
        // Arrange
        var (client, _) = CreateClient();
        var options = new ChatClientAgentOptions().WithCosmosDBChatHistoryProvider(client.Object, "database", "items");
        using var existingProvider = Assert.IsType<CosmosChatHistoryProvider>(options.ChatHistoryProvider);

        // Act / Assert
        Assert.Throws<ArgumentNullException>("tokenCredential", () =>
            options.WithCosmosDBChatHistoryProviderUsingManagedIdentity("https://cosmos.invalid", "database", "items", null!));
        Assert.Same(existingProvider, options.ChatHistoryProvider);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void CreateCheckpointStore_UsesRequestedContainerFromSuppliedClient(bool generic)
    {
        // Arrange
        var (client, container) = CreateClient();
        var database = new Mock<Database>();
        database.SetupGet(d => d.Id).Returns("database");
        container.SetupGet(c => c.Database).Returns(database.Object);
        container.SetupGet(c => c.Id).Returns("items");

        // Act
        using CosmosCheckpointStore<JsonElement> store = generic
            ? CosmosDBWorkflowExtensions.CreateCheckpointStore<JsonElement>(client.Object, "database", "items")
            : CosmosDBWorkflowExtensions.CreateCheckpointStore(client.Object, "database", "items");

        // Assert
        Assert.Equal("database", store.DatabaseId);
        Assert.Equal("items", store.ContainerId);
        client.Verify(c => c.GetContainer("database", "items"), Times.Once);
    }

    [Theory]
    [InlineData(null, "items", "databaseId")]
    [InlineData("database", " ", "containerId")]
    public void CreateCheckpointStore_RejectsInvalidRoutingBeforeAccessingClient(string? databaseId, string containerId, string parameter)
    {
        // Arrange
        var client = new Mock<CosmosClient>(MockBehavior.Strict);
        const string UnusedConnectionString = "not-a-connection-string";
        const string UnusedEndpoint = "https://cosmos.invalid";
        var credential = Mock.Of<TokenCredential>(MockBehavior.Strict);

        // Act / Assert
        Assert.Throws<ArgumentException>(parameter, () => CosmosDBWorkflowExtensions.CreateCheckpointStore(client.Object, databaseId!, containerId));
        Assert.Throws<ArgumentException>(parameter, () => CosmosDBWorkflowExtensions.CreateCheckpointStore<int>(client.Object, databaseId!, containerId));
        Assert.Throws<ArgumentException>(parameter, () => CosmosDBWorkflowExtensions.CreateCheckpointStore(UnusedConnectionString, databaseId!, containerId));
        Assert.Throws<ArgumentException>(parameter, () => CosmosDBWorkflowExtensions.CreateCheckpointStore<int>(UnusedConnectionString, databaseId!, containerId));
        Assert.Throws<ArgumentException>(parameter, () => CosmosDBWorkflowExtensions.CreateCheckpointStoreUsingManagedIdentity(UnusedEndpoint, databaseId!, containerId, credential));
        Assert.Throws<ArgumentException>(parameter, () => CosmosDBWorkflowExtensions.CreateCheckpointStoreUsingManagedIdentity<int>(UnusedEndpoint, databaseId!, containerId, credential));
    }

    /// <summary>Both checkpoint store variants report the missing authentication input before accessing Cosmos DB.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void CreateCheckpointStore_ReportsMissingAuthenticationInput(bool generic)
    {
        // Arrange
        const string Database = "archive";
        const string Container = "steps";
        const string Endpoint = "https://cosmos.invalid";
        var credential = Mock.Of<TokenCredential>(MockBehavior.Strict);

        // Act
        Action missingConnection = generic
            ? () => CosmosDBWorkflowExtensions.CreateCheckpointStore<int>(" ", Database, Container)
            : () => CosmosDBWorkflowExtensions.CreateCheckpointStore(" ", Database, Container);
        Action missingEndpoint = generic
            ? () => CosmosDBWorkflowExtensions.CreateCheckpointStoreUsingManagedIdentity<int>(" ", Database, Container, credential)
            : () => CosmosDBWorkflowExtensions.CreateCheckpointStoreUsingManagedIdentity(" ", Database, Container, credential);
        Action missingCredential = generic
            ? () => CosmosDBWorkflowExtensions.CreateCheckpointStoreUsingManagedIdentity<int>(Endpoint, Database, Container, null!)
            : () => CosmosDBWorkflowExtensions.CreateCheckpointStoreUsingManagedIdentity(Endpoint, Database, Container, null!);
        Action missingClient = generic
            ? () => CosmosDBWorkflowExtensions.CreateCheckpointStore<int>(cosmosClient: null!, Database, Container)
            : () => CosmosDBWorkflowExtensions.CreateCheckpointStore(cosmosClient: null!, Database, Container);

        // Assert
        Assert.Throws<ArgumentException>("connectionString", missingConnection);
        Assert.Throws<ArgumentException>("accountEndpoint", missingEndpoint);
        Assert.Throws<ArgumentNullException>("tokenCredential", missingCredential);
        Assert.Throws<ArgumentNullException>("cosmosClient", missingClient);
    }

    private static TokenCredential CreateTestCredential()
    {
        var credential = new Mock<TokenCredential>(MockBehavior.Strict);
        credential.Setup(c => c.GetTokenAsync(It.IsAny<TokenRequestContext>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new AccessToken("test-token", DateTimeOffset.UtcNow.AddHours(1)));
        return credential.Object;
    }

    private static (Mock<CosmosClient> Client, Mock<Container> Container) CreateClient()
    {
        var container = new Mock<Container>();
        var client = new Mock<CosmosClient>();
        client.SetupGet(c => c.ClientOptions).Returns(new CosmosClientOptions());
        client.Setup(c => c.GetContainer("database", "items")).Returns(container.Object);
        return (client, container);
    }
}
