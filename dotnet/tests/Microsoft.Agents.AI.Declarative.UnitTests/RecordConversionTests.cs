// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Agents.ObjectModel;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Declarative.UnitTests;

/// <summary>Tests the conversion of declarative records to CLR values and JSON schemas.</summary>
public sealed class RecordConversionTests
{
    [Fact]
    public void ScalarGetters_FindNestedValuesAndReturnNullForMissingPaths()
    {
        // Arrange
        RecordDataValue record = new(
        [
            new("limits", new RecordDataValue([new("threshold", new NumberDataValue(0.125m)), new("enabled", new BooleanDataValue(false))]))
        ]);

        // Act & Assert
        Assert.Equal(0.125m, record.GetNumber("limits.threshold"));
        Assert.False(record.GetBoolean("limits.enabled"));
        Assert.Null(record.GetNumber("limits.missing"));
        Assert.Null(record.GetBoolean("missing.enabled"));
    }

    [Fact]
    public void ToDictionary_ConvertsValuesToStrings()
    {
        // Arrange
        RecordDataValue record = new([new("label", new StringDataValue("report")), new("limit", new NumberDataValue(42))]);

        // Act
        var result = record.ToDictionary();

        // Assert
        Assert.Equal(2, result.Count);
        Assert.Equal("report", result["label"]);
        Assert.Equal("42", result["limit"]);
    }

    [Fact]
    public void ToObject_PreservesNestedValuesAndTableOrderThroughJson()
    {
        // Arrange
        RecordDataValue record = new(
        [
            new("name", new StringDataValue("report")),
            new("rows", new TableDataValue(
            [
                new RecordDataValue([new("score", new NumberDataValue(2.5m)), new("active", new BooleanDataValue(false))]),
                new RecordDataValue([new("score", new NumberDataValue(1)), new("active", new BooleanDataValue(true))])
            ]))
        ]);

        // Act
        var converted = Assert.IsType<Dictionary<string, object?>>(record.ToObject());
        var roundTrip = JsonSerializer.Deserialize<JsonElement>(JsonSerializer.Serialize(converted));

        // Assert
        Assert.Equal("report", roundTrip.GetProperty("name").GetString());
        Assert.Collection(roundTrip.GetProperty("rows").EnumerateArray(),
            row =>
            {
                Assert.Equal(2.5m, row.GetProperty("score").GetDecimal());
                Assert.False(row.GetProperty("active").GetBoolean());
            },
            row =>
            {
                Assert.Equal(1m, row.GetProperty("score").GetDecimal());
                Assert.True(row.GetProperty("active").GetBoolean());
            });
        Assert.Null(((DataValue?)null).ToObject());
    }

    [Fact]
    public void ToObject_RejectsUnsupportedValueWithTypeInMessage()
    {
        // Arrange
        DataValue date = DateDataValue.Create(new DateTime(2025, 10, 17));

        // Act
        var exception = Assert.Throws<NotSupportedException>(() => date.ToObject());

        // Assert
        Assert.Contains(nameof(DateDataValue), exception.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void GetSchema_AcceptsBothJsonTextAndStructuredRecords(bool useJsonText)
    {
        // Arrange
        const string Json = """{"type":"object","additionalProperties":false,"properties":{"answer":{"type":"string"}}}""";
        DataValue schemaValue = useJsonText ? new StringDataValue(Json) : new RecordDataValue(
        [
            new("type", new StringDataValue("object")),
            new("additionalProperties", new BooleanDataValue(false)),
            new("properties", new RecordDataValue(
            [
                new("answer", new RecordDataValue([new("type", new StringDataValue("string"))]))
            ]))
        ]);

        // Act
        var schema = WrapSchema(schemaValue).GetSchema();

        // Assert
        var schemaValueJson = Assert.IsType<JsonElement>(schema);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(Json), JsonNode.Parse(schemaValueJson.GetRawText())));
    }

    [Fact]
    public void GetSchema_DistinguishesMissingSchemaFromInvalidJson()
    {
        // Arrange
        RecordDataValue missing = new([new("json_schema", new RecordDataValue([]))]);
        var invalid = WrapSchema(new StringDataValue("{"));

        // Act & Assert
        Assert.Null(missing.GetSchema());
        Assert.ThrowsAny<JsonException>(() => invalid.GetSchema());
    }

    [Fact]
    public void GetSchema_ProducesClosedNestedObjectsAndTypedTableItems()
    {
        // Arrange
        var record = new RecordDataType.Builder
        {
            ExtensionData = new RecordDataValue.Builder
            {
                Properties =
                {
                    ["schemaName"] = new StringDataValue("report"),
                    ["schemaDescription"] = new StringDataValue("Generated report")
                }
            },
            Properties =
            {
                ["label"] = new PropertyInfo.Builder { Type = DataType.String, Description = "Report label" },
                ["enabled"] = new PropertyInfo.Builder { Type = DataType.Boolean },
                ["id"] = new PropertyInfo.Builder { Type = DataType.Guid },
                ["created"] = new PropertyInfo.Builder { Type = DateTimeDataType.Instance },
                ["metadata"] = new PropertyInfo.Builder
                {
                    Type = new RecordDataType.Builder
                    {
                        Properties = { ["date"] = new PropertyInfo.Builder { Type = DateDataType.Instance } }
                    }
                },
                ["entries"] = new PropertyInfo.Builder
                {
                    Type = new TableDataType.Builder
                    {
                        Properties =
                        {
                            ["start"] = new PropertyInfo.Builder { Type = TimeDataType.Instance },
                            ["score"] = new PropertyInfo.Builder { Type = DataType.Number }
                        }
                    }
                }
            }
        }.Build();

        // Act
        var format = Assert.IsType<ChatResponseFormatJson>(record.AsChatResponseFormat());

        // Assert
        Assert.Equal("report", format.SchemaName);
        Assert.Equal("Generated report", format.SchemaDescription);
        const string Expected = """
            {
              "type": "object",
              "properties": {
                "label": {"type": "string", "description": "Report label"},
                "enabled": {"type": "boolean"},
                "id": {"type": "string"},
                "created": {"type": "string", "format": "date-time"},
                "metadata": {
                  "type": "object",
                  "properties": {"date": {"type": "string", "format": "date"}},
                  "additionalProperties": false
                },
                "entries": {
                  "type": "array",
                  "items": {
                    "type": "object",
                    "properties": {"start": {"type": "string", "format": "time"}, "score": {"type": "number"}},
                    "additionalProperties": false
                  }
                }
              },
              "additionalProperties": false
            }
            """;
        Assert.NotNull(format.Schema);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(Expected), JsonNode.Parse(format.Schema.Value.GetRawText())));
    }

    [Fact]
    public void AsChatResponseFormat_EmptySchemaDoesNotForceJsonOutput()
    {
        // Arrange
        var record = new RecordDataType.Builder().Build();

        // Act & Assert
        Assert.Null(record.AsChatResponseFormat());
    }

    private static RecordDataValue WrapSchema(DataValue schema) =>
        new([new("json_schema", new RecordDataValue([new("schema", schema)]))]);
}
