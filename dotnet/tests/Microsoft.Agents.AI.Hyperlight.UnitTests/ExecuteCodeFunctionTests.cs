// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using HyperlightSandbox.Api;
using Microsoft.Agents.AI.Hyperlight.Internal;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hyperlight.UnitTests;

public sealed class ExecuteCodeFunctionTests
{
    [Fact]
    public void StandaloneFunction_CapturesConfiguredCapabilitiesAndExposesApproval()
    {
        // Arrange
        var tool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "ready", name: "get_status"));
        var tools = new List<AIFunction> { null!, tool };
        var mounts = new List<FileMount> { null!, new("host-data.csv", "/input/data.csv") };
        var domains = new List<AllowedDomain> { null!, new("https://example.com", ["GET"]) };
        var options = HyperlightCodeActProviderOptions.CreateForWasm("guest.wasm");
        options.Tools = tools;
        options.FileMounts = mounts;
        options.AllowedDomains = domains;
        options.HostInputDirectory = "host-input";

        // Act
        using var function = new HyperlightExecuteCodeFunction(options);
        tools.Clear();
        mounts.Clear();
        domains.Clear();
        options.HostInputDirectory = null;
        var approval = function.GetService<ApprovalRequiredAIFunction>();

        // Assert
        Assert.Equal(SandboxBackend.Wasm, options.Backend);
        Assert.Equal("guest.wasm", options.ModulePath);
        Assert.Equal("execute_code", function.Name);
        Assert.Contains("get_status", function.Description);
        Assert.Contains("/input/data.csv", function.Description);
        Assert.Contains("read-only at `/input`", function.Description);
        Assert.Contains("https://example.com` [GET]", function.Description);
        Assert.DoesNotContain("host-data.csv", function.Description);
        Assert.DoesNotContain("host-input", function.Description);
        Assert.Contains("call_tool", function.BuildInstructions());
        Assert.DoesNotContain("call_tool", function.BuildInstructions(toolsVisibleToModel: true));
        Assert.NotNull(approval);
        Assert.Same(approval, function.GetService<ApprovalRequiredAIFunction>());
        Assert.Null(function.GetService(typeof(ApprovalRequiredAIFunction), "keyed"));
    }

    [Fact]
    public async Task StandaloneFunction_DisposeTwiceRejectsFurtherUseAsync()
    {
        // Arrange
        using var function = new HyperlightExecuteCodeFunction();
        Assert.Null(function.GetService<ApprovalRequiredAIFunction>());

        // Act
        function.Dispose();
        function.Dispose();

        // Assert
        Assert.Throws<ObjectDisposedException>(() => function.BuildInstructions());
        await Assert.ThrowsAsync<ObjectDisposedException>(async () => await function.InvokeAsync(new AIFunctionArguments()));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ExecuteCodeFunctions_AdvertiseRequiredCodeAndRejectMissingOrBlankInputAsync(bool standalone)
    {
        // Arrange
        using var executor = new SandboxExecutor();
        var options = HyperlightCodeActProviderOptions.CreateForJavaScript();
        using var standaloneFunction = new HyperlightExecuteCodeFunction(options);
        AIFunction function = standalone
            ? standaloneFunction
            : new ExecuteCodeFunction(executor, new SandboxExecutor.RunSnapshot([], [], [], options), "Test function");

        // Act / Assert
        var schema = function.JsonSchema;
        Assert.Equal("string", schema.GetProperty("properties").GetProperty("code").GetProperty("type").GetString());
        Assert.Equal("code", Assert.Single(schema.GetProperty("required").EnumerateArray()).GetString());
        await Assert.ThrowsAsync<ArgumentException>("arguments", async () => await function.InvokeAsync(new AIFunctionArguments()));
        await Assert.ThrowsAsync<ArgumentException>("arguments", async () => await function.InvokeAsync(new AIFunctionArguments { ["code"] = null }));
        await Assert.ThrowsAsync<ArgumentException>("arguments", async () => await function.InvokeAsync(new AIFunctionArguments { ["code"] = " " }));
        using var blankJson = JsonDocument.Parse("\" \"");
        await Assert.ThrowsAsync<ArgumentException>("arguments", async () => await function.InvokeAsync(new AIFunctionArguments { ["code"] = blankJson.RootElement }));

        using var cancellation = new CancellationTokenSource();
        cancellation.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            async () => await function.InvokeAsync(new AIFunctionArguments { ["code"] = 1 }, cancellation.Token));
    }
}
