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
