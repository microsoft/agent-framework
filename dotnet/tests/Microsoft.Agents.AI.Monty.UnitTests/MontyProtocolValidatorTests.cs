// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using Microsoft.Agents.AI.Monty.Internal;
using Monty.V1;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class MontyProtocolValidatorTests
{
    [Fact]
    public void Validate_RejectsUnrequestedStreamsAndIncompleteEvents()
    {
        // Arrange
        var streamed = new WorkerEvent { StreamedCalls = new StreamedCalls() };
        var failed = new WorkerEvent { Error = new Error() };
        var completed = new WorkerEvent { Complete = new Complete() };

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(new WorkerEvent { Ping = new Ping() }));
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(streamed));
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(failed));
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(completed));
    }

    [Fact]
    public void Validate_BoundsPrintSegmentsAndTracebackFramesEvenForShortMessages()
    {
        // Arrange
        var print = new Print { Segments = { Enumerable.Repeat(new PrintSegment { Text = "." }, 1_024) } };
        var exception = new RaisedException { Traceback = { Enumerable.Repeat(new StackFrame(), 1_024) } };
        var output = new WorkerEvent { Print = print };
        var failure = new WorkerEvent { Error = new Error { Exception = exception } };
        MontyProtocolValidator.Validate(output);
        MontyProtocolValidator.Validate(failure);

        // Act
        print.Segments.Add(new PrintSegment { Text = "." });
        exception.Traceback.Add(new StackFrame());

        // Assert
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(output));
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(failure));
    }

    [Fact]
    public void Validate_RejectsForwardArenaReference()
    {
        // Arrange
        var arena = new Arena { NodeCount = 1 };
        var indexes = new Indexes();
        indexes.Items.Add(0);
        arena.Nodes.Add(new MontyNode { List = indexes });
        var response = new WorkerEvent
        {
            Complete = new Complete
            {
                Values = arena,
                Value = 0,
            },
        };

        // Act
        var exception = Assert.Throws<InvalidOperationException>(
            () => MontyProtocolValidator.Validate(response));

        // Assert
        Assert.Contains("protocol violation", exception.Message);
    }

    [Fact]
    public void Validate_RejectsMalformedNestedValuesEvenWhenTheRootIsValid()
    {
        // Arrange
        var values = new Arena { Nodes = { new MontyNode { Str = "name" }, new MontyNode() } };
        var response = new WorkerEvent { Complete = new Complete { Values = values, Value = 1 } };
        var attributes = new NodePairs { Pairs = { new NodePair { Key = 0, Value = 1 } } };

        // Act and assert
        values.Nodes[1].NamedTuple = new NamedTupleNode { FieldNames = { "name" } };
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
        values.Nodes[1].Module = new ModuleNode { Attrs = attributes };
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
        values.Nodes[1].ClassInstance = new ClassInstanceNode { ClassType = 0, Attrs = attributes };
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
        values.Nodes[1].Type = new global::Monty.V1.Type { Attrs = attributes };
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
    }

    [Fact]
    public void Validate_BoundsReferencesAcrossContainersRegardlessOfTheNodeCountHint()
    {
        // Arrange
        var children = new Indexes { Items = { Enumerable.Repeat(0u, 25_000) } };
        var values = new Arena { Nodes = { new MontyNode { Int = 42 }, new MontyNode { Tuple = children } } };
        var response = new WorkerEvent { Complete = new Complete { Values = values, Value = 1 } };
        MontyProtocolValidator.Validate(response);

        // Act
        values.Nodes.Add(new MontyNode { List = children });
        var error = Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));

        // Assert
        Assert.Contains("reference limit", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void Validate_EnforcesNodeAndArgumentLimitsIndependently()
    {
        // Arrange
        var values = new Arena { Nodes = { new MontyNode { Str = "key" } } };
        var call = new FunctionCall { Values = values, Kwargs = { Enumerable.Repeat(new NodePair(), 20_000) } };
        var request = new WorkerEvent { FunctionCall = call };
        MontyProtocolValidator.Validate(request);

        // Act and assert
        call.Args.Add(0);
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(request));
        call.Args.Clear();
        values.NodeCount = MontyProtocolValidator.MaxArenaNodes + 1;
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(request));
    }

    [Fact]
    public void Validate_RejectsMissingOsCallKind()
    {
        // Arrange
        var response = new WorkerEvent
        {
            OsCall = new OsCall { CallId = 1 },
        };

        // Act
        var exception = Assert.Throws<InvalidOperationException>(
            () => MontyProtocolValidator.Validate(response));

        // Assert
        Assert.Contains("OS call kind is missing", exception.Message);
    }

    [Fact]
    public void Validate_RejectsMissingDuplicateAndExcessiveFutureIds()
    {
        // Arrange
        var futures = new ResolveFutures();
        var response = new WorkerEvent { ResolveFutures = futures };

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
        futures.PendingCallIds.Add([2u, 2u]);
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
        futures.PendingCallIds.Clear();
        for (uint i = 0; i <= MontyProtocolValidator.MaxPendingFutures; i++)
        {
            futures.PendingCallIds.Add(i);
        }
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
    }

    [Fact]
    public void Validate_RejectsReceiverDispatchAndMissingKeywordValues()
    {
        // Arrange
        var call = new FunctionCall { FunctionName = "query", ObjectId = new Uuid() };
        var response = new WorkerEvent { FunctionCall = call };

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
        call.ObjectId = null;
        call.Kwargs.Add(new NodePair { Key = 0, Value = 1 });
        call.Values = new Arena { Nodes = { new MontyNode { Str = "quantity" } } };
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.Validate(response));
    }

    [Fact]
    public void ValidateFileSystemResponse_RequiresMatchingCallAndCompleteValue()
    {
        // Arrange
        var response = new ResumeCall
        {
            CallId = 7,
            Result = new ExtFunctionResult { ReturnValue = 0 },
            Values = new Arena { Nodes = { new MontyNode() } },
        };

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.ValidateFileSystemResponse(response, 8));
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.ValidateFileSystemResponse(response, 7));
        response.Values.Nodes[0].Int = 1;
        MontyProtocolValidator.ValidateFileSystemResponse(response, 7);
        response.Result = new ExtFunctionResult { NotHandled = new Unit() };
        response.Values = null;
        MontyProtocolValidator.ValidateFileSystemResponse(response, 7);
        response.Result = new ExtFunctionResult { Future = 7 };
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.ValidateFileSystemResponse(response, 7));
        response.Result = null;
        Assert.Throws<InvalidOperationException>(() => MontyProtocolValidator.ValidateFileSystemResponse(response, 7));
    }
}
