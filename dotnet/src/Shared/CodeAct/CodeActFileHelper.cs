// Copyright (c) Microsoft. All rights reserved.

using System.IO;

namespace Microsoft.Agents.AI;

internal static class CodeActFileHelper
{
    /// <summary>Infers the media type of a captured file from its extension.</summary>
    public static string GuessMediaType(string path)
    {
#pragma warning disable CA1308 // File extensions are conventionally lowercase.
        var extension = Path.GetExtension(path).ToLowerInvariant();
#pragma warning restore CA1308
        return extension switch
        {
            ".txt" => "text/plain",
            ".json" => "application/json",
            ".xml" => "application/xml",
            ".html" => "text/html",
            ".css" => "text/css",
            ".js" => "application/javascript",
            ".png" => "image/png",
            ".jpg" or ".jpeg" => "image/jpeg",
            ".gif" => "image/gif",
            ".svg" => "image/svg+xml",
            ".pdf" => "application/pdf",
            ".zip" => "application/zip",
            ".csv" => "text/csv",
            ".md" => "text/markdown",
            ".py" => "text/x-python",
            ".cs" => "text/x-csharp",
            _ => "application/octet-stream",
        };
    }
}
