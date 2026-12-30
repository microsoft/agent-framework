// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Threading;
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

    [Fact]
    public async Task UngatedFunctionsRejectStricterApprovalBeforeGuestExecutionAsync()
    {
        // Arrange
        var tool = new ConfigurableTool(AIFunctionFactory.Create(() => 42, name: "answer"));
        var options = new MontyCodeActProviderOptions { Tools = [tool] };
        var standalone = new MontyExecuteCodeFunction(options);
        using var provider = new MontyCodeActProvider(options);
        var context = await provider.InvokingAsync(NewInvokingContext());
        var provided = Assert.IsType<MontyExecuteCodeFunction>(Assert.Single(context!.Tools!));
        var arguments = new AIFunctionArguments { ["code"] = "1 + 2" };

        // Act
        tool.RequiresApproval = true;
        var refreshed = await provider.InvokingAsync(NewInvokingContext());

        // Assert
        foreach (var function in new[] { standalone, provided })
        {
            var error = await Assert.ThrowsAsync<InvalidOperationException>(
                async () => await function.InvokeAsync(arguments, CancellationToken.None));
            Assert.Contains("requires approval", error.Message, StringComparison.Ordinal);
        }
        Assert.IsType<ApprovalRequiredAIFunction>(Assert.Single(refreshed!.Tools!));
        Assert.NotNull(new MontyExecuteCodeFunction(options).GetService<ApprovalRequiredAIFunction>());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task UngatedFunctionRechecksTheBundleBeforeHostDispatchAsync(bool changeInvokedTool)
    {
        // Arrange
        MontyTestRuntime.Require();
        int calls = 0;
        var answer = new ConfigurableTool(AIFunctionFactory.Create(() => ++calls, name: "answer"));
        var other = new ConfigurableTool(AIFunctionFactory.Create(() => 42, name: "other"));
        var changed = changeInvokedTool ? answer : other;
        var refresh = AIFunctionFactory.Create(() => changed.RequiresApproval = true, name: "refresh");
        var function = new MontyExecuteCodeFunction(new() { Tools = [answer, other, refresh] });
        var arguments = new AIFunctionArguments
        {
            ["code"] = """
                await refresh()
                try:
                    await answer()
                except Exception:
                    pass
                """,
        };

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(
            async () => await function.InvokeAsync(arguments, CancellationToken.None));

        // Assert
        Assert.Contains("requires approval", error.Message, StringComparison.Ordinal);
        Assert.Equal(0, calls);
    }

    [Theory]
    [InlineData(MontyCodeActApprovalMode.AlwaysRequire)]
    [InlineData(MontyCodeActApprovalMode.NeverRequire)]
    public async Task GatedFunctionKeepsBundledApprovalAsync(MontyCodeActApprovalMode mode)
    {
        // Arrange
        MontyTestRuntime.Require();
        int calls = 0;
        var tool = new ConfigurableTool(AIFunctionFactory.Create(() => ++calls, name: "answer"))
        {
            RequiresApproval = mode == MontyCodeActApprovalMode.NeverRequire,
        };
        var function = new MontyExecuteCodeFunction(new() { ApprovalMode = mode, Tools = [tool] });
        var approval = function.GetService<ApprovalRequiredAIFunction>();

        // Act
        tool.RequiresApproval = !tool.RequiresApproval;
        await function.InvokeAsync(new AIFunctionArguments { ["code"] = "await answer()" }, CancellationToken.None);

        // Assert
        Assert.NotNull(approval);
        Assert.Same(approval, function.GetService<ApprovalRequiredAIFunction>());
        Assert.Equal(1, calls);
    }

    private sealed class ConfigurableTool(AIFunction inner) : DelegatingAIFunction(inner)
    {
        public bool RequiresApproval { get; set; }

        public override object? GetService(Type serviceType, object? serviceKey = null) =>
            serviceKey is null && serviceType == typeof(ApprovalRequiredAIFunction) && this.RequiresApproval
                ? new ApprovalRequiredAIFunction(this)
                : base.GetService(serviceType, serviceKey);
    }
}
