// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;

namespace Microsoft.Agents.AI.Compaction;

/// <summary>
/// Shared internal helpers for strategies that operate on <see cref="CompactionGroupKind.ToolCall"/> groups.
/// </summary>
internal static class ToolCallGroupHelpers
{
    /// <summary>
    /// Returns the indices of non-excluded <see cref="CompactionGroupKind.ToolCall"/> groups in chronological
    /// (oldest-first) order that fall outside the trailing <paramref name="minimumPreservedGroups"/> window
    /// of non-system included groups.
    /// </summary>
    internal static List<int> GetEligibleToolCallGroupIndices(CompactionMessageIndex index, int minimumPreservedGroups)
    {
        List<int> nonSystemIncludedIndices = [];
        for (int i = 0; i < index.Groups.Count; i++)
        {
            CompactionMessageGroup group = index.Groups[i];
            if (!group.IsExcluded && group.Kind != CompactionGroupKind.System)
            {
                nonSystemIncludedIndices.Add(i);
            }
        }

        int protectedStart = Math.Max(0, nonSystemIncludedIndices.Count - minimumPreservedGroups);
        HashSet<int> protectedGroupIndices = [];
        for (int i = protectedStart; i < nonSystemIncludedIndices.Count; i++)
        {
            protectedGroupIndices.Add(nonSystemIncludedIndices[i]);
        }

        List<int> eligibleIndices = [];
        for (int i = 0; i < index.Groups.Count; i++)
        {
            CompactionMessageGroup group = index.Groups[i];
            if (!group.IsExcluded && group.Kind == CompactionGroupKind.ToolCall && !protectedGroupIndices.Contains(i))
            {
                eligibleIndices.Add(i);
            }
        }

        return eligibleIndices;
    }
}
