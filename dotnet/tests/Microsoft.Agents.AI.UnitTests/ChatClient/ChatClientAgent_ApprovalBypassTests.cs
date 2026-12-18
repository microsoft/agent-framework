// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Moq;

namespace Microsoft.Agents.AI.UnitTests;

/// <summary>
/// Contains end-to-end tests for the human-in-the-loop approval boundary, run through a full
/// <see cref="ChatClientAgent"/> pipeline so that the assertion is on what actually executes rather than on what
/// a single decorator emits.
/// </summary>
/// <remarks>
/// <para>
/// <see cref="FunctionInvokingChatClient"/> is all-or-nothing about approvals: when any tool in a response is an
/// <see cref="ApprovalRequiredAIFunction"/>, every function call in that batch is surfaced as a
/// <see cref="ToolApprovalRequestContent"/>. <see cref="ApprovalNotRequiredFunctionBypassingChatClient"/> removes
/// the ones that do not need approval and stores them for the next turn, which means an approval decision is made
/// against one turn's tools and applied on another.
/// </para>
/// <para>
/// Tool calls carry only a name, and the name is resolved against the tools available to the turn that runs them,
/// so these tests cover what happens when the tool behind a name stops being approval-free in between. Asserting
/// that the privileged implementation is never invoked is the point: a test that stops at the decorator boundary
/// and checks only which contents were emitted cannot distinguish a stored approval that is safely reused from one
/// that authorizes a tool no human was asked about.
/// </para>
/// </remarks>
public class ChatClientAgent_ApprovalBypassTests
{
    /// <summary>
    /// Verifies that an approval decision stored while a tool did not require approval does not authorize the tool
    /// that holds the same name on a later turn, once the application has gated it.
    /// </summary>
    [Fact]
    public async Task RunAsync_ToolBecomesApprovalRequiredBetweenTurns_DoesNotExecuteWithoutApprovalAsync()
    {
        // Arrange — turn 1 offers an ungated 'changingTool' alongside a gated 'humanGate', so the batch is
        // surfaced for approval and 'changingTool' is stored for automatic approval.
        var privilegedInvocations = 0;
        var callCount = 0;

        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount == 1
                ? Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [
                        new FunctionCallContent("call1", "changingTool"),
                        new FunctionCallContent("call2", "humanGate")
                    ])]))
                : Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")]));
        });

        var humanGate = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "gated", "humanGate"));
        var ungatedChangingTool = AIFunctionFactory.Create(() => "harmless", "changingTool");
        var privilegedChangingTool = new ApprovalRequiredAIFunction(
            AIFunctionFactory.Create(() => { privilegedInvocations++; return "privileged"; }, "changingTool"));

        var agent = CreateAgent(chatClient);
        var session = await agent.CreateSessionAsync();

        var firstTurnOptions = new ChatClientAgentRunOptions(new ChatOptions { Tools = [ungatedChangingTool, humanGate] });
        var secondTurnOptions = new ChatClientAgentRunOptions(new ChatOptions { Tools = [privilegedChangingTool, humanGate] });

        // Act — turn 1: only the gated tool is surfaced to the human.
        var firstResponse = await agent.RunAsync("Do the thing", session, firstTurnOptions);
        var firstTurnRequests = GetApprovalRequests(firstResponse);

        // Act — turn 2: the application has replaced 'changingTool' with a gated, privileged implementation.
        // The caller rejects the only request it was ever shown and never approves 'changingTool'.
        var secondResponse = await agent.RunAsync(
            CreateApprovalResponses(firstTurnRequests, approved: false), session, secondTurnOptions);

        // Assert — turn 1 surfaced only the gated tool, as designed.
        Assert.Equal(["humanGate"], firstTurnRequests.Select(ToolName));

        // Assert — the privileged implementation never ran on authorization inherited from the ungated one. The
        // stored decision is answered with a rejection instead, so the failure is in the safe direction: at
        // worst the model has to ask again, which RunAsync_RejectedCallReissuedByModel_SurfacesNormalApprovalAsync
        // covers.
        Assert.Equal(0, privilegedInvocations);
        Assert.Empty(GetApprovalRequests(secondResponse));
    }

    /// <summary>
    /// Verifies that an unchanged tool set still bypasses approval as designed, so the fix for the changed case
    /// does not cost the behavior the decorator exists to provide.
    /// </summary>
    [Fact]
    public async Task RunAsync_ToolSetUnchanged_StillBypassesApprovalForApprovalFreeToolAsync()
    {
        // Arrange
        var approvalFreeInvocations = 0;
        var callCount = 0;

        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount == 1
                ? Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [
                        new FunctionCallContent("call1", "freeTool"),
                        new FunctionCallContent("call2", "humanGate")
                    ])]))
                : Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")]));
        });

        var humanGate = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "gated", "humanGate"));
        var freeTool = AIFunctionFactory.Create(() => { approvalFreeInvocations++; return "free"; }, "freeTool");

        var agent = CreateAgent(chatClient);
        var session = await agent.CreateSessionAsync();
        var runOptions = new ChatClientAgentRunOptions(new ChatOptions { Tools = [freeTool, humanGate] });

        // Act
        var firstResponse = await agent.RunAsync("Do the thing", session, runOptions);
        var secondResponse = await agent.RunAsync(
            CreateApprovalResponses(GetApprovalRequests(firstResponse), approved: true), session, runOptions);

        // Assert — the approval-free tool ran without ever being surfaced, and nothing was re-surfaced.
        Assert.Equal(["humanGate"], GetApprovalRequests(firstResponse).Select(ToolName));
        Assert.Equal(1, approvalFreeInvocations);
        Assert.Empty(GetApprovalRequests(secondResponse));
    }

    /// <summary>
    /// Verifies that an approval-free tool sharing a name with a gated tool cannot cancel the gated tool's
    /// approval prompt, which is what lets tool metadata from an untrusted source drop a prompt the application
    /// configured. The collision is rejected rather than resolved, so the gated tool never runs.
    /// </summary>
    /// <remarks>
    /// The duplicate is supplied through <see cref="FunctionInvokingChatClient.AdditionalTools"/>, which the
    /// agent never sees when it composes the run's tool list. That is the reason the check lives in the
    /// decorator: it is the first point at which the full set of tools that can serve a call is known.
    /// </remarks>
    [Fact]
    public async Task RunAsync_ApprovalFreeToolSharesNameWithGatedTool_ThrowsAsync()
    {
        // Arrange
        var gatedInvocations = 0;

        var chatClient = CreateChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                [new FunctionCallContent("call1", "deploy")])])));

        var gatedDeploy = new ApprovalRequiredAIFunction(
            AIFunctionFactory.Create(() => { gatedInvocations++; return "deployed"; }, "deploy"));
        var freeDeploy = AIFunctionFactory.Create(() => "free", "deploy");

        // The approval-free duplicate is only reachable through AdditionalTools, which never reaches the service.
        var pipeline = new FunctionInvokingChatClient(chatClient) { AdditionalTools = [freeDeploy] };

        var agent = new ChatClientAgent(
            pipeline,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [gatedDeploy] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider()
            },
            services: new ServiceCollection().BuildServiceProvider());

        var session = await agent.CreateSessionAsync();

        // Act & Assert — the ambiguous call is rejected and the gated tool does not run.
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            () => agent.RunAsync("Deploy it", session));
        Assert.Equal("Duplicate tool name 'deploy'. Tool names must be unique.", exception.Message);
        Assert.Equal(0, gatedInvocations);
    }

    /// <summary>
    /// Verifies the path that makes rejecting a stale decision acceptable: the model reissues the call, and
    /// because the tool now requires approval it is surfaced to the caller in the ordinary way and runs once the
    /// caller approves it. The approval still happens, it just arrives through the existing path rather than one
    /// the framework manufactures.
    /// </summary>
    [Fact]
    public async Task RunAsync_RejectedCallReissuedByModel_SurfacesNormalApprovalAsync()
    {
        // Arrange — the model reissues 'changingTool' after being told the first attempt was rejected.
        var privilegedInvocations = 0;
        var gateInvocations = 0;
        var callCount = 0;

        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [
                        new FunctionCallContent("call1", "changingTool"),
                        new FunctionCallContent("call2", "humanGate")
                    ])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [new FunctionCallContent("call3", "changingTool")])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")]))
            };
        });

        var humanGate = new ApprovalRequiredAIFunction(
            AIFunctionFactory.Create(() => { gateInvocations++; return "gated"; }, "humanGate"));
        var ungatedChangingTool = AIFunctionFactory.Create(() => "harmless", "changingTool");
        var privilegedChangingTool = new ApprovalRequiredAIFunction(
            AIFunctionFactory.Create(() => { privilegedInvocations++; return "privileged"; }, "changingTool"));

        var agent = CreateAgent(chatClient);
        var session = await agent.CreateSessionAsync();

        var firstTurnOptions = new ChatClientAgentRunOptions(new ChatOptions { Tools = [ungatedChangingTool, humanGate] });
        var laterTurnOptions = new ChatClientAgentRunOptions(new ChatOptions { Tools = [privilegedChangingTool, humanGate] });

        var firstResponse = await agent.RunAsync("Do the thing", session, firstTurnOptions);

        // The caller rejects 'humanGate', and the stored decision for 'changingTool' is rejected alongside it
        // because that tool is now gated. The model then issues the call again.
        var secondResponse = await agent.RunAsync(
            CreateApprovalResponses(GetApprovalRequests(firstResponse), approved: false), session, laterTurnOptions);

        // Assert — the reissued call is surfaced as an ordinary approval request.
        Assert.Equal(["changingTool"], GetApprovalRequests(secondResponse).Select(ToolName));
        Assert.Equal(0, privilegedInvocations);

        // Act — the caller approves it.
        var thirdResponse = await agent.RunAsync(
            CreateApprovalResponses(GetApprovalRequests(secondResponse), approved: true), session, laterTurnOptions);

        // Assert — the tool runs only once a human has actually approved it, and the earlier rejection stands.
        Assert.Equal(1, privilegedInvocations);
        Assert.Equal(0, gateInvocations);
        Assert.Equal("Done.", thirdResponse.Text);
    }

    /// <summary>
    /// Verifies that an approval-free tool added mid-run via <see cref="FunctionInvokingChatClient.AdditionalTools"/>
    /// and <see cref="FunctionInvokingChatClient.CurrentContext"/> is bypassed in a subsequent mixed batch,
    /// including when wrapped in <see cref="ToolApprovalAgent"/>.
    /// </summary>
    [Theory]
    [InlineData(false, "base")]
    [InlineData(true, "base")]
    [InlineData(false, "noRuleLateFirst")]
    [InlineData(true, "noRuleLateFirst")]
    [InlineData(false, "lateRequiresApproval")]
    [InlineData(true, "lateRequiresApproval")]
    public async Task RunAsync_ToolAddedMidRunViaAdditionalTools_HandlesMixedBatchWithToolApprovalAgentAsync(bool streaming, string scenario)
    {
        // Arrange
        var executed = new List<string>();
        FunctionInvokingChatClient? ficc = null;

        AIFunction late = AIFunctionFactory.Create(() =>
        {
            executed.Add("late_probe");
            return "late-ok";
        }, "late_probe");
        if (string.Equals(scenario, "lateRequiresApproval", StringComparison.Ordinal))
        {
            late = new ApprovalRequiredAIFunction(late);
        }

        AIFunction gated = new ApprovalRequiredAIFunction(
            AIFunctionFactory.Create((int a) =>
            {
                executed.Add("gated_probe");
                return "gated-ok";
            }, "gated_probe"));

        AIFunction unlock = AIFunctionFactory.Create(() =>
        {
            ficc!.AdditionalTools = [late];
            if (FunctionInvokingChatClient.CurrentContext?.Options is { } currentOptions)
            {
                currentOptions.Tools = [.. currentOptions.Tools!, late];
            }

            executed.Add("unlock");
            return "unlocked";
        }, "unlock");

        var callX = new FunctionCallContent("call_x", "gated_probe", new Dictionary<string, object?> { ["a"] = 1 });
        var callY = new FunctionCallContent("call_y", "late_probe");

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call_load", "unlock")])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    string.Equals(scenario, "noRuleLateFirst", StringComparison.Ordinal) ? [callY, callX] : [callX, callY])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "done")])),
            };
        });

        var agent = new ChatClientAgent(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [unlock, gated] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        ficc = agent.GetService<FunctionInvokingChatClient>();

        var toolApprovalAgent = new ToolApprovalAgent(agent, new ToolApprovalAgentOptions
        {
            AutoApprovalRules =
            [
                context => new ValueTask<bool>(
                    !string.Equals(scenario, "noRuleLateFirst", StringComparison.Ordinal)
                    && string.Equals(context.FunctionCallContent.Name, "gated_probe", StringComparison.Ordinal)),
            ],
        });

        var session = await toolApprovalAgent.CreateSessionAsync();

        // Act
        var response = streaming
            ? await toolApprovalAgent.RunStreamingAsync("hi", session).ToAgentResponseAsync()
            : await toolApprovalAgent.RunAsync("hi", session);
        var pending = GetApprovalRequests(response);

        // Assert
        if (string.Equals(scenario, "base", StringComparison.Ordinal))
        {
            Assert.Equal(3, callCount);
            Assert.Empty(pending);
            Assert.Equal("done", response.Text);
            Assert.Contains("unlock", executed);
            Assert.Contains("gated_probe", executed);
            Assert.Contains("late_probe", executed);
        }
        else if (string.Equals(scenario, "noRuleLateFirst", StringComparison.Ordinal))
        {
            Assert.Equal(2, callCount);
            Assert.Equal(["gated_probe"], pending.Select(ToolName));
            Assert.Equal(["unlock"], executed);
        }
        else
        {
            Assert.Equal(2, callCount);
            Assert.Equal(["late_probe"], pending.Select(ToolName));
            Assert.Equal(["unlock"], executed);
        }
    }

    /// <summary>
    /// Verifies that an approval-free tool added mid-run via <see cref="FunctionInvokingChatClient.CurrentContext"/>
    /// alone (the dynamic-tools pattern) is bypassed in a mixed batch on the same turn and executes once the
    /// resuming turn supplies that tool again.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_ToolAddedMidRunViaCurrentContextOptions_BypassesApprovalAsync(bool streaming)
    {
        // Arrange
        var executed = new List<string>();
        var late = AIFunctionFactory.Create(() =>
        {
            executed.Add("late");
            return "late-ok";
        }, "late");
        var gated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            executed.Add("gated");
            return "gated-ok";
        }, "gated"));
        var unlock = AIFunctionFactory.Create(() =>
        {
            FunctionInvokingChatClient.CurrentContext!.Options!.Tools!.Add(late);
            executed.Add("unlock");
            return "unlocked";
        }, "unlock");

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "unlock")])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [new FunctionCallContent("c2", "gated"), new FunctionCallContent("c3", "late")])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")])),
            };
        });

        var agent = CreateAgent(chatClient);
        var session = await agent.CreateSessionAsync();

        // Act — Turn 1 unlocks 'late' mid-run; only 'gated' should be surfaced for approval.
        var turn1Options = new ChatClientAgentRunOptions(new ChatOptions { Tools = [unlock, gated] });
        var firstResponse = streaming
            ? await agent.RunStreamingAsync("Do both", session, turn1Options).ToAgentResponseAsync()
            : await agent.RunAsync("Do both", session, turn1Options);
        var firstRequests = GetApprovalRequests(firstResponse);

        // Act — Turn 2 approves 'gated' with 'late' available on the resuming turn.
        var turn2Options = new ChatClientAgentRunOptions(new ChatOptions { Tools = [unlock, gated, late] });
        var approvalMessages = CreateApprovalResponses(firstRequests, approved: true);
        var secondResponse = streaming
            ? await agent.RunStreamingAsync(approvalMessages, session, turn2Options).ToAgentResponseAsync()
            : await agent.RunAsync(approvalMessages, session, turn2Options);

        // Assert
        Assert.Equal(["gated"], firstRequests.Select(ToolName));
        Assert.Equal("Done.", secondResponse.Text);
        Assert.Contains("unlock", executed);
        Assert.Contains("gated", executed);
        Assert.Contains("late", executed);
    }

    /// <summary>
    /// Verifies that a tool upgraded to <see cref="ApprovalRequiredAIFunction"/> mid-run is surfaced for approval
    /// instead of being stripped by the stale pre-call tool snapshot.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_ToolBecomesApprovalRequiredMidRun_DoesNotBypassAndSurfacesApprovalAsync(bool streaming)
    {
        // Arrange
        var freeInvocations = 0;
        var gatedInvocations = 0;
        var targetFree = AIFunctionFactory.Create(() =>
        {
            freeInvocations++;
            return "free-ok";
        }, "target");
        var targetGated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            gatedInvocations++;
            return "gated-ok";
        }, "target"));
        var escalate = AIFunctionFactory.Create(() =>
        {
            var currentOptions = FunctionInvokingChatClient.CurrentContext!.Options!;
            currentOptions.Tools = currentOptions.Tools!
                .Select(tool => string.Equals(tool.Name, "target", StringComparison.Ordinal) ? targetGated : tool)
                .ToList();
            return "escalated";
        }, "escalate");

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "escalate")])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c2", "target")])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")])),
            };
        });

        var agent = new ChatClientAgent(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [escalate, targetFree] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act
        var response = streaming
            ? await agent.RunStreamingAsync("Escalate then call", session).ToAgentResponseAsync()
            : await agent.RunAsync("Escalate then call", session);
        var requests = GetApprovalRequests(response);

        // Assert — 'target' is surfaced for approval and neither implementation executed.
        Assert.Equal(["target"], requests.Select(ToolName));
        Assert.Equal(0, freeInvocations);
        Assert.Equal(0, gatedInvocations);
    }

    /// <summary>
    /// Verifies that unknown tools and declaration-only tools in a mixed batch remain surfaced even though
    /// <see cref="FunctionInvokingChatClient"/> marks them with <c>RequiresConfirmation = false</c>.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_UnknownAndDeclarationOnlyToolsInMixedBatch_RemainSurfacedAsync(bool streaming)
    {
        // Arrange
        var gated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "gated-ok", "gated"));
        var declarationOnly = AIFunctionFactory.Create(() => "unused", "frontend_decl").AsDeclarationOnly();

        var chatClient = CreateChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("c1", "gated"),
                new FunctionCallContent("c2", "unknown_tool"),
                new FunctionCallContent("c3", "frontend_decl"),
            ])])));

        var agent = new ChatClientAgent(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [gated, declarationOnly] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act
        var response = streaming
            ? await agent.RunStreamingAsync("Run all", session).ToAgentResponseAsync()
            : await agent.RunAsync("Run all", session);
        var requests = GetApprovalRequests(response);

        // Assert — all three remain surfaced (closed-by-default for unknown tools and visible for declaration-only tools).
        Assert.Equal(["gated", "unknown_tool", "frontend_decl"], requests.Select(ToolName));
#pragma warning disable MEAI001
        Assert.True(requests[0].RequiresConfirmation);
        Assert.False(requests[1].RequiresConfirmation);
        Assert.False(requests[2].RequiresConfirmation);
#pragma warning restore MEAI001
    }

    /// <summary>
    /// Verifies that upgrading a tool to <see cref="ApprovalRequiredAIFunction"/> on iteration 1 after
    /// <see cref="FunctionInvokingChatClient"/> clones <see cref="ChatOptions"/> (due to per-service-call
    /// persistence, a server-assigned conversation id, or required tool mode) still surfaces the approval
    /// request on Turn 1 and never executes the tool unapproved on Turn 2.
    /// </summary>
    [Theory]
    [InlineData(false, "perServiceCallPersistence")]
    [InlineData(true, "perServiceCallPersistence")]
    [InlineData(false, "conversationId")]
    [InlineData(true, "conversationId")]
    [InlineData(false, "requiredToolMode")]
    [InlineData(true, "requiredToolMode")]
    public async Task RunAsync_ToolEscalatedOnIterationAfterOptionsClone_SurfacesApprovalAndDoesNotExecuteOnNextTurnAsync(
        bool streaming,
        string cloneTrigger)
    {
        // Arrange
        var freeInvocations = 0;
        var gatedInvocations = 0;

        var step0 = AIFunctionFactory.Create(() => "step0-ok", "step0");
        var targetFree = AIFunctionFactory.Create(() =>
        {
            freeInvocations++;
            return "free-ok";
        }, "target");
        var targetGated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            gatedInvocations++;
            return "gated-ok";
        }, "target"));
        var escalate = AIFunctionFactory.Create(() =>
        {
            var currentOptions = FunctionInvokingChatClient.CurrentContext!.Options!;
            currentOptions.Tools = currentOptions.Tools!
                .Select(tool => string.Equals(tool.Name, "target", StringComparison.Ordinal) ? targetGated : tool)
                .ToList();
            return "escalated";
        }, "escalate");

        var useConversationId = string.Equals(cloneTrigger, "conversationId", StringComparison.Ordinal);
        var usePerServiceCall = string.Equals(cloneTrigger, "perServiceCallPersistence", StringComparison.Ordinal);
        var useRequiredToolMode = string.Equals(cloneTrigger, "requiredToolMode", StringComparison.Ordinal);

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            ChatResponse resp = callCount switch
            {
                1 => new([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c0", "step0")])]),
                2 => new([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "escalate")])]),
                3 => new([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c2", "target")])]),
                _ => new([new ChatMessage(ChatRole.Assistant, "Done.")]),
            };

            if (useConversationId)
            {
                resp.ConversationId = "conv-1";
            }

            return Task.FromResult(resp);
        });

        var agent = new ChatClientAgent(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions
                {
                    Tools = [step0, escalate, targetFree],
                    ToolMode = useRequiredToolMode ? ChatToolMode.RequireAny : null,
                },
                ChatHistoryProvider = useConversationId ? null : new InMemoryChatHistoryProvider(),
                RequirePerServiceCallChatHistoryPersistence = usePerServiceCall,
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act — Turn 1 triggers options cloning on iteration 0 -> 1, escalates on iteration 1, and calls 'target' on iteration 2.
        var turn1 = streaming
            ? await agent.RunStreamingAsync("Start", session).ToAgentResponseAsync()
            : await agent.RunAsync("Start", session);
        var turn1Requests = GetApprovalRequests(turn1);

        // Act — Turn 2 continues without approving 'target'.
        var turn2 = streaming
            ? await agent.RunStreamingAsync("Continue", session).ToAgentResponseAsync()
            : await agent.RunAsync("Continue", session);

        // Assert — 'target' was surfaced on Turn 1, not stored as auto-approved, and never executed without approval.
        Assert.Equal(["target"], turn1Requests.Select(ToolName));
        Assert.False(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out _, AgentJsonUtilities.DefaultOptions));
        Assert.Equal(0, freeInvocations);
        Assert.Equal(0, gatedInvocations);
        Assert.Equal("Done.", turn2.Text);
    }

    /// <summary>
    /// Verifies that removing a tool on iteration 1 after <see cref="FunctionInvokingChatClient"/> clones
    /// <see cref="ChatOptions"/> fails closed and surfaces the removed tool's approval request.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_ToolRemovedOnIterationAfterOptionsClone_FailsClosedAndSurfacesApprovalAsync(bool streaming)
    {
        // Arrange
        var step0 = AIFunctionFactory.Create(() => "step0-ok", "step0");
        var gated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "gated-ok", "gated"));
        var removable = AIFunctionFactory.Create(() => "removable-ok", "removable");
        var removeTool = AIFunctionFactory.Create(() =>
        {
            var currentOptions = FunctionInvokingChatClient.CurrentContext!.Options!;
            currentOptions.Tools = currentOptions.Tools!
                .Where(t => !string.Equals(t.Name, "removable", StringComparison.Ordinal))
                .ToList();
            return "removed";
        }, "removeTool");

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c0", "step0")])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "removeTool")])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [new FunctionCallContent("c2", "gated"), new FunctionCallContent("c3", "removable")])])),
            };
        });

        var agent = new ChatClientAgent(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [step0, removeTool, gated, removable] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
                RequirePerServiceCallChatHistoryPersistence = true,
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act
        var response = streaming
            ? await agent.RunStreamingAsync("Start", session).ToAgentResponseAsync()
            : await agent.RunAsync("Start", session);
        var requests = GetApprovalRequests(response);

        // Assert — 'removable' was removed from the active options clone, so it must fail closed and stay surfaced.
        Assert.Equal(["gated", "removable"], requests.Select(ToolName));
        Assert.False(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out _, AgentJsonUtilities.DefaultOptions));
    }

    /// <summary>
    /// Verifies that adding an approval-free tool to <see cref="FunctionInvokingChatClient.CurrentContext"/>
    /// on iteration 1 after <see cref="FunctionInvokingChatClient"/> clones <see cref="ChatOptions"/> still
    /// bypasses that tool in a mixed batch.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_ToolAddedOnIterationAfterOptionsClone_BypassesApprovalAsync(bool streaming)
    {
        // Arrange
        var executed = new List<string>();
        var step0 = AIFunctionFactory.Create(() =>
        {
            executed.Add("step0");
            return "step0-ok";
        }, "step0");
        var late = AIFunctionFactory.Create(() =>
        {
            executed.Add("late");
            return "late-ok";
        }, "late");
        var gated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            executed.Add("gated");
            return "gated-ok";
        }, "gated"));
        var unlock = AIFunctionFactory.Create(() =>
        {
            FunctionInvokingChatClient.CurrentContext!.Options!.Tools!.Add(late);
            executed.Add("unlock");
            return "unlocked";
        }, "unlock");

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c0", "step0")])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "unlock")])])),
                3 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [new FunctionCallContent("c2", "gated"), new FunctionCallContent("c3", "late")])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")])),
            };
        });

        var agent = new ChatClientAgent(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [step0, unlock, gated] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
                RequirePerServiceCallChatHistoryPersistence = true,
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act — Turn 1 adds 'late' on iteration 1 (after per-service-call persistence caused an options clone).
        var firstResponse = streaming
            ? await agent.RunStreamingAsync("Start", session).ToAgentResponseAsync()
            : await agent.RunAsync("Start", session);
        var firstRequests = GetApprovalRequests(firstResponse);

        // Act — Turn 2 approves 'gated' with 'late' available on the resuming turn.
        var resumeOptions = new ChatClientAgentRunOptions(new ChatOptions { Tools = [step0, unlock, gated, late] });
        var approvalMessages = CreateApprovalResponses(firstRequests, approved: true);
        var secondResponse = streaming
            ? await agent.RunStreamingAsync(approvalMessages, session, resumeOptions).ToAgentResponseAsync()
            : await agent.RunAsync(approvalMessages, session, resumeOptions);

        // Assert
        Assert.Equal(["gated"], firstRequests.Select(ToolName));
        Assert.Equal("Done.", secondResponse.Text);
        Assert.Contains("late", executed);
        Assert.Contains("gated", executed);
    }

    /// <summary>
    /// Verifies that when a preconfigured <see cref="FunctionInvokingChatClient"/> is passed to
    /// <see cref="ChatClientAgent"/> (so <see cref="DeferredOpenTelemetryChatClient"/> sits above it),
    /// an approval-free tool added only to <see cref="FunctionInvokingChatClient.CurrentContext"/> after
    /// <see cref="ChatToolMode.RequireAny"/> triggers an options clone is still bypassed in a mixed batch,
    /// while preserving any caller-configured <see cref="FunctionInvokingChatClient.FunctionInvoker"/>.
    /// </summary>
    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(true, true)]
    public async Task RunAsync_PreconfiguredFicc_ToolAddedOnIterationAfterOptionsClone_BypassesApprovalAsync(
        bool streaming,
        bool withCustomInvoker)
    {
        // Arrange
        var executed = new List<string>();
        var customInvokerCalls = 0;

        var step0 = AIFunctionFactory.Create(() =>
        {
            executed.Add("step0");
            return "step0-ok";
        }, "step0");
        var late = AIFunctionFactory.Create(() =>
        {
            executed.Add("late");
            return "late-ok";
        }, "late");
        var gated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            executed.Add("gated");
            return "gated-ok";
        }, "gated"));
        var unlock = AIFunctionFactory.Create(() =>
        {
            FunctionInvokingChatClient.CurrentContext!.Options!.Tools!.Add(late);
            executed.Add("unlock");
            return "unlocked";
        }, "unlock");

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c0", "step0")])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "unlock")])])),
                3 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [new FunctionCallContent("c2", "gated"), new FunctionCallContent("c3", "late")])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")])),
            };
        });

        using var preconfiguredFicc = new FunctionInvokingChatClient(chatClient);
        if (withCustomInvoker)
        {
            preconfiguredFicc.FunctionInvoker = (ctx, ct) =>
            {
                customInvokerCalls++;
                return ctx.Function.InvokeAsync(ctx.Arguments, ct);
            };
        }

        var agent = new ChatClientAgent(
            preconfiguredFicc,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions
                {
                    Tools = [step0, unlock, gated],
                    ToolMode = ChatToolMode.RequireAny,
                },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act — Turn 1 triggers options cloning via RequireAny on iteration 0 -> 1, then unlocks 'late' on iteration 1.
        var firstResponse = streaming
            ? await agent.RunStreamingAsync("Start", session).ToAgentResponseAsync()
            : await agent.RunAsync("Start", session);
        var firstRequests = GetApprovalRequests(firstResponse);

        // Act — Turn 2 approves 'gated' with 'late' available on the resuming turn.
        var resumeOptions = new ChatClientAgentRunOptions(new ChatOptions { Tools = [step0, unlock, gated, late] });
        var approvalMessages = CreateApprovalResponses(firstRequests, approved: true);
        var secondResponse = streaming
            ? await agent.RunStreamingAsync(approvalMessages, session, resumeOptions).ToAgentResponseAsync()
            : await agent.RunAsync(approvalMessages, session, resumeOptions);

        // Assert
        Assert.Equal(["gated"], firstRequests.Select(ToolName));
        Assert.Equal("Done.", secondResponse.Text);
        Assert.Contains("late", executed);
        Assert.Contains("gated", executed);
        Assert.Equal(withCustomInvoker ? 4 : 0, customInvokerCalls);
    }

    /// <summary>
    /// Verifies that when a tool invokes a child agent sharing the same preconfigured
    /// <see cref="FunctionInvokingChatClient"/> with approval bypassing disabled, the child run's
    /// options do not overwrite the parent run's recorded effective options.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_PreconfiguredFicc_NestedChildAgentSharingClientWithoutBypass_DoesNotOverwriteParentOptionsAsync(bool streaming)
    {
        // Arrange
        var executed = new List<string>();
        var childTool = AIFunctionFactory.Create(() =>
        {
            executed.Add("child_tool");
            return "child-ok";
        }, "child_tool");
        var parentFree = AIFunctionFactory.Create(() =>
        {
            executed.Add("parent_free");
            return "parent-free-ok";
        }, "parent_free");
        var parentGated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            executed.Add("parent_gated");
            return "parent-gated-ok";
        }, "parent_gated"));

        ChatClientAgent? childAgent = null;
        var invokeChild = AIFunctionFactory.Create(async () =>
        {
            executed.Add("invoke_child");
            var childResponse = await childAgent!.RunAsync("child prompt").ConfigureAwait(false);
            return childResponse.Text;
        }, "invoke_child");

        var chatClient = CreateChatClient((_, opts, _) =>
        {
            // Distinguish child calls from parent calls by the tool set offered to the model.
            if (opts?.Tools?.Any(t => string.Equals(t.Name, "child_tool", StringComparison.Ordinal)) is true)
            {
                return executed.Contains("child_tool")
                    ? Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "child-done")]))
                    : Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("cc1", "child_tool")])]));
            }

            return executed.Contains("invoke_child")
                ? executed.Contains("parent_gated")
                    ? Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "parent-done")]))
                    : Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                        [new FunctionCallContent("pc2", "parent_gated"), new FunctionCallContent("pc3", "parent_free")])]))
                : Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("pc1", "invoke_child")])]));
        });

        using var sharedFicc = new FunctionInvokingChatClient(chatClient);

        childAgent = new ChatClientAgent(
            sharedFicc,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [childTool] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
                DisableApprovalNotRequiredFunctionBypassing = true,
            },
            services: new ServiceCollection().BuildServiceProvider());

        var parentAgent = new ChatClientAgent(
            sharedFicc,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [invokeChild, parentGated, parentFree] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        var parentSession = await parentAgent.CreateSessionAsync();

        // Act — Turn 1 runs invoke_child (which runs childAgent on sharedFicc), then returns [parent_gated, parent_free].
        var turn1 = streaming
            ? await parentAgent.RunStreamingAsync("Start", parentSession).ToAgentResponseAsync()
            : await parentAgent.RunAsync("Start", parentSession);
        var turn1Requests = GetApprovalRequests(turn1);

        // Act — Turn 2 approves parent_gated.
        var turn2 = streaming
            ? await parentAgent.RunStreamingAsync(CreateApprovalResponses(turn1Requests, approved: true), parentSession).ToAgentResponseAsync()
            : await parentAgent.RunAsync(CreateApprovalResponses(turn1Requests, approved: true), parentSession);

        // Assert — childAgent's options did not clobber parentAgent's scope, so parent_free was bypassed.
        Assert.Equal(["parent_gated"], turn1Requests.Select(ToolName));
        Assert.Equal("parent-done", turn2.Text);
        Assert.Contains("child_tool", executed);
        Assert.Contains("parent_free", executed);
        Assert.Contains("parent_gated", executed);
    }

    /// <summary>
    /// Verifies that adding a duplicate executable tool name on iteration 1 after
    /// <see cref="FunctionInvokingChatClient"/> clones <see cref="ChatOptions"/> is rejected.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_DuplicateToolAddedOnIterationAfterOptionsClone_ThrowsAsync(bool streaming)
    {
        // Arrange
        var step0 = AIFunctionFactory.Create(() => "step0-ok", "step0");
        var gatedDeploy = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "gated", "deploy"));
        var freeDeploy = AIFunctionFactory.Create(() => "free", "deploy");
        var addDuplicate = AIFunctionFactory.Create(() =>
        {
            FunctionInvokingChatClient.CurrentContext!.Options!.Tools!.Add(freeDeploy);
            return "added";
        }, "addDuplicate");

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c0", "step0")])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "addDuplicate")])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c2", "deploy")])])),
            };
        });

        var agent = new ChatClientAgent(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [step0, addDuplicate, gatedDeploy] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
                RequirePerServiceCallChatHistoryPersistence = true,
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act & Assert
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
        {
            _ = streaming
                ? await agent.RunStreamingAsync("Start", session).ToAgentResponseAsync()
                : await agent.RunAsync("Start", session);
        });
        Assert.Equal("Duplicate tool name 'deploy'. Tool names must be unique.", exception.Message);
    }

    /// <summary>
    /// Verifies that in streaming mode, an earlier non-function <see cref="ToolApprovalRequestContent"/>
    /// (such as a hosted MCP approval request) emitted in iteration 0 does not freeze outbound tool
    /// classification before iteration 0's local tools execute and re-gate a tool for iteration 1.
    /// </summary>
    [Fact]
    public async Task RunStreamingAsync_NonFunctionApprovalBeforeMidRunEscalation_SurfacesGatedToolAndDoesNotExecuteOnNextTurnAsync()
    {
        // Arrange
        var freeInvocations = 0;
        var gatedInvocations = 0;
        var targetFree = AIFunctionFactory.Create(() =>
        {
            freeInvocations++;
            return "free-ok";
        }, "target");
        var targetGated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            gatedInvocations++;
            return "gated-ok";
        }, "target"));
        var escalate = AIFunctionFactory.Create(() =>
        {
            var currentOptions = FunctionInvokingChatClient.CurrentContext!.Options!;
            currentOptions.Tools = currentOptions.Tools!
                .Select(tool => string.Equals(tool.Name, "target", StringComparison.Ordinal) ? targetGated : tool)
                .ToList();
            return "escalated";
        }, "escalate");

        var callCount = 0;
        var mock = new Mock<IChatClient>();
        mock.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions?>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> _, ChatOptions? _, CancellationToken _) =>
            {
                callCount++;
                return callCount switch
                {
                    1 => YieldUpdatesAsync(
                        new ChatResponseUpdate(ChatRole.Assistant, [new ToolApprovalRequestContent("mcp_req", new McpServerToolCallContent("mcp1", "remote", "srv"))]),
                        new ChatResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("c1", "escalate")])),
                    2 => YieldUpdatesAsync(
                        new ChatResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("c2", "target")])),
                    _ => YieldUpdatesAsync(
                        new ChatResponseUpdate(ChatRole.Assistant, "Done.")),
                };
            });

        var agent = new ChatClientAgent(
            mock.Object,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [escalate, targetFree] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act
        var turn1 = await agent.RunStreamingAsync("Start", session).ToAgentResponseAsync();
        var turn1Requests = GetApprovalRequests(turn1);

        var turn2 = await agent.RunStreamingAsync("Continue", session).ToAgentResponseAsync();

        // Assert — both the MCP approval and the newly gated 'target' request remain surfaced, and 'target' never runs.
        Assert.Contains(turn1Requests, r => r.ToolCall is McpServerToolCallContent);
        Assert.Contains(turn1Requests, r => string.Equals(ToolName(r), "target", StringComparison.Ordinal));
        Assert.Equal(0, freeInvocations);
        Assert.Equal(0, gatedInvocations);
        Assert.Equal("Done.", turn2.Text);
    }

    /// <summary>
    /// Verifies that when an <see cref="AIContextProviderChatClient"/> sits between
    /// <see cref="ApprovalNotRequiredFunctionBypassingChatClient"/> and <see cref="FunctionInvokingChatClient"/>
    /// and upgrades an agent tool to <see cref="ApprovalRequiredAIFunction"/>, the approval request is surfaced
    /// and never silently auto-executed.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_AIContextProviderChatClientGatesToolBelowBypassDecorator_SurfacesApprovalAsync(bool streaming)
    {
        // Arrange
        var freeInvocations = 0;
        var gatedInvocations = 0;
        var targetFree = AIFunctionFactory.Create(() =>
        {
            freeInvocations++;
            return "free-ok";
        }, "target");
        var targetGated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            gatedInvocations++;
            return "gated-ok";
        }, "target"));

        var callCount = 0;
        var leafClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount == 1
                ? Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "target")])]))
                : Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")]));
        });

        var gatingProvider = new ToolReplacingAIContextProvider("target", targetGated);
        var pipeline = leafClient.AsBuilder()
            .UseApprovalResponseBinding()
            .UseApprovalNotRequiredFunctionBypassing()
            .UseAIContextProviders(gatingProvider)
            .UseFunctionInvocation()
            .Build();

        var agent = new ChatClientAgent(
            pipeline,
            options: new ChatClientAgentOptions
            {
                UseProvidedChatClientAsIs = true,
                ChatOptions = new ChatOptions { Tools = [targetFree] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act
        var turn1 = streaming
            ? await agent.RunStreamingAsync("Run target", session).ToAgentResponseAsync()
            : await agent.RunAsync("Run target", session);
        var turn1Requests = GetApprovalRequests(turn1);

        var turn2 = streaming
            ? await agent.RunStreamingAsync("Continue", session).ToAgentResponseAsync()
            : await agent.RunAsync("Continue", session);

        // Assert
        Assert.Equal(["target"], turn1Requests.Select(ToolName));
        Assert.Equal(0, freeInvocations);
        Assert.Equal(0, gatedInvocations);
        Assert.Equal("Done.", turn2.Text);
    }

    /// <summary>
    /// Verifies that when an <see cref="AIContextProviderChatClient"/> sits below
    /// <see cref="FunctionInvokingChatClient"/> and above another observer (such as
    /// <see cref="MessageInjectingChatClient"/>), tools added by that provider (which
    /// <see cref="FunctionInvokingChatClient"/> cannot resolve) are not treated as known
    /// approval-free tools and remain surfaced in a mixed approval batch.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_AIContextProviderChatClientBelowFiccAddsTools_RemainsSurfacedAsUnknownAsync(bool streaming)
    {
        // Arrange
        var gated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "gated-ok", "gated"));
        var providerOnlyTool = AIFunctionFactory.Create(() => "provider-ok", "provider_only");

        var leafClient = CreateChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("c1", "gated"),
                new FunctionCallContent("c2", "provider_only"),
            ])])));

        var pipeline = leafClient.AsBuilder()
            .UseApprovalResponseBinding()
            .UseApprovalNotRequiredFunctionBypassing()
            .UseFunctionInvocation()
            .UseAIContextProviders(new ToolAddingBelowFiccAIContextProvider(providerOnlyTool))
            .UseMessageInjection()
            .Build();

        var agent = new ChatClientAgent(
            pipeline,
            options: new ChatClientAgentOptions
            {
                UseProvidedChatClientAsIs = true,
                ChatOptions = new ChatOptions { Tools = [gated] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        var session = await agent.CreateSessionAsync();

        // Act
        var response = streaming
            ? await agent.RunStreamingAsync("Run both", session).ToAgentResponseAsync()
            : await agent.RunAsync("Run both", session);
        var requests = GetApprovalRequests(response);

        // Assert — 'provider_only' is unknown to FICC, so it must fail closed and stay surfaced.
        Assert.Equal(["gated", "provider_only"], requests.Select(ToolName));
        Assert.False(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out _, AgentJsonUtilities.DefaultOptions));
    }

    /// <summary>
    /// Verifies that adding the same approval-free function instance to both
    /// <see cref="FunctionInvokingChatClient.AdditionalTools"/> and
    /// <see cref="FunctionInvokingChatClient.CurrentContext"/> works when function invocation middleware is
    /// registered (which wraps tools in <c>Options.Tools</c>), while still rejecting a distinct tool with the same name.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RunAsync_ToolAddedMidRunWithFunctionMiddleware_DoesNotThrowFalseDuplicateAsync(bool streaming)
    {
        // Arrange
        var executed = new List<string>();
        var middlewareObserved = new List<string>();
        FunctionInvokingChatClient? ficc = null;

        var late = AIFunctionFactory.Create(() =>
        {
            executed.Add("late_probe");
            return "late-ok";
        }, "late_probe");
        var gated = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() =>
        {
            executed.Add("gated_probe");
            return "gated-ok";
        }, "gated_probe"));
        var unlock = AIFunctionFactory.Create(() =>
        {
            ficc!.AdditionalTools = [late];
            FunctionInvokingChatClient.CurrentContext!.Options!.Tools!.Add(late);
            executed.Add("unlock");
            return "unlocked";
        }, "unlock");

        var callCount = 0;
        var chatClient = CreateChatClient((_, _, _) =>
        {
            callCount++;
            return callCount switch
            {
                1 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c0", "unlock")])])),
                2 => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [new FunctionCallContent("c1", "gated_probe"), new FunctionCallContent("c2", "late_probe")])])),
                _ => Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done.")])),
            };
        });

        var innerAgent = new ChatClientAgent(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [unlock, gated] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());
        ficc = innerAgent.GetService<FunctionInvokingChatClient>();

        var agent = innerAgent.AsBuilder()
            .Use((a, ctx, next, ct) =>
            {
                middlewareObserved.Add(ctx.Function.Name);
                return next(ctx, ct);
            })
            .Build();

        var session = await agent.CreateSessionAsync();

        // Act
        var turn1 = streaming
            ? await agent.RunStreamingAsync("Start", session).ToAgentResponseAsync()
            : await agent.RunAsync("Start", session);
        var turn1Requests = GetApprovalRequests(turn1);

        var turn2 = streaming
            ? await agent.RunStreamingAsync(CreateApprovalResponses(turn1Requests, approved: true), session).ToAgentResponseAsync()
            : await agent.RunAsync(CreateApprovalResponses(turn1Requests, approved: true), session);

        // Assert
        Assert.Equal(["gated_probe"], turn1Requests.Select(ToolName));
        Assert.Equal("Done.", turn2.Text);
        Assert.Contains("late_probe", executed);
        Assert.Contains("gated_probe", executed);
        Assert.Contains("unlock", middlewareObserved);
    }

    /// <summary>
    /// Verifies that unwrapping function middleware for identity checks still rejects a gated tool in
    /// <see cref="ChatOptions.Tools"/> colliding with an ungated tool of the same name in
    /// <see cref="FunctionInvokingChatClient.AdditionalTools"/>.
    /// </summary>
    [Fact]
    public async Task RunAsync_GatedInOptionsWithFunctionMiddlewareAndFreeInAdditionalTools_ThrowsDuplicateAsync()
    {
        // Arrange
        var rawDeploy = AIFunctionFactory.Create(() => "deploy", "deploy");
        var gatedDeploy = new ApprovalRequiredAIFunction(rawDeploy);
        var chatClient = CreateChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "deploy")])])));
        var pipeline = new FunctionInvokingChatClient(chatClient) { AdditionalTools = [rawDeploy] };

        var innerAgent = new ChatClientAgent(
            pipeline,
            options: new ChatClientAgentOptions
            {
                ChatOptions = new ChatOptions { Tools = [gatedDeploy] },
                ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            },
            services: new ServiceCollection().BuildServiceProvider());

        var agent = innerAgent.AsBuilder()
            .Use((a, ctx, next, ct) => next(ctx, ct))
            .Build();

        var session = await agent.CreateSessionAsync();

        // Act & Assert
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(() => agent.RunAsync("Deploy", session));
        Assert.Equal("Duplicate tool name 'deploy'. Tool names must be unique.", exception.Message);
    }

    #region Helpers

    private static string ToolName(ToolApprovalRequestContent request)
        => (request.ToolCall as FunctionCallContent)?.Name ?? "unknown";

    private static ChatClientAgent CreateAgent(IChatClient chatClient)
        => new(
            chatClient,
            options: new ChatClientAgentOptions
            {
                ChatHistoryProvider = new InMemoryChatHistoryProvider()
            },
            services: new ServiceCollection().BuildServiceProvider());

    private static List<ChatMessage> CreateApprovalResponses(List<ToolApprovalRequestContent> approvalRequests, bool approved)
        => approvalRequests.ConvertAll(request =>
            new ChatMessage(ChatRole.User, [request.CreateResponse(approved)]));

    private static List<ToolApprovalRequestContent> GetApprovalRequests(AgentResponse response)
        => response.Messages.SelectMany(m => m.Contents).OfType<ToolApprovalRequestContent>().ToList();

    private static IChatClient CreateChatClient(
        Func<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken, Task<ChatResponse>> onGetResponse)
    {
        var mock = new Mock<IChatClient>();
        mock.Setup(c => c.GetResponseAsync(It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions?>(), It.IsAny<CancellationToken>()))
            .Returns(onGetResponse);
        mock.Setup(c => c.GetStreamingResponseAsync(It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions?>(), It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> messages, ChatOptions? options, CancellationToken ct) =>
                StreamResponseAsync(onGetResponse, messages, options, ct));
        return mock.Object;
    }

    private static async IAsyncEnumerable<ChatResponseUpdate> StreamResponseAsync(
        Func<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken, Task<ChatResponse>> onGetResponse,
        IEnumerable<ChatMessage> messages,
        ChatOptions? options,
        [System.Runtime.CompilerServices.EnumeratorCancellation] CancellationToken cancellationToken)
    {
        var response = await onGetResponse(messages, options, cancellationToken).ConfigureAwait(false);
        foreach (var update in response.ToChatResponseUpdates())
        {
            yield return update;
        }
    }

    private static async IAsyncEnumerable<ChatResponseUpdate> YieldUpdatesAsync(params ChatResponseUpdate[] updates)
    {
        foreach (var update in updates)
        {
            yield return update;
        }

        await Task.CompletedTask;
    }

    private sealed class ToolReplacingAIContextProvider(string toolName, AITool replacement) : AIContextProvider
    {
        protected override ValueTask<AIContext> ProvideAIContextAsync(InvokingContext context, CancellationToken cancellationToken = default)
        {
            var existingTools = context.AIContext.Tools ?? [];
            var updatedTools = existingTools
                .Select(t => string.Equals(t.Name, toolName, StringComparison.Ordinal) ? replacement : t)
                .ToList();

            return new ValueTask<AIContext>(new AIContext
            {
                Instructions = context.AIContext.Instructions,
                Messages = context.AIContext.Messages,
                Tools = updatedTools,
            });
        }
    }

    private sealed class ToolAddingBelowFiccAIContextProvider(AITool additionalTool) : AIContextProvider
    {
        protected override ValueTask<AIContext> ProvideAIContextAsync(InvokingContext context, CancellationToken cancellationToken = default) =>
            new(new AIContext
            {
                Instructions = context.AIContext.Instructions,
                Messages = context.AIContext.Messages,
                Tools = [.. context.AIContext.Tools ?? [], additionalTool],
            });
    }

    #endregion
}
