// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Execution;
using Microsoft.Agents.AI.Workflows.Observability;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public class EdgeRunnerTests
{
    /// <summary>Edge telemetry distinguishes successful delivery from target, condition, and type mismatches.</summary>
    [Theory]
    [InlineData("test", "sink", true, "delivered", true)]
    [InlineData("test", "other", true, "dropped target mismatch", false)]
    [InlineData("test", "sink", false, "dropped condition false", false)]
    [InlineData(42, "sink", true, "dropped type mismatch", false)]
    public async Task DirectEdge_RecordsDeliveryOutcomeAsync(object message, string target, bool condition, string status, bool delivered)
    {
        // Arrange
        using ActivitySource source = new(nameof(DirectEdge_RecordsDeliveryOutcomeAsync));
        List<Activity> activities = [];
        using ActivityListener listener = ListenTo(source, activities);
        TestRunContext context = new() { TelemetryContext = new(new(), source) };
        context.ConfigureExecutor(new ForwardMessageExecutor<string>("sink"));
        DirectEdgeRunner runner = new(context, new("sender", "sink", new EdgeId(0), _ => condition));

        // Act
        DeliveryMapping? mapping = await runner.ChaseEdgeAsync(new(message, "sender", targetId: target), stepTracer: null, CancellationToken.None);

        // Assert
        Assert.Equal(delivered, mapping is not null);
        Activity activity = Assert.Single(activities);
        Assert.Equal(status, activity.GetTagItem(Tags.EdgeGroupDeliveryStatus));
        Assert.Equal(delivered, activity.GetTagItem(Tags.EdgeGroupDelivered));
        Assert.Equal("sender", activity.GetTagItem(Tags.MessageSourceId));
        Assert.Equal("sink", activity.GetTagItem(Tags.MessageTargetId));
    }

    /// <summary>A throwing edge condition preserves the exception and records it as a failed delivery.</summary>
    [Fact]
    public async Task DirectEdge_RecordsConditionExceptionAsync()
    {
        // Arrange
        using ActivitySource source = new(nameof(DirectEdge_RecordsConditionExceptionAsync));
        List<Activity> activities = [];
        using ActivityListener listener = ListenTo(source, activities);
        TestRunContext context = new() { TelemetryContext = new(new(), source) };
        var exception = new InvalidOperationException("The edge condition failed.");
        DirectEdgeRunner runner = new(context, new("sender", "sink", new EdgeId(0), _ => throw exception));

        // Act
        var observed = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
            await runner.ChaseEdgeAsync(new("test", "sender"), stepTracer: null, CancellationToken.None));

        // Assert
        Assert.Same(exception, observed);
        Activity activity = Assert.Single(activities);
        Assert.Equal("exception", activity.GetTagItem(Tags.EdgeGroupDeliveryStatus));
        Assert.Equal(false, activity.GetTagItem(Tags.EdgeGroupDelivered));
    }

    /// <summary>A join waiting for another source reports buffered rather than dropped or delivered.</summary>
    [Fact]
    public async Task FanInEdge_RecordsBufferedDeliveryAsync()
    {
        // Arrange
        using ActivitySource source = new(nameof(FanInEdge_RecordsBufferedDeliveryAsync));
        List<Activity> activities = [];
        using ActivityListener listener = ListenTo(source, activities);
        TestRunContext context = new() { TelemetryContext = new(new(), source) };
        FanInEdgeRunner runner = new(context, new(["first", "second"], "sink", new EdgeId(0), null));

        // Act
        DeliveryMapping? mapping = await runner.ChaseEdgeAsync(new("first value", "first"), stepTracer: null, CancellationToken.None);

        // Assert
        Assert.Null(mapping);
        Activity activity = Assert.Single(activities);
        Assert.Equal("buffered", activity.GetTagItem(Tags.EdgeGroupDeliveryStatus));
        Assert.Equal(false, activity.GetTagItem(Tags.EdgeGroupDelivered));
    }

    private static ActivityListener ListenTo(ActivitySource source, List<Activity> activities)
    {
        ActivityListener listener = new()
        {
            ShouldListenTo = candidate => ReferenceEquals(source, candidate),
            Sample = (ref options) => ActivitySamplingResult.AllData,
            ActivityStopped = activities.Add,
        };
        ActivitySource.AddActivityListener(listener);
        return listener;
    }

    private static async Task CreateAndRunDirectedEdgeTestAsync(bool? conditionMatch = null, bool? targetMatch = null)
    {
        const string MessageVariant1 = "test";
        const string MessageVariant2 = "something else";

        Func<object?, bool>? condition
            = conditionMatch.HasValue
            ? message => message is string value && value.Equals(conditionMatch.Value
                                                                ? MessageVariant1
                                                                : MessageVariant2, StringComparison.Ordinal)
            : null;

        string? targetId
            = targetMatch.HasValue
            ? (targetMatch.Value ? "executor2" : "executor1")
            : null;

        TestRunContext runContext = new();
        runContext.ConfigureExecutors(
            [
                new ForwardMessageExecutor<string>("executor1"),
                new ForwardMessageExecutor<string>("executor2")
            ]);

        DirectEdgeData edgeData = new("executor1", "executor2", new EdgeId(0), condition);
        DirectEdgeRunner runner = new(runContext, edgeData);

        MessageEnvelope envelope = new(MessageVariant1, "executor1", targetId: targetId);

        DeliveryMapping? mapping = await runner.ChaseEdgeAsync(envelope, stepTracer: null, CancellationToken.None);

        bool expectMessage = (!conditionMatch.HasValue || conditionMatch.Value)
                             && (!targetMatch.HasValue || targetMatch.Value);

        if (expectMessage)
        {
            Assert.NotNull(mapping);
            mapping.CheckDeliveries(["executor2"], [MessageVariant1]);
        }
        else
        {
            Assert.Null(mapping);
        }
    }

    [Fact]
    public async Task Test_DirectEdgeRunnerAsync()
    {
        // Test matrix:
        //   NoCondition vs Condition(=> true) vs Condition(=> false)
        //   Untargeted vs Targeted(matching) vs Targeted(not matching)

        await CreateAndRunDirectedEdgeTestAsync(); // NoCondition, Untargeted

        await CreateAndRunDirectedEdgeTestAsync(targetMatch: true); // NoCondition, Targeted
        await CreateAndRunDirectedEdgeTestAsync(targetMatch: false); // NoCondition, Targeted(not matching)

        await CreateAndRunDirectedEdgeTestAsync(conditionMatch: true); // Condition(=> true), Untargeted
        await CreateAndRunDirectedEdgeTestAsync(conditionMatch: false); // Condition(=> false), Untargeted

        await CreateAndRunDirectedEdgeTestAsync(conditionMatch: true, targetMatch: true); // Condition(=> true), Targeted(matching)
        await CreateAndRunDirectedEdgeTestAsync(conditionMatch: true, targetMatch: false); // Condition(=> true), Targeted(not matching)
        await CreateAndRunDirectedEdgeTestAsync(conditionMatch: false, targetMatch: true); // Condition(=> false), Targeted(matching)
        await CreateAndRunDirectedEdgeTestAsync(conditionMatch: false, targetMatch: false); // Condition(=> false), Targeted(not matching)
    }

    private static async Task CreateAndRunFanOutEdgeTestAsync(bool? assignerSelectsEmpty = null, bool? targetMatch = null)
    {
        TestRunContext runContext = new();

        runContext.ConfigureExecutors([
                new ForwardMessageExecutor<string>("executor1"),
                new ForwardMessageExecutor<string>("executor2"),
                new ForwardMessageExecutor<string>("executor3")
            ]);

        Func<object?, int, IEnumerable<int>>? assigner
            = assignerSelectsEmpty.HasValue
            ? (message, count) => assignerSelectsEmpty.Value ? [] : [0]
            : null;

        string? targetId
            = targetMatch.HasValue
            ? (targetMatch.Value ? "executor2" : "executor1")
            : null;

        FanOutEdgeData edgeData = new("executor1", ["executor2", "executor3"], new EdgeId(0), assigner);
        FanOutEdgeRunner runner = new(runContext, edgeData);

        MessageEnvelope envelope = new("test", "executor1", targetId: targetId);

        DeliveryMapping? mapping = await runner.ChaseEdgeAsync(envelope, stepTracer: null, CancellationToken.None);

        bool expectForwardFrom2 = (!assignerSelectsEmpty.HasValue || !assignerSelectsEmpty.Value)
                                    && (!targetMatch.HasValue || targetMatch.Value);
        bool expectForwardFrom3 = !assignerSelectsEmpty.HasValue && !targetMatch.HasValue; // if there is a target, it is never executor3

        HashSet<string> expectedReceivers = [];
        if (expectForwardFrom2)
        {
            expectedReceivers.Add("executor2");
        }

        if (expectForwardFrom3)
        {
            expectedReceivers.Add("executor3");
        }

        if (!expectForwardFrom2 && !expectForwardFrom3)
        {
            Assert.Null(mapping);
        }
        else
        {
            Assert.NotNull(mapping);
            mapping.CheckDeliveries(expectedReceivers, ["test"]);
        }
    }

    [Fact]
    public async Task Test_FanOutEdgeRunnerAsync()
    {
        // Test matrix:
        //   NoAssigned vs Assigner(includes output) vs Assigner(does not include output)
        //   Untargeted vs Targeted(matching) vs Targeted(not matching)

        await CreateAndRunFanOutEdgeTestAsync(); // NoAssigner, Untargeted

        await CreateAndRunFanOutEdgeTestAsync(targetMatch: true); // NoAssigner, Targeted(matching)
        await CreateAndRunFanOutEdgeTestAsync(targetMatch: false); // NoAssigner, Targeted(not matching)

        await CreateAndRunFanOutEdgeTestAsync(assignerSelectsEmpty: false); // Assigner(includes output), Untargeted
        await CreateAndRunFanOutEdgeTestAsync(assignerSelectsEmpty: true); // Assigner(does not include output), Untargeted

        await CreateAndRunFanOutEdgeTestAsync(assignerSelectsEmpty: false, targetMatch: true); // Assigner(includes output), Targeted(matching)
        await CreateAndRunFanOutEdgeTestAsync(assignerSelectsEmpty: false, targetMatch: false); // Assigner(includes output), Targeted(not matching)
        await CreateAndRunFanOutEdgeTestAsync(assignerSelectsEmpty: true, targetMatch: true); // Assigner(does not include output), Targeted(matching)
        await CreateAndRunFanOutEdgeTestAsync(assignerSelectsEmpty: true, targetMatch: false); // Assigner(does not include output), Targeted(not matching) 
    }

    [Fact]
    public async Task Test_FanOutEdgeRunner_DeduplicatesAssignedTargetsAsync()
    {
        // Arrange
        TestRunContext runContext = new();
        runContext.ConfigureExecutors([
                new ForwardMessageExecutor<string>("executor1"),
                new ForwardMessageExecutor<string>("executor2"),
                new ForwardMessageExecutor<string>("executor3")
            ]);

        // The assigner names executor3 twice, and names it before executor2.
        FanOutEdgeData edgeData = new("executor1", ["executor2", "executor3"], new EdgeId(0), (message, count) => [1, 0, 1]);
        FanOutEdgeRunner runner = new(runContext, edgeData);

        // Act
        DeliveryMapping? mapping = await runner.ChaseEdgeAsync(new("test", "executor1"), stepTracer: null, CancellationToken.None);

        // Assert
        Assert.NotNull(mapping);
        Assert.Equal(["executor3", "executor2"], mapping.Deliveries.Select(delivery => delivery.TargetId));
    }

    [Fact]
    public async Task Test_FanOutEdgeRunner_DeduplicatesRepeatedSinksAsync()
    {
        // Arrange
        TestRunContext runContext = new();
        runContext.ConfigureExecutors([
                new ForwardMessageExecutor<string>("executor1"),
                new ForwardMessageExecutor<string>("executor2")
            ]);

        // No assigner, and the target list names executor2 twice.
        FanOutEdgeData edgeData = new("executor1", ["executor2", "executor2"], new EdgeId(0));
        FanOutEdgeRunner runner = new(runContext, edgeData);

        // Act
        DeliveryMapping? mapping = await runner.ChaseEdgeAsync(new("test", "executor1"), stepTracer: null, CancellationToken.None);

        // Assert
        Assert.NotNull(mapping);
        Assert.Equal(["executor2"], mapping.Deliveries.Select(delivery => delivery.TargetId));
    }

    [Fact]
    public async Task Test_FanOutEdge_TargetAssignedTwiceRunsOnceAsync()
    {
        // Arrange
        int billingCalls = 0;
        int techCalls = 0;

        ForwardMessageExecutor<string> triage = new("triage");
        Func<string, ValueTask> billingHandler = _ =>
        {
            Interlocked.Increment(ref billingCalls);
            return default;
        };
        Func<string, ValueTask> techHandler = _ =>
        {
            Interlocked.Increment(ref techCalls);
            return default;
        };
        ExecutorBinding billing = billingHandler.BindAsExecutor("billing");
        ExecutorBinding tech = techHandler.BindAsExecutor("tech");

        // The selector names the billing executor twice, as when two tags on a message route to it.
        Workflow workflow = new WorkflowBuilder(triage)
            .AddFanOutEdge<string>(triage, [billing, tech], (message, count) => [0, 0])
            .Build();

        // Act
        await using Run run = await InProcessExecution.RunAsync(workflow, "charged twice, want my money back");

        // Assert
        Assert.Equal(1, billingCalls);
        Assert.Equal(0, techCalls);
    }

    [Fact]
    public async Task Test_FanInEdgeRunnerAsync()
    {
        TestRunContext runContext = new();
        runContext.ConfigureExecutors([
            new ForwardMessageExecutor<string>("executor1"),
            new ForwardMessageExecutor<string>("executor2"),
            new ForwardMessageExecutor<string>("executor3")
        ]);

        FanInEdgeData edgeData = new(["executor1", "executor2"], "executor3", new EdgeId(0), null);
        FanInEdgeRunner runner = new(runContext, edgeData);

        // Step 1: Send message from executor1, should not forward yet.
        // Step 2: Send targeted message to executor1 from executor2, should not forward
        // Step 3: Send message from executor1, should not forward yet.
        // Step 4: Send message from executor2, should forward now.

        await RunIterationAsync();

        // Repeat the same sequence, to ensure state is properly reset inside of FanInEdgeState.
        runContext.QueuedMessages.Clear();
        await RunIterationAsync();

        async ValueTask RunIterationAsync()
        {
            //await runner.ChaseAsync("executor1", new("part1"), state, tracer: null);
            //MessageDeliveryValidation.CheckForwarded(runContext.QueuedMessages);
            DeliveryMapping? mapping = await runner.ChaseEdgeAsync(new("part1", "executor1"), stepTracer: null, CancellationToken.None);
            Assert.Null(mapping);

            //await runner.ChaseAsync("executor2", new("part-for-1", targetId: "executor1"), state, tracer: null);
            //MessageDeliveryValidation.CheckForwarded(runContext.QueuedMessages);
            mapping = await runner.ChaseEdgeAsync(new("part-for-1", "executor2", targetId: "executor1"), stepTracer: null, CancellationToken.None);
            Assert.Null(mapping);

            //await runner.ChaseAsync("executor1", new("part2", targetId: "executor3"), state, tracer: null);
            //MessageDeliveryValidation.CheckForwarded(runContext.QueuedMessages);
            mapping = await runner.ChaseEdgeAsync(new("part2", "executor1", targetId: "executor3"), stepTracer: null, CancellationToken.None);
            Assert.Null(mapping);

            //await runner.ChaseAsync("executor2", new("final part"), state, tracer: null);
            //MessageDeliveryValidation.CheckForwarded(runContext.QueuedMessages, ("executor3", ["part1", "part2", "final part"]));
            mapping = await runner.ChaseEdgeAsync(new("final part", "executor2"), stepTracer: null, CancellationToken.None);
            Assert.NotNull(mapping);
            mapping.CheckDeliveries(["executor3"], ["part1", "part2", "final part"]);
        }
    }

    [Fact]
    public async Task Test_FanInEdgeRunner_ConcurrentProcessingAsync()
    {
        // Arrange
        const int SourceCount = 4;
        const int Iterations = 50;

        string[] sourceIds = Enumerable.Range(0, SourceCount).Select(i => $"source{i}").ToArray();
        const string SinkId = "sink";

        TestRunContext runContext = new();
        List<Executor> executors = [.. sourceIds.Select(id => (Executor)new ForwardMessageExecutor<string>(id)), new ForwardMessageExecutor<string>(SinkId)];
        runContext.ConfigureExecutors(executors);

        FanInEdgeData edgeData = new(sourceIds.ToList(), SinkId, new EdgeId(0), null);
        FanInEdgeRunner runner = new(runContext, edgeData);

        for (int iteration = 0; iteration < Iterations; iteration++)
        {
            // Act: send messages from all sources concurrently
            using Barrier barrier = new(SourceCount);
            Task<DeliveryMapping?>[] tasks = sourceIds.Select(sourceId => Task.Run(async () =>
            {
                barrier.SignalAndWait();
                return await runner.ChaseEdgeAsync(new($"msg-from-{sourceId}", sourceId), stepTracer: null, CancellationToken.None);
            })).ToArray();

            DeliveryMapping?[] results = await Task.WhenAll(tasks);

            // Assert: exactly one task should return a non-null mapping with all messages
            DeliveryMapping?[] nonNullResults = results.Where(r => r is not null).ToArray();
            Assert.Single(nonNullResults);

            DeliveryMapping mapping = nonNullResults[0]!;
            HashSet<object> expectedMessages = [.. sourceIds.Select(id => (object)$"msg-from-{id}")];
            mapping.CheckDeliveries([SinkId], expectedMessages);
        }
    }
}
