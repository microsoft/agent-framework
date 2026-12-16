// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.InProc;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>
/// Covers creating workflow agents and configuring where they write their checkpoints.
/// </summary>
public class WorkflowHostingExtensionsTests
{
    [Fact]
    public void AsAIAgent_WithOptions_ReadsSettingsAtCreation()
    {
        // Arrange
        Workflow workflow = new ConcurrentWorkflowBuilder(new OrchestrationTestHelpers.DoubleEchoAgent("inner")).Build();
        var options = new WorkflowAgentOptions
        {
            Id = "custom-id",
            Name = "custom-name",
            Description = "Custom description",
            ExecutionEnvironment = InProcessExecution.Concurrent.WithCheckpointing(CheckpointManager.CreateInMemory()),
        };

        // Act
        AIAgent agent = workflow.AsAIAgent(options);
        options.Id = null;
        options.Name = null;
        options.Description = null;
        options.ExecutionEnvironment = null;

        // Assert
        Assert.Equal("custom-id", agent.Id);
        Assert.Equal("custom-name", agent.Name);
        Assert.Equal("Custom description", agent.Description);
        Assert.True(agent.GetService<WorkflowAgentMetadata>()?.UsesOwnCheckpointStorage);
    }

    [Fact]
    public void AsAIAgent_WithNullId_GeneratesAnId()
    {
        // Arrange
        Workflow workflow = new ConcurrentWorkflowBuilder(new OrchestrationTestHelpers.DoubleEchoAgent("inner")).Build();

        // Act
        AIAgent agent = workflow.AsAIAgent(id: null);

        // Assert
        Assert.False(string.IsNullOrEmpty(agent.Id));
    }

    [Fact]
    public void AsAIAgent_NullOptions_Throws()
    {
        // Arrange
        Workflow workflow = new ConcurrentWorkflowBuilder(new OrchestrationTestHelpers.DoubleEchoAgent("inner")).Build();

        // Act & Assert
        Assert.Throws<ArgumentNullException>("options", () => workflow.AsAIAgent(options: null!));
    }

    [Fact]
    public void WithCheckpointing_AgentThatDoesNotHostAWorkflow_IsLeftAlone()
    {
        // Arrange
        AIAgent agent = new OrchestrationTestHelpers.DoubleEchoAgent("plain");

        // Act
        AIAgent result = agent.WithCheckpointing(CheckpointManager.CreateInMemory());

        // Assert
        Assert.Same(agent, result);
    }

    [Fact]
    public void WithCheckpointing_WorkflowAgentWithoutAnExplicitStore_IsRedirected()
    {
        // Arrange
        AIAgent agent = BuildWorkflowAgent(executionEnvironment: null);

        // Act
        AIAgent result = agent.WithCheckpointing(CheckpointManager.CreateInMemory());

        // Assert: a copy is produced, and the original object is not modified.
        Assert.NotSame(agent, result);
        Assert.Equal(agent.Id, result.Id);
        Assert.Equal(agent.Name, result.Name);
        Assert.Equal(agent.Description, result.Description);
    }

    [Fact]
    public void WithCheckpointing_AppliedTwice_StopsAfterTheFirstRedirection()
    {
        // Arrange
        AIAgent agent = BuildWorkflowAgent(executionEnvironment: null);
        AIAgent redirected = agent.WithCheckpointing(CheckpointManager.CreateInMemory());

        // Act
        AIAgent again = redirected.WithCheckpointing(CheckpointManager.CreateInMemory());

        // Assert: the copy already names a checkpoint manager, so it is now the explicit choice.
        Assert.Same(redirected, again);
    }

    [Fact]
    public void WithCheckpointing_CallerAlreadyChoseAStore_DoesNotOverrideIt()
    {
        // Arrange
        InProcessExecutionEnvironment callerChoice = InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory());
        AIAgent agent = BuildWorkflowAgent(callerChoice);

        // Act
        AIAgent result = agent.WithCheckpointing(CheckpointManager.CreateInMemory());

        // Assert
        Assert.Same(agent, result);
    }

    [Fact]
    public void WithCheckpointing_WorkflowAgentBehindAWrapper_IsLeftAlone()
    {
        // Arrange: only the innermost agent could be copied, and returning it alone would throw the
        // wrapper away, so a wrapped workflow agent is deliberately not redirected.
        AIAgent wrapper = new PassThroughAgent(BuildWorkflowAgent(executionEnvironment: null));

        // Act
        AIAgent result = wrapper.WithCheckpointing(CheckpointManager.CreateInMemory());

        // Assert
        Assert.Same(wrapper, result);
    }

    [Fact]
    public void WithCheckpointing_NullArguments_Throw()
    {
        // Arrange
        AIAgent agent = BuildWorkflowAgent(executionEnvironment: null);

        // Act & Assert
        Assert.Throws<ArgumentNullException>(() => ((AIAgent)null!).WithCheckpointing(CheckpointManager.CreateInMemory()));
        Assert.Throws<ArgumentNullException>(() => agent.WithCheckpointing(null!));
    }

    [Fact]
    public void GetService_WorkflowAgent_ExposesItsMetadata()
    {
        // Arrange
        AIAgent agent = BuildWorkflowAgent(executionEnvironment: null);

        // Act
        var metadata = agent.GetService<WorkflowAgentMetadata>();

        // Assert: getting an instance back is what identifies a workflow agent.
        Assert.NotNull(metadata);
        Assert.False(metadata.UsesOwnCheckpointStorage);
    }

    [Fact]
    public void GetService_WorkflowAgent_DoesNotAnswerTheBaseAgentMetadataType()
    {
        // Arrange
        AIAgent agent = BuildWorkflowAgent(executionEnvironment: null);

        // Act & Assert: AIAgentMetadata names the inference service behind an agent, which a
        // workflow does not have, so the agent leaves that question unanswered as it did before.
        Assert.Null(agent.GetService<AIAgentMetadata>());
    }

    [Fact]
    public void GetService_WorkflowAgentWithItsOwnStore_SaysSo()
    {
        // Arrange
        InProcessExecutionEnvironment callerChoice = InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory());
        AIAgent agent = BuildWorkflowAgent(callerChoice);

        // Act
        var metadata = agent.GetService<WorkflowAgentMetadata>();

        // Assert
        Assert.NotNull(metadata);
        Assert.True(metadata.UsesOwnCheckpointStorage);
    }

    [Fact]
    public async Task GetService_WorkflowSession_ExposesCheckpointRecoveryAsync()
    {
        // Arrange
        AIAgent agent = BuildWorkflowAgent(
            InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory()));
        AgentSession session = await agent.CreateSessionAsync();
        WorkflowSessionCheckpointRecovery recovery = session.GetService<WorkflowSessionCheckpointRecovery>()
            ?? throw new InvalidOperationException("Workflow checkpoint recovery was not available.");

        // Act
        bool prepared = recovery.TryPrepare("checkpoint-from-response");

        // Assert
        Assert.True(prepared);
        CheckpointInfo? checkpoint = recovery.CurrentCheckpoint;
        Assert.NotNull(checkpoint);
        Assert.Equal("checkpoint-from-response", checkpoint.CheckpointId);
        Assert.False(string.IsNullOrWhiteSpace(checkpoint.SessionId));
    }

    [Fact]
    public void GetService_NonWorkflowSession_HasNoCheckpointRecovery()
    {
        // Arrange
        var session = new NonWorkflowSession();

        // Act
        WorkflowSessionCheckpointRecovery? recovery =
            session.GetService<WorkflowSessionCheckpointRecovery>();

        // Assert
        Assert.Null(recovery);
    }

    /// <summary>Recovery without an explicit ID requires a saved checkpoint and reuses it when present.</summary>
    [Fact]
    public async Task CheckpointRecovery_UsesTheCurrentCheckpointWhenNoIdIsGivenAsync()
    {
        // Arrange
        AIAgent agent = BuildWorkflowAgent(executionEnvironment: null);
        AgentSession session = await agent.CreateSessionAsync();
        var recovery = session.GetService<WorkflowSessionCheckpointRecovery>();
        Assert.NotNull(recovery);

        // Act
        bool preparedWithoutCheckpoint = recovery.TryPrepare(null);
        bool preparedWithId = recovery.TryPrepare("saved-checkpoint");
        var selectedCheckpoint = recovery.CurrentCheckpoint;
        bool preparedWithCurrentCheckpoint = recovery.TryPrepare(null);

        // Assert
        Assert.False(preparedWithoutCheckpoint);
        Assert.True(preparedWithId);
        Assert.NotNull(selectedCheckpoint);
        Assert.Equal("saved-checkpoint", selectedCheckpoint.CheckpointId);
        Assert.True(preparedWithCurrentCheckpoint);
        Assert.Same(selectedCheckpoint, recovery.CurrentCheckpoint);
    }

    /// <summary>A session with embedded checkpoints cannot silently resume against a different checkpoint store.</summary>
    [Fact]
    public async Task DeserializeSession_RejectsSwitchingFromEmbeddedToExternalCheckpointsAsync()
    {
        // Arrange
        AIAgent original = BuildWorkflowAgent(executionEnvironment: null);
        AgentSession session = await original.CreateSessionAsync();
        var saved = await original.SerializeSessionAsync(session);
        AIAgent redirected = original.WithCheckpointing(CheckpointManager.CreateInMemory());

        // Act
        var error = await Assert.ThrowsAsync<ArgumentException>(async () => await redirected.DeserializeSessionAsync(saved));

        // Assert
        Assert.Equal("executionEnvironment", error.ParamName);
        Assert.Contains("saved with an externalized checkpoint manager", error.Message, StringComparison.Ordinal);
    }

    /// <summary>Restoring a session managed by an external store preserves its checkpoint reference.</summary>
    [Fact]
    public async Task DeserializeSession_PreservesExternalCheckpointReferenceAsync()
    {
        // Arrange
        var environment = InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory());
        AIAgent agent = BuildWorkflowAgent(environment);
        AgentSession session = await agent.CreateSessionAsync();
        var originalRecovery = session.GetService<WorkflowSessionCheckpointRecovery>();
        Assert.NotNull(originalRecovery);
        Assert.True(originalRecovery.TryPrepare("stored-checkpoint"));
        var originalCheckpoint = originalRecovery.CurrentCheckpoint;
        Assert.NotNull(originalCheckpoint);
        var saved = await agent.SerializeSessionAsync(session);

        // Act
        var restored = await agent.DeserializeSessionAsync(saved);

        // Assert
        var restoredRecovery = restored.GetService<WorkflowSessionCheckpointRecovery>();
        Assert.NotNull(restoredRecovery);
        var restoredCheckpoint = restoredRecovery.CurrentCheckpoint;
        Assert.NotNull(restoredCheckpoint);
        Assert.Equal(originalCheckpoint.SessionId, restoredCheckpoint.SessionId);
        Assert.Equal("stored-checkpoint", restoredCheckpoint.CheckpointId);
    }

    [Fact]
    public void GetService_WorkflowAgentBehindAWrapper_IsStillFound()
    {
        // Arrange: detection has to see through middleware, which is why it goes through GetService
        // rather than testing the type of the agent.
        AIAgent wrapper = new PassThroughAgent(BuildWorkflowAgent(executionEnvironment: null));

        // Act
        var metadata = wrapper.GetService<WorkflowAgentMetadata>();

        // Assert
        Assert.NotNull(metadata);
    }

    [Fact]
    public void GetService_AgentThatDoesNotHostAWorkflow_HasNoWorkflowMetadata()
    {
        // Arrange
        AIAgent agent = new OrchestrationTestHelpers.DoubleEchoAgent("plain");

        // Act & Assert
        Assert.Null(agent.GetService<WorkflowAgentMetadata>());
    }

    [Fact]
    public void GetService_WithAServiceKey_ReturnsNothing()
    {
        // Arrange: a key means something this agent knows nothing about, so it must not answer.
        AIAgent agent = BuildWorkflowAgent(executionEnvironment: null);

        // Act & Assert
        Assert.Null(agent.GetService(typeof(WorkflowAgentMetadata), serviceKey: "some-key"));
    }

    private static AIAgent BuildWorkflowAgent(InProcessExecutionEnvironment? executionEnvironment)
    {
        OrchestrationTestHelpers.DoubleEchoAgent inner = new("inner");
        Workflow workflow = new ConcurrentWorkflowBuilder(inner).WithOutputFrom(inner).Build();

        return workflow.AsAIAgent(
            id: "workflow-agent",
            name: "WorkflowAgent",
            description: "A workflow hosted as an agent.",
            executionEnvironment: executionEnvironment);
    }

    private sealed class PassThroughAgent(AIAgent innerAgent) : DelegatingAIAgent(innerAgent);

    private sealed class NonWorkflowSession : AgentSession;
}
