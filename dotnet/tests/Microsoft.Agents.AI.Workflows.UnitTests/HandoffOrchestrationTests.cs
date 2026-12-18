// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.InProc;
using Microsoft.Agents.AI.Workflows.Specialized;
using Microsoft.Agents.AI.Workflows.Specialized.Magentic;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public class HandoffOrchestrationTests
{
    [Fact]
    public void BuildHandoffs_InvalidArguments_Throws()
    {
        Assert.Throws<ArgumentNullException>("initialAgent", () => AgentWorkflowBuilder.CreateHandoffBuilderWith(null!));

        var agent = new DoubleEchoAgent("agent");
        var handoffs = AgentWorkflowBuilder.CreateHandoffBuilderWith(agent);
        Assert.NotNull(handoffs);

        Assert.Throws<ArgumentNullException>("from", () => handoffs.WithHandoff(null!, new DoubleEchoAgent("a2")));
        Assert.Throws<ArgumentNullException>("to", () => handoffs.WithHandoff(new DoubleEchoAgent("a2"), null!));

        Assert.Throws<ArgumentNullException>("from", () => handoffs.WithHandoffs(null!, new DoubleEchoAgent("a2")));
        Assert.Throws<ArgumentNullException>("from", () => handoffs.WithHandoffs([null!], new DoubleEchoAgent("a2")));
        Assert.Throws<ArgumentNullException>("to", () => handoffs.WithHandoffs(new DoubleEchoAgent("a2"), null!));
        Assert.Throws<ArgumentNullException>("to", () => handoffs.WithHandoffs(new DoubleEchoAgent("a2"), [null!]));
        Assert.Throws<ArgumentNullException>("agents", () => handoffs.AddParticipants([null!]));

        var noDescriptionAgent = new ChatClientAgent(new MockChatClient(delegate { return new(); }));
        Assert.Throws<ArgumentException>("to", () => handoffs.WithHandoff(agent, noDescriptionAgent));

        var emptyDescriptionAgent = new MockChatClient(delegate { return new(); }).AsAIAgent(description: "");
        Assert.Throws<ArgumentException>("to", () => handoffs.WithHandoff(agent, emptyDescriptionAgent));

        var emptyNameAgent = new MockChatClient(delegate { return new(); }).AsAIAgent(name: "");
        Assert.Throws<ArgumentException>("to", () => handoffs.WithHandoff(agent, emptyNameAgent));
    }

    private sealed class NullLogger : ILogger
    {
        public IDisposable? BeginScope<TState>(TState state) where TState : notnull
        {
            return null;
        }

        public bool IsEnabled(LogLevel logLevel)
        {
            return false;
        }

        public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception, Func<TState, Exception?, string> formatter)
        {
        }
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, true)]
    public async Task Handoffs_UseDelegatedInstructionsAndHonorResponseEventOptionsAsync(bool explicitHandoff, bool emitUpdates)
    {
        // Arrange
        const string TargetInstructions = "Answer questions about shipping";
        const string HandoffInstructions = "Use a handoff tool when appropriate.";
        var coordinator = new ChatClientAgent(new MockChatClient((_, options) =>
        {
            Assert.Equal(HandoffInstructions, options?.Instructions);
            Assert.Equal(TargetInstructions, Assert.Single(options?.Tools ?? []).Description);
            return new(new ChatMessage(ChatRole.Assistant, "Coordinator response"));
        }), name: "coordinator");
        ChatClientAgent instructionsOnlyAgent = new MockChatClient((_, _) => new()).AsAIAgent(instructions: TargetInstructions);
        LoggingAgent delegatingAgent = new(instructionsOnlyAgent, new NullLogger());
        HandoffWorkflowBuilder builder = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoffInstructions(HandoffInstructions)
            .EmitAgentResponseEvents()
            .EmitAgentResponseUpdateEvents(emitUpdates);
        Workflow workflow = (explicitHandoff
            ? builder.WithHandoffs(coordinator, [delegatingAgent])
            : builder.AddParticipants(delegatingAgent)).Build();

        // Act
        await using StreamingRun run = await InProcessExecution.OpenStreamingAsync(workflow);
        await run.TrySendMessageAsync(new List<ChatMessage> { new(ChatRole.User, "Hello") });
        await run.TrySendMessageAsync(new TurnToken());
        List<WorkflowEvent> events = await run.WatchStreamAsync(blockOnPendingRequest: false).ToListAsync();

        // Assert
        Assert.Empty(events.OfType<WorkflowErrorEvent>());
        Assert.Equal(emitUpdates, events.OfType<AgentResponseUpdateEvent>().Any());
        AgentResponseEvent response = Assert.Single(events.OfType<AgentResponseEvent>());
        Assert.Equal("Coordinator response", response.As<AgentResponse>()?.Text);
        Assert.Contains(events.OfType<WorkflowOutputEvent>(), output => output.As<List<ChatMessage>>() is { Count: > 0 });
    }

    [Fact]
    public void BuildHandoffs_WithNameAndDescription_SetsWorkflowMetadata()
    {
        const string WorkflowName = "handoff-workflow";
        const string WorkflowDescription = "A handoff workflow";

        DoubleEchoAgent agent = new("agent");

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(agent)
            .WithName(WorkflowName)
            .WithDescription(WorkflowDescription)
            .Build();

        Assert.Equal(WorkflowName, workflow.Name);
        Assert.Equal(WorkflowDescription, workflow.Description);
    }

    [Fact]
    public async Task Handoffs_NoTransfers_ResponseServedByOriginalAgentAsync()
    {
        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            ChatMessage message = Assert.Single(messages);
            Assert.Equal("abc", Assert.IsType<TextContent>(Assert.Single(message.Contents)).Text);

            return new(new ChatMessage(ChatRole.Assistant, "Hello from agent1"));
        }));

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, new ChatClientAgent(new MockChatClient(delegate
            {
                Assert.Fail("Should never be invoked.");
                return new();
            }), description: "nop"))
            .Build();

        (string updateText, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "abc")]);

        Assert.Equal("Hello from agent1", updateText);
        Assert.NotNull(result);

        Assert.Equal(2, result.Count);

        Assert.Equal(ChatRole.User, result[0].Role);
        Assert.Equal("abc", result[0].Text);

        Assert.Equal(ChatRole.Assistant, result[1].Role);
        Assert.Equal("Hello from agent1", result[1].Text);
    }

    [Fact]
    public async Task Handoffs_OneTransfer_ResponseServedBySecondAgentAsync()
    {
        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            ChatMessage message = Assert.Single(messages);
            Assert.Equal("abc", Assert.IsType<TextContent>(Assert.Single(message.Contents)).Text);

            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "initialAgent");

        var nextAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "Hello from agent2"))),
            name: "nextAgent",
            description: "The second agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, nextAgent)
            .Build();

        (string updateText, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "abc")]);

        Assert.Equal("Hello from agent2", updateText);
        Assert.NotNull(result);

        Assert.Equal(4, result.Count);

        Assert.Equal(ChatRole.User, result[0].Role);
        Assert.Equal("abc", result[0].Text);

        Assert.Equal(ChatRole.Assistant, result[1].Role);
        Assert.Equal("", result[1].Text);
        Assert.Contains("initialAgent", result[1].AuthorName);

        Assert.Equal(ChatRole.Tool, result[2].Role);
        Assert.Contains("initialAgent", result[2].AuthorName);

        Assert.Equal(ChatRole.Assistant, result[3].Role);
        Assert.Equal("Hello from agent2", result[3].Text);
        Assert.Contains("nextAgent", result[3].AuthorName);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Handoffs_OneTransfer_HandoffTargetDoesNotReceiveHandoffFunctionMessagesAsync(bool includeReasoning)
    {
        // Regression test for https://github.com/microsoft/agent-framework/issues/3161
        // When a handoff occurs, the target agent should receive the original user message
        // but should NOT receive the handoff function call or tool result messages from the
        // source agent, as these confuse the target LLM into ignoring the user's question.
        // Issue #7384 also covers reasoning summaries accompanying the handoff call.

        // Arrange
        List<ChatMessage>? capturedNextAgentMessages = null;

        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            ChatMessage handoffMessage = new(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]);
            if (includeReasoning)
            {
                handoffMessage.Contents.Insert(0, new TextReasoningContent("The next agent can answer this question."));
            }

            return new(handoffMessage);
        }), name: "initialAgent");

        var nextAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            capturedNextAgentMessages = messages.ToList();
            return new(new ChatMessage(ChatRole.Assistant, "The derivative of x^2 is 2x."));
        }),
            name: "nextAgent",
            description: "The second agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, nextAgent)
            .Build();

        // Act
        (string updateText, _, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "What is the derivative of x^2?")]);

        // Assert
        Assert.Equal("The derivative of x^2 is 2x.", updateText);
        Assert.NotNull(capturedNextAgentMessages);

        // The target agent should see only the original user message.
        ChatMessage targetMessage = Assert.Single(capturedNextAgentMessages);
        Assert.Equal(ChatRole.User, targetMessage.Role);
        Assert.Equal("What is the derivative of x^2?", Assert.IsType<TextContent>(Assert.Single(targetMessage.Contents)).Text);

        // The target agent should NOT see the handoff function call or tool result from the source agent
        Assert.DoesNotContain(capturedNextAgentMessages, m => m.Contents.Any(c => c is FunctionCallContent fcc && fcc.Name.StartsWith("handoff_to_", StringComparison.Ordinal)));
        Assert.DoesNotContain(capturedNextAgentMessages, m => m.Role == ChatRole.Tool && m.Contents.Any(c => c is FunctionResultContent frc && frc.Result?.ToString() == "Transferred."));
    }

    [Fact]
    public async Task Handoffs_ReassignedMessagesDoNotMutateSharedConversationAsync()
    {
        var firstAgent = new ChatClientAgent(new MockChatClient((_, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            return new ChatResponse([
                new ChatMessage(ChatRole.Assistant, "Context from first agent"),
                new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]),
            ]);
        }), name: "firstAgent");
        CapturingAgent secondAgent = new("secondAgent", "The second agent", "Context from first agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(firstAgent)
            .WithHandoff(firstAgent, secondAgent)
            .Build();

        (_, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "start")]);

        Assert.NotNull(result);
        Assert.Equal(ChatRole.User, secondAgent.RoleSeenDuringRun);

        ChatMessage sharedMessage = Assert.Single(result, m => m.Text == "Context from first agent");
        Assert.Equal(ChatRole.Assistant, sharedMessage.Role);
        Assert.NotSame(sharedMessage, secondAgent.MessageSeenDuringRun);
    }

    [Fact]
    public async Task Handoffs_TwoTransfers_HandoffTargetsDoNotReceiveHandoffFunctionMessagesAsync()
    {
        // Regression test for https://github.com/microsoft/agent-framework/issues/3161
        // With two hops (initial -> second -> third), each target agent should receive the
        // original user message and text responses from prior agents (as User role), but
        // NOT any handoff function call or tool result messages.

        List<ChatMessage>? capturedSecondAgentMessages = null;
        List<ChatMessage>? capturedThirdAgentMessages = null;

        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            // Return both a text message and a handoff function call
            return new(new ChatMessage(ChatRole.Assistant, [new TextContent("Routing to second agent"), new FunctionCallContent("call1", transferFuncName)]));
        }), name: "initialAgent");

        var secondAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            capturedSecondAgentMessages = messages.ToList();

            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            // Return both a text message and a handoff function call
            return new(new ChatMessage(ChatRole.Assistant, [new TextContent("Routing to third agent"), new FunctionCallContent("call2", transferFuncName)]));
        }), name: "secondAgent", description: "The second agent");

        var thirdAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            capturedThirdAgentMessages = messages.ToList();
            return new(new ChatMessage(ChatRole.Assistant, "Hello from agent3"));
        }),
            name: "thirdAgent",
            description: "The third / final agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, secondAgent)
            .WithHandoff(secondAgent, thirdAgent)
            .Build();

        (string updateText, _, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "abc")]);

        Assert.Contains("Hello from agent3", updateText);

        // Second agent should see the original user message and initialAgent's text as context
        Assert.NotNull(capturedSecondAgentMessages);
        Assert.Contains(capturedSecondAgentMessages, m => m.Text == "abc");
        Assert.Contains(capturedSecondAgentMessages, m => m.Text!.Contains("Routing to second agent"));
        Assert.DoesNotContain(capturedSecondAgentMessages, m => m.Contents.Any(c => c is FunctionCallContent fcc && fcc.Name.StartsWith("handoff_to_", StringComparison.Ordinal)));
        Assert.DoesNotContain(capturedSecondAgentMessages, m => m.Role == ChatRole.Tool && m.Contents.Any(c => c is FunctionResultContent));

        // Third agent should see the original user message and both prior agents' text as context
        Assert.NotNull(capturedThirdAgentMessages);
        Assert.Contains(capturedThirdAgentMessages, m => m.Text == "abc");
        Assert.Contains(capturedThirdAgentMessages, m => m.Text!.Contains("Routing to second agent"));
        Assert.Contains(capturedThirdAgentMessages, m => m.Text!.Contains("Routing to third agent"));
        Assert.DoesNotContain(capturedThirdAgentMessages, m => m.Contents.Any(c => c is FunctionCallContent fcc && fcc.Name.StartsWith("handoff_to_", StringComparison.Ordinal)));
        Assert.DoesNotContain(capturedThirdAgentMessages, m => m.Role == ChatRole.Tool && m.Contents.Any(c => c is FunctionResultContent));
    }

    [Fact]
    public async Task Handoffs_MultipleTransfers_AsAgentPreservesCallResultOrderAsync()
    {
        // Arrange
        string[] expected = ["call:call1", "result:call1", "call:call2", "result:call2", "text:Hello from agent3"];

        AIAgent nonStreamingAgent = CreateThreeAgentHandoffWorkflow().AsAIAgent(name: "HandoffWorkflow");
        AgentSession nonStreamingSession = await nonStreamingAgent.CreateSessionAsync();

        AIAgent streamingAgent = CreateThreeAgentHandoffWorkflow().AsAIAgent(name: "StreamingHandoffWorkflow");
        AgentSession streamingSession = await streamingAgent.CreateSessionAsync();

        // Act
        AgentResponse nonStreamingResponse = await nonStreamingAgent.RunAsync("abc", nonStreamingSession);

        List<AgentResponseUpdate> streamingUpdates = [];
        await foreach (AgentResponseUpdate update in streamingAgent.RunStreamingAsync("abc", streamingSession))
        {
            if (update.Contents.Count > 0)
            {
                streamingUpdates.Add(update);
            }
        }
        AgentResponse streamingResponse = streamingUpdates.ToAgentResponse();

        // Assert
        Assert.Equal(expected, GetMessageSequence(nonStreamingResponse.Messages));
        Assert.Equal(expected, GetMessageSequence(streamingResponse.Messages));

        WorkflowSession nonStreamingWorkflowSession = Assert.IsType<WorkflowSession>(nonStreamingSession);
        WorkflowSession streamingWorkflowSession = Assert.IsType<WorkflowSession>(streamingSession);

        Assert.Equal(expected, GetMessageSequence(nonStreamingWorkflowSession.ChatHistoryProvider.GetAllMessages(nonStreamingWorkflowSession).Skip(1)));
        Assert.Equal(expected, GetMessageSequence(streamingWorkflowSession.ChatHistoryProvider.GetAllMessages(streamingWorkflowSession).Skip(1)));
    }

    [Fact]
    public async Task Handoffs_ReturnToInitialAgent_AsAgentKeepsInvocationsSeparateAsync()
    {
        // Arrange
        int initialAgentInvocationCount = 0;

        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            initialAgentInvocationCount++;
            if (initialAgentInvocationCount == 1)
            {
                string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
                Assert.NotNull(transferFuncName);
                return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]) { MessageId = "message-initial-1" })
                {
                    ResponseId = "response-initial-1",
                };
            }

            return new(new ChatMessage(ChatRole.Assistant, "Final response") { MessageId = "message-initial-2" })
            {
                ResponseId = "response-initial-2",
            };
        }), name: "initialAgent");

        var secondAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call2", transferFuncName)]) { MessageId = "message-second" })
            {
                ResponseId = "response-second",
            };
        }), name: "secondAgent", description: "The second agent");

        Workflow workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, secondAgent)
            .WithHandoff(secondAgent, initialAgent)
            .Build();
        AIAgent hostAgent = workflow.AsAIAgent(name: "PingPongHandoffWorkflow");

        // Act
        AgentResponse response = await hostAgent.RunAsync("abc");

        // Assert
        Assert.Equal(2, initialAgentInvocationCount);
        Assert.Equal(
            [
                "call:call1",
                "result:call1",
                "call:call2",
                "result:call2",
                "text:Final response",
            ],
            GetMessageSequence(response.Messages));
    }

    [Theory]
    [InlineData(false, false, false)]
    [InlineData(false, false, true)]
    [InlineData(false, true, false)]
    [InlineData(false, true, true)]
    [InlineData(true, false, false)]
    [InlineData(true, false, true)]
    [InlineData(true, true, false)]
    [InlineData(true, true, true)]
    public async Task Handoffs_ReturnToInitialAgent_ContinuesWithoutRepeatingCompletedActionAsync(bool serviceManagedHistory, bool includeReasoning, bool streaming)
    {
        // Arrange
        const string UserRequest = "Place my order and check its shipping status with the specialist.";
        const string Answer = "Your order has shipped.";
        ChatMessage userMessage = new(ChatRole.User, UserRequest) { MessageId = "original-user-request" };
        List<List<ChatMessage>> initialAgentRequests = [];
        List<string?> conversationIds = [];
        int placeOrderInvocationCount = 0;
        AIFunction placeOrder = AIFunctionFactory.Create(() =>
        {
            placeOrderInvocationCount++;
            return "Order placed.";
        }, name: "place_order");
        int toolInvocationCount = 0;
        AIFunction orderStatus = AIFunctionFactory.Create(() =>
        {
            toolInvocationCount++;
            return "shipped";
        }, name: "get_order_status");

        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            List<ChatMessage> request = messages.ToList();
            initialAgentRequests.Add(request);
            conversationIds.Add(options?.ConversationId);
            ChatMessage responseMessage;
            if (initialAgentRequests.Count == 1)
            {
                responseMessage = new(ChatRole.Assistant, [new FunctionCallContent("place-order", placeOrder.Name)]);
            }
            else if (initialAgentRequests.Count == 2)
            {
                Assert.Equal("place-order", Assert.IsType<FunctionResultContent>(Assert.Single(request.Last().Contents)).CallId);
                string? handoffName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
                Assert.NotNull(handoffName);
                responseMessage = new(ChatRole.Assistant, [new FunctionCallContent("initial-handoff", handoffName)]);
                if (includeReasoning)
                {
                    responseMessage.Contents.Insert(0, new TextReasoningContent("The specialist should handle this request."));
                }
            }
            else if (initialAgentRequests.Count == 3)
            {
                // A repeated command repeats the side effect; a continuation resumes the existing request.
                responseMessage = request.Last().Role == ChatRole.User && string.Equals(request.Last().Text, UserRequest, StringComparison.Ordinal)
                    ? new(ChatRole.Assistant, [new FunctionCallContent("repeated-place-order", placeOrder.Name)])
                    : request.Last().Role == ChatRole.User && request.Last().Text.IndexOf("initial-handoff", StringComparison.Ordinal) >= 0
                        ? new(ChatRole.Assistant, [new FunctionCallContent("ordinary-tool-call", orderStatus.Name)])
                        : new(ChatRole.Assistant, string.Empty);
            }
            else
            {
                Assert.Equal(ChatRole.Tool, request.Last().Role);
                responseMessage = new(ChatRole.Assistant, Answer);
            }

            responseMessage.MessageId = $"initial-message-{initialAgentRequests.Count}";
            return new(responseMessage)
            {
                ResponseId = $"initial-response-{initialAgentRequests.Count}",
                ConversationId = serviceManagedHistory ? "initial-conversation" : null,
            };
        }), name: "initialAgent", tools: [placeOrder, orderStatus]);

        var specialist = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? handoffName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(handoffName);
            ChatMessage responseMessage = new(ChatRole.Assistant, [new FunctionCallContent("specialist-handoff", handoffName)]);
            if (includeReasoning)
            {
                responseMessage.Contents.Insert(0, new TextReasoningContent("The initial agent should handle this request."));
            }

            return new(responseMessage)
            {
                ResponseId = "specialist-response",
                ConversationId = serviceManagedHistory ? "specialist-conversation" : null,
            };
        }), name: "specialist", description: "The specialist agent");

        Workflow workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, specialist)
            .WithHandoff(specialist, initialAgent)
            .Build();
        AIAgent hostAgent = workflow.AsAIAgent(name: "BounceBackWorkflow");
        AgentSession session = await hostAgent.CreateSessionAsync();

        // Act
        AgentResponse response;
        if (streaming)
        {
            List<AgentResponseUpdate> updates = [];
            await foreach (AgentResponseUpdate update in hostAgent.RunStreamingAsync([userMessage], session))
            {
                updates.Add(update);
            }
            response = updates.ToAgentResponse();
        }
        else
        {
            response = await hostAgent.RunAsync([userMessage], session);
        }

        // Assert
        Assert.Equal(Answer, response.Text);
        Assert.Equal(4, initialAgentRequests.Count);
        Assert.Equal(1, placeOrderInvocationCount);
        Assert.Equal(1, toolInvocationCount);
        Assert.Equal("ordinary-tool-call", Assert.IsType<FunctionResultContent>(Assert.Single(initialAgentRequests[3].Last().Contents)).CallId);
        List<ChatMessage> returningRequest = initialAgentRequests[2];
        ChatMessage continuation = returningRequest.Last();
        Assert.Equal(ChatRole.User, continuation.Role);
        Assert.Contains("initial-handoff", continuation.Text, StringComparison.Ordinal);
        Assert.DoesNotContain(UserRequest, continuation.Text, StringComparison.Ordinal);
        Assert.Contains("Do not repeat", continuation.Text, StringComparison.Ordinal);
        Assert.Null(continuation.RawRepresentation);
        Assert.Equal(serviceManagedHistory ? 0 : 1, returningRequest.Count(message => string.Equals(message.Text, UserRequest, StringComparison.Ordinal)));
        Assert.Contains(returningRequest, message => message.Contents.OfType<FunctionResultContent>().Any(result => string.Equals(result.CallId, "initial-handoff", StringComparison.Ordinal)));
        Assert.Equal(serviceManagedHistory ? "initial-conversation" : null, conversationIds[2]);
        if (serviceManagedHistory)
        {
            Assert.Equal(2, returningRequest.Count);
            Assert.Equal(ChatRole.Tool, returningRequest[0].Role);
        }
        else
        {
            Assert.Contains(returningRequest, message => message.Contents.OfType<FunctionCallContent>().Any(call => string.Equals(call.CallId, "initial-handoff", StringComparison.Ordinal)));
        }

        WorkflowSession workflowSession = Assert.IsType<WorkflowSession>(session);
        ChatMessage sharedUserMessage = Assert.Single(workflowSession.ChatHistoryProvider.GetAllMessages(workflowSession), message => message.Role == ChatRole.User);
        Assert.Equal("original-user-request", sharedUserMessage.MessageId);
        Assert.Equal(UserRequest, sharedUserMessage.Text);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task Handoffs_ReturnAfterCheckpoint_ContinuesOnlyWithoutNewUserInputAsync(bool serviceManagedHistory, bool newUserInput)
    {
        // Arrange
        const string OriginalRequest = "What is the status of my order?";
        const string NewRequest = "When will it arrive?";
        List<List<ChatMessage>> initialAgentRequests = [];
        int specialistInvocationCount = 0;
        AIFunctionDeclaration externalTool = AIFunctionFactory.CreateDeclaration(
            "check_order", "Check the order", AIFunctionFactory.Create(() => "shipped").JsonSchema);
        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();
        const ExecutionEnvironment Environment = ExecutionEnvironment.InProcess_Lockstep;

        // Act
        WorkflowRunResult firstRun = await RunWorkflowCheckpointedAsync(
            CreateWorkflow(),
            [new ChatMessage(ChatRole.User, OriginalRequest) { MessageId = "original-request" }],
            Environment,
            checkpointManager);
        Assert.NotNull(firstRun.LastCheckpoint);
        WorkflowRunResult resumedRun;
        if (newUserInput)
        {
            resumedRun = await RunWorkflowCheckpointedAsync(
                CreateWorkflow(),
                [new ChatMessage(ChatRole.User, NewRequest) { MessageId = "new-request" }],
                Environment,
                checkpointManager,
                firstRun.LastCheckpoint);
        }
        else
        {
            ExternalRequest request = Assert.Single(firstRun.PendingRequests).Request;
            FunctionCallContent? call = request.Data.As<FunctionCallContent>();
            Assert.NotNull(call);
            ExternalResponse response = request.CreateResponse(new FunctionResultContent(call.CallId, "Return to the initial agent."));
            resumedRun = await RunWorkflowCheckpointedAsync(
                CreateWorkflow(), response, Environment, checkpointManager, firstRun.LastCheckpoint);
        }

        // Assert
        Assert.Equal("Request answered.", resumedRun.UpdateText);
        Assert.Equal(2, initialAgentRequests.Count);
        Assert.Equal(2, specialistInvocationCount);
        List<ChatMessage> returningRequest = initialAgentRequests[1];
        ChatMessage lastMessage = returningRequest.Last();
        Assert.Equal(ChatRole.User, lastMessage.Role);
        if (newUserInput)
        {
            Assert.Equal(NewRequest, lastMessage.Text);
            Assert.Equal("new-request", lastMessage.MessageId);
        }
        else
        {
            Assert.Contains("initial-handoff", lastMessage.Text, StringComparison.Ordinal);
            Assert.DoesNotContain(OriginalRequest, lastMessage.Text, StringComparison.Ordinal);
            Assert.Contains("Do not repeat", lastMessage.Text, StringComparison.Ordinal);
        }
        Assert.Equal(serviceManagedHistory ? 0 : 1, returningRequest.Count(message => message.Role == ChatRole.User && string.Equals(message.Text, OriginalRequest, StringComparison.Ordinal)));
        Assert.Contains(returningRequest, message => message.Contents.OfType<FunctionResultContent>().Any(result => string.Equals(result.CallId, "initial-handoff", StringComparison.Ordinal)));
        Assert.NotNull(resumedRun.Result);
        Assert.Equal(newUserInput ? 2 : 1, resumedRun.Result.Count(message => message.Role == ChatRole.User));

        Workflow CreateWorkflow()
        {
            var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
            {
                List<ChatMessage> request = messages.ToList();
                initialAgentRequests.Add(request);
                ChatMessage responseMessage;
                if (initialAgentRequests.Count == 1)
                {
                    string? handoffName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
                    Assert.NotNull(handoffName);
                    responseMessage = new(ChatRole.Assistant,
                        [new TextReasoningContent("The specialist should handle this."), new FunctionCallContent("initial-handoff", handoffName)]);
                }
                else
                {
                    Assert.Equal(serviceManagedHistory ? "initial-conversation" : null, options?.ConversationId);
                    bool isExpectedInput = newUserInput
                        ? string.Equals(request.Last().Text, NewRequest, StringComparison.Ordinal)
                        : request.Last().Text.IndexOf("initial-handoff", StringComparison.Ordinal) >= 0 && !string.Equals(request.Last().Text, OriginalRequest, StringComparison.Ordinal);
                    responseMessage = new(ChatRole.Assistant, request.Last().Role == ChatRole.User && isExpectedInput ? "Request answered." : string.Empty);
                }

                return new(responseMessage) { ConversationId = serviceManagedHistory ? "initial-conversation" : null };
            }), options: new() { Id = "initial-agent", Name = "initialAgent" });

            var specialist = new ChatClientAgent(new MockChatClient((messages, options) =>
            {
                specialistInvocationCount++;
                ChatMessage responseMessage;
                if (specialistInvocationCount == 1)
                {
                    responseMessage = newUserInput
                        ? new(ChatRole.Assistant, "I can help with that order.")
                        : new(ChatRole.Assistant, [new FunctionCallContent("external-tool-call", externalTool.Name)]);
                }
                else
                {
                    if (!newUserInput)
                    {
                        ChatMessage toolMessage = messages.Last();
                        Assert.Equal(ChatRole.Tool, toolMessage.Role);
                        Assert.Equal("external-tool-call", Assert.IsType<FunctionResultContent>(Assert.Single(toolMessage.Contents)).CallId);
                    }

                    string? handoffName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
                    Assert.NotNull(handoffName);
                    responseMessage = new(ChatRole.Assistant,
                        [new TextReasoningContent("The initial agent should answer now."), new FunctionCallContent("specialist-handoff", handoffName)]);
                }

                return new(responseMessage) { ConversationId = serviceManagedHistory ? "specialist-conversation" : null };
            }), options: new()
            {
                Id = "specialist-agent",
                Name = "specialist",
                Description = "The specialist agent",
                ChatOptions = new() { Tools = [externalTool] },
            });

            return AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
                .WithHandoff(initialAgent, specialist)
                .WithHandoff(specialist, initialAgent)
                .EnableReturnToPrevious()
                .Build();
        }
    }

    [Fact]
    public async Task Handoffs_FilteringNone_HandoffTargetReceivesAllMessagesIncludingToolCallsAsync()
    {
        // With filtering set to None, the target agent should see everything including
        // handoff function calls and tool results.

        List<ChatMessage>? capturedNextAgentMessages = null;

        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "initialAgent");

        var nextAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            capturedNextAgentMessages = messages.ToList();
            return new(new ChatMessage(ChatRole.Assistant, "response"));
        }),
            name: "nextAgent",
            description: "The second agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, nextAgent)
            .WithToolCallFilteringBehavior(HandoffToolCallFilteringBehavior.None)
            .Build();

        _ = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "hello")]);

        Assert.NotNull(capturedNextAgentMessages);
        Assert.Contains(capturedNextAgentMessages, m => m.Text == "hello");

        // With None filtering, handoff function calls and tool results should be visible
        Assert.Contains(capturedNextAgentMessages, m => m.Contents.Any(c => c is FunctionCallContent fcc && fcc.Name.StartsWith("handoff_to_", StringComparison.Ordinal)));
        Assert.Contains(capturedNextAgentMessages, m => m.Contents.Any(c => c is FunctionResultContent));
    }

    [Fact]
    public async Task Handoffs_FilteringAll_HandoffTargetDoesNotReceiveAnyToolCallsAsync()
    {
        // With filtering set to All, the target agent should see no function calls or tool
        // results at all — not even non-handoff ones from prior conversation history.

        List<ChatMessage>? capturedNextAgentMessages = null;

        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            return new(new ChatMessage(ChatRole.Assistant, [new TextContent("Routing you now"), new FunctionCallContent("call1", transferFuncName)]));
        }), name: "initialAgent");

        var nextAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            capturedNextAgentMessages = messages.ToList();
            return new(new ChatMessage(ChatRole.Assistant, "response"));
        }),
            name: "nextAgent",
            description: "The second agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, nextAgent)
            .WithToolCallFilteringBehavior(HandoffToolCallFilteringBehavior.All)
            .Build();

        // Input includes a pre-existing non-handoff tool call in the conversation history
        List<ChatMessage> input =
        [
            new(ChatRole.User, "What's the weather? Also help me with math."),
            new(ChatRole.Assistant, [new FunctionCallContent("toolcall1", "get_weather")]) { AuthorName = "initialAgent" },
            new(ChatRole.Tool, [new FunctionResultContent("toolcall1", "sunny")]),
            new(ChatRole.Assistant, "The weather is sunny. Now let me route your math question.") { AuthorName = "initialAgent" },
        ];

        _ = await RunWorkflowAsync(workflow, input);

        Assert.NotNull(capturedNextAgentMessages);

        // With All filtering, NO function calls or tool results should be visible
        Assert.DoesNotContain(capturedNextAgentMessages, m => m.Contents.Any(c => c is FunctionCallContent));
        Assert.DoesNotContain(capturedNextAgentMessages, m => m.Role == ChatRole.Tool);

        // But text content should still be visible
        Assert.Contains(capturedNextAgentMessages, m => m.Text!.Contains("What's the weather"));
        Assert.Contains(capturedNextAgentMessages, m => m.Text!.Contains("Routing you now"));
    }

    [Fact]
    public async Task Handoffs_FilteringHandoffOnly_PreservesNonHandoffToolCallsAsync()
    {
        // With HandoffOnly filtering (the default), non-handoff function calls and tool
        // results should be preserved while handoff ones are stripped.

        List<ChatMessage>? capturedNextAgentMessages = null;

        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "initialAgent");

        var nextAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            capturedNextAgentMessages = messages.ToList();
            return new(new ChatMessage(ChatRole.Assistant, "response"));
        }),
            name: "nextAgent",
            description: "The second agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, nextAgent)
            .WithToolCallFilteringBehavior(HandoffToolCallFilteringBehavior.HandoffOnly)
            .Build();

        // Input includes a pre-existing non-handoff tool call in the conversation history
        List<ChatMessage> input =
        [
            new(ChatRole.User, "What's the weather? Also help me with math."),
            new(ChatRole.Assistant, [new FunctionCallContent("toolcall1", "get_weather")]) { AuthorName = "initialAgent" },
            new(ChatRole.Tool, [new FunctionResultContent("toolcall1", "sunny")]),
            new(ChatRole.Assistant, "The weather is sunny. Now let me route your math question.") { AuthorName = "initialAgent" },
        ];

        _ = await RunWorkflowAsync(workflow, input);

        Assert.NotNull(capturedNextAgentMessages);

        // Handoff function calls and their tool results should be filtered
        Assert.DoesNotContain(capturedNextAgentMessages, m => m.Contents.Any(c => c is FunctionCallContent fcc && fcc.Name.StartsWith("handoff_to_", StringComparison.Ordinal)));

        // Non-handoff function calls and their tool results should be preserved
        Assert.Contains(capturedNextAgentMessages, m => m.Contents.Any(c => c is FunctionCallContent fcc && fcc.Name == "get_weather"));
        Assert.Contains(capturedNextAgentMessages, m => m.Role == ChatRole.Tool && m.Contents.Any(c => c is FunctionResultContent frc && frc.CallId == "toolcall1"));
    }

    [Fact]
    public async Task Handoffs_TwoTransfers_ResponseServedByThirdAgentAsync()
    {
        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            ChatMessage message = Assert.Single(messages);
            Assert.Equal("abc", Assert.IsType<TextContent>(Assert.Single(message.Contents)).Text);

            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            // Only a handoff function call.
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "initialAgent");

        var secondAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            // Second agent should receive the conversation so far (including previous assistant + tool messages eventually).
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call2", transferFuncName)]));
        }), name: "secondAgent", description: "The second agent");

        var thirdAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "Hello from agent3"))),
            name: "thirdAgent",
            description: "The third / final agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, secondAgent)
            .WithHandoff(secondAgent, thirdAgent)
            .Build();

        (string updateText, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "abc")]);

        Assert.Equal("Hello from agent3", updateText);
        Assert.NotNull(result);

        // User + (assistant empty + tool) for each of first two agents + final assistant with text.
        Assert.Equal(6, result.Count);

        Assert.Equal(ChatRole.User, result[0].Role);
        Assert.Equal("abc", result[0].Text);

        Assert.Equal(ChatRole.Assistant, result[1].Role);
        Assert.Equal("", result[1].Text);
        Assert.Contains("initialAgent", result[1].AuthorName);

        Assert.Equal(ChatRole.Tool, result[2].Role);
        Assert.Contains("initialAgent", result[2].AuthorName);

        Assert.Equal(ChatRole.Assistant, result[3].Role);
        Assert.Equal("", result[3].Text);
        Assert.Contains("secondAgent", result[3].AuthorName);

        Assert.Equal(ChatRole.Tool, result[4].Role);
        Assert.Contains("secondAgent", result[4].AuthorName);

        Assert.Equal(ChatRole.Assistant, result[5].Role);
        Assert.Equal("Hello from agent3", result[5].Text);
        Assert.Contains("thirdAgent", result[5].AuthorName);
    }

    [Fact]
    public async Task Handoffs_TwoTransfers_SecondAgentUserApproval_ResponseServedByThirdAgentAsync()
    {
        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            ChatMessage message = Assert.Single(messages);
            Assert.Equal("abc", Assert.IsType<TextContent>(Assert.Single(message.Contents)).Text);

            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            // Only a handoff function call.
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "initialAgent");

        bool secondAgentInvoked = false;

        const string SomeOtherFunctionCallId = "call2first";

        AIFunction someOtherFunction = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(SomeOtherFunction));

        var secondAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            if (!secondAgentInvoked)
            {
                secondAgentInvoked = true;
                return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent(SomeOtherFunctionCallId, someOtherFunction.Name)]));
            }

            // Second agent should receive the conversation so far (including previous assistant + tool messages eventually).
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call2", transferFuncName)]));
        }), name: "secondAgent", description: "The second agent", tools: [someOtherFunction]);

        var thirdAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "Hello from agent3"))),
            name: "thirdAgent",
            description: "The third / final agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, secondAgent)
            .WithHandoff(secondAgent, thirdAgent)
            .Build();

        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();
        const ExecutionEnvironment Environment = ExecutionEnvironment.InProcess_Lockstep;

        (string updateText, List<ChatMessage>? result, CheckpointInfo? lastCheckpoint, List<RequestInfoEvent> requests) =
            await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "abc")], Environment, checkpointManager);

        Assert.Null(result);
        Assert.NotNull(requests);

        Assert.Single(requests);
        ExternalRequest request = requests[0].Request;

        ToolApprovalRequestContent? approvalRequest = request.Data.As<ToolApprovalRequestContent>();
        Assert.NotNull(approvalRequest);

        Assert.Equal(SomeOtherFunctionCallId, approvalRequest.ToolCall.CallId);

        ExternalResponse response = request.CreateResponse(approvalRequest.CreateResponse(false, "Denied"));

        (updateText, result, _, requests) =
            await RunWorkflowCheckpointedAsync(workflow, response, Environment, checkpointManager, lastCheckpoint);

        Assert.Equal("Hello from agent3", updateText);
        Assert.NotNull(result);

        // User + (assistant empty + tool) for each of first two agents + final assistant with text.
        Assert.Equal(10, result.Count);

        Assert.Equal(ChatRole.User, result[0].Role);
        Assert.Equal("abc", result[0].Text);

        Assert.Equal(ChatRole.Assistant, result[1].Role);
        Assert.Equal("", result[1].Text);
        Assert.Contains("initialAgent", result[1].AuthorName);

        Assert.Equal(ChatRole.Tool, result[2].Role);
        Assert.Contains("initialAgent", result[2].AuthorName);

        // Non-handoff tool invocation (and user denial)
        Assert.Equal(ChatRole.Assistant, result[3].Role);
        Assert.Equal("", result[3].Text);
        Assert.Contains("secondAgent", result[3].AuthorName);

        Assert.Equal(ChatRole.User, result[4].Role);
        Assert.Equal("", result[4].Text);

        // Rejected tool call
        Assert.Equal(ChatRole.Assistant, result[5].Role);
        Assert.Equal("", result[5].Text);
        Assert.Contains("secondAgent", result[5].AuthorName);

        Assert.Equal(ChatRole.Tool, result[6].Role);
        Assert.Contains("secondAgent", result[6].AuthorName);

        // Handoff invocation
        Assert.Equal(ChatRole.Assistant, result[7].Role);
        Assert.Equal("", result[7].Text);
        Assert.Contains("secondAgent", result[7].AuthorName);

        Assert.Equal(ChatRole.Tool, result[8].Role);
        Assert.Contains("secondAgent", result[8].AuthorName);

        Assert.Equal(ChatRole.Assistant, result[9].Role);
        Assert.Equal("Hello from agent3", result[9].Text);
        Assert.Contains("thirdAgent", result[9].AuthorName);

        static bool SomeOtherFunction() => true;
    }

    [Fact]
    public async Task Handoffs_TwoTransfers_SecondAgentToolCall_ResponseServedByThirdAgentAsync()
    {
        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            ChatMessage message = Assert.Single(messages);
            Assert.Equal("abc", Assert.IsType<TextContent>(Assert.Single(message.Contents)).Text);

            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            // Only a handoff function call.
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "initialAgent");

        bool secondAgentInvoked = false;

        const string SomeOtherFunctionName = "SomeOtherFunction";
        const string SomeOtherFunctionCallId = "call2first";

        JsonElement otherFunctionSchema = AIFunctionFactory.Create(() => true).JsonSchema;
        AIFunctionDeclaration someOtherFunction = AIFunctionFactory.CreateDeclaration(SomeOtherFunctionName, "Another function", otherFunctionSchema);

        var secondAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            if (!secondAgentInvoked)
            {
                secondAgentInvoked = true;
                return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent(SomeOtherFunctionCallId, SomeOtherFunctionName)]));
            }

            // Second agent should receive the conversation so far (including previous assistant + tool messages eventually).
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);

            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call2", transferFuncName)]));
        }), name: "secondAgent", description: "The second agent", tools: [someOtherFunction]);

        var thirdAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "Hello from agent3"))),
            name: "thirdAgent",
            description: "The third / final agent");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, secondAgent)
            .WithHandoff(secondAgent, thirdAgent)
            .Build();

        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();
        const ExecutionEnvironment Environment = ExecutionEnvironment.InProcess_Lockstep;

        (string updateText, List<ChatMessage>? result, CheckpointInfo? lastCheckpoint, List<RequestInfoEvent> requests) =
            await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "abc")], Environment, checkpointManager);

        Assert.Null(result);
        Assert.NotNull(requests);

        Assert.Single(requests);
        ExternalRequest request = requests[0].Request;

        FunctionCallContent? functionCall = request.Data.As<FunctionCallContent>();
        Assert.NotNull(functionCall);

        Assert.Equal(SomeOtherFunctionCallId, functionCall.CallId);
        Assert.Equal(SomeOtherFunctionName, functionCall.Name);

        ExternalResponse response = request.CreateResponse(new FunctionResultContent(functionCall.CallId, true));

        (updateText, result, _, requests) =
            await RunWorkflowCheckpointedAsync(workflow, response, Environment, checkpointManager, lastCheckpoint);

        Assert.Equal("Hello from agent3", updateText);
        Assert.NotNull(result);

        // User + (assistant empty + tool) for each of first two agents + final assistant with text.
        Assert.Equal(8, result.Count);

        Assert.Equal(ChatRole.User, result[0].Role);
        Assert.Equal("abc", result[0].Text);

        Assert.Equal(ChatRole.Assistant, result[1].Role);
        Assert.Equal("", result[1].Text);
        Assert.Contains("initialAgent", result[1].AuthorName);

        Assert.Equal(ChatRole.Tool, result[2].Role);
        Assert.Contains("initialAgent", result[2].AuthorName);

        // Non-handoff tool invocation
        Assert.Equal(ChatRole.Assistant, result[3].Role);
        Assert.Equal("", result[3].Text);
        Assert.Contains("secondAgent", result[3].AuthorName);

        Assert.Equal(ChatRole.Tool, result[4].Role);
        Assert.Contains("secondAgent", result[4].AuthorName);

        // Handoff invocation
        Assert.Equal(ChatRole.Assistant, result[5].Role);
        Assert.Equal("", result[5].Text);
        Assert.Contains("secondAgent", result[5].AuthorName);

        Assert.Equal(ChatRole.Tool, result[6].Role);
        Assert.Contains("secondAgent", result[6].AuthorName);

        Assert.Equal(ChatRole.Assistant, result[7].Role);
        Assert.Equal("Hello from agent3", result[7].Text);
        Assert.Contains("thirdAgent", result[7].AuthorName);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(true, true)]
    public async Task Handoffs_AsAgent_ApprovalResponse_ResumesTheAgentHoldingTheRequestWithoutANewTurnAsync(bool sendRequestBack, bool sendHistoryBack)
    {
        const string BookTableCallId = "call_book_1";
        const string BookTableName = "BookTable";

        int bookTableCallCount = 0;
        AIFunction bookTable = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(
            () =>
            {
                Interlocked.Increment(ref bookTableCallCount);
                return "BK-1";
            },
            name: BookTableName,
            description: "Books a table"));

        int coordinatorCallCount = 0;
        var coordinator = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            Interlocked.Increment(ref coordinatorCallCount);
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call_handoff_1", transferFuncName)]));
        }), name: "coordinator");

        int bookerCallCount = 0;
        var booker = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            int call = Interlocked.Increment(ref bookerCallCount);
            return call switch
            {
                1 => new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent(BookTableCallId, BookTableName)])),
                2 => new(new ChatMessage(ChatRole.Assistant, "Booked.")),
                _ => new(new ChatMessage(ChatRole.Assistant, "Anything else?")),
            };
        }), name: "booker", description: "Books tables", tools: [bookTable]);

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, booker)
            .EnableReturnToPrevious()
            .Build();

        AIAgent workflowAgent = workflow.AsAIAgent(name: "BookingWorkflow", includeExceptionDetails: true);
        AgentSession session = await workflowAgent.CreateSessionAsync();

        AgentResponse first = await workflowAgent.RunAsync("Book a table.", session);

        // The session answers the request it raised, whose ID is the workflow-facing one.
        ToolApprovalRequestContent request = first.Messages
            .SelectMany(m => m.Contents)
            .OfType<ToolApprovalRequestContent>()
            .First(r => r.RequestId != r.ToolCall.CallId);
        Assert.Equal(BookTableCallId, request.ToolCall.CallId);
        Assert.Equal(0, bookTableCallCount);

        // A host can send back the conversation so far and the answered request along with the answer, as an
        // AG-UI client and the AG-UI hosting do on a resume.
        List<ChatMessage> resumeMessages = [];
        if (sendHistoryBack)
        {
            resumeMessages.Add(new ChatMessage(ChatRole.User, "Book a table."));
            resumeMessages.Add(new ChatMessage(ChatRole.Assistant, [request.ToolCall]));
        }

        if (sendRequestBack)
        {
            resumeMessages.Add(new ChatMessage(ChatRole.Assistant, [new ToolApprovalRequestContent(request.RequestId, request.ToolCall)]));
        }

        resumeMessages.Add(new ChatMessage(ChatRole.User, [request.CreateResponse(approved: true)]));

        AgentResponse resumed = await workflowAgent.RunAsync(resumeMessages, session);

        // The approval resumes the booker's turn; the coordinator does not start another one.
        Assert.Empty(resumed.Messages.SelectMany(m => m.Contents).OfType<ErrorContent>());
        Assert.Equal(1, bookTableCallCount);
        Assert.Equal(1, coordinatorCallCount);
        Assert.Single(resumed.Messages.SelectMany(m => m.Contents).OfType<FunctionResultContent>());
        Assert.Equal("Booked.", resumed.Messages.Last(m => m.Role == ChatRole.Assistant).Text);

        // The conversation goes on: the next message is answered by the agent holding it.
        AgentResponse next = await workflowAgent.RunAsync("Thanks.", session);

        Assert.Empty(next.Messages.SelectMany(m => m.Contents).OfType<ErrorContent>());
        Assert.Equal(1, bookTableCallCount);
        Assert.Equal(1, coordinatorCallCount);
        Assert.Equal("Anything else?", next.Messages.Last(m => m.Role == ChatRole.Assistant).Text);
    }

    [Fact]
    public async Task Handoffs_AsAgent_RunWithoutMessages_InvokesTheInitialAgentAsync()
    {
        int coordinatorCallCount = 0;
        var coordinator = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            Interlocked.Increment(ref coordinatorCallCount);
            return new(new ChatMessage(ChatRole.Assistant, "coordinator responded"));
        }), name: "coordinator");

        var specialist = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "specialist responded"))),
            name: "specialist", description: "The specialist agent");

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .Build();

        AIAgent workflowAgent = workflow.AsAIAgent(name: "Workflow", includeExceptionDetails: true);
        AgentSession session = await workflowAgent.CreateSessionAsync();

        AgentResponse first = await workflowAgent.RunAsync(session);
        AgentResponse second = await workflowAgent.RunAsync(session);

        Assert.Equal(2, coordinatorCallCount);
        Assert.Equal("coordinator responded", first.Text);
        Assert.Equal("coordinator responded", second.Text);
        Assert.Empty(second.Messages.SelectMany(m => m.Contents).OfType<ErrorContent>());
    }

    [Fact]
    public async Task Handoffs_ReturnToPrevious_DisabledByDefault_SecondTurnRoutesViaCoordinatorAsync()
    {
        int coordinatorCallCount = 0;

        var coordinator = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            coordinatorCallCount++;
            if (coordinatorCallCount == 1)
            {
                string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
                Assert.NotNull(transferFuncName);
                return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
            }
            return new(new ChatMessage(ChatRole.Assistant, "coordinator responded on turn 2"));
        }), name: "coordinator");

        var specialist = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "specialist responded"))),
            name: "specialist", description: "The specialist agent");

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .Build();

        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();
        const ExecutionEnvironment Environment = ExecutionEnvironment.InProcess_Lockstep;

        // Turn 1: coordinator hands off to specialist
        WorkflowRunResult result = await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "book an appointment")], Environment, checkpointManager);
        Assert.Equal(1, coordinatorCallCount);

        // Turn 2: without ReturnToPrevious, coordinator should be invoked again
        _ = await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "my id is 12345")], Environment, checkpointManager, result.LastCheckpoint);
        Assert.Equal(2, coordinatorCallCount);
    }

    [Fact]
    public async Task Handoffs_ReturnToPrevious_Enabled_SecondTurnRoutesDirectlyToSpecialistAsync()
    {
        int coordinatorCallCount = 0;
        int specialistCallCount = 0;

        var coordinator = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            coordinatorCallCount++;
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "coordinator");

        var specialist = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            specialistCallCount++;
            return new(new ChatMessage(ChatRole.Assistant, "specialist responded"));
        }), name: "specialist", description: "The specialist agent");

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .EnableReturnToPrevious()
            .Build();

        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();
        const ExecutionEnvironment Environment = ExecutionEnvironment.InProcess_Lockstep;

        // Turn 1: coordinator hands off to specialist
        WorkflowRunResult result = await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "book an appointment")], Environment, checkpointManager);
        Assert.Equal(1, coordinatorCallCount);
        Assert.Equal(1, specialistCallCount);

        // Turn 2: with ReturnToPrevious, specialist should be invoked directly, coordinator should NOT be called again
        _ = await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "my id is 12345")], Environment, checkpointManager, result.LastCheckpoint);
        Assert.Equal(1, coordinatorCallCount); // coordinator NOT called again
        Assert.Equal(2, specialistCallCount);  // specialist called again
    }

    [Fact]
    public async Task Handoffs_ReturnToPrevious_Enabled_BeforeAnyHandoff_RoutesViaInitialAgentAsync()
    {
        int coordinatorCallCount = 0;

        var coordinator = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            coordinatorCallCount++;
            return new(new ChatMessage(ChatRole.Assistant, "coordinator responded"));
        }), name: "coordinator");

        var specialist = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            Assert.Fail("Specialist should not be invoked.");
            return new();
        }), name: "specialist", description: "The specialist agent");

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .EnableReturnToPrevious()
            .Build();

        // First turn with no prior handoff: should route to initial (coordinator) agent
        _ = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "hello")]);
        Assert.Equal(1, coordinatorCallCount);
    }

    [Fact]
    public async Task Handoffs_ReturnToPrevious_Enabled_AfterHandoffBackToCoordinator_NextTurnRoutesViaCoordinatorAsync()
    {
        int coordinatorCallCount = 0;
        int specialistCallCount = 0;

        var coordinator = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            coordinatorCallCount++;
            if (coordinatorCallCount == 1)
            {
                // First call: hand off to specialist
                string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
                Assert.NotNull(transferFuncName);
                return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
            }
            // Subsequent calls: respond without handoff
            return new(new ChatMessage(ChatRole.Assistant, "coordinator responded"));
        }), name: "coordinator");

        var specialist = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            specialistCallCount++;
            // Specialist hands back to coordinator
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call2", transferFuncName)]));
        }), name: "specialist", description: "The specialist agent");

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .WithHandoff(specialist, coordinator)
            .EnableReturnToPrevious()
            .Build();

        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();
        const ExecutionEnvironment Environment = ExecutionEnvironment.InProcess_Lockstep;

        // Turn 1: coordinator → specialist → coordinator (specialist hands back)
        WorkflowRunResult result = await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "book an appointment")], Environment, checkpointManager);
        Assert.Equal(2, coordinatorCallCount); // called twice: initial handoff + receiving handback
        Assert.Equal(1, specialistCallCount);  // specialist called once, then handed back

        // Turn 2: after handoff back to coordinator, should route to coordinator (not specialist)
        _ = await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "never mind")], Environment, checkpointManager, result.LastCheckpoint);
        Assert.Equal(3, coordinatorCallCount); // coordinator called again on turn 2
        Assert.Equal(1, specialistCallCount);  // specialist NOT called
    }

    private static MockChatClient CreateFunctionCallResultValidatingClient(Func<IEnumerable<ChatMessage>, ChatOptions?, ChatResponse> innerResponseFactory)
    {
        return new MockChatClient(InvokeResponseFactory);

        ChatResponse InvokeResponseFactory(IEnumerable<ChatMessage> chatMessages, ChatOptions? options)
        {
            // We do not need to keep the callResolver around because ChatClientAgent owns making sure that the function call is properly
            // resent to the underlying agent.
            StreamingToolCallResultPairMatcher callResolver = new();
            List<ChatMessage> incomingMessages = chatMessages.ToList();
            foreach (ChatMessage message in incomingMessages)
            {
                foreach (AIContent content in message.Contents)
                {
                    switch (content)
                    {
                        case FunctionCallContent functionCallContent:
                        {
                            callResolver.CollectFunctionCall(functionCallContent);
                            break;
                        }

                        case FunctionResultContent functionResultContent:
                        {
                            if (!callResolver.TryResolveFunctionCall(functionResultContent, out _))
                            {
                                throw new InvalidOperationException($"Received unexpected function result: {functionResultContent.CallId}");
                            }
                            break;
                        }

                        case McpServerToolCallContent mcpServerToolCallContent:
                        {
                            callResolver.CollectMcpServerToolCall(mcpServerToolCallContent);
                            break;
                        }

                        case McpServerToolResultContent mcpServerToolResultContent:
                        {
                            if (!callResolver.TryResolveMcpServerToolCall(mcpServerToolResultContent, out _))
                            {
                                throw new InvalidOperationException($"Received unexpected tool result: {mcpServerToolResultContent.CallId}");
                            }
                            break;
                        }
                    }
                }
            }

            // If there are still unmatched calls, we have an error
            Assert.Empty(callResolver.UnmatchedCalls ?? []);

            // Now we can invoke the inner response factory to generate the response
            ChatResponse response = innerResponseFactory(incomingMessages, options);

            foreach (ChatMessage message in response.Messages)
            {
                foreach (AIContent content in message.Contents)
                {
                    switch (content)
                    {
                        case FunctionCallContent functionCallContent:
                            callResolver.CollectFunctionCall(functionCallContent);
                            break;
                        case McpServerToolCallContent mcpServerToolCallContent:
                            callResolver.CollectMcpServerToolCall(mcpServerToolCallContent);
                            break;
                        case FunctionResultContent functionResultContent:
                        {
                            if (!callResolver.TryResolveFunctionCall(functionResultContent, out string? name))
                            {
                                throw new InvalidOperationException($"Produced unexpected function result: {functionResultContent.CallId}");
                            }
                            break;
                        }
                        case McpServerToolResultContent mcpServerToolResultContent:
                        {
                            if (!callResolver.TryResolveMcpServerToolCall(mcpServerToolResultContent, out string? name))
                            {
                                throw new InvalidOperationException($"Produced unexpected tool result: {mcpServerToolResultContent.CallId}");
                            }
                            break;
                        }
                    }
                }
            }

            return response;
        }
    }

    [Fact]
    public async Task Handoffs_ReentrantHandoff_FunctionResultSentToAgentOnSubsequentInvocationAsync()
    {
        // Regression test: When an agent requests a handoff, the synthesized FunctionResult for the handoff
        // must be sent back to the agent on subsequent invocations. If this doesn't happen, the agent's
        // conversation state will be broken because the LLM will receive a FunctionCall without a
        // corresponding FunctionResult.

        List<List<ChatMessage>>? specialistInvocations = [];
        int coordinatorCallCount = 0;
        int specialistCallCount = 0;

        var coordinator = new ChatClientAgent(CreateFunctionCallResultValidatingClient((messages, options) =>
        {
            coordinatorCallCount++;
            // Always hand off to specialist
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent($"coordinator_handoff_call_{coordinatorCallCount}", transferFuncName)]));
        }), name: "coordinator");

        var specialist = new ChatClientAgent(CreateFunctionCallResultValidatingClient((messages, options) =>
        {
            specialistCallCount++;
            specialistInvocations.Add(messages.ToList());

            if (specialistCallCount == 1)
            {
                // First call: hand back to coordinator
                string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
                Assert.NotNull(transferFuncName);
                return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("specialist_handoff_call", transferFuncName)]));
            }

            // Subsequent calls: respond normally
            return new(new ChatMessage(ChatRole.Assistant, "specialist final response"));
        }), name: "specialist", description: "The specialist agent");

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .WithHandoff(specialist, coordinator)
            .EnableReturnToPrevious()
            .Build();

        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();
        const ExecutionEnvironment Environment = ExecutionEnvironment.InProcess_Lockstep;

        // Turn 1: coordinator -> specialist -> coordinator -> specialist (specialist responds on 2nd call)
        // Flow: coordinator(1) hands off -> specialist(1) hands off -> coordinator(2) hands off -> specialist(2) responds
        WorkflowRunResult result = await RunWorkflowCheckpointedAsync(workflow, [new ChatMessage(ChatRole.User, "start")], Environment, checkpointManager);
        Assert.Equal(2, coordinatorCallCount); // initial + receiving handback from specialist
        Assert.Equal(2, specialistCallCount); // specialist invoked twice (once handed off, once responded)

        Assert.Equal(2, specialistInvocations.Count);
    }

    [Fact]
    public async Task Handoffs_MultiTurnWithHandoffAndReturn_AllFunctionCallsHaveMatchingResultsAsync()
    {
        // This test verifies that across multiple turns with handoffs going back and forth,
        // the FunctionCall/FunctionResult pairing rule is always maintained for any agent
        // that is re-invoked after previously requesting a handoff.

        List<List<ChatMessage>> coordinatorInvocations = [];
        List<List<ChatMessage>> specialistInvocations = [];

        var coordinator = new ChatClientAgent(CreateFunctionCallResultValidatingClient((messages, options) =>
        {
            coordinatorInvocations.Add(messages.ToList());
            int callCount = coordinatorInvocations.Count;

            // Coordinator always hands off to specialist
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent($"coord_call_{callCount}", transferFuncName)]));
        }), name: "coordinator");

        var specialist = new ChatClientAgent(CreateFunctionCallResultValidatingClient((messages, options) =>
        {
            specialistInvocations.Add(messages.ToList());
            int callCount = specialistInvocations.Count;

            if (callCount % 2 == 1)
            {
                // Odd invocations: hand back to coordinator
                string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
                Assert.NotNull(transferFuncName);
                return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent($"spec_call_{callCount}", transferFuncName)]));
            }

            // Even invocations: respond normally
            return new(new ChatMessage(ChatRole.Assistant, $"specialist response {callCount}"));
        }), name: "specialist", description: "The specialist agent");

        var workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoff(coordinator, specialist)
            .WithHandoff(specialist, coordinator)
            .EnableReturnToPrevious()
            .Build();

        CheckpointManager checkpointManager = CheckpointManager.CreateInMemory();
        const ExecutionEnvironment Environment = ExecutionEnvironment.InProcess_Lockstep;

        // Turn 1: coordinator -> specialist -> coordinator -> specialist (ends with response)
        WorkflowRunResult result = await RunWorkflowCheckpointedAsync(
            workflow,
            [new ChatMessage(ChatRole.User, "turn 1")],
            Environment,
            checkpointManager);

        // Verify FunctionCall/FunctionResult pairing for all invocations
        VerifyFunctionCallResultPairing(coordinatorInvocations, "coordinator");
        VerifyFunctionCallResultPairing(specialistInvocations, "specialist");

        // Turn 2: conversation continues
        _ = await RunWorkflowCheckpointedAsync(
            workflow,
            [new ChatMessage(ChatRole.User, "turn 2")],
            Environment,
            checkpointManager,
            result.LastCheckpoint);

        // Verify pairing again after second turn
        VerifyFunctionCallResultPairing(coordinatorInvocations, "coordinator");
        VerifyFunctionCallResultPairing(specialistInvocations, "specialist");
    }

    /// <summary>
    /// Verifies that for each invocation of an agent, all FunctionCallContent items
    /// that appear in the message history have corresponding FunctionResultContent items.
    /// </summary>
    private static void VerifyFunctionCallResultPairing(List<List<ChatMessage>> invocations, string agentName)
    {
        for (int i = 0; i < invocations.Count; i++)
        {
            List<ChatMessage> messages = invocations[i];

            // Get all FunctionCallContent and FunctionResultContent items from the messages
            var functionCalls = messages
                .SelectMany(m => m.Contents.OfType<FunctionCallContent>())
                .ToList();

            var functionResults = messages
                .SelectMany(m => m.Contents.OfType<FunctionResultContent>())
                .ToList();

            // Create lookup of call IDs that have results
            var resultCallIds = new HashSet<string>(functionResults.Select(r => r.CallId));

            // Verify each function call has a matching result
            foreach (var call in functionCalls)
            {
                Assert.True(resultCallIds.Contains(call.CallId),
                        $"Agent '{agentName}' invocation {i + 1}: FunctionCallContent with CallId '{call.CallId}' (Name: '{call.Name}') " +
                        "has no matching FunctionResultContent. This violates the LLM's requirement that all FunctionCalls have results.");
            }
        }
    }

    #region Default Handoffs Tests

    [Fact]
    public async Task Handoffs_DefaultHandoffs_AllAgentsCanHandOffToAllOthersAsync()
    {
        // Verifies "default handoffs": when no explicit WithHandoff calls are made,
        // every registered participant is wired to every other participant.

        var agentA = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            // Expect tools to include handoffs for B and C (every other agent).
            var transferTools = options?.Tools?.Where(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal)).ToList();
            Assert.NotNull(transferTools);
            Assert.Equal(2, transferTools!.Count);

            // Pick the first one to hand off (it should route to either B or C).
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferTools[0].Name)]));
        }), name: "agentA", description: "agent A");

        var agentB = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "B responded"))),
            name: "agentB", description: "agent B");

        var agentC = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "C responded"))),
            name: "agentC", description: "agent C");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(agentA)
            .AddParticipants(agentB, agentC)
            .Build();

        (string updateText, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "hi")]);

        // The first response handed off — verify the second agent responded.
        Assert.NotNull(result);
        Assert.True(updateText is "B responded" or "C responded",
            $"Expected B or C to respond, got '{updateText}'");
    }

    [Fact]
    public async Task Handoffs_DefaultHandoffs_OnlyAppliesWhenNoExplicitHandoffsAsync()
    {
        // When explicit handoffs are defined, default handoffs do NOT activate — only the explicit edges apply.

        var agentA = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            // Should only see one handoff tool (to B), not B and C.
            var transferTools = options?.Tools?.Where(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal)).ToList();
            Assert.NotNull(transferTools);
            Assert.Single(transferTools!);

            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferTools![0].Name)]));
        }), name: "agentA", description: "agent A");

        var agentB = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "B responded"))),
            name: "agentB", description: "agent B");

        // Only define an explicit A->B edge. Default mesh must not activate.
        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(agentA)
            .WithHandoff(agentA, agentB)
            .Build();

        (string updateText, _, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "hi")]);

        Assert.Equal("B responded", updateText);
    }

    #endregion Default Handoffs Tests

    #region Autonomous Mode Tests

    [Fact]
    public async Task Handoffs_AutonomousMode_IteratesUntilHandoffAsync()
    {
        // With autonomous mode enabled, an agent that does not handoff is invoked again with the
        // continuation prompt until it eventually invokes a handoff (or hits the turn limit).

        int agentACallCount = 0;
        const int TargetIterations = 3;

        var agentA = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            agentACallCount++;

            if (agentACallCount < TargetIterations)
            {
                // Respond with text only (no handoff) — should trigger autonomous continuation.
                return new(new ChatMessage(ChatRole.Assistant, $"iteration {agentACallCount}"));
            }

            // After TargetIterations calls, hand off.
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "agentA");

        var agentB = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "B final"))),
            name: "agentB", description: "agent B");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(agentA)
            .WithHandoff(agentA, agentB)
            .WithAutonomousMode()
            .Build();

        (string updateText, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "go"),]);

        Assert.Equal(TargetIterations, agentACallCount);
        Assert.NotNull(result);
        Assert.Contains("B final", updateText);

        // Conversation should contain the continuation prompts injected between A's responses.
        Assert.Contains(result, m => m.Role == ChatRole.User && m.Text == HandoffWorkflowBuilderDefaults.DefaultAutonomousContinuationPrompt);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Handoffs_AutonomousMode_RespectsTurnLimitAsync(bool perAgent)
    {
        // With a turn limit of N, the agent should be invoked initial+N times before the workflow ends
        // (when the agent never invokes a handoff).

        int callCount = 0;
        const int TurnLimit = 2;

        var agentA = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            callCount++;
            return new(new ChatMessage(ChatRole.Assistant, $"call {callCount}"));
        }), name: "agentA");

        var agentB = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            Assert.Fail("B should never be reached since A never hands off.");
            return new();
        }), name: "agentB", description: "agent B");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(agentA)
            .WithHandoff(agentA, agentB)
            .WithAutonomousMode(turnLimit: perAgent ? TurnLimit + 1 : TurnLimit,
                agentTurnLimits: perAgent ? new Dictionary<AIAgent, int> { [agentA] = TurnLimit } : null)
            .Build();

        (_, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "go")]);

        // First call + TurnLimit continuation iterations = TurnLimit + 1 invocations.
        Assert.Equal(TurnLimit + 1, callCount);
        Assert.NotNull(result);
    }

    [Fact]
    public async Task Handoffs_AutonomousMode_UsesCustomContinuationPromptAsync()
    {
        const string CustomPrompt = "Keep going, please.";
        int callCount = 0;

        var agentA = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            callCount++;
            if (callCount > 1)
            {
                // After first call, verify the latest user message is the custom prompt.
                var lastUserMessage = messages.LastOrDefault(m => m.Role == ChatRole.User);
                Assert.NotNull(lastUserMessage);
                Assert.Equal(CustomPrompt, lastUserMessage!.Text);
            }

            return new(new ChatMessage(ChatRole.Assistant, $"call {callCount}"));
        }), name: "agentA");

        var agentB = new ChatClientAgent(new MockChatClient((messages, options) => new()),
            name: "agentB", description: "agent B");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(agentA)
            .WithHandoff(agentA, agentB)
            .WithAutonomousMode(turnLimit: 2, continuationPrompt: CustomPrompt)
            .Build();

        (_, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "go")]);

        Assert.Equal(3, callCount); // 1 initial + 2 autonomous continuations
        Assert.NotNull(result);
        Assert.Contains(result, m => m.Role == ChatRole.User && m.Text == CustomPrompt);
    }

    [Theory]
    [InlineData(false, 1)]
    [InlineData(true, 3)]
    public async Task Handoffs_AutonomousMode_AppliesOverridesOnlyToEnabledParticipantsAsync(bool allAgentsEnabled, int specialistCalls)
    {
        // Arrange
        const string CoordinatorPrompt = "Continue coordinating.";
        const string DefaultPrompt = "Continue with the specialist task.";
        int coordinatorCalls = 0;
        int observedSpecialistCalls = 0;
        var coordinator = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            coordinatorCalls++;
            if (coordinatorCalls == 1)
            {
                return new(new ChatMessage(ChatRole.Assistant, "Preparing handoff"));
            }

            Assert.Equal(CoordinatorPrompt, messages.Last(m => m.Role == ChatRole.User).Text);
            AITool tool = Assert.Single(options?.Tools ?? []);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("transfer", tool.Name)]));
        }), name: "coordinator");
        var specialist = new ChatClientAgent(new MockChatClient((messages, _) =>
        {
            if (++observedSpecialistCalls > 1)
            {
                Assert.Equal(DefaultPrompt, messages.Last(m => m.Role == ChatRole.User).Text);
            }

            return new(new ChatMessage(ChatRole.Assistant, "Specialist response"));
        }), name: "specialist");

        Workflow workflow = AgentWorkflowBuilder.CreateHandoffBuilderWith(coordinator)
            .WithHandoffs([coordinator], specialist, "Specialist handles the task")
            .WithAutonomousMode(turnLimit: 2, continuationPrompt: DefaultPrompt,
                agents: allAgentsEnabled ? [] : [coordinator],
                agentContinuationPrompts: new Dictionary<AIAgent, string> { [coordinator] = CoordinatorPrompt })
            .Build();

        // Act
        (_, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new(ChatRole.User, "Start")]);

        // Assert
        Assert.Equal(2, coordinatorCalls);
        Assert.Equal(specialistCalls, observedSpecialistCalls);
        Assert.NotNull(result);
        Assert.Equal("Specialist response", result[^1].Text);
        Assert.Single(result, message => message.Role == ChatRole.User && message.Text == CoordinatorPrompt);
        Assert.Equal(specialistCalls - 1, result.Count(message => message.Role == ChatRole.User && message.Text == DefaultPrompt));
    }

    #endregion Autonomous Mode Tests

    #region Termination Condition Tests

    [Fact]
    public async Task Handoffs_SyncTerminationCondition_EndsAutonomousLoopAsync()
    {
        int callCount = 0;

        var agentA = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            callCount++;
            return new(new ChatMessage(ChatRole.Assistant, $"response {callCount}"));
        }), name: "agentA");

        var agentB = new ChatClientAgent(new MockChatClient((messages, options) => new()),
            name: "agentB", description: "agent B");

        // Sync termination: stop as soon as conversation contains a message with text "response 2".
        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(agentA)
            .WithHandoff(agentA, agentB)
            .WithAutonomousMode(turnLimit: 10)
            .WithTerminationCondition(conversation => conversation.Any(m => m.Text == "response 2"))
            .Build();

        (_, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "go")]);

        // Agent should be invoked twice: once initially, once after the autonomous continuation,
        // at which point the termination condition fires and the loop ends.
        Assert.Equal(2, callCount);
        Assert.NotNull(result);
    }

    [Fact]
    public async Task Handoffs_AsyncTerminationCondition_EndsAutonomousLoopAsync()
    {
        int callCount = 0;

        var agentA = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            callCount++;
            return new(new ChatMessage(ChatRole.Assistant, $"response {callCount}"));
        }), name: "agentA");

        var agentB = new ChatClientAgent(new MockChatClient((messages, options) => new()),
            name: "agentB", description: "agent B");

        // Async termination: same effect, but exercises the async overload.
        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(agentA)
            .WithHandoff(agentA, agentB)
            .WithAutonomousMode(turnLimit: 10)
            .WithTerminationCondition(async conversation =>
            {
                await Task.Yield();
                return conversation.Any(m => m.Text == "response 3");
            })
            .Build();

        (_, List<ChatMessage>? result, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "go")]);

        Assert.Equal(3, callCount);
        Assert.NotNull(result);
    }

    [Fact]
    public async Task Handoffs_TerminationCondition_NotInvokedOnHandoffAsync()
    {
        // The termination condition is only evaluated when the agent did not request a handoff.
        // Verify a handoff occurs without consulting the predicate.

        bool predicateInvoked = false;

        var agentA = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", transferFuncName)]));
        }), name: "agentA");

        var agentB = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "B done"))),
            name: "agentB", description: "agent B");

        var workflow =
            AgentWorkflowBuilder.CreateHandoffBuilderWith(agentA)
            .WithHandoff(agentA, agentB)
            .WithTerminationCondition(_ =>
            {
                predicateInvoked = true;
                return true;
            })
            .Build();

        (string updateText, _, _, _) = await RunWorkflowAsync(workflow, [new ChatMessage(ChatRole.User, "go")]);

        // Only B's response should have ended the workflow; predicate evaluated on B (no further handoff).
        Assert.Equal("B done", updateText);
        Assert.True(predicateInvoked, "Predicate should have been invoked at least once (on the terminating agent).");
    }

    #endregion Termination Condition Tests

    #region Helper Types and Methods

    private sealed record WorkflowRunResult(string UpdateText, List<ChatMessage>? Result, CheckpointInfo? LastCheckpoint, List<RequestInfoEvent> PendingRequests);

    private static Task<WorkflowRunResult> RunWorkflowCheckpointedAsync(
        Workflow workflow, List<ChatMessage> input, ExecutionEnvironment executionEnvironment, CheckpointManager checkpointManager, CheckpointInfo? fromCheckpoint = null)
    {
        InProcessExecutionEnvironment environment = executionEnvironment.ToWorkflowExecutionEnvironment()
                                                                        .WithCheckpointing(checkpointManager);

        return RunWorkflowCheckpointedAsync(workflow, input, environment, fromCheckpoint);
    }

    private static Task<WorkflowRunResult> RunWorkflowCheckpointedAsync(
        Workflow workflow, ExternalResponse response, ExecutionEnvironment executionEnvironment, CheckpointManager checkpointManager, CheckpointInfo? fromCheckpoint = null)
    {
        InProcessExecutionEnvironment environment = executionEnvironment.ToWorkflowExecutionEnvironment()
                                                                        .WithCheckpointing(checkpointManager);

        return RunWorkflowCheckpointedAsync(workflow, response, environment, fromCheckpoint);
    }

    private static async Task<WorkflowRunResult> RunWorkflowCheckpointedAsync(
        Workflow workflow, List<ChatMessage> input, InProcessExecutionEnvironment environment, CheckpointInfo? fromCheckpoint = null)
    {
        await using StreamingRun run =
            fromCheckpoint != null ? await environment.ResumeStreamingAsync(workflow, fromCheckpoint)
                                   : await environment.OpenStreamingAsync(workflow);

        await run.TrySendMessageAsync(input);
        await run.TrySendMessageAsync(new TurnToken(emitEvents: true));

        return await ProcessWorkflowRunAsync(run);
    }

    private static async Task<WorkflowRunResult> RunWorkflowCheckpointedAsync(
        Workflow workflow, ExternalResponse response, InProcessExecutionEnvironment environment, CheckpointInfo? fromCheckpoint = null)
    {
        await using StreamingRun run =
            fromCheckpoint != null ? await environment.ResumeStreamingAsync(workflow, fromCheckpoint)
                                   : await environment.OpenStreamingAsync(workflow);

        await run.SendResponseAsync(response);

        return await ProcessWorkflowRunAsync(run);
    }

    private static async Task<WorkflowRunResult> ProcessWorkflowRunAsync(StreamingRun run)
    {
        StringBuilder sb = new();
        WorkflowOutputEvent? output = null;
        CheckpointInfo? lastCheckpoint = null;

        List<RequestInfoEvent> pendingRequests = [];

        await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: false).ConfigureAwait(false))
        {
            switch (evt)
            {
                case AgentResponseUpdateEvent responseUpdate:
                    sb.Append(responseUpdate.Data);
                    break;

                case RequestInfoEvent requestInfo:
                    pendingRequests.Add(requestInfo);
                    break;

                case WorkflowOutputEvent e:
                    output = e;
                    break;

                case WorkflowErrorEvent errorEvent:
                    Assert.Fail($"Workflow execution failed with error: {errorEvent.Exception}");
                    break;

                case SuperStepCompletedEvent stepCompleted:
                    lastCheckpoint = stepCompleted.CompletionInfo?.Checkpoint;
                    break;
            }
        }

        return new(sb.ToString(), output?.As<List<ChatMessage>>(), lastCheckpoint, pendingRequests);
    }

    private static Task<WorkflowRunResult> RunWorkflowAsync(
        Workflow workflow, List<ChatMessage> input, ExecutionEnvironment executionEnvironment = ExecutionEnvironment.InProcess_Lockstep)
        => RunWorkflowCheckpointedAsync(workflow, input, executionEnvironment.ToWorkflowExecutionEnvironment());

    private static Workflow CreateThreeAgentHandoffWorkflow()
    {
        var initialAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new TextContent("Routing to second agent"), new FunctionCallContent("call1", transferFuncName)]))
            {
                ResponseId = "response-initial",
            };
        }), name: "initialAgent");

        var secondAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
        {
            string? transferFuncName = options?.Tools?.FirstOrDefault(t => t.Name.StartsWith("handoff_to_", StringComparison.Ordinal))?.Name;
            Assert.NotNull(transferFuncName);
            return new(new ChatMessage(ChatRole.Assistant, [new TextContent("Routing to third agent"), new FunctionCallContent("call2", transferFuncName)]))
            {
                ResponseId = "response-second",
            };
        }), name: "secondAgent", description: "The second agent");

        var thirdAgent = new ChatClientAgent(new MockChatClient((messages, options) =>
            new(new ChatMessage(ChatRole.Assistant, "Hello from agent3") { MessageId = "message-third" })
            {
                ResponseId = "response-third",
            }),
            name: "thirdAgent",
            description: "The third agent");

        return AgentWorkflowBuilder.CreateHandoffBuilderWith(initialAgent)
            .WithHandoff(initialAgent, secondAgent)
            .WithHandoff(secondAgent, thirdAgent)
            .Build();
    }

    private static string[] GetMessageSequence(IEnumerable<ChatMessage> messages)
    {
        return messages.Select(message =>
        {
            FunctionCallContent? call = message.Contents.OfType<FunctionCallContent>().FirstOrDefault();
            if (call is not null)
            {
                return $"call:{call.CallId}";
            }

            FunctionResultContent? result = message.Contents.OfType<FunctionResultContent>().FirstOrDefault();
            return result is not null ? $"result:{result.CallId}" : $"text:{message.Text}";
        }).ToArray();
    }

    private sealed class CapturingAgent(string name, string description, string textToCapture) : AIAgent
    {
        public override string Name => name;
        public override string Description => description;
        public ChatMessage? MessageSeenDuringRun { get; private set; }
        public ChatRole? RoleSeenDuringRun { get; private set; }

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default)
            => new(new TestAgentSession());

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => new(new TestAgentSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => default;

        protected override Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, CancellationToken cancellationToken = default) =>
            throw new NotImplementedException();

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            await Task.Yield();

            this.MessageSeenDuringRun = messages.Single(m => m.Text == textToCapture);
            this.RoleSeenDuringRun = this.MessageSeenDuringRun.Role;

            yield return new AgentResponseUpdate(ChatRole.Assistant, "Done")
            {
                AuthorName = this.Name,
                MessageId = Guid.NewGuid().ToString("N"),
            };
        }
    }

    private sealed class TestAgentSession() : AgentSession();

    private sealed class DoubleEchoAgent(string name) : AIAgent
    {
        public override string Name => name;

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default)
            => new(new DoubleEchoAgentSession());

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => new(new DoubleEchoAgentSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => default;

        protected override Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, CancellationToken cancellationToken = default) =>
            throw new NotImplementedException();

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            await Task.Yield();

            var contents = messages.SelectMany(m => m.Contents).ToList();
            string id = Guid.NewGuid().ToString("N");
            yield return new AgentResponseUpdate(ChatRole.Assistant, this.Name) { AuthorName = this.Name, MessageId = id };
            yield return new AgentResponseUpdate(ChatRole.Assistant, contents) { AuthorName = this.Name, MessageId = id };
            yield return new AgentResponseUpdate(ChatRole.Assistant, contents) { AuthorName = this.Name, MessageId = id };
        }
    }

    private sealed class DoubleEchoAgentSession() : AgentSession();

    private sealed class MockChatClient(Func<IEnumerable<ChatMessage>, ChatOptions?, ChatResponse> responseFactory) : IChatClient
    {
        public Task<ChatResponse> GetResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default) =>
            Task.FromResult(responseFactory(messages, options));

        public async IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
            IEnumerable<ChatMessage> messages, ChatOptions? options = null, [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            foreach (var update in (await this.GetResponseAsync(messages, options, cancellationToken).ConfigureAwait(false)).ToChatResponseUpdates())
            {
                yield return update;
            }
        }

        public object? GetService(Type serviceType, object? serviceKey = null) => null;
        public void Dispose() { }
    }

    #endregion
}
