// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Reflection;
using Microsoft.Extensions.AI;

#pragma warning disable MEAI001 // OpenAIRequestPolicies is experimental

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Test-only reflection inspector for verifying internal <see cref="OpenAIRequestPolicies"/> entries
/// without coupling production code to private SDK fields.
/// </summary>
internal static class OpenAIRequestPoliciesTestInspector
{
    private static readonly FieldInfo? s_entriesField =
        typeof(OpenAIRequestPolicies).GetField("_entries", BindingFlags.Instance | BindingFlags.NonPublic);

    public static bool ContainsPolicy(OpenAIRequestPolicies policies, PipelinePolicy policy)
    {
        if (s_entriesField?.GetValue(policies) is not Array entries)
        {
            return false;
        }

        for (int i = 0; i < entries.Length; i++)
        {
            object? entry = entries.GetValue(i);
            if (entry is null)
            {
                continue;
            }

            Type entryType = entry.GetType();
            PropertyInfo? policyProperty = entryType.GetProperty("Policy", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic);
            object? value = policyProperty is not null
                ? policyProperty.GetValue(entry)
                : entryType.GetField("Policy", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)?.GetValue(entry);

            if (ReferenceEquals(value, policy))
            {
                return true;
            }
        }

        return false;
    }
}
