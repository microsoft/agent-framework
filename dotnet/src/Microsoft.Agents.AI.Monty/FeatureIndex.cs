// Copyright (c) Microsoft. All rights reserved.

namespace Microsoft.Agents.AI.Monty;

internal enum FeatureIndex
{
    Monty = 76,
}

internal static class FeatureUsageMarker
{
    public static void MarkUsed()
    {
#pragma warning disable MAAI001
        FeatureUsage.MarkUsed((int)FeatureIndex.Monty);
#pragma warning restore MAAI001
    }
}
