// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Copilot;

namespace Microsoft.Agents.AI.Copilot.UnitTests;

[Collection(nameof(FeatureUsageTestGroup))]
public sealed class FeatureUsageActivationTests : IDisposable
{
    public FeatureUsageActivationTests() => FeatureUsageAssert.Reset();

    [Fact]
    public async Task RunAsync_WhenCancelled_ActivatesMicrosoftCopilotAsync()
    {
        // Arrange
        CopilotClient copilotClient = new(new CopilotClientOptions { Mode = CopilotClientMode.CodingAgent });
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, tools: null);
        using var cancellationSource = new CancellationTokenSource();
        cancellationSource.Cancel();

        // Act
        _ = await Assert.ThrowsAnyAsync<OperationCanceledException>(
            () => agent.RunAsync("hello", cancellationToken: cancellationSource.Token));

        // Assert
        FeatureUsageAssert.Marked(75);
    }

    [Fact]
    public async Task RunStreamingAsync_IsColdAndActivatesMicrosoftCopilotAsync()
    {
        // Arrange
        CopilotClient copilotClient = new(new CopilotClientOptions { Mode = CopilotClientMode.CodingAgent });
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, tools: null);
        using var cancellationSource = new CancellationTokenSource();
        cancellationSource.Cancel();

        // Act
        IAsyncEnumerable<AgentResponseUpdate> stream =
            agent.RunStreamingAsync("hello", cancellationToken: cancellationSource.Token);

        // Assert
        Assert.Equal(string.Empty, FeatureUsage.ApplyToUserAgent(string.Empty));
        await using IAsyncEnumerator<AgentResponseUpdate> enumerator = stream.GetAsyncEnumerator();
        _ = await Assert.ThrowsAnyAsync<OperationCanceledException>(
            async () => await enumerator.MoveNextAsync());
        FeatureUsageAssert.Marked(75);
    }

    public void Dispose() => FeatureUsageAssert.Reset();
}
