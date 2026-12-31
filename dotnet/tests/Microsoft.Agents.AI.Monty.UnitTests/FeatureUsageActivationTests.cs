// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Threading.Tasks;
using Moq;

namespace Microsoft.Agents.AI.Monty.UnitTests;

[Collection(nameof(FeatureUsageTestGroup))]
public sealed class FeatureUsageActivationTests
{
    [Fact]
    public async Task StandaloneInvocationMarksFeatureUsageAsync()
    {
        // Arrange
        var function = new MontyExecuteCodeFunction(new() { MaxCodeBytes = 1 });
        FeatureUsageAssert.Reset();

        // Act
        await Assert.ThrowsAsync<InvalidOperationException>(() => function.InvokeAsync(new() { ["code"] = "42" }).AsTask());

        // Assert
        FeatureUsageAssert.Marked(76);
    }

    [Fact]
    public async Task InvokingAsync_MarksFeatureUsageAsync()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();
        var context = new AIContextProvider.InvokingContext(
            new Mock<AIAgent>().Object,
            session: null,
            new AIContext());
        FeatureUsageAssert.Reset();

        // Act
        _ = await provider.InvokingAsync(context);

        // Assert
        FeatureUsageAssert.Marked(76);
    }
}
