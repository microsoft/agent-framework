// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Net;
using System.Reflection;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows;
using Microsoft.Agents.AI.Workflows.Checkpointing;
using Microsoft.Azure.Cosmos;
using Moq;
using Moq.Protected;
using Newtonsoft.Json;
using CheckpointDocument = Microsoft.Agents.AI.Workflows.Checkpointing.CosmosCheckpointStore<System.Text.Json.JsonElement>.CosmosCheckpointDocument;

namespace Microsoft.Agents.AI.CosmosNoSql.UnitTests;

public sealed class CosmosCheckpointStorePersistenceTests
{
    private const string SessionId = "workflow-run";

    [Theory]
    [InlineData(null)]
    [InlineData("previous-step")]
    public async Task CheckpointRoundTrip_PersistsPayloadInSessionPartitionAsync(string? parentId)
    {
        // Arrange
        var (store, _, container) = CreateStore();
        using var storeLifetime = store;
        using var payload = JsonDocument.Parse("""{"step":2,"state":["ready",null]}""");
        var parent = parentId is null ? null : new CheckpointInfo(SessionId, parentId);
        var partition = new PartitionKey(SessionId);
        CheckpointDocument? written = null;
        container.Setup(c => c.CreateItemAsync(It.IsAny<CheckpointDocument>(), partition, null, default))
            .ReturnsAsync((CheckpointDocument document, PartitionKey? _, ItemRequestOptions _, CancellationToken _) =>
            {
                written = document;
                return new CheckpointItemResponse(document);
            });
        container.Setup(c => c.ReadItemAsync<CheckpointDocument>(It.IsAny<string>(), partition, null, default))
            .ReturnsAsync((string id, PartitionKey _, ItemRequestOptions _, CancellationToken _) =>
            {
                Assert.NotNull(written);
                Assert.Equal(written.Id, id);
                return new CheckpointItemResponse(written);
            });

        // Act
        var key = await store.CreateCheckpointAsync(SessionId, payload.RootElement, parent);
        var restored = await store.RetrieveCheckpointAsync(SessionId, key);

        // Assert
        Assert.NotNull(written);
        Assert.Equal(SessionId, key.SessionId);
        Assert.Equal($"{SessionId}_{key.CheckpointId}", written.Id);
        Assert.Equal(SessionId, written.SessionId);
        Assert.Equal(key.CheckpointId, written.CheckpointId);
        Assert.Equal(parentId, written.ParentCheckpointId);
        Assert.Equal(2, restored.GetProperty("step").GetInt32());
        Assert.Equal("ready", restored.GetProperty("state")[0].GetString());
        Assert.Equal(JsonValueKind.Null, restored.GetProperty("state")[1].ValueKind);
        container.Verify(c => c.CreateItemAsync(written, partition, null, default), Times.Once);
        container.Verify(c => c.ReadItemAsync<CheckpointDocument>(written.Id, partition, null, default), Times.Once);
    }

    [Theory]
    [InlineData(HttpStatusCode.NotFound)]
    [InlineData(HttpStatusCode.TooManyRequests)]
    public async Task RetrieveCheckpointAsync_OnlyTranslatesNotFoundAsync(HttpStatusCode status)
    {
        // Arrange
        var (store, _, container) = CreateStore();
        using var storeLifetime = store;
        var key = new CheckpointInfo(SessionId, "missing-step");
        var failure = new CosmosException("Read failed", status, 0, "test-activity", 0);
        container.Setup(c => c.ReadItemAsync<CheckpointDocument>($"{SessionId}_{key.CheckpointId}", new PartitionKey(SessionId), null, default))
            .ThrowsAsync(failure);

        // Act
        var error = await Record.ExceptionAsync(async () => await store.RetrieveCheckpointAsync(SessionId, key));

        // Assert
        if (status == HttpStatusCode.NotFound)
        {
            var notFound = Assert.IsType<InvalidOperationException>(error);
            Assert.Contains(SessionId, notFound.Message, StringComparison.Ordinal);
            Assert.Contains(key.CheckpointId, notFound.Message, StringComparison.Ordinal);
        }
        else
        {
            Assert.Same(failure, error);
        }
    }

    [Theory]
    [InlineData(null)]
    [InlineData("parent-step")]
    public async Task RetrieveIndexAsync_BindsFiltersAndReturnsAllPagesInOrderAsync(string? parentId)
    {
        // Arrange
        var (store, _, container) = CreateStore();
        using var storeLifetime = store;
        var parent = parentId is null ? null : new CheckpointInfo(SessionId, parentId);
        container.Setup(c => c.GetItemQueryIterator<It.IsAnyType>(It.IsAny<QueryDefinition>(), null, null))
            .Returns(new InvocationFunc(invocation =>
                // Adapt the fake pages to the private projection type supplied by the store.
                typeof(CosmosCheckpointStorePersistenceTests)
                    .GetMethod(nameof(CreateIndexFeed), BindingFlags.Static | BindingFlags.NonPublic)!
                    .MakeGenericMethod(invocation.Method.GetGenericArguments())
                    .Invoke(null, null)!));

        // Act
        var results = await store.RetrieveIndexAsync(SessionId, parent);

        // Assert
        Assert.Equal([new CheckpointInfo(SessionId, "first"), new CheckpointInfo(SessionId, "second")], results);
        var query = Assert.IsType<QueryDefinition>(Assert.Single(container.Invocations).Arguments[0]);
        Assert.Contains("c.sessionId = @sessionId", query.QueryText, StringComparison.Ordinal);
        Assert.Contains("ORDER BY c.timestamp ASC", query.QueryText, StringComparison.Ordinal);
        Assert.Equal(SessionId, Assert.Single(query.GetQueryParameters(), p => string.Equals(p.Name, "@sessionId", StringComparison.Ordinal)).Value);
        if (parentId is null)
        {
            Assert.DoesNotContain("parentCheckpointId", query.QueryText, StringComparison.Ordinal);
            Assert.Single(query.GetQueryParameters());
        }
        else
        {
            Assert.Contains("c.parentCheckpointId = @parentCheckpointId", query.QueryText, StringComparison.Ordinal);
            Assert.Equal(parentId, Assert.Single(query.GetQueryParameters(), p => string.Equals(p.Name, "@parentCheckpointId", StringComparison.Ordinal)).Value);
        }
    }

    [Fact]
    public async Task Dispose_DisablesOperationsWithoutDisposingSuppliedClientAsync()
    {
        // Arrange
        var (store, client, container) = CreateStore();
        using var payload = JsonDocument.Parse("{}");
        var key = new CheckpointInfo(SessionId, "step");

        // Act
        store.Dispose();
        store.Dispose();

        // Assert
        await Assert.ThrowsAsync<ObjectDisposedException>(async () => await store.CreateCheckpointAsync(SessionId, payload.RootElement));
        await Assert.ThrowsAsync<ObjectDisposedException>(async () => await store.RetrieveCheckpointAsync(SessionId, key));
        await Assert.ThrowsAsync<ObjectDisposedException>(async () => await store.RetrieveIndexAsync(SessionId));
        Assert.Empty(container.Invocations);
        client.Protected().Verify("Dispose", Times.Never(), new object[] { true });
    }

    private static (CosmosCheckpointStore Store, Mock<CosmosClient> Client, Mock<Container> Container) CreateStore()
    {
        var container = new Mock<Container>(MockBehavior.Strict);
        var client = new Mock<CosmosClient>();
        client.SetupGet(c => c.ClientOptions).Returns(new CosmosClientOptions());
        client.Setup(c => c.GetContainer("database", "checkpoints")).Returns(container.Object);
        return (new CosmosCheckpointStore(client.Object, "database", "checkpoints"), client, container);
    }

    private static FeedIterator<T> CreateIndexFeed<T>() => new IndexFeed<T>(CreateIndexPage<T>("first"), CreateIndexPage<T>("second"));

    private static FeedResponse<T> CreateIndexPage<T>(string checkpointId)
    {
        var rows = JsonConvert.DeserializeObject<List<T>>($$"""[{"sessionId":"{{SessionId}}","checkpointId":"{{checkpointId}}"}]""")!;
        return new IndexPage<T>(rows);
    }

    private sealed class CheckpointItemResponse(CheckpointDocument document) : ItemResponse<CheckpointDocument>
    {
        public override CheckpointDocument Resource => document;
    }

    private sealed class IndexFeed<T>(params FeedResponse<T>[] pages) : FeedIterator<T>
    {
        private readonly Queue<FeedResponse<T>> _pages = new(pages);

        public override bool HasMoreResults => this._pages.Count > 0;

        public override Task<FeedResponse<T>> ReadNextAsync(CancellationToken cancellationToken) =>
            Task.FromResult(this._pages.Dequeue());
    }

    private sealed class IndexPage<T>(IReadOnlyList<T> rows) : FeedResponse<T>
    {
        public override string ContinuationToken => throw new NotSupportedException();
        public override int Count => rows.Count;
        public override string IndexMetrics => throw new NotSupportedException();
        public override Headers Headers => throw new NotSupportedException();
        public override IEnumerable<T> Resource => rows;
        public override HttpStatusCode StatusCode => HttpStatusCode.OK;
        public override CosmosDiagnostics Diagnostics => throw new NotSupportedException();

        public override IEnumerator<T> GetEnumerator() => rows.GetEnumerator();
    }
}
