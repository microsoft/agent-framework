// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.LocalCodeAct.UnitTests;

/// <summary>Tests the LocalCodeAct tool surface without running a subprocess.</summary>
public sealed class LocalCodeActLifecycleTests
{
    [Fact]
    public async Task InvokingAsync_UsesCurrentRegistryWithoutChangingEarlierSnapshotAsync()
    {
        // Arrange
        AIFunction original = CreateTool("Original forecast.");
        AIFunction replacement = CreateTool("Updated forecast.");
        using var provider = new LocalCodeActProvider(Environment.ProcessPath!, CreateOptions([original]));
        var invokingContext = CreateInvokingContext();

        // Act
        AIContext first = await provider.InvokingAsync(invokingContext);
        provider.AddTools(replacement);
        AIContext second = await provider.InvokingAsync(invokingContext);

        // Assert
        Assert.Same(replacement, Assert.Single(provider.GetTools()));
        var firstFunction = Assert.IsAssignableFrom<AIFunction>(Assert.Single(first.Tools!));
        var secondFunction = Assert.IsAssignableFrom<AIFunction>(Assert.Single(second.Tools!));
        Assert.Contains("Original forecast.", firstFunction.Description, StringComparison.Ordinal);
        Assert.DoesNotContain("Updated forecast.", firstFunction.Description, StringComparison.Ordinal);
        Assert.Contains("Updated forecast.", secondFunction.Description, StringComparison.Ordinal);
        Assert.DoesNotContain("Original forecast.", secondFunction.Description, StringComparison.Ordinal);
    }

    [Fact]
    public void StandaloneFunction_KeepsConstructionTimeToolDescription()
    {
        // Arrange
        List<AIFunction> tools = [CreateTool("Original forecast.")];
        var function = new LocalExecuteCodeFunction(Environment.ProcessPath!, CreateOptions(tools));

        // Act
        tools[0] = CreateTool("Updated forecast.");

        // Assert
        Assert.Contains("Original forecast.", function.Description, StringComparison.Ordinal);
        Assert.DoesNotContain("Updated forecast.", function.Description, StringComparison.Ordinal);
    }

    [Fact]
    public async Task DisposedProvider_RejectsRegistryChangesAndNewContextsAsync()
    {
        // Arrange
        AIFunction original = CreateTool("Original forecast.");
        using var provider = new LocalCodeActProvider(Environment.ProcessPath!, CreateOptions([original]));
        var invokingContext = CreateInvokingContext();

        // Act
        provider.Dispose();

        // Assert
        Assert.Throws<ObjectDisposedException>(() => provider.AddTools(CreateTool("Updated forecast.")));
        Assert.Throws<ObjectDisposedException>(() => provider.RemoveTools(original.Name));
        Assert.Throws<ObjectDisposedException>(provider.ClearTools);
        await Assert.ThrowsAsync<ObjectDisposedException>(() => provider.InvokingAsync(invokingContext).AsTask());
        Assert.Same(original, Assert.Single(provider.GetTools()));
    }

    private static AIFunction CreateTool(string description)
    {
        var tool = new Mock<AIFunction>();
        tool.SetupGet(t => t.Name).Returns("forecast");
        tool.SetupGet(t => t.Description).Returns(description);
        return tool.Object;
    }

    private static AIContextProvider.InvokingContext CreateInvokingContext() =>
        new(new Mock<AIAgent>().Object, session: null, new AIContext());

    private static LocalCodeActProviderOptions CreateOptions(IEnumerable<AIFunction> tools) =>
        new()
        {
            Tools = tools,
            RunnerScriptPath = "unused-runner.py",
            ValidatorScriptPath = "unused-validator.py",
        };
}
