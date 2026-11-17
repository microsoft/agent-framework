// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Execution;
using Microsoft.Agents.AI.Workflows.InProc;
using Microsoft.Agents.AI.Workflows.Specialized;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public class AIAgentHostExecutorTests : AIAgentHostingExecutorTestsBase
{
    [Theory]
    [InlineData(null, null)]
    [InlineData(null, true)]
    [InlineData(null, false)]
    [InlineData(true, null)]
    [InlineData(true, true)]
    [InlineData(true, false)]
    [InlineData(false, null)]
    [InlineData(false, true)]
    [InlineData(false, false)]
    public async Task Test_AgentHostExecutor_EmitsStreamingUpdatesIFFConfiguredAsync(bool? executorSetting, bool? turnSetting)
    {
        // Arrange
        TestRunContext testContext = new();
        TestReplayAgent agent = new(TestMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new() { EmitAgentUpdateEvents = executorSetting });
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.TakeTurnAsync(new(turnSetting), testContext.BindWorkflowContext(executor.Id));

        // Assert
        // The rules are: TurnToken overrides Agent, if set. Default to false, if both unset.
        bool expectingEvents = turnSetting ?? executorSetting ?? false;

        AgentResponseUpdateEvent[] updates = testContext.Events.OfType<AgentResponseUpdateEvent>().ToArray();
        CheckResponseUpdateEventsAgainstTestMessages(updates, expectingEvents, agent.GetDescriptiveId());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task Test_AgentHostExecutor_EmitsResponseIFFConfiguredAsync(bool executorSetting)
    {
        // Arrange
        TestRunContext testContext = new();
        TestReplayAgent agent = new(TestMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new() { EmitAgentResponseEvents = executorSetting });
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert
        AgentResponseEvent[] updates = testContext.Events.OfType<AgentResponseEvent>().ToArray();
        CheckResponseEventsAgainstTestMessages(updates, expectingResponse: executorSetting, agent.GetDescriptiveId());
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData(" ")]
    public async Task Test_AgentHostExecutor_AssignsStableMessageIdToContentfulStreamingUpdatesAsync(string? missingMessageId)
    {
        // Arrange
        TestRunContext testContext = new();
        AIAgentHostExecutor executor =
            new(
                new MissingMessageIdAgent(missingMessageId),
                new()
                {
                    EmitAgentUpdateEvents = true,
                    EmitAgentResponseEvents = true,
                });
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert
        AgentResponseUpdateEvent[] updateEvents = testContext.Events.OfType<AgentResponseUpdateEvent>().ToArray();
        Assert.Equal(3, updateEvents.Length);
        Assert.Equal(string.Empty, updateEvents[0].Update.MessageId);

        string? messageId = updateEvents[1].Update.MessageId;
        Assert.False(string.IsNullOrEmpty(messageId));
        Assert.All(updateEvents.Skip(1), updateEvent => Assert.True(updateEvent.Update.MessageId == messageId));

        AgentResponseEvent responseEvent = Assert.Single(testContext.Events.OfType<AgentResponseEvent>());
        ChatMessage responseMessage = Assert.Single(responseEvent.Response.Messages);
        Assert.Equal(messageId, responseMessage.MessageId);
        Assert.Equal("hello world", responseMessage.Text);
    }

    private static ChatMessage UserMessage => new(ChatRole.User, "Hello from User!") { AuthorName = "User" };
    private static ChatMessage AssistantMessage => new(ChatRole.Assistant, "Hello from Assistant!") { AuthorName = "User" };
    private static ChatMessage TestAgentMessage => new(ChatRole.Assistant, $"Hello from {TestAgentName}!") { AuthorName = TestAgentName };

    private sealed class MissingMessageIdAgent(string? messageId) : TestReplayAgent
    {
        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            yield return new AgentResponseUpdate(
                new ChatResponseUpdate
                {
                    MessageId = "",
                    ResponseId = "response-id",
                });
            yield return new AgentResponseUpdate(
                new ChatResponseUpdate(ChatRole.Assistant, "hello ")
                {
                    MessageId = messageId,
                    ResponseId = "response-id",
                });
            yield return new AgentResponseUpdate(ChatRole.Assistant, "world")
            {
                MessageId = messageId,
                ResponseId = "response-id",
                Role = null,
                RawRepresentation = new object(),
            };
            await Task.CompletedTask;
        }
    }

    [Theory]
    [InlineData(true, true, false, false)]
    [InlineData(true, true, false, true)]
    [InlineData(true, true, true, false)]
    [InlineData(true, true, true, true)]
    [InlineData(true, false, false, false)]
    [InlineData(true, false, false, true)]
    [InlineData(true, false, true, false)]
    [InlineData(true, false, true, true)]
    [InlineData(false, true, false, false)]
    [InlineData(false, true, false, true)]
    [InlineData(false, true, true, false)]
    [InlineData(false, true, true, true)]
    [InlineData(false, false, false, false)]
    [InlineData(false, false, false, true)]
    [InlineData(false, false, true, false)]
    [InlineData(false, false, true, true)]
    public async Task Test_AgentHostExecutor_ReassignsRolesIFFConfiguredAsync(bool executorSetting, bool includeUser, bool includeSelfMessages, bool includeOtherMessages)
    {
        // Arrange
        TestRunContext testContext = new();
        RoleCheckAgent agent = new(false, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new() { ReassignOtherAgentsAsUsers = executorSetting });
        testContext.ConfigureExecutor(executor);

        List<ChatMessage> messages = [];

        if (includeUser)
        {
            messages.Add(UserMessage);
        }

        if (includeSelfMessages)
        {
            messages.Add(TestAgentMessage);
        }

        if (includeOtherMessages)
        {
            messages.Add(AssistantMessage);
        }

        // Act
        await executor.Router.RouteMessageAsync(messages, testContext.BindWorkflowContext(executor.Id));

        async Task actAsync() => await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert
        bool shouldThrow = includeOtherMessages && !executorSetting;

        if (shouldThrow)
        {
            await Assert.ThrowsAsync<InvalidOperationException>(actAsync);
        }
        else
        {
            Assert.Null(await Record.ExceptionAsync(actAsync));
        }
    }

    [Theory]
    [InlineData(true, TestAgentRequestType.FunctionCall)]
    [InlineData(false, TestAgentRequestType.FunctionCall)]
    //[InlineData(true, TestAgentRequestType.UserInputRequest)] TODO: Enable when we support polymorphic routing
    [InlineData(false, TestAgentRequestType.UserInputRequest)]
    public async Task Test_AgentHostExecutor_InterceptsRequestsIFFConfiguredAsync(bool intercept, TestAgentRequestType requestType)
    {
        const int UnpairedRequestCount = 2;
        const int PairedRequestCount = 3;

        // Arrange
        TestRunContext testContext = new();
        TestRequestAgent agent = new(requestType, UnpairedRequestCount, PairedRequestCount, TestAgentId, TestAgentName);
        AIAgentHostOptions agentHostOptions = requestType switch
        {
            TestAgentRequestType.FunctionCall =>
                new()
                {
                    EmitAgentResponseEvents = true,
                    InterceptUnterminatedFunctionCalls = intercept
                },
            TestAgentRequestType.UserInputRequest =>
                new()
                {
                    EmitAgentResponseEvents = true,
                    InterceptUserInputRequests = intercept
                },
            _ => throw new NotSupportedException()
        };

        AIAgentHostExecutor executor = new(agent, agentHostOptions);
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert
        List<object> responses;
        if (intercept)
        {
            // We expect to have a sent message containing the requests as an ExternalRequest
            switch (requestType)
            {
                case TestAgentRequestType.FunctionCall:
                    responses = ExtractAndValidateRequestContents<FunctionCallContent>();
                    break;
                case TestAgentRequestType.UserInputRequest:
                    responses = ExtractAndValidateRequestContents<ToolApprovalRequestContent>();
                    break;
                default:
                    throw new NotSupportedException();
            }

            List<object> ExtractAndValidateRequestContents<TRequest>() where TRequest : AIContent
            {
                IEnumerable<TRequest> requests = Assert.Contains(executor.Id, testContext.QueuedMessages)
                                                            .Select(envelope => envelope.Message as TRequest)
                                                            .Where(item => item is not null)
                                                            .Select(item => item!);

                return agent.ValidateUnpairedRequests(requests).ToList();
            }
        }
        else
        {
            responses = agent.ValidateUnpairedRequests([.. testContext.ExternalRequests]).ToList<object>();
        }

        // Act 2
        foreach (object response in responses.Take(UnpairedRequestCount - 1))
        {
            await executor.Router.RouteMessageAsync(response, testContext.BindWorkflowContext(executor.Id));
        }

        // Assert 2
        // A partial response batch must not invoke the agent again.
        List<AgentResponseEvent> agentResponseEvents = testContext.Events.OfType<AgentResponseEvent>().ToList();
        Assert.Single(agentResponseEvents);

        // Act 3
        object finalResponse = responses.Last();
        await executor.Router.RouteMessageAsync(finalResponse, testContext.BindWorkflowContext(executor.Id));

        // Assert 3
        // Now that we are finished, we expect the agent to have produced a final response
        agentResponseEvents = testContext.Events.OfType<AgentResponseEvent>().ToList();
        Assert.NotEmpty(agentResponseEvents);
        AgentResponseEvent lastResponseEvent = agentResponseEvents.Last();

        Assert.Equal("Done", lastResponseEvent.Response.Text);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task Test_AgentHostExecutor_MultipleApprovals_ResumesOnlyAfterAllResponsesAsync(
        bool streaming, bool respondTogether)
    {
        // Arrange
        MultipleApprovalHarness harness = new();
        Workflow workflow = AgentWorkflowBuilder.BuildSequential(harness.Agent);
        using CancellationTokenSource cts = new(TimeSpan.FromSeconds(30));
        await using StreamingRun run = await InProcessExecution.RunStreamingAsync(
            workflow, new List<ChatMessage> { new(ChatRole.User, "echo a and b") }, cancellationToken: cts.Token);
        Assert.True(await run.TrySendMessageAsync(new TurnToken(emitEvents: streaming)));

        List<ExternalRequest> requests = [];
        await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: false, cts.Token))
        {
            Assert.IsNotType<ExecutorFailedEvent>(evt);
            Assert.IsNotType<WorkflowErrorEvent>(evt);
            if (evt is RequestInfoEvent requestInfo)
            {
                requests.Add(requestInfo.Request);
            }
        }

        Assert.Equal(2, requests.Count);
        Assert.Empty(harness.ExecutedTexts);
        Assert.Equal(1, harness.ChatCallCount);
        List<WorkflowEvent> resumedEvents = [];

        // Act
        for (int i = 0; i < requests.Count; i++)
        {
            ExternalRequest request = requests[i];
            ToolApprovalRequestContent? approval = request.Data.As<ToolApprovalRequestContent>();
            Assert.NotNull(approval);
            await run.SendResponseAsync(request.CreateResponse(approval.CreateResponse(approved: true)));

            if (!respondTogether && i == 0)
            {
                await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: false, cts.Token))
                {
                    resumedEvents.Add(evt);
                }

                // Assert
                Assert.Empty(harness.ExecutedTexts);
                Assert.Equal(1, harness.ChatCallCount);
                Assert.Empty(resumedEvents.OfType<WorkflowOutputEvent>());
            }
        }

        await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: false, cts.Token))
        {
            resumedEvents.Add(evt);
        }

        // Assert
        Assert.Empty(resumedEvents.OfType<ExecutorFailedEvent>());
        Assert.Empty(resumedEvents.OfType<WorkflowErrorEvent>());
        Assert.Equal(["a", "b"], harness.ExecutedTexts.OrderBy(text => text, StringComparer.Ordinal));
        Assert.Equal(2, harness.ChatCallCount);
        WorkflowOutputEvent output = Assert.Single(resumedEvents.OfType<WorkflowOutputEvent>(), evt => evt.Data is List<ChatMessage>);
        List<ChatMessage>? messages = output.As<List<ChatMessage>>();
        Assert.NotNull(messages);
        Assert.Equal("Both tools completed.", messages.Last().Text);
        Assert.Equal(
            ["c1", "c2"],
            messages.SelectMany(message => message.Contents).OfType<ToolApprovalResponseContent>().Select(answer => answer.ToolCall.CallId));
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task Test_AgentHostExecutor_PartialApprovalBatch_SurvivesCheckpointAsync(bool streaming, bool approveFirst)
    {
        // Arrange
        MultipleApprovalHarness harness = new();
        Workflow workflow = AgentWorkflowBuilder.BuildSequential(harness.Agent);
        InProcessExecutionEnvironment environment = InProcessExecution.OffThread.WithCheckpointing(CheckpointManager.CreateJson(new InMemoryJsonStore()));
        using CancellationTokenSource cts = new(TimeSpan.FromSeconds(30));
        List<ExternalRequest> requests = [];
        CheckpointInfo? partialCheckpoint = null;
        await using (StreamingRun run = await environment.RunStreamingAsync(workflow, new List<ChatMessage> { new(ChatRole.User, "echo a and b") }))
        {
            Assert.True(await run.TrySendMessageAsync(new TurnToken(emitEvents: streaming)));
            await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: false, cts.Token))
            {
                Assert.IsNotType<ExecutorFailedEvent>(evt);
                Assert.IsNotType<WorkflowErrorEvent>(evt);
                if (evt is RequestInfoEvent requestInfo)
                {
                    requests.Add(requestInfo.Request);
                }
            }

            Assert.Equal(2, requests.Count);
            ToolApprovalRequestContent? secondApproval = requests[1].Data.As<ToolApprovalRequestContent>();
            Assert.NotNull(secondApproval);

            // Act
            await run.SendResponseAsync(requests[1].CreateResponse(secondApproval.CreateResponse(approved: true)));
            await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: true, cts.Token))
            {
                Assert.IsNotType<ExecutorFailedEvent>(evt);
                Assert.IsNotType<WorkflowErrorEvent>(evt);
                if (evt is SuperStepCompletedEvent step && step.CompletionInfo?.Checkpoint is { } checkpoint)
                {
                    partialCheckpoint = checkpoint;
                    break;
                }
            }

            Assert.Empty(harness.ExecutedTexts);
            Assert.Equal(1, harness.ChatCallCount);
        }

        Assert.NotNull(partialCheckpoint);
        List<WorkflowEvent> resumedEvents = [];
        await using (StreamingRun resumed = await environment.ResumeStreamingAsync(workflow, partialCheckpoint))
        {
            ToolApprovalRequestContent? firstApproval = requests[0].Data.As<ToolApprovalRequestContent>();
            Assert.NotNull(firstApproval);
            await resumed.SendResponseAsync(requests[0].CreateResponse(firstApproval.CreateResponse(approved: approveFirst)));
            await foreach (WorkflowEvent evt in resumed.WatchStreamAsync(blockOnPendingRequest: false, cts.Token))
            {
                resumedEvents.Add(evt);
            }
        }

        // Assert
        Assert.Empty(resumedEvents.OfType<ExecutorFailedEvent>());
        Assert.Empty(resumedEvents.OfType<WorkflowErrorEvent>());
        Assert.Equal(approveFirst ? ["a", "b"] : ["b"], harness.ExecutedTexts.OrderBy(text => text, StringComparer.Ordinal));
        Assert.Equal(2, harness.ChatCallCount);
        WorkflowOutputEvent output = Assert.Single(resumedEvents.OfType<WorkflowOutputEvent>(), evt => evt.Data is List<ChatMessage>);
        List<ChatMessage>? messages = output.As<List<ChatMessage>>();
        Assert.NotNull(messages);
        Assert.Equal(
            ["c1", "c2"],
            messages.SelectMany(message => message.Contents).OfType<ToolApprovalResponseContent>().Select(answer => answer.ToolCall.CallId));
    }

    private sealed class MultipleApprovalHarness
    {
        private int _chatCallCount;

        public ConcurrentQueue<string> ExecutedTexts { get; } = new();
        public int ChatCallCount => Volatile.Read(ref this._chatCallCount);
        public ChatClientAgent Agent { get; }

        public MultipleApprovalHarness()
        {
            AIFunction echo = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(
                (string text) =>
                {
                    this.ExecutedTexts.Enqueue(text);
                    return text;
                },
                name: "echo"));
            Mock<IChatClient> client = new();
            client.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions?>(), It.IsAny<CancellationToken>()))
                .ReturnsAsync(this.CreateResponse);
            client.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions?>(), It.IsAny<CancellationToken>()))
                .Returns(() => this.CreateResponse().ToChatResponseUpdates().ToAsyncEnumerable());
            this.Agent = new(client.Object, name: "clerk", tools: [echo]);
        }

        private ChatResponse CreateResponse()
        {
            return Interlocked.Increment(ref this._chatCallCount) == 1
                ? new(new ChatMessage(ChatRole.Assistant,
                [
                    new FunctionCallContent("c1", "echo", new Dictionary<string, object?> { ["text"] = "a" }),
                    new FunctionCallContent("c2", "echo", new Dictionary<string, object?> { ["text"] = "b" }),
                ]))
                : new(new ChatMessage(ChatRole.Assistant, "Both tools completed."));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Test_AgentHostExecutor_OutOfOrderApprovals_ResumeInRequestOrderAsync(bool streaming)
    {
        // Arrange
        ToolApprovalRequestContent firstRequest = new("request-1", new FunctionCallContent("c1", "echo"));
        ToolApprovalRequestContent secondRequest = new("request-2", new FunctionCallContent("c2", "echo"));
        List<ChatMessage> agentMessages = [new(ChatRole.Assistant, [firstRequest, secondRequest])];
        MixedContentAgent agent = new(agentMessages, TestAgentId, TestAgentName);
        TestRunContext testContext = new();
        AIAgentHostExecutor executor = new(agent, new() { EmitAgentUpdateEvents = streaming });
        testContext.ConfigureExecutor(executor);
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        ExternalRequest[] pendingRequests = testContext.ExternalRequests.ToArray();
        Assert.Equal(2, pendingRequests.Length);
        Assert.Equal(
            [firstRequest.RequestId, secondRequest.RequestId],
            pendingRequests.Select(request => request.Data.As<ToolApprovalRequestContent>()?.RequestId));
        agentMessages.Clear();
        agentMessages.Add(new(ChatRole.Assistant,
        [
            new FunctionCallContent("c1", "echo") { InformationalOnly = true },
            new FunctionCallContent("c2", "echo") { InformationalOnly = true },
        ]));
        agentMessages.Add(new(ChatRole.Tool,
        [
            new FunctionResultContent("c1", "a"),
            new FunctionResultContent("c2", "b"),
        ]));
        agentMessages.Add(new(ChatRole.Assistant, "Done"));

        // Act
        foreach (ExternalRequest pendingRequest in Enumerable.Reverse(pendingRequests))
        {
            ToolApprovalRequestContent? approval = pendingRequest.Data.As<ToolApprovalRequestContent>();
            Assert.NotNull(approval);
            var result = await executor.Router.RouteMessageAsync(
                pendingRequest.CreateResponse(approval.CreateResponse(approved: true)),
                testContext.BindWorkflowContext(executor.Id));
            Assert.Null(result?.Exception);
        }

        // Assert
        List<List<ChatMessage>> resumedInputs = agent.ReceivedMessages.Skip(1).ToList();
        Assert.Equal(
            [firstRequest.RequestId, secondRequest.RequestId],
            resumedInputs.SelectMany(messages => messages)
                .SelectMany(message => message.Contents)
                .OfType<ToolApprovalResponseContent>()
                .Select(response => response.RequestId));
        Assert.Single(resumedInputs);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Test_AgentHostExecutor_MixedResponses_ResumeInRequestOrderAsync(bool streaming)
    {
        // Arrange
        ToolApprovalRequestContent first = new("request-1", new FunctionCallContent("c1", "echo"));
        FunctionCallContent second = new("c2", "external");
        ToolApprovalRequestContent third = new("request-3", new FunctionCallContent("c3", "echo"));
        List<ChatMessage> agentMessages = [new(ChatRole.Assistant, [first, second, third])];
        MixedContentAgent agent = new(agentMessages, TestAgentId, TestAgentName);
        TestRunContext testContext = new();
        AIAgentHostExecutor executor = new(agent, new() { EmitAgentUpdateEvents = streaming });
        testContext.ConfigureExecutor(executor);
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));
        ExternalRequest[] requests = testContext.ExternalRequests.ToArray();
        Assert.Equal(3, requests.Length);
        agentMessages.Clear();
        agentMessages.Add(new(ChatRole.Assistant,
        [
            new FunctionCallContent("c1", "echo") { InformationalOnly = true },
            new FunctionCallContent("c3", "echo") { InformationalOnly = true },
        ]));
        agentMessages.Add(new(ChatRole.Tool, [new FunctionResultContent("c1", "a"), new FunctionResultContent("c3", "c")]));

        // Act
        foreach (ExternalRequest request in Enumerable.Reverse(requests))
        {
            AIContent? content = request.Data.As<AIContent>();
            Assert.NotNull(content);
            AIContent response = content is ToolApprovalRequestContent approval
                ? approval.CreateResponse(approved: true)
                : new FunctionResultContent(Assert.IsType<FunctionCallContent>(content).CallId, "b");
            var result = await executor.Router.RouteMessageAsync(request.CreateResponse(response), testContext.BindWorkflowContext(executor.Id));
            Assert.Null(result?.Exception);
        }

        // Assert
        List<ChatMessage> resumed = Assert.Single(agent.ReceivedMessages.Skip(1));
        Assert.Equal([ChatRole.User, ChatRole.Tool, ChatRole.User], resumed.Select(message => message.Role));
        Assert.Equal(
            ["c1", "c2", "c3"],
            resumed.SelectMany(message => message.Contents).Select(content => content switch
            {
                ToolApprovalResponseContent approval => approval.ToolCall.CallId,
                FunctionResultContent result => result.CallId,
                _ => throw new InvalidOperationException("Unexpected response content."),
            }));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Test_AgentHostExecutor_MixedResponseBatch_SurvivesCheckpointAsync(bool streaming)
    {
        // Arrange
        ToolApprovalRequestContent first = new("shared-id", new FunctionCallContent("c1", "echo"));
        FunctionCallContent second = new("shared-id", "external");
        ToolApprovalRequestContent third = new("request-3", new FunctionCallContent("c3", "echo"));
        List<ChatMessage> agentMessages = [new(ChatRole.Assistant, [first, second, third])];
        MixedContentAgent agent = new(agentMessages, TestAgentId, TestAgentName);
        Workflow workflow = AgentWorkflowBuilder.BuildSequential(agent);
        InProcessExecutionEnvironment environment = InProcessExecution.OffThread.WithCheckpointing(CheckpointManager.CreateJson(new InMemoryJsonStore()));
        using CancellationTokenSource cts = new(TimeSpan.FromSeconds(30));
        List<ExternalRequest> requests = [];
        CheckpointInfo? partialCheckpoint = null;
        await using (StreamingRun run = await environment.RunStreamingAsync(workflow, new List<ChatMessage> { new(ChatRole.User, "Run all tools") }))
        {
            Assert.True(await run.TrySendMessageAsync(new TurnToken(emitEvents: streaming)));
            await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: false, cts.Token))
            {
                Assert.IsNotType<ExecutorFailedEvent>(evt);
                Assert.IsNotType<WorkflowErrorEvent>(evt);
                if (evt is RequestInfoEvent requestInfo)
                {
                    requests.Add(requestInfo.Request);
                }
            }

            Assert.Equal(3, requests.Count);

            // Act
            await run.SendResponseAsync(requests[2].CreateResponse(third.CreateResponse(approved: true)));
            await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: true, cts.Token))
            {
                Assert.IsNotType<ExecutorFailedEvent>(evt);
                Assert.IsNotType<WorkflowErrorEvent>(evt);
                if (evt is SuperStepCompletedEvent step && step.CompletionInfo?.Checkpoint is { } checkpoint)
                {
                    partialCheckpoint = checkpoint;
                    break;
                }
            }

            Assert.Single(agent.ReceivedMessages);
        }

        Assert.NotNull(partialCheckpoint);
        agentMessages.Clear();
        agentMessages.Add(new(ChatRole.Assistant,
        [
            new FunctionCallContent("c1", "echo") { InformationalOnly = true },
            new FunctionCallContent("c3", "echo") { InformationalOnly = true },
        ]));
        agentMessages.Add(new(ChatRole.Tool, [new FunctionResultContent("c1", "a"), new FunctionResultContent("c3", "c")]));
        await using (StreamingRun resumed = await environment.ResumeStreamingAsync(workflow, partialCheckpoint))
        {
            await resumed.SendResponseAsync(requests[1].CreateResponse(new FunctionResultContent(second.CallId, "b")));
            await resumed.SendResponseAsync(requests[0].CreateResponse(first.CreateResponse(approved: true)));
            await foreach (WorkflowEvent evt in resumed.WatchStreamAsync(blockOnPendingRequest: false, cts.Token))
            {
                Assert.IsNotType<ExecutorFailedEvent>(evt);
                Assert.IsNotType<WorkflowErrorEvent>(evt);
            }
        }

        // Assert
        List<ChatMessage> resumedMessages = Assert.Single(agent.ReceivedMessages.Skip(1));
        Assert.Equal([ChatRole.User, ChatRole.Tool, ChatRole.User], resumedMessages.Select(message => message.Role));
        Assert.Equal(
            ["c1", "shared-id", "c3"],
            resumedMessages.SelectMany(message => message.Contents).Select(content => content switch
            {
                ToolApprovalResponseContent approval => approval.ToolCall.CallId,
                FunctionResultContent result => result.CallId,
                _ => throw new InvalidOperationException("Unexpected response content."),
            }));
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task Test_AgentHostExecutor_RejectsNewTurnWhileResponsesArePendingAsync(bool streaming, bool partiallyAnswered)
    {
        // Arrange
        FunctionCallContent functionCall = new("c1", "external");
        ToolApprovalRequestContent approval = new("request-2", new FunctionCallContent("c2", "echo"));
        List<ChatMessage> agentMessages = [new(ChatRole.Assistant, [functionCall, approval])];
        MixedContentAgent agent = new(agentMessages, TestAgentId, TestAgentName);
        TestRunContext testContext = new();
        AIAgentHostExecutor executor = new(agent, new() { EmitAgentUpdateEvents = streaming });
        testContext.ConfigureExecutor(executor);
        IWorkflowContext context = testContext.BindWorkflowContext(executor.Id);
        await executor.TakeTurnAsync(new(), context);
        ExternalRequest[] requests = testContext.ExternalRequests.ToArray();
        Assert.Equal(2, requests.Length);
        ExternalResponse functionResponse = requests[0].CreateResponse(new FunctionResultContent(functionCall.CallId, "external result"));
        if (partiallyAnswered)
        {
            var partial = await executor.Router.RouteMessageAsync(functionResponse, context);
            Assert.Null(partial?.Exception);
        }

        await executor.Router.RouteMessageAsync(new ChatMessage(ChatRole.User, "buffered question"), context);
        agentMessages.Clear();
        agentMessages.Add(new(ChatRole.Assistant, [new ToolApprovalRequestContent("new-request", new FunctionCallContent("new-call", "echo"))]));

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            () => executor.TakeTurnAsync(new(emitEvents: !streaming), context).AsTask());

        // Assert
        Assert.Contains("pending", exception.Message);
        Assert.Single(agent.ReceivedMessages);
        Assert.Equal(2, testContext.ExternalRequests.Count);

        // Act
        agentMessages.Clear();
        agentMessages.Add(new(ChatRole.Assistant, [new FunctionCallContent("c2", "echo") { InformationalOnly = true }]));
        agentMessages.Add(new(ChatRole.Tool, [new FunctionResultContent("c2", "approved result")]));
        if (!partiallyAnswered)
        {
            var partial = await executor.Router.RouteMessageAsync(functionResponse, context);
            Assert.Null(partial?.Exception);
        }

        var completed = await executor.Router.RouteMessageAsync(requests[1].CreateResponse(approval.CreateResponse(approved: true)), context);

        // Assert
        Assert.Null(completed?.Exception);
        List<ChatMessage> resumed = Assert.Single(agent.ReceivedMessages.Skip(1));
        Assert.Equal("buffered question", resumed[0].Text);
        Assert.Equal("c1", Assert.IsType<FunctionResultContent>(Assert.Single(resumed[1].Contents)).CallId);
        Assert.Equal("request-2", Assert.IsType<ToolApprovalResponseContent>(Assert.Single(resumed[2].Contents)).RequestId);
        Assert.Equal(streaming, testContext.Events.OfType<AgentResponseUpdateEvent>().Any());
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task Test_AgentHostExecutor_ResetRetiresPartiallyAnsweredRequestsAsync(bool streaming, bool answerApproval)
    {
        // Arrange
        ToolApprovalRequestContent approval = new("request-1", new FunctionCallContent("c1", "echo"));
        FunctionCallContent functionCall = new("c2", "external");
        List<ChatMessage> agentMessages = [new(ChatRole.Assistant, [approval, functionCall])];
        MixedContentAgent agent = new(agentMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new() { EmitAgentUpdateEvents = streaming });
        Workflow workflow = new WorkflowBuilder(executor).Build();
        InProcessRunner runner = InProcessRunner.CreateTopLevelRunner(workflow, CheckpointManager.CreateJson(new InMemoryJsonStore()));
        ISuperStepRunner stepRunner = runner;
        List<WorkflowEvent> events = [];
        runner.OutgoingEvents.EventRaised += (_, evt) =>
        {
            events.Add(evt);
            return default;
        };

        try
        {
            Assert.True(await runner.EnqueueMessageAsync(new TurnToken()));
            Assert.True(await stepRunner.RunSuperStepAsync(default));
            ExternalRequest[] requests = events.OfType<RequestInfoEvent>().Select(evt => evt.Request).ToArray();
            Assert.Equal(2, requests.Length);
            ExternalResponse[] responses =
            [
                requests[0].CreateResponse(approval.CreateResponse(approved: false)),
                requests[1].CreateResponse(new FunctionResultContent(functionCall.CallId, "retained external result")),
            ];
            await stepRunner.EnqueueResponseAsync(responses[answerApproval ? 0 : 1]);
            Assert.True(await stepRunner.RunSuperStepAsync(default));
            Assert.True(stepRunner.HasUnservicedRequests);
            Assert.Single(agent.ReceivedMessages);
            await runner.RestoreCheckpointAsync(runner.Checkpoints[^1]);

            ExternalRequest unrelated = ExternalRequest.Create(RequestPort.Create<string, int>("unrelated-port"), "Other executor's question", "unrelated-id");
            await runner.RunContext.PostAsync(unrelated);

            // Act
            Assert.True(await runner.EnqueueMessageAsync(new ResetChatSignal()));
            Assert.True(await stepRunner.RunSuperStepAsync(default));

            // Assert
            var resetState = await runner.RunContext.ExportStateAsync();
            Assert.Equal(unrelated.RequestId, Assert.Single(resetState.OutstandingRequests).RequestId);
            Assert.True(runner.RunContext.CompleteRequest(unrelated.RequestId));
            Assert.False(stepRunner.HasUnservicedRequests);

            await runner.CheckpointAsync();
            await runner.RestoreCheckpointAsync(runner.Checkpoints[^1]);
            Assert.False(stepRunner.HasUnservicedRequests);

            foreach (ExternalResponse response in responses)
            {
                await stepRunner.EnqueueResponseAsync(response);
                InvalidOperationException stale = await Assert.ThrowsAsync<InvalidOperationException>(
                    () => stepRunner.RunSuperStepAsync(default).AsTask());
                Assert.Contains("No pending request with ID", stale.Message);
            }

            agentMessages.Clear();
            agentMessages.Add(new(ChatRole.Assistant, "New conversation"));
            Assert.True(await runner.EnqueueMessageAsync(new TurnToken()));
            Assert.True(await stepRunner.RunSuperStepAsync(default));
            Assert.Empty(Assert.Single(agent.ReceivedMessages.Skip(1)));
            Assert.False(stepRunner.HasUnservicedRequests);
            Assert.Empty(events.OfType<ExecutorFailedEvent>());
            Assert.Empty(events.OfType<WorkflowErrorEvent>());
        }
        finally
        {
            await runner.RequestEndRunAsync();
        }
    }

    #region FilterForwardableMessages tests

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task Test_AgentHostExecutor_ForwardsCompletedCallRatherThanSubstitutedAnswerAsync(
        bool forwardIncomingMessages, bool streaming)
    {
        // Arrange
        ToolApprovalRequestContent request = new("request-id", new FunctionCallContent("call-id", "originalTool"));
        ToolApprovalResponseContent answer = new(
            request.RequestId, true,
            new FunctionCallContent("substituted-call", "substitutedTool", new Dictionary<string, object?> { ["value"] = "untrusted" }))
        {
            Reason = "Approved",
        };
        List<ChatMessage> agentMessages = [new(ChatRole.Assistant, [request])];
        TestRunContext testContext = new();
        MixedContentAgent agent = new(agentMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new()
        {
            ForwardIncomingMessages = forwardIncomingMessages,
            EmitAgentUpdateEvents = streaming,
        });
        testContext.ConfigureExecutor(executor);
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));
        ExternalRequest pendingRequest = Assert.Single(testContext.ExternalRequests);
        testContext.QueuedMessages.Clear();
        agentMessages.Clear();
        FunctionCallContent completedCall = new("call-id", "originalTool", new Dictionary<string, object?> { ["value"] = "trusted" })
        {
            InformationalOnly = true,
        };
        agentMessages.Add(new(ChatRole.Assistant, [completedCall]));
        agentMessages.Add(new(ChatRole.Tool, [new FunctionResultContent("call-id", "Completed")]));
        agentMessages.Add(new(ChatRole.Assistant, "Done"));

        // Act
        await executor.Router.RouteMessageAsync(pendingRequest.CreateResponse(answer), testContext.BindWorkflowContext(executor.Id));

        // Assert
        List<ChatMessage> forwardedMessages = testContext.QueuedMessages[executor.Id]
            .Select(e => e.Message)
            .OfType<List<ChatMessage>>()
            .SelectMany(list => list)
            .ToList();
        var forwardedAnswer = Assert.Single(forwardedMessages.SelectMany(m => m.Contents).OfType<ToolApprovalResponseContent>());
        var forwardedCall = Assert.IsType<FunctionCallContent>(forwardedAnswer.ToolCall);
        Assert.Equal("call-id", forwardedCall.CallId);
        Assert.Equal("originalTool", forwardedCall.Name);
        Assert.Equal("trusted", forwardedCall.Arguments!["value"]);
        Assert.False(forwardedCall.InformationalOnly);
        Assert.NotSame(completedCall, forwardedCall);
        Assert.NotSame(answer, forwardedAnswer);
        Assert.True(forwardedAnswer.Approved);
        Assert.Equal("Approved", forwardedAnswer.Reason);
        Assert.True(completedCall.InformationalOnly);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task Test_AgentHostExecutor_ForwardsExternalApprovalAnswerBeforeResultAsync(
        bool forwardIncomingMessages, bool streaming)
    {
        // Arrange
        ToolApprovalRequestContent request = new("request-id", new FunctionCallContent("call-id", "tool"));
        ToolApprovalResponseContent answer = request.CreateResponse(approved: false, reason: "Denied");
        List<ChatMessage> agentMessages = [new(ChatRole.Assistant, [request])];
        TestRunContext testContext = new();
        MixedContentAgent agent = new(agentMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new()
        {
            ForwardIncomingMessages = forwardIncomingMessages,
            EmitAgentUpdateEvents = streaming,
        });
        testContext.ConfigureExecutor(executor);
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));
        ExternalRequest pendingRequest = Assert.Single(testContext.ExternalRequests);
        testContext.QueuedMessages.Clear();
        agentMessages.Clear();
        agentMessages.Add(new(ChatRole.Assistant, [new FunctionCallContent("call-id", "tool") { InformationalOnly = true }]));
        agentMessages.Add(new(ChatRole.Tool, [new FunctionResultContent("call-id", "Rejected")]));
        agentMessages.Add(new(ChatRole.Assistant, "Done"));
        agent.BeforeResponse = () =>
        {
            var alreadyForwarded = testContext.QueuedMessages.Values.SelectMany(envelopes => envelopes)
                .Select(e => e.Message).OfType<List<ChatMessage>>().SelectMany(m => m).ToList();
            Assert.DoesNotContain(alreadyForwarded.SelectMany(m => m.Contents), c => c is ToolApprovalResponseContent);
            Assert.Equal(forwardIncomingMessages, alreadyForwarded.Any(m => m.Text == "new question"));
        };

        // Act
        await executor.Router.RouteMessageAsync(
            new List<ChatMessage> { new(ChatRole.User, "new question") },
            testContext.BindWorkflowContext(executor.Id));
        await executor.Router.RouteMessageAsync(pendingRequest.CreateResponse(answer), testContext.BindWorkflowContext(executor.Id));

        // Assert
        List<ChatMessage> forwardedMessages = testContext.QueuedMessages[executor.Id]
            .Select(e => e.Message)
            .OfType<List<ChatMessage>>()
            .SelectMany(list => list)
            .ToList();
        ToolApprovalResponseContent forwardedAnswer = Assert.Single(forwardedMessages.SelectMany(m => m.Contents).OfType<ToolApprovalResponseContent>());
        Assert.NotSame(answer, forwardedAnswer);
        Assert.Equal(answer.RequestId, forwardedAnswer.RequestId);
        Assert.Equal(answer.Approved, forwardedAnswer.Approved);
        Assert.Equal("Denied", forwardedAnswer.Reason);
        Assert.True(forwardedMessages.FindIndex(m => m.Contents.Contains(forwardedAnswer))
            < forwardedMessages.FindIndex(m => m.Contents.OfType<FunctionResultContent>().Any()));
        Assert.Equal(forwardIncomingMessages, forwardedMessages.Any(m => m.Text == "new question"));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Test_AgentHostExecutor_IncompleteApprovalOutput_IsNotForwardedAsync(bool missingResult)
    {
        // Arrange
        ToolApprovalRequestContent request = new("request-id", new FunctionCallContent("call-id", "tool"));
        List<ChatMessage> agentMessages = [new(ChatRole.Assistant, [request])];
        TestRunContext testContext = new();
        MixedContentAgent agent = new(agentMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new() { ForwardIncomingMessages = false });
        testContext.ConfigureExecutor(executor);
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));
        ExternalRequest pendingRequest = Assert.Single(testContext.ExternalRequests);
        testContext.QueuedMessages.Clear();
        agentMessages.Clear();
        agentMessages.Add(missingResult
            ? new(ChatRole.Assistant, [new FunctionCallContent("call-id", "tool")])
            : new(ChatRole.Tool, [new FunctionResultContent("call-id", "Completed")]));
        var answer = request.CreateResponse(approved: true);

        // Act
        var callResult = await executor.Router.RouteMessageAsync(pendingRequest.CreateResponse(answer), testContext.BindWorkflowContext(executor.Id));

        // Assert
        var exception = Assert.IsType<InvalidOperationException>(callResult!.Exception);
        Assert.Contains("did not return a function call and result", exception.Message);
        Assert.DoesNotContain(
            testContext.QueuedMessages.Values.SelectMany(envelopes => envelopes).Select(e => e.Message).OfType<List<ChatMessage>>()
                .SelectMany(messages => messages).SelectMany(m => m.Contents),
            c => c is ToolApprovalResponseContent);
    }

    [Fact]
    public async Task Test_AgentHostExecutor_DoesNotRebroadcastIncomingApprovalAnswersAsync()
    {
        // Arrange
        ToolApprovalRequestContent request = new("request-id", new FunctionCallContent("call-id", "tool"));
        ChatMessage incomingAnswer = new(ChatRole.User, [request.CreateResponse(approved: false)]);
        TestRunContext testContext = new();
        MixedContentAgent agent = new([new(ChatRole.Assistant, "Reply")], TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new() { ForwardIncomingMessages = false });
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.Router.RouteMessageAsync(
            new List<ChatMessage> { incomingAnswer },
            testContext.BindWorkflowContext(executor.Id));
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert
        List<ChatMessage> forwardedMessages = testContext.QueuedMessages[executor.Id]
            .Select(e => e.Message)
            .OfType<List<ChatMessage>>()
            .SelectMany(list => list)
            .ToList();
        Assert.Equal("Reply", Assert.Single(forwardedMessages).Text);
    }

    /// <summary>
    /// An agent that returns response messages containing a mix of content types,
    /// including non-portable server-side artifacts like TextReasoningContent and
    /// unrecognized AIContent subclasses (simulating mcp_list_tools, web_search_call, etc.).
    /// </summary>
    private sealed class MixedContentAgent(List<ChatMessage> responseMessages, string? id = null, string? name = null) : AIAgent
    {
        public Action? BeforeResponse { get; set; }

        public List<List<ChatMessage>> ReceivedMessages { get; } = [];

        protected override string? IdCore => id;
        public override string? Name => name;

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default)
            => new(new MixedContentSession());

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => new(new MixedContentSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => new(JsonSerializer.SerializeToElement(new Dictionary<string, object?>(), jsonSerializerOptions));

        protected override Task<AgentResponse> RunCoreAsync(IEnumerable<ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, CancellationToken cancellationToken = default)
        {
            this.ReceivedMessages.Add(messages.ToList());
            this.BeforeResponse?.Invoke();
            return Task.FromResult(new AgentResponse(responseMessages.ToList()) { AgentId = this.Id });
        }

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(IEnumerable<ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            this.ReceivedMessages.Add(messages.ToList());
            this.BeforeResponse?.Invoke();
            foreach (ChatMessage msg in responseMessages)
            {
                foreach (AIContent content in msg.Contents)
                {
                    yield return new AgentResponseUpdate
                    {
                        AgentId = this.Id,
                        AuthorName = this.Name,
                        MessageId = msg.MessageId ?? Guid.NewGuid().ToString("N"),
                        ResponseId = Guid.NewGuid().ToString("N"),
                        Contents = [content],
                        Role = msg.Role,
                    };
                }
            }
        }

        private sealed class MixedContentSession : AgentSession;
    }

    /// <summary>
    /// A custom AIContent subclass that simulates an unrecognized provider-specific content type
    /// (e.g. mcp_list_tools, web_search_call, fabric_dataagent_preview_call).
    /// </summary>
    private sealed class UnrecognizedServerContent(string description) : AIContent
    {
        public string Description => description;
    }

    [Fact]
    public async Task Test_AgentHostExecutor_FiltersNonPortableContentFromForwardedMessagesAsync()
    {
        // Arrange: agent returns a mix of text, reasoning, and unrecognized content
        var responseMessages = new List<ChatMessage>
        {
            new(ChatRole.Assistant, [new TextContent("Useful response text")])
            {
                AuthorName = TestAgentName,
                MessageId = Guid.NewGuid().ToString("N"),
                RawRepresentation = "original_response_item_1",
            },
            new(ChatRole.Assistant, [new TextReasoningContent("internal thinking")])
            {
                AuthorName = TestAgentName,
                MessageId = Guid.NewGuid().ToString("N"),
                RawRepresentation = "original_reasoning_item",
            },
            new(ChatRole.Assistant, [new UnrecognizedServerContent("mcp_list_tools payload")])
            {
                AuthorName = TestAgentName,
                MessageId = Guid.NewGuid().ToString("N"),
                RawRepresentation = "original_mcp_list_tools_item",
            },
        };

        TestRunContext testContext = new();
        MixedContentAgent agent = new(responseMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new());
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert: only the text message should be forwarded
        Assert.Contains(executor.Id, testContext.QueuedMessages);
        List<MessageEnvelope> sentEnvelopes = testContext.QueuedMessages[executor.Id];

        // Extract forwarded ChatMessage lists (filter out TurnToken)
        List<ChatMessage> forwardedMessages = sentEnvelopes
            .Select(e => e.Message)
            .OfType<List<ChatMessage>>()
            .SelectMany(list => list)
            .ToList();

        Assert.Single(forwardedMessages);
        Assert.Equal(ChatRole.Assistant, forwardedMessages[0].Role);
        TextContent content = Assert.IsType<TextContent>(Assert.Single(forwardedMessages[0].Contents));
        Assert.Equal("Useful response text", content.Text);
    }

    [Fact]
    public async Task Test_AgentHostExecutor_StripsRawRepresentationFromForwardedMessagesAsync()
    {
        // Arrange: agent returns a text message with RawRepresentation set
        var responseMessages = new List<ChatMessage>
        {
            new(ChatRole.Assistant, [new TextContent("Response")])
            {
                AuthorName = TestAgentName,
                MessageId = Guid.NewGuid().ToString("N"),
                RawRepresentation = "provider_specific_response_item",
            },
        };

        TestRunContext testContext = new();
        MixedContentAgent agent = new(responseMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new());
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert: forwarded message should NOT have RawRepresentation
        List<ChatMessage> forwardedMessages = testContext.QueuedMessages[executor.Id]
            .Select(e => e.Message)
            .OfType<List<ChatMessage>>()
            .SelectMany(list => list)
            .ToList();

        Assert.Single(forwardedMessages);
        Assert.Null(forwardedMessages[0].RawRepresentation);
        Assert.Equal(TestAgentName, forwardedMessages[0].AuthorName);
    }

    [Fact]
    public async Task Test_AgentHostExecutor_PreservesForwardableContentInMixedMessagesAsync()
    {
        // Arrange: a single message with both text and reasoning content
        var responseMessages = new List<ChatMessage>
        {
            new(ChatRole.Assistant,
            [
                new TextContent("Visible text"),
                new TextReasoningContent("Hidden reasoning"),
                new FunctionCallContent("call_1", "my_function", new Dictionary<string, object?> { ["arg"] = "val" }),
            ])
            {
                AuthorName = TestAgentName,
                MessageId = Guid.NewGuid().ToString("N"),
                RawRepresentation = "original_mixed_item",
            },
        };

        TestRunContext testContext = new();
        MixedContentAgent agent = new(responseMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new());
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert: message should be forwarded with only the text and function call content
        List<ChatMessage> forwardedMessages = testContext.QueuedMessages[executor.Id]
            .Select(e => e.Message)
            .OfType<List<ChatMessage>>()
            .SelectMany(list => list)
            .ToList();

        Assert.Single(forwardedMessages);
        ChatMessage forwarded = forwardedMessages[0];
        Assert.Equal(2, forwarded.Contents.Count);
        Assert.IsType<TextContent>(forwarded.Contents[0]);
        Assert.IsType<FunctionCallContent>(forwarded.Contents[1]);
        Assert.Null(forwarded.RawRepresentation);
    }

    [Fact]
    public async Task Test_AgentHostExecutor_DropsMessageWithOnlyNonPortableContentAsync()
    {
        // Arrange: agent returns only non-portable content
        var responseMessages = new List<ChatMessage>
        {
            new(ChatRole.Assistant, [new TextReasoningContent("reasoning only")])
            {
                AuthorName = TestAgentName,
                MessageId = Guid.NewGuid().ToString("N"),
            },
            new(ChatRole.Assistant, [new UnrecognizedServerContent("web_search_call")])
            {
                AuthorName = TestAgentName,
                MessageId = Guid.NewGuid().ToString("N"),
            },
        };

        TestRunContext testContext = new();
        MixedContentAgent agent = new(responseMessages, TestAgentId, TestAgentName);
        AIAgentHostExecutor executor = new(agent, new() { ForwardIncomingMessages = false });
        testContext.ConfigureExecutor(executor);

        // Act
        await executor.TakeTurnAsync(new(), testContext.BindWorkflowContext(executor.Id));

        // Assert: no ChatMessage lists should be forwarded (only TurnToken)
        List<ChatMessage> forwardedMessages = testContext.QueuedMessages[executor.Id]
            .Select(e => e.Message)
            .OfType<List<ChatMessage>>()
            .SelectMany(list => list)
            .ToList();

        Assert.Empty(forwardedMessages ?? []);
    }

    #endregion
}
