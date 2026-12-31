// Copyright (c) Microsoft. All rights reserved.

using System;
using Microsoft.Agents.AI.Monty.Internal;

namespace Microsoft.Agents.AI.Monty.UnitTests;

internal static class MontyTestRuntime
{
    public static void Require(bool fileSystem = false)
    {
        // An explicitly configured executable (including CI provisioning) must work, not skip.
        try
        {
            _ = MontyRuntimeResolver.ResolveMontyExecutable(null);
        }
        catch (InvalidOperationException) when (Environment.GetEnvironmentVariable(MontyRuntimeResolver.MontyExecutableEnvironmentVariable) is null)
        {
            Assert.Skip("Install Monty 1.7 in the test output's native directory or set MONTY_EXECUTABLE_PATH.");
        }

        if (fileSystem)
        {
            try
            {
                _ = MontyRuntimeResolver.ResolveFileSystemBridgeExecutable(null);
            }
            catch (InvalidOperationException) when (Environment.GetEnvironmentVariable(MontyRuntimeResolver.FileSystemBridgeEnvironmentVariable) is null)
            {
                Assert.Skip("Install the filesystem bridge in the test output's native directory or set MONTY_FS_BRIDGE_PATH.");
            }
        }
    }

    public static void RequireHostMount()
    {
        Assert.SkipWhen(OperatingSystem.IsWindows(), "Host-directory mounts are intentionally disabled on Windows.");
        Require(fileSystem: true);
    }
}
