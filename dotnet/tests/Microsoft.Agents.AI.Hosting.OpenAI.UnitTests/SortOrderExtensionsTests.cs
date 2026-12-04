// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Text.Json;
using System.Text.Json.Serialization.Metadata;
using Microsoft.Agents.AI.Hosting.OpenAI.Conversations;
using Microsoft.Agents.AI.Hosting.OpenAI.Models;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>
/// Unit tests for SortOrderExtensions.
/// </summary>
public sealed class SortOrderExtensionsTests
{
    private static readonly JsonSerializerOptions s_jsonOptions = new() { TypeInfoResolver = new DefaultJsonTypeInfoResolver() };

    /// <summary>Wire values are read case-insensitively and written in canonical lowercase.</summary>
    [Theory]
    [InlineData("\"AsC\"", true, "\"asc\"")]
    [InlineData("\"dEsC\"", false, "\"desc\"")]
    public void SortOrderJson_RoundTripsCanonicalWireValue(string input, bool ascending, string expectedJson)
    {
        // Act
        SortOrder order = JsonSerializer.Deserialize<SortOrder>(input, s_jsonOptions);
        string output = JsonSerializer.Serialize(order, s_jsonOptions);

        // Assert
        Assert.Equal(ascending ? SortOrder.Ascending : SortOrder.Descending, order);
        Assert.Equal(expectedJson, output);
    }

    /// <summary>Malformed sort order values have distinct null and invalid-value diagnostics.</summary>
    [Theory]
    [InlineData("null", "SortOrder value cannot be null")]
    [InlineData("\"recent\"", "Invalid SortOrder value: recent")]
    public void SortOrderJson_ReadRejectsInvalidValue(string input, string diagnostic)
    {
        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize<SortOrder>(input, s_jsonOptions));

        // Assert
        Assert.Contains(diagnostic, exception.Message, StringComparison.Ordinal);
    }

    /// <summary>An unsupported enum value cannot be written to the wire.</summary>
    [Fact]
    public void SortOrderJson_WriteRejectsUndefinedEnumValue()
    {
        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Serialize((SortOrder)42, s_jsonOptions));

        // Assert
        Assert.Contains("Invalid SortOrder value: 42", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void ToOrderString_Ascending_ReturnsAsc()
    {
        // Arrange
        const SortOrder Order = SortOrder.Ascending;

        // Act
        string result = Order.ToOrderString();

        // Assert
        Assert.Equal("asc", result);
    }

    [Fact]
    public void ToOrderString_Descending_ReturnsDesc()
    {
        // Arrange
        const SortOrder Order = SortOrder.Descending;

        // Act
        string result = Order.ToOrderString();

        // Assert
        Assert.Equal("desc", result);
    }

    [Fact]
    public void IsAscending_Ascending_ReturnsTrue()
    {
        // Arrange
        const SortOrder Order = SortOrder.Ascending;

        // Act
        bool result = Order.IsAscending();

        // Assert
        Assert.True(result);
    }

    [Fact]
    public void IsAscending_Descending_ReturnsFalse()
    {
        // Arrange
        const SortOrder Order = SortOrder.Descending;

        // Act
        bool result = Order.IsAscending();

        // Assert
        Assert.False(result);
    }
}
