// Copyright (c) Microsoft. All rights reserved.

using System;
using Microsoft.Agents.AI.Workflows.Execution;
using Microsoft.Agents.AI.Workflows.InProc;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>Tests the diagnostic information recorded for in-process workflow steps.</summary>
public sealed class InProcStepTracerTests
{
    /// <summary>Diagnostics omit empty groups and order executor IDs regardless of activation order.</summary>
    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(true, true)]
    public void ToString_FormatsPopulatedGroupsInOrdinalOrder(bool instantiated, bool activated)
    {
        // Arrange
        InProcStepTracer tracer = new();
        if (instantiated)
        {
            tracer.TraceIntantiated("writer");
            tracer.TraceIntantiated("reader");
        }

        if (activated)
        {
            tracer.TraceActivated("writer");
            tracer.TraceActivated("reader");
        }

        // Act
        string diagnostics = tracer.ToString();

        // Assert
        string[] expected = (instantiated, activated) switch
        {
            (true, true) => ["Instantiated: reader, writer", "Activated: reader, writer"],
            (true, false) => ["Instantiated: reader, writer"],
            (false, true) => ["Activated: reader, writer"],
            _ => []
        };
        Assert.Equal(string.Join(Environment.NewLine, expected), diagnostics);
    }

    /// <summary>Resuming at a checkpoint starts with the next step number and no stale per-step events.</summary>
    [Fact]
    public void Advance_ClearsPreviousStepDiagnosticsAfterReload()
    {
        // Arrange
        InProcStepTracer tracer = new();
        tracer.TraceIntantiated("reader");
        tracer.TraceActivated("reader");
        tracer.TraceStatePublished();
        tracer.Reload(lastStepNumber: 4);

        // Act
        var started = tracer.Advance(new StepContext());
        var completed = tracer.Complete(nextStepHasActions: false, hasPendingRequests: true);

        // Assert
        Assert.Equal(5, started.StepNumber);
        Assert.Equal(started.StepNumber, completed.StepNumber);
        Assert.NotNull(started.StartInfo);
        Assert.Empty(started.StartInfo.SendingExecutors);
        Assert.NotNull(completed.CompletionInfo);
        Assert.Empty(completed.CompletionInfo.InstantiatedExecutors);
        Assert.Empty(completed.CompletionInfo.ActivatedExecutors);
        Assert.False(completed.CompletionInfo.StateUpdated);
        Assert.False(completed.CompletionInfo.HasPendingMessages);
        Assert.True(completed.CompletionInfo.HasPendingRequests);
    }
}
