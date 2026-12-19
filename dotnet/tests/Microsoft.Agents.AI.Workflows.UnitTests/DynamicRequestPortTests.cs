// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Checkpointing;
using Microsoft.Agents.AI.Workflows.Execution;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public class DynamicRequestPortTests
{
    private sealed class RequestPortTestContext
    {
        private const string PortId = "Port1";
        private const string ExecutorId = "Executor1";

        public RequestPortTestContext()
        {
            this.Executor = new(ExecutorId, PortId);
            this.Executor.AttachRequestContext(this.ExternalRequestContext);
        }

        public TestRunContext RunContext { get; } = new();
        public ExternalRequestContext ExternalRequestContext { get; } = new();

        public DynamicPortsExecutor<string, int> Executor { get; }

        public PortBinding PortBinding => this.Executor.PortBindings[PortId];

        public ExternalRequest Request => this.ExternalRequestContext.ExternalRequests[0];

        public static async ValueTask<RequestPortTestContext> CreateAsync(string requestData = "Request", bool validate = true)
        {
            RequestPortTestContext result = new();

            await result.Executor.PostRequestAsync(PortId, requestData, result.RunContext);

            if (validate)
            {
                Assert.Single(result.ExternalRequestContext.ExternalRequests);
                Assert.All(result.ExternalRequestContext.ExternalRequests, request => Assert.Equal(result.PortBinding.Port.ToPortInfo(), request.PortInfo));
            }

            return result;
        }

        public ValueTask<object?> InvokeExecutorWithResponseAsync(ExternalResponse response)
            => this.Executor.ExecuteCoreAsync(response, new(typeof(ExternalResponse)), this.RunContext.BindWorkflowContext(this.Executor.Id));
    }

    private sealed class ExternalRequestContext : IExternalRequestContext, IExternalRequestSink
    {
        public List<ExternalRequest> ExternalRequests { get; } = new();

        public ValueTask PostAsync(ExternalRequest request)
        {
            this.ExternalRequests.Add(request);
            return default;
        }

        public bool TryCancelRequest(string requestId)
            => this.ExternalRequests.RemoveAll(request => string.Equals(request.RequestId, requestId, StringComparison.Ordinal)) > 0;

        public IExternalRequestSink RegisterPort(RequestPort port)
        {
            return this;
        }
    }

    [Fact]
    public async Task Test_DynamicRequestPort_DeliversExpectedResponseAsync()
    {
        RequestPortTestContext context = await RequestPortTestContext.CreateAsync();

        ExternalRequest request = context.Request;
        await context.InvokeExecutorWithResponseAsync(request.CreateResponse(13));

        string portId = request.PortInfo.PortId;
        Assert.Single(context.Executor.ReceivedResponses);
        Assert.Contains(portId, context.Executor.ReceivedResponses!);
        Assert.Single(context.Executor.ReceivedResponses[portId]);
        Assert.Equal(13, context.Executor.ReceivedResponses[portId].First());
    }

    /// <summary>A wrong payload type is rejected with a port diagnostic, leaving the request usable.</summary>
    [Fact]
    public async Task DynamicRequestPortRejectsWrongPayloadTypesAsync()
    {
        // Arrange
        RequestPortTestContext context = await RequestPortTestContext.CreateAsync("Enter a quantity");
        ExternalRequest request = context.Request;
        RequestPort port = context.PortBinding.Port;

        // Act
        var invalidRequest = Assert.Throws<InvalidOperationException>(() => ExternalRequest.Create(port, 7));
        var invalidResponse = Assert.Throws<InvalidOperationException>(() => request.CreateResponse("seven"));
        await context.InvokeExecutorWithResponseAsync(request.CreateResponse(7));

        // Assert
        Assert.Contains(port.Id, invalidRequest.Message, StringComparison.Ordinal);
        Assert.Contains("request type String", invalidRequest.Message, StringComparison.Ordinal);
        Assert.Contains(port.Id, invalidResponse.Message, StringComparison.Ordinal);
        Assert.Contains("expected response type System.Int32", invalidResponse.Message, StringComparison.Ordinal);
        Assert.Equal(7, Assert.Single(context.Executor.ReceivedResponses[port.Id]));
    }

    [Fact]
    public async Task Test_DynamicRequestPort_ThrowsOnWrongPortAsync()
    {
        RequestPortTestContext context = await RequestPortTestContext.CreateAsync();

        ExternalRequest request = context.Request;
        ExternalRequest fakeRequest = new(RequestPort.Create<string, int>("port2").ToPortInfo(), request.RequestId, request.Data);

        async Task actAsync() => await context.InvokeExecutorWithResponseAsync(fakeRequest.CreateResponse(13));
        TargetInvocationException exception = await Assert.ThrowsAsync<TargetInvocationException>(actAsync);
        Assert.IsType<InvalidOperationException>(exception.InnerException);
    }
}
