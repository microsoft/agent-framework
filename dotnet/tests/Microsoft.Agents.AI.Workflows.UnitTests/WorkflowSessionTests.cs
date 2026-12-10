// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Checkpointing;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>
/// Verifies that <see cref="WorkflowSession"/> recognizes an external request as an envelope
/// only when the request's port declares a type that matches the type recorded on the request,
/// resolving that type from the live workflow ports rather than the recorded assembly name.
/// </summary>
public class WorkflowSessionTests
{
    private sealed class ApprovalStartExecutor() : ChatProtocolExecutor("start", new() { AutoSendTurnToken = false }, declareCrossRunShareable: true)
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder) =>
            base.ConfigureProtocol(protocolBuilder).SendsMessage<ToolApprovalRequestContent>();

        protected override async ValueTask TakeTurnAsync(
            List<ChatMessage> messages,
            IWorkflowContext context,
            bool? emitEvents,
            CancellationToken cancellationToken = default)
        {
            if (messages.Count > 0)
            {
                ToolApprovalRequestContent request = new("approval", new FunctionCallContent("call", "test_tool"));
                await context.SendMessageAsync(request, cancellationToken: cancellationToken);
            }
        }
    }

    private sealed class ApprovalResponseExecutor<T>(string id, Action onInvocation) : Executor<T, string>(id, declareCrossRunShareable: true)
    {
        public override ValueTask<string> HandleAsync(
            T message,
            IWorkflowContext context,
            CancellationToken cancellationToken = default)
        {
            onInvocation();
            return new("completed");
        }
    }

    private sealed class QuantityRequestExecutor() : ChatProtocolExecutor("start", new() { AutoSendTurnToken = false }, declareCrossRunShareable: true)
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder) =>
            base.ConfigureProtocol(protocolBuilder).SendsMessage<string>();

        protected override ValueTask TakeTurnAsync(
            List<ChatMessage> messages,
            IWorkflowContext context,
            bool? emitEvents,
            CancellationToken cancellationToken = default) =>
            messages.Count > 0 ? context.SendMessageAsync("Enter the quantity", cancellationToken: cancellationToken) : default;
    }

    private sealed class QuantityResponseExecutor(List<int> received) : Executor<int>("receive", declareCrossRunShareable: true)
    {
        public override ValueTask HandleAsync(int message, IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            received.Add(message);
            return default;
        }
    }

    private sealed class DownstreamFailureExecutor() : Executor<string>("failure", declareCrossRunShareable: true)
    {
        public override ValueTask HandleAsync(
            string message,
            IWorkflowContext context,
            CancellationToken cancellationToken = default) =>
            throw new InvalidOperationException("downstream failure");
    }

    private sealed class TestEnvelope : IExternalRequestEnvelope
    {
        AIContent? IExternalRequestEnvelope.GetInnerRequestContent() => null;

        object IExternalRequestEnvelope.CreateResponse(IList<ChatMessage> messages) => messages;
    }

    private class ToolRequestEnvelope(bool approval) : IExternalRequestEnvelope
    {
        public bool Approval { get; } = approval;

        AIContent IExternalRequestEnvelope.GetInnerRequestContent()
        {
            FunctionCallContent call = new("internal-call", "lookup_quantity", new Dictionary<string, object?> { ["item"] = "notebook" });
            return this.Approval ? new ToolApprovalRequestContent("internal-approval", call) : call;
        }

        object IExternalRequestEnvelope.CreateResponse(IList<ChatMessage> messages) => new ToolResponseEnvelope(messages);
    }

    private sealed class ContextualToolRequestEnvelope(bool approval) : ToolRequestEnvelope(approval), IExternalRequestEnvelopeWithContext
    {
        IReadOnlyList<TextContent> IExternalRequestEnvelopeWithContext.GetRequestContext() =>
            [new("Inventory lookup"), new("Choose a quantity for the notebook.")];
    }

    private sealed record ToolResponseEnvelope(IList<ChatMessage> Messages);

    private sealed class EnvelopeStartExecutor(bool approval, bool includeContext) : ChatProtocolExecutor("start", new() { AutoSendTurnToken = false }, declareCrossRunShareable: true)
    {
        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocolBuilder) =>
            base.ConfigureProtocol(protocolBuilder).SendsMessage<ToolRequestEnvelope>().SendsMessage<ContextualToolRequestEnvelope>();

        protected override ValueTask TakeTurnAsync(List<ChatMessage> messages, IWorkflowContext context, bool? emitEvents, CancellationToken cancellationToken = default) =>
            messages.Count == 0 ? default : includeContext
                ? context.SendMessageAsync(new ContextualToolRequestEnvelope(approval), cancellationToken: cancellationToken)
                : context.SendMessageAsync(new ToolRequestEnvelope(approval), cancellationToken: cancellationToken);
    }

    private sealed class EnvelopeResponseExecutor(List<ToolResponseEnvelope> received) : Executor<ToolResponseEnvelope>("receive", declareCrossRunShareable: true)
    {
        public override ValueTask HandleAsync(ToolResponseEnvelope message, IWorkflowContext context, CancellationToken cancellationToken = default)
        {
            received.Add(message);
            return default;
        }
    }

    /// <summary>A request envelope delivers context before the tool request and receives the reply under its original ID.</summary>
    [Theory]
    [InlineData(false, false, false)]
    [InlineData(true, false, false)]
    [InlineData(false, true, false)]
    [InlineData(true, true, false)]
    [InlineData(true, true, true)]
    public async Task RequestEnvelope_RestoresOriginalToolIdentityAsync(bool approval, bool includeContext, bool replyWithFunctionResult)
    {
        // Arrange
        List<ToolResponseEnvelope> received = [];
        EnvelopeStartExecutor start = new(approval, includeContext);
        RequestPort port = includeContext
            ? RequestPort.Create<ContextualToolRequestEnvelope, ToolResponseEnvelope>("quantity")
            : RequestPort.Create<ToolRequestEnvelope, ToolResponseEnvelope>("quantity");
        Workflow workflow = new WorkflowBuilder(start).AddEdge(start, port).AddEdge(port, new EnvelopeResponseExecutor(received)).Build();
        AIAgent agent = workflow.AsAIAgent();
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        var updates = await agent.RunStreamingAsync("Start", session).ToListAsync();
        var requestUpdate = Assert.Single(updates, update => update.RawRepresentation is RequestInfoEvent);
        if (includeContext)
        {
            Assert.Collection(requestUpdate.Contents.Take(requestUpdate.Contents.Count - 1),
                item => Assert.Equal("Inventory lookup", Assert.IsType<TextContent>(item).Text),
                item => Assert.Equal("Choose a quantity for the notebook.", Assert.IsType<TextContent>(item).Text));
        }
        else
        {
            Assert.Single(requestUpdate.Contents);
        }

        AIContent content = requestUpdate.Contents[^1];
        AIContent reply;
        if (approval)
        {
            var request = Assert.IsType<ToolApprovalRequestContent>(content);
            Assert.NotEqual("internal-approval", request.RequestId);
            reply = replyWithFunctionResult
                ? new FunctionResultContent(request.RequestId, 3)
                : request.CreateResponse(approved: true);
        }
        else
        {
            var request = Assert.IsType<FunctionCallContent>(content);
            Assert.NotEqual("internal-call", request.CallId);
            Assert.Equal("lookup_quantity", request.Name);
            reply = new FunctionResultContent(request.CallId, 3);
        }
        var resumed = await agent.RunStreamingAsync(new ChatMessage(ChatRole.Tool, [reply]), session).ToListAsync();

        // Assert
        Assert.Empty(resumed.SelectMany(update => update.Contents.OfType<ErrorContent>()));
        ChatMessage message = Assert.Single(Assert.Single(received).Messages);
        Assert.Equal(ChatRole.Tool, message.Role);
        AIContent result = Assert.Single(message.Contents);
        if (approval && !replyWithFunctionResult)
        {
            var decision = Assert.IsType<ToolApprovalResponseContent>(result);
            Assert.Equal("internal-approval", decision.RequestId);
            Assert.True(decision.Approved);
        }
        else
        {
            var functionResult = Assert.IsType<FunctionResultContent>(result);
            Assert.Equal("internal-call", functionResult.CallId);
            Assert.Equal(3, Assert.IsType<int>(functionResult.Result));
        }
    }

    /// <summary>
    /// Verifies that an unsupported execution environment is rejected before it can create a workflow session.
    /// </summary>
    [Theory]
    [InlineData(false, "Implicit checkpointing is supported only for InProcess")]
    [InlineData(true, "WorkflowSession requires an InProcessExecutionEnvironment")]
    public void WorkflowSession_RejectsUnsupportedExecutionEnvironment(bool checkpointingEnabled, string diagnostic)
    {
        // Arrange
        var environment = new Mock<IWorkflowExecutionEnvironment>();
        environment.SetupGet(env => env.IsCheckpointingEnabled).Returns(checkpointingEnabled);
        Workflow workflow = new WorkflowBuilder(new QuantityRequestExecutor()).Build();

        // Act
        var exception = Assert.Throws<InvalidOperationException>(() => new WorkflowSession(workflow, "session", environment.Object));

        // Assert
        Assert.Contains(diagnostic, exception.Message, StringComparison.Ordinal);
    }

    /// <summary>A session with its own checkpoint history cannot be restored into an externally checkpointed environment.</summary>
    [Fact]
    public void WorkflowSession_RestoreRejectsConflictingCheckpointManager()
    {
        // Arrange
        Workflow workflow = new WorkflowBuilder(new QuantityRequestExecutor()).Build();
        var saved = new WorkflowSession(workflow, "session", InProcessExecution.Lockstep).Serialize();
        var environment = InProcessExecution.Lockstep.WithCheckpointing(CheckpointManager.CreateInMemory());

        // Act
        var exception = Assert.Throws<ArgumentException>(() => new WorkflowSession(workflow, saved, environment));

        // Assert
        Assert.Equal("executionEnvironment", exception.ParamName);
        Assert.Contains("externalized checkpoint manager", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void ResolveEnvelopeType_ReturnsPortTypeWhenPortDeclaresMatchingType()
    {
        Type live = typeof(TestEnvelope);
        RequestPort port = new("port-1", live, typeof(object));
        Dictionary<string, RequestPort> ports = new() { [port.Id] = port };
        RequestPortInfo portInfo = new(new TypeId(live), new TypeId(typeof(object)), port.Id);

        Assert.Equal(live, WorkflowSession.ResolveEnvelopeType(portInfo, ports));
    }

    [Fact]
    public void ResolveEnvelopeType_ResolvesAcrossAssemblyVersionMutation()
    {
        Type live = typeof(TestEnvelope);
        RequestPort port = new("port-1", live, typeof(object));
        Dictionary<string, RequestPort> ports = new() { [port.Id] = port };

        string simpleAssemblyName = live.Assembly.GetName().Name!;
        string mutatedAssemblyName = $"{simpleAssemblyName}, Version=99.0.0.0, Culture=neutral, PublicKeyToken=null";
        RequestPortInfo portInfo = new(new TypeId(mutatedAssemblyName, live.FullName!), new TypeId(typeof(object)), port.Id);

        Assert.Equal(live, WorkflowSession.ResolveEnvelopeType(portInfo, ports));
    }

    [Fact]
    public void ResolveEnvelopeType_ResolvesAcrossGenericArgumentVersionMutation()
    {
        Type live = typeof(List<ChatMessage>);
        RequestPort port = new("port-1", live, typeof(object));
        Dictionary<string, RequestPort> ports = new() { [port.Id] = port };

        string outerSimpleName = live.Assembly.GetName().Name!;
        string innerSimpleName = typeof(ChatMessage).Assembly.GetName().Name!;
        string mutatedTypeName = $"System.Collections.Generic.List`1[[Microsoft.Extensions.AI.ChatMessage, {innerSimpleName}, Version=99.0.0.0, Culture=neutral, PublicKeyToken=null]]";
        RequestPortInfo portInfo = new(new TypeId(outerSimpleName, mutatedTypeName), new TypeId(typeof(object)), port.Id);

        Assert.Equal(live, WorkflowSession.ResolveEnvelopeType(portInfo, ports));
    }

    [Fact]
    public void ResolveEnvelopeType_ReturnsNullWhenPortIdIsUnknown()
    {
        Dictionary<string, RequestPort> ports = new()
        {
            ["port-1"] = new RequestPort("port-1", typeof(TestEnvelope), typeof(object)),
        };
        RequestPortInfo portInfo = new(new TypeId(typeof(TestEnvelope)), new TypeId(typeof(object)), "missing-port");

        Assert.Null(WorkflowSession.ResolveEnvelopeType(portInfo, ports));
    }

    [Fact]
    public void ResolveEnvelopeType_ReturnsNullWhenRecordedTypeDoesNotMatchPortType()
    {
        Dictionary<string, RequestPort> ports = new()
        {
            ["port-1"] = new RequestPort("port-1", typeof(TestEnvelope), typeof(object)),
        };
        RequestPortInfo portInfo = new(new TypeId("Some.Unloaded.Assembly", "Some.Unknown.Type"), new TypeId(typeof(object)), "port-1");

        Assert.Null(WorkflowSession.ResolveEnvelopeType(portInfo, ports));
    }

    [Fact]
    public void TryGetRequestEnvelope_ReturnsEnvelopeWhenPortDeclaresEnvelopeType()
    {
        RequestPort port = new("port-1", typeof(TestEnvelope), typeof(object));
        Dictionary<string, RequestPort> ports = new() { [port.Id] = port };
        ExternalRequest request = ExternalRequest.Create(port, new TestEnvelope());

        Assert.True(WorkflowSession.TryGetRequestEnvelope(request, ports, out IExternalRequestEnvelope? envelope));
        Assert.True(envelope is TestEnvelope);
    }

    [Fact]
    public void TryGetRequestEnvelope_ReturnsFalseWhenPortTypeIsNotEnvelope()
    {
        RequestPort port = new("port-1", typeof(string), typeof(object));
        Dictionary<string, RequestPort> ports = new() { [port.Id] = port };
        ExternalRequest request = ExternalRequest.Create(port, "not-an-envelope");

        Assert.False(WorkflowSession.TryGetRequestEnvelope(request, ports, out IExternalRequestEnvelope? envelope));
        Assert.Null(envelope);
    }

    [Fact]
    public void TryGetRequestEnvelope_ReturnsFalseWhenRecordedTypeDoesNotMatchPortType()
    {
        RequestPort port = new("port-1", typeof(TestEnvelope), typeof(object));
        Dictionary<string, RequestPort> ports = new() { [port.Id] = port };
        RequestPortInfo recordedPortInfo = new(new TypeId("Some.Unloaded.Assembly", "Some.Unknown.Type"), new TypeId(typeof(object)), port.Id);
        ExternalRequest request = new(recordedPortInfo, "req-1", new PortableValue(new TestEnvelope()));

        Assert.False(WorkflowSession.TryGetRequestEnvelope(request, ports, out IExternalRequestEnvelope? envelope));
        Assert.Null(envelope);
    }

    /// <summary>
    /// A typed request port delivers an integer result and rejects null or incompatible values.
    /// </summary>
    [Theory]
    [InlineData(null, typeof(NotSupportedException), "Null result is not supported")]
    [InlineData("not a quantity", typeof(InvalidOperationException), "Unexpected result type")]
    [InlineData(3, null, null)]
    public async Task TypedRequestPort_ValidatesToolResultBeforeDeliveryAsync(object? result, Type? exceptionType, string? diagnostic)
    {
        // Arrange
        List<int> received = [];
        QuantityRequestExecutor start = new();
        RequestPort port = RequestPort.Create<string, int>("quantity");
        Workflow workflow = new WorkflowBuilder(start).AddEdge(start, port).AddEdge(port, new QuantityResponseExecutor(received)).Build();
        AIAgent agent = workflow.AsAIAgent();
        AgentSession session = await agent.CreateSessionAsync();
        List<AgentResponseUpdate> initial = await agent.RunStreamingAsync("Start", session).ToListAsync();
        var call = Assert.Single(initial.Where(update => update.RawRepresentation is RequestInfoEvent)
            .SelectMany(update => update.Contents.OfType<FunctionCallContent>()));
        ChatMessage reply = new(ChatRole.Tool, [new FunctionResultContent(call.CallId, result)]);

        // Act
        if (exceptionType is not null)
        {
            var error = await Assert.ThrowsAsync(exceptionType, async () => await agent.RunStreamingAsync(reply, session).ToListAsync());

            // Assert
            Assert.NotNull(diagnostic);
            Assert.Contains(diagnostic, error.Message, StringComparison.Ordinal);
            Assert.Empty(received);
            return;
        }

        var updates = await agent.RunStreamingAsync(reply, session).ToListAsync();

        // Assert
        Assert.Empty(updates.SelectMany(update => update.Contents.OfType<ErrorContent>()));
        Assert.Equal(3, Assert.Single(received));
    }

    [Theory]
    [InlineData(false, 1)]
    [InlineData(true, 1)]
    [InlineData(true, 2)]
    public async Task CompletedResponseHandlerIsNotRepeatedAfterDownstreamFailureAsync(bool wrappedResponse, int consumerCount)
    {
        // Arrange
        ApprovalStartExecutor start = new();
        RequestPort port = RequestPort.Create<ToolApprovalRequestContent, ToolApprovalResponseContent>("approval");
        int responseInvocations = 0;
        void onInvocation() => Interlocked.Increment(ref responseInvocations);
        DownstreamFailureExecutor failure = new();
        WorkflowBuilder builder = new WorkflowBuilder(start).AddEdge(start, port);
        for (int i = 0; i < consumerCount; i++)
        {
            Executor responseHandler = wrappedResponse
                ? new ApprovalResponseExecutor<ExternalResponse>($"response-{i}", onInvocation)
                : new ApprovalResponseExecutor<ToolApprovalResponseContent>($"response-{i}", onInvocation);
            builder.AddEdge(port, responseHandler).AddEdge(responseHandler, failure);
        }

        Workflow workflow = builder.Build();
        AIAgent agent = workflow.AsAIAgent(includeExceptionDetails: true);
        AgentSession session = await agent.CreateSessionAsync();
        List<AgentResponseUpdate> initialUpdates = await agent.RunStreamingAsync("start", session).ToListAsync();
        ToolApprovalRequestContent approval = Assert.Single(
            initialUpdates.SelectMany(update => update.Contents).OfType<ToolApprovalRequestContent>());
        ChatMessage response = new(ChatRole.User, [approval.CreateResponse(approved: true)]);

        // Act
        List<AgentResponseUpdate> failedUpdates = await agent.RunStreamingAsync(response, session).ToListAsync();
        JsonElement serializedSession = await agent.SerializeSessionAsync(session);
        AgentSession recoveredSession = await agent.DeserializeSessionAsync(serializedSession);
        List<AgentResponseUpdate> resumedUpdates = await agent.RunStreamingAsync(response, recoveredSession).ToListAsync();

        // Assert
        Assert.Contains(failedUpdates.SelectMany(update => update.Contents).OfType<ErrorContent>(),
            error => error.Message.Contains("downstream failure", StringComparison.Ordinal));
        Assert.Contains(resumedUpdates.SelectMany(update => update.Contents).OfType<ErrorContent>(),
            error => error.Message.Contains("downstream failure", StringComparison.Ordinal));
        Assert.Equal(consumerCount, responseInvocations);
    }
}
