// Copyright (c) Microsoft. All rights reserved.

using System.Threading.Tasks;
using Moq;

namespace Microsoft.Agents.AI.Hosting.UnitTests;

public class NoopAgentSessionStoreTests
{
    [Fact]
    public async Task DeleteSessionAsync_NoopStore_CompletesAsync()
    {
        // Arrange
        var store = new NoopAgentSessionStore();

        // Act and assert
        await store.DeleteSessionAsync(new Mock<AIAgent>().Object, new AgentSessionStoreKey("any"));
    }
}
