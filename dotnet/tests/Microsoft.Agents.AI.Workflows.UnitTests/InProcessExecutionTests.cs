// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.InProc;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>
/// Tests for InProcessExecution to verify streaming and non-streaming execution behavior.
/// </summary>
public class InProcessExecutionTests
{
    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task FailedSuperStep_DiscardsPendingStateAsync(bool checkpointing, bool cancel)
    {
        // Arrange
        using CancellationTokenSource cancellation = new();
        PendingStateExecutor executor = new(cancel ? cancellation : null);
        Workflow workflow = new WorkflowBuilder(executor).Build();
        InProcessExecutionEnvironment environment = checkpointing
            ? InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory())
            : InProcessExecution.Lockstep;
        await using Run run = await environment.RunAsync(workflow, 0);
        Assert.Null(executor.ObservedState);

        // Act
        await run.ResumeAsync(cancellation.Token, 1);
        await run.ResumeAsync(default, 2);

        // Assert
        Assert.Equal(0, executor.ObservedState);
        await run.ResumeAsync(default, 3);
        Assert.Equal(2, executor.ObservedState);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task FailedSuperStep_AllowsCheckpointRestoreAsync(bool cancel)
    {
        // Arrange
        using CancellationTokenSource cancellation = new();
        PendingStateExecutor executor = new(cancel ? cancellation : null);
        Workflow workflow = new WorkflowBuilder(executor).Build();
        InProcessExecutionEnvironment environment = InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory());
        await using Run run = await environment.RunAsync(workflow, 0);
        CheckpointInfo checkpoint = Assert.Single(run.Checkpoints);

        // Act
        await run.ResumeAsync(cancellation.Token, 1);
        await run.RestoreCheckpointAsync(checkpoint);
        await run.ResumeAsync(default, 2);

        // Assert
        Assert.Equal(0, executor.ObservedState);
    }

    private sealed class PendingStateExecutor(CancellationTokenSource? cancellation) : Executor<int>("stateful"), IResettableExecutor
    {
        public int? ObservedState { get; private set; }

        public ValueTask ResetAsync() => default;

        public override async ValueTask HandleAsync(int message, IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            this.ObservedState = await context.ReadStateAsync<int?>("value", cancellationToken: cancellationToken);
            await context.QueueStateUpdateAsync("value", message, cancellationToken: cancellationToken);
            if (message == 1)
            {
                cancellation?.Cancel();
                cancellationToken.ThrowIfCancellationRequested();
                throw new InvalidOperationException("The superstep failed after queuing state.");
            }
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task CancelledSuperStep_ReturningHandlerDiscardsStateAsync(bool checkpointing)
    {
        // Arrange
        using CancellationTokenSource cancellation = new();
        SuperstepStateExecutor executor = new("start", cancellation) { CancelWithoutThrowing = true };
        Workflow workflow = new WorkflowBuilder(executor).Build();
        InProcessExecutionEnvironment environment = checkpointing
            ? InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory())
            : InProcessExecution.Lockstep;
        await using Run run = await environment.RunAsync(workflow, 0);

        // Act
        await run.ResumeAsync(cancellation.Token, 1);
        await run.ResumeAsync(default, 2);

        // Assert
        Assert.Equal(0, executor.ObservedState);
        if (checkpointing)
        {
            Assert.Equal(2, run.Checkpoints.Count);
        }
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task FailedSuperStep_DiscardsDownstreamMessagesAsync(bool checkpointing, bool cancel)
    {
        // Arrange
        using CancellationTokenSource cancellation = new();
        SuperstepStateExecutor source = new("source", cancel ? cancellation : null) { ForwardMessages = true };
        List<int> deliveries = [];
        Func<int, int> collect = message => { deliveries.Add(message); return message; };
        var target = collect.BindAsExecutor("target");
        Workflow workflow = new WorkflowBuilder(source).AddEdge(source, target).Build();
        InProcessExecutionEnvironment environment = checkpointing
            ? InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory())
            : InProcessExecution.Lockstep;
        await using Run run = await environment.RunAsync(workflow, 0);
        Assert.Equal([0], deliveries);

        // Act
        await run.ResumeAsync(cancellation.Token, 1);
        await run.ResumeAsync(default, 2);

        // Assert
        Assert.Equal([0, 2], deliveries);
    }

    [Theory]
    [InlineData(0, false)]
    [InlineData(0, true)]
    [InlineData(1, false)]
    [InlineData(1, true)]
    [InlineData(2, false)]
    [InlineData(2, true)]
    public async Task FailedSuperStep_PreservesSuccessfulLifecycleStateAsync(int lifecycle, bool cancel)
    {
        // Arrange
        using CancellationTokenSource cancellation = new();
        SuperstepStateExecutor executor = new("stateful", cancel ? cancellation : null);
        WorkflowBuilder builder;
        if (lifecycle == 1)
        {
            SuperstepStateExecutor start = new("start", cancel ? cancellation : null) { ForwardMessages = true };
            builder = new WorkflowBuilder(start).AddEdge(start, executor);
        }
        else
        {
            builder = new WorkflowBuilder(executor);
        }
        Workflow workflow = builder.Build();
        InProcessExecutionEnvironment environment = InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory());
        await using Run run = await environment.RunAsync(workflow, lifecycle == 2 ? 0 : 1, cancellationToken: cancellation.Token);
        if (lifecycle == 2)
        {
            await run.RestoreCheckpointAsync(run.Checkpoints[0]);
            await run.ResumeAsync(cancellation.Token, 1);
        }

        // Act
        await run.ResumeAsync(default, 2);

        // Assert
        Assert.Equal(lifecycle == 2 ? 43 : 42, executor.ObservedState);
        Assert.Equal(1, executor.Initializations);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task CancelledSuperStep_HookDiscardsStateAndAllowsRestoreAsync(bool checkpointHook, bool returnNormally)
    {
        // Arrange
        using CancellationTokenSource cancellation = new();
        SuperstepStateExecutor executor = new("stateful", cancellation)
        {
            CancelInCheckpointHook = checkpointHook,
            CancelWithoutThrowing = returnNormally
        };
        Workflow workflow = new WorkflowBuilder(executor).Build();
        InProcessExecutionEnvironment environment = InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory());
        await using Run run = await environment.RunAsync(workflow, 0);
        CheckpointInfo checkpoint = Assert.Single(run.Checkpoints);
        executor.CancelInHook = true;

        // Act
        await run.ResumeAsync(cancellation.Token, 2);
        Assert.Equal(checkpoint, Assert.Single(run.Checkpoints));
        executor.CancelInHook = false;
        await run.ResumeAsync(default, 3);

        // Assert: only the general failure path reports a workflow error.
        Assert.DoesNotContain(run.OutgoingEvents, e => e is WorkflowErrorEvent);
        Assert.Equal(0, executor.ObservedState);
        await run.RestoreCheckpointAsync(checkpoint);
        await run.ResumeAsync(default, 4);
        Assert.Equal(43, executor.ObservedState);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task FailedSuperStep_ConflictingLifecycleStateIsReportedAndDiscardedAsync(bool handlerFails, bool restore)
    {
        // Arrange: the first input commits state; the trigger initializes two executors whose lifecycle
        // writes conflict on a shared key.
        ConflictRoutingExecutor start = new(handlerFails);
        ConflictingInitExecutor first = new("first", 1);
        ConflictingInitExecutor second = new("second", 2);
        Workflow workflow = new WorkflowBuilder(start).AddFanOutEdge(start, [first, second]).Build();
        InProcessExecutionEnvironment environment = InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory());
        await using Run run = await environment.RunAsync(workflow, 1);
        CheckpointInfo committed = Assert.Single(run.Checkpoints);
        Assert.DoesNotContain(run.NewEvents, e => e is WorkflowErrorEvent);

        // Act
        await run.ResumeAsync(default, ConflictRoutingExecutor.Trigger);
        List<Exception?> errors = run.NewEvents.OfType<WorkflowErrorEvent>().Select(e => e.Exception).ToList();

        // Assert: a failing handler skips step publication, so only cleanup publishes the conflicting writes.
        // Otherwise step publication fails first and cleanup reports the conflict again for the retained writes.
        Assert.Equal(2, errors.Count);
        if (handlerFails)
        {
            TargetInvocationException handlerError = Assert.IsType<TargetInvocationException>(errors[0]);
            Assert.Equal(ConflictRoutingExecutor.FailureMessage, handlerError.InnerException?.Message);
        }
        else
        {
            AssertConflict(errors[0]);
        }
        AssertConflict(errors[1]);
        Assert.Equal(committed, Assert.Single(run.Checkpoints));
        Assert.Equal(0, first.Deliveries + second.Deliveries);

        // Act: restore immediately, or continue on the live run.
        if (restore)
        {
            await run.RestoreCheckpointAsync(committed);
        }
        await run.ResumeAsync(default, 2);
        await run.ResumeAsync(default, 3);

        // Assert: committed state survived the failure and a later write is published.
        Assert.DoesNotContain(run.NewEvents, e => e is WorkflowErrorEvent);
        Assert.Equal([null, 1, 1, 2], start.ObservedCommitted);

        static void AssertConflict(Exception? error)
        {
            InvalidOperationException conflict = Assert.IsType<InvalidOperationException>(error);
            Assert.Equal("Expected exactly one update for key 'value'.", conflict.Message);
        }
    }

    private sealed class ConflictRoutingExecutor(bool failAfterRouting) : Executor<int>("start"), IResettableExecutor
    {
        public const int Trigger = 10;
        public const string FailureMessage = "Failure after routing to conflicting initializers.";

        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder)
            => base.ConfigureProtocol(protocolBuilder).SendsMessage<int>();

        public List<int?> ObservedCommitted { get; } = [];

        public ValueTask ResetAsync() => default;

        public override async ValueTask HandleAsync(int message, IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            this.ObservedCommitted.Add(await context.ReadStateAsync<int?>("committed", cancellationToken: cancellationToken));
            if (message != Trigger)
            {
                await context.QueueStateUpdateAsync("committed", message, cancellationToken: cancellationToken);
                return;
            }

            await context.SendMessageAsync(message, cancellationToken: cancellationToken);
            if (failAfterRouting)
            {
                throw new InvalidOperationException(FailureMessage);
            }
        }
    }

    private sealed class ConflictingInitExecutor(string id, int value) : Executor<int>(id), IResettableExecutor
    {
        public int Deliveries { get; private set; }

        public ValueTask ResetAsync() => default;

        protected internal override ValueTask InitializeAsync(IWorkflowContext context, CancellationToken cancellationToken = default)
            => context.QueueStateUpdateAsync("value", value, "shared", cancellationToken);

        public override ValueTask HandleAsync(int message, IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            this.Deliveries++;
            return default;
        }
    }

    [Fact]
    public async Task ConcurrentRoutes_InitializeColdTargetOnceAsync()
    {
        // Arrange: two routes reach the same cold target in one superstep. The first initialization
        // blocks until the other route has requested the target, so both requests overlap it.
        using ManualResetEventSlim routeRequested = new();
        ColdTargetExecutor target = new(routeRequested);
        Func<int, int> forward = message => message;
        var start = forward.BindAsExecutor("start");
        ConcurrentRouteExecutor left = new("left", routeRequested);
        ConcurrentRouteExecutor right = new("right", routeRequested);
        Workflow workflow = new WorkflowBuilder(start)
            .AddFanOutEdge(start, [left, right])
            .AddEdge(left, target)
            .AddEdge(right, target)
            .Build();

        // Act
        await using Run run = await InProcessExecution.Lockstep.RunAsync(workflow, 1);

        // Assert
        Assert.True(target.OverlappedRoute);
        Assert.Equal(1, target.Initializations);
        Assert.Equal(2, target.Deliveries);
        Assert.DoesNotContain(run.OutgoingEvents, e => e is WorkflowErrorEvent);
    }

    private sealed class ConcurrentRouteExecutor(string id, ManualResetEventSlim routeRequested) : Executor<int>(id), IResettableExecutor
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder)
            => base.ConfigureProtocol(protocolBuilder).SendsMessage<int>();

        public ValueTask ResetAsync() => default;

        // Route from a thread-pool thread so one route can block in initialization while the other proceeds.
        public override ValueTask HandleAsync(int message, IWorkflowContext context, CancellationToken cancellationToken = default)
            => new(Task.Run(() => this.RouteAsync(message, context, cancellationToken), cancellationToken));

        private async Task RouteAsync(int message, IWorkflowContext context, CancellationToken cancellationToken)
        {
            // The first route is blocked inside the target's initialization until this signal, so only the
            // other route can set it, and only after it has requested the target.
            ValueTask send = context.SendMessageAsync(message, cancellationToken: cancellationToken);
            routeRequested.Set();
            await send;
        }
    }

    private sealed class ColdTargetExecutor(ManualResetEventSlim routeRequested) : Executor<int>("target"), IResettableExecutor
    {
        private int _initializations;
        private int _deliveries;

        public int Initializations => Volatile.Read(ref this._initializations);
        public int Deliveries => Volatile.Read(ref this._deliveries);
        public bool OverlappedRoute { get; private set; }

        public ValueTask ResetAsync() => default;

        protected internal override ValueTask InitializeAsync(IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            if (Interlocked.Increment(ref this._initializations) == 1)
            {
                this.OverlappedRoute = routeRequested.Wait(TimeSpan.FromSeconds(30), cancellationToken);
            }

            return context.QueueStateUpdateAsync("value", 42, cancellationToken: cancellationToken);
        }

        public override ValueTask HandleAsync(int message, IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            Interlocked.Increment(ref this._deliveries);
            return default;
        }
    }

    private sealed class SuperstepStateExecutor(string id, CancellationTokenSource? cancellation) : Executor<int>(id), IResettableExecutor
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder)
            => base.ConfigureProtocol(protocolBuilder).SendsMessage<int>();

        public bool CancelWithoutThrowing { get; init; }
        public bool ForwardMessages { get; init; }
        public bool CancelInCheckpointHook { get; init; }
        public bool CancelInHook { get; set; }
        public int? ObservedState { get; private set; }
        public int Initializations { get; private set; }

        public ValueTask ResetAsync() => default;

        protected internal override ValueTask InitializeAsync(IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            this.Initializations++;
            return context.QueueStateUpdateAsync("value", 42, cancellationToken: cancellationToken);
        }

        protected internal override ValueTask OnCheckpointRestoredAsync(IWorkflowContext context, CancellationToken cancellationToken = default)
            => context.QueueStateUpdateAsync("value", 43, cancellationToken: cancellationToken);

        protected internal override ValueTask OnMessageDeliveryStartingAsync(IWorkflowContext context, CancellationToken cancellationToken = default)
            => this.CancelInHook && !this.CancelInCheckpointHook ? this.CancelHookAsync(context, cancellationToken) : default;

        protected internal override ValueTask OnCheckpointingAsync(IWorkflowContext context, CancellationToken cancellationToken = default)
            => this.CancelInHook && this.CancelInCheckpointHook ? this.CancelHookAsync(context, cancellationToken) : default;

        private async ValueTask CancelHookAsync(IWorkflowContext context, CancellationToken cancellationToken)
        {
            await context.QueueStateUpdateAsync("value", -1, cancellationToken: cancellationToken);
            cancellation!.Cancel();
            if (!this.CancelWithoutThrowing)
            {
                cancellationToken.ThrowIfCancellationRequested();
            }
        }

        public override async ValueTask HandleAsync(int message, IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            this.ObservedState = await context.ReadStateAsync<int?>("value", cancellationToken: cancellationToken);
            await context.QueueStateUpdateAsync("value", message, cancellationToken: cancellationToken);
            if (this.ForwardMessages)
            {
                await context.SendMessageAsync(message, cancellationToken: cancellationToken);
            }
            if (message == 1)
            {
                cancellation?.Cancel();
                if (this.CancelWithoutThrowing)
                {
                    return;
                }
                cancellationToken.ThrowIfCancellationRequested();
                throw new InvalidOperationException("Failure after state and message writes.");
            }
        }
    }

    /// <summary>
    /// The non-streaming version (RunAsync) should execute the workflow and produce events,
    /// similar to the streaming version (StreamAsync + TrySendMessageAsync).
    /// </summary>
    [Fact]
    public async Task RunAsyncShouldExecuteWorkflowAsync()
    {
        // Arrange: Create a simple agent that responds to messages
        var agent = new SimpleTestAgent("test-agent");
        var workflow = AgentWorkflowBuilder.BuildSequential(agent);
        var inputMessage = new ChatMessage(ChatRole.User, "Hello");

        // Act: Execute using non-streaming RunAsync
        Run run = await InProcessExecution.RunAsync(workflow, new List<ChatMessage> { inputMessage });

        // Assert: The workflow should have executed and produced events
        RunStatus status = await run.GetStatusAsync();
        Assert.Equal(RunStatus.Idle, status);

        // The run should have events (at minimum, a WorkflowOutputEvent)
        Assert.NotEmpty(run.OutgoingEvents);

        // Check that we have an agent execution event
        var agentEvents = run.OutgoingEvents.OfType<AgentResponseUpdateEvent>().ToList();
        Assert.NotEmpty(agentEvents);

        // Check that we have output events
        var outputEvents = run.OutgoingEvents.OfType<WorkflowOutputEvent>().ToList();
        Assert.NotEmpty(outputEvents);
    }

    /// <summary>
    /// This test shows that the streaming version works correctly when TurnToken is sent following a message.
    /// </summary>
    [Fact]
    public async Task StreamAsyncWithTurnTokenShouldExecuteWorkflowAsync()
    {
        // Arrange: Create a simple agent that responds to messages
        var agent = new SimpleTestAgent("test-agent");
        var workflow = AgentWorkflowBuilder.BuildSequential(agent);
        var inputMessage = new ChatMessage(ChatRole.User, "Hello");

        // Act: Execute using streaming version with TurnToken
        await using StreamingRun run = await InProcessExecution.RunStreamingAsync(workflow, new List<ChatMessage> { inputMessage });

        // Send TurnToken to actually trigger execution (this is the key step)
        bool messageSent = await run.TrySendMessageAsync(new TurnToken(emitEvents: true));
        Assert.True(messageSent);

        // Collect events
        List<WorkflowEvent> events = [];
        await foreach (WorkflowEvent evt in run.WatchStreamAsync())
        {
            events.Add(evt);
        }

        // Assert: The workflow should have executed and produced events
        RunStatus status = await run.GetStatusAsync();
        Assert.Equal(RunStatus.Idle, status);

        Assert.NotEmpty(events);

        // Check that we have agent execution events
        var agentEvents = events.OfType<AgentResponseUpdateEvent>().ToList();
        Assert.NotEmpty(agentEvents);

        // Check that we have output events
        var outputEvents = events.OfType<WorkflowOutputEvent>().ToList();
        Assert.NotEmpty(outputEvents);
    }

    /// <summary>
    /// This test compares the behavior of RunAsync vs StreamAsync to highlight the difference.
    /// Both should produce similar results, but as of issue #1315, RunAsync fails to execute.
    /// </summary>
    [Fact]
    public async Task RunAsyncAndStreamAsyncShouldProduceSimilarResultsAsync()
    {
        // Arrange: Create the same workflow for both tests
        var agent1 = new SimpleTestAgent("test-agent-1");
        var workflow1 = AgentWorkflowBuilder.BuildSequential(agent1);

        var agent2 = new SimpleTestAgent("test-agent-2");
        var workflow2 = AgentWorkflowBuilder.BuildSequential(agent2);

        var inputMessage = new ChatMessage(ChatRole.User, "Test message");

        // Act 1: Execute using RunAsync (non-streaming)
        Run nonStreamingRun = await InProcessExecution.RunAsync(workflow1, new List<ChatMessage> { inputMessage });
        var nonStreamingEvents = nonStreamingRun.OutgoingEvents.ToList();

        // Act 2: Execute using StreamAsync (streaming) with TurnToken
        await using StreamingRun streamingRun = await InProcessExecution.RunStreamingAsync(workflow2, new List<ChatMessage> { inputMessage });
        await streamingRun.TrySendMessageAsync(new TurnToken(emitEvents: true));

        List<WorkflowEvent> streamingEvents = [];
        await foreach (WorkflowEvent evt in streamingRun.WatchStreamAsync())
        {
            streamingEvents.Add(evt);
        }

        // Assert: Both should have produced events
        // The streaming version works (we know this from the issue report)
        Assert.NotEmpty(streamingEvents);

        // The non-streaming version should also produce events (this is the bug being tested)
        Assert.NotEmpty(nonStreamingEvents);

        // Both should have similar types of events
        var streamingAgentEvents = streamingEvents.OfType<AgentResponseUpdateEvent>().Count();
        var nonStreamingAgentEvents = nonStreamingEvents.OfType<AgentResponseUpdateEvent>().Count();

        Assert.Equal(streamingAgentEvents, nonStreamingAgentEvents);
    }

    /// <summary>
    /// This test checks that the logic around waiting for input and halting appropriately works right when the
    /// workflow runs to halting before the EventStream is watched by the user.
    /// </summary>
    [Fact]
    public async Task RunStreamingAsyncWaitToTakeStreamAsync()
    {
        // Arrange: Create a simple agent that responds to messages
        var agent = new SimpleTestAgent("test-agent");
        var workflow = AgentWorkflowBuilder.BuildSequential(agent);
        var inputMessage = new ChatMessage(ChatRole.User, "Hello");

        // Act: Execute using streaming version with TurnToken
        await using StreamingRun run = await InProcessExecution.RunStreamingAsync(workflow, new List<ChatMessage> { inputMessage });

        // Send TurnToken to actually trigger execution (this is the key step)
        bool messageSent = await run.TrySendMessageAsync(new TurnToken(emitEvents: true));
        Assert.True(messageSent);

        while (await run.GetStatusAsync() != RunStatus.Idle)
        {
            await Task.Delay(200);
        }

        // Collect events
        List<WorkflowEvent> events = [];

        await foreach (WorkflowEvent evt in run.WatchStreamAsync())
        {
            events.Add(evt);
        }

        // Assert: The workflow should have executed and produced events
        RunStatus status = await run.GetStatusAsync();
        Assert.Equal(RunStatus.Idle, status);

        Assert.NotEmpty(events);

        // Check that we have agent execution events
        var agentEvents = events.OfType<AgentResponseUpdateEvent>().ToList();
        Assert.NotEmpty(agentEvents);

        // Check that we have output events
        var outputEvents = events.OfType<WorkflowOutputEvent>().ToList();
        Assert.NotEmpty(outputEvents);
    }

    /// <summary>
    /// An executor that fails to initialize must not leave the workflow owned by the failed run, so the same
    /// workflow can run again once initialization succeeds.
    /// </summary>
    [Theory]
    [InlineData(ExecutionEnvironment.InProcess_Lockstep)]
    [InlineData(ExecutionEnvironment.InProcess_OffThread)]
    internal async Task RunAsync_ReleasesWorkflowAfterExecutorInitializationFailsAsync(ExecutionEnvironment environment)
    {
        // Arrange
        InProcessExecutionEnvironment env = environment.ToWorkflowExecutionEnvironment();
        ForwardMessageExecutor<string> start = new("start");
        FlakyExecutor<string> target = new("target", FlakyStep.Initialization);
        Workflow workflow = new WorkflowBuilder(start).AddEdge(start, target).WithOutputFrom(target).Build();

        // Act
        Run failedRun = await env.RunAsync(workflow, "first");
        await failedRun.DisposeAsync();
        await using Run run = await env.RunAsync(workflow, "second");

        // Assert
        Assert.Contains(failedRun.OutgoingEvents, evt => evt is ExecutorFailedEvent { Data: TimeoutException });
        Assert.Equal(["second"], run.OutgoingEvents.OfType<WorkflowOutputEvent>().Select(evt => evt.Data));
    }

    /// <summary>
    /// Disposing a run while an executor is still initializing cancels the initialization, which must not leave
    /// the workflow owned by the abandoned run.
    /// </summary>
    [Fact]
    public async Task StreamingRun_ReleasesWorkflowWhenDisposedDuringExecutorInitializationAsync()
    {
        // Arrange
        TokenForwardingExecutor start = new("start");
        FlakyExecutor<string> target = new("target", FlakyStep.InitializationUntilCancelled);
        Workflow workflow = new WorkflowBuilder(start).AddEdge(start, target).WithOutputFrom(target).Build();

        // Act
        StreamingRun abandonedRun = await InProcessExecution.OffThread.RunStreamingAsync(workflow, "first");
        Task initializing = target.FirstInitializationStarted.Task;
        Assert.Same(initializing, await Task.WhenAny(initializing, Task.Delay(TimeSpan.FromSeconds(10))));
        await abandonedRun.DisposeAsync();
        await using StreamingRun run = await InProcessExecution.OffThread.RunStreamingAsync(workflow, "second");

        // Assert
        Assert.Equal(["second"], await CollectOutputsAsync(run));
    }

    /// <summary>
    /// A run whose executor fails to dispose reports that failure, but must still release the workflow.
    /// </summary>
    [Theory]
    [InlineData(ExecutionEnvironment.InProcess_Lockstep)]
    [InlineData(ExecutionEnvironment.InProcess_OffThread)]
    internal async Task RunAsync_ReleasesWorkflowAfterExecutorDisposalFailsAsync(ExecutionEnvironment environment)
    {
        // Arrange
        InProcessExecutionEnvironment env = environment.ToWorkflowExecutionEnvironment();
        FlakyExecutor<string> start = new("start", FlakyStep.Disposal);
        Workflow workflow = new WorkflowBuilder(start).WithOutputFrom(start).Build();

        // Act
        Run failedRun = await env.RunAsync(workflow, "first");
        await Assert.ThrowsAsync<InvalidOperationException>(() => failedRun.DisposeAsync().AsTask());
        await using Run run = await env.RunAsync(workflow, "second");

        // Assert
        Assert.Equal(["second"], run.OutgoingEvents.OfType<WorkflowOutputEvent>().Select(evt => evt.Data));
    }

    /// <summary>
    /// When the start executor fails to initialize while the first input is enqueued, the caller never receives
    /// the run, so the run must be ended before the error propagates.
    /// </summary>
    [Theory]
    [InlineData(ExecutionEnvironment.InProcess_Lockstep)]
    [InlineData(ExecutionEnvironment.InProcess_OffThread)]
    internal async Task RunStreamingAsync_ReleasesWorkflowAfterStartExecutorInitializationFailsAsync(ExecutionEnvironment environment)
    {
        // Arrange
        InProcessExecutionEnvironment env = environment.ToWorkflowExecutionEnvironment();
        FlakyExecutor<string> start = new("start", FlakyStep.Initialization);
        Workflow workflow = new WorkflowBuilder(start).WithOutputFrom(start).Build();

        // Act
        await Assert.ThrowsAsync<TimeoutException>(() => env.RunStreamingAsync(workflow, "first").AsTask());
        await using StreamingRun run = await env.RunStreamingAsync(workflow, "second");

        // Assert
        Assert.Equal(["second"], await CollectOutputsAsync(run));
    }

    /// <summary>
    /// <see cref="InProcessExecutionEnvironment.RunAsync{TInput}(Workflow, TInput, string?, CancellationToken)"/> only
    /// creates the start executor while enqueueing when the input type is not one of its declared input types; a
    /// failure there must also end the run before the error propagates.
    /// </summary>
    [Theory]
    [InlineData(ExecutionEnvironment.InProcess_Lockstep)]
    [InlineData(ExecutionEnvironment.InProcess_OffThread)]
    internal async Task RunAsync_ReleasesWorkflowAfterStartExecutorInitializationFailsAsync(ExecutionEnvironment environment)
    {
        // Arrange
        InProcessExecutionEnvironment env = environment.ToWorkflowExecutionEnvironment();
        FlakyExecutor<object> start = new("start", FlakyStep.Initialization);
        Workflow workflow = new WorkflowBuilder(start).WithOutputFrom(start).Build();

        // Act
        await Assert.ThrowsAsync<TimeoutException>(() => env.RunAsync(workflow, "first").AsTask());
        await using Run run = await env.RunAsync(workflow, "second");

        // Assert
        Assert.Equal(["second"], run.OutgoingEvents.OfType<WorkflowOutputEvent>().Select(evt => evt.Data));
    }

    private static async Task<List<object?>> CollectOutputsAsync(StreamingRun run)
    {
        List<object?> outputs = [];
        await foreach (WorkflowEvent evt in run.WatchStreamAsync())
        {
            if (evt is WorkflowOutputEvent output)
            {
                outputs.Add(output.Data);
            }
        }

        return outputs;
    }

    /// <summary>
    /// Forwards every message with the handler's cancellation token, which is also the token the target executor
    /// is initialized with when this send creates it.
    /// </summary>
    private sealed class TokenForwardingExecutor(string id) : Executor(id, declareCrossRunShareable: true)
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder)
        {
            protocolBuilder.RouteBuilder.AddHandler<string>(
                (message, context, cancellationToken) => context.SendMessageAsync(message, cancellationToken: cancellationToken));

            return protocolBuilder.SendsMessage<string>();
        }
    }

    private enum FlakyStep
    {
        /// <summary>The first initialization throws.</summary>
        Initialization,

        /// <summary>The first initialization waits until it is cancelled.</summary>
        InitializationUntilCancelled,

        /// <summary>The first disposal throws.</summary>
        Disposal,
    }

    /// <summary>
    /// Yields every message it receives. The first attempt at the given <see cref="FlakyStep"/> fails.
    /// </summary>
    private sealed class FlakyExecutor<TMessage>(string id, FlakyStep flakyStep) : Executor(id, declareCrossRunShareable: true), IAsyncDisposable where TMessage : notnull
    {
        private int _initializations;
        private int _disposals;

        public TaskCompletionSource<bool> FirstInitializationStarted { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

        protected internal override async ValueTask InitializeAsync(IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            await Task.Yield();

            if (Interlocked.Increment(ref this._initializations) > 1)
            {
                return;
            }

            this.FirstInitializationStarted.TrySetResult(true);
            if (flakyStep == FlakyStep.Initialization)
            {
                throw new TimeoutException("Connecting to the backend timed out.");
            }

            if (flakyStep == FlakyStep.InitializationUntilCancelled)
            {
                await Task.Delay(Timeout.Infinite, cancellationToken);
            }
        }

        public ValueTask DisposeAsync()
        {
            if (flakyStep == FlakyStep.Disposal && Interlocked.Increment(ref this._disposals) == 1)
            {
                throw new InvalidOperationException("Closing the backend connection failed.");
            }

            return default;
        }

        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder)
        {
            protocolBuilder.RouteBuilder.AddHandler<TMessage>((message, context) => context.YieldOutputAsync(message));

            return protocolBuilder.YieldsOutput<TMessage>();
        }
    }

    /// <summary>
    /// Simple test agent that echoes back the input message.
    /// </summary>
    private sealed class SimpleTestAgent : AIAgent
    {
        public SimpleTestAgent(string name)
        {
            this.Name = name;
        }

        public override string Name { get; }

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default) => new(new SimpleTestAgentSession());

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(System.Text.Json.JsonElement serializedState,
            System.Text.Json.JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default) => new(new SimpleTestAgentSession());

        protected override ValueTask<System.Text.Json.JsonElement> SerializeSessionCoreAsync(AgentSession session, System.Text.Json.JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => default;

        protected override Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            var lastMessage = messages.LastOrDefault();
            var responseMessage = new ChatMessage(ChatRole.Assistant, $"Echo: {lastMessage?.Text ?? "no message"}");
            return Task.FromResult(new AgentResponse(responseMessage));
        }

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            await Task.Yield();

            var lastMessage = messages.LastOrDefault();
            var responseText = $"Echo: {lastMessage?.Text ?? "no message"}";

            string messageId = Guid.NewGuid().ToString("N");

            // Yield role first
            yield return new AgentResponseUpdate(ChatRole.Assistant, this.Name)
            {
                AuthorName = this.Name,
                MessageId = messageId
            };

            // Then yield content
            yield return new AgentResponseUpdate(ChatRole.Assistant, responseText)
            {
                AuthorName = this.Name,
                MessageId = messageId
            };
        }
    }

    /// <summary>
    /// Simple session implementation for SimpleTestAgent.
    /// </summary>
    private sealed class SimpleTestAgentSession : AgentSession;
}
