// Copyright (c) Microsoft. All rights reserved.

using System.Threading.Tasks;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>Verifies that group-chat manager state can share a workflow scope with host state.</summary>
public sealed class GroupChatCheckpointContextTests
{
    /// <summary>Initializing and clearing manager state leaves a host key with the same name untouched.</summary>
    [Fact]
    public async Task ManagerState_InitializesAndClearsWithoutChangingHostStateAsync()
    {
        // Arrange
        var hostContext = new TestWorkflowContext("group-chat");
        var managerContext = new PrefixingWorkflowContext(hostContext, "manager:");
        const string Scope = "checkpoint";
        const string Key = "cursor";
        await hostContext.QueueStateUpdateAsync(Key, "host-cursor", Scope);

        // Act
        string initialized = await managerContext.ReadOrInitStateAsync(Key, () => "manager-cursor", Scope);
        string existing = await managerContext.ReadOrInitStateAsync(Key, () => "new-cursor", Scope);
        var managerKeys = await managerContext.ReadStateKeysAsync(Scope);
        await managerContext.QueueClearScopeAsync(Scope);

        // Assert
        Assert.Equal("manager-cursor", initialized);
        Assert.Equal(initialized, existing);
        Assert.Equal(Key, Assert.Single(managerKeys));
        Assert.Empty(await managerContext.ReadStateKeysAsync(Scope));
        Assert.Equal("host-cursor", await hostContext.ReadStateAsync<string>(Key, Scope));
    }
}
