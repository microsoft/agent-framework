// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
using System.Diagnostics;
using Microsoft.Agents.AI.Monty.Internal;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class ProcessEnvironmentTests
{
    [Fact]
    public void Configure_RemovesUnlistedEnvironmentVariables()
    {
        // Arrange
        var startInfo = new ProcessStartInfo();
        startInfo.Environment["MONTY_TEST_SECRET"] = "must-not-propagate";

        // Act
        ProcessEnvironment.Configure(startInfo, allowedEnvironment: null);

        // Assert
        Assert.False(startInfo.Environment.ContainsKey("MONTY_TEST_SECRET"));
    }

    [Fact]
    public void Configure_CopiesOnlyExplicitValues()
    {
        // Arrange
        var startInfo = new ProcessStartInfo();

        // Act
        ProcessEnvironment.Configure(
            startInfo,
            new Dictionary<string, string> { ["SAFE_SETTING"] = "value" });

        // Assert
        Assert.Equal("value", startInfo.Environment["SAFE_SETTING"]);
    }
}
