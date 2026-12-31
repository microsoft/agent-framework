// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json.Serialization;

namespace Microsoft.Agents.AI.Monty.Internal;

internal sealed record FileSystemBridgeConfig(
    IReadOnlyList<FileSystemBridgeMount> Mounts,
    int MaxFrameBytes,
    int MaxFiles,
    int MaxFileBytes,
    int MaxExportBytes);

internal sealed record FileSystemBridgeMount(
    string VirtualPath,
    string Mode,
    string? HostPath,
    IReadOnlyList<FileSystemBridgeInitialFile> InitialFiles,
    ulong? WriteBytesLimit,
    ulong MemoryUsageLimit,
    bool CaptureWrites);

internal sealed record FileSystemBridgeInitialFile(string Path, ReadOnlyMemory<byte> DataBase64);

internal sealed record FileSystemBridgeExport(
    IReadOnlyList<FileSystemBridgeExportFile> Files,
    int Omitted);

internal sealed record FileSystemBridgeExportFile(string Path, byte[] DataBase64);

[JsonSourceGenerationOptions(
    PropertyNamingPolicy = JsonKnownNamingPolicy.CamelCase,
    RespectNullableAnnotations = true,
    RespectRequiredConstructorParameters = true)]
[JsonSerializable(typeof(FileSystemBridgeConfig))]
[JsonSerializable(typeof(FileSystemBridgeExport))]
internal sealed partial class FileSystemBridgeJsonContext : JsonSerializerContext;
