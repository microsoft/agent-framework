// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;

namespace Microsoft.Agents.AI.Monty.Internal;

internal static class MontyTelemetry
{
    public static readonly ActivitySource ActivitySource = new("Microsoft.Agents.AI.Monty");

    private static readonly ConcurrentDictionary<FileIdentity, string> s_hashes = new();

    public static string GetBinarySha256(string path)
    {
        var info = new FileInfo(path);
        var identity = new FileIdentity(info.FullName, info.Length, info.LastWriteTimeUtc.Ticks);
        return s_hashes.GetOrAdd(identity, static value =>
        {
            using var stream = File.OpenRead(value.Path);
            return Convert.ToHexString(SHA256.HashData(stream));
        });
    }

    public static void RecordError(Activity? activity, Exception exception)
    {
        activity?.SetStatus(ActivityStatusCode.Error, exception.GetType().Name);
        activity?.AddEvent(new ActivityEvent(
            "exception",
            tags: new ActivityTagsCollection
            {
                ["exception.type"] = exception.GetType().FullName,
            }));
    }

    private readonly record struct FileIdentity(string Path, long Length, long LastWriteTicks);
}
