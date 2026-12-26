// Copyright (c) Microsoft. All rights reserved.

using System.Linq;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Specialized;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public class AIAgentPendingRequestsTests
{
    [Fact]
    public void MixedRequestKindsWithSameIdRemainDistinctAndDrainInOriginalOrder()
    {
        // Arrange
        AIAgentPendingRequests requests = new();
        ToolApprovalRequestContent approval = new("shared-id", new FunctionCallContent("approved-call", "echo"));
        FunctionCallContent function = new("shared-id", "external");
        Assert.True(requests.TryAdd(approval));
        Assert.True(requests.TryAdd(function));

        // Act
        Assert.True(requests.TryRecordResponse(new FunctionResultContent(function.CallId, "external result")));
        Assert.False(requests.TryRecordResponse(new FunctionResultContent(function.CallId, "duplicate result")));
        Assert.False(requests.TryRecordResponse(new FunctionResultContent("unknown-id", "unmatched result")));
        Assert.False(requests.TryAdd(function));

        // Assert
        Assert.True(requests.HasPendingRequests);
        Assert.Empty(requests.TakeResponses());

        // Act
        Assert.True(requests.TryRecordResponse(approval.CreateResponse(approved: false)));
        var responses = requests.TakeResponses();

        // Assert
        Assert.Equal([approval, function], responses.Select(item => item.Request));
        Assert.False(Assert.IsType<ToolApprovalResponseContent>(responses[0].Response).Approved);
        Assert.Equal("external result", Assert.IsType<FunctionResultContent>(responses[1].Response).Result);
        Assert.Empty(requests.ToArray());
        Assert.False(requests.HasPendingRequests);
    }

    [Fact]
    public async Task ConcurrentDuplicateResponsesAreRecordedOnceAsync()
    {
        // Arrange
        AIAgentPendingRequests requests = new();
        FunctionCallContent request = new("call", "external");
        Assert.True(requests.TryAdd(request));

        // Act
        bool[] accepted = await Task.WhenAll(Enumerable.Range(0, 8).Select(index =>
            Task.Run(() => requests.TryRecordResponse(new FunctionResultContent(request.CallId, index)))));

        // Assert
        Assert.Single(accepted, result => result);
        Assert.IsType<FunctionResultContent>(Assert.Single(requests.TakeResponses()).Response);
        Assert.Empty(requests.ToArray());
    }
}
