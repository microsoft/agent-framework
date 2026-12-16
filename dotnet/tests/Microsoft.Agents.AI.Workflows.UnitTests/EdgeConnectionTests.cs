// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using Microsoft.Agents.AI.Workflows.Execution;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>Tests the identity and validation rules for workflow connections.</summary>
public sealed class EdgeConnectionTests
{
    /// <summary>Duplicate endpoints on either side cannot form a checked connection.</summary>
    [Theory]
    [InlineData(true, "sourceIds")]
    [InlineData(false, "sinkIds")]
    public void CreateChecked_RejectsRepeatedEndpoints(bool duplicateSource, string parameter)
    {
        // Arrange
        List<string> sources = duplicateSource ? ["producer", "producer"] : ["producer", "reviewer"];
        List<string> sinks = duplicateSource ? ["archive", "publish"] : ["archive", "archive"];

        // Act and Assert
        Assert.Throws<ArgumentException>(parameter, () => EdgeConnection.CreateChecked(sources, sinks));
    }

    /// <summary>Equivalent connections share a key, but reordering either endpoint list changes identity.</summary>
    [Fact]
    public void ConnectionIdentity_PreservesEndpointOrderInLookups()
    {
        // Arrange
        var connection = EdgeConnection.CreateChecked(["producer", "reviewer"], ["archive", "publish"]);
        var sameOrder = EdgeConnection.CreateChecked(["producer", "reviewer"], ["archive", "publish"]);
        var differentSources = EdgeConnection.CreateChecked(["reviewer", "producer"], ["archive", "publish"]);
        var differentSinks = EdgeConnection.CreateChecked(["producer", "reviewer"], ["publish", "archive"]);
        var routes = new Dictionary<EdgeConnection, string> { [connection] = "publish after archiving" };

        // Act
        bool matched = routes.TryGetValue(sameOrder, out string? route);

        // Assert
        Assert.True(matched);
        Assert.Equal("publish after archiving", route);
        Assert.DoesNotContain(differentSources, routes.Keys);
        Assert.DoesNotContain(differentSinks, routes.Keys);
    }
}
