// Copyright (c) Microsoft. All rights reserved.

using System;

namespace Microsoft.Agents.AI.Monty;

/// <summary>
/// Resource limits enforced by the Monty interpreter.
/// </summary>
public sealed class MontyResourceLimits
{
    /// <summary>
    /// Gets or sets the maximum memory available to sandboxed code, in bytes.
    /// </summary>
    public ulong? MaxMemoryBytes { get; set; } = 64UL * 1024 * 1024;

    /// <summary>
    /// Gets or sets the maximum execution time for one code feed. Set to <see langword="null"/>
    /// to disable this limit without disabling the parent timeout.
    /// </summary>
    public TimeSpan? MaxFeedDuration { get; set; } = TimeSpan.FromSeconds(30);

    /// <summary>
    /// Gets or sets the maximum execution time for one feed or resume turn.
    /// </summary>
    public TimeSpan? MaxTurnDuration { get; set; } = TimeSpan.FromSeconds(5);

    /// <summary>
    /// Gets or sets the maximum recursion depth.
    /// </summary>
    public ulong? MaxRecursionDepth { get; set; } = 1_000;

    /// <summary>
    /// Gets or sets the maximum number of host suspensions in one session.
    /// A <see langword="null"/> value selects the protocol default of 1,000.
    /// </summary>
    public ulong? MaxSuspensions { get; set; } = 128;

    /// <summary>
    /// Gets or sets the garbage-collection interval.
    /// </summary>
    public ulong? GarbageCollectionInterval { get; set; }

    /// <summary>
    /// Gets or sets the maximum cumulative system-sleep duration. Set to zero to prohibit positive sleeps.
    /// </summary>
    public TimeSpan? MaxTotalSleepDuration { get; set; }

    internal MontyResourceLimits Snapshot()
    {
        var snapshot = (MontyResourceLimits)this.MemberwiseClone();
        if (snapshot.MaxFeedDuration is { } feed)
        {
            ArgumentOutOfRangeException.ThrowIfLessThan(feed, TimeSpan.FromMicroseconds(1), nameof(this.MaxFeedDuration));
        }
        if (snapshot.MaxTurnDuration is { } turn)
        {
            ArgumentOutOfRangeException.ThrowIfLessThan(turn, TimeSpan.FromMicroseconds(1), nameof(this.MaxTurnDuration));
        }
        if (snapshot.MaxTotalSleepDuration is { } sleep && sleep != TimeSpan.Zero)
        {
            ArgumentOutOfRangeException.ThrowIfLessThan(sleep, TimeSpan.FromMicroseconds(1), nameof(this.MaxTotalSleepDuration));
        }
        return snapshot;
    }
}
