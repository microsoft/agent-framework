// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using Monty.V1;

namespace Microsoft.Agents.AI.Monty.Internal;

internal static class MontyProtocolValidator
{
    internal const int MaxArenaNodes = 20_000;
    private const int MaxReferences = 40_000;
    private const int MaxPrintSegments = 1_024;
    private const int MaxTracebackFrames = 1_024;
    internal const int MaxPendingFutures = 128;

    public static void Validate(WorkerEvent response)
    {
        switch (response.KindCase)
        {
            case WorkerEvent.KindOneofCase.Print:
                if (response.Print.Segments.Count > MaxPrintSegments)
                {
                    throw ProtocolError("too many print segments");
                }
                break;

            case WorkerEvent.KindOneofCase.FunctionCall:
                ValidateFunctionCall(response.FunctionCall);
                break;

            case WorkerEvent.KindOneofCase.OsCall:
                ValidateOsCall(response.OsCall);
                break;

            case WorkerEvent.KindOneofCase.ResolveFutures:
                var ids = response.ResolveFutures.PendingCallIds;
                if (ids.Count is 0 or > MaxPendingFutures || ids.Distinct().Count() != ids.Count)
                {
                    throw ProtocolError("invalid pending futures");
                }
                break;

            case WorkerEvent.KindOneofCase.Complete:
                ValidateArena(response.Complete.Values, [response.Complete.Value]);
                break;

            case WorkerEvent.KindOneofCase.Error:
                ValidateException(response.Error.Exception);
                break;

            case WorkerEvent.KindOneofCase.FatalError:
            case WorkerEvent.KindOneofCase.TypingError:
            case WorkerEvent.KindOneofCase.NameLookup:
            case WorkerEvent.KindOneofCase.Ok:
            case WorkerEvent.KindOneofCase.SessionRefused:
            case WorkerEvent.KindOneofCase.Ping:
                break;

            default:
                throw ProtocolError("event kind is missing or unsupported");
        }
    }

    public static void ValidateFileSystemResponse(ResumeCall response, uint expectedCallId)
    {
        if (response.CallId != expectedCallId)
        {
            throw ProtocolError(
                $"filesystem response call ID {response.CallId} does not match {expectedCallId}");
        }
        if (response.Result is null)
        {
            throw ProtocolError("filesystem response result is missing");
        }

        switch (response.Result.KindCase)
        {
            case ExtFunctionResult.KindOneofCase.ReturnValue:
                ValidateArena(response.Values, [response.Result.ReturnValue]);
                break;
            case ExtFunctionResult.KindOneofCase.Error:
                ValidateException(response.Result.Error);
                break;
            case ExtFunctionResult.KindOneofCase.NotHandled:
                break;
            default:
                throw ProtocolError(
                    $"filesystem response kind {response.Result.KindCase} is invalid");
        }
    }

    private static void ValidateFunctionCall(FunctionCall call)
    {
        if (call.ObjectId is not null)
        {
            throw ProtocolError("host receiver calls are not supported");
        }
        if (call.Args.Count + (2L * call.Kwargs.Count) > MaxReferences)
        {
            throw ProtocolError("too many argument references");
        }
        ValidateArena(call.Values, call.Args.Concat(call.Kwargs.Select(static pair => pair.Key))
            .Concat(call.Kwargs.Select(static pair => pair.Value)));
    }

    private static void ValidateOsCall(OsCall call)
    {
        if (call.CallCase == OsCall.CallOneofCase.None)
        {
            throw ProtocolError("OS call kind is missing");
        }

        var roots = call.CallCase == OsCall.CallOneofCase.Getenv
            ? new[] { call.Getenv.Default }
            : [];
        ValidateArena(call.Values, roots);
    }

    private static void ValidateArena(Arena? arena, IEnumerable<uint> roots)
    {
        if (arena is null)
        {
            if (roots.Any())
            {
                throw ProtocolError("value arena is missing");
            }
            return;
        }

        if (arena.Nodes.Count > MaxArenaNodes || arena.NodeCount > MaxArenaNodes)
        {
            throw ProtocolError("value arena exceeds node limit");
        }

        var references = 0;
        for (var index = 0; index < arena.Nodes.Count; index++)
        {
            var node = arena.Nodes[index];
            switch (node.KindCase)
            {
                case MontyNode.KindOneofCase.None:
                    throw ProtocolError("value node is missing its kind");
                case MontyNode.KindOneofCase.List:
                    ValidateReferences(node.List.Items, index, ref references);
                    break;
                case MontyNode.KindOneofCase.Tuple:
                    ValidateReferences(node.Tuple.Items, index, ref references);
                    break;
                case MontyNode.KindOneofCase.Set:
                    ValidateReferences(node.Set.Items, index, ref references);
                    break;
                case MontyNode.KindOneofCase.FrozenSet:
                    ValidateReferences(node.FrozenSet.Items, index, ref references);
                    break;
                case MontyNode.KindOneofCase.NamedTuple:
                    if (node.NamedTuple.FieldNames.Count != node.NamedTuple.Values.Count)
                    {
                        throw ProtocolError("named tuple field/value counts differ");
                    }
                    ValidateReferences(node.NamedTuple.Values, index, ref references);
                    break;
                case MontyNode.KindOneofCase.Dict:
                    ValidatePairs(node.Dict, index, ref references);
                    break;
                case MontyNode.KindOneofCase.Type:
                    ValidatePairs(node.Type.Attrs, index, ref references);
                    break;
                case MontyNode.KindOneofCase.Module:
                    ValidatePairs(node.Module.Attrs, index, ref references);
                    break;
                case MontyNode.KindOneofCase.ClassInstance:
                    ValidateReference(node.ClassInstance.ClassType, index, ref references);
                    ValidatePairs(node.ClassInstance.Attrs, index, ref references);
                    break;
            }
        }

        foreach (var root in roots)
        {
            if (root >= arena.Nodes.Count)
            {
                throw ProtocolError($"value root {root} is outside the arena");
            }
        }
    }

    private static void ValidatePairs(NodePairs? pairs, int holderIndex, ref int references)
    {
        if (pairs is null)
        {
            return;
        }

        foreach (var pair in pairs.Pairs)
        {
            ValidateReference(pair.Key, holderIndex, ref references);
            ValidateReference(pair.Value, holderIndex, ref references);
        }
    }

    private static void ValidateReferences(
        IEnumerable<uint> values,
        int holderIndex,
        ref int references)
    {
        foreach (var value in values)
        {
            ValidateReference(value, holderIndex, ref references);
        }
    }

    private static void ValidateReference(uint value, int holderIndex, ref int references)
    {
        references++;
        if (references > MaxReferences)
        {
            throw ProtocolError("value arena exceeds reference limit");
        }
        if (value >= holderIndex)
        {
            throw ProtocolError(
                $"value arena reference {value} does not precede holder {holderIndex}");
        }
    }

    private static void ValidateException(RaisedException? exception)
    {
        if (exception is null)
        {
            throw ProtocolError("exception payload is missing");
        }
        if (exception.Traceback.Count > MaxTracebackFrames)
        {
            throw ProtocolError("exception traceback exceeds frame limit");
        }
    }

    private static InvalidOperationException ProtocolError(string message) =>
        new($"Monty worker protocol violation: {message}.");
}
