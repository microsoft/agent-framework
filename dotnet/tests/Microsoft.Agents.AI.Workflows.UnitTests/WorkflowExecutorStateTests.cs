// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Checkpointing;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public sealed class WorkflowExecutorStateTests
{
    /// <summary>A typed stateful executor advertises its route and any explicitly configured message types.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task StatefulExecutor_WithTypedResultRoutesMessagesAndRetainsStateAsync(bool declareAdditionalTypes)
    {
        // Arrange
        AccumulatingExecutor executor = new(
            declareAdditionalTypes ? [typeof(decimal)] : null,
            declareAdditionalTypes ? [typeof(string)] : null);
        TestWorkflowContext context = new(executor.Id);

        // Act
        ProtocolDescriptor protocol = executor.DescribeProtocol();
        int first = await executor.HandleAsync(2, context);
        await context.StateManager.PublishUpdatesAsync(null);
        int second = await executor.HandleAsync(4, context);

        // Assert
        Assert.Contains(typeof(int), protocol.Accepts);
        Assert.Contains(typeof(int), protocol.Sends);
        Assert.Equal(declareAdditionalTypes, protocol.Sends.Contains(typeof(decimal)));
        Assert.Equal(declareAdditionalTypes, protocol.Yields.Contains(typeof(string)));
        Assert.Equal(2, first);
        Assert.Equal(6, second);
    }

    private sealed class AccumulatingExecutor(IEnumerable<Type>? sends, IEnumerable<Type>? yields)
        : StatefulExecutor<int, int, int>("sum", () => 0, sentMessageTypes: sends, outputTypes: yields)
    {
        public override async ValueTask<int> HandleAsync(int message, IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            int total = message + await this.ReadStateAsync(context, cancellationToken: cancellationToken);
            await this.QueueStateUpdateAsync(total, context, cancellationToken);
            return total;
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task StatefulExecutor_InitializesOnlyWhenStateIsMissingAsync(bool publish)
    {
        // Arrange
        int initializationCount = 0;
        ValueStateExecutor executor = new(() => ++initializationCount);
        TestWorkflowContext context = new(executor.Id);
        int first = await executor.ReadAsync(context, false);
        if (publish)
        {
            await context.StateManager.PublishUpdatesAsync(null);
        }

        // Act
        int second = await executor.ReadAsync(context, false);

        // Assert
        Assert.Equal(1, first);
        Assert.Equal(first, second);
        Assert.Equal(1, initializationCount);
    }

    [Fact]
    public async Task StatefulExecutor_PreservesNestedReadUpdatesDuringInitializationAsync()
    {
        // Arrange
        SessionStateExecutor executor = new(true);
        TestWorkflowContext context = new(executor.Id);

        // Act
        List<string> state = await executor.UpdateWithNestedReadAsync(context);

        // Assert
        Assert.Equal(["outer", "inner"], state);
    }

    [Fact]
    public async Task MixedWorkflow_RequiresExplicitResetSupportForReuseAsync()
    {
        // Arrange
        SessionStateExecutor executor = new(false);
        ChatForwardingExecutor forwarding = new("forward");
        Workflow workflow = new WorkflowBuilder(executor).AddEdge(executor, forwarding).Build();
        workflow.TakeOwnership("first");
        await workflow.ReleaseOwnershipAsync("first", null);

        // Act
        void reuse() => workflow.TakeOwnership("second");

        // Assert
        InvalidOperationException exception = Assert.Throws<InvalidOperationException>(reuse);
        Assert.Contains("Cannot reuse Workflow", exception.Message);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task SharedExecutor_RequiresResetSupportForReuseAsync(bool configured)
    {
        // Arrange
        SessionStateExecutor executor = new(false);
        ExecutorBinding binding = configured
            ? new ConfiguredExecutorBinding(Configured.FromInstance<Executor>(executor), executor.GetType())
            : executor.BindExecutor();
        Workflow workflow = new WorkflowBuilder(binding).Build();
        workflow.TakeOwnership("first");
        await workflow.ReleaseOwnershipAsync("first", null);

        // Act
        void reuse() => workflow.TakeOwnership("second");

        // Assert
        InvalidOperationException exception = Assert.Throws<InvalidOperationException>(reuse);
        Assert.Contains("Cannot reuse Workflow", exception.Message);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task SharedExecutor_ResetsBeforeReuseAsync(bool configured)
    {
        // Arrange
        ResetTrackingExecutor executor = new();
        ExecutorBinding binding = configured
            ? new ConfiguredExecutorBinding(Configured.FromInstance<Executor>(executor), executor.GetType())
            : executor.BindExecutor();
        Workflow workflow = new WorkflowBuilder(binding).Build();
        workflow.TakeOwnership("first");

        // Act
        await workflow.ReleaseOwnershipAsync("first", null);
        workflow.TakeOwnership("second");
        await workflow.ReleaseOwnershipAsync("second", null);

        // Assert
        Assert.Equal(2, executor.ResetCount);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ShareableExecutor_CanBeReusedWithoutResetAsync(bool configured)
    {
        // Arrange
        SessionStateExecutor executor = new(false, declareCrossRunShareable: true);
        ExecutorBinding binding = configured
            ? new ConfiguredExecutorBinding(Configured.FromInstance<Executor>(executor), executor.GetType())
            : executor.BindExecutor();
        Workflow workflow = new WorkflowBuilder(binding).Build();
        workflow.TakeOwnership("first");
        await workflow.ReleaseOwnershipAsync("first", null);

        // Act
        workflow.TakeOwnership("second");
        await workflow.ReleaseOwnershipAsync("second", null);

        // Assert
        workflow.CheckOwnership();
    }

    /// <summary>A second owner cannot claim an active workflow, and the original owner can still release it.</summary>
    [Theory]
    [InlineData(false, false, "already owned by another runner or parent workflow")]
    [InlineData(false, true, "Cannot use a running Workflow as a subworkflow")]
    [InlineData(true, false, "Cannot directly run a Workflow that is a subworkflow")]
    [InlineData(true, true, "Cannot use a Workflow as a subworkflow of multiple parent workflows")]
    public async Task Ownership_RejectsConflictingRunnersAndParentsAsync(bool currentIsParent, bool incomingIsParent, string diagnostic)
    {
        // Arrange
        var executor = new SessionStateExecutor(false, declareCrossRunShareable: true);
        Workflow workflow = new WorkflowBuilder(executor).Build();
        var current = new object();
        var incoming = new object();
        workflow.TakeOwnership(current, subworkflow: currentIsParent);

        // Act
        var exception = Assert.Throws<InvalidOperationException>(() => workflow.TakeOwnership(incoming, subworkflow: incomingIsParent));

        // Assert
        Assert.Contains(diagnostic, exception.Message, StringComparison.Ordinal);
        workflow.CheckOwnership(current);
        await workflow.ReleaseOwnershipAsync(current, null);
        workflow.CheckOwnership();
    }

    /// <summary>Only the current owner can release a workflow held by another runner.</summary>
    [Fact]
    public async Task Ownership_RejectsReleaseFromTheWrongRunnerAsync()
    {
        // Arrange
        var executor = new SessionStateExecutor(false, declareCrossRunShareable: true);
        Workflow workflow = new WorkflowBuilder(executor).Build();
        var current = new object();
        workflow.TakeOwnership(current);

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            () => workflow.ReleaseOwnershipAsync(new object(), null).AsTask());

        // Assert
        Assert.Contains("non-owner", exception.Message, StringComparison.Ordinal);
        workflow.CheckOwnership(current);
        await workflow.ReleaseOwnershipAsync(current, null);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task FunctionBinding_RequiresResetSupportForReuseAsync(bool returnsOutput)
    {
        // Arrange
        List<string> messages = [];
        ExecutorBinding binding = CreateFunctionBinding(returnsOutput, threadsafe: false, messages.Add);
        Workflow workflow = new WorkflowBuilder(binding).Build();
        await using (Run first = await InProcessExecution.RunAsync(workflow, "first"))
        {
        }

        // Act
        async Task reuseAsync()
        {
            await using Run second = await InProcessExecution.RunAsync(workflow, "second");
        }

        // Assert
        InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(reuseAsync);
        Assert.Contains("Cannot reuse Workflow", exception.Message);
        Assert.Equal(["first"], messages);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task FunctionBinding_AdaptsPartialHandlerSignaturesAsync(bool synchronous)
    {
        // Arrange
        using CancellationTokenSource cancellation = new();
        List<string> received = [];
        ExecutorBinding[] bindings = synchronous
            ?
            [
                ((Func<string, IWorkflowContext, string>)AddContext).BindAsExecutor("context"),
                ((Func<string, CancellationToken, string>)AddToken).BindAsExecutor("token"),
                ((Action<string, IWorkflowContext>)CaptureContext).BindAsExecutor("captureContext"),
                ((Action<string, CancellationToken>)CaptureToken).BindAsExecutor("captureToken"),
            ]
            :
            [
                ((Func<string, ValueTask<string>>)(input => new(input + ":async"))).BindAsExecutor("async"),
                ((Func<string, IWorkflowContext, ValueTask<string>>)((input, context) => new(AddContext(input, context)))).BindAsExecutor("context"),
                ((Func<string, CancellationToken, ValueTask<string>>)((input, token) => new(AddToken(input, token)))).BindAsExecutor("token"),
                ((Func<string, IWorkflowContext, ValueTask>)CaptureContextAsync).BindAsExecutor("captureContext"),
                ((Func<string, CancellationToken, ValueTask>)CaptureTokenAsync).BindAsExecutor("captureToken"),
            ];
        WorkflowBuilder builder = new(bindings[0]);
        for (int i = 1; i < bindings.Length - 1; i++)
        {
            builder.AddEdge(bindings[i - 1], bindings[i]);
        }

        builder.AddEdge(bindings[^3], bindings[^1]);
        Workflow workflow = builder.Build();

        // Act
        await using Run run = await InProcessExecution.RunAsync(workflow, "input", cancellationToken: cancellation.Token);

        // Assert
        Assert.Empty(run.OutgoingEvents.OfType<WorkflowErrorEvent>());
        string expected = synchronous ? "input:context:token" : "input:async:context:token";
        Assert.Equal([expected + ":contextSink", expected + ":tokenSink"], received.OrderBy(input => input, StringComparer.Ordinal));

        string AddContext(string input, IWorkflowContext context)
        {
            Assert.NotNull(context);
            return input + ":context";
        }

        string AddToken(string input, CancellationToken token)
        {
            Assert.True(token.CanBeCanceled);
            return input + ":token";
        }

        void CaptureContext(string input, IWorkflowContext context)
        {
            Assert.NotNull(context);
            lock (received)
            {
                received.Add(input + ":contextSink");
            }
        }

        void CaptureToken(string input, CancellationToken token)
        {
            Assert.True(token.CanBeCanceled);
            lock (received)
            {
                received.Add(input + ":tokenSink");
            }
        }

        async ValueTask CaptureContextAsync(string input, IWorkflowContext context)
        {
            await Task.Yield();
            CaptureContext(input, context);
        }

        async ValueTask CaptureTokenAsync(string input, CancellationToken token)
        {
            await Task.Yield();
            CaptureToken(input, token);
        }
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task FunctionBinding_ConcurrentExecutionHonorsSharingDeclarationAsync(bool returnsOutput, bool threadsafe)
    {
        // Arrange
        int invocations = 0;
        ExecutorBinding binding = CreateFunctionBinding(
            returnsOutput, threadsafe, _ => Interlocked.Increment(ref invocations));
        Workflow workflow = new WorkflowBuilder(binding).Build();

        // Act
        async Task runAsync()
        {
            await using Run run = await InProcessExecution.Concurrent.RunAsync(workflow, "value");
        }

        // Assert
        if (threadsafe)
        {
            await Task.WhenAll(runAsync(), runAsync());
            Assert.Equal(2, invocations);
        }
        else
        {
            InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(runAsync);
            Assert.Contains("not supporting concurrent: function", exception.Message);
            Assert.Equal(0, invocations);
        }
    }

    [Fact]
    public async Task FactoryBinding_CreatesNewExecutorForEachSessionAsync()
    {
        // Arrange
        Func<string, string, ValueTask<BufferedMessagesExecutor>> factory = (_, _) => new(new BufferedMessagesExecutor());
        AIAgent agent = new WorkflowBuilder(factory.BindExecutor("buffer")).Build().AsAIAgent();
        AgentSession firstSession = await agent.CreateSessionAsync();
        AgentSession secondSession = await agent.CreateSessionAsync();

        // Act
        AgentResponse first = await agent.RunAsync("first", firstSession);
        AgentResponse second = await agent.RunAsync("second", secondSession);

        // Assert
        Assert.Equal("first", first.Text);
        Assert.Equal("second", second.Text);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task HostedSharedExecutor_RequiresResetSupportBetweenSessionsAsync(bool streaming)
    {
        // Arrange
        BufferedMessagesExecutor executor = new();
        AIAgent agent = new WorkflowBuilder(executor).Build().AsAIAgent();
        AgentSession firstSession = await agent.CreateSessionAsync();
        AgentSession secondSession = await agent.CreateSessionAsync();
        AgentResponse first = await RunAsync("first", firstSession);
        Assert.Equal("first", first.Text);

        // Act
        Task<AgentResponse> reuseAsync() => RunAsync("second", secondSession);

        // Assert
        InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(reuseAsync);
        Assert.Contains("Cannot reuse Workflow", exception.Message);

        async Task<AgentResponse> RunAsync(string message, AgentSession session)
        {
            return streaming
                ? await agent.RunStreamingAsync(message, session).ToAgentResponseAsync()
                : await agent.RunAsync(message, session);
        }
    }

#if NET
    [Fact]
    public async Task StatefulExecutor_RequiresInterfaceResetImplementationAsync()
    {
        // Arrange
        IncompleteResetExecutor executor = new();
        Workflow workflow = new WorkflowBuilder(executor).Build();
        workflow.TakeOwnership("first");

        // Act
        Task resetAsync() => ((IResettableExecutor)executor).ResetAsync().AsTask();

        // Assert
        await Assert.ThrowsAsync<InvalidOperationException>(resetAsync);
        await Assert.ThrowsAsync<InvalidOperationException>(() => workflow.ReleaseOwnershipAsync("first", null).AsTask());
        InvalidOperationException exception = Assert.Throws<InvalidOperationException>(() => workflow.TakeOwnership("second"));
        Assert.Contains("Cannot reuse Workflow", exception.Message);
    }
#endif

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task OutputExecutor_ResetClearsMessagesAfterInterruptedTurnAsync(bool cancel)
    {
        // Arrange
        OutputMessagesExecutor executor = new(new ChatProtocolExecutorOptions { AutoSendTurnToken = false });
        TestWorkflowContext firstContext = new(executor.Id);
        using CancellationTokenSource cancellation = new();
        Mock<IWorkflowContext> interruptedContext = new();
        interruptedContext.Setup(context => context.ReadOrInitStateAsync(
                It.IsAny<string>(), It.IsAny<Func<List<ChatMessage>>>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Returns((string key, Func<List<ChatMessage>> factory, string? scope, CancellationToken token) =>
                firstContext.ReadOrInitStateAsync(key, factory, scope, token));
        interruptedContext.Setup(context => context.YieldOutputAsync(It.IsAny<object>(), It.IsAny<CancellationToken>()))
            .Returns((object output, CancellationToken token) =>
            {
                List<ChatMessage> messages = Assert.IsType<List<ChatMessage>>(output);
                Assert.Equal(["first"], messages.Select(message => message.Text));
                if (cancel)
                {
                    cancellation.Cancel();
                    return new ValueTask(Task.FromCanceled(cancellation.Token));
                }

                return new ValueTask(Task.FromException(new InvalidOperationException("Output interrupted.")));
            });
        await executor.ExecuteCoreAsync(new ChatMessage(ChatRole.User, "first"), new TypeId(typeof(ChatMessage)), firstContext);
        if (cancel)
        {
            await Assert.ThrowsAnyAsync<OperationCanceledException>(
                () => executor.TakeTurnAsync(new TurnToken(), interruptedContext.Object, cancellation.Token).AsTask());
        }
        else
        {
            await Assert.ThrowsAsync<InvalidOperationException>(
                () => executor.TakeTurnAsync(new TurnToken(), interruptedContext.Object).AsTask());
        }

        // Act
        Assert.True(await new ExecutorInstanceBinding(executor).TryResetAsync());
        TestWorkflowContext secondContext = new(executor.Id);
        await executor.ExecuteCoreAsync(new ChatMessage(ChatRole.User, "second"), new TypeId(typeof(ChatMessage)), secondContext);
        await executor.TakeTurnAsync(new TurnToken(), secondContext);

        // Assert
        List<ChatMessage> output = Assert.IsType<List<ChatMessage>>(Assert.Single(secondContext.YieldedOutputs));
        Assert.Equal(["second"], output.Select(message => message.Text));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task StatefulExecutor_ResetReloadsValueStateAsync(bool useInvocation)
    {
        // Arrange
        ValueStateExecutor executor = new();
        TestWorkflowContext context = new(executor.Id);
        await context.QueueStateUpdateAsync("value", 7);
        Assert.Equal(7, await executor.ReadAsync(context, useInvocation));
        await context.QueueStateUpdateAsync("value", 9);

        // Act
        await ((IResettableExecutor)executor).ResetAsync();
        int restored = await executor.ReadAsync(context, useInvocation);

        // Assert
        Assert.Equal(9, restored);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task HostedStatefulExecutor_RestoresEachSessionAsync(bool useInvocation, bool streaming)
    {
        // Arrange
        SessionStateExecutor executor = new(useInvocation, declareCrossRunShareable: true);
        AIAgent agent = new WorkflowBuilder(executor).Build().AsAIAgent();
        AgentSession firstSession = await agent.CreateSessionAsync();
        AgentSession secondSession = await agent.CreateSessionAsync();

        // Act
        AgentResponse first = await RunAsync("first", firstSession);
        AgentResponse second = await RunAsync("second", secondSession);
        AgentResponse resumedFirst = await RunAsync("next", firstSession);
        AgentResponse resumedSecond = await RunAsync("last", secondSession);

        // Assert
        Assert.Equal("first", first.Text);
        Assert.Equal("second", second.Text);
        Assert.Equal("first|next", resumedFirst.Text);
        Assert.Equal("second|last", resumedSecond.Text);

        async Task<AgentResponse> RunAsync(string message, AgentSession session)
        {
            return streaming
                ? await agent.RunStreamingAsync(message, session).ToAgentResponseAsync()
                : await agent.RunAsync(message, session);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task HostedChatExecutor_StartsWithNewMessagesAfterInterruptedTurnAsync(bool cancel)
    {
        // Arrange
        using CancellationTokenSource cancellation = new();
        InterruptedChatExecutor executor = new(cancel ? cancellation : null);
        AIAgent agent = new WorkflowBuilder(executor).Build().AsAIAgent();
        AgentSession firstSession = await agent.CreateSessionAsync();
        AgentSession secondSession = await agent.CreateSessionAsync();

        // Act
        AgentResponse interrupted = await agent.RunAsync("first", firstSession, cancellationToken: cancellation.Token);
        if (!cancel)
        {
            Assert.NotEmpty(interrupted.Messages.SelectMany(message => message.Contents).OfType<ErrorContent>());
        }
        Assert.Equal(cancel, cancellation.IsCancellationRequested);

        AgentResponse second = await agent.RunAsync("second", secondSession);
        AgentResponse resumedSecond = await agent.RunAsync("next", secondSession);

        // Assert
        Assert.Equal("second", second.Text);
        Assert.Equal("next", resumedSecond.Text);
    }

    private static ExecutorBinding CreateFunctionBinding(bool returnsOutput, bool threadsafe, Action<string> onMessage)
    {
        if (returnsOutput)
        {
            Func<string, string> handler = message =>
            {
                onMessage(message);
                return message;
            };
            return handler.BindAsExecutor("function", threadsafe: threadsafe);
        }

        return onMessage.BindAsExecutor("function", threadsafe: threadsafe);
    }

    private sealed class ResetTrackingExecutor() : Executor("reset"), IResettableExecutor
    {
        public int ResetCount { get; private set; }

        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder) => protocolBuilder;

        public ValueTask ResetAsync()
        {
            this.ResetCount++;
            return default;
        }
    }

    private sealed class BufferedMessagesExecutor() : ChatProtocolExecutor("buffer")
    {
        private readonly List<string> _messages = [];

        protected override async ValueTask TakeTurnAsync(
            List<ChatMessage> messages, IWorkflowContext context, bool? emitEvents, CancellationToken cancellationToken = default)
        {
            this._messages.AddRange(messages.Select(message => message.Text));
            await context.AddEventAsync(new AgentResponseUpdateEvent(this.Id,
                new AgentResponseUpdate(ChatRole.Assistant, string.Join("|", this._messages))), cancellationToken);
        }
    }

#if NET
    private sealed class IncompleteResetExecutor() : StatefulExecutor<int>("incomplete", () => 0), IResettableExecutor
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder) => protocolBuilder;

        protected override ValueTask ResetAsync() => default;
    }
#endif

    private sealed class ValueStateExecutor(Func<int>? initialStateFactory = null)
        : StatefulExecutor<int>("value", initialStateFactory ?? (() => 3), new StatefulExecutorOptions { StateKey = "value" }), IResettableExecutor
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder) => protocolBuilder;

        ValueTask IResettableExecutor.ResetAsync() => this.ResetAsync();

        public async ValueTask<int> ReadAsync(IWorkflowContext context, bool useInvocation)
        {
            if (!useInvocation)
            {
                return await this.ReadStateAsync(context);
            }

            int result = 0;
            await this.InvokeWithStateAsync((state, _, _) =>
            {
                result = state;
                return new ValueTask<int>(state);
            }, context);
            return result;
        }
    }

    private sealed class SessionStateExecutor(bool useInvocation, bool declareCrossRunShareable = false)
        : StatefulExecutor<List<string>>("state", () => [], declareCrossRunShareable: declareCrossRunShareable)
    {
        public async ValueTask<List<string>> UpdateWithNestedReadAsync(IWorkflowContext context)
        {
            await this.InvokeWithStateAsync(async (state, ctx, cancellationToken) =>
            {
                state.Add("outer");
                List<string> nestedState = await this.ReadStateAsync(ctx, cancellationToken: cancellationToken);
                nestedState.Add("inner");
                return state;
            }, context);

            return await this.ReadStateAsync(context);
        }

        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder)
        {
            return protocolBuilder.ConfigureRoutes(routes => routes
                .AddHandler<IEnumerable<ChatMessage>>(this.AddMessagesAsync)
                .AddHandler<TurnToken>(this.TakeTurnAsync));
        }

        private async ValueTask AddMessagesAsync(IEnumerable<ChatMessage> messages, IWorkflowContext context, CancellationToken cancellationToken)
        {
            if (useInvocation)
            {
                await this.InvokeWithStateAsync((state, _, _) =>
                {
                    state.AddRange(messages.Select(message => message.Text));
                    return new ValueTask<List<string>?>(state);
                }, context, cancellationToken: cancellationToken);
            }
            else
            {
                List<string> state = await this.ReadStateAsync(context, cancellationToken: cancellationToken);
                state.AddRange(messages.Select(message => message.Text));
                await this.QueueStateUpdateAsync(state, context, cancellationToken);
            }
        }

        private async ValueTask TakeTurnAsync(TurnToken token, IWorkflowContext context, CancellationToken cancellationToken)
        {
            List<string> state = await this.ReadStateAsync(context, cancellationToken: cancellationToken);
            await context.AddEventAsync(new AgentResponseUpdateEvent(this.Id,
                new AgentResponseUpdate(ChatRole.Assistant, string.Join("|", state))), cancellationToken);
        }
    }

    private sealed class InterruptedChatExecutor(CancellationTokenSource? cancellation)
        : ChatProtocolExecutor("chat", new ChatProtocolExecutorOptions { AutoSendTurnToken = false }), IResettableExecutor
    {
        private bool _interruptNextTurn = true;

        ValueTask IResettableExecutor.ResetAsync() => this.ResetAsync();

        protected override async ValueTask TakeTurnAsync(
            List<ChatMessage> messages, IWorkflowContext context, bool? emitEvents, CancellationToken cancellationToken = default)
        {
            if (this._interruptNextTurn)
            {
                this._interruptNextTurn = false;
                if (cancellation is not null)
                {
                    cancellation.Cancel();
                    cancellationToken.ThrowIfCancellationRequested();
                }

                throw new InvalidOperationException("Turn interrupted.");
            }

            await context.AddEventAsync(new AgentResponseUpdateEvent(this.Id,
                new AgentResponseUpdate(ChatRole.Assistant, string.Join("|", messages.Select(message => message.Text)))),
                cancellationToken);
        }
    }
}
