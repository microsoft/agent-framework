// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ComponentModel;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Monty.Internal;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class MontyCodeActProviderTests
{
    private static readonly AIAgent s_mockAgent = new Mock<AIAgent>().Object;

    private static AIContextProvider.InvokingContext NewInvokingContext() =>
        new(s_mockAgent, session: null, new AIContext());

    [Fact]
    public async Task ProvideAIContextAsync_ReturnsExecuteCodeToolAndInstructionsAsync()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();

        // Act
        var context = await provider.InvokingAsync(NewInvokingContext());

        // Assert
        Assert.NotNull(context);
        Assert.NotNull(context!.Tools);
        var function = Assert.IsAssignableFrom<AIFunction>(Assert.Single(context.Tools!));
        Assert.Equal("execute_code", function.Name);
        Assert.Contains("Monty", context.Instructions);
        Assert.DoesNotContain("__main__", context.Instructions);
        Assert.DoesNotContain("__main__", function.Description);
    }

    [Fact]
    public void AddAndRemoveTools_RoundTrips()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();
        var tool = AIFunctionFactory.Create(() => "pong", name: "ping");

        // Act
        provider.AddTools(tool);
        var added = provider.GetTools();
        provider.RemoveTools("ping");

        // Assert
        Assert.Contains(added, candidate => candidate.Name == "ping");
        Assert.DoesNotContain(provider.GetTools(), candidate => candidate.Name == "ping");
    }

    [Fact]
    public void AddAndRemoveFileMounts_RoundTrips()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();
        var mount = MontyFileMount.CreateMemory("/workspace");

        // Act
        provider.AddFileMounts(mount);
        var added = provider.GetFileMounts();
        provider.RemoveFileMounts("/workspace");

        // Assert
        Assert.Contains(added, candidate => candidate.MountPath == "/workspace");
        Assert.Empty(provider.GetFileMounts());
    }

    [Fact]
    public void InvalidMountsCannotReplaceAnExistingRegistration()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();
        provider.AddFileMounts(MontyFileMount.CreateMemory("/work", writeBytesLimit: 10));
        var seed = new MontyFile("dir/file", "abc"u8.ToArray());
        var duplicate = new MontyFile(@"dir\file", "xyz"u8.ToArray());

        // Act
        Assert.Throws<ArgumentException>(() => provider.AddFileMounts(new MontyFileMount("host", "/work", MontyFileMountMode.Memory)));
        Assert.Throws<ArgumentOutOfRangeException>(() => provider.AddFileMounts(new MontyFileMount("host", "/work", (MontyFileMountMode)(-1))));
        Assert.Throws<ArgumentException>(() => provider.AddFileMounts(new MontyFileMount(" ", "/work")));
        Assert.Throws<ArgumentException>(() => provider.AddFileMounts(MontyFileMount.CreateMemory("/work", memoryUsageLimit: 0)));
        Assert.Throws<ArgumentException>(() => provider.AddFileMounts(MontyFileMount.CreateMemory("/work", [seed, duplicate])));
        Assert.Throws<ArgumentException>(() => provider.AddFileMounts(MontyFileMount.CreateMemory("/work", [seed], memoryUsageLimit: 2)));

        // Assert
        Assert.Equal(10UL, Assert.Single(provider.GetFileMounts()).WriteBytesLimit);
    }

    [Fact]
    public void InvalidEntriesDoNotPartiallyUpdateRegistrations()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();
        var tool = AIFunctionFactory.Create(() => 1, name: "count_orders");
        provider.AddTools(tool);
        provider.AddFileMounts(MontyFileMount.CreateMemory("/data"));

        // Act
        Assert.Throws<ArgumentNullException>(() => new MontyExecuteCodeFunction(new() { Tools = [null!] }));
        Assert.Throws<ArgumentNullException>(() => provider.AddTools(null!, tool));
        Assert.Throws<ArgumentNullException>(() => provider.RemoveTools(tool.Name, null!));
        Assert.Throws<ArgumentException>(() => provider.RemoveFileMounts("/data", "invalid"));
        Assert.Throws<ArgumentNullException>(() => MontyFileMount.CreateMemory("/data", [null!]));

        // Assert
        Assert.Same(tool, Assert.Single(provider.GetTools()));
        Assert.Equal("/data", Assert.Single(provider.GetFileMounts()).MountPath);
    }

    [Fact]
    public void InvalidDurationsAreRejectedBeforeInvokingTheProvider()
    {
        // Arrange
        var limits = new MontyResourceLimits { MaxFeedDuration = TimeSpan.Zero };
        var options = new MontyCodeActProviderOptions { ResourceLimits = limits };

        // Act and assert
        Assert.Throws<ArgumentOutOfRangeException>(() => new MontyCodeActProvider(options));
        limits.MaxFeedDuration = null;
        limits.MaxTurnDuration = TimeSpan.FromTicks(1);
        Assert.Throws<ArgumentOutOfRangeException>(() => new MontyExecuteCodeFunction(options));
        limits.MaxTurnDuration = null;
        limits.MaxTotalSleepDuration = TimeSpan.FromSeconds(-1);
        Assert.Throws<ArgumentOutOfRangeException>(() => new MontyExecuteCodeFunction(options));
    }

    [Theory]
    [InlineData(32, 0, 0)]
    [InlineData(1024, 2048, 0)]
    [InlineData(1024, 640, 0)]
    [InlineData(1024, 0, 1024)]
    public async Task OversizedFramesFailBeforeNativeResolutionAsync(int limit, int seedLength, int sourceLength)
    {
        // Arrange
        var function = new MontyExecuteCodeFunction(new()
        {
            MontyExecutablePath = "invalid-relative-path",
            MaxProtocolFrameBytes = limit,
            FileMounts = [MontyFileMount.CreateMemory("/data", [new MontyFile("seed", new byte[seedLength])])],
        });

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() =>
            function.InvokeAsync(new() { ["code"] = "1" + new string(' ', sourceLength) }).AsTask());

        // Assert
        Assert.Contains("frame", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void CaseInsensitiveHostBoundariesRejectNestedHostParentsOnly()
    {
        // Arrange
        var host = new MontyFileMount("host", "/data");
        var memory = MontyFileMount.CreateMemory("/data/private");

        // Act and assert
        Assert.Throws<ArgumentException>(() => MontyFileMountHelper.ValidateHostMountBoundaries([memory, host]));
        Assert.Throws<ArgumentException>(() => MontyFileMountHelper.ValidateHostMountBoundaries([host, MontyFileMount.CreateMemory("/DATA/private")]));
        Assert.Throws<ArgumentException>(() => MontyFileMountHelper.ValidateHostMountBoundaries([new MontyFileMount("host", "/"), memory]));
        MontyFileMountHelper.ValidateHostMountBoundaries([host, MontyFileMount.CreateMemory("/database")]);
        MontyFileMountHelper.ValidateHostMountBoundaries([MontyFileMount.CreateMemory("/"), host]);
    }

    [Fact]
    public void WorkspaceRootDoesNotCreateMissingHostDirectories()
    {
        // Arrange
        var path = Path.Combine(Path.GetTempPath(), Path.GetRandomFileName());
        var options = new MontyCodeActProviderOptions { WorkspaceRoot = path };

        // Act
        if (OperatingSystem.IsWindows())
        {
            Assert.Throws<PlatformNotSupportedException>(() => new MontyExecuteCodeFunction(options));
        }
        else
        {
            Assert.Throws<DirectoryNotFoundException>(() => new MontyExecuteCodeFunction(options));
        }

        // Assert
        Assert.False(Directory.Exists(path));
    }

    [Fact]
    public async Task ProviderSnapshotsToolsForEachRunAsync()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();
        provider.AddTools(AIFunctionFactory.Create(() => "one", name: "first"));

        // Act
        var first = await provider.InvokingAsync(NewInvokingContext());
        provider.ClearTools();
        provider.AddTools(AIFunctionFactory.Create(() => "two", name: "second"));
        var second = await provider.InvokingAsync(NewInvokingContext());

        // Assert
        var firstDescription = Assert.IsAssignableFrom<AIFunction>(first!.Tools!.Single()).Description;
        var secondDescription = Assert.IsAssignableFrom<AIFunction>(second!.Tools!.Single()).Description;
        Assert.Contains("first", firstDescription);
        Assert.DoesNotContain("second", firstDescription);
        Assert.Contains("second", secondDescription);
        Assert.DoesNotContain("first", secondDescription);
    }

    [Fact]
    public void ToolDescription_ListsTypedParametersAndFallbackNames()
    {
        // Arrange
        var tool = AIFunctionFactory.Create(
            (int quantity, [Description("Receipt title")] string? title) => title + quantity,
            name: "order", description: "Place an order.");
        var fallback = AIFunctionFactory.Create(() => 42, name: "not-direct");

        // Act
        var function = new MontyExecuteCodeFunction(new() { Tools = [tool, fallback] });

        // Assert
        Assert.Contains("order(quantity: int, title: str | None)", function.Description);
        Assert.Contains("Place an order.", function.Description);
        Assert.Contains("title description: Receipt title", function.Description);
        Assert.Contains("`not-direct` (use call_tool)", function.Description);
    }

    [Fact]
    public void ToolDescription_SelectsFullSchemasAndReservesGuestNames()
    {
        // Arrange
        var full = AIFunctionFactory.Create((int value) => value, name: "order");
        var reserved = AIFunctionFactory.Create((string value) => value, name: "open");
        var keyword = AIFunctionFactory.Create(() => 2, name: "class");

        // Act
        var function = new MontyExecuteCodeFunction(new()
        {
            Tools = [full, reserved, keyword],
            UseFullToolSchema = tool => ReferenceEquals(tool, full),
        });

        // Assert
        Assert.Contains(full.JsonSchema.GetRawText(), function.Description);
        Assert.Contains("`open` (use call_tool) Parameters: value: str", function.Description);
        Assert.Contains("`class` (use call_tool)", function.Description);
    }

    [Theory]
    [InlineData("""{"properties":{},"additionalProperties":true}""")]
    [InlineData("""{"properties":{},"additionalProperties":{"type":"integer"}}""")]
    [InlineData("""{"properties":{"x":{},"x":{}},"required":[42,"x"]}""")]
    public void FlexibleSchemasUseKeywordStubsAndShowTheWholeSchema(string schema)
    {
        // Arrange
        var tool = new SchemaFunction(JsonElement.Parse(schema));

        // Act
        var function = new MontyExecuteCodeFunction(new() { Tools = [tool] });
        var stubs = InstructionBuilder.BuildTypeStubs([tool]);

        // Assert
        Assert.Contains(schema, function.Description, StringComparison.Ordinal);
        Assert.Contains("async def order(**kwargs: Any)", stubs, StringComparison.Ordinal);
    }

    private sealed class SchemaFunction(JsonElement schema)
        : DelegatingAIFunction(AIFunctionFactory.Create(() => 42, name: "order"))
    {
        public override JsonElement JsonSchema => schema;
    }

    [Fact]
    public async Task ReplacingAMountKeepsTheWorkingDirectoryAndEarlierSnapshotsAsync()
    {
        // Arrange
        using var provider = new MontyCodeActProvider();
        provider.AddFileMounts(MontyFileMount.CreateMemory("/first"), MontyFileMount.CreateMemory("/other"));
        var before = await provider.InvokingAsync(NewInvokingContext());

        // Act
        provider.AddFileMounts(MontyFileMount.CreateMemory("/first//", writeBytesLimit: 17, captureWrites: false));
        var after = await provider.InvokingAsync(NewInvokingContext());
        provider.ClearFileMounts();

        // Assert
        var description = Assert.Single(after!.Tools!).Description;
        Assert.Contains("working directory: `/first`", description);
        Assert.Contains("`/first` (Memory, write limit 17 bytes)", description);
        Assert.DoesNotContain("write limit 17", Assert.Single(before!.Tools!).Description);
        Assert.Empty(provider.GetFileMounts());
    }

    [Theory]
    [InlineData(" ", "file")]
    [InlineData("not/absolute", "file")]
    [InlineData("/input/..", "file")]
    [InlineData("/input", " ")]
    [InlineData("/input", "/absolute")]
    [InlineData("/input", "outside/../file")]
    [InlineData("/input", "outside\\..\\file")]
    public void InvalidMountOrInitialFilePathsAreRejectedAtRegistration(string path, string file)
    {
        // Arrange
        using var provider = new MontyCodeActProvider();

        // Act
        Assert.Throws<ArgumentException>(() => provider.AddFileMounts(MontyFileMount.CreateMemory("/ok"),
            MontyFileMount.CreateMemory(path, [new MontyFile(file, ReadOnlyMemory<byte>.Empty)])));

        // Assert
        Assert.Empty(provider.GetFileMounts());
    }
}
