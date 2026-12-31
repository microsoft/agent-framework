// Copyright (c) Microsoft. All rights reserved.

namespace Microsoft.Agents.AI.Monty;

/// <summary>
/// Controls how a mounted directory is exposed to Monty code.
/// </summary>
public enum MontyFileMountMode
{
    /// <summary>
    /// Reads are allowed and writes fail.
    /// </summary>
    ReadOnly,

    /// <summary>
    /// Reads and writes operate directly on the mounted host directory.
    /// </summary>
    /// <remarks>
    /// Do not share the directory between unrelated callers. After cancellation or a timeout,
    /// a host tool that ignores cancellation can still modify files during the next execution.
    /// </remarks>
    ReadWrite,

    /// <summary>
    /// Reads fall through to the host directory and writes remain in an in-memory overlay.
    /// </summary>
    Overlay,

    /// <summary>
    /// The mount is backed by a private temporary directory with all writes retained in memory.
    /// </summary>
    Memory,
}
