// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Text.Json;
using Microsoft.Agents.AI.Workflows.Checkpointing;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>Tests the output registrations persisted with workflow checkpoints.</summary>
public sealed class WorkflowInfoOutputSerializationTests
{
    /// <summary>Legacy output lists are rewritten as untagged registrations, and tagged maps retain custom tags.</summary>
    [Theory]
    [InlineData("""["writer","audit"]""", """{"writer":[],"audit":[]}""")]
    [InlineData("""{"writer":["intermediate","reviewed"],"audit":[]}""", """{"writer":["intermediate","reviewed"],"audit":[]}""")]
    [InlineData("null", "{}")]
    public void OutputRegistrations_RoundTripInCurrentMapFormat(string storedOutputs, string expectedOutputs)
    {
        // Arrange
        string json = CreateWorkflowInfoJson(storedOutputs);
        var typeInfo = WorkflowsJsonUtilities.JsonContext.Default.WorkflowInfo;
        using var expected = JsonDocument.Parse(expectedOutputs);

        // Act
        var restored = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(restored);
        using var rewritten = JsonDocument.Parse(JsonSerializer.Serialize(restored, typeInfo));

        // Assert
        var outputMap = rewritten.RootElement.GetProperty("outputExecutorIds");
        Assert.Equal(expected.RootElement.EnumerateObject().Count(), restored.OutputExecutorIds.Count);
        foreach (var registration in expected.RootElement.EnumerateObject())
        {
            string[] tags = registration.Value.EnumerateArray().Select(tag => Assert.IsType<string>(tag.GetString())).ToArray();
            Assert.Equal(tags.OrderBy(tag => tag, StringComparer.Ordinal),
                restored.OutputExecutorIds[registration.Name].Select(tag => tag.Value).OrderBy(tag => tag, StringComparer.Ordinal));
            Assert.Equal(tags.Length, outputMap.GetProperty(registration.Name).GetArrayLength());
            Assert.All(tags, tag => Assert.Contains(outputMap.GetProperty(registration.Name).EnumerateArray(), entry => entry.GetString() == tag));
        }
    }

    /// <summary>Corrupt output registration shapes are reported rather than silently dropping the registrations.</summary>
    [Theory]
    [InlineData("[12]", "Expected a string in legacy outputExecutorIds array")]
    [InlineData("true", "Expected object or array for outputExecutorIds")]
    [InlineData("""{"writer":"intermediate"}""", "Expected array of tags for outputExecutorIds[writer]")]
    [InlineData("""{"writer":[false]}""", "Expected a string tag")]
    public void OutputRegistrations_InvalidShapeReportsTheContract(string storedOutputs, string expectedMessage)
    {
        // Arrange
        string json = CreateWorkflowInfoJson(storedOutputs);
        var typeInfo = WorkflowsJsonUtilities.JsonContext.Default.WorkflowInfo;

        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(json, typeInfo));

        // Assert
        Assert.Equal("$.outputExecutorIds", exception.Path);
        Assert.Contains(expectedMessage, exception.Message, StringComparison.Ordinal);
    }

    /// <summary>A checkpoint only matches a workflow with equivalent output sources and tags.</summary>
    [Theory]
    [InlineData(false, "intermediate", true)]
    [InlineData(true, "intermediate", false)]
    [InlineData(false, "reviewed", false)]
    [InlineData(false, null, false)]
    public void CheckpointCompatibility_RequiresTheSameOutputRegistration(bool changeExecutor, string? tag, bool expectedMatch)
    {
        // Arrange
        var saved = CreateWorkflow(changeExecutor: false, "intermediate").ToWorkflowInfo();
        var current = CreateWorkflow(changeExecutor, tag);

        // Act
        bool matches = saved.IsMatch(current);

        // Assert
        Assert.Equal(expectedMatch, matches);

        static Workflow CreateWorkflow(bool changeExecutor, string? tag)
        {
            Func<string, string> echo = text => text;
            var start = echo.BindAsExecutor("start");
            var finish = echo.BindAsExecutor("finish");
            var builder = new WorkflowBuilder(start).AddEdge(start, finish);
            var output = changeExecutor ? start : finish;
            return (tag is null ? builder.WithOutputFrom(output) : builder.WithOutputFrom(output, new OutputTag(tag))).Build();
        }
    }

    /// <summary>Checkpoint compatibility considers both directions of an external request port.</summary>
    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    public void CheckpointCompatibility_RequiresBothRequestPortTypes(bool changeRequest, bool changeResponse)
    {
        // Arrange
        var saved = CreateWorkflow(RequestPort.Create<string, string>("inventory")).ToWorkflowInfo();
        RequestPort port = changeRequest
            ? RequestPort.Create<int, string>("inventory")
            : changeResponse
                ? RequestPort.Create<string, int>("inventory")
                : RequestPort.Create<string, string>("inventory");

        // Act
        bool matches = saved.IsMatch(CreateWorkflow(port));

        // Assert
        Assert.Equal(!changeRequest && !changeResponse, matches);

        static Workflow CreateWorkflow(RequestPort requestPort)
        {
            Func<object, string> handleResponse = response => response.ToString() ?? string.Empty;
            var finish = handleResponse.BindAsExecutor("inventory-received");
            return new WorkflowBuilder(requestPort).AddEdge(requestPort, finish).Build();
        }
    }

    /// <summary>Checkpoint compatibility depends on the routes, not just the set of named executors.</summary>
    [Theory]
    [InlineData("start", "finish", true)]
    [InlineData("middle", "finish", false)]
    [InlineData("start", "start", false)]
    [InlineData("finish", "middle", false)]
    public void CheckpointCompatibility_RequiresTheSameRoutes(string source, string target, bool expectedMatch)
    {
        // Arrange
        Func<string, string> echo = text => text;
        var start = echo.BindAsExecutor("start");
        var middle = echo.BindAsExecutor("middle");
        var finish = echo.BindAsExecutor("finish");
        var saved = CreateBuilder().AddEdge("start", "finish").Build().ToWorkflowInfo();
        var current = CreateBuilder().AddEdge(source, target).Build();

        // Act
        bool matches = saved.IsMatch(current);

        // Assert
        Assert.Equal(expectedMatch, matches);

        WorkflowBuilder CreateBuilder() =>
            new WorkflowBuilder(start).AddEdge(start, middle).AddEdge(middle, finish);
    }

    private static string CreateWorkflowInfoJson(string outputs) =>
        $$"""{"executors":{},"edges":{},"requestPorts":[],"startExecutorId":"writer","outputExecutorIds":{{outputs}}}""";
}
