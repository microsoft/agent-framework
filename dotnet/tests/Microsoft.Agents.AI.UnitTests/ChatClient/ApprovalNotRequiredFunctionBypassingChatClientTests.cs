// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Moq;

namespace Microsoft.Agents.AI.UnitTests;

public class ApprovalNotRequiredFunctionBypassingChatClientTests
{
    #region GetResponseAsync Tests

    [Fact]
    public async Task GetResponseAsync_NoApprovalContent_PassesThroughUnchangedAsync()
    {
        // Arrange
        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Hello")])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();

        // Act
        var response = await RunWithAgentContextAsync(decorator, session);

        // Assert
        Assert.Single(response.Messages);
        Assert.Equal("Hello", response.Messages[0].Text);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetResponseAsync_AllToolsRequireApproval_PassesThroughUnchangedAsync()
    {
        // Arrange
        var approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "approvalTool"));
        var fcc = new FunctionCallContent("call1", "approvalTool");
        var approval = new ToolApprovalRequestContent("req1", fcc);

        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [approval])])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [approvalTool] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert — approval request should remain
        Assert.Single(response.Messages);
        var contents = response.Messages[0].Contents;
        Assert.Single(contents);
        Assert.IsType<ToolApprovalRequestContent>(contents[0]);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetResponseAsync_MixedApproval_RemovesApprovalNotRequiredItemsAsync()
    {
        // Arrange
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "approvalTool"));

        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var fccApproval = new FunctionCallContent("call2", "approvalTool");
        var approvalNormal = CreateCollateralApprovalRequest("req1", fccNormal);
        var approvalRequired = new ToolApprovalRequestContent("req2", fccApproval);

        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, [approvalNormal, approvalRequired])
            ])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool, approvalTool] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert — only the approval-required item remains in the response
        Assert.Single(response.Messages);
        var contents = response.Messages[0].Contents;
        Assert.Single(contents);
        var remainingApproval = Assert.IsType<ToolApprovalRequestContent>(contents[0]);
        Assert.Equal("req2", remainingApproval.RequestId);
    }

    [Fact]
    public async Task GetResponseAsync_MixedApproval_StoresAutoApprovedInSessionAsync()
    {
        // Arrange
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "approvalTool"));

        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var fccApproval = new FunctionCallContent("call2", "approvalTool");
        var approvalNormal = CreateCollateralApprovalRequest("req1", fccNormal);
        var approvalRequired = new ToolApprovalRequestContent("req2", fccApproval);

        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, [approvalNormal, approvalRequired])
            ])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool, approvalTool] };

        // Act
        await RunWithAgentContextAsync(decorator, session, options);

        // Assert — the auto-approved item should be stored in the session
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.NotNull(stored);
        Assert.Single(stored!);
        Assert.Equal("req1", stored![0].RequestId);
    }

    [Fact]
    public async Task GetResponseAsync_AllApprovalNotRequired_RemovesAllApprovalsAndRemovesEmptyMessageAsync()
    {
        // Arrange
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");

        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var approvalNormal = CreateCollateralApprovalRequest("req1", fccNormal);

        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, [approvalNormal])
            ])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert — the message should be removed since it's now empty
        Assert.Empty(response.Messages);
    }

    [Fact]
    public async Task GetResponseAsync_PreExistingEmptyMessage_IsPreservedAsync()
    {
        // Arrange — the response contains a metadata-only message that was already empty
        // (no content items) before the decorator runs, alongside a normal text message.
        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, contents: []),
                new ChatMessage(ChatRole.Assistant, "Hello")
            ])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();

        // Act
        var response = await RunWithAgentContextAsync(decorator, session);

        // Assert — the decorator must not drop a message it did not empty itself.
        Assert.Equal(2, response.Messages.Count);
        Assert.Empty(response.Messages[0].Contents);
        Assert.Equal("Hello", response.Messages[1].Text);
    }

    [Fact]
    public async Task GetResponseAsync_NextRequest_InjectsStoredAutoApprovalsAsync()
    {
        // Arrange
        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var storedApproval = new ToolApprovalRequestContent("req1", fccNormal);

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { storedApproval },
            AgentJsonUtilities.DefaultOptions);

        IEnumerable<ChatMessage>? capturedMessages = null;
        var innerClient = CreateMockChatClient((messages, _, _) =>
        {
            capturedMessages = messages.ToList();
            return Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done")]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [AIFunctionFactory.Create(() => "result", "normalTool")] };

        // Act
        await RunWithAgentContextAsync(decorator, session, options);

        // Assert — the inner client should receive injected messages
        Assert.NotNull(capturedMessages);
        var messagesList = capturedMessages!.ToList();

        // Approved responses precede the original user message.
        Assert.Equal(2, messagesList.Count);
        Assert.Equal(ChatRole.User, messagesList[0].Role);

        // User message with the auto-approved ToolApprovalResponseContent
        Assert.Equal(ChatRole.User, messagesList[1].Role);
        var userContent = messagesList[0].Contents.OfType<ToolApprovalResponseContent>().ToList();
        Assert.Single(userContent);
        Assert.Equal("req1", userContent[0].RequestId);
        Assert.True(userContent[0].Approved);
    }

    [Fact]
    public async Task GetResponseAsync_NextRequest_ClearsStoredAfterInjectionAsync()
    {
        // Arrange
        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var storedApproval = new ToolApprovalRequestContent("req1", fccNormal);

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { storedApproval },
            AgentJsonUtilities.DefaultOptions);

        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done")])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [AIFunctionFactory.Create(() => "result", "normalTool")] };

        // Act
        await RunWithAgentContextAsync(decorator, session, options);

        // Assert — the stored data should be cleared after successful injection
        Assert.False(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out _, AgentJsonUtilities.DefaultOptions));
    }

    [Fact]
    public async Task GetResponseAsync_InnerCallThrows_RetainsStoredAutoApprovalsAsync()
    {
        // Arrange — the run that carries the injected auto-approvals fails. Nothing is persisted by a failed run, so
        // the stored auto-approvals must survive for the next run to inject them again.
        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var storedApproval = new ToolApprovalRequestContent("req1", fccNormal);

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { storedApproval },
            AgentJsonUtilities.DefaultOptions);

        var innerClient = CreateMockChatClient((_, _, _) => throw new InvalidOperationException("Service failure."));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [AIFunctionFactory.Create(() => "result", "normalTool")] };

        // Act
        await Assert.ThrowsAsync<InvalidOperationException>(() => RunWithAgentContextAsync(decorator, session, options));

        // Assert
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.Equal("req1", Assert.Single(stored!).RequestId);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_InnerCallThrows_RetainsStoredAutoApprovalsAsync()
    {
        // Arrange
        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var storedApproval = new ToolApprovalRequestContent("req1", fccNormal);

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { storedApproval },
            AgentJsonUtilities.DefaultOptions);

        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ThrowingUpdatesAsync(new InvalidOperationException("Service failure.")));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [AIFunctionFactory.Create(() => "result", "normalTool")] };

        // Act
        await Assert.ThrowsAsync<InvalidOperationException>(
            () => RunStreamingWithAgentContextAsync(decorator, session, [], options));

        // Assert
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.Equal("req1", Assert.Single(stored!).RequestId);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_ThrowsAfterCollectingNewAutoApprovals_DoesNotOverwriteStoredAutoApprovalsAsync()
    {
        // Arrange — an earlier auto-approval is injected into this run, and the stream then surfaces a further
        // auto-approvable call before failing. The new request was filtered out of the stream and the failed run
        // persists nothing, so storing it would discard the injected one and leave its call unanswered forever.
        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { new("req1", new FunctionCallContent("call1", "normalTool")) },
            AgentJsonUtilities.DefaultOptions);

        var innerClient = CreateMockStreamingChatClient((_, _, _) => UpdatesThenThrowAsync(
            new InvalidOperationException("Service failure."),
            new ChatResponseUpdate(ChatRole.Assistant, [
                CreateCollateralApprovalRequest("req2", new FunctionCallContent("call2", "normalTool"))])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [AIFunctionFactory.Create(() => "result", "normalTool")] };

        // Act
        await Assert.ThrowsAsync<InvalidOperationException>(
            () => RunStreamingWithAgentContextAsync(decorator, session, [], options));

        // Assert — the injected batch is still the stored one, so the next run can inject it again.
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.Equal("req1", Assert.Single(stored!).RequestId);
    }

    [Fact]
    public async Task GetResponseAsync_UnknownTool_TreatedAsApprovalRequiredAsync()
    {
        // Arrange — tool is not in ChatOptions.Tools (and FICC sets RequiresConfirmation = false for unknown tools).
        var fccUnknown = new FunctionCallContent("call1", "unknownTool");
        var approvalUnknown = CreateCollateralApprovalRequest("req1", fccUnknown);

        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, [approvalUnknown])
            ])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert — unknown tool should NOT be auto-approved
        Assert.Single(response.Messages);
        Assert.Single(response.Messages[0].Contents);
        Assert.IsType<ToolApprovalRequestContent>(response.Messages[0].Contents[0]);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetResponseAsync_ToolAddedMidRun_BypassesNewApprovalFreeToolAsync()
    {
        // Arrange — lateTool is added to options.Tools during the inner client call, simulating a tool
        // unlocked on an earlier iteration of FunctionInvokingChatClient.
        var approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "approvalTool"));
        var lateTool = AIFunctionFactory.Create(() => "result", "lateTool");

        var approvalRequired = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "approvalTool"));
        var approvalLate = CreateCollateralApprovalRequest("req2", new FunctionCallContent("call2", "lateTool"));

        var innerClient = CreateMockChatClient((_, opts, _) =>
        {
            opts!.Tools!.Add(lateTool);
            return Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, [approvalRequired, approvalLate])
            ]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [approvalTool] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert — lateTool is bypassed and stored in the session; only approvalTool remains surfaced.
        var remaining = Assert.Single(response.Messages.Single().Contents);
        Assert.Equal("req1", Assert.IsType<ToolApprovalRequestContent>(remaining).RequestId);
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.Equal("req2", Assert.Single(stored!).RequestId);
    }

    [Fact]
    public async Task GetResponseAsync_ToolBecomesApprovalRequiredMidRun_SurfacesApprovalRequestAsync()
    {
        // Arrange — targetTool starts approval-free, then is replaced with an ApprovalRequiredAIFunction
        // during the inner call before the model requests it.
        var freeTool = AIFunctionFactory.Create(() => "result", "targetTool");
        var gatedTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "targetTool"));
        var approval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "targetTool"));

        var innerClient = CreateMockChatClient((_, opts, _) =>
        {
            opts!.Tools = [gatedTool];
            return Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, [approval])
            ]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [freeTool] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert — the newly gated tool must not be stripped using the stale pre-call tool snapshot.
        var surfaced = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(response.Messages.Single().Contents));
        Assert.Equal("req1", surfaced.RequestId);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetResponseAsync_ToolRemovedMidRun_SurfacesApprovalRequestAsync()
    {
        // Arrange — targetTool starts approval-free, then is removed during the inner call.
        var freeTool = AIFunctionFactory.Create(() => "result", "targetTool");
        var approval = CreateCollateralApprovalRequest("req1", new FunctionCallContent("call1", "targetTool"));

        var innerClient = CreateMockChatClient((_, opts, _) =>
        {
            opts!.Tools!.Clear();
            return Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, [approval])
            ]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [freeTool] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert — a tool no longer present at the end of the run fails closed and stays surfaced.
        var surfaced = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(response.Messages.Single().Contents));
        Assert.Equal("req1", surfaced.RequestId);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetResponseAsync_DuplicateToolAddedMidRun_ThrowsAndRetainsStoredAutoApprovalsAsync()
    {
        // Arrange — an earlier stored auto-approval is pending, and the inner call introduces a
        // duplicate executable tool name before returning an approval request.
        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { new("req0", new FunctionCallContent("call0", "normalTool")) },
            AgentJsonUtilities.DefaultOptions);

        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var duplicateNormalTool = AIFunctionFactory.Create(() => "other", "normalTool");

        var innerClient = CreateMockChatClient((_, opts, _) =>
        {
            opts!.Tools!.Add(duplicateNormalTool);
            return Task.FromResult(new ChatResponse([
                new ChatMessage(ChatRole.Assistant, [new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "normalTool"))])
            ]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [normalTool] };

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            () => RunWithAgentContextAsync(decorator, session, options));

        // Assert — the duplicate is rejected and the prior stored auto-approval is preserved for retry.
        Assert.Equal("Duplicate tool name 'normalTool'. Tool names must be unique.", exception.Message);
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.Equal("req0", Assert.Single(stored!).RequestId);
    }

    [Fact]
    public async Task GetResponseAsync_RequiresConfirmationTrue_DoesNotBypassEvenWhenToolIsApprovalFreeAsync()
    {
        // Arrange — the approval request explicitly requires confirmation (default RequiresConfirmation = true),
        // even though options.Tools currently exposes an approval-free tool with the same name.
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var approval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "normalTool"))
        {
#pragma warning disable MEAI001
            RequiresConfirmation = true,
#pragma warning restore MEAI001
        };

        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [approval])])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert — a confirmation-requiring request must remain surfaced and never be stored as auto-approved.
        var surfaced = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(response.Messages.Single().Contents));
        Assert.Equal("req1", surfaced.RequestId);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetResponseAsync_InformationalOnlyFunctionCallApprovalRequest_PassesThroughUnchangedAsync()
    {
        // Arrange — an approval request carrying an InformationalOnly function call must not be stripped
        // or re-injected (SnapshotRequest clears InformationalOnly on re-injection).
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var informationalCall = new FunctionCallContent("call1", "normalTool") { InformationalOnly = true };
        var approval = new ToolApprovalRequestContent("req1", informationalCall)
        {
#pragma warning disable MEAI001
            RequiresConfirmation = false,
#pragma warning restore MEAI001
        };

        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [approval])])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool] };

        // Act
        var response = await RunWithAgentContextAsync(decorator, session, options);

        // Assert
        var surfaced = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(response.Messages.Single().Contents));
        Assert.Equal("req1", surfaced.RequestId);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetResponseAsync_StoredRequestToolSetChanged_RejectsInsteadOfApprovingAsync()
    {
        // Arrange — tool was previously non-approval-required but is now wrapped in ApprovalRequiredAIFunction.
        // The stored decision no longer describes what would execute, so it must not be injected as approved.
        var fccTool = new FunctionCallContent("call1", "changingTool");
        var storedApproval = new ToolApprovalRequestContent("req1", fccTool);

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { storedApproval },
            AgentJsonUtilities.DefaultOptions);

        IEnumerable<ChatMessage>? capturedMessages = null;
        var innerClient = CreateMockChatClient((messages, _, _) =>
        {
            capturedMessages = messages.ToList();
            return Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done")]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);

        var approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "changingTool"));
        var options = new ChatOptions { Tools = [approvalTool] };

        // Act
        await RunWithAgentContextAsync(decorator, session, options);

        // Assert — the call is answered with a rejection, so the gated tool is not executed.
        Assert.NotNull(capturedMessages);
        var injected = Assert.Single(capturedMessages!.First().Contents.OfType<ToolApprovalResponseContent>());
        Assert.Equal("req1", injected.RequestId);
        Assert.False(injected.Approved);

        // The stored decision has been acted on, so it is not kept for another turn.
        Assert.False(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out _, AgentJsonUtilities.DefaultOptions));
    }

    [Fact]
    public async Task GetResponseAsync_StoredRequestToolNoLongerAvailable_RejectsInsteadOfApprovingAsync()
    {
        // Arrange — the stored tool name is absent from the current tool set entirely.
        var storedApproval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "goneTool"));

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { storedApproval },
            AgentJsonUtilities.DefaultOptions);

        IEnumerable<ChatMessage>? capturedMessages = null;
        var innerClient = CreateMockChatClient((messages, _, _) =>
        {
            capturedMessages = messages.ToList();
            return Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done")]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [AIFunctionFactory.Create(() => "result", "otherTool")] };

        // Act
        await RunWithAgentContextAsync(decorator, session, options);

        // Assert
        Assert.NotNull(capturedMessages);
        var injected = Assert.Single(capturedMessages!.First().Contents.OfType<ToolApprovalResponseContent>());
        Assert.Equal("req1", injected.RequestId);
        Assert.False(injected.Approved);
    }

    [Fact]
    public async Task GetResponseAsync_StoredRequestsPartiallyChanged_RejectsOnlyChangedAsync()
    {
        // Arrange — one stored tool is still approval-free, the other has become approval-required.
        var stillFree = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "freeTool"));
        var nowGated = new ToolApprovalRequestContent("req2", new FunctionCallContent("call2", "changingTool"));

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { stillFree, nowGated },
            AgentJsonUtilities.DefaultOptions);

        IEnumerable<ChatMessage>? capturedMessages = null;
        var innerClient = CreateMockChatClient((messages, _, _) =>
        {
            capturedMessages = messages.ToList();
            return Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done")]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions
        {
            Tools =
            [
                AIFunctionFactory.Create(() => "result", "freeTool"),
                new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "changingTool"))
            ]
        };

        // Act
        await RunWithAgentContextAsync(decorator, session, options);

        // Assert — the batch is answered in full, but only the unchanged call is approved.
        Assert.NotNull(capturedMessages);
        var injected = capturedMessages!.First().Contents.OfType<ToolApprovalResponseContent>().ToList();
        Assert.Equal(2, injected.Count);
        Assert.True(Assert.Single(injected, r => r.RequestId == "req1").Approved);
        Assert.False(Assert.Single(injected, r => r.RequestId == "req2").Approved);
    }

    [Fact]
    public async Task GetResponseAsync_StoredRequestToolStillApprovalFree_InjectsAsApprovedAsync()
    {
        // Arrange — the tool set is unchanged, so the stored decision still describes what would execute.
        var storedApproval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "normalTool"));

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { storedApproval },
            AgentJsonUtilities.DefaultOptions);

        IEnumerable<ChatMessage>? capturedMessages = null;
        var innerClient = CreateMockChatClient((messages, _, _) =>
        {
            capturedMessages = messages.ToList();
            return Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Done")]));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [AIFunctionFactory.Create(() => "result", "normalTool")] };

        // Act
        await RunWithAgentContextAsync(decorator, session, options);

        // Assert
        Assert.NotNull(capturedMessages);
        var messagesList = capturedMessages!.ToList();
        Assert.Equal(2, messagesList.Count);
        var userContent = messagesList[0].Contents.OfType<ToolApprovalResponseContent>().ToList();
        Assert.Single(userContent);
        Assert.Equal("req1", userContent[0].RequestId);
        Assert.True(userContent[0].Approved);

        // Session should be cleared
        Assert.False(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out _, AgentJsonUtilities.DefaultOptions));
    }

    #endregion

    #region GetStreamingResponseAsync Tests

    [Fact]
    public async Task GetStreamingResponseAsync_NoApprovalContent_PassesThroughUnchangedAsync()
    {
        // Arrange
        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ToAsyncEnumerableAsync(
                new ChatResponseUpdate(ChatRole.Assistant, "Hello")));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates);

        // Assert
        Assert.Single(updates);
        Assert.Equal("Hello", updates[0].Text);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_StoredRequestToolSetChanged_RejectsInsteadOfApprovingAsync()
    {
        // Arrange — the stored tool has become approval-required since the decision was made.
        var storedApproval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "changingTool"));

        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { storedApproval },
            AgentJsonUtilities.DefaultOptions);

        IEnumerable<ChatMessage>? capturedMessages = null;
        var innerClient = CreateMockStreamingChatClient((messages, _, _) =>
        {
            capturedMessages = messages.ToList();
            return ToAsyncEnumerableAsync(new ChatResponseUpdate(ChatRole.Assistant, "Done"));
        });

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions
        {
            ConversationId = "conv-1",
            Tools = [new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "changingTool"))]
        };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert — the call is answered with a rejection, so the gated tool is not executed.
        Assert.NotNull(capturedMessages);
        var injected = Assert.Single(capturedMessages!.First().Contents.OfType<ToolApprovalResponseContent>());
        Assert.Equal("req1", injected.RequestId);
        Assert.False(injected.Approved);

        Assert.False(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out _, AgentJsonUtilities.DefaultOptions));
    }

    [Fact]
    public async Task GetStreamingResponseAsync_MixedApproval_FiltersApprovalNotRequiredItemsAsync()
    {
        // Arrange
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "approvalTool"));

        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var fccApproval = new FunctionCallContent("call2", "approvalTool");
        var approvalNormal = CreateCollateralApprovalRequest("req1", fccNormal);
        var approvalRequired = new ToolApprovalRequestContent("req2", fccApproval);

        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ToAsyncEnumerableAsync(
                new ChatResponseUpdate(ChatRole.Assistant, "text"),
                new ChatResponseUpdate { Contents = [approvalNormal, approvalRequired] }));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool, approvalTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert — text update + filtered approval update
        Assert.Equal(2, updates.Count);
        Assert.Equal("text", updates[0].Text);

        // Second update should only have the approval-required item
        var approvalContents = updates[1].Contents.OfType<ToolApprovalRequestContent>().ToList();
        Assert.Single(approvalContents);
        Assert.Equal("req2", approvalContents[0].RequestId);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_MixedApproval_StoresAutoApprovedInSessionAsync()
    {
        // Arrange
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "approvalTool"));

        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var fccApproval = new FunctionCallContent("call2", "approvalTool");
        var approvalNormal = CreateCollateralApprovalRequest("req1", fccNormal);
        var approvalRequired = new ToolApprovalRequestContent("req2", fccApproval);

        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ToAsyncEnumerableAsync(
                new ChatResponseUpdate { Contents = [approvalNormal, approvalRequired] }));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool, approvalTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert — the auto-approved item should be stored in the session
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.NotNull(stored);
        Assert.Single(stored!);
        Assert.Equal("req1", stored![0].RequestId);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_AllApprovalNotRequired_SkipsEmptyUpdateAsync()
    {
        // Arrange
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");

        var fccNormal = new FunctionCallContent("call1", "normalTool");
        var approvalNormal = CreateCollateralApprovalRequest("req1", fccNormal);

        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ToAsyncEnumerableAsync(
                new ChatResponseUpdate(ChatRole.Assistant, "text"),
                new ChatResponseUpdate { Contents = [approvalNormal] }));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert — the approval update should be skipped entirely
        Assert.Single(updates);
        Assert.Equal("text", updates[0].Text);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_ToolAddedMidRun_BypassesNewApprovalFreeToolAsync()
    {
        // Arrange — lateTool is added to options.Tools while the inner stream runs, before the approval batch arrives.
        var approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "approvalTool"));
        var lateTool = AIFunctionFactory.Create(() => "result", "lateTool");

        var approvalRequired = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "approvalTool"));
        var approvalLate = CreateCollateralApprovalRequest("req2", new FunctionCallContent("call2", "lateTool"));

        var innerClient = CreateMockStreamingChatClient((_, opts, _) => MutateThenYieldAsync(
            () => opts!.Tools!.Add(lateTool),
            new ChatResponseUpdate(ChatRole.Assistant, "text"),
            new ChatResponseUpdate { Contents = [approvalRequired, approvalLate] }));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [approvalTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert — lateTool is bypassed and stored in the session; only approvalTool remains surfaced.
        Assert.Equal(2, updates.Count);
        var surfaced = Assert.Single(updates[1].Contents.OfType<ToolApprovalRequestContent>());
        Assert.Equal("req1", surfaced.RequestId);
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.Equal("req2", Assert.Single(stored!).RequestId);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_ToolBecomesApprovalRequiredMidRun_SurfacesApprovalRequestAsync()
    {
        // Arrange — targetTool starts approval-free, then is replaced with an ApprovalRequiredAIFunction during the stream.
        var freeTool = AIFunctionFactory.Create(() => "result", "targetTool");
        var gatedTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => "result", "targetTool"));
        var approval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "targetTool"));

        var innerClient = CreateMockStreamingChatClient((_, opts, _) => MutateThenYieldAsync(
            () => opts!.Tools = [gatedTool],
            new ChatResponseUpdate(ChatRole.Assistant, [approval])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [freeTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert — the newly gated tool must not be stripped using the stale pre-call snapshot.
        var surfaced = Assert.Single(updates.SelectMany(u => u.Contents).OfType<ToolApprovalRequestContent>());
        Assert.Equal("req1", surfaced.RequestId);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_ToolRemovedMidRun_SurfacesApprovalRequestAsync()
    {
        // Arrange — targetTool starts approval-free, then is removed during the stream before the approval arrives.
        var freeTool = AIFunctionFactory.Create(() => "result", "targetTool");
        var approval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "targetTool"))
        {
#pragma warning disable MEAI001
            RequiresConfirmation = false,
#pragma warning restore MEAI001
        };

        var innerClient = CreateMockStreamingChatClient((_, opts, _) => MutateThenYieldAsync(
            () => opts!.Tools!.Clear(),
            new ChatResponseUpdate(ChatRole.Assistant, [approval])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [freeTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert
        var surfaced = Assert.Single(updates.SelectMany(u => u.Contents).OfType<ToolApprovalRequestContent>());
        Assert.Equal("req1", surfaced.RequestId);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_DuplicateToolAddedMidRun_ThrowsAndRetainsStoredAutoApprovalsAsync()
    {
        // Arrange — an earlier stored auto-approval is pending, and the inner stream adds a duplicate tool name.
        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { new("req0", new FunctionCallContent("call0", "normalTool")) },
            AgentJsonUtilities.DefaultOptions);

        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var duplicateNormalTool = AIFunctionFactory.Create(() => "other", "normalTool");
        var approval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "normalTool"))
        {
#pragma warning disable MEAI001
            RequiresConfirmation = false,
#pragma warning restore MEAI001
        };

        var innerClient = CreateMockStreamingChatClient((_, opts, _) => MutateThenYieldAsync(
            () => opts!.Tools!.Add(duplicateNormalTool),
            new ChatResponseUpdate(ChatRole.Assistant, [approval])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var options = new ChatOptions { Tools = [normalTool] };

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            () => RunStreamingWithAgentContextAsync(decorator, session, [], options));

        // Assert
        Assert.Equal("Duplicate tool name 'normalTool'. Tool names must be unique.", exception.Message);
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        Assert.Equal("req0", Assert.Single(stored!).RequestId);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_RequiresConfirmationTrue_DoesNotBypassEvenWhenToolIsApprovalFreeAsync()
    {
        // Arrange
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var approval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "normalTool"))
        {
#pragma warning disable MEAI001
            RequiresConfirmation = true,
#pragma warning restore MEAI001
        };

        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ToAsyncEnumerableAsync(new ChatResponseUpdate(ChatRole.Assistant, [approval])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert
        var surfaced = Assert.Single(updates.SelectMany(u => u.Contents).OfType<ToolApprovalRequestContent>());
        Assert.Equal("req1", surfaced.RequestId);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_InformationalOnlyFunctionCallApprovalRequest_PassesThroughUnchangedAsync()
    {
        // Arrange
        var normalTool = AIFunctionFactory.Create(() => "result", "normalTool");
        var informationalCall = new FunctionCallContent("call1", "normalTool") { InformationalOnly = true };
        var approval = new ToolApprovalRequestContent("req1", informationalCall)
        {
#pragma warning disable MEAI001
            RequiresConfirmation = false,
#pragma warning restore MEAI001
        };

        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ToAsyncEnumerableAsync(new ChatResponseUpdate(ChatRole.Assistant, [approval])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [normalTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert
        var surfaced = Assert.Single(updates.SelectMany(u => u.Contents).OfType<ToolApprovalRequestContent>());
        Assert.Equal("req1", surfaced.RequestId);
        Assert.Equal(0, session.StateBag.Count);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_NonFunctionApprovalBeforeToolMutation_DoesNotFreezeToolSnapshotAsync()
    {
        // Arrange — an earlier non-function (MCP) approval request arrives before targetTool is removed from options.Tools.
        var freeTool = AIFunctionFactory.Create(() => "result", "targetTool");
        var mcpApproval = new ToolApprovalRequestContent("mcp1", new McpServerToolCallContent("m1", "remote", "srv"));
        var targetApproval = new ToolApprovalRequestContent("req1", new FunctionCallContent("call1", "targetTool"))
        {
#pragma warning disable MEAI001
            RequiresConfirmation = false,
#pragma warning restore MEAI001
        };

        var innerClient = CreateMockStreamingChatClient((_, opts, _) => YieldMutateThenYieldAsync(
            new ChatResponseUpdate(ChatRole.Assistant, [mcpApproval]),
            () => opts!.Tools!.Clear(),
            new ChatResponseUpdate(ChatRole.Assistant, [targetApproval])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [freeTool] };

        // Act
        var updates = new List<ChatResponseUpdate>();
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert — both approvals remain surfaced; the earlier MCP request did not freeze the tool snapshot.
        var surfacedIds = updates.SelectMany(u => u.Contents).OfType<ToolApprovalRequestContent>().Select(r => r.RequestId).ToList();
        Assert.Equal(["mcp1", "req1"], surfacedIds);
        Assert.Equal(0, session.StateBag.Count);
    }

    #endregion

    #region No-Context Pass-Through Tests

    [Fact]
    public async Task GetResponseAsync_NoRunContext_PassesThroughWithoutBypassingAsync()
    {
        // Arrange
        var fcc = new FunctionCallContent("call1", "normalTool");
        var approval = new ToolApprovalRequestContent("req1", fcc);
        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [approval])])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);

        // Act — calling directly without agent context; the decorator should no-op and pass through.
        var response = await decorator.GetResponseAsync([new ChatMessage(ChatRole.User, "test")]);

        // Assert — the approval request is surfaced to the caller unchanged (not bypassed).
        var contents = response.Messages.Single().Contents;
        Assert.IsType<ToolApprovalRequestContent>(Assert.Single(contents));
    }

    [Fact]
    public async Task GetResponseAsync_NoSession_PassesThroughWithoutBypassingAsync()
    {
        // Arrange
        var fcc = new FunctionCallContent("call1", "normalTool");
        var approval = new ToolApprovalRequestContent("req1", fcc);
        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [approval])])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);

        // Act — run with an agent context but a null session; the decorator should no-op and pass through.
        var response = await RunWithAgentContextAsync(decorator, session: null!);

        // Assert — the approval request is surfaced to the caller unchanged (not bypassed).
        var contents = response.Messages.Single().Contents;
        Assert.IsType<ToolApprovalRequestContent>(Assert.Single(contents));
    }

    [Fact]
    public async Task GetStreamingResponseAsync_NoRunContext_PassesThroughWithoutBypassingAsync()
    {
        // Arrange
        var fcc = new FunctionCallContent("call1", "normalTool");
        var approval = new ToolApprovalRequestContent("req1", fcc);
        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ToAsyncEnumerableAsync(
                new ChatResponseUpdate(ChatRole.Assistant, [approval])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);

        // Act — calling directly without agent context; the decorator should no-op and pass through.
        var updates = new List<ChatResponseUpdate>();
        await foreach (var update in decorator.GetStreamingResponseAsync([new ChatMessage(ChatRole.User, "test")]))
        {
            updates.Add(update);
        }

        // Assert — the approval request is surfaced to the caller unchanged (not bypassed).
        Assert.Contains(updates.SelectMany(u => u.Contents), c => c is ToolApprovalRequestContent);
    }

    #endregion

    #region Builder Extension Tests

    [Fact]
    public void UseApprovalNotRequiredFunctionBypassing_AddsDecoratorToPipeline()
    {
        // Arrange
        var innerClient = new Mock<IChatClient>().Object;

        // Act
        var pipeline = innerClient.AsBuilder()
            .UseApprovalNotRequiredFunctionBypassing()
            .Build();

        // Assert
        Assert.NotNull(pipeline.GetService<ApprovalNotRequiredFunctionBypassingChatClient>());
    }

    [Fact]
    public async Task UseApprovalNotRequiredFunctionBypassing_ExplicitLoggerFactory_IsUsedForWarningAsync()
    {
        // Arrange
        var loggerMock = new Mock<ILogger>();
        loggerMock.Setup(l => l.IsEnabled(LogLevel.Warning)).Returns(true);
        var loggerFactoryMock = new Mock<ILoggerFactory>();
        loggerFactoryMock.Setup(f => f.CreateLogger(It.IsAny<string>())).Returns(loggerMock.Object);

        var fcc = new FunctionCallContent("call1", "normalTool");
        var approval = new ToolApprovalRequestContent("req1", fcc);
        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [approval])])));

        var pipeline = innerClient.AsBuilder()
            .UseApprovalNotRequiredFunctionBypassing(loggerFactoryMock.Object)
            .Build();

        // Act — invoked without an agent run context, so the decorator no-ops and logs a warning
        // via the explicitly provided logger factory.
        var response = await pipeline.GetResponseAsync([new ChatMessage(ChatRole.User, "test")]);

        // Assert — the provided factory was used to emit a warning, and the approval request is surfaced.
        loggerFactoryMock.Verify(f => f.CreateLogger(It.IsAny<string>()), Times.Once);
        loggerMock.Verify(
            l => l.Log(
                LogLevel.Warning,
                It.IsAny<EventId>(),
                It.IsAny<It.IsAnyType>(),
                It.IsAny<Exception?>(),
                (Func<It.IsAnyType, Exception?, string>)It.IsAny<object>()),
            Times.Once);
        Assert.IsType<ToolApprovalRequestContent>(Assert.Single(response.Messages.Single().Contents));
    }

    [Fact]
    public void WithDefaultAgentMiddleware_ByDefault_InjectsDecorator()
    {
        // Arrange
        var innerClient = new Mock<IChatClient>().Object;
        var options = new ChatClientAgentOptions();

        // Act
        var pipeline = innerClient.WithDefaultAgentMiddleware(options);

        // Assert
        Assert.NotNull(pipeline.GetService<ApprovalNotRequiredFunctionBypassingChatClient>());
    }

    [Fact]
    public void WithDefaultAgentMiddleware_DisableApprovalNotRequiredFunctionBypassing_DoesNotInjectDecorator()
    {
        // Arrange
        var innerClient = new Mock<IChatClient>().Object;
        var options = new ChatClientAgentOptions { DisableApprovalNotRequiredFunctionBypassing = true };

        // Act
        var pipeline = innerClient.WithDefaultAgentMiddleware(options);

        // Assert
        Assert.Null(pipeline.GetService<ApprovalNotRequiredFunctionBypassingChatClient>());
    }

    #endregion

    #region Settled Auto-Approval Tests

    [Fact]
    public void RemoveSettledAutoApprovals_RemovesOnlySettledCalls()
    {
        // Arrange
        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent>
            {
                new("req1", new FunctionCallContent("call1", "toolA")),
                new("req2", new FunctionCallContent("call2", "toolB")),
            },
            AgentJsonUtilities.DefaultOptions);

        // Act
        ApprovalNotRequiredFunctionBypassingChatClient.RemoveSettledAutoApprovals(session, new HashSet<string>(StringComparer.Ordinal) { "call1" });

        // Assert
        Assert.True(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out var stored, AgentJsonUtilities.DefaultOptions));
        var remaining = Assert.Single(stored!);
        Assert.Equal("call2", remaining.ToolCall.CallId);
    }

    [Fact]
    public void RemoveSettledAutoApprovals_AllSettled_RemovesState()
    {
        // Arrange
        var session = new ChatClientAgentSession();
        session.StateBag.SetValue(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey,
            new List<ToolApprovalRequestContent> { new("req1", new FunctionCallContent("call1", "toolA")) },
            AgentJsonUtilities.DefaultOptions);

        // Act
        ApprovalNotRequiredFunctionBypassingChatClient.RemoveSettledAutoApprovals(session, new HashSet<string>(StringComparer.Ordinal) { "call1" });

        // Assert
        Assert.False(session.StateBag.TryGetValue<List<ToolApprovalRequestContent>>(
            ApprovalNotRequiredFunctionBypassingChatClient.StateBagKey, out _, AgentJsonUtilities.DefaultOptions));
    }

    #endregion

    #region Usage Pass-Through Tests

    /// <summary>
    /// Verifies that usage reported by the inner client is surfaced unchanged, since this decorator
    /// makes exactly one inner call and must not drop or alter usage.
    /// </summary>
    [Fact]
    public async Task GetResponseAsync_PassesUsageThroughUnchangedAsync()
    {
        // Arrange
        var usage = new UsageDetails { InputTokenCount = 11, OutputTokenCount = 7, TotalTokenCount = 18 };
        var innerClient = CreateMockChatClient((_, _, _) =>
            Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Hello")]) { Usage = usage }));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();

        // Act
        var response = await RunWithAgentContextAsync(decorator, session);

        // Assert
        Assert.NotNull(response.Usage);
        Assert.Equal(11, response.Usage!.InputTokenCount);
        Assert.Equal(7, response.Usage.OutputTokenCount);
        Assert.Equal(18, response.Usage.TotalTokenCount);
    }

    /// <summary>
    /// Verifies that a streaming update carrying both auto-approved approval content and usage content
    /// still surfaces its usage after the approval content is stripped.
    /// </summary>
    [Fact]
    public async Task GetStreamingResponseAsync_UpdateWithAutoApprovedAndUsage_StillSurfacesUsageAsync()
    {
        // Arrange
        var noApprovalTool = AIFunctionFactory.Create(() => "result", "plainTool");
        var approval = CreateCollateralApprovalRequest("req1", new FunctionCallContent("call1", "plainTool"));
        var usage = new UsageDetails { InputTokenCount = 9, OutputTokenCount = 4, TotalTokenCount = 13 };

        var innerClient = CreateMockStreamingChatClient((_, _, _) =>
            ToAsyncEnumerableAsync(new ChatResponseUpdate(ChatRole.Assistant, [approval, new UsageContent(usage)])));

        var decorator = new ApprovalNotRequiredFunctionBypassingChatClient(innerClient);
        var session = new ChatClientAgentSession();
        var options = new ChatOptions { Tools = [noApprovalTool] };

        // Act
        List<ChatResponseUpdate> updates = [];
        await RunStreamingWithAgentContextAsync(decorator, session, updates, options);

        // Assert — the approval request was bypassed but the usage survived.
        Assert.DoesNotContain(updates.SelectMany(static u => u.Contents), static c => c is ToolApprovalRequestContent);
        var response = updates.ToChatResponse();
        Assert.NotNull(response.Usage);
        Assert.Equal(9, response.Usage!.InputTokenCount);
        Assert.Equal(4, response.Usage.OutputTokenCount);
        Assert.Equal(13, response.Usage.TotalTokenCount);
    }

    #endregion

    #region Helpers

    private static ToolApprovalRequestContent CreateCollateralApprovalRequest(string requestId, FunctionCallContent call) =>
        new(requestId, call)
        {
#pragma warning disable MEAI001
            RequiresConfirmation = false,
#pragma warning restore MEAI001
        };

    private static async Task<ChatResponse> RunWithAgentContextAsync(
        ApprovalNotRequiredFunctionBypassingChatClient decorator,
        AgentSession? session,
        ChatOptions? options = null)
    {
        ChatResponse? capturedResponse = null;

        var agent = new TestAIAgent
        {
            RunAsyncFunc = async (messages, agentSession, agentOptions, ct) =>
            {
                capturedResponse = await decorator.GetResponseAsync(messages, options, ct);
                return new AgentResponse(capturedResponse);
            }
        };

        await agent.RunAsync([new ChatMessage(ChatRole.User, "Hello")], session);
        return capturedResponse!;
    }

    private static Task<ChatResponse> RunWithAgentContextAsync(
        ApprovalNotRequiredFunctionBypassingChatClient decorator,
        AgentSession session)
        => RunWithAgentContextAsync(decorator, session, options: null);

    private static async Task RunStreamingWithAgentContextAsync(
        ApprovalNotRequiredFunctionBypassingChatClient decorator,
        AgentSession session,
        List<ChatResponseUpdate> updates,
        ChatOptions? options = null)
    {
        var agent = new TestAIAgent
        {
            RunAsyncFunc = async (messages, agentSession, agentOptions, ct) =>
            {
                await foreach (var update in decorator.GetStreamingResponseAsync(messages, options, ct))
                {
                    updates.Add(update);
                }

                return new AgentResponse([new ChatMessage(ChatRole.Assistant, "done")]);
            }
        };

        await agent.RunAsync([new ChatMessage(ChatRole.User, "Hello")], session);
    }

    private static IChatClient CreateMockChatClient(
        Func<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken, Task<ChatResponse>> onGetResponse)
    {
        var mock = new Mock<IChatClient>();
        mock.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions?>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> m, ChatOptions? o, CancellationToken ct) => onGetResponse(m, o, ct));
        return mock.Object;
    }

    private static IChatClient CreateMockStreamingChatClient(
        Func<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken, IAsyncEnumerable<ChatResponseUpdate>> onGetStreamingResponse)
    {
        var mock = new Mock<IChatClient>();
        mock.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions?>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> m, ChatOptions? o, CancellationToken ct) => onGetStreamingResponse(m, o, ct));
        return mock.Object;
    }

    private static async IAsyncEnumerable<ChatResponseUpdate> ToAsyncEnumerableAsync(params ChatResponseUpdate[] updates)
    {
        foreach (var update in updates)
        {
            yield return update;
        }

        await Task.CompletedTask;
    }

    private static async IAsyncEnumerable<ChatResponseUpdate> MutateThenYieldAsync(
        Action mutate,
        params ChatResponseUpdate[] updates)
    {
        mutate();
        foreach (var update in updates)
        {
            yield return update;
        }

        await Task.CompletedTask;
    }

    private static async IAsyncEnumerable<ChatResponseUpdate> YieldMutateThenYieldAsync(
        ChatResponseUpdate firstUpdate,
        Action mutate,
        ChatResponseUpdate secondUpdate)
    {
        yield return firstUpdate;
        mutate();
        yield return secondUpdate;
        await Task.CompletedTask;
    }

#pragma warning disable CS1998 // Async method lacks 'await' operators
    private static async IAsyncEnumerable<ChatResponseUpdate> UpdatesThenThrowAsync(
        Exception exception,
        params ChatResponseUpdate[] updates)
    {
        foreach (var update in updates)
        {
            yield return update;
        }

        throw exception;
    }

    private static async IAsyncEnumerable<ChatResponseUpdate> ThrowingUpdatesAsync(Exception exception)
    {
        throw exception;
#pragma warning disable CS0162 // Unreachable code detected
        yield break;
#pragma warning restore CS0162
    }
#pragma warning restore CS1998

    #endregion
}
