// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>
/// Tests focused on <see cref="HandoffWorkflowBuilder"/>'s output-designation surface —
/// the Python-aligned defaults applied at <see cref="HandoffWorkflowBuilderCore{TBuilder}.Build"/>
/// when the user has not made explicit designations, and the memoized
/// <c>WithOutputFrom</c> / <c>WithIntermediateOutputFrom</c> replay otherwise.
/// </summary>
#pragma warning disable MAAIW001 // Experimental: HandoffWorkflowBuilder
public class HandoffWorkflowBuilderTests
{
    [Fact]
    public void Test_HandoffWorkflowBuilder_DefaultDesignationsMatchSpec()
    {
        OrchestrationTestHelpers.DoubleEchoAgent coordinator = new("coordinator");
        OrchestrationTestHelpers.DoubleEchoAgent specialist = new("specialist");

        Workflow workflow = AgentWorkflowBuilder
            .CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .Build();

        Dictionary<string, HashSet<OutputTag>> designations = workflow.OutputExecutors;

        Assert.Single(designations, kvp => kvp.Value.Count == 0);
        Assert.Equal(2, designations.Where(kvp => kvp.Value.Contains(OutputTag.Intermediate))?.Count());
    }

    [Fact]
    public void Test_HandoffWorkflowBuilder_ExplicitDesignationsReplaceDefaults()
    {
        OrchestrationTestHelpers.DoubleEchoAgent coordinator = new("coordinator");
        OrchestrationTestHelpers.DoubleEchoAgent specialist = new("specialist");

        Workflow workflow = AgentWorkflowBuilder
            .CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .WithOutputFrom(coordinator)
            .WithIntermediateOutputFrom([specialist])
            .Build();

        Dictionary<string, HashSet<OutputTag>> designations = workflow.OutputExecutors;

        Assert.Equal(2, designations.Count);
        Assert.Single(designations.Values, tags => tags.Count == 0);
        Assert.Single(designations.Values, tags => tags.Contains(OutputTag.Intermediate));
    }

    [Fact]
    public void Test_HandoffWorkflowBuilder_DesignationForNonParticipantThrows()
    {
        OrchestrationTestHelpers.DoubleEchoAgent coordinator = new("coordinator");
        OrchestrationTestHelpers.DoubleEchoAgent specialist = new("specialist");
        OrchestrationTestHelpers.DoubleEchoAgent stranger = new("stranger");

        HandoffWorkflowBuilder builder = AgentWorkflowBuilder
            .CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .WithIntermediateOutputFrom([stranger]);

        void build() => builder.Build();
        Assert.Contains("stranger", Assert.Throws<InvalidOperationException>(build).Message);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Handoffs_RejectTargetWithoutReason(bool explicitHandoff)
    {
        // Arrange
        TestReplayAgent coordinator = new(name: "coordinator");
        TestReplayAgent unnamed = new(id: "unnamed-target");
        HandoffWorkflowBuilder builder = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator);

        // Act and assert
        if (explicitHandoff)
        {
            ArgumentException error = Assert.Throws<ArgumentException>("to", () => builder.WithHandoff(coordinator, unnamed));
            Assert.Contains(unnamed.Id, error.Message);
        }
        else
        {
            builder.AddParticipants(unnamed);
            Assert.Contains(unnamed.Id, Assert.Throws<InvalidOperationException>(() => builder.Build()).Message);
        }
    }

    [Fact]
    public void Handoffs_RejectDuplicateRouteEvenWhenReasonDiffers()
    {
        // Arrange
        TestReplayAgent coordinator = new(name: "coordinator");
        TestReplayAgent specialist = new(name: "specialist");
        HandoffWorkflowBuilder builder = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoffs(coordinator, [specialist]);

        // Act and assert
        InvalidOperationException error = Assert.Throws<InvalidOperationException>(
            () => builder.WithHandoffs([coordinator], specialist, "another reason"));
        Assert.Contains("already been registered", error.Message);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void AutonomousMode_RejectsNonPositiveTurnLimit(bool perAgent)
    {
        // Arrange
        TestReplayAgent coordinator = new(name: "coordinator");
        HandoffWorkflowBuilder builder = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator);

        // Act and assert
        if (perAgent)
        {
            Assert.Throws<ArgumentOutOfRangeException>("agentTurnLimits",
                () => builder.WithAutonomousMode(agentTurnLimits: new Dictionary<AIAgent, int> { [coordinator] = 0 }));
        }
        else
        {
            Assert.Throws<ArgumentOutOfRangeException>("turnLimit", () => builder.WithAutonomousMode(turnLimit: 0));
        }
    }
}
#pragma warning restore MAAIW001
