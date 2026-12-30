// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Google.Protobuf;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Monty.V1;

namespace Microsoft.Agents.AI.Monty.Internal;

internal sealed class FileSystemBridgeClient(
    MontyProcess process,
    MontyCodeActProviderOptions options,
    IReadOnlyList<MontyFileMount> mounts,
    ILogger logger,
    string executionId)
{
    private const byte RequestConfigure = 0;
    private const byte RequestOsCall = 1;
    private const byte RequestExport = 2;
    private const byte RequestShutdown = 3;
    private const byte ResponseResumeCall = 11;
    private const byte ResponseExport = 12;
    private const byte ResponseOk = 13;
    private const byte ResponseError = 14;

    public static ReadOnlyMemory<byte> BuildConfiguration(MontyCodeActProviderOptions options, IReadOnlyList<MontyFileMount> mounts)
    {
        var config = new FileSystemBridgeConfig(
            mounts.Select(ToBridgeMount).ToList(),
            options.MaxProtocolFrameBytes,
            options.MaxCapturedFiles,
            options.MaxCapturedFileBytes,
            options.MaxTotalCapturedFileBytes);
        // Reserve the tag byte and reject oversized seeds before Base64 encoding.
        int budget = options.MaxProtocolFrameBytes - 1;
        if (mounts.Sum(static mount => mount.InitialFiles.Sum(static file => 4 * ((file.Data.Length + 2L) / 3))) > budget
            || !MontyValueConverter.TrySerializeBounded(config, FileSystemBridgeJsonContext.Default.FileSystemBridgeConfig, budget, out var json))
        {
            throw new InvalidOperationException($"Monty filesystem configuration exceeded the {options.MaxProtocolFrameBytes}-byte frame limit.");
        }
        return json;
    }

    public async Task ConfigureAsync(ReadOnlyMemory<byte> json, CancellationToken cancellationToken)
    {
        await process.WriteAsync(json, cancellationToken, RequestConfigure).ConfigureAwait(false);
        _ = await this.ReadAsync(ResponseOk, cancellationToken).ConfigureAwait(false);
        logger.FileSystemBridgeStarted(executionId, process.Id, mounts.Count);
    }

    public async Task<ClientRequest> HandleAsync(OsCall call, CancellationToken cancellationToken)
    {
        await process.WriteAsync(call.ToByteArray(), cancellationToken, RequestOsCall).ConfigureAwait(false);
        var body = await this.ReadAsync(ResponseResumeCall, cancellationToken).ConfigureAwait(false);
        var request = ClientRequest.Parser.ParseFrom(body.Span);
        if (request.KindCase != ClientRequest.KindOneofCase.ResumeCall)
        {
            throw new InvalidOperationException("Filesystem bridge returned a non-resume response.");
        }
        MontyProtocolValidator.ValidateFileSystemResponse(request.ResumeCall, call.CallId);
        return request;
    }

    public async Task<List<AIContent>> CaptureFilesAsync(CancellationToken cancellationToken)
    {
        await process.WriteAsync(default, cancellationToken, RequestExport).ConfigureAwait(false);
        var body = await this.ReadAsync(ResponseExport, cancellationToken).ConfigureAwait(false);
        var export = JsonSerializer.Deserialize(body.Span, FileSystemBridgeJsonContext.Default.FileSystemBridgeExport);
        if (export?.Files is null || export.Files.Count > options.MaxCapturedFiles || export.Omitted < 0)
        {
            throw new InvalidOperationException("Invalid Monty filesystem export.");
        }

        var contents = new List<AIContent>();
        var paths = new HashSet<string>(StringComparer.Ordinal);
        int totalBytes = 0;
        foreach (var file in export.Files)
        {
            if (file is null || !paths.Add(file.Path))
            {
                throw new InvalidOperationException("Invalid or duplicate Monty file capture.");
            }
            var mount = MontyFileMountHelper.FindMount(mounts, file.Path);
            if (mount?.CaptureWrites is not true || mount.Mode == MontyFileMountMode.ReadOnly
                || string.Equals(file.Path, mount.MountPath, StringComparison.Ordinal)
                || !string.Equals(file.Path, MontyFileMountHelper.NormalizeMountPath(file.Path), StringComparison.Ordinal)
                || file.DataBase64.Length > options.MaxCapturedFileBytes
                || file.DataBase64.Length > options.MaxTotalCapturedFileBytes - totalBytes)
            {
                throw new InvalidOperationException("Invalid Monty file capture or capture limit exceeded.");
            }

            var mediaType = mount.InitialFiles.FirstOrDefault(initial =>
                string.Equals(mount.MountPath.TrimEnd('/') + "/" + initial.Path, file.Path, StringComparison.Ordinal))?.MediaType
                ?? CodeActFileHelper.GuessMediaType(file.Path);
            contents.Add(new DataContent(file.DataBase64, mediaType)
            {
                AdditionalProperties = new AdditionalPropertiesDictionary { ["path"] = file.Path },
            });
            totalBytes += file.DataBase64.Length;
        }

        if (export.Omitted > 0)
        {
            contents.Add(new TextContent("[files omitted: unreadable files or capture limits exceeded]"));
        }
        logger.FilesCaptured(executionId, export.Files.Count, export.Omitted, totalBytes);
        return contents;
    }

    public async Task StopAsync(CancellationToken cancellationToken)
    {
        await process.WriteAsync(default, cancellationToken, RequestShutdown).ConfigureAwait(false);
        _ = await this.ReadAsync(ResponseOk, cancellationToken).ConfigureAwait(false);
        await process.WaitForExitAsync(cancellationToken).ConfigureAwait(false);
        logger.FileSystemBridgeStopped(executionId);
    }

    private async Task<ReadOnlyMemory<byte>> ReadAsync(byte expectedTag, CancellationToken cancellationToken)
    {
        var response = await process.ReadAsync(cancellationToken).ConfigureAwait(false);
        if (response[0] == ResponseError)
        {
            throw new InvalidOperationException(options.IncludeDetailedErrors
                ? "Monty filesystem bridge failed: " + Encoding.UTF8.GetString(response.AsSpan(1))
                : "Monty filesystem bridge failed.");
        }
        if (response[0] != expectedTag)
        {
            throw new InvalidOperationException("Unexpected Monty filesystem bridge response.");
        }

        return response.AsMemory(1);
    }

    private static FileSystemBridgeMount ToBridgeMount(MontyFileMount mount) =>
        new(
            mount.MountPath,
            mount.Mode switch
            {
                MontyFileMountMode.ReadOnly => "read_only",
                MontyFileMountMode.ReadWrite => "read_write",
                MontyFileMountMode.Overlay => "overlay",
                MontyFileMountMode.Memory => "memory",
                _ => throw new InvalidOperationException($"Unsupported mount mode {mount.Mode}."),
            },
            mount.HostPath,
            mount.InitialFiles.Select(static file => new FileSystemBridgeInitialFile(file.Path, file.Data)).ToList(),
            mount.WriteBytesLimit,
            mount.MemoryUsageLimit,
            mount.CaptureWrites);
}
