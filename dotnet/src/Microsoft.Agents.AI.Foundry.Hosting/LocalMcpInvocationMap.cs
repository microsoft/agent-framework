// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;

namespace Microsoft.Agents.AI.Foundry.Hosting;

/// <summary>
/// Preserves locally executed MCP call metadata when approval middleware handles the call entirely
/// inside the agent and removes the call/approval request before Hosting observes the stream.
/// </summary>
internal static class LocalMcpInvocationMap
{
    public const string StateBagKey = "Microsoft.Agents.AI.Foundry.Hosting.LocalMcpInvocationMap";

    private static readonly ConditionalWeakTable<AgentSessionStateBag, object> s_gates = new();

    internal sealed class CallEntry
    {
        public string FunctionName { get; set; } = string.Empty;
        public string ToolName { get; set; } = string.Empty;
        public string ServerLabel { get; set; } = string.Empty;
        public string Arguments { get; set; } = "{}";
    }

    public static void Record(
        AgentSessionStateBag stateBag,
        string callId,
        string functionName,
        string toolName,
        string serverLabel,
        string arguments)
    {
        lock (GetGate(stateBag))
        {
            // Copy before mutation so session serialization never observes a dictionary
            // being changed by another concurrently invoked tool.
            var map = stateBag.GetValue<Dictionary<string, CallEntry>>(StateBagKey, FoundryHostingJsonUtilities.StateBagOptions) is { } existing
                ? new Dictionary<string, CallEntry>(existing, StringComparer.Ordinal)
                : new Dictionary<string, CallEntry>(StringComparer.Ordinal);
            map[callId] = new CallEntry
            {
                FunctionName = functionName,
                ToolName = toolName,
                ServerLabel = serverLabel,
                Arguments = arguments,
            };
            stateBag.SetValue(StateBagKey, map, FoundryHostingJsonUtilities.StateBagOptions);
        }
    }

    public static CallEntry? Consume(AgentSessionStateBag? stateBag, string callId)
    {
        if (stateBag is null)
        {
            return null;
        }

        lock (GetGate(stateBag))
        {
            Dictionary<string, CallEntry>? existing =
                stateBag.GetValue<Dictionary<string, CallEntry>>(StateBagKey, FoundryHostingJsonUtilities.StateBagOptions);
            if (existing is null || !existing.TryGetValue(callId, out CallEntry? entry))
            {
                return null;
            }

            var map = new Dictionary<string, CallEntry>(existing, StringComparer.Ordinal);
            _ = map.Remove(callId);
            if (map.Count == 0)
            {
                stateBag.TryRemoveValue(StateBagKey);
            }
            else
            {
                stateBag.SetValue(StateBagKey, map, FoundryHostingJsonUtilities.StateBagOptions);
            }

            return entry;
        }
    }

    private static object GetGate(AgentSessionStateBag stateBag) =>
        s_gates.GetValue(stateBag, static _ => new object());
}
