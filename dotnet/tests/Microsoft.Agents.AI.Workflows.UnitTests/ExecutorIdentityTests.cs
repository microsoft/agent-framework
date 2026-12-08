// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Text.Json.Serialization.Metadata;
using Microsoft.Agents.AI.Workflows.Checkpointing;
using Microsoft.Agents.AI.Workflows.Execution;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

/// <summary>Tests the identity used to look up workflow executors.</summary>
public sealed class ExecutorIdentityTests
{
    private static readonly JsonSerializerOptions s_jsonOptions = new()
    {
        TypeInfoResolver = new DefaultJsonTypeInfoResolver(),
        Converters = { new ExecutorIdentityConverter() },
    };

    /// <summary>Checkpoint maps keep an unnamed executor separate from named executors.</summary>
    [Fact]
    public void CheckpointKeys_RoundTripNamedAndUnnamedExecutors()
    {
        // Arrange
        Dictionary<ExecutorIdentity, int> original = new()
        {
            [ExecutorIdentity.None] = 10,
            ["worker"] = 20,
        };

        // Act
        string json = JsonSerializer.Serialize(original, s_jsonOptions);
        using JsonDocument document = JsonDocument.Parse(json);
        var restored = JsonSerializer.Deserialize<Dictionary<ExecutorIdentity, int>>(json, s_jsonOptions);

        // Assert
        Assert.Equal(10, document.RootElement.GetProperty(string.Empty).GetInt32());
        Assert.Equal(20, document.RootElement.GetProperty("@worker").GetInt32());
        Assert.NotNull(restored);
        Assert.Equal(10, restored[ExecutorIdentity.None]);
        Assert.Equal(20, restored["WORKER"]);
    }

    /// <summary>Unprefixed named keys are rejected rather than being misread as executor IDs.</summary>
    [Fact]
    public void CheckpointKeys_RejectUnprefixedNamedExecutors()
    {
        // Arrange
        const string Json = """{"worker":20}""";

        // Act
        var error = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize<Dictionary<ExecutorIdentity, int>>(Json, s_jsonOptions));

        // Assert
        Assert.Contains("Invalid ExecutorIdentity key", error.Message, StringComparison.Ordinal);
    }

    /// <summary>Lookups use case-insensitive IDs and keep absent IDs distinct from named executors.</summary>
    [Fact]
    public void IdentityLookup_UsesCaseInsensitiveKeysAndDistinguishesMissingId()
    {
        // Arrange
        ExecutorIdentity worker = "Worker";
        ExecutorIdentity other = "Other";
        ExecutorIdentity absent = ExecutorIdentity.None;
        Dictionary<ExecutorIdentity, string> executors = new()
        {
            [worker] = "named",
            [absent] = "missing",
        };

        // Act
        bool foundWorker = executors.TryGetValue("wOrKeR", out string? named);
        bool foundAbsent = executors.TryGetValue((ExecutorIdentity)(string?)null, out string? missing);

        // Assert
        Assert.True(foundWorker);
        Assert.Equal("named", named);
        Assert.True(foundAbsent);
        Assert.Equal("missing", missing);
        Assert.False(executors.ContainsKey(other));
        Assert.False(absent.Equals(worker));
        Assert.False(worker.Equals(absent));
    }

    /// <summary>Object equality accepts an executor identity or a string ID, not arbitrary objects.</summary>
    [Fact]
    public void ObjectEquality_RecognizesOnlyMatchingIds()
    {
        // Arrange
        ExecutorIdentity worker = "Worker";
        ExecutorIdentity absent = ExecutorIdentity.None;
        ExecutorIdentity same = "worker";

        // Act and Assert
        Assert.True(worker.Equals((object)same));
        Assert.True(worker.Equals((object)"WORKER"));
        Assert.False(worker.Equals((object)"other"));
        Assert.False(worker.Equals(42));
        Assert.False(worker.Equals((object?)null));
        Assert.True(absent.Equals((object?)null));
        Assert.False(absent.Equals((object)worker));
    }
}
