// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Globalization;
using System.Numerics;
using System.Text.Json;
using Microsoft.Agents.AI.Monty.Internal;
using Monty.V1;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class MontyValueConverterTests
{
    [Fact]
    public void AppendAndDecode_JsonValue_RoundTrips()
    {
        // Arrange
        var expected = JsonElement.Parse(
            """
            {
              "name": "monty",
              "values": [1, true, null, 4.5],
              "nested": { "answer": 42 }
            }
            """);
        var arena = new Arena();

        // Act
        var root = MontyValueConverter.Append(arena, expected);
        var actual = MontyValueConverter.Decode(arena, root, 1024);

        // Assert
        Assert.True(JsonElement.DeepEquals(expected, actual));
        Assert.Equal((uint)arena.Nodes.Count, arena.NodeCount);
    }

    [Fact]
    public void Append_RejectsHostValuesParsedWithAnExcessiveDepth()
    {
        // Arrange
        var value = JsonElement.Parse(new string('[', 100) + "1" + new string(']', 100), new JsonDocumentOptions { MaxDepth = 128 });
        var arena = new Arena();

        // Act
        var error = Assert.Throws<InvalidOperationException>(() => MontyValueConverter.Append(arena, value));

        // Assert
        Assert.Contains("nested", error.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("18446744073709551615", false, "FFFFFFFFFFFFFFFF")]
    [InlineData("18446744073709551617", false, "010000000000000001")]
    [InlineData("-9223372036854775809", true, "8000000000000001")]
    public void Append_LargeIntegersPreserveSignAndMagnitude(string number, bool negative, string magnitude)
    {
        // Arrange
        var arena = new Arena();

        // Act
        uint root = MontyValueConverter.Append(arena, JsonElement.Parse(number));

        // Assert
        var integer = arena.Nodes[(int)root].Bigint;
        Assert.Equal(negative, integer.Negative);
        Assert.Equal(magnitude, Convert.ToHexString(integer.Magnitude.Span));
        Assert.Equal(number, MontyValueConverter.Decode(arena, root, 128).GetString());
    }

    [Fact]
    public void Append_EnforcesExactIntegerMagnitudeAndBoundsDecimalParsing()
    {
        // Arrange
        var firstInvalid = BigInteger.One << (1_800 * 8);
        var maximum = JsonElement.Parse((firstInvalid - 1).ToString(CultureInfo.InvariantCulture));
        var overflow = JsonElement.Parse(firstInvalid.ToString(CultureInfo.InvariantCulture));
        var excessive = JsonElement.Parse(new string('9', 100_000));
        var arena = new Arena();

        // Act
        uint root = MontyValueConverter.Append(arena, maximum);

        // Assert
        Assert.Equal(1_800, arena.Nodes[(int)root].Bigint.Magnitude.Length);
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.Append(arena, overflow));
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.Append(arena, excessive));
    }

    [Theory]
    [InlineData("1e3", 1000)]
    [InlineData("-1.25E-1", -0.125)]
    public void Append_ExponentNumbersRemainFloatingPoint(string number, double expected)
    {
        // Arrange
        var arena = new Arena();

        // Act
        uint root = MontyValueConverter.Append(arena, JsonElement.Parse(number));

        // Assert
        Assert.Equal(expected, arena.Nodes[(int)root].Float);
    }

    [Fact]
    public void Decode_DictionaryWithNonStringKey_StringifiesKey()
    {
        // Arrange
        var arena = new Arena { NodeCount = 3 };
        arena.Nodes.Add(new MontyNode { Int = 7 });
        arena.Nodes.Add(new MontyNode { Str = "value" });
        arena.Nodes.Add(new MontyNode
        {
            Dict = new NodePairs
            {
                Pairs =
                {
                    new NodePair { Key = 0, Value = 1 },
                },
            },
        });

        // Act
        var actual = MontyValueConverter.Decode(arena, 2, 1024);

        // Assert
        Assert.Equal("value", actual.GetProperty("7").GetString());
    }

    [Fact]
    public void Decode_RejectsNestedDictionaryKeysThatCollideAfterStringification()
    {
        // Arrange
        var arena = new Arena
        {
            Nodes =
            {
                new MontyNode { Int = 7 },
                new MontyNode { Str = "7" },
                new MontyNode
                {
                    Dict = new NodePairs { Pairs = { new NodePair { Key = 0, Value = 0 }, new NodePair { Key = 1, Value = 1 } } },
                },
                new MontyNode { List = new Indexes { Items = { 2 } } },
                new MontyNode { Str = "argument" },
            },
        };
        var call = new FunctionCall { Values = arena, Kwargs = { new NodePair { Key = 4, Value = 3 } } };

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.Decode(arena, 3, 1024));
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.DecodeArguments(call, 1024, out _));
    }

    [Theory]
    [InlineData(16, true)]
    [InlineData(65, false)]
    public void Decode_BoundsExpandedValuesNotOnlyWireNodes(int levels, bool shared)
    {
        // Arrange
        var arena = new Arena { Nodes = { new MontyNode { Int = 1 } } };
        for (uint index = 0; index < levels; index++)
        {
            var items = new Indexes { Items = { index } };
            if (shared)
            {
                items.Items.Add(index);
            }
            arena.Nodes.Add(new MontyNode { Tuple = items });
        }

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.Decode(arena, (uint)levels, 1024 * 1024));
    }

    [Fact]
    public void DecodeArguments_ChargesRepeatedEscapedValuesAndRequiresUniqueStringKeys()
    {
        // Arrange
        var call = new FunctionCall
        {
            Values = new Arena
            {
                Nodes = { new MontyNode { Str = "a" }, new MontyNode { Str = "b" }, new MontyNode { Str = "<<<" } },
            },
            Kwargs = { new NodePair { Key = 0, Value = 2 }, new NodePair { Key = 1, Value = 2 } },
        };

        // Act and assert
        _ = MontyValueConverter.DecodeArguments(call, 128, out var bytes);
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.DecodeArguments(call, bytes - 1, out _));
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.DecodeArguments(call, 32, out _));
        call.Values.Nodes[1].Str = "a";
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.DecodeArguments(call, 128, out _));
        call.Values.Nodes[1].Int = 5;
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.DecodeArguments(call, 128, out _));
    }

    [Fact]
    public void Decode_PreservesDecimalsAndSignedTimeOffsets()
    {
        // Arrange
        var arena = new Arena
        {
            Nodes =
            {
                new MontyNode { Decimal = "1234.5600" },
                new MontyNode { Time = new Time { Hour = 3, OffsetSeconds = -1800 } },
                new MontyNode { Datetime = new global::Monty.V1.DateTime { Year = 2026, Month = 5, Day = 1, OffsetSeconds = 3601 } },
                new MontyNode { List = new Indexes { Items = { 0, 1, 2 } } },
            },
        };

        // Act
        var value = MontyValueConverter.Decode(arena, 3, 256);

        // Assert
        Assert.Equal("1234.5600", value[0].GetString());
        Assert.Equal("03:00:00.000000-00:30", value[1].GetString());
        Assert.Equal("2026-05-01T00:00:00.000000+01:00:01", value[2].GetString());
    }

    [Fact]
    public void Decode_RejectsNonFiniteNumbersAndInvalidOffsets()
    {
        // Arrange
        var arena = new Arena
        {
            Nodes =
            {
                new MontyNode { Float = double.NaN },
                new MontyNode { Time = new Time { OffsetSeconds = 86_400 } },
            },
        };

        // Act and assert
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.Decode(arena, 0, 256));
        Assert.Throws<InvalidOperationException>(() => MontyValueConverter.Decode(arena, 1, 256));
    }
}
