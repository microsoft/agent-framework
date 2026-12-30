// Copyright (c) Microsoft. All rights reserved.

using System;
using Microsoft.Agents.AI.Monty.Internal;

namespace Microsoft.Agents.AI.Monty;

/// <summary>
/// An initial file supplied to a <see cref="MontyFileMountMode.Memory"/> mount.
/// </summary>
public sealed class MontyFile
{
    private readonly byte[] _data;

    /// <summary>
    /// Initializes a new instance of the <see cref="MontyFile"/> class.
    /// </summary>
    /// <param name="path">A relative POSIX-style path within the memory mount.</param>
    /// <param name="data">The file contents.</param>
    /// <param name="mediaType">Optional media type used when the file is returned as output.</param>
    public MontyFile(string path, ReadOnlyMemory<byte> data, string? mediaType = null)
    {
        this.Path = MontyFileMountHelper.NormalizeRelativePath(path);
        this._data = data.ToArray();
        this.MediaType = mediaType;
    }

    /// <summary>
    /// Gets the relative path within the memory mount.
    /// </summary>
    public string Path { get; }

    /// <summary>
    /// Gets the file contents.
    /// </summary>
    public ReadOnlyMemory<byte> Data => this._data;

    /// <summary>
    /// Gets the optional media type.
    /// </summary>
    public string? MediaType { get; }
}
