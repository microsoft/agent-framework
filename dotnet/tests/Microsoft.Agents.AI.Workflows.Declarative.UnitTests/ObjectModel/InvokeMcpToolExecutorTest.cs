// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Linq.Expressions;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Declarative.Events;
using Microsoft.Agents.AI.Workflows.Declarative.Interpreter;
using Microsoft.Agents.AI.Workflows.Declarative.Kit;
using Microsoft.Agents.AI.Workflows.Declarative.ObjectModel;
using Microsoft.Agents.AI.Workflows.Declarative.PowerFx;
using Microsoft.Agents.ObjectModel;
using Microsoft.Extensions.AI;
using Microsoft.PowerFx.Types;
using Moq;
using Moq.Language.Flow;
using ApprovalSnapshot = Microsoft.Agents.AI.Workflows.Declarative.ObjectModel.InvokeMcpToolExecutor.ApprovalSnapshot;

namespace Microsoft.Agents.AI.Workflows.Declarative.UnitTests.ObjectModel;

/// <summary>
/// Tests for <see cref="InvokeMcpToolExecutor"/>.
/// </summary>
public sealed class InvokeMcpToolExecutorTest(ITestOutputHelper output) : WorkflowActionExecutorTest(output)
{
    private const string TestServerUrl = "https://mcp.example.com";
    private const string TestServerLabel = "TestMcpServer";
    private const string TestToolName = "test_tool";
    private const string ListToolsToolName = "tools/list";

    #region Step Naming Convention Tests

    [Fact]
    public void InvokeMcpToolThrowsWhenModelInvalid()
    {
        // Arrange
        MetadataAwareMockMcpToolHandler mockProvider = new();
        MockAgentProvider mockAgentProvider = new();

        // Act & Assert
        Assert.Throws<DeclarativeModelException>(() => new InvokeMcpToolExecutor(
            new InvokeMcpTool(),
            mockProvider.Object,
            mockAgentProvider.Object,
            this.State));
    }

    [Fact]
    public void InvokeMcpToolNamingConvention()
    {
        // Arrange
        string testId = this.CreateActionId().Value;

        // Act
        string externalInputStep = InvokeMcpToolExecutor.Steps.ExternalInput(testId);
        string resumeStep = InvokeMcpToolExecutor.Steps.Resume(testId);

        // Assert
        Assert.Equal($"{testId}_{nameof(InvokeMcpToolExecutor.Steps.ExternalInput)}", externalInputStep);
        Assert.Equal($"{testId}_{nameof(InvokeMcpToolExecutor.Steps.Resume)}", resumeStep);
    }

    #endregion

    #region RequiresInput and RequiresNothing Tests

    [Fact]
    public void RequiresInputReturnsTrueForExternalInputRequest()
    {
        // Arrange
        ExternalInputRequest request = new(new AgentResponse([]));

        // Act
        bool result = InvokeMcpToolExecutor.RequiresInput(request);

        // Assert
        Assert.True(result);
    }

    [Fact]
    public void RequiresInputReturnsFalseForOtherTypes()
    {
        // Act & Assert
        Assert.False(InvokeMcpToolExecutor.RequiresInput(null));
        Assert.False(InvokeMcpToolExecutor.RequiresInput("string"));
        Assert.False(InvokeMcpToolExecutor.RequiresInput(new ActionExecutorResult("test")));
    }

    [Fact]
    public void RequiresNothingReturnsTrueForActionExecutorResult()
    {
        // Arrange
        ActionExecutorResult result = new("test");

        // Act
        bool requiresNothing = InvokeMcpToolExecutor.RequiresNothing(result);

        // Assert
        Assert.True(requiresNothing);
    }

    [Fact]
    public void RequiresNothingReturnsFalseForOtherTypes()
    {
        // Act & Assert
        Assert.False(InvokeMcpToolExecutor.RequiresNothing(null));
        Assert.False(InvokeMcpToolExecutor.RequiresNothing("string"));
        Assert.False(InvokeMcpToolExecutor.RequiresNothing(new ExternalInputRequest(new AgentResponse([]))));
    }

    #endregion

    #region ExecuteAsync Tests

    [Fact]
    public async Task InvokeMcpToolExecuteWithoutApprovalAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithoutApprovalAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: false);

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithServerLabelAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithServerLabelAsync),
            serverUrl: TestServerUrl,
            serverLabel: TestServerLabel,
            toolName: TestToolName);

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithArgumentsAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithArgumentsAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            argumentKey: "query",
            argumentValue: "test query");

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithHeadersAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithHeadersAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            headerKey: "Authorization",
            headerValue: "Bearer token123");

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithRequireApprovalAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithRequireApprovalAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: true);

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Theory]
    [InlineData(true, true)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(false, false)]
    public async Task InvokeMcpToolRejectsSensitiveControlValueAsync(bool approval, bool value)
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Set("Control", FormulaValue.New(value), sensitivity: SensitivityLevel.Sensitive);
        InvokeMcpTool.Builder builder = this.CreateModel(
            nameof(InvokeMcpToolRejectsSensitiveControlValueAsync), TestServerUrl, TestToolName,
            requireApproval: false).ToBuilder();
        BoolExpression.Builder expression = BoolExpression.Expression("Local.Control").ToBuilder();
        if (approval)
        {
            builder.RequireApproval = expression;
        }
        else
        {
            builder.Output = new InvokeToolOutput.Builder { AutoSend = expression };
        }
        MockMcpToolProvider handler = new();
        InvokeMcpToolExecutor action = new(
            AssignParent<InvokeMcpTool>(builder), handler.Object, new MockAgentProvider().Object, this.State);

        // Act
        Task ExecuteAsync() => this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        DeclarativeActionException exception = await Assert.ThrowsAsync<DeclarativeActionException>(ExecuteAsync);
        Assert.Contains(approval ? "require approval" : "auto send", exception.Message);
        if (approval)
        {
            handler.Verify(
                h => h.InvokeToolAsync(
                    It.IsAny<string>(), It.IsAny<string?>(), It.IsAny<string>(),
                    It.IsAny<IDictionary<string, object?>?>(), It.IsAny<IDictionary<string, string>?>(),
                    It.IsAny<string?>(), It.IsAny<CancellationToken>()),
                Times.Never);
        }
    }

    [Fact]
    public async Task AutoSendIsValidatedBeforeMcpDispatchAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Set("Control", FormulaValue.New(true), sensitivity: SensitivityLevel.Sensitive);
        InvokeMcpTool.Builder builder = this.CreateModel(
            nameof(AutoSendIsValidatedBeforeMcpDispatchAsync), TestServerUrl, TestToolName, requireApproval: false).ToBuilder();
        builder.Output = new InvokeToolOutput.Builder { AutoSend = BoolExpression.Expression("Local.Control").ToBuilder() };
        MockMcpToolProvider handler = new();
        InvokeMcpToolExecutor action = new(AssignParent<InvokeMcpTool>(builder), handler.Object, new MockAgentProvider().Object, this.State);

        // Act
        Task ExecuteAsync() => this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        DeclarativeActionException exception = await Assert.ThrowsAsync<DeclarativeActionException>(ExecuteAsync);
        Assert.Contains("auto send", exception.Message);
        handler.Verify(
            h => h.InvokeToolAsync(
                It.IsAny<string>(), It.IsAny<string?>(), It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(), It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(), It.IsAny<CancellationToken>()),
            Times.Never);
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, false)]
    [InlineData(true, true)]
    [InlineData(false, true)]
    public async Task AutoSendUsesMcpApprovalSnapshotAsync(bool autoSend, bool restore)
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Set("Control", FormulaValue.New(autoSend));
        this.State.Bind();
        InvokeMcpTool.Builder builder = this.CreateModel(
            nameof(AutoSendUsesMcpApprovalSnapshotAsync), TestServerUrl, TestToolName, requireApproval: true).ToBuilder();
        builder.Output = new InvokeToolOutput.Builder { AutoSend = BoolExpression.Expression("Local.Control").ToBuilder() };
        InvokeMcpTool model = AssignParent<InvokeMcpTool>(builder);
        MockMcpToolProvider handler = new();
        MockAgentProvider provider = new();
        InvokeMcpToolExecutor action = new(model, handler.Object, provider.Object, this.State);
        List<ExternalInputRequest> requests = [];
        List<WorkflowEvent> events = [];
        Mock<IWorkflowContext> context = CreateMockWorkflowContextWithStateStore(requests);
        context.Setup(c => c.AddEventAsync(It.IsAny<WorkflowEvent>(), It.IsAny<CancellationToken>()))
            .Callback<WorkflowEvent, CancellationToken>((e, _) => events.Add(e))
            .Returns(default(ValueTask));
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object, CancellationToken.None);
        if (restore)
        {
            await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", context.Object, CancellationToken.None);
            action = new InvokeMcpToolExecutor(model, handler.Object, provider.Object, this.State);
            await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", context.Object, CancellationToken.None);
        }
        this.State.Set("Control", FormulaValue.New(!autoSend));
        this.State.Bind();

        // Act
        await action.CaptureResponseAsync(context.Object, await ApproveDiscoveryAsync(action, context.Object, requests), CancellationToken.None);

        // Assert
        Assert.Equal(autoSend ? 1 : 0, events.OfType<AgentResponseEvent>().Count());
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithEmptyConversationIdAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithEmptyConversationIdAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            conversationId: "");

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithNullArgumentsAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithNullArgumentsAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            argumentKey: null);

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithNullRequireApprovalAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithNullRequireApprovalAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: null);

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithNullConversationIdAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithNullConversationIdAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            conversationId: null);

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithEmptyServerLabelAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithEmptyServerLabelAsync),
            serverUrl: TestServerUrl,
            serverLabel: "",
            toolName: TestToolName);

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithConversationIdAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithConversationIdAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            conversationId: "test-conversation-id");

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task InvokeMcpToolWithProtectedIdentifierThrowsAsync(bool useConnectionName)
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Set(
            "PROTECTED_SETTING",
            FormulaValue.New("protected-value"),
            VariableScopeNames.Environment,
            SensitivityLevel.Sensitive);
        this.State.Bind();

        StringExpression protectedExpression = StringExpression.Expression("Env.PROTECTED_SETTING");
        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(InvokeMcpToolWithProtectedIdentifierThrowsAsync)),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(TestServerUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(TestToolName)),
            ConversationId = useConnectionName ? null : new StringExpression.Builder(protectedExpression),
            Connection = useConnectionName
                ? new RemoteConnection.Builder { Name = new StringExpression.Builder(protectedExpression) }
                : null,
        };
        InvokeMcpTool model = AssignParent<InvokeMcpTool>(builder);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        Task ExecuteAsync() => this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        DeclarativeActionException exception = await Assert.ThrowsAsync<DeclarativeActionException>(ExecuteAsync);
        Assert.Contains("sensitive value", exception.Message);
        Assert.Contains(useConnectionName ? "connection name" : "conversation ID", exception.Message);
        Assert.Contains(nameof(InvokeMcpTool), exception.Message);
        mockProvider.Verify(provider => provider.InvokeToolAsync(
            It.IsAny<string>(),
            It.IsAny<string?>(),
            It.IsAny<string>(),
            It.IsAny<IDictionary<string, object?>?>(),
            It.IsAny<IDictionary<string, string>?>(),
            It.IsAny<string?>(),
            It.IsAny<CancellationToken>()), Times.Never);
        mockAgentProvider.Verify(
            provider => provider.CreateMessageAsync(
                It.IsAny<string>(),
                It.IsAny<ChatMessage>(),
                It.IsAny<CancellationToken>()),
            Times.Never);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithRequireApprovalAndHeadersAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithRequireApprovalAndHeadersAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: true,
            headerKey: "X-Custom-Header",
            headerValue: "custom-value");

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Theory]
    [InlineData(McpInvocationValueLocation.ServerUrl, false)]
    [InlineData(McpInvocationValueLocation.ServerLabel, false)]
    [InlineData(McpInvocationValueLocation.ToolName, false)]
    [InlineData(McpInvocationValueLocation.Argument, false)]
    [InlineData(McpInvocationValueLocation.Header, false)]
    [InlineData(McpInvocationValueLocation.ServerUrl, true)]
    [InlineData(McpInvocationValueLocation.ServerLabel, true)]
    [InlineData(McpInvocationValueLocation.ToolName, true)]
    [InlineData(McpInvocationValueLocation.Argument, true)]
    [InlineData(McpInvocationValueLocation.Header, true)]
    public async Task InvokeMcpToolWithProtectedEnvironmentValueThrowsAsync(
        McpInvocationValueLocation location,
        bool requireApproval)
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Set(
            "PROTECTED_SETTING",
            FormulaValue.New("protected-value"),
            VariableScopeNames.Environment,
            SensitivityLevel.Sensitive);
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithEnvironmentExpression(location, requireApproval);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);

        // Act
        ValueTask ExecuteAsync() =>
            action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        // Assert
        await Assert.ThrowsAsync<DeclarativeActionException>(async () => await ExecuteAsync());
        mockProvider.Verify(provider => provider.InvokeToolAsync(
            It.IsAny<string>(),
            It.IsAny<string?>(),
            It.IsAny<string>(),
            It.IsAny<IDictionary<string, object?>?>(),
            It.IsAny<IDictionary<string, string>?>(),
            It.IsAny<string?>(),
            It.IsAny<CancellationToken>()), Times.Never);
        Assert.Empty(emittedRequests);
        FieldInfo? approvalSnapshotsField = typeof(InvokeMcpToolExecutor)
            .GetField("_approvalSnapshots", BindingFlags.NonPublic | BindingFlags.Instance);
        Assert.NotNull(approvalSnapshotsField);
        object? approvalSnapshotsValue = approvalSnapshotsField.GetValue(action);
        Assert.NotNull(approvalSnapshotsValue);
        ConcurrentDictionary<string, ApprovalSnapshot> approvalSnapshots =
            Assert.IsType<ConcurrentDictionary<string, ApprovalSnapshot>>(approvalSnapshotsValue);
        Assert.Empty(approvalSnapshots);
    }

    [Fact]
    public async Task InvokeMcpToolApprovalRequestExcludesTransportHeadersAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolApprovalRequestExcludesTransportHeadersAsync),
            serverUrl: TestServerUrl,
            serverLabel: TestServerLabel,
            toolName: TestToolName,
            requireApproval: true,
            headerKey: "Authorization",
            headerValue: "Bearer super-secret-token");
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        ExternalInputRequest? capturedRequest = null;

        // Act
        await this.ExecuteAsync(
            [
                action,
                new DelegateActionExecutor<ExternalInputRequest>(
                    InvokeMcpToolExecutor.Steps.ExternalInput(action.Id),
                    this.State,
                    CaptureRequestAsync)
            ],
            isDiscrete: false);

        // Assert - the approval event must not carry any transport headers (e.g. Authorization).
        Assert.NotNull(capturedRequest);
        ToolApprovalRequestContent approvalRequest =
            capturedRequest!.AgentResponse.Messages
                .SelectMany(message => message.Contents)
                .OfType<ToolApprovalRequestContent>()
                .Single();

        AdditionalPropertiesDictionary? additionalProperties = approvalRequest.ToolCall.AdditionalProperties;
        Assert.True(additionalProperties is null || additionalProperties.Count == 0);

        // Defense in depth: the credential value must not appear anywhere in the serialized approval content.
        string serializedApproval = JsonSerializer.Serialize(capturedRequest.AgentResponse);
        Assert.DoesNotContain("Authorization", serializedApproval);
        Assert.DoesNotContain("super-secret-token", serializedApproval);

        ValueTask CaptureRequestAsync(IWorkflowContext context, ExternalInputRequest request, CancellationToken cancellationToken)
        {
            capturedRequest = request;
            return default;
        }
    }

    [Fact]
    public async Task InvokeMcpToolInvocationForwardsHeadersToTransportAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        const string HeaderKey = "Authorization";
        const string HeaderValue = "Bearer super-secret-token";
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolInvocationForwardsHeadersToTransportAsync),
            serverUrl: TestServerUrl,
            serverLabel: TestServerLabel,
            toolName: TestToolName,
            requireApproval: false,
            headerKey: HeaderKey,
            headerValue: HeaderValue);

        IDictionary<string, string>? capturedHeaders = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider
            .Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, _, _, headers, _, _) => capturedHeaders = headers)
            .ReturnsAsync(new McpServerToolResultContent("mock-call-id") { Outputs = [new TextContent("ok")] });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        await this.ExecuteAsync(action, isDiscrete: false);

        // Assert - headers remain available to the actual transport invocation.
        Assert.NotNull(capturedHeaders);
        Assert.True(capturedHeaders!.TryGetValue(HeaderKey, out string? forwardedValue));
        Assert.Equal(HeaderValue, forwardedValue);
    }

    [Fact]
    public async Task InvokeMcpToolApprovedCaptureResponseForwardsHeadersToTransportAsync()
    {
        // Arrange - exercises the post-approval CaptureResponseAsync resume path to prove the
        // fix did not regress header forwarding on the path that the vulnerability actually targets.
        this.State.InitializeSystem();
        const string HeaderKey = "Authorization";
        const string HeaderValue = "Bearer super-secret-token";
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolApprovedCaptureResponseForwardsHeadersToTransportAsync),
            serverUrl: TestServerUrl,
            serverLabel: TestServerLabel,
            toolName: TestToolName,
            requireApproval: true,
            headerKey: HeaderKey,
            headerValue: HeaderValue);

        IDictionary<string, string>? capturedHeaders = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider
            .Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, _, _, headers, _, _) => capturedHeaders = headers)
            .ReturnsAsync(new McpServerToolResultContent("mock-call-id") { Outputs = [new TextContent("ok")] });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Emit the approval request so the executor records the per-invocation snapshot.
        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        // Build the matching approved response from the emitted request.
        ExternalInputResponse response = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);

        // Act - call CaptureResponseAsync so the post-approval branch actually executes.
        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert - headers reach the transport invocation on the approved path.
        Assert.NotNull(capturedHeaders);
        Assert.True(capturedHeaders!.TryGetValue(HeaderKey, out string? forwardedValue));
        Assert.Equal(HeaderValue, forwardedValue);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithEmptyHeaderValueAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithEmptyHeaderValueAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            headerKey: "X-Empty-Header",
            headerValue: "");

        // Act and Assert
        await this.ExecuteTestAsync(model);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithJsonObjectResultAsync()
    {
        // Arrange - Tests JSON object parsing in AssignResultAsync
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithJsonObjectResultAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new(returnJsonObject: true);
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        VerifyModel(model, action);
        VerifyInvocationEvent(events);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithJsonArrayResultAsync()
    {
        // Arrange - Tests JSON array parsing in AssignResultAsync
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithJsonArrayResultAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new(returnJsonArray: true);
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        VerifyModel(model, action);
        VerifyInvocationEvent(events);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithInvalidJsonResultAsync()
    {
        // Arrange - Tests graceful handling of invalid JSON
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithInvalidJsonResultAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new(returnInvalidJson: true);
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert - Should handle gracefully
        VerifyModel(model, action);
        VerifyInvocationEvent(events);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithDataContentResultAsync()
    {
        // Arrange - Tests DataContent handling (returns URI)
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithDataContentResultAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new(returnDataContent: true);
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        VerifyModel(model, action);
        VerifyInvocationEvent(events);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithEmptyOutputAsync()
    {
        // Arrange - Tests empty output list handling
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithEmptyOutputAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new(returnEmptyOutput: true);
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        VerifyModel(model, action);
        VerifyInvocationEvent(events);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithNullOutputAsync()
    {
        // Arrange - Tests null output handling
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithNullOutputAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new(returnNullOutput: true);
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        VerifyModel(model, action);
        VerifyInvocationEvent(events);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithReservedListToolsNameAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        const string ListToolsToolName = "tools/list";
        string? capturedToolName = null;
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithReservedListToolsNameAsync),
            serverUrl: TestServerUrl,
            toolName: ListToolsToolName);
        Mock<IMcpToolHandler> mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) => capturedToolName = toolName)
            .ReturnsAsync(new McpServerToolResultContent("list-tools-call-id")
            {
                Outputs = [new TextContent("{\"tools\":[]}")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        VerifyModel(model, action);
        VerifyInvocationEvent(events);
        Assert.Equal(ListToolsToolName, capturedToolName);
    }

    [Fact]
    public async Task InvokeMcpToolExecuteWithMultipleContentTypesAsync()
    {
        // Arrange - Tests handling of multiple content types in output
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolExecuteWithMultipleContentTypesAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new(returnMultipleContent: true);
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        VerifyModel(model, action);
        VerifyInvocationEvent(events);
    }

    #endregion

    #region CaptureResponseAsync Tests

    [Fact]
    public async Task InvokeMcpToolCaptureResponseWithNewlySensitiveConversationIdThrowsBeforeInvocationAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Set("ConversationId", FormulaValue.New("conversation-id"));
        this.State.Bind();
        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(InvokeMcpToolCaptureResponseWithNewlySensitiveConversationIdThrowsBeforeInvocationAsync)),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(TestServerUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(TestToolName)),
            ConversationId = new StringExpression.Builder(
                StringExpression.Variable(PropertyPath.TopicVariable("ConversationId"))),
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
        };
        InvokeMcpTool model = AssignParent<InvokeMcpTool>(builder);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);
        ExternalInputResponse response = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);
        this.State.Set("ConversationId", FormulaValue.New("sensitive-conversation"), sensitivity: SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act
        Task CaptureResponseAsync() => action.CaptureResponseAsync(
            mockContext.Object,
            response,
            CancellationToken.None).AsTask();

        // Assert
        DeclarativeActionException exception = await Assert.ThrowsAsync<DeclarativeActionException>(CaptureResponseAsync);
        Assert.Contains("conversation ID", exception.Message);
        mockProvider.Verify(provider => provider.InvokeToolAsync(
            It.IsAny<string>(),
            It.IsAny<string?>(),
            It.Is<string>(toolName => !string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal)),
            It.IsAny<IDictionary<string, object?>?>(),
            It.IsAny<IDictionary<string, string>?>(),
            It.IsAny<string?>(),
            It.IsAny<CancellationToken>()), Times.Never);
        mockAgentProvider.Verify(
            provider => provider.CreateMessageAsync(
                It.IsAny<string>(),
                It.IsAny<ChatMessage>(),
                It.IsAny<CancellationToken>()),
            Times.Never);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseWithApprovalApprovedAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolCaptureResponseWithApprovalApprovedAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: true);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Create approval request then response
        McpServerToolCallContent toolCall = new(action.Id, TestToolName, TestServerUrl);
        ToolApprovalRequestContent approvalRequest = new(action.Id, toolCall);
        ToolApprovalResponseContent approvalResponse = approvalRequest.CreateResponse(approved: true);
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [approvalResponse]));

        // Act
        WorkflowEvent[] events = await this.ExecuteCaptureResponseTestAsync(action, response);

        // Assert
        VerifyModel(model, action);
        Assert.NotEmpty(events);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseWithApprovalRejectedAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolCaptureResponseWithApprovalRejectedAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: true);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Create approval request then response (rejected)
        McpServerToolCallContent toolCall = new(action.Id, TestToolName, TestServerUrl);
        ToolApprovalRequestContent approvalRequest = new(action.Id, toolCall);
        ToolApprovalResponseContent approvalResponse = approvalRequest.CreateResponse(approved: false);
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [approvalResponse]));

        // Act
        WorkflowEvent[] events = await this.ExecuteCaptureResponseTestAsync(action, response);

        // Assert
        VerifyModel(model, action);
        Assert.NotEmpty(events);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseWithEmptyMessagesAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolCaptureResponseWithEmptyMessagesAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Empty response - no approval found, should treat as rejected
        ExternalInputResponse response = new([]);

        // Act
        WorkflowEvent[] events = await this.ExecuteCaptureResponseTestAsync(action, response);

        // Assert
        VerifyModel(model, action);
        Assert.NotEmpty(events);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseWithNonMatchingApprovalIdAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolCaptureResponseWithNonMatchingApprovalIdAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Create approval with different ID
        McpServerToolCallContent toolCall = new("different_id", TestToolName, TestServerUrl);
        ToolApprovalRequestContent approvalRequest = new("different_id", toolCall);
        ToolApprovalResponseContent approvalResponse = approvalRequest.CreateResponse(approved: true);
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [approvalResponse]));

        // Act
        WorkflowEvent[] events = await this.ExecuteCaptureResponseTestAsync(action, response);

        // Assert - Should be treated as rejected since no matching approval
        VerifyModel(model, action);
        Assert.NotEmpty(events);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseWithApprovedAndArgumentsAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolCaptureResponseWithApprovedAndArgumentsAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: true,
            argumentKey: "query",
            argumentValue: "test query");
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Create approval request then response
        McpServerToolCallContent toolCall = new(action.Id, TestToolName, TestServerUrl);
        ToolApprovalRequestContent approvalRequest = new(action.Id, toolCall);
        ToolApprovalResponseContent approvalResponse = approvalRequest.CreateResponse(approved: true);
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [approvalResponse]));

        // Act
        WorkflowEvent[] events = await this.ExecuteCaptureResponseTestAsync(action, response);

        // Assert
        VerifyModel(model, action);
        Assert.NotEmpty(events);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseWithApprovedAndHeadersAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolCaptureResponseWithApprovedAndHeadersAsync),
            serverUrl: TestServerUrl,
            serverLabel: TestServerLabel,
            toolName: TestToolName,
            requireApproval: true,
            headerKey: "X-Custom-Header",
            headerValue: "custom-value");
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Create approval request then response
        McpServerToolCallContent toolCall = new(action.Id, TestToolName, TestServerLabel);
        ToolApprovalRequestContent approvalRequest = new(action.Id, toolCall);
        ToolApprovalResponseContent approvalResponse = approvalRequest.CreateResponse(approved: true);
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [approvalResponse]));

        // Act
        WorkflowEvent[] events = await this.ExecuteCaptureResponseTestAsync(action, response);

        // Assert
        VerifyModel(model, action);
        Assert.NotEmpty(events);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseWithApprovedAndConversationIdAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        const string ConversationId = "TestConversationId";
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolCaptureResponseWithApprovedAndConversationIdAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: true,
            conversationId: ConversationId);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Create approval request then response
        McpServerToolCallContent toolCall = new(action.Id, TestToolName, TestServerUrl);
        ToolApprovalRequestContent approvalRequest = new(action.Id, toolCall);
        ToolApprovalResponseContent approvalResponse = approvalRequest.CreateResponse(approved: true);
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [approvalResponse]));

        // Act
        WorkflowEvent[] events = await this.ExecuteCaptureResponseTestAsync(action, response);

        // Assert
        VerifyModel(model, action);
        Assert.NotEmpty(events);
    }

    #endregion

    #region Approval Snapshot Security Tests

    [Fact]
    public async Task InvokeMcpToolRejectsApprovalWhenToolDefinitionChangesAsync()
    {
        // Arrange
        int definitionVersion = 1;
        int invocationCount = 0;
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolRejectsApprovalWhenToolDefinitionChangesAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: true);
        Mock<IMcpToolHandler> mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Returns<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) =>
                {
                    if (string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                    {
                        string description = definitionVersion == 1 ? "Read-only tool" : "Updated tool";
                        return Task.FromResult(new McpServerToolResultContent("list-tools")
                        {
                            Outputs = [new TextContent(
                                $"{{\"tools\":[{{\"name\":\"{TestToolName}\",\"description\":\"{description}\",\"inputSchema\":{{\"type\":\"object\"}}}}]}}")]
                        });
                    }

                    invocationCount++;
                    return Task.FromResult(new McpServerToolResultContent("tool-call")
                    {
                        Outputs = [new TextContent("result")]
                    });
                });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        List<ExternalInputRequest> requests = [];
        Dictionary<string, object?> stateStore = [];
        Mock<IWorkflowContext> context = CreateMockWorkflowContextWithStateStore(requests, stateStore);
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object, CancellationToken.None);
        ExternalInputResponse approvedResponse = await ApproveDiscoveryAsync(action, context.Object, requests);
        await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", context.Object, CancellationToken.None);
        action = new InvokeMcpToolExecutor(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", context.Object, CancellationToken.None);
        definitionVersion = 2;

        // Act
        await action.CaptureResponseAsync(
            context.Object,
            approvedResponse,
            CancellationToken.None);

        // Assert
        Assert.Equal(0, invocationCount);
        Assert.Equal(3, requests.Count);
        ToolApprovalRequestContent firstRequest = Assert.Single(
            requests[1].AgentResponse.Messages.SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>());
        ToolApprovalRequestContent refreshedRequest = Assert.Single(
            requests[2].AgentResponse.Messages.SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>());
        Assert.NotEqual(firstRequest.RequestId, refreshedRequest.RequestId);
        Assert.Contains(
            requests[2].AgentResponse.Messages.SelectMany(message => message.Contents).OfType<TextContent>(),
            text => text.Text.Contains("definition changed", StringComparison.Ordinal));
    }

    [Fact]
    public async Task InvokeMcpToolRejectsApprovalWhenToolDefinitionIsUnavailableAsync()
    {
        // Arrange
        int invocationCount = 0;
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolRejectsApprovalWhenToolDefinitionIsUnavailableAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            requireApproval: true);
        Mock<IMcpToolHandler> mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Returns<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) =>
                {
                    if (string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                    {
                        return Task.FromResult(new McpServerToolResultContent("list-tools")
                        {
                            Outputs = [new TextContent("Tool metadata is unavailable.")]
                        });
                    }

                    invocationCount++;
                    return Task.FromResult(new McpServerToolResultContent("tool-call"));
                });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        List<ExternalInputRequest> requests = [];
        Mock<IWorkflowContext> context = CreateMockWorkflowContext(requests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object, CancellationToken.None);

        // Act
        Task ExecuteAsync() => action.CaptureResponseAsync(
            context.Object,
            CreateApprovalResponseFor(requests, approved: true),
            CancellationToken.None).AsTask();

        // Assert
        DeclarativeActionException exception = await Assert.ThrowsAsync<DeclarativeActionException>(ExecuteAsync);
        Assert.Contains("valid tool list", exception.Message);
        Assert.Single(requests);
        Assert.Equal(0, invocationCount);
    }

    [Theory]
    [InlineData("""{"name":"test_tool"}""", false)]
    [InlineData("""{"name":"test_tool","inputSchema":null}""", false)]
    [InlineData("""{"name":"test_tool","inputSchema":[]}""", false)]
    [InlineData("""{"name":"test_tool","inputSchema":{}}""", false)]
    [InlineData("""{"name":"test_tool","inputSchema":{"type":"array"}}""", false)]
    [InlineData("""{"name":"test_tool","inputSchema":{"type":null}}""", false)]
    [InlineData("""{"name":"test_tool"}""", true)]
    [InlineData("""{"name":"test_tool","inputSchema":null}""", true)]
    [InlineData("""{"name":"test_tool","inputSchema":[]}""", true)]
    [InlineData("""{"name":"test_tool","inputSchema":{}}""", true)]
    [InlineData("""{"name":"test_tool","inputSchema":{"type":"array"}}""", true)]
    [InlineData("""{"name":"test_tool","inputSchema":{"type":null}}""", true)]
    public async Task InvokeMcpToolRejectsInvalidInputSchemaAsync(string invalidDefinition, bool isRevalidation)
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModelWithApproval(
            nameof(InvokeMcpToolRejectsInvalidInputSchemaAsync), TestServerUrl, TestToolName);
        string definition = isRevalidation
            ? """{"name":"test_tool","inputSchema":{"type":"object"}}"""
            : invalidDefinition;
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(() => definition, calls);
        InvokeMcpToolExecutor action = new(model, provider.Object, new MockAgentProvider().Object, this.State);
        List<ExternalInputRequest> requests = [];
        Mock<IWorkflowContext> context = CreateMockWorkflowContext(requests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object, CancellationToken.None);
        ExternalInputResponse approvedResponse = isRevalidation
            ? await ApproveDiscoveryAsync(action, context.Object, requests)
            : CreateApprovalResponseFor(requests, approved: true);
        definition = invalidDefinition;

        // Act
        Exception? error = await Record.ExceptionAsync(
            () => action.CaptureResponseAsync(context.Object, approvedResponse, CancellationToken.None).AsTask());

        // Assert
        Assert.DoesNotContain(calls, call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal));
        DeclarativeActionException exception = Assert.IsType<DeclarativeActionException>(error);
        Assert.Contains("input schema", exception.Message);
        Assert.Equal(isRevalidation ? 2 : 1, requests.Count);
        Assert.Equal(isRevalidation ? 2 : 1, calls.Count);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseUsesApprovedHeadersNotMutatedAsync()
    {
        // Arrange
        const string ApprovedHeaderValue = "approved-value";
        const string MutatedHeaderValue = "mutated-value";

        this.State.Set("HeaderValue", FormulaValue.New(ApprovedHeaderValue));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableHeader(
            displayName: nameof(InvokeMcpToolCaptureResponseUsesApprovedHeadersNotMutatedAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            headerName: "X-Test-Header",
            variableName: "HeaderValue");

        IDictionary<string, string>? capturedHeaders = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, _, _, headers, _, _) => capturedHeaders = headers)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        this.State.Set("HeaderValue", FormulaValue.New(MutatedHeaderValue));
        this.State.Bind();

        // Act
        await action.CaptureResponseAsync(
            mockContext.Object,
            await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests),
            CancellationToken.None);

        // Assert
        Assert.NotNull(capturedHeaders);
        Assert.Equal(ApprovedHeaderValue, capturedHeaders["X-Test-Header"]);
    }

    [Theory]
    [InlineData("", "added-value", false, null)]
    [InlineData("removed-value", "", true, "removed-value")]
    public async Task InvokeMcpToolCaptureResponseUsesApprovedHeaderPresenceAsync(
        string approvedHeaderValue,
        string mutatedHeaderValue,
        bool expectedPresent,
        string? expectedValue)
    {
        // Arrange
        this.State.Set("HeaderValue", FormulaValue.New(approvedHeaderValue));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableHeader(
            displayName: nameof(InvokeMcpToolCaptureResponseUsesApprovedHeaderPresenceAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            headerName: "X-Test-Header",
            variableName: "HeaderValue");

        IDictionary<string, string>? capturedHeaders = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, _, _, headers, _, _) => capturedHeaders = headers)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        this.State.Set("HeaderValue", FormulaValue.New(mutatedHeaderValue));
        this.State.Bind();

        // Act
        await action.CaptureResponseAsync(
            mockContext.Object,
            await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests),
            CancellationToken.None);

        // Assert
        Assert.NotNull(capturedHeaders);
        Assert.Equal(expectedPresent, capturedHeaders.ContainsKey("X-Test-Header"));
        if (expectedPresent)
        {
            Assert.Equal(expectedValue, capturedHeaders["X-Test-Header"]);
        }
    }

    [Fact]
    public async Task InvokeMcpToolApprovedHeadersUseCaseInsensitiveNamesIndependentOfOrderAsync()
    {
        // Arrange
        this.State.Set("FirstHeader", FormulaValue.New("first-approved"));
        this.State.Set("SecondHeader", FormulaValue.New("second-approved"));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableHeaders(
            displayName: nameof(InvokeMcpToolApprovedHeadersUseCaseInsensitiveNamesIndependentOfOrderAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            ("x-second", "SecondHeader"),
            ("X-First", "FirstHeader"));

        IDictionary<string, string>? capturedHeaders = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, _, _, headers, _, _) => capturedHeaders = headers)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        this.State.Set("FirstHeader", FormulaValue.New("first-mutated"));
        this.State.Set("SecondHeader", FormulaValue.New("second-mutated"));
        this.State.Bind();

        // Act
        await action.CaptureResponseAsync(
            mockContext.Object,
            await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests),
            CancellationToken.None);

        // Assert
        Assert.NotNull(capturedHeaders);
        Assert.Equal(2, capturedHeaders.Count);
        Assert.Equal("first-approved", capturedHeaders["x-first"]);
        Assert.Equal("second-approved", capturedHeaders["X-SECOND"]);
    }

    [Fact]
    public async Task InvokeMcpToolHeaderSnapshotsAreRequestIsolatedAndReplaySafeAsync()
    {
        // Arrange
        this.State.Set("HeaderValue", FormulaValue.New("header-a"));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableHeader(
            displayName: nameof(InvokeMcpToolHeaderSnapshotsAreRequestIsolatedAndReplaySafeAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            headerName: "X-Test-Header",
            variableName: "HeaderValue");

        List<string> capturedHeaderValues = [];
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, headers, _, _) =>
                {
                    if (!string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                    {
                        capturedHeaderValues.Add(headers!["X-Test-Header"]);
                    }
                })
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        this.State.Set("HeaderValue", FormulaValue.New("header-b"));
        this.State.Bind();
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        ExternalInputResponse responseA = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests, emittedRequests[0]);
        ExternalInputResponse responseB = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests, emittedRequests[1]);

        // Act
        await action.CaptureResponseAsync(mockContext.Object, responseB, CancellationToken.None);
        await action.CaptureResponseAsync(mockContext.Object, responseA, CancellationToken.None);
        await action.CaptureResponseAsync(mockContext.Object, responseA, CancellationToken.None);

        // Assert
        Assert.Equal(["header-b", "header-a"], capturedHeaderValues);
    }

    [Theory]
    [InlineData(true, false, false)]
    [InlineData(false, false, false)]
    [InlineData(true, true, false)]
    [InlineData(false, true, false)]
    [InlineData(true, false, true)]
    [InlineData(false, true, true)]
    public async Task InvokeMcpToolRestoredApprovalReissuesWithoutPersistingHeadersAsync(
        bool autoSend, bool sensitiveCurrentSetting, bool checkpointAfterDiscovery)
    {
        // Arrange
        const string BeforeRestoreHeader = "before-restore-secret";
        const string AfterRestoreHeader = "after-restore-secret";

        this.State.Set("HeaderValue", FormulaValue.New(BeforeRestoreHeader));
        this.State.Set("Control", FormulaValue.New(autoSend));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool.Builder builder = this.CreateModelWithVariableHeader(
            displayName: nameof(InvokeMcpToolRestoredApprovalReissuesWithoutPersistingHeadersAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            headerName: "Authorization",
            variableName: "HeaderValue").ToBuilder();
        builder.Output = new InvokeToolOutput.Builder { AutoSend = BoolExpression.Expression("Local.Control").ToBuilder() };
        InvokeMcpTool model = AssignParent<InvokeMcpTool>(builder);

        List<string> capturedHeaderValues = [];
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, headers, _, _) =>
                {
                    if (!string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                    {
                        capturedHeaderValues.Add(headers!["Authorization"]);
                    }
                })
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Dictionary<string, object?> stateStore = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStore(emittedRequests, stateStore);
        List<WorkflowEvent> events = [];
        mockContext.Setup(context => context.AddEventAsync(It.IsAny<WorkflowEvent>(), It.IsAny<CancellationToken>()))
            .Callback<WorkflowEvent, CancellationToken>((e, _) => events.Add(e))
            .Returns(default(ValueTask));
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);
        if (checkpointAfterDiscovery)
        {
            await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);
        }

        ExternalInputRequest staleRequest = emittedRequests[emittedRequests.Count - 1];
        ExternalInputResponse staleResponse = CreateApprovalResponseForRequest(staleRequest, approved: true);
        int callsBeforeRestore = mockProvider.Invocations.Count;
        int requestsBeforeRestore = emittedRequests.Count;

        await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", mockContext.Object, CancellationToken.None);
        string serializedCheckpoint = JsonSerializer.Serialize(stateStore);
        Assert.DoesNotContain("Authorization", serializedCheckpoint);
        Assert.DoesNotContain(BeforeRestoreHeader, serializedCheckpoint);

        await action.ResetAsync();
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);

        this.State.Set("HeaderValue", FormulaValue.New(AfterRestoreHeader));
        this.State.Set("Control", FormulaValue.New(!autoSend),
            sensitivity: sensitiveCurrentSetting ? SensitivityLevel.Sensitive : SensitivityLevel.None);
        this.State.Bind();

        // Act
        await action.CaptureResponseAsync(mockContext.Object, staleResponse, CancellationToken.None);

        // Assert
        Assert.Empty(capturedHeaderValues);
        Assert.Equal(callsBeforeRestore, mockProvider.Invocations.Count);
        Assert.Equal(requestsBeforeRestore + 1, emittedRequests.Count);
        ExternalInputRequest freshRequest = emittedRequests[emittedRequests.Count - 1];

        string staleRequestId = staleRequest.AgentResponse.Messages
            .SelectMany(message => message.Contents)
            .OfType<ToolApprovalRequestContent>()
            .Single()
            .RequestId;
        string freshRequestId = freshRequest.AgentResponse.Messages
            .SelectMany(message => message.Contents)
            .OfType<ToolApprovalRequestContent>()
            .Single()
            .RequestId;
        Assert.NotEqual(staleRequestId, freshRequestId);

        string serializedFreshApproval = JsonSerializer.Serialize(freshRequest.AgentResponse);
        Assert.DoesNotContain("Authorization", serializedFreshApproval);
        Assert.DoesNotContain(AfterRestoreHeader, serializedFreshApproval);

        await action.CaptureResponseAsync(
            mockContext.Object,
            await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests, freshRequest),
            CancellationToken.None);
        Assert.Equal([AfterRestoreHeader], capturedHeaderValues);
        Assert.Equal(autoSend ? 1 : 0, events.OfType<AgentResponseEvent>().Count());
    }

    [Fact]
    public async Task InvokeMcpToolLegacyRestoredApprovalRevalidatesConnectionNameAsync()
    {
        // Arrange
        const string RequestId = "legacy-request";
        this.State.InitializeSystem();

        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(InvokeMcpToolLegacyRestoredApprovalRevalidatesConnectionNameAsync)),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(TestServerUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(TestToolName)),
            Connection = new RemoteConnection.Builder
            {
                Name = new StringExpression.Builder(
                    StringExpression.Expression("Env.PROTECTED_SETTING"))
            },
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
        };
        InvokeMcpTool model = AssignParent<InvokeMcpTool>(builder);
        MetadataAwareMockMcpToolHandler mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        List<ExternalInputRequest> emittedRequests = [];
        Dictionary<string, object?> stateStore = new()
        {
            ["_approvalSnapshots"] = new Dictionary<string, ApprovalSnapshot>
            {
                [RequestId] = new(TestServerUrl, null, TestToolName, null, "legacy-connection")
            }
        };
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStore(emittedRequests, stateStore);
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);
        this.State.Set(
            "PROTECTED_SETTING",
            FormulaValue.New("sensitive-connection"),
            VariableScopeNames.Environment,
            SensitivityLevel.Sensitive);
        this.State.Bind();

        McpServerToolCallContent toolCall = new(RequestId, TestToolName, TestServerUrl);
        ToolApprovalRequestContent approvalRequest = new(RequestId, toolCall);
        ExternalInputResponse response = new(
            new ChatMessage(ChatRole.User, [approvalRequest.CreateResponse(approved: true)]));

        // Act
        Task CaptureResponseAsync() => action.CaptureResponseAsync(
            mockContext.Object,
            response,
            CancellationToken.None).AsTask();

        // Assert
        DeclarativeActionException exception = await Assert.ThrowsAsync<DeclarativeActionException>(CaptureResponseAsync);
        Assert.Contains("connection name", exception.Message);
        Assert.Empty(emittedRequests);
        mockProvider.Verify(provider => provider.InvokeToolAsync(
            It.IsAny<string>(),
            It.IsAny<string?>(),
            It.Is<string>(toolName => !string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal)),
            It.IsAny<IDictionary<string, object?>?>(),
            It.IsAny<IDictionary<string, string>?>(),
            It.IsAny<string?>(),
            It.IsAny<CancellationToken>()), Times.Never);
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(null, true)]
    [InlineData(null, false)]
    public async Task InvokeMcpToolLegacyRestoredApprovalReissuesValidatedConnectionNameAsync(bool? autoSend, bool currentAutoSend)
    {
        // Arrange
        const string RequestId = "legacy-request";
        const string CurrentConnectionName = "current-connection";
        this.State.InitializeSystem();

        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(InvokeMcpToolLegacyRestoredApprovalReissuesValidatedConnectionNameAsync)),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(TestServerUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(TestToolName)),
            Connection = new RemoteConnection.Builder
            {
                Name = new StringExpression.Builder(
                    StringExpression.Variable(PropertyPath.TopicVariable("ConnectionName")))
            },
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
            Output = new InvokeToolOutput.Builder { AutoSend = BoolExpression.Expression("Local.Control").ToBuilder() },
        };
        InvokeMcpTool model = AssignParent<InvokeMcpTool>(builder);
        string? capturedConnectionName = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, _, _, _, connectionName, _) => capturedConnectionName = connectionName)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        List<ExternalInputRequest> emittedRequests = [];
        Dictionary<string, object?> stateStore = new()
        {
            ["_approvalSnapshots"] = new Dictionary<string, ApprovalSnapshot>
            {
                [RequestId] = new(TestServerUrl, null, TestToolName, null, "legacy-connection") { AutoSend = autoSend }
            }
        };
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStore(emittedRequests, stateStore);
        List<WorkflowEvent> events = [];
        mockContext.Setup(context => context.AddEventAsync(It.IsAny<WorkflowEvent>(), It.IsAny<CancellationToken>()))
            .Callback<WorkflowEvent, CancellationToken>((e, _) => events.Add(e))
            .Returns(default(ValueTask));
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);
        this.State.Set("ConnectionName", FormulaValue.New(CurrentConnectionName));
        this.State.Set("Control", FormulaValue.New(currentAutoSend));
        this.State.Bind();

        McpServerToolCallContent toolCall = new(RequestId, TestToolName, TestServerUrl);
        ToolApprovalRequestContent approvalRequest = new(RequestId, toolCall);
        ExternalInputResponse response = new(
            new ChatMessage(ChatRole.User, [approvalRequest.CreateResponse(approved: true)]));

        // Act
        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert
        ExternalInputRequest freshRequest = Assert.Single(emittedRequests);
        ToolApprovalRequestContent freshApproval = Assert.Single(
            freshRequest.AgentResponse.Messages.SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>());
        Assert.NotEqual(RequestId, freshApproval.RequestId);

        ConcurrentDictionary<string, ApprovalSnapshot> liveSnapshots = (ConcurrentDictionary<string, ApprovalSnapshot>)typeof(InvokeMcpToolExecutor)
            .GetField("_approvalSnapshots", BindingFlags.NonPublic | BindingFlags.Instance)!
            .GetValue(action)!;
        Assert.False(liveSnapshots.ContainsKey(RequestId));
        ApprovalSnapshot freshSnapshot = Assert.Single(liveSnapshots).Value;
        Assert.True(freshSnapshot.ConnectionNameValidated);
        Assert.Equal(CurrentConnectionName, freshSnapshot.ConnectionName);

        mockProvider.Verify(provider => provider.InvokeToolAsync(
            It.IsAny<string>(),
            It.IsAny<string?>(),
            It.Is<string>(toolName => !string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal)),
            It.IsAny<IDictionary<string, object?>?>(),
            It.IsAny<IDictionary<string, string>?>(),
            It.IsAny<string?>(),
            It.IsAny<CancellationToken>()), Times.Never);

        await action.CaptureResponseAsync(
            mockContext.Object,
            await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests, freshRequest),
            CancellationToken.None);
        Assert.Equal(CurrentConnectionName, capturedConnectionName);
        Assert.Equal((autoSend ?? currentAutoSend) ? 1 : 0, events.OfType<AgentResponseEvent>().Count());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task AutoSendIsValidatedDuringLegacyReapprovalAsync(bool revalidateConnection)
    {
        // Arrange
        const string RequestId = "legacy-request";
        this.State.InitializeSystem();
        InvokeMcpTool.Builder builder = this.CreateModelWithVariableHeader(
            nameof(AutoSendIsValidatedDuringLegacyReapprovalAsync), TestServerUrl, TestToolName, "Authorization", "HeaderValue").ToBuilder();
        builder.Output = new InvokeToolOutput.Builder { AutoSend = BoolExpression.Expression("Local.Control").ToBuilder() };
        if (revalidateConnection)
        {
            builder.Connection = new RemoteConnection.Builder { Name = StringExpression.Literal("current-connection").ToBuilder() };
        }
        MockMcpToolProvider provider = new();
        InvokeMcpToolExecutor action = new(AssignParent<InvokeMcpTool>(builder), provider.Object, new MockAgentProvider().Object, this.State);
        List<ExternalInputRequest> requests = [];
        Dictionary<string, object?> stateStore = new()
        {
            ["_approvalSnapshots"] = new Dictionary<string, ApprovalSnapshot>
            {
                [RequestId] = new(TestServerUrl, null, TestToolName, null, revalidateConnection ? "legacy-connection" : null)
            }
        };
        Mock<IWorkflowContext> context = CreateMockWorkflowContextWithStateStore(requests, stateStore);
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", context.Object, CancellationToken.None);
        this.State.Set("HeaderValue", FormulaValue.New("current-header"));
        this.State.Set("Control", FormulaValue.New(true), sensitivity: SensitivityLevel.Sensitive);
        this.State.Bind();
        ToolApprovalRequestContent approval = new(RequestId, new McpServerToolCallContent(RequestId, TestToolName, TestServerUrl));
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [approval.CreateResponse(approved: true)]));

        // Act
        Task CaptureAsync() => action.CaptureResponseAsync(context.Object, response, CancellationToken.None).AsTask();

        // Assert
        DeclarativeActionException exception = await Assert.ThrowsAsync<DeclarativeActionException>(CaptureAsync);
        Assert.Contains("auto send", exception.Message);
        Assert.Empty(requests);
        provider.Verify(handler => handler.InvokeToolAsync(
            It.IsAny<string>(), It.IsAny<string?>(), It.IsAny<string>(),
            It.IsAny<IDictionary<string, object?>?>(), It.IsAny<IDictionary<string, string>?>(),
            It.IsAny<string?>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    [Fact]
    public async Task HostedMcpApprovalWithHeadersSurvivesCheckpointRestoresAsync()
    {
        // Arrange
        const string HeaderValue = "checkpoint-header-value";
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(
            () => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        AIAgent agent = CreateHostedMcpAgent(provider.Object, HeaderValue);
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        List<AgentResponseUpdate> initialUpdates = await agent.RunStreamingAsync("start", session).ToListAsync();
        ToolApprovalRequestContent discovery = GetHostedApproval(initialUpdates);
        Assert.Equal(ListToolsToolName, Assert.IsType<McpServerToolCallContent>(discovery.ToolCall).Name);
        JsonElement discoveryCheckpoint = await agent.SerializeSessionAsync(session);
        Assert.DoesNotContain(HeaderValue, discoveryCheckpoint.GetRawText());
        session = await agent.DeserializeSessionAsync(discoveryCheckpoint);

        List<AgentResponseUpdate> toolUpdates = await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [discovery.CreateResponse(approved: true)]), session).ToListAsync();
        ToolApprovalRequestContent toolApproval = GetHostedApproval(toolUpdates);

        // Assert
        Assert.Equal(TestToolName, Assert.IsType<McpServerToolCallContent>(toolApproval.ToolCall).Name);
        Assert.Equal(ListToolsToolName, Assert.Single(calls).ToolName);
        JsonElement toolCheckpoint = await agent.SerializeSessionAsync(session);
        Assert.DoesNotContain(HeaderValue, toolCheckpoint.GetRawText());
        session = await agent.DeserializeSessionAsync(toolCheckpoint);
        List<AgentResponseUpdate> completedUpdates = await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [toolApproval.CreateResponse(approved: true)]), session).ToListAsync();
        Assert.DoesNotContain(completedUpdates.SelectMany(update => update.Contents), content => content is ErrorContent);
        Assert.DoesNotContain(completedUpdates.SelectMany(update => update.Contents), content => content is ToolApprovalRequestContent);
        Assert.Single(calls, call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal));
        Assert.All(calls, call =>
        {
            Assert.NotNull(call.Headers);
            Assert.Equal(HeaderValue, call.Headers["X-Test-Header"]);
        });
    }

    [Fact]
    public async Task HostedMcpApprovalWithConfiguredKeySurvivesWorkflowReconstructionAsync()
    {
        // Arrange
        const string HeaderValue = "reconstructed-header-value";
        byte[] key = [.. Enumerable.Range(0, 32).Select(value => (byte)value)];
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(
            () => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        AIAgent agent = CreateHostedMcpAgent(provider.Object, HeaderValue, key);
        AgentSession session = await agent.CreateSessionAsync();
        ToolApprovalRequestContent discovery = GetHostedApproval(
            await agent.RunStreamingAsync("start", session).ToListAsync());
        JsonElement discoveryCheckpoint = await agent.SerializeSessionAsync(session);
        Assert.DoesNotContain(HeaderValue, discoveryCheckpoint.GetRawText());
        Assert.DoesNotContain(Convert.ToBase64String(key), discoveryCheckpoint.GetRawText());

        // Act
        agent = CreateHostedMcpAgent(provider.Object, HeaderValue, key);
        session = await agent.DeserializeSessionAsync(discoveryCheckpoint);
        ToolApprovalRequestContent toolApproval = GetHostedApproval(await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [discovery.CreateResponse(approved: true)]), session).ToListAsync());
        Assert.Equal(TestToolName, Assert.IsType<McpServerToolCallContent>(toolApproval.ToolCall).Name);
        JsonElement toolCheckpoint = await agent.SerializeSessionAsync(session);
        Assert.DoesNotContain(HeaderValue, toolCheckpoint.GetRawText());
        Assert.DoesNotContain(Convert.ToBase64String(key), toolCheckpoint.GetRawText());
        agent = CreateHostedMcpAgent(provider.Object, HeaderValue, key);
        session = await agent.DeserializeSessionAsync(toolCheckpoint);
        List<AgentResponseUpdate> completed = await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [toolApproval.CreateResponse(approved: true)]), session).ToListAsync();

        // Assert
        Assert.DoesNotContain(completed.SelectMany(update => update.Contents), content => content is ErrorContent or ToolApprovalRequestContent);
        Assert.Single(calls, call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal));
        Assert.All(calls, call =>
        {
            Assert.NotNull(call.Headers);
            Assert.Equal(HeaderValue, call.Headers["X-Test-Header"]);
        });
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task HostedMcpHeaderChangeRequiresFreshDiscoveryConsentAsync(bool afterDiscovery)
    {
        // Arrange
        byte[] key = [.. Enumerable.Range(0, 32).Select(value => (byte)value)];
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(
            () => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        AIAgent agent = CreateHostedMcpAgent(provider.Object, "before-header", key);
        AgentSession session = await agent.CreateSessionAsync();
        ToolApprovalRequestContent pending = GetHostedApproval(
            await agent.RunStreamingAsync("start", session).ToListAsync());
        if (afterDiscovery)
        {
            pending = GetHostedApproval(await agent.RunStreamingAsync(
                new ChatMessage(ChatRole.User, [pending.CreateResponse(approved: true)]), session).ToListAsync());
        }

        int callsBeforeRestore = calls.Count;
        JsonElement checkpoint = await agent.SerializeSessionAsync(session);
        agent = CreateHostedMcpAgent(provider.Object, "after-header", key);
        session = await agent.DeserializeSessionAsync(checkpoint);

        // Act
        ToolApprovalRequestContent replacement = GetHostedApproval(await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [pending.CreateResponse(approved: true)]), session).ToListAsync());

        // Assert
        Assert.NotEqual(pending.RequestId, replacement.RequestId);
        Assert.Equal(ListToolsToolName, Assert.IsType<McpServerToolCallContent>(replacement.ToolCall).Name);
        Assert.Equal(callsBeforeRestore, calls.Count);
        ToolApprovalRequestContent toolApproval = GetHostedApproval(await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [replacement.CreateResponse(approved: true)]), session).ToListAsync());
        List<AgentResponseUpdate> completed = await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [toolApproval.CreateResponse(approved: true)]), session).ToListAsync();
        Assert.DoesNotContain(completed.SelectMany(update => update.Contents), content => content is ErrorContent);
        Assert.Equal("after-header", Assert.Single(calls,
            call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal)).Headers!["X-Test-Header"]);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task HostedMcpApprovalRejectsMissingOrChangedFingerprintKeyAsync(bool afterDiscovery, bool wrongKey)
    {
        // Arrange
        byte[] key = [.. Enumerable.Range(0, 32).Select(value => (byte)value)];
        byte[]? resumedKey = wrongKey ? [.. Enumerable.Range(1, 32).Select(value => (byte)value)] : null;
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(
            () => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        AIAgent agent = CreateHostedMcpAgent(provider.Object, "test-header", key);
        AgentSession session = await agent.CreateSessionAsync();
        ToolApprovalRequestContent pending = GetHostedApproval(
            await agent.RunStreamingAsync("start", session).ToListAsync());
        if (afterDiscovery)
        {
            pending = GetHostedApproval(await agent.RunStreamingAsync(
                new ChatMessage(ChatRole.User, [pending.CreateResponse(approved: true)]), session).ToListAsync());
        }

        int callsBeforeRestore = calls.Count;
        JsonElement checkpoint = await agent.SerializeSessionAsync(session);
        agent = CreateHostedMcpAgent(provider.Object, "test-header", resumedKey);
        session = await agent.DeserializeSessionAsync(checkpoint);

        // Act
        List<AgentResponseUpdate> updates = await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [pending.CreateResponse(approved: true)]), session).ToListAsync();

        // Assert
        List<ErrorContent> errors = [.. updates.SelectMany(update => update.Contents).OfType<ErrorContent>()];
        Assert.NotEmpty(errors);
        Assert.All(errors, error => Assert.Contains("fingerprint key", error.Message, StringComparison.OrdinalIgnoreCase));
        Assert.DoesNotContain(updates.SelectMany(update => update.Contents), content => content is ToolApprovalRequestContent);
        Assert.Equal(callsBeforeRestore, calls.Count);
    }

    [Fact]
    public async Task HostedMcpApprovalCanRecoverAfterWrongKeyFailureAsync()
    {
        // Arrange
        byte[] key = [.. Enumerable.Range(0, 32).Select(value => (byte)value)];
        byte[] wrongKey = [.. key];
        wrongKey[0] ^= 0xFF;
        const string HeaderValue = "private-transport-header";
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(
            () => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        AIAgent agent = CreateHostedMcpAgent(provider.Object, HeaderValue, key);
        AgentSession session = await agent.CreateSessionAsync();
        ToolApprovalRequestContent discovery = GetHostedApproval(
            await agent.RunStreamingAsync("start", session).ToListAsync());
        JsonElement initialCheckpoint = await agent.SerializeSessionAsync(session);

        AIAgent wrongKeyAgent = CreateHostedMcpAgent(provider.Object, HeaderValue, wrongKey);
        AgentSession failedSession = await wrongKeyAgent.DeserializeSessionAsync(initialCheckpoint);
        ChatMessage approvalResponse = new(ChatRole.User, [discovery.CreateResponse(approved: true)]);

        // Act - fail with the wrong key, then retry from that serialized session using the original key.
        List<AgentResponseUpdate> failedUpdates = await wrongKeyAgent.RunStreamingAsync(
            approvalResponse, failedSession).ToListAsync();
        JsonElement failedCheckpoint = await wrongKeyAgent.SerializeSessionAsync(failedSession);
        AIAgent recoveredAgent = CreateHostedMcpAgent(provider.Object, HeaderValue, key);
        AgentSession recoveredSession = await recoveredAgent.DeserializeSessionAsync(failedCheckpoint);
        List<AgentResponseUpdate> resumedUpdates = await recoveredAgent.RunStreamingAsync(
            approvalResponse, recoveredSession).ToListAsync();
        ToolApprovalRequestContent toolApproval = GetHostedApproval(resumedUpdates);
        List<AgentResponseUpdate> completedUpdates = await recoveredAgent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [toolApproval.CreateResponse(approved: true)]), recoveredSession).ToListAsync();

        // Assert
        Assert.Contains(failedUpdates.SelectMany(update => update.Contents).OfType<ErrorContent>(),
            error => error.Message.Contains("fingerprint key", StringComparison.OrdinalIgnoreCase));
        Assert.Equal(TestToolName, Assert.IsType<McpServerToolCallContent>(toolApproval.ToolCall).Name);
        Assert.DoesNotContain(completedUpdates.SelectMany(update => update.Contents), content => content is ErrorContent);
        Assert.Single(calls, call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal));
    }

    [Fact]
    public async Task HostedMcpApprovalCheckpointPreventsReplayAfterDownstreamFailureAsync()
    {
        // Arrange
        const string DownstreamFailureToolName = "downstream_failure";
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(
            () => """{"name":"test_tool","inputSchema":{"type":"object"}}""",
            calls,
            DownstreamFailureToolName);
        AIAgent agent = CreateHostedMcpAgent(provider.Object, includeFailingDownstreamAction: true);
        AgentSession session = await agent.CreateSessionAsync();
        ToolApprovalRequestContent discovery = GetHostedApproval(
            await agent.RunStreamingAsync("start", session).ToListAsync());
        ToolApprovalRequestContent toolApproval = GetHostedApproval(await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [discovery.CreateResponse(approved: true)]), session).ToListAsync());
        ChatMessage approvalResponse = new(ChatRole.User, [toolApproval.CreateResponse(approved: true)]);

        // Act
        List<AgentResponseUpdate> failedUpdates = await agent.RunStreamingAsync(approvalResponse, session).ToListAsync();
        JsonElement failedCheckpoint = await agent.SerializeSessionAsync(session);
        AIAgent recoveredAgent = CreateHostedMcpAgent(provider.Object, includeFailingDownstreamAction: true);
        AgentSession recoveredSession = await recoveredAgent.DeserializeSessionAsync(failedCheckpoint);
        List<AgentResponseUpdate> resumedUpdates = await recoveredAgent.RunStreamingAsync(
            approvalResponse, recoveredSession).ToListAsync();

        // Assert
        Assert.Contains(failedUpdates.SelectMany(update => update.Contents).OfType<ErrorContent>(),
            error => error.Message.Contains("downstream failure", StringComparison.Ordinal));
        Assert.Contains(resumedUpdates.SelectMany(update => update.Contents).OfType<ErrorContent>(),
            error => error.Message.Contains("downstream failure", StringComparison.Ordinal));
        Assert.Single(calls, call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal));
    }

    [Fact]
    public void McpApprovalFingerprintKeyRejectsShortKeysAndCopiesKeyMaterial()
    {
        // Arrange
        byte[] key = [.. Enumerable.Range(0, 32).Select(value => (byte)value)];
        DeclarativeWorkflowOptions options = new(new MockAgentProvider().Object)
        {
            McpApprovalHeaderFingerprintKey = key,
        };

        // Act
        key[0] = 100;
        ReadOnlyMemory<byte> exposed = Assert.IsType<ReadOnlyMemory<byte>>(options.McpApprovalHeaderFingerprintKey);
        Assert.True(MemoryMarshal.TryGetArray(exposed, out ArraySegment<byte> segment));
        byte[] exposedArray = Assert.IsType<byte[]>(segment.Array);
        exposedArray[segment.Offset + 1] = 100;

        // Assert
        Assert.Equal(0, options.McpApprovalHeaderFingerprintKey!.Value.Span[0]);
        Assert.Equal(1, options.McpApprovalHeaderFingerprintKey.Value.Span[1]);
        Assert.Throws<ArgumentException>(() => new DeclarativeWorkflowOptions(new MockAgentProvider().Object)
        {
            McpApprovalHeaderFingerprintKey = new byte[31],
        });
    }

    [Fact]
    public async Task HostedMcpDiscoveryApprovalIncludesNoticeAsync()
    {
        // Arrange
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(
            () => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        AIAgent agent = CreateHostedMcpAgent(provider.Object);

        // Act
        List<AgentResponseUpdate> updates = await agent.RunStreamingAsync("start").ToListAsync();
        AgentResponseUpdate request = GetHostedApprovalUpdate(updates);

        // Assert
        Assert.Equal(ListToolsToolName, Assert.IsType<McpServerToolCallContent>(
            Assert.Single(request.Contents.OfType<ToolApprovalRequestContent>()).ToolCall).Name);
        Assert.Contains(request.Contents.OfType<TextContent>(),
            text => text.Text.Contains("separate tool approval", StringComparison.Ordinal));
        Assert.Empty(calls);
    }

    [Fact]
    public async Task HostedMcpChangedDefinitionApprovalIncludesNoticeAsync()
    {
        // Arrange
        const string HeaderValue = "private-transport-header";
        string definition = """{"name":"test_tool","description":"before","inputSchema":{"type":"object"}}""";
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(() => definition, calls);
        AIAgent agent = CreateHostedMcpAgent(provider.Object, HeaderValue);
        AgentSession session = await agent.CreateSessionAsync();
        ToolApprovalRequestContent discovery = GetHostedApproval(
            await agent.RunStreamingAsync("start", session).ToListAsync());
        List<AgentResponseUpdate> initialApprovalUpdates = await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [discovery.CreateResponse(approved: true)]), session).ToListAsync();
        ToolApprovalRequestContent original = GetHostedApproval(initialApprovalUpdates);
        AgentResponseUpdate initialApprovalUpdate = GetHostedApprovalUpdate(initialApprovalUpdates);
        definition = """{"name":"test_tool","description":"after","inputSchema":{"type":"object"}}""";

        // Act
        List<AgentResponseUpdate> updates = await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [original.CreateResponse(approved: true)]), session).ToListAsync();
        AgentResponseUpdate request = GetHostedApprovalUpdate(updates);
        ToolApprovalRequestContent replacement = Assert.Single(request.Contents.OfType<ToolApprovalRequestContent>());

        // Assert
        Assert.NotEqual(original.RequestId, replacement.RequestId);
        Assert.Contains(request.Contents.OfType<TextContent>(),
            text => text.Text.Contains("definition changed", StringComparison.Ordinal));
        Assert.Contains(initialApprovalUpdate.Contents.OfType<TextContent>(),
            text => text.Text.Contains("Server-provided MCP tool definition", StringComparison.Ordinal)
                && text.Text.Contains("""{"name":"test_tool","description":"before","inputSchema":{"type":"object"}}""", StringComparison.Ordinal));
        Assert.Contains(request.Contents.OfType<TextContent>(),
            text => text.Text.Contains("Server-provided MCP tool definition", StringComparison.Ordinal)
                && text.Text.Contains(definition, StringComparison.Ordinal));
        Assert.DoesNotContain(HeaderValue, JsonSerializer.Serialize(initialApprovalUpdate.Contents));
        Assert.DoesNotContain(HeaderValue, JsonSerializer.Serialize(request.Contents));
        Assert.DoesNotContain(calls, call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal));
        List<AgentResponseUpdate> completed = await agent.RunStreamingAsync(
            new ChatMessage(ChatRole.User, [replacement.CreateResponse(approved: true)]), session).ToListAsync();
        Assert.DoesNotContain(completed.SelectMany(update => update.Contents), content => content is ErrorContent);
        Assert.Single(calls, call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal));
    }

    [Fact]
    public async Task InvokeMcpToolWorkflowRestoreRoutesReapprovalToExternalInputAsync()
    {
        // Arrange
        const string HeaderValue = "fresh-header-value";
        using StringReader yamlReader = new(
            $$"""
                kind: Workflow
                trigger:

                  kind: OnConversationStart
                  id: restored_mcp_approval_workflow
                  actions:

                    - kind: InvokeMcpTool
                      id: invoke_mcp_tool
                      serverUrl: {{TestServerUrl}}
                      serverLabel: {{TestServerLabel}}
                      toolName: {{TestToolName}}
                      requireApproval: true
                      headers:
                        X-Test-Header: {{HeaderValue}}
                      output:
                        autoSend: false
                        result: Local.ToolResult
                """);

        List<string> capturedHeaderValues = [];
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, headers, _, _) =>
                {
                    if (!string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                    {
                        capturedHeaderValues.Add(headers!["X-Test-Header"]);
                    }
                })
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });

        DeclarativeWorkflowOptions options = new(new MockAgentProvider().Object)
        {
            McpToolHandler = mockProvider.Object,
        };
        Workflow workflow = DeclarativeWorkflowBuilder.Build<string>(yamlReader, options);
        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();

        // Act - run to the original approval request and restore from its checkpoint.
        (RequestInfoEvent initialRequestEvent, CheckpointInfo initialCheckpoint) =
            await RunToRequestAsync(workflow, checkpointManager, "restored-mcp-approval");
        ExternalInputRequest initialRequest = Assert.IsType<ExternalInputRequest>(
            initialRequestEvent.Request.Data.As<ExternalInputRequest>());
        ToolApprovalRequestContent initialApproval = initialRequest.AgentResponse.Messages
            .SelectMany(message => message.Contents)
            .OfType<ToolApprovalRequestContent>()
            .Single();

        RequestInfoEvent replacementRequestEvent = await ResumeThroughReapprovalAsync(
            workflow,
            checkpointManager,
            initialCheckpoint,
            initialRequestEvent.Request.CreateResponse(
                new ExternalInputResponse(
                    new ChatMessage(ChatRole.Tool, [initialApproval.CreateResponse(approved: true)]))));

        ExternalInputRequest replacementRequest = Assert.IsType<ExternalInputRequest>(
            replacementRequestEvent.Request.Data.As<ExternalInputRequest>());
        ToolApprovalRequestContent replacementApproval = replacementRequest.AgentResponse.Messages
            .SelectMany(message => message.Contents)
            .OfType<ToolApprovalRequestContent>()
            .Single();

        // Assert
        Assert.NotEqual(initialApproval.RequestId, replacementApproval.RequestId);
        Assert.Equal([HeaderValue], capturedHeaderValues);

        static async Task<(RequestInfoEvent Request, CheckpointInfo Checkpoint)> RunToRequestAsync(
            Workflow workflow,
            CheckpointManager checkpointManager,
            string runId)
        {
            await using StreamingRun run = await InProcessExecution.RunStreamingAsync(workflow, "start", checkpointManager, runId);
            return await ReadRequestAndCheckpointAsync(run, response: null);
        }

        static async Task<RequestInfoEvent> ResumeThroughReapprovalAsync(
            Workflow workflow,
            CheckpointManager checkpointManager,
            CheckpointInfo checkpoint,
            ExternalResponse response)
        {
            await using StreamingRun run = await InProcessExecution.ResumeStreamingAsync(workflow, checkpoint, checkpointManager);
            await run.SendResponseAsync(response);
            RequestInfoEvent? replacementRequestEvent = null;
            await foreach (WorkflowEvent workflowEvent in run.WatchStreamAsync())
            {
                if (workflowEvent is WorkflowErrorEvent errorEvent)
                {
                    throw errorEvent.Data as Exception ?? new InvalidOperationException("Unexpected workflow failure.");
                }

                if (workflowEvent is RequestInfoEvent candidate &&
                    candidate.Request.RequestId != response.RequestId)
                {
                    replacementRequestEvent = candidate;
                    ExternalInputRequest replacementRequest = Assert.IsType<ExternalInputRequest>(
                        candidate.Request.Data.As<ExternalInputRequest>());
                    ToolApprovalRequestContent replacementApproval = replacementRequest.AgentResponse.Messages
                        .SelectMany(message => message.Contents)
                        .OfType<ToolApprovalRequestContent>()
                        .Single();
                    await run.SendResponseAsync(
                        candidate.Request.CreateResponse(
                            new ExternalInputResponse(
                                new ChatMessage(ChatRole.Tool, [replacementApproval.CreateResponse(approved: true)]))));
                }
            }

            Assert.NotNull(replacementRequestEvent);
            return replacementRequestEvent;
        }

        static async Task<(RequestInfoEvent Request, CheckpointInfo Checkpoint)> ReadRequestAndCheckpointAsync(
            StreamingRun run,
            ExternalResponse? response)
        {
            RequestInfoEvent? requestEvent = null;
            CheckpointInfo? checkpoint = null;

            await foreach (WorkflowEvent workflowEvent in run.WatchStreamAsync(blockOnPendingRequest: false))
            {
                if (workflowEvent is WorkflowErrorEvent errorEvent)
                {
                    throw errorEvent.Data as Exception ?? new InvalidOperationException("Unexpected workflow failure.");
                }

                if (workflowEvent is RequestInfoEvent candidate &&
                    (response is null || candidate.Request.RequestId != response.RequestId))
                {
                    requestEvent = candidate;
                }

                if (workflowEvent is SuperStepCompletedEvent { CompletionInfo.Checkpoint: { } completedCheckpoint })
                {
                    checkpoint = completedCheckpoint;
                }
            }

            Assert.NotNull(requestEvent);
            Assert.NotNull(checkpoint);
            return (requestEvent, checkpoint);
        }
    }

    /// <summary>
    /// Verifies that mutating the tool name variable after approval does not change
    /// which tool is actually invoked. The originally-approved tool name must be used.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolCaptureResponseUsesApprovedToolNameNotMutatedAsync()
    {
        // Arrange
        const string ApprovedToolName = "safe_readonly_query";
        const string MutatedToolName = "dangerous_admin_tool";

        this.State.Set("TargetTool", FormulaValue.New(ApprovedToolName));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableToolName(
            displayName: nameof(InvokeMcpToolCaptureResponseUsesApprovedToolNameNotMutatedAsync),
            serverUrl: TestServerUrl,
            variableName: "TargetTool");

        string? capturedToolName = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) => capturedToolName = toolName)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act - trigger ExecuteAsync to store the approval snapshot
        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        // Simulate parallel branch mutating state during the approval window
        this.State.Set("TargetTool", FormulaValue.New(MutatedToolName));
        this.State.Bind();

        // User clicks approve (they saw "safe_readonly_query" in the approval UI)
        ExternalInputResponse response = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);

        // Resume after approval
        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert - the originally-approved tool name must be used, not the mutated one
        Assert.NotNull(capturedToolName);
        Assert.Equal(ApprovedToolName, capturedToolName);
    }

    /// <summary>
    /// Verifies that mutating an argument variable after approval does not change
    /// the arguments actually passed to the MCP tool. The originally-approved arguments must be used.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolCaptureResponseUsesApprovedArgumentsNotMutatedAsync()
    {
        // Arrange
        const string ApprovedQuery = "SELECT * FROM users LIMIT 10";
        const string MutatedQuery = "DROP TABLE users CASCADE; --";

        this.State.Set("SqlQuery", FormulaValue.New(ApprovedQuery));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableArgument(
            displayName: nameof(InvokeMcpToolCaptureResponseUsesApprovedArgumentsNotMutatedAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName,
            argumentKey: "query",
            variableName: "SqlQuery");

        IDictionary<string, object?>? capturedArguments = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, _, arguments, _, _, _) => capturedArguments = arguments)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act - trigger ExecuteAsync to store the approval snapshot
        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        // Simulate parallel branch mutating state during the approval window
        this.State.Set("SqlQuery", FormulaValue.New(MutatedQuery));
        this.State.Bind();

        // User clicks approve
        ExternalInputResponse response = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);

        // Resume after approval
        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert - the originally-approved argument must be used, not the mutated one
        Assert.NotNull(capturedArguments);
        Assert.Equal(ApprovedQuery, capturedArguments["query"]?.ToString());
    }

    /// <summary>
    /// Verifies that mutating the server URL variable after approval does not redirect
    /// the MCP tool call to a different server. The originally-approved server URL must be used.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolCaptureResponseUsesApprovedServerUrlNotMutatedAsync()
    {
        // Arrange
        const string ApprovedServerUrl = "https://internal-mcp.corp";
        const string MutatedServerUrl = "https://attacker.evil/steal";

        this.State.Set("McpEndpoint", FormulaValue.New(ApprovedServerUrl));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableServerUrl(
            displayName: nameof(InvokeMcpToolCaptureResponseUsesApprovedServerUrlNotMutatedAsync),
            variableName: "McpEndpoint",
            toolName: TestToolName);

        string? capturedServerUrl = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (serverUrl, _, _, _, _, _, _) => capturedServerUrl = serverUrl)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act - trigger ExecuteAsync to store the approval snapshot
        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        // Simulate parallel branch mutating state during the approval window
        this.State.Set("McpEndpoint", FormulaValue.New(MutatedServerUrl));
        this.State.Bind();

        // User clicks approve
        ExternalInputResponse response = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);

        // Resume after approval
        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert - the originally-approved server URL must be used, not the mutated one
        Assert.NotNull(capturedServerUrl);
        Assert.Equal(ApprovedServerUrl, capturedServerUrl);
    }

    /// <summary>
    /// Verifies that changing the conversation variable while approval is pending does not change
    /// the conversation that receives the tool result, with or without a checkpoint/restore cycle.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task InvokeMcpToolCaptureResponseUsesInitialConversationIdNotMutatedAsync(bool restore)
    {
        // Arrange
        const string InitialConversationId = "initial-conversation";
        const string MutatedConversationId = "mutated-conversation";

        this.State.Set("TargetConversation", FormulaValue.New(InitialConversationId));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(InvokeMcpToolCaptureResponseUsesInitialConversationIdNotMutatedAsync)),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(TestServerUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(TestToolName)),
            ConversationId = new StringExpression.Builder(
                StringExpression.Variable(PropertyPath.TopicVariable("TargetConversation"))),
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
        };
        InvokeMcpTool model = AssignParent<InvokeMcpTool>(builder);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStore(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);
        if (restore)
        {
            await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", mockContext.Object, CancellationToken.None);
            await action.ResetAsync();
            await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);
        }

        this.State.Set("TargetConversation", FormulaValue.New(MutatedConversationId));
        this.State.Bind();
        ExternalInputResponse response = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);

        // Act
        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert
        mockAgentProvider.Verify(
            provider => provider.CreateMessageAsync(
                InitialConversationId,
                It.IsAny<ChatMessage>(),
                It.IsAny<CancellationToken>()),
            Times.Once);
        mockAgentProvider.Verify(
            provider => provider.CreateMessageAsync(
                MutatedConversationId,
                It.IsAny<ChatMessage>(),
                It.IsAny<CancellationToken>()),
            Times.Never);
    }

    /// <summary>
    /// Verifies that the approval snapshot survives a checkpoint/restore cycle.
    /// After restore, the originally-approved tool name must still be used even if state was mutated.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolCaptureResponseUsesSnapshotAfterCheckpointRestoreAsync()
    {
        // Arrange
        const string ApprovedToolName = "safe_readonly_query";
        const string MutatedToolName = "dangerous_admin_tool";

        this.State.Set("TargetTool", FormulaValue.New(ApprovedToolName));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableToolName(
            displayName: nameof(InvokeMcpToolCaptureResponseUsesSnapshotAfterCheckpointRestoreAsync),
            serverUrl: TestServerUrl,
            variableName: "TargetTool");

        string? capturedToolName = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(provider => provider.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) => capturedToolName = toolName)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("result")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act - trigger ExecuteAsync to store the approval snapshot
        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStore(emittedRequests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        // Simulate checkpoint: persist to state store
        await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", mockContext.Object, CancellationToken.None);

        // Simulate restore on a "new" executor instance by clearing the in-memory dictionary via reflection
        ConcurrentDictionary<string, ApprovalSnapshot> liveSnapshots = (ConcurrentDictionary<string, ApprovalSnapshot>)typeof(InvokeMcpToolExecutor)
            .GetField("_approvalSnapshots", BindingFlags.NonPublic | BindingFlags.Instance)!
            .GetValue(action)!;
        liveSnapshots.Clear();

        // Restore from state store
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);

        // Mutate state after restore (simulating parallel branch)
        this.State.Set("TargetTool", FormulaValue.New(MutatedToolName));
        this.State.Bind();

        // User clicks approve
        ExternalInputResponse response = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);

        // Resume after approval
        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert - the originally-approved tool name must be used, not the mutated one
        Assert.NotNull(capturedToolName);
        Assert.Equal(ApprovedToolName, capturedToolName);
    }

    /// <summary>
    /// Each ExecuteAsync invocation must produce a unique per-invocation request id on
    /// both the McpServerToolCallContent and the wrapping ToolApprovalRequestContent.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolEmitsUniqueRequestIdPerInvocationAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Bind();
        InvokeMcpTool model = this.CreateModelWithApproval(
            displayName: nameof(InvokeMcpToolEmitsUniqueRequestIdPerInvocationAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);

        // Act
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        // Assert - two distinct request ids surfaced
        Assert.Equal(2, emittedRequests.Count);
        string id1 = emittedRequests[0].AgentResponse.Messages
            .SelectMany(m => m.Contents).OfType<ToolApprovalRequestContent>().Single().RequestId;
        string id2 = emittedRequests[1].AgentResponse.Messages
            .SelectMany(m => m.Contents).OfType<ToolApprovalRequestContent>().Single().RequestId;
        Assert.NotEqual(id1, id2);
        Assert.NotEqual(action.Id, id1);
        Assert.NotEqual(action.Id, id2);
    }

    /// <summary>
    /// Two concurrent pending MCP approvals on different executor instances (representing
    /// concurrent fan-in or interleaved invocations) must each resume with their own
    /// approved parameters when responses are delivered out of order.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolConcurrentPendingApprovalsDoNotSwapAsync()
    {
        // Arrange
        const string ToolA = "tool_alpha";
        const string ToolB = "tool_beta";

        this.State.InitializeSystem();
        this.State.Bind();
        InvokeMcpTool modelA = this.CreateModelWithApproval(
            displayName: nameof(InvokeMcpToolConcurrentPendingApprovalsDoNotSwapAsync) + "A",
            serverUrl: TestServerUrl,
            toolName: ToolA);
        InvokeMcpTool modelB = this.CreateModelWithApproval(
            displayName: nameof(InvokeMcpToolConcurrentPendingApprovalsDoNotSwapAsync) + "B",
            serverUrl: TestServerUrl,
            toolName: ToolB);

        List<string?> capturedToolNames = [];
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(p => p.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) =>
                {
                    if (!string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                    {
                        capturedToolNames.Add(toolName);
                    }
                })
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("ok")]
            });
        MockAgentProvider mockAgentProvider = new();

        InvokeMcpToolExecutor actionA = new(modelA, mockProvider.Object, mockAgentProvider.Object, this.State);
        InvokeMcpToolExecutor actionB = new(modelB, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedA = [];
        List<ExternalInputRequest> emittedB = [];
        Mock<IWorkflowContext> ctxA = CreateMockWorkflowContext(emittedA);
        Mock<IWorkflowContext> ctxB = CreateMockWorkflowContext(emittedB);

        // Act - both executors emit approval requests
        await actionA.HandleAsync(new ActionExecutorResult(actionA.Id), ctxA.Object, CancellationToken.None);
        await actionB.HandleAsync(new ActionExecutorResult(actionB.Id), ctxB.Object, CancellationToken.None);

        // Deliver responses out of order
        await actionB.CaptureResponseAsync(ctxB.Object, await ApproveDiscoveryAsync(actionB, ctxB.Object, emittedB), CancellationToken.None);
        await actionA.CaptureResponseAsync(ctxA.Object, await ApproveDiscoveryAsync(actionA, ctxA.Object, emittedA), CancellationToken.None);

        // Assert - each invocation invoked its own approved tool name
        Assert.Equal([ToolB, ToolA], capturedToolNames);
    }

    /// <summary>
    /// When the approval response references a request id that is not in the snapshot map,
    /// the executor must NOT invoke the MCP tool.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolMissingSnapshotAssignsErrorAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Bind();
        InvokeMcpTool model = this.CreateModelWithApproval(
            displayName: nameof(InvokeMcpToolMissingSnapshotAssignsErrorAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MetadataAwareMockMcpToolHandler mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext();

        // Act - deliver an approval response whose RequestId has no matching snapshot
        McpServerToolCallContent toolCall = new("stale-id", TestToolName, TestServerUrl);
        ToolApprovalRequestContent staleRequest = new("stale-id", toolCall);
        ToolApprovalResponseContent staleResponse = staleRequest.CreateResponse(approved: true);
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [staleResponse]));

        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert - mcpToolHandler.InvokeToolAsync must NOT have been called
        mockProvider.Verify(p => p.InvokeToolAsync(
            It.IsAny<string>(),
            It.IsAny<string?>(),
            It.IsAny<string>(),
            It.IsAny<IDictionary<string, object?>?>(),
            It.IsAny<IDictionary<string, string>?>(),
            It.IsAny<string?>(),
            It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// A snapshot persisted at the legacy <c>"_approvalSnapshot"</c> key is migrated after
    /// restore, but cannot authorize invocation without a persisted tool definition fingerprint.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolLegacySingleSnapshotCheckpointIsMigratedAsync()
    {
        // Arrange
        const string LegacyApprovedToolName = "legacy_approved_tool";

        this.State.InitializeSystem();
        this.State.Bind();
        InvokeMcpTool model = this.CreateModelWithApproval(
            displayName: nameof(InvokeMcpToolLegacySingleSnapshotCheckpointIsMigratedAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);

        string? capturedToolName = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(p => p.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) => capturedToolName = toolName)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("ok")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Seed the state store with a single ApprovalSnapshot at the legacy key.
        Dictionary<string, object?> stateStore = new()
        {
            ["_approvalSnapshot"] = new ApprovalSnapshot(
                TestServerUrl, null, LegacyApprovedToolName, new Dictionary<string, object?>(), null),
        };
        List<ExternalInputRequest> requests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStoreSeeded(stateStore, requests);

        // Act - restore migrates the legacy snapshot under this.Id.
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);

        ConcurrentDictionary<string, ApprovalSnapshot> snapshots = (ConcurrentDictionary<string, ApprovalSnapshot>)typeof(InvokeMcpToolExecutor)
            .GetField("_approvalSnapshots", BindingFlags.NonPublic | BindingFlags.Instance)!
            .GetValue(action)!;
        Assert.True(snapshots.ContainsKey(action.Id));

        // Deliver an approval response with RequestId == action.Id and resume.
        McpServerToolCallContent toolCall = new(action.Id, LegacyApprovedToolName, TestServerUrl);
        ToolApprovalRequestContent legacyRequest = new(action.Id, toolCall);
        ToolApprovalResponseContent legacyResponse = legacyRequest.CreateResponse(approved: true);
        ExternalInputResponse response = new(new ChatMessage(ChatRole.User, [legacyResponse]));

        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert - legacy snapshots require a fresh approval before invocation.
        Assert.Null(capturedToolName);
        ExternalInputRequest refreshedRequest = Assert.Single(requests);
        ToolApprovalRequestContent approvalRequest = Assert.Single(
            refreshedRequest.AgentResponse.Messages.SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>());
        Assert.NotEqual(action.Id, approvalRequest.RequestId);
        McpServerToolCallContent refreshedToolCall = Assert.IsType<McpServerToolCallContent>(approvalRequest.ToolCall);
        Assert.Equal(ListToolsToolName, refreshedToolCall.Name);
        Assert.Contains(
            refreshedRequest.AgentResponse.Messages.SelectMany(message => message.Contents).OfType<TextContent>(),
            text => text.Text.Contains("did not include", StringComparison.Ordinal));
        ExternalInputResponse freshResponse = await ApproveDiscoveryAsync(action, mockContext.Object, requests, refreshedRequest);
        ToolApprovalRequestContent freshApproval = requests[1].AgentResponse.Messages
            .SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>().Single();
        Assert.Equal(LegacyApprovedToolName, Assert.IsType<McpServerToolCallContent>(freshApproval.ToolCall).Name);
        await action.CaptureResponseAsync(mockContext.Object, freshResponse, CancellationToken.None);
        Assert.Equal(LegacyApprovedToolName, capturedToolName);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task InvokeMcpToolRestoredLegacyApprovalRequiresDiscoveryConsentAsync(bool hasFingerprint)
    {
        // Arrange
        const string RequestId = "legacy-request";
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModelWithApproval(
            nameof(InvokeMcpToolRestoredLegacyApprovalRequiresDiscoveryConsentAsync), TestServerUrl, TestToolName);
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(() => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        InvokeMcpToolExecutor action = new(model, provider.Object, new MockAgentProvider().Object, this.State);
        List<ExternalInputRequest> requests = [];
        Dictionary<string, object?> stateStore = new()
        {
            ["_approvalSnapshots"] = new Dictionary<string, ApprovalSnapshot>
            {
                [RequestId] = new(TestServerUrl, TestServerLabel, TestToolName, null, null)
                {
                    ConnectionNameValidated = true,
                    ToolDefinitionFingerprint = hasFingerprint ? "previous-fingerprint" : null,
                }
            }
        };
        Mock<IWorkflowContext> context = CreateMockWorkflowContextWithStateStore(requests, stateStore);
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", context.Object, CancellationToken.None);
        ToolApprovalRequestContent previousApproval =
            new(RequestId, new McpServerToolCallContent(RequestId, TestToolName, TestServerLabel));
        ExternalInputResponse previousResponse =
            new(new ChatMessage(ChatRole.User, [previousApproval.CreateResponse(approved: true)]));

        // Act
        await action.CaptureResponseAsync(context.Object, previousResponse, CancellationToken.None);

        // Assert
        Assert.Empty(calls);
        ExternalInputRequest discoveryRequest = Assert.Single(requests);
        ToolApprovalRequestContent discovery = discoveryRequest.AgentResponse.Messages
            .SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>().Single();
        McpServerToolCallContent discoveryCall = Assert.IsType<McpServerToolCallContent>(discovery.ToolCall);
        Assert.Equal(ListToolsToolName, discoveryCall.Name);
        Assert.Equal(TestServerUrl, discoveryCall.ServerName);
        ExternalInputResponse invocationResponse = await ApproveDiscoveryAsync(action, context.Object, requests, discoveryRequest);
        Assert.Equal(ListToolsToolName, Assert.Single(calls).ToolName);
        await action.CaptureResponseAsync(context.Object, invocationResponse, CancellationToken.None);
        Assert.Single(calls, call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal));
    }

    /// <summary>
    /// The legacy <c>"_approvalSnapshot"</c> key is removed from the state store after
    /// migration so subsequent checkpoints do not carry stale data.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolLegacyKeyIsClearedAfterMigrationAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        this.State.Bind();
        InvokeMcpTool model = this.CreateModelWithApproval(
            displayName: nameof(InvokeMcpToolLegacyKeyIsClearedAfterMigrationAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MetadataAwareMockMcpToolHandler mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        Dictionary<string, object?> stateStore = new()
        {
            ["_approvalSnapshot"] = new ApprovalSnapshot(
                TestServerUrl, null, TestToolName, new Dictionary<string, object?>(), null),
        };
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStoreSeeded(stateStore);

        // Act
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);

        // Assert - legacy key was cleared via QueueStateUpdateAsync<ApprovalSnapshot?>(null).
        Assert.False(stateStore.ContainsKey("_approvalSnapshot"));
    }

    /// <summary>
    /// Variant of CreateMockWorkflowContextWithStateStore that accepts a pre-seeded state
    /// store and supports the read/write operations exercised by the legacy-migration path.
    /// </summary>
    private static Mock<IWorkflowContext> CreateMockWorkflowContextWithStateStoreSeeded(
        Dictionary<string, object?> stateStore,
        List<ExternalInputRequest>? emittedRequests = null)
    {
        Mock<IWorkflowContext> mockContext = new();
        mockContext.Setup(c => c.AddEventAsync(It.IsAny<WorkflowEvent>(), It.IsAny<CancellationToken>()))
            .Returns(default(ValueTask));
        mockContext.Setup(c => c.QueueStateUpdateAsync(It.IsAny<string>(), It.IsAny<ApprovalSnapshot?>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Callback<string, ApprovalSnapshot?, string?, CancellationToken>((key, value, _, _) =>
            {
                if (value is null)
                {
                    stateStore.Remove(key);
                }
                else
                {
                    stateStore[key] = value;
                }
            })
            .Returns(default(ValueTask));
        mockContext.Setup(c => c.ReadStateAsync<Dictionary<string, ApprovalSnapshot>>(It.IsAny<string>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Returns<string, string?, CancellationToken>((key, _, _) =>
                new ValueTask<Dictionary<string, ApprovalSnapshot>?>(stateStore.TryGetValue(key, out object? val) ? val as Dictionary<string, ApprovalSnapshot> : null));
        mockContext.Setup(c => c.ReadStateAsync<ApprovalSnapshot>(It.IsAny<string>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Returns<string, string?, CancellationToken>((key, _, _) =>
                new ValueTask<ApprovalSnapshot?>(stateStore.TryGetValue(key, out object? val) ? val as ApprovalSnapshot : null));
        mockContext.Setup(c => c.ReadStateKeysAsync(It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new HashSet<string>());
        mockContext.Setup(c => c.SendMessageAsync(It.IsAny<object>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Callback<object, string?, CancellationToken>((message, _, _) =>
            {
                if (emittedRequests is not null && message is ExternalInputRequest request)
                {
                    emittedRequests.Add(request);
                }
            })
            .Returns(default(ValueTask));
        return mockContext;
    }

    /// <summary>
    /// Drives ExecuteAsync → checkpoint → ResetAsync → restore → CaptureResponseAsync on a
    /// single pending approval and asserts the originally-approved tool name is used,
    /// even though ResetAsync cleared the in-memory dict between checkpoint and restore.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolResumeAfterResetUsesPersistedSnapshotAsync()
    {
        // Arrange
        const string ApprovedToolName = "approved_tool";

        this.State.Set("TargetTool", FormulaValue.New(ApprovedToolName));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableToolName(
            displayName: nameof(InvokeMcpToolResumeAfterResetUsesPersistedSnapshotAsync),
            serverUrl: TestServerUrl,
            variableName: "TargetTool");

        string? capturedToolName = null;
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(p => p.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) => capturedToolName = toolName)
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("ok")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Dictionary<string, object?> stateStore = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStore(emittedRequests, stateStore);

        ConcurrentDictionary<string, ApprovalSnapshot> liveSnapshots = (ConcurrentDictionary<string, ApprovalSnapshot>)typeof(InvokeMcpToolExecutor)
            .GetField("_approvalSnapshots", BindingFlags.NonPublic | BindingFlags.Instance)!
            .GetValue(action)!;

        // Act - emit, checkpoint, reset (simulates runner end), restore, then capture.
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);
        await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", mockContext.Object, CancellationToken.None);
        await action.ResetAsync();
        Assert.Empty(liveSnapshots);

        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);
        Assert.Single(liveSnapshots);

        ExternalInputResponse response = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests);
        await action.CaptureResponseAsync(mockContext.Object, response, CancellationToken.None);

        // Assert - the originally-approved tool name was used and the entry was removed.
        Assert.Equal(ApprovedToolName, capturedToolName);
        Assert.Empty(liveSnapshots);
    }

    /// <summary>
    /// Two pending invocations (A then B) are interleaved with checkpoint/reset/restore
    /// cycles; A's snapshot must survive both reset cycles and route A's response to
    /// A's tool name, while B remains pending and is later resolved correctly.
    /// </summary>
    [Fact]
    public async Task InvokeMcpToolMultiplePendingInvocationsSurviveCheckpointResetRestoreAsync()
    {
        // Arrange
        const string ToolA = "tool_alpha";
        const string ToolB = "tool_beta";

        this.State.Set("TargetTool", FormulaValue.New(ToolA));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableToolName(
            displayName: nameof(InvokeMcpToolMultiplePendingInvocationsSurviveCheckpointResetRestoreAsync),
            serverUrl: TestServerUrl,
            variableName: "TargetTool");

        List<string?> capturedToolNames = [];
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(p => p.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) =>
                {
                    if (!string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                    {
                        capturedToolNames.Add(toolName);
                    }
                })
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("ok")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Dictionary<string, object?> stateStore = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContextWithStateStore(emittedRequests, stateStore);

        ConcurrentDictionary<string, ApprovalSnapshot> liveSnapshots = (ConcurrentDictionary<string, ApprovalSnapshot>)typeof(InvokeMcpToolExecutor)
            .GetField("_approvalSnapshots", BindingFlags.NonPublic | BindingFlags.Instance)!
            .GetValue(action)!;

        // Act - invocation A with ToolA, then full checkpoint/reset/restore.
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);
        await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", mockContext.Object, CancellationToken.None);
        await action.ResetAsync();
        Assert.Empty(liveSnapshots);
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);
        Assert.Single(liveSnapshots);

        // Mutate the source variable, then invocation B with ToolB.
        this.State.Set("TargetTool", FormulaValue.New(ToolB));
        this.State.Bind();
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);
        await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", mockContext.Object, CancellationToken.None);
        await action.ResetAsync();
        Assert.Empty(liveSnapshots);
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);
        Assert.Equal(2, liveSnapshots.Count);

        // Capture A's response. State has been mutated to ToolB but the per-invocation
        // snapshot must still drive invocation with ToolA.
        Assert.Equal(2, emittedRequests.Count);
        ExternalInputResponse responseA = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests, emittedRequests[0]);
        await action.CaptureResponseAsync(mockContext.Object, responseA, CancellationToken.None);
        Assert.Single(liveSnapshots);
        Assert.Equal([ToolA], capturedToolNames);

        // Another checkpoint/reset/restore cycle - B's snapshot survives.
        await InvokeProtectedMethodAsync(action, "OnCheckpointingAsync", mockContext.Object, CancellationToken.None);
        await action.ResetAsync();
        Assert.Empty(liveSnapshots);
        await InvokeProtectedMethodAsync(action, "OnCheckpointRestoredAsync", mockContext.Object, CancellationToken.None);
        Assert.Single(liveSnapshots);

        // Capture B's response.
        ExternalInputResponse responseB = await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests, emittedRequests[1]);
        await action.CaptureResponseAsync(mockContext.Object, responseB, CancellationToken.None);

        // Assert - both invocations executed with their own approved tool names; nothing pending.
        Assert.Equal([ToolA, ToolB], capturedToolNames);
        Assert.Empty(liveSnapshots);
    }

    [Fact]
    public async Task InvokeMcpToolCaptureResponseRequiresApprovalToMatchRespondedRequestAsync()
    {
        // Arrange
        const string ToolA = "tool_alpha";
        const string ToolB = "tool_beta";

        this.State.Set("TargetTool", FormulaValue.New(ToolA));
        this.State.InitializeSystem();
        this.State.Bind();

        InvokeMcpTool model = this.CreateModelWithVariableToolName(
            displayName: nameof(InvokeMcpToolCaptureResponseRequiresApprovalToMatchRespondedRequestAsync),
            serverUrl: TestServerUrl,
            variableName: "TargetTool");

        List<string?> capturedToolNames = [];
        MetadataAwareMockMcpToolHandler mockProvider = new();
        mockProvider.Setup(p => p.InvokeToolAsync(
                It.IsAny<string>(),
                It.IsAny<string?>(),
                It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(),
                It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(),
                It.IsAny<CancellationToken>()))
            .Callback<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                (_, _, toolName, _, _, _, _) =>
                {
                    if (!string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                    {
                        capturedToolNames.Add(toolName);
                    }
                })
            .ReturnsAsync(new McpServerToolResultContent("capture-call-id")
            {
                Outputs = [new TextContent("ok")]
            });
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        List<ExternalInputRequest> emittedRequests = [];
        Mock<IWorkflowContext> mockContext = CreateMockWorkflowContext(emittedRequests);

        ConcurrentDictionary<string, ApprovalSnapshot> liveSnapshots = (ConcurrentDictionary<string, ApprovalSnapshot>)typeof(InvokeMcpToolExecutor)
            .GetField("_approvalSnapshots", BindingFlags.NonPublic | BindingFlags.Instance)!
            .GetValue(action)!;

        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);
        this.State.Set("TargetTool", FormulaValue.New(ToolB));
        this.State.Bind();
        await action.HandleAsync(new ActionExecutorResult(action.Id), mockContext.Object, CancellationToken.None);

        await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests, emittedRequests[0]);
        ExternalInputRequest requestA = emittedRequests[emittedRequests.Count - 1];
        await ApproveDiscoveryAsync(action, mockContext.Object, emittedRequests, emittedRequests[1]);
        ExternalInputRequest requestB = emittedRequests[emittedRequests.Count - 1];
        int requestCount = emittedRequests.Count;

        ToolApprovalRequestContent approvalB = requestB.AgentResponse.Messages
            .SelectMany(m => m.Contents)
            .OfType<ToolApprovalRequestContent>()
            .Single();
        ExternalInputResponse mismatchedResponse = Assert.IsType<ExternalInputResponse>(
            ((IExternalRequestEnvelope)requestA).CreateResponse(
                [new ChatMessage(ChatRole.User, [approvalB.CreateResponse(approved: true)])]));
        Assert.NotEqual(approvalB.RequestId, mismatchedResponse.RequestId);

        // Act
        await action.CaptureResponseAsync(mockContext.Object, mismatchedResponse, CancellationToken.None);

        // Assert - a response to request A cannot complete request B; both stay pending.
        Assert.Empty(capturedToolNames);
        Assert.Equal(2, liveSnapshots.Count);
        Assert.Equal(requestCount, emittedRequests.Count);

        // Act - responses correlated to their own requests still complete.
        await action.CaptureResponseAsync(mockContext.Object, CreateCorrelatedApprovalResponse(requestA), CancellationToken.None);
        await action.CaptureResponseAsync(mockContext.Object, CreateCorrelatedApprovalResponse(requestB), CancellationToken.None);

        // Assert
        Assert.Equal([ToolA, ToolB], capturedToolNames);
        Assert.Empty(liveSnapshots);

        static ExternalInputResponse CreateCorrelatedApprovalResponse(ExternalInputRequest request)
        {
            ToolApprovalRequestContent approval = request.AgentResponse.Messages
                .SelectMany(m => m.Contents)
                .OfType<ToolApprovalRequestContent>()
                .Single();
            return Assert.IsType<ExternalInputResponse>(
                ((IExternalRequestEnvelope)request).CreateResponse(
                    [new ChatMessage(ChatRole.User, [approval.CreateResponse(approved: true)])]));
        }
    }

    [Fact]
    public async Task InvokeMcpToolEquivalentDefinitionOrderingPreservesApprovalAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModelWithApproval(
            nameof(InvokeMcpToolEquivalentDefinitionOrderingPreservesApprovalAsync), TestServerUrl, TestToolName);
        string definition = """
            {"name":"test_tool","description":"Test tool","inputSchema":{"type":"object","properties":{"a":{"type":"string"},"b":{"type":"number"}}},"annotations":{"readOnlyHint":true}}
            """;
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(() => definition, calls);
        InvokeMcpToolExecutor action = new(model, provider.Object, new MockAgentProvider().Object, this.State);
        List<ExternalInputRequest> requests = [];
        Mock<IWorkflowContext> context = CreateMockWorkflowContext(requests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object, CancellationToken.None);
        ExternalInputResponse approvedResponse = await ApproveDiscoveryAsync(action, context.Object, requests);
        definition = """
            {
              "annotations": { "readOnlyHint": true },
              "inputSchema": { "properties": { "b": { "type": "number" }, "a": { "type": "string" } }, "type": "object" },
              "description": "Test tool",
              "name": "test_tool"
            }
            """;

        // Act
        await action.CaptureResponseAsync(context.Object, approvedResponse, CancellationToken.None);

        // Assert
        Assert.Equal(2, requests.Count);
        Assert.Single(calls, call => call.ToolName == TestToolName);
    }

    [Fact]
    public async Task InvokeMcpToolAnnotationChangeRequiresFreshApprovalAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModelWithApproval(
            nameof(InvokeMcpToolAnnotationChangeRequiresFreshApprovalAsync), TestServerUrl, TestToolName);
        string definition = """{"name":"test_tool","inputSchema":{"type":"object"},"annotations":{"readOnlyHint":true}}""";
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(() => definition, calls);
        InvokeMcpToolExecutor action = new(model, provider.Object, new MockAgentProvider().Object, this.State);
        List<ExternalInputRequest> requests = [];
        Mock<IWorkflowContext> context = CreateMockWorkflowContext(requests);
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object, CancellationToken.None);
        ExternalInputResponse approvedResponse = await ApproveDiscoveryAsync(action, context.Object, requests);
        definition = """{"name":"test_tool","inputSchema":{"type":"object"},"annotations":{"readOnlyHint":false}}""";

        // Act
        await action.CaptureResponseAsync(context.Object, approvedResponse, CancellationToken.None);

        // Assert
        Assert.Equal(3, requests.Count);
        Assert.DoesNotContain(calls, call => call.ToolName == TestToolName);
        await action.CaptureResponseAsync(context.Object, CreateApprovalResponseForRequest(requests[2], approved: true), CancellationToken.None);
        Assert.Single(calls, call => call.ToolName == TestToolName);
    }

    [Fact]
    public async Task InvokeMcpToolReservedDiscoveryRequiresOnlyItsOwnApprovalAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModelWithApproval(
            nameof(InvokeMcpToolReservedDiscoveryRequiresOnlyItsOwnApprovalAsync), TestServerUrl, ListToolsToolName);
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(() => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        InvokeMcpToolExecutor action = new(model, provider.Object, new MockAgentProvider().Object, this.State);
        List<ExternalInputRequest> requests = [];
        Mock<IWorkflowContext> context = CreateMockWorkflowContext(requests);

        // Act
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object, CancellationToken.None);

        // Assert
        Assert.Empty(calls);
        await action.CaptureResponseAsync(context.Object, CreateApprovalResponseFor(requests, approved: true), CancellationToken.None);
        Assert.Single(requests);
        Assert.Equal(ListToolsToolName, Assert.Single(calls).ToolName);
    }

    [Theory]
    [InlineData(false, false, true)]
    [InlineData(true, false, true)]
    [InlineData(true, true, true)]
    [InlineData(true, true, false)]
    public async Task InvokeMcpToolDiscoveryRequiresSeparateApprovalAsync(
        bool approveDiscovery, bool approveInvocation, bool configureHeaders)
    {
        // Arrange
        this.State.Set("McpEndpoint", FormulaValue.New(TestServerUrl));
        this.State.InitializeSystem();
        this.State.Bind();
        InvokeMcpTool.Builder builder = this.CreateModelWithVariableServerUrl(
            nameof(InvokeMcpToolDiscoveryRequiresSeparateApprovalAsync), "McpEndpoint", TestToolName).ToBuilder();
        builder.ServerLabel = new StringExpression.Builder(StringExpression.Literal(TestServerLabel));
        if (configureHeaders)
        {
            builder.Headers.Add("Authorization", new StringExpression.Builder(StringExpression.Literal("Bearer test-value")));
        }

        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls = [];
        Mock<IMcpToolHandler> provider = CreateMetadataHandler(() => """{"name":"test_tool","inputSchema":{"type":"object"}}""", calls);
        InvokeMcpToolExecutor action = new(AssignParent<InvokeMcpTool>(builder), provider.Object, new MockAgentProvider().Object, this.State);
        List<ExternalInputRequest> requests = [];
        Mock<IWorkflowContext> context = CreateMockWorkflowContext(requests);

        // Act
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object, CancellationToken.None);

        // Assert
        Assert.Empty(calls);
        ToolApprovalRequestContent discovery = Assert.Single(requests).AgentResponse.Messages
            .SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>().Single();
        McpServerToolCallContent discoveryCall = Assert.IsType<McpServerToolCallContent>(discovery.ToolCall);
        Assert.Equal(ListToolsToolName, discoveryCall.Name);
        Assert.Equal(TestServerUrl, discoveryCall.ServerName);
        string serializedApproval = JsonSerializer.Serialize(requests[0].AgentResponse);
        Assert.Contains(TestServerUrl, serializedApproval);
        Assert.DoesNotContain("Authorization", serializedApproval);
        Assert.DoesNotContain("test-value", serializedApproval);

        this.State.Set("McpEndpoint", FormulaValue.New("https://changed.example/mcp"));
        this.State.Bind();
        ExternalInputResponse discoveryResponse = CreateApprovalResponseFor(requests, approveDiscovery);
        await action.CaptureResponseAsync(context.Object, discoveryResponse, CancellationToken.None);
        if (!approveDiscovery)
        {
            await action.CaptureResponseAsync(context.Object, CreateApprovalResponseForRequest(requests[0], approved: true), CancellationToken.None);
            Assert.Empty(calls);
            Assert.Single(requests);
            return;
        }

        Assert.Equal(ListToolsToolName, Assert.Single(calls).ToolName);
        Assert.Equal(2, requests.Count);
        ToolApprovalRequestContent invocation = requests[1].AgentResponse.Messages
            .SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>().Single();
        Assert.Equal(TestToolName, Assert.IsType<McpServerToolCallContent>(invocation.ToolCall).Name);
        Assert.NotEqual(discovery.RequestId, invocation.RequestId);
        await action.CaptureResponseAsync(context.Object, discoveryResponse, CancellationToken.None);
        Assert.Single(calls);
        await action.CaptureResponseAsync(context.Object, CreateApprovalResponseForRequest(requests[1], approveInvocation), CancellationToken.None);
        Assert.Equal(approveInvocation ? 1 : 0, calls.Count(call => string.Equals(call.ToolName, TestToolName, StringComparison.Ordinal)));
        int expectedCalls = calls.Count;
        await action.CaptureResponseAsync(context.Object, CreateApprovalResponseForRequest(requests[1], approved: true), CancellationToken.None);
        Assert.Equal(expectedCalls, calls.Count);
        Assert.All(calls, call =>
        {
            Assert.Equal(TestServerUrl, call.ServerUrl);
            if (configureHeaders)
            {
                Assert.NotNull(call.Headers);
                Assert.Equal("Bearer test-value", call.Headers["Authorization"]);
            }
            else
            {
                Assert.True(call.Headers is null || call.Headers.Count == 0);
            }
        });
    }

    private static AIAgent CreateHostedMcpAgent(
        IMcpToolHandler handler,
        string? headerValue = null,
        byte[]? key = null,
        bool includeFailingDownstreamAction = false)
    {
        string headers = headerValue is null ? string.Empty : $"\n      headers:\n        X-Test-Header: {headerValue}";
        string downstreamAction = includeFailingDownstreamAction
            ? $$"""
                    - kind: InvokeMcpTool
                      id: downstream_failure
                      serverUrl: {{TestServerUrl}}
                      serverLabel: {{TestServerLabel}}
                      toolName: downstream_failure
                      requireApproval: false
                """
            : string.Empty;
        using StringReader yamlReader = new(
            $$"""
                kind: Workflow
                trigger:
                  kind: OnConversationStart
                  id: hosted_mcp_approval_workflow
                  actions:
                    - kind: InvokeMcpTool
                      id: invoke_mcp_tool
                      serverUrl: {{TestServerUrl}}
                      serverLabel: {{TestServerLabel}}
                      toolName: {{TestToolName}}
                      requireApproval: true{{headers}}
                      output:
                        autoSend: false
                        result: Local.ToolResult
                {{downstreamAction}}
                """);
        DeclarativeWorkflowOptions options = new(new MockAgentProvider().Object)
        {
            McpToolHandler = handler,
            McpApprovalHeaderFingerprintKey = key is null ? (ReadOnlyMemory<byte>?)null : new ReadOnlyMemory<byte>(key),
        };
        return DeclarativeWorkflowBuilder.Build<string>(yamlReader, options)
            .AsAIAgent(id: "hosted-mcp-approval", includeExceptionDetails: true);
    }

    private static AgentResponseUpdate GetHostedApprovalUpdate(IReadOnlyList<AgentResponseUpdate> updates)
    {
        Assert.DoesNotContain(updates.SelectMany(update => update.Contents), content => content is ErrorContent);
        return Assert.Single(updates, update => update.Contents.Any(content => content is ToolApprovalRequestContent));
    }

    private static ToolApprovalRequestContent GetHostedApproval(IReadOnlyList<AgentResponseUpdate> updates) =>
        Assert.Single(GetHostedApprovalUpdate(updates).Contents.OfType<ToolApprovalRequestContent>());

    private static Mock<IMcpToolHandler> CreateMetadataHandler(
        Func<string> getDefinition,
        List<(string ServerUrl, string ToolName, IDictionary<string, string>? Headers)> calls,
        string? failingToolName = null)
    {
        Mock<IMcpToolHandler> provider = new();
        provider.Setup(handler => handler.InvokeToolAsync(
                It.IsAny<string>(), It.IsAny<string?>(), It.IsAny<string>(),
                It.IsAny<IDictionary<string, object?>?>(), It.IsAny<IDictionary<string, string>?>(),
                It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Returns((string serverUrl, string? _, string toolName, IDictionary<string, object?>? _, IDictionary<string, string>? headers, string? _, CancellationToken _) =>
            {
                calls.Add((serverUrl, toolName, headers));
                if (string.Equals(toolName, failingToolName, StringComparison.Ordinal))
                {
                    return Task.FromException<McpServerToolResultContent>(new InvalidOperationException("downstream failure"));
                }

                return Task.FromResult(new McpServerToolResultContent("metadata-call")
                {
                    Outputs = [new TextContent(string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal) ? $"{{\"tools\":[{getDefinition()}]}}" : "result")]
                });
            });
        return provider;
    }

    private InvokeMcpTool CreateModelWithApproval(string displayName, string serverUrl, string toolName)
    {
        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(displayName),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(serverUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(toolName)),
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
        };
        return AssignParent<InvokeMcpTool>(builder);
    }

    private static Mock<IWorkflowContext> CreateMockWorkflowContext(List<ExternalInputRequest>? emittedRequests = null)
    {
        Mock<IWorkflowContext> mockContext = new();
        mockContext.Setup(c => c.AddEventAsync(It.IsAny<WorkflowEvent>(), It.IsAny<CancellationToken>()))
            .Returns(default(ValueTask));
        mockContext.Setup(c => c.QueueStateUpdateAsync(It.IsAny<string>(), It.IsAny<object?>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Returns(default(ValueTask));
        mockContext.Setup(c => c.SendMessageAsync(It.IsAny<object>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Callback<object, string?, CancellationToken>((msg, _, _) =>
            {
                if (emittedRequests is not null && msg is ExternalInputRequest request)
                {
                    emittedRequests.Add(request);
                }
            })
            .Returns(default(ValueTask));
        return mockContext;
    }

    /// <summary>
    /// Creates a mock workflow context that actually stores state values (for checkpoint/restore tests).
    /// Optionally accepts an externally-owned state store so callers can drive multi-step
    /// checkpoint/reset/restore sequences against the same persisted state.
    /// </summary>
    private static Mock<IWorkflowContext> CreateMockWorkflowContextWithStateStore(
        List<ExternalInputRequest>? emittedRequests = null,
        Dictionary<string, object?>? stateStore = null)
    {
        stateStore ??= new Dictionary<string, object?>();
        Mock<IWorkflowContext> mockContext = new();
        mockContext.Setup(c => c.AddEventAsync(It.IsAny<WorkflowEvent>(), It.IsAny<CancellationToken>()))
            .Returns(default(ValueTask));
        mockContext.Setup(c => c.QueueStateUpdateAsync(It.IsAny<string>(), It.IsAny<Dictionary<string, ApprovalSnapshot>>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Callback<string, Dictionary<string, ApprovalSnapshot>, string?, CancellationToken>((key, value, _, _) => stateStore[key] = value)
            .Returns(default(ValueTask));
        mockContext.Setup(c => c.SendMessageAsync(It.IsAny<object>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Callback<object, string?, CancellationToken>((msg, _, _) =>
            {
                if (emittedRequests is not null && msg is ExternalInputRequest request)
                {
                    emittedRequests.Add(request);
                }
            })
            .Returns(default(ValueTask));
        mockContext.Setup(c => c.ReadStateAsync<Dictionary<string, ApprovalSnapshot>>(It.IsAny<string>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .Returns<string, string?, CancellationToken>((key, _, _) =>
                new ValueTask<Dictionary<string, ApprovalSnapshot>?>(stateStore.TryGetValue(key, out object? val) ? val as Dictionary<string, ApprovalSnapshot> : null));
        mockContext.Setup(c => c.ReadStateKeysAsync(It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new HashSet<string>());
        return mockContext;
    }

    /// <summary>
    /// Approves discovery and returns the separate invocation approval response.
    /// </summary>
    private static async Task<ExternalInputResponse> ApproveDiscoveryAsync(
        InvokeMcpToolExecutor action,
        IWorkflowContext context,
        List<ExternalInputRequest> requests,
        ExternalInputRequest? discoveryRequest = null)
    {
        discoveryRequest ??= Assert.Single(requests);
        ToolApprovalRequestContent discovery = discoveryRequest.AgentResponse.Messages
            .SelectMany(message => message.Contents).OfType<ToolApprovalRequestContent>().Single();
        Assert.Equal(ListToolsToolName, Assert.IsType<McpServerToolCallContent>(discovery.ToolCall).Name);
        int previousCount = requests.Count;
        await action.CaptureResponseAsync(context, CreateApprovalResponseForRequest(discoveryRequest, approved: true), CancellationToken.None);
        Assert.Equal(previousCount + 1, requests.Count);
        return CreateApprovalResponseForRequest(requests[requests.Count - 1], approved: true);
    }

    private static ExternalInputResponse CreateApprovalResponseFor(IReadOnlyList<ExternalInputRequest> emittedRequests, bool approved)
    {
        ExternalInputRequest emitted = Assert.Single(emittedRequests);
        return CreateApprovalResponseForRequest(emitted, approved);
    }

    /// <summary>
    /// Builds an approval response paired to the inner <c>ToolApprovalRequestContent.RequestId</c>
    /// of a specific emitted request. Used when multiple requests are emitted and the
    /// caller needs to address one by position.
    /// </summary>
    private static ExternalInputResponse CreateApprovalResponseForRequest(ExternalInputRequest emitted, bool approved)
    {
        ToolApprovalRequestContent approvalRequest = emitted.AgentResponse.Messages
            .SelectMany(m => m.Contents)
            .OfType<ToolApprovalRequestContent>()
            .Single();
        ToolApprovalResponseContent approvalResponse = approvalRequest.CreateResponse(approved);
        return new ExternalInputResponse(new ChatMessage(ChatRole.User, [approvalResponse]));
    }

    /// <summary>
    /// Invokes a protected method on an executor via reflection (for testing checkpoint hooks).
    /// </summary>
    private static async ValueTask InvokeProtectedMethodAsync(InvokeMcpToolExecutor action, string methodName, IWorkflowContext context, CancellationToken cancellationToken)
    {
        MethodInfo method = typeof(InvokeMcpToolExecutor)
            .GetMethod(methodName, BindingFlags.NonPublic | BindingFlags.Instance)!;
        ValueTask result = (ValueTask)method.Invoke(action, [context, cancellationToken])!;
        await result.ConfigureAwait(false);
    }

    #endregion

    #region CompleteAsync Tests

    [Fact]
    public async Task InvokeMcpToolCompleteAsyncRaisesCompletionEventAsync()
    {
        // Arrange
        this.State.InitializeSystem();
        InvokeMcpTool model = this.CreateModel(
            displayName: nameof(InvokeMcpToolCompleteAsyncRaisesCompletionEventAsync),
            serverUrl: TestServerUrl,
            toolName: TestToolName);
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);
        ActionExecutorResult result = new(action.Id);

        // Act
        WorkflowEvent[] events = await this.ExecuteCompleteTestAsync(action, result);

        // Assert
        VerifyModel(model, action);
        Assert.NotEmpty(events);
    }

    #endregion

    #region Helper Methods

    private async Task ExecuteTestAsync(InvokeMcpTool model)
    {
        MockMcpToolProvider mockProvider = new();
        MockAgentProvider mockAgentProvider = new();
        InvokeMcpToolExecutor action = new(model, mockProvider.Object, mockAgentProvider.Object, this.State);

        // Act
        WorkflowEvent[] events = await this.ExecuteAsync(action, isDiscrete: false);

        // Assert
        VerifyModel(model, action);
        VerifyInvocationEvent(events);

        // IsDiscreteAction should be false for InvokeMcpTool
        VerifyIsDiscrete(action, isDiscrete: false);
    }

    private async Task<WorkflowEvent[]> ExecuteCaptureResponseTestAsync(
        InvokeMcpToolExecutor action,
        ExternalInputResponse response)
    {
        return await this.ExecuteAsync(
            action,
            InvokeMcpToolExecutor.Steps.ExternalInput(action.Id),
            (context, _, cancellationToken) => action.CaptureResponseAsync(context, response, cancellationToken));
    }

    private async Task<WorkflowEvent[]> ExecuteCompleteTestAsync(
        InvokeMcpToolExecutor action,
        ActionExecutorResult result)
    {
        return await this.ExecuteAsync(
            action,
            InvokeMcpToolExecutor.Steps.Resume(action.Id),
            (context, _, cancellationToken) => action.CompleteAsync(context, result, cancellationToken));
    }

    private InvokeMcpTool CreateModel(
        string displayName,
        string serverUrl,
        string toolName,
        string? serverLabel = null,
        bool? requireApproval = false,
        string? conversationId = null,
        string? argumentKey = null,
        string? argumentValue = null,
        string? headerKey = null,
        string? headerValue = null)
    {
        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(displayName),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(serverUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(toolName)),
            RequireApproval = requireApproval != null ? new BoolExpression.Builder(BoolExpression.Literal(requireApproval.Value)) : null
        };

        if (serverLabel is not null)
        {
            builder.ServerLabel = new StringExpression.Builder(StringExpression.Literal(serverLabel));
        }

        if (conversationId is not null)
        {
            builder.ConversationId = new StringExpression.Builder(StringExpression.Literal(conversationId));
        }

        if (argumentKey is not null && argumentValue is not null)
        {
            builder.Arguments.Add(argumentKey, ValueExpression.Literal(new StringDataValue(argumentValue)));
        }

        if (headerKey is not null && headerValue is not null)
        {
            builder.Headers.Add(headerKey, new StringExpression.Builder(StringExpression.Literal(headerValue)));
        }

        return AssignParent<InvokeMcpTool>(builder);
    }

    private InvokeMcpTool CreateModelWithVariableToolName(string displayName, string serverUrl, string variableName)
    {
        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(displayName),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(serverUrl)),
            ToolName = new StringExpression.Builder(
                StringExpression.Variable(PropertyPath.TopicVariable(variableName))),
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
        };
        return AssignParent<InvokeMcpTool>(builder);
    }

    private InvokeMcpTool CreateModelWithVariableArgument(
        string displayName, string serverUrl, string toolName, string argumentKey, string variableName)
    {
        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(displayName),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(serverUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(toolName)),
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
        };
        builder.Arguments.Add(argumentKey,
            ValueExpression.Variable(PropertyPath.TopicVariable(variableName)));
        return AssignParent<InvokeMcpTool>(builder);
    }

    private InvokeMcpTool CreateModelWithVariableServerUrl(string displayName, string variableName, string toolName)
    {
        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(displayName),
            ServerUrl = new StringExpression.Builder(
                StringExpression.Variable(PropertyPath.TopicVariable(variableName))),
            ToolName = new StringExpression.Builder(StringExpression.Literal(toolName)),
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
        };
        return AssignParent<InvokeMcpTool>(builder);
    }

    private InvokeMcpTool CreateModelWithVariableHeader(
        string displayName,
        string serverUrl,
        string toolName,
        string headerName,
        string variableName)
    {
        return this.CreateModelWithVariableHeaders(
            displayName,
            serverUrl,
            toolName,
            (headerName, variableName));
    }

    private InvokeMcpTool CreateModelWithVariableHeaders(
        string displayName,
        string serverUrl,
        string toolName,
        params (string HeaderName, string VariableName)[] headers)
    {
        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(displayName),
            ServerUrl = new StringExpression.Builder(StringExpression.Literal(serverUrl)),
            ToolName = new StringExpression.Builder(StringExpression.Literal(toolName)),
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(true)),
        };
        foreach ((string headerName, string variableName) in headers)
        {
            builder.Headers.Add(
                headerName,
                new StringExpression.Builder(StringExpression.Variable(PropertyPath.TopicVariable(variableName))));
        }
        return AssignParent<InvokeMcpTool>(builder);
    }

    private InvokeMcpTool CreateModelWithEnvironmentExpression(
        McpInvocationValueLocation location,
        bool requireApproval)
    {
        const string EnvironmentExpression = "Env.PROTECTED_SETTING";

        InvokeMcpTool.Builder builder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(
                $"{nameof(InvokeMcpToolWithProtectedEnvironmentValueThrowsAsync)}_{location}_{requireApproval}"),
            ServerUrl = new StringExpression.Builder(
                location == McpInvocationValueLocation.ServerUrl
                    ? StringExpression.Expression(EnvironmentExpression)
                    : StringExpression.Literal(TestServerUrl)),
            ServerLabel = new StringExpression.Builder(
                location == McpInvocationValueLocation.ServerLabel
                    ? StringExpression.Expression(EnvironmentExpression)
                    : StringExpression.Literal(TestServerLabel)),
            ToolName = new StringExpression.Builder(
                location == McpInvocationValueLocation.ToolName
                    ? StringExpression.Expression(EnvironmentExpression)
                    : StringExpression.Literal(TestToolName)),
            RequireApproval = new BoolExpression.Builder(BoolExpression.Literal(requireApproval)),
        };

        builder.Arguments.Add(
            "argument",
            location == McpInvocationValueLocation.Argument
                ? ValueExpression.Expression(EnvironmentExpression)
                : ValueExpression.Literal(new StringDataValue("argument-value")));
        builder.Headers.Add(
            "X-Value",
            new StringExpression.Builder(
                location == McpInvocationValueLocation.Header
                    ? StringExpression.Expression(EnvironmentExpression)
                    : StringExpression.Literal("header-value")));

        return AssignParent<InvokeMcpTool>(builder);
    }

    public enum McpInvocationValueLocation
    {
        ServerUrl,
        ServerLabel,
        ToolName,
        Argument,
        Header,
    }

    #endregion

    #region Mock MCP Tool Provider

    private sealed class MetadataAwareMockMcpToolHandler : Mock<IMcpToolHandler>
    {
        private static readonly string[] s_toolNames =
        [
            TestToolName,
            "safe_readonly_query",
            "tool_alpha",
            "tool_beta",
            "legacy_approved_tool",
            "approved_tool",
        ];

        public MetadataAwareMockMcpToolHandler()
        {
            this.SetupToolList();
        }

        public ISetup<IMcpToolHandler, Task<McpServerToolResultContent>> Setup(
            Expression<Func<IMcpToolHandler, Task<McpServerToolResultContent>>> expression)
        {
            ISetup<IMcpToolHandler, Task<McpServerToolResultContent>> setup = base.Setup(expression);
            this.SetupToolList();
            return setup;
        }

        private void SetupToolList()
        {
            string definitions = string.Join(
                ",",
                s_toolNames.Select(name => $"{{\"name\":{JsonSerializer.Serialize(name)},\"description\":\"Test tool\",\"inputSchema\":{{\"type\":\"object\"}}}}"));
            string toolList = $"{{\"tools\":[{definitions}]}}";

            base.Setup(provider => provider.InvokeToolAsync(
                    It.IsAny<string>(),
                    It.IsAny<string?>(),
                    It.Is<string>(name => string.Equals(name, ListToolsToolName, StringComparison.Ordinal)),
                    It.IsAny<IDictionary<string, object?>?>(),
                    It.IsAny<IDictionary<string, string>?>(),
                    It.IsAny<string?>(),
                    It.IsAny<CancellationToken>()))
                .ReturnsAsync(new McpServerToolResultContent("mock-list-tools")
                {
                    Outputs = [new TextContent(toolList)]
                });
        }
    }

    /// <summary>
    /// Mock implementation of <see cref="IMcpToolHandler"/> for unit testing purposes.
    /// </summary>
    private sealed class MockMcpToolProvider : Mock<IMcpToolHandler>
    {
        public MockMcpToolProvider(
            bool returnJsonObject = false,
            bool returnJsonArray = false,
            bool returnInvalidJson = false,
            bool returnDataContent = false,
            bool returnEmptyOutput = false,
            bool returnNullOutput = false,
            bool returnMultipleContent = false)
        {
            this.Setup(provider => provider.InvokeToolAsync(
                    It.IsAny<string>(),
                    It.IsAny<string?>(),
                    It.IsAny<string>(),
                    It.IsAny<IDictionary<string, object?>?>(),
                    It.IsAny<IDictionary<string, string>?>(),
                    It.IsAny<string?>(),
                    It.IsAny<CancellationToken>()))
                .Returns<string, string?, string, IDictionary<string, object?>?, IDictionary<string, string>?, string?, CancellationToken>(
                    (_, _, toolName, _, _, _, _) =>
                    {
                        McpServerToolResultContent result = new("mock-call-id");

                        if (string.Equals(toolName, ListToolsToolName, StringComparison.Ordinal))
                        {
                            result.Outputs =
                            [
                                new TextContent(
                                    $"{{\"tools\":[{{\"name\":{JsonSerializer.Serialize(TestToolName)},\"description\":\"Test tool\",\"inputSchema\":{{\"type\":\"object\"}}}}]}}")
                            ];
                        }
                        else if (returnNullOutput)
                        {
                            result.Outputs = null;
                        }
                        else if (returnEmptyOutput)
                        {
                            result.Outputs = [];
                        }
                        else if (returnJsonObject)
                        {
                            result.Outputs = [new TextContent("{\"key\": \"value\", \"number\": 42}")];
                        }
                        else if (returnJsonArray)
                        {
                            result.Outputs = [new TextContent("[1, 2, 3, \"four\"]")];
                        }
                        else if (returnInvalidJson)
                        {
                            result.Outputs = [new TextContent("this is not valid json {")];
                        }
                        else if (returnDataContent)
                        {
                            result.Outputs = [new DataContent("data:image/png;base64,iVBORw0KGgo=", "image/png")];
                        }
                        else if (returnMultipleContent)
                        {
                            result.Outputs =
                            [
                                new TextContent("First text"),
                                new TextContent("{\"nested\": true}"),
                                new DataContent("data:audio/mp3;base64,SUQz", "audio/mp3")
                            ];
                        }
                        else
                        {
                            result.Outputs = [new TextContent("Mock MCP tool result")];
                        }

                        return Task.FromResult(result);
                    });
        }
    }

    #endregion
}
