// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics;

namespace Microsoft.Agents.AI.Monty.Internal;

internal static class ProcessEnvironment
{
    public static void Configure(
        ProcessStartInfo startInfo,
        IReadOnlyDictionary<string, string>? allowedEnvironment)
    {
        startInfo.Environment.Clear();

        if (allowedEnvironment is not null)
        {
            foreach (var pair in allowedEnvironment)
            {
                startInfo.Environment[pair.Key] = pair.Value;
            }
        }

        if (OperatingSystem.IsWindows())
        {
            CopySystemVariableIfMissing(startInfo, "SYSTEMROOT");
            CopySystemVariableIfMissing(startInfo, "TEMP");
            CopySystemVariableIfMissing(startInfo, "TMP");
        }
    }

    private static void CopySystemVariableIfMissing(ProcessStartInfo startInfo, string name)
    {
        if (startInfo.Environment.ContainsKey(name))
        {
            return;
        }

        var value = Environment.GetEnvironmentVariable(name);
        if (!string.IsNullOrEmpty(value))
        {
            startInfo.Environment[name] = value;
        }
    }
}
