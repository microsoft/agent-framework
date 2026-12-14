// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using Microsoft.Agents.AI.Workflows.Declarative.Extensions;
using Microsoft.Agents.AI.Workflows.Declarative.Kit;

namespace Microsoft.Agents.AI.Workflows.Declarative.UnitTests.Extensions;

public sealed class JsonDocumentExtensionsTests
{
    /// <summary>An empty nested table is retained as a list, not confused with an absent value.</summary>
    [Fact]
    public void ParseRecord_PreservesAnExplicitlyEmptyNestedTable()
    {
        // Arrange
        using var document = JsonDocument.Parse("""{"items":[],"label":"inventory"}""");
        var schema = VariableType.Record([("items", VariableType.ListType), ("label", typeof(string))]);

        // Act
        var record = document.ParseRecord(schema);

        // Assert
        Assert.Empty(Assert.IsType<List<object?>>(record["items"]));
        Assert.Equal("inventory", record["label"]);
    }

    /// <summary>A parsed response retains nested primitive lists and the explicit null field in a record.</summary>
    [Fact]
    public void ParseJsonValue_PreservesNestedListsAndExplicitNull()
    {
        // Arrange
        const string Json = """{"measurements":[[1,2],[],[3]],"notes":null}""";
        using var document = JsonDocument.Parse(Json);

        // Act
        var result = document.ParseJsonValue(Json);

        // Assert
        var record = Assert.IsType<Dictionary<string, object?>>(result);
        Assert.Null(record["notes"]);
        Assert.Collection(Assert.IsType<List<object?>>(record["measurements"]),
            row => Assert.Equal(new object?[] { 1m, 2m }, Assert.IsType<List<object?>>(row)),
            row => Assert.Empty(Assert.IsType<List<object?>>(row)),
            row => Assert.Equal(3m, Assert.Single(Assert.IsType<List<object?>>(row))));
    }

    /// <summary>Without a declared schema, a nested object retains its own names and native scalar values.</summary>
    [Fact]
    public void ParseRecord_PreservesNestedObjectWithoutSchema()
    {
        // Arrange
        using var document = JsonDocument.Parse("""{"item":{"sku":"P-20","count":4,"note":null}}""");

        // Act
        var record = document.ParseRecord(VariableType.RecordType);

        // Assert
        var item = Assert.IsType<Dictionary<string, object?>>(record["item"]);
        Assert.Equal("P-20", Assert.IsType<string>(item["sku"]));
        Assert.Equal(4, Assert.IsType<int>(item["count"]));
        Assert.Null(item["note"]);
    }

    /// <summary>Typed arrays accept compatible null entries even when all entries are null.</summary>
    [Fact]
    public void ParseList_AllNullEntriesRequireADeclaredElementType()
    {
        // Arrange
        using var document = JsonDocument.Parse("[null,null]");

        // Act
        var declared = document.ParseList(typeof(string[]));
        var exception = Assert.Throws<DeclarativeActionException>(() => document.ParseList(VariableType.ListType));

        // Assert
        Assert.Collection(declared, Assert.Null, Assert.Null);
        Assert.Contains("Unable to determine element type", exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Invalid input values are reported with the name of the workflow field that failed conversion.</summary>
    [Theory]
    [InlineData("""{"scheduled":"not-a-date"}""", "scheduled", typeof(DateTime))]
    [InlineData("""{"quantity":null}""", "quantity", typeof(int))]
    [InlineData("""{"items":[{"name":"pen"},42]}""", "items", typeof(object[]))]
    public void ParseRecord_ReportsInvalidTypedField(string json, string field, Type fieldType)
    {
        // Arrange
        using var document = JsonDocument.Parse(json);
        VariableType valueType = fieldType == typeof(object[]) ? VariableType.ListType : fieldType;
        var schema = VariableType.Record([(field, valueType)]);

        // Act
        var exception = Assert.Throws<DeclarativeActionException>(() => document.ParseRecord(schema));

        // Assert
        Assert.Contains($"for property '{field}'", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void ParseRecord_Object_PrimitiveFields_Succeeds()
    {
        // Arrange
        VariableType recordType =
            VariableType.Record(
                [
                    ("text", typeof(string)),
                    ("numberInt", typeof(int)),
                    ("numberLong", typeof(long)),
                    ("numberDecimal", typeof(decimal)),
                    ("numberDouble", typeof(double)),
                    ("flag", typeof(bool)),
                    ("date", typeof(DateTime)),
                    ("time", typeof(TimeSpan))
                ]);

        DateTime expectedDateTime = new(2024, 10, 01, 12, 34, 56, DateTimeKind.Utc);
        TimeSpan expectedTimeSpan = new(12, 34, 56);

        JsonDocument document = JsonDocument.Parse(
            """
            {
              "text": "hello",
              "numberInt": 7,
              "numberLong": 9223372036854775807,
              "numberDecimal": 12.5,
              "numberDouble": 3.99E99,
              "flag": true,
              "date": "2024-10-01T12:34:56Z",
              "time": "12:34:56"
            }
            """);

        // Act
        Dictionary<string, object?> result = document.ParseRecord(recordType);

        // Assert
        Assert.Equal("hello", result["text"]);
        Assert.Equal(7, result["numberInt"]);
        Assert.Equal(9223372036854775807L, result["numberLong"]);
        Assert.Equal(12.5m, result["numberDecimal"]);
        Assert.Equal(3.99E99, result["numberDouble"]);
        Assert.Equal(true, result["flag"]);
        Assert.Equal(expectedDateTime, result["date"]);
        Assert.Equal(expectedTimeSpan, result["time"]);
    }

    [Fact]
    public void ParseRecord_Object_NoSchema_Succeeds()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            {
              "text": "hello",
              "numberInt": 7,
              "numberLong": 9223372036854775807,
              "numberDecimal": 12.5,
              "numberDouble": 3.99E99,
              "flag": true,
              "date": "2024-10-01T12:34:56Z",
              "time": "12:34:56"
            }
            """);

        // Act
        Dictionary<string, object?> result = document.ParseRecord(VariableType.RecordType);

        // Assert
        Assert.Equal("hello", result["text"]);
        Assert.Equal(7, result["numberInt"]);
        Assert.Equal(9223372036854775807L, result["numberLong"]);
        Assert.Equal(12.5m, result["numberDecimal"]);
        Assert.Equal(3.99E99, result["numberDouble"]);
        Assert.Equal(true, result["flag"]);
        Assert.Equal("2024-10-01T12:34:56Z", result["date"]);
        Assert.Equal("12:34:56", result["time"]);
    }

    [Fact]
    public void ParseRecord_Object_NestedRecord_Succeeds()
    {
        // Arrange
        VariableType innerRecord =
            VariableType.Record(
                [
                    ("innerText", typeof(string)),
                    ("innerNumber", typeof(int))
                ]);

        VariableType outerRecord =
            VariableType.Record(
                [
                    ("outerText", typeof(string)),
                    ("nested", innerRecord)
                ]);

        JsonDocument document = JsonDocument.Parse(
            """
            {
              "outerText": "outer",
              "nested": {
                "innerText": "inner",
                "innerNumber": 42
              }
            }
            """);

        // Act
        Dictionary<string, object?> result = document.ParseRecord(outerRecord);

        // Assert
        Assert.Equal("outer", result["outerText"]);
        Dictionary<string, object?> nested = (Dictionary<string, object?>)result["nested"]!;
        Assert.NotNull(nested);
        Assert.True(nested.ContainsKey("innerText"));
        Assert.Equal("inner", nested["innerText"]);
        Assert.Equal(42, nested["innerNumber"]);
    }

    [Fact]
    public void ParseRecord_NullRoot_ReturnsEmpty()
    {
        // Arrange
        VariableType recordType =
            VariableType.Record(
                [
                    ("text", typeof(string))
                ]);

        JsonDocument document = JsonDocument.Parse("null");

        // Act
        Dictionary<string, object?> result = document.ParseRecord(recordType);

        // Assert
        Assert.Empty(result);
    }

    [Fact]
    public void ParseRecord_ArrayWithSingleRecord_Succeeds()
    {
        // Arrange
        VariableType listType =
            VariableType.List(
                [
                    ("name", typeof(string)),
                    ("value", typeof(int))
                ]);

        JsonDocument document = JsonDocument.Parse(
            """
            [
              {
                "name": "item",
                "value": 5
              }
            ]
            """);

        // Act
        List<object?> result = document.ParseList(listType);

        // Assert
        Assert.Single(result);
        Dictionary<string, object?> element = Assert.IsType<Dictionary<string, object?>>(result[0]);
        Assert.Equal("item", element["name"]);
        Assert.Equal(5, element["value"]);
    }

    [Fact]
    public void ParseRecord_ArrayWithMultipleRecords_Throws()
    {
        // Arrange
        VariableType recordType =
            VariableType.Record(
                [
                    ("id", typeof(int))
                ]);

        JsonDocument document = JsonDocument.Parse(
            """
            [
              { "id": 1 },
              { "id": 2 }
            ]
            """);

        // Act / Assert
        Assert.Throws<DeclarativeActionException>(() => document.ParseRecord(recordType));
    }

    [Fact]
    public void ParseRecord_InvalidTargetType_Throws()
    {
        // Arrange
        VariableType notARecord = typeof(string);
        JsonDocument document = JsonDocument.Parse(
            """
            { "x": 1 }
            """);

        // Act / Assert
        Assert.Throws<DeclarativeActionException>(() => document.ParseRecord(notARecord));
    }

    [Fact]
    public void ParseRecord_InvalidRootKind_Throws()
    {
        // Arrange
        VariableType recordType =
            VariableType.Record(
                [
                    ("text", typeof(string))
                ]);

        JsonDocument document = JsonDocument.Parse(@"""not-an-object""");

        // Act / Assert
        Assert.Throws<DeclarativeActionException>(() => document.ParseRecord(recordType));
    }

    [Fact]
    public void ParseRecord_UnsupportedPropertyType_Throws()
    {
        // Arrange
        VariableType recordType =
            VariableType.Record(
                [
                    ("unsupported", typeof(Guid))
                ]);

        JsonDocument document = JsonDocument.Parse(
            """
            { "unsupported": "C2556C11-210E-4BB6-BF18-4A8968CB45A8" }
            """);

        // Act / Assert
        Assert.Throws<DeclarativeActionException>(() => document.ParseRecord(recordType));
    }

    [Fact]
    public void ParseRecord_MissingRequiredProperty_Throws()
    {
        // Arrange
        VariableType recordType =
            VariableType.Record(
                [
                    ("required", typeof(bool))
                ]);

        JsonDocument document = JsonDocument.Parse("{}");

        // Act / Assert
        Assert.Throws<DeclarativeActionException>(() => document.ParseRecord(recordType));
    }

    [Fact]
    public void ParseRecord_MissingNullableProperty_Succeeds()
    {
        // Arrange
        VariableType recordType =
            VariableType.Record(
                [
                    ("required", typeof(string))
                ]);

        JsonDocument document = JsonDocument.Parse("{}");

        // Act
        Dictionary<string, object?> result = document.ParseRecord(recordType);

        // Assert
        Assert.Single(result);
        Dictionary<string, object?> element = Assert.IsType<Dictionary<string, object?>>(result);
        Assert.Null(element["required"]);
    }

    /// <summary>
    /// A single object can populate a record list and keeps only fields declared in the schema.
    /// </summary>
    [Fact]
    public void ParseList_ObjectUsesRecordSchema()
    {
        // Arrange
        using JsonDocument document = JsonDocument.Parse("""{"count":2147483648,"label":null,"ignored":true}""");
        VariableType target = VariableType.List([("count", typeof(long)), ("label", typeof(string))]);

        // Act
        List<object?> result = document.ParseList(target);

        // Assert
        var row = Assert.IsType<Dictionary<string, object?>>(Assert.Single(result));
        Assert.Equal(2147483648L, Assert.IsType<long>(row["count"]));
        Assert.Null(row["label"]);
        Assert.DoesNotContain("ignored", row.Keys);
    }

    /// <summary>
    /// A required numeric field cannot be null or exceed its requested integer range.
    /// </summary>
    [Theory]
    [InlineData("""{"count":null}""")]
    [InlineData("""{"count":2147483648}""")]
    public void ParseRecord_RejectsIncompatibleRequiredNumericField(string json)
    {
        // Arrange
        using JsonDocument document = JsonDocument.Parse(json);
        VariableType target = VariableType.Record([("count", typeof(int))]);

        // Act
        var exception = Assert.Throws<DeclarativeActionException>(() => document.ParseRecord(target));

        // Assert
        Assert.Contains("'count'", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void ParseList_NullRoot_ReturnsEmpty()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("null");

        // Act
        List<object?> result = document.ParseList(typeof(int[]));

        // Assert
        Assert.Empty(result);
    }

    [Fact]
    public void ParseList_Array_Primitives_Succeeds()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("[1,2,3]");

        // Act
        List<object?> result = document.ParseList(typeof(int[]));

        // Assert
        Assert.Equal(3, result.Count);
        Assert.Equal(1, result[0]);
        Assert.Equal(2, result[1]);
        Assert.Equal(3, result[2]);
    }

    [Fact]
    public void ParseList_PrimitiveRoot_WrappedAsSingleElement_Succeeds()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("7");

        // Act
        List<object?> result = document.ParseList(typeof(int));

        // Assert
        Assert.Single(result);
        Assert.Equal(7, result[0]);
    }

    [Fact]
    public void ParseList_Array_Records_Succeeds()
    {
        // Arrange
        VariableType listType =
            VariableType.List(
                [
                    ("id", typeof(int)),
                    ("name", typeof(string))
                ]);
        JsonDocument document = JsonDocument.Parse(
            """
            [
              { "id": 1, "name": "a" },
              { "id": 2, "name": "b" }
            ]
            """);

        // Act
        List<object?> result = document.ParseList(listType);

        // Assert
        Assert.Equal(2, result.Count);
        Dictionary<string, object?> first = (Dictionary<string, object?>)result[0]!;
        Dictionary<string, object?> second = (Dictionary<string, object?>)result[1]!;
        Assert.NotNull(first);
        Assert.Equal(1, first["id"]);
        Assert.Equal("a", first["name"]);
        Assert.NotNull(second);
        Assert.Equal(2, second["id"]);
        Assert.Equal("b", second["name"]);
    }

    [Fact]
    public void ParseList_InvalidTargetType_Throws()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("[1,2]");

        // Act / Assert
        Assert.Throws<DeclarativeActionException>(() => document.ParseList(typeof(int)));
    }

    [Fact]
    public void ParseList_Array_MixedTypes_Throws()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("[1,\"two\",3]");

        // Act / Assert
        Assert.Throws<DeclarativeActionException>(() => document.ParseList(typeof(int[])));
    }

    /// <summary>
    /// Regression test for #4195: When a JSON object contains an array of objects
    /// and is parsed with <c>VariableType.RecordType</c> (no schema), the nested
    /// object properties must be preserved. Before the fix, DetermineElementType()
    /// created an empty-schema VariableType, causing ParseRecord to take the
    /// ParseSchema path (zero fields) and return empty dictionaries.
    /// </summary>
    [Fact]
    public void ParseRecord_ObjectWithArrayOfObjects_NoSchema_PreservesNestedProperties()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            {
              "items": [
                { "name": "Alice", "role": "Engineer" },
                { "name": "Bob", "role": "Designer" },
                { "name": "Carol", "role": "PM" }
              ]
            }
            """);

        // Act
        Dictionary<string, object?> result = document.ParseRecord(VariableType.RecordType);

        // Assert
        Assert.True(result.ContainsKey("items"));
        List<object?> items = Assert.IsType<List<object?>>(result["items"]);
        Assert.Equal(3, items.Count);

        Dictionary<string, object?> first = Assert.IsType<Dictionary<string, object?>>(items[0]);
        Assert.Equal("Alice", first["name"]);
        Assert.Equal("Engineer", first["role"]);

        Dictionary<string, object?> second = Assert.IsType<Dictionary<string, object?>>(items[1]);
        Assert.Equal("Bob", second["name"]);
        Assert.Equal("Designer", second["role"]);

        Dictionary<string, object?> third = Assert.IsType<Dictionary<string, object?>>(items[2]);
        Assert.Equal("Carol", third["name"]);
        Assert.Equal("PM", third["role"]);
    }

    /// <summary>
    /// Regression test for #4195: When a JSON array of objects is parsed directly
    /// via <c>ParseList</c> with <c>VariableType.ListType</c> (no schema), all
    /// object properties must be preserved in each element.
    /// </summary>
    [Fact]
    public void ParseList_ArrayOfObjects_NoSchema_PreservesProperties()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [
              { "name": "Alice", "role": "Engineer" },
              { "name": "Bob", "role": "Designer" }
            ]
            """);

        // Act
        List<object?> result = document.ParseList(VariableType.ListType);

        // Assert
        Assert.Equal(2, result.Count);

        Dictionary<string, object?> first = Assert.IsType<Dictionary<string, object?>>(result[0]);
        Assert.Equal("Alice", first["name"]);
        Assert.Equal("Engineer", first["role"]);

        Dictionary<string, object?> second = Assert.IsType<Dictionary<string, object?>>(result[1]);
        Assert.Equal("Bob", second["name"]);
        Assert.Equal("Designer", second["role"]);
    }

    [Fact]
    public void GetListTypeFromJson_EmptyArray_ReturnsFallbackListType()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("[]");

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.Equal(VariableType.ListType, result.Type);
        Assert.False(result.HasSchema);
    }

    [Fact]
    public void GetListTypeFromJson_ArrayOfPrimitives_ReturnsFallbackListType()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("[1, 2, 3]");

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.Equal(VariableType.ListType, result.Type);
        Assert.False(result.HasSchema);
    }

    [Fact]
    public void GetListTypeFromJson_ObjectWithStringField_InfersStringType()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [{ "name": "hello" }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.True(result.Schema!.ContainsKey("name"));
        Assert.Equal(typeof(string), result.Schema["name"].Type);
    }

    [Fact]
    public void GetListTypeFromJson_ObjectWithNumberField_InfersDecimalType()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [{ "value": 42 }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.True(result.Schema!.ContainsKey("value"));
        Assert.Equal(typeof(decimal), result.Schema["value"].Type);
    }

    [Fact]
    public void GetListTypeFromJson_ObjectWithBooleanTrueField_InfersBoolType()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [{ "flag": true }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.True(result.Schema!.ContainsKey("flag"));
        Assert.Equal(typeof(bool), result.Schema["flag"].Type);
    }

    [Fact]
    public void GetListTypeFromJson_ObjectWithBooleanFalseField_InfersBoolType()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [{ "flag": false }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.True(result.Schema!.ContainsKey("flag"));
        Assert.Equal(typeof(bool), result.Schema["flag"].Type);
    }

    [Fact]
    public void GetListTypeFromJson_ObjectWithNestedObjectField_InfersRecordType()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [{ "child": { "inner": 1 } }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.True(result.Schema!.ContainsKey("child"));
        Assert.Equal(VariableType.RecordType, result.Schema["child"].Type);
    }

    [Fact]
    public void GetListTypeFromJson_ObjectWithNestedArrayField_InfersListType()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [{ "items": [1, 2, 3] }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.True(result.Schema!.ContainsKey("items"));
        Assert.Equal(VariableType.ListType, result.Schema["items"].Type);
    }

    [Fact]
    public void GetListTypeFromJson_ObjectWithNullField_InfersStringTypeDefault()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [{ "missing": null }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.True(result.Schema!.ContainsKey("missing"));
        Assert.Equal(typeof(string), result.Schema["missing"].Type);
    }

    [Fact]
    public void GetListTypeFromJson_SkipsNonObjectElements_InfersFromFirstObject()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [1, "text", { "id": 99 }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.True(result.Schema!.ContainsKey("id"));
        Assert.Equal(typeof(decimal), result.Schema["id"].Type);
    }

    [Fact]
    public void GetListTypeFromJson_ObjectWithAllFieldTypes_InfersCorrectTypes()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(
            """
            [{
              "text": "hello",
              "count": 5,
              "enabled": true,
              "disabled": false,
              "nested": { "x": 1 },
              "list": [1, 2],
              "empty": null
            }]
            """);

        // Act
        VariableType result = document.RootElement.GetListTypeFromJson();

        // Assert
        Assert.True(result.HasSchema);
        Assert.Equal(7, result.Schema!.Count);
        Assert.Equal(typeof(string), result.Schema["text"].Type);
        Assert.Equal(typeof(decimal), result.Schema["count"].Type);
        Assert.Equal(typeof(bool), result.Schema["enabled"].Type);
        Assert.Equal(typeof(bool), result.Schema["disabled"].Type);
        Assert.Equal(VariableType.RecordType, result.Schema["nested"].Type);
        Assert.Equal(VariableType.ListType, result.Schema["list"].Type);
        Assert.Equal(typeof(string), result.Schema["empty"].Type);
    }

    [Fact]
    public void ParseJsonValue_Object_ReturnsRecord()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("""{ "a": "alpha", "b": "beta" }""");

        // Act
        object? result = document.ParseJsonValue("""{ "a": "alpha", "b": "beta" }""");

        // Assert
        Dictionary<string, object?> record = Assert.IsType<Dictionary<string, object?>>(result);
        Assert.Equal("alpha", record["a"]);
        Assert.Equal("beta", record["b"]);
    }

    [Fact]
    public void ParseJsonValue_Array_ReturnsList()
    {
        // Arrange
        const string Json = """["alpha","beta"]""";
        JsonDocument document = JsonDocument.Parse(Json);

        // Act
        object? result = document.ParseJsonValue(Json);

        // Assert
        List<object?> list = Assert.IsType<List<object?>>(result);
        Assert.Equal(new object?[] { "alpha", "beta" }, list);
    }

    [Fact]
    public void ParseJsonValue_EmptyArray_ReturnsEmptyList()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("[]");

        // Act
        object? result = document.ParseJsonValue("[]");

        // Assert
        List<object?> list = Assert.IsType<List<object?>>(result);
        Assert.Empty(list);
    }

    [Fact]
    public void ParseJsonValue_String_ReturnsString()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("\"hello\"");

        // Act
        object? result = document.ParseJsonValue("\"hello\"");

        // Assert
        Assert.Equal("hello", result);
    }

    [Fact]
    public void ParseJsonValue_Number_ReturnsNumericValue()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("42");

        // Act
        object? result = document.ParseJsonValue("42");

        // Assert
        Assert.Equal(42d, Assert.IsType<double>(result));
    }

    [Theory]
    [InlineData("true", true)]
    [InlineData("false", false)]
    public void ParseJsonValue_Boolean_ReturnsBoolean(string json, bool expected)
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse(json);

        // Act
        object? result = document.ParseJsonValue(json);

        // Assert
        Assert.Equal(expected, result);
    }

    [Fact]
    public void ParseJsonValue_Null_ReturnsNull()
    {
        // Arrange
        JsonDocument document = JsonDocument.Parse("null");

        // Act
        object? result = document.ParseJsonValue("null");

        // Assert
        Assert.Null(result);
    }
}
