// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class ApprovalPropagationTests
{
    private static readonly AIAgent s_mockAgent = new Mock<AIAgent>().Object;

    private static AIContextProvider.InvokingContext NewInvokingContext() =>
        new(s_mockAgent, session: null, new AIContext());

    private static ApprovalRequiredAIFunction GatedTool() =>
        new(AIFunctionFactory.Create(() => "ok", name: "gated"));

    [Fact]
    public void ComputeApprovalRequired_AlwaysRequire_ReturnsTrue()
    {
        // Act
        var required = MontyCodeActProvider.ComputeApprovalRequired(
            MontyCodeActApprovalMode.AlwaysRequire,
            tools: []);

        // Assert
        Assert.True(required);
    }

    [Fact]
    public void ComputeApprovalRequired_WithGatedTool_ReturnsTrue()
    {
        // Act
        var required = MontyCodeActProvider.ComputeApprovalRequired(
            MontyCodeActApprovalMode.NeverRequire,
            tools: [GatedTool()]);

        // Assert
        Assert.True(required);
    }

    [Fact]
    public async Task ProvideAIContextAsync_WithGatedTool_WrapsExecuteCodeAsync()
    {
        // Arrange
        using var provider = new MontyCodeActProvider(
            new MontyCodeActProviderOptions { Tools = [GatedTool()] });

        // Act
        var context = await provider.InvokingAsync(NewInvokingContext());

        // Assert
        var function = Assert.IsType<ApprovalRequiredAIFunction>(context!.Tools!.Single());
        Assert.Equal("execute_code", function.Name);
        Assert.Equal("code", Assert.Single(function.JsonSchema.GetProperty("required").EnumerateArray()).GetString());
    }

    [Fact]
    public void UnknownApprovalModeCannotSilentlyDisableApproval()
    {
        // Arrange
        var options = new MontyCodeActProviderOptions { ApprovalMode = (MontyCodeActApprovalMode)(-1) };

        // Act and assert
        Assert.Throws<ArgumentOutOfRangeException>(() => new MontyExecuteCodeFunction(options));
    }

    [Fact]
    public async Task ProvideAIContextAsync_GatedToolAddedLater_WrapsExecuteCodeAsync()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();
        provider.AddTools(GatedTool());

        // Act
        var context = await provider.InvokingAsync(NewInvokingContext());

        // Assert
        _ = Assert.IsType<ApprovalRequiredAIFunction>(context!.Tools!.Single());
    }

    [Fact]
    public void MontyExecuteCodeFunction_WithGatedTool_ExposesApprovalService()
    {
        // Arrange
        var function = new MontyExecuteCodeFunction(
            new MontyCodeActProviderOptions { Tools = [GatedTool()] });

        // Act
        var approval = function.GetService<ApprovalRequiredAIFunction>();

        // Assert
        Assert.NotNull(approval);
        Assert.Same(function, approval.GetService<MontyExecuteCodeFunction>());
        Assert.Same(approval, function.GetService<ApprovalRequiredAIFunction>());
    }

    [Fact]
    public async Task ApprovalUsesOnlyTheEffectiveToolsInEachSnapshotAsync()
    {
        // Arrange
        var plain = AIFunctionFactory.Create(() => "plain", name: "gated");
        var nested = new ApprovalRequiredAIFunction(new MontyExecuteCodeFunction());
        var options = new MontyCodeActProviderOptions { Tools = [GatedTool(), plain, nested] };
        using var provider = new MontyCodeActProvider(options);
        var standalone = new MontyExecuteCodeFunction(options);

        // Act
        var ungated = await provider.InvokingAsync(NewInvokingContext());
        provider.AddTools(GatedTool());
        var gated = await provider.InvokingAsync(NewInvokingContext());
        provider.RemoveTools("gated");

        // Assert
        Assert.Null(standalone.GetService<ApprovalRequiredAIFunction>());
        Assert.IsType<MontyExecuteCodeFunction>(Assert.Single(ungated!.Tools!));
        Assert.IsType<ApprovalRequiredAIFunction>(Assert.Single(gated!.Tools!));
        Assert.Empty(provider.GetTools());
    }

    [Fact]
    public async Task ExplicitApprovalCannotBeDisabledByChangingOptionsAsync()
    {
        // Arrange
        var options = new MontyCodeActProviderOptions { ApprovalMode = MontyCodeActApprovalMode.AlwaysRequire };
        using var provider = new MontyCodeActProvider(options);
        var standalone = new MontyExecuteCodeFunction(options);

        // Act
        options.ApprovalMode = MontyCodeActApprovalMode.NeverRequire;
        var context = await provider.InvokingAsync(NewInvokingContext());

        // Assert
        Assert.IsType<ApprovalRequiredAIFunction>(Assert.Single(context!.Tools!));
        Assert.NotNull(standalone.GetService<ApprovalRequiredAIFunction>());
    }
}
