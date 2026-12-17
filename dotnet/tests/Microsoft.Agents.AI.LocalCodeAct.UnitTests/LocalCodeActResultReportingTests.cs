// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.LocalCodeAct.Internal;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.LocalCodeAct.UnitTests;

/// <summary>Tests output formatting and capture using synthetic process results and readers.</summary>
public sealed class LocalCodeActResultReportingTests
{
    [Theory]
    [InlineData(false, true, "summary", "stderr:\ndiagnostic\n[stderr truncated]")]
    [InlineData(true, false, "summary\n[stdout truncated]", "stderr:\ndiagnostic")]
    public void BuildContents_KeepsChannelOrderAndIndependentTruncation(
        bool stdoutTruncated,
        bool stderrTruncated,
        string expectedStdout,
        string expectedStderr)
    {
        // Arrange
        using var json = JsonDocument.Parse("""{"count":3}""");
        var result = new ProcessBridge.ExecutionResult
        {
            Stdout = "summary",
            Stderr = "diagnostic",
            OutputPresent = true,
            Output = json.RootElement,
            StdoutTruncated = stdoutTruncated,
            StderrTruncated = stderrTruncated,
        };

        // Act
        List<AIContent> contents = BuildContents(result);

        // Assert
        Assert.Collection(
            contents,
            content => Assert.Equal(expectedStdout, Assert.IsType<TextContent>(content).Text),
            content => Assert.Equal(expectedStderr, Assert.IsType<TextContent>(content).Text),
            content => Assert.Equal("result:\n{\"count\":3}", Assert.IsType<TextContent>(content).Text));
    }

    [Theory]
    [InlineData(false, "Code executed successfully without output.")]
    [InlineData(true, "result:\nnull")]
    public void BuildContents_DistinguishesAbsentResultFromJsonNull(bool outputPresent, string expected)
    {
        // Arrange
        using var json = JsonDocument.Parse("null");
        var result = new ProcessBridge.ExecutionResult
        {
            OutputPresent = outputPresent,
            Output = outputPresent ? json.RootElement : null,
        };

        // Act
        List<AIContent> contents = BuildContents(result);

        // Assert
        Assert.Equal(expected, Assert.IsType<TextContent>(Assert.Single(contents)).Text);
    }

    [Fact]
    public async Task ReadCappedAsync_CancellationRetainsOnlyAlreadyReadOutputAsync()
    {
        // Arrange
        const string PartialOutput = "partial";
        using var cts = new CancellationTokenSource();
        var reader = new Mock<StreamReader>(Stream.Null);
        using StreamReader stream = reader.Object;
        reader.Setup(r => r.ReadAsync(It.IsAny<Memory<char>>(), cts.Token))
            .Returns((Memory<char> buffer, CancellationToken token) =>
            {
                if (token.IsCancellationRequested)
                {
                    return ValueTask.FromCanceled<int>(token);
                }

                PartialOutput.AsMemory().CopyTo(buffer);
                cts.Cancel();
                return new ValueTask<int>(PartialOutput.Length);
            });
        var readCapped = GetReportingMethod<Func<StreamReader, int, CancellationToken, Task<(string Text, bool Truncated)>>>(
            typeof(ProcessBridge), "ReadCappedAsync");

        // Act
        (string text, bool truncated) = await readCapped(stream, 32, cts.Token);

        // Assert
        Assert.Equal(PartialOutput, text);
        Assert.False(truncated);
        reader.Verify(r => r.ReadAsync(It.IsAny<Memory<char>>(), cts.Token), Times.Exactly(2));
    }

    private static List<AIContent> BuildContents(ProcessBridge.ExecutionResult result) =>
        GetReportingMethod<Func<ProcessBridge.ExecutionResult, List<AIContent>, List<AIContent>>>(
            typeof(CodeExecutor), "BuildContents")(result, []);

    // Call the private reporting helpers without starting an interpreter or changing the production API.
    private static T GetReportingMethod<T>(Type type, string name) where T : Delegate
    {
        MethodInfo? method = type.GetMethod(name, BindingFlags.NonPublic | BindingFlags.Static);
        Assert.NotNull(method);
        return method.CreateDelegate<T>();
    }
}
