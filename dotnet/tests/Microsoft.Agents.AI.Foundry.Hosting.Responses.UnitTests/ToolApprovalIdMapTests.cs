// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;

namespace Microsoft.Agents.AI.Foundry.Hosting.Responses.UnitTests;

/// <summary>Tests the persisted mapping between wire IDs and framework tool approvals.</summary>
public class ToolApprovalIdMapTests
{
    /// <summary>A missing session leaves the wire ID untouched; a saved session restores the framework ID.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Resolve_PreservesWireIdUnlessMappingWasSaved(bool hasSession)
    {
        // Arrange
        const string RequestId = "ficc_call_catalog";
        string wireId = ToolApprovalIdMap.ComputeWireId(RequestId);
        string otherWireId = ToolApprovalIdMap.ComputeWireId("ficc_call_unrelated");
        var stateBag = hasSession ? new AgentSessionStateBag() : null;

        // Act
        ToolApprovalIdMap.Record(stateBag, wireId, RequestId, "call_catalog", "search_catalog", "{}");
        var restoredBag = stateBag is null ? null : AgentSessionStateBag.Deserialize(stateBag.Serialize());
        string resolvedId = ToolApprovalIdMap.Resolve(restoredBag, wireId);

        // Assert
        Assert.Equal(hasSession ? RequestId : wireId, resolvedId);
        Assert.Equal(otherWireId, ToolApprovalIdMap.Resolve(restoredBag, otherWireId));
    }

    /// <summary>Ordinary functions and pending calls are not classified as decided MCP calls.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ConsumeMcpEntryByCallId_FindsOnlyDecidedMcpCall(bool legacyState)
    {
        // Arrange
        const string FunctionCallId = "call_format";
        const string PendingCallId = "call_pending";
        const string DecidedCallId = "call_catalog";
        const string DecidedRequestId = "mstc_call_catalog";
        var stateBag = new AgentSessionStateBag();
        string functionWireId = ToolApprovalIdMap.ComputeWireId("ficc_call_format");
        string pendingWireId = ToolApprovalIdMap.ComputeWireId("mstc_call_pending");
        string decidedWireId = ToolApprovalIdMap.ComputeWireId(DecidedRequestId);
        ToolApprovalIdMap.Record(stateBag, functionWireId, "ficc_call_format", FunctionCallId, "format_report", "{}");
        ToolApprovalIdMap.RecordDecision(stateBag, functionWireId, approved: true);
        ToolApprovalIdMap.Record(stateBag, pendingWireId, "mstc_call_pending", PendingCallId, "lookup", "{}", "catalog", isMcpToolCall: true);
        ToolApprovalIdMap.Record(stateBag, decidedWireId, DecidedRequestId, DecidedCallId, "lookup", "{}", "catalog", isMcpToolCall: true);
        ToolApprovalIdMap.RecordDecision(stateBag, decidedWireId, approved: true);
        if (legacyState)
        {
            // Older sessions persisted only the approval map, without a decision index.
            var legacyBag = new AgentSessionStateBag();
            legacyBag.SetValue(
                ToolApprovalIdMap.StateBagKey,
                stateBag.GetValue<Dictionary<string, ToolApprovalIdMap.ApprovalEntry>>(ToolApprovalIdMap.StateBagKey, FoundryResponsesJsonUtilities.StateBagOptions),
                FoundryResponsesJsonUtilities.StateBagOptions);
            stateBag = legacyBag;
        }

        var restoredBag = AgentSessionStateBag.Deserialize(stateBag.Serialize());

        // Act
        var functionEntry = ToolApprovalIdMap.ConsumeMcpEntryByCallId(restoredBag, FunctionCallId, isMcpToolCall: false);
        var pendingEntry = ToolApprovalIdMap.ConsumeMcpEntryByCallId(restoredBag, PendingCallId, isMcpToolCall: true);
        var decidedEntry = ToolApprovalIdMap.ConsumeMcpEntryByCallId(restoredBag, DecidedCallId, isMcpToolCall: true);

        // Assert
        Assert.Null(functionEntry);
        Assert.Null(pendingEntry);
        Assert.NotNull(decidedEntry);
        Assert.Equal(DecidedRequestId, decidedEntry.AfRequestId);
        Assert.True(decidedEntry.Approved);
        var persistedEntry = ToolApprovalIdMap.ResolveEntry(AgentSessionStateBag.Deserialize(restoredBag.Serialize()), decidedWireId);
        Assert.NotNull(persistedEntry);
        Assert.True(persistedEntry.Consumed);
    }
}
