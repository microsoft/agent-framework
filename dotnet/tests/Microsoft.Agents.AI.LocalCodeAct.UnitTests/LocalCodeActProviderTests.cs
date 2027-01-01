// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.LocalCodeAct.UnitTests;

public sealed class LocalCodeActProviderTests
{
    private static readonly AIAgent s_mockAgent = new Mock<AIAgent>().Object;

    private static AIContextProvider.InvokingContext NewInvokingContext() =>
        new(s_mockAgent, session: null, new AIContext());

    private static LocalCodeActProviderOptions Options() =>
        new()
        {
            ValidationDisabled = true, // No subprocess will be launched in these tests
        };

    [Fact]
    public async Task ProvideAIContextAsync_ReturnsExecuteCodeToolAndInstructionsAsync()
    {
        using var provider = new LocalCodeActProvider(Environment.ProcessPath!, Options());

        var context = await provider.InvokingAsync(NewInvokingContext());

        Assert.NotNull(context);
        Assert.NotNull(context!.Tools);
        var tools = context.Tools!.ToList();
        Assert.Single(tools);
        var function = Assert.IsAssignableFrom<AIFunction>(tools[0]);
        Assert.Equal("execute_code", function.Name);
        Assert.False(string.IsNullOrWhiteSpace(context.Instructions));
    }

    [Fact]
    public async Task ProvideAIContextAsync_WithParameterizedTool_CarriesHostToolSchemaAsync()
    {
        var tool = AIFunctionFactory.Create((string query) => "ok", name: "lookup");
        var options = Options();
        options.Tools = [tool];
        using var provider = new LocalCodeActProvider("/usr/bin/python3", options);

        var context = await provider.InvokingAsync(NewInvokingContext());
        var function = Assert.IsAssignableFrom<AIFunction>(context!.Tools!.First());

        Assert.Contains("query", function.Description);
    }

    [Fact]
    public async Task ProvideAIContextAsync_WithParameterizedTool_KeepsCodeOnlyInputSchemaAsync()
    {
        var tool = AIFunctionFactory.Create((string query) => "ok", name: "lookup");
        var options = Options();
        options.Tools = [tool];
        using var provider = new LocalCodeActProvider("/usr/bin/python3", options);

        var context = await provider.InvokingAsync(NewInvokingContext());
        var function = Assert.IsAssignableFrom<AIFunction>(context!.Tools!.First());
        var inputSchema = function.JsonSchema.GetRawText();

        Assert.Contains("\"code\"", inputSchema);
        Assert.DoesNotContain("query", inputSchema);
    }

    [Fact]
    public void AddAndRemoveTools_RoundTrips()
    {
        using var provider = new LocalCodeActProvider(Environment.ProcessPath!, Options());

        var tool = new TestTool("ping");
        provider.AddTools(tool);

        Assert.Contains(provider.GetTools(), t => t.Name == "ping");

        provider.RemoveTools("ping");
        Assert.DoesNotContain(provider.GetTools(), t => t.Name == "ping");
    }

    [Fact]
    public void AddAndRemoveFileMounts_RoundTrips()
    {
        using var provider = new LocalCodeActProvider(Environment.ProcessPath!, Options());

        var tempDir = System.IO.Directory.CreateTempSubdirectory("localcodeact-test-").FullName;
        try
        {
            var mount = new FileMount(tempDir, "/app/data");
            provider.AddFileMounts(mount);

            Assert.Contains(provider.GetFileMounts(), m => m.MountPath == "/app/data");

            provider.RemoveFileMounts("/app/data");
            Assert.DoesNotContain(provider.GetFileMounts(), m => m.MountPath == "/app/data");
        }
        finally
        {
            System.IO.Directory.Delete(tempDir, recursive: true);
        }
    }

    [Fact]
    public void Constructor_RegistersConfiguredMountsByNormalizedPath()
    {
        // Arrange
        var options = new LocalCodeActProviderOptions
        {
            FileMounts =
            [
                new FileMount(AppContext.BaseDirectory, "/input//data"),
                new FileMount(AppContext.BaseDirectory, "/input/data", FileMountMode.ReadOnly, writeBytesLimit: 256),
            ],
        };

        // Act
        using var provider = new LocalCodeActProvider(Environment.ProcessPath!, options);

        // Assert
        var mount = Assert.Single(provider.GetFileMounts());
        Assert.Equal("/input/data", mount.MountPath);
        Assert.Equal(FileMountMode.ReadOnly, mount.Mode);
        Assert.Equal(256L, mount.WriteBytesLimit);
    }

    [Fact]
    public void ClearMethods_EmptyState()
    {
        using var provider = new LocalCodeActProvider(Environment.ProcessPath!, Options());

        var tempDir1 = System.IO.Directory.CreateTempSubdirectory("localcodeact-test-").FullName;
        var tempDir2 = System.IO.Directory.CreateTempSubdirectory("localcodeact-test-").FullName;
        try
        {
            provider.AddTools(new TestTool("a"), new TestTool("b"));
            provider.AddFileMounts(new FileMount(tempDir1, "/m/1"), new FileMount(tempDir2, "/m/2"));

            provider.ClearTools();
            provider.ClearFileMounts();

            Assert.Empty(provider.GetTools());
            Assert.Empty(provider.GetFileMounts());
        }
        finally
        {
            System.IO.Directory.Delete(tempDir1, recursive: true);
            System.IO.Directory.Delete(tempDir2, recursive: true);
        }
    }

    private sealed class TestTool : AIFunction
    {
        public TestTool(string name)
        {
            this.Name = name;
        }

        public override string Name { get; }

        public override string Description => "test tool";

        protected override ValueTask<object?> InvokeCoreAsync(AIFunctionArguments arguments, System.Threading.CancellationToken cancellationToken) =>
            new((object?)null);
    }
}
