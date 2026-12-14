// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Drawing;
using System.Dynamic;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Agents.AI.Workflows.Declarative.Extensions;
using Microsoft.Agents.ObjectModel;
using Microsoft.Extensions.AI;
using Microsoft.PowerFx.Functions;
using Microsoft.PowerFx.Types;

namespace Microsoft.Agents.AI.Workflows.Declarative.UnitTests.Extensions;

public class FormulaValueExtensionsTests
{
    /// <summary>Power Fx errors keep their diagnostic text instead of being persisted as successful values.</summary>
    [Fact]
    public void FormulaErrorFormatsDiagnosticAndCannotBeStoredAsData()
    {
        // Arrange
        var error = FormulaValue.NewError(new Microsoft.PowerFx.ExpressionError { Message = "The invoice total is unavailable." });

        // Act
        string display = error.Format();
        var exception = Assert.Throws<DeclarativeModelException>(() => error.ToDataValue());

        // Assert
        Assert.StartsWith($"Error:{Environment.NewLine}", display, StringComparison.Ordinal);
        Assert.Contains("The invoice total is unavailable.", display, StringComparison.Ordinal);
        Assert.Contains(nameof(ErrorValue), exception.Message, StringComparison.Ordinal);
        Assert.Equal(DataType.Unspecified, error.GetDataType());
    }

    /// <summary>Scalar schemas preserve the distinctions used by the declarative object model.</summary>
    [Fact]
    public void ScalarFormulaTypesMapToDeclarativeSchemaTypes()
    {
        // Arrange
        (FormulaType Formula, DataType Schema)[] cases =
        [
            (FormulaType.Boolean, DataType.Boolean),
            (FormulaType.Decimal, DataType.Number),
            (FormulaType.Number, DataType.Float),
            (FormulaType.Date, DataType.Date),
            (FormulaType.DateTime, DataType.DateTime),
            (FormulaType.Time, DataType.Time),
            (FormulaType.String, DataType.String),
            (FormulaType.Blank, DataType.Blank),
            (FormulaType.Color, DataType.Color),
            (FormulaType.Guid, DataType.Guid),
            (FormulaType.Blob, DataType.File),
            (FormulaType.UntypedObject, DataType.Any),
            (FormulaType.Unknown, DataType.Unspecified),
        ];

        // Act
        var mapped = cases.Select(item => item.Formula.ToDataType()).ToArray();

        // Assert
        Assert.Equal(cases.Select(item => item.Schema), mapped);
    }

    /// <summary>Workflow records and tables restore chat message identifiers and content in order.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ChatStateRoundTripRestoresMessageIdentifiersAndContent(bool asTable)
    {
        // Arrange
        var question = new ChatMessage(ChatRole.User, "What should I bring?") { MessageId = "q1" };
        var followUp = new ChatMessage(ChatRole.User, "When should I arrive?") { MessageId = "q2" };
        object storedValue = asTable ? new[] { question, followUp } : question;

        // Act
        var restored = storedValue.ToFormula().ToDataValue().ToObject();

        // Assert
        ChatMessage[] messages = asTable ? Assert.IsType<ChatMessage[]>(restored) : [Assert.IsType<ChatMessage>(restored)];
        (string?, string)[] expected = asTable ? [("q1", "What should I bring?"), ("q2", "When should I arrive?")] : [("q1", "What should I bring?")];
        Assert.Equal(expected, messages.Select(message => (message.MessageId, message.Text)));
    }

    /// <summary>Workflow display text and JSON preserve a GUID in their respective formats.</summary>
    [Fact]
    public void GuidValueFormattingPreservesIdentity()
    {
        // Arrange
        Guid id = new("836725e1-27f0-4461-8009-b3175fb55234");
        var value = FormulaValue.New(id);

        // Act
        string display = value.Format();
        var json = value.ToJson();

        // Assert
        Assert.Equal("836725e127f044618009b3175fb55234", display);
        Assert.Equal(id, json.GetValue<Guid>());
        Assert.Equal(DataType.Guid, value.GetDataType());
    }

    /// <summary>
    /// Primitive lists retain row order and values when materialized as formula JSON.
    /// </summary>
    [Fact]
    public void PrimitiveListsSerializeAsOrderedSingleColumnRows()
    {
        // Arrange
        object values = new List<long> { 2147483648L, -2147483649L };

        // Act
        var json = values.ToFormula().ToJson().AsArray();

        // Assert
        Assert.Collection(json,
            row => Assert.Equal(2147483648L, row!["Value"]!.GetValue<decimal>()),
            row => Assert.Equal(-2147483649L, row!["Value"]!.GetValue<decimal>()));
    }

    /// <summary>Typed arrays retain their values and order when emitted as workflow JSON.</summary>
    [Theory]
    [InlineData(new[] { "red", "blue" }, """[{"Value":"red"},{"Value":"blue"}]""")]
    [InlineData(new[] { false, true }, """[{"Value":false},{"Value":true}]""")]
    [InlineData(new[] { -5, 23 }, """[{"Value":-5},{"Value":23}]""")]
    [InlineData(new[] { 1.5f, -2.25f }, """[{"Value":1.5},{"Value":-2.25}]""")]
    public void TypedArraysSerializeAsOrderedSingleColumnRows(object values, string expectedJson)
    {
        // Arrange
        var expected = JsonNode.Parse(expectedJson);

        // Act
        var table = Assert.IsType<TableValue>(values.ToFormula(), exactMatch: false);
        var actual = table.ToJson();

        // Assert
        Assert.True(JsonNode.DeepEquals(expected, actual), $"Unexpected table JSON: {actual}");
    }

    /// <summary>Timestamp rows retain their time of day through conversion to and from workflow state.</summary>
    [Fact]
    public void TimestampTableRoundTripPreservesTimesAndOrder()
    {
        // Arrange
        DateTime start = new(2026, 6, 15, 9, 30, 0, DateTimeKind.Utc);
        object values = new[] { start, start.AddHours(2) };

        // Act
        var restored = Assert.IsAssignableFrom<TableValue>(values.ToFormula().ToDataValue().ToFormula());

        // Assert
        Assert.Equal(FormulaType.DateTime, restored.Type.GetFieldType("Value"));
        Assert.Equal([start, start.AddHours(2)], restored.Rows.Select(
            row => Assert.IsType<DateTimeValue>(row.Value.GetField("Value")).GetConvertedValue(TimeZoneInfo.Utc)));
    }

    /// <summary>A table of durations preserves its time schema and ordered values when checkpointed.</summary>
    [Fact]
    public void DurationTableRoundTripPreservesTimeSchemaAndOrder()
    {
        // Arrange
        TimeSpan[] durations = [TimeSpan.FromMinutes(45), TimeSpan.FromHours(2)];

        // Act
        var restored = Assert.IsAssignableFrom<TableValue>(durations.ToFormula().ToDataValue().ToFormula());

        // Assert
        Assert.Equal(FormulaType.Time, restored.Type.GetFieldType("Value"));
        Assert.Equal(durations, restored.Rows.Select(
            row => Assert.IsType<TimeValue>(row.Value.GetField("Value")).Value));
    }

    /// <summary>An empty set of dynamic rows has no schema fields until rows are provided.</summary>
    [Fact]
    public void EmptyDynamicTableHasNoRowsOrSchemaFields()
    {
        // Arrange
        object values = Array.Empty<ExpandoObject>();

        // Act
        var table = Assert.IsAssignableFrom<TableValue>(values.ToFormula());
        var schema = Assert.IsType<TableDataType>(table.GetDataType());

        // Assert
        Assert.Empty(table.Rows);
        Assert.Empty(schema.Properties);
    }

    /// <summary>Nested workflow state retains scalar and table values after an object-model round trip.</summary>
    [Fact]
    public void NestedWorkflowStateRoundTripPreservesDatesAndDurations()
    {
        // Arrange
        var source = new Dictionary<string, object?>
        {
            ["schedule"] = new Dictionary<string, object?>
            {
                ["date"] = new DateTime(2026, 6, 15, 0, 0, 0, DateTimeKind.Utc),
                ["updated"] = new DateTime(2026, 6, 15, 9, 30, 0, DateTimeKind.Utc),
                ["durations"] = new[] { TimeSpan.FromMinutes(15), TimeSpan.FromHours(2) },
            },
        };

        // Act
        var restored = Assert.IsType<RecordValue>(source.ToFormula().ToDataValue().ToFormula(), exactMatch: false);

        // Assert
        var schedule = Assert.IsType<RecordValue>(restored.GetField("schedule"), exactMatch: false);
        var date = Assert.IsType<DateValue>(schedule.GetField("date"));
        Assert.Equal(new DateTime(2026, 6, 15), date.GetConvertedValue(TimeZoneInfo.Utc));
        var updated = Assert.IsType<DateTimeValue>(schedule.GetField("updated"));
        Assert.Equal(new DateTime(2026, 6, 15, 9, 30, 0, DateTimeKind.Utc), updated.GetConvertedValue(TimeZoneInfo.Utc));
        var durations = Assert.IsType<TableValue>(schedule.GetField("durations"), exactMatch: false);
        Assert.Equal([TimeSpan.FromMinutes(15), TimeSpan.FromHours(2)],
            durations.Rows.Select(row => Assert.IsType<TimeValue>(row.Value.GetField("Value")).Value));
    }

    /// <summary>Temporal values are rendered in JSON with a date, a timestamp, and a time span.</summary>
    [Fact]
    public void TemporalRecordSerializesAsJsonStrings()
    {
        // Arrange
        DateTime date = new(2026, 6, 15, 0, 0, 0, DateTimeKind.Utc);
        DateTime updated = date.AddHours(9);
        TimeSpan duration = TimeSpan.FromMinutes(15);
        var value = FormulaValue.NewRecordFromFields(
            new NamedValue("date", FormulaValue.NewDateOnly(date)),
            new NamedValue("updated", FormulaValue.New(updated)),
            new NamedValue("duration", FormulaValue.New(duration)));

        // Act
        var json = value.ToJson().AsObject();

        // Assert
        Assert.Equal(date, Assert.IsType<JsonValue>(json["date"], exactMatch: false).GetValue<DateTime>());
        Assert.Equal(updated, Assert.IsType<JsonValue>(json["updated"], exactMatch: false).GetValue<DateTime>());
        Assert.Equal("00:15:00", Assert.IsType<JsonValue>(json["duration"], exactMatch: false).GetValue<string>());
    }

    /// <summary>
    /// Dictionary rows preserve named fields and field types through conversion.
    /// </summary>
    [Fact]
    public void DictionaryRowsRetainFieldNamesAndTypes()
    {
        // Arrange
        object rows = new[]
        {
            new Dictionary<string, object?> { ["enabled"] = true, ["label"] = "primary" },
            new Dictionary<string, object?> { ["enabled"] = false, ["label"] = "secondary" }
        };

        // Act
        TableValue table = Assert.IsAssignableFrom<TableValue>(rows.ToFormula());
        var json = table.ToJson().AsArray();

        // Assert
        Assert.Equal(FormulaType.Boolean, table.Type.GetFieldType("enabled"));
        Assert.Equal(FormulaType.String, table.Type.GetFieldType("label"));
        Assert.Collection(json,
            row =>
            {
                Assert.True(row!["enabled"]!.GetValue<bool>());
                Assert.Equal("primary", row["label"]!.GetValue<string>());
            },
            row =>
            {
                Assert.False(row!["enabled"]!.GetValue<bool>());
                Assert.Equal("secondary", row["label"]!.GetValue<string>());
            });
    }

    /// <summary>
    /// Untyped empty lists have no rows, whereas unsupported element types are rejected.
    /// </summary>
    [Fact]
    public void TableConversionDistinguishesEmptyListsFromUnsupportedElements()
    {
        // Arrange
        object empty = new List<object>();
        object unsupported = new[] { Guid.Empty };

        // Act
        TableValue table = Assert.IsAssignableFrom<TableValue>(empty.ToFormula());
        var exception = Assert.Throws<DeclarativeModelException>(() => unsupported.ToFormula());

        // Assert
        Assert.Empty(table.Rows);
        Assert.Contains(nameof(Guid), exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void BooleanValue()
    {
        BooleanValue formulaValue = FormulaValue.New(true);
        DataValue dataValue = formulaValue.ToDataValue();
        BooleanDataValue typedValue = Assert.IsType<BooleanDataValue>(dataValue);
        Assert.Equal(formulaValue.Value, typedValue.Value);

        BooleanValue formulaCopy = Assert.IsType<BooleanValue>(dataValue.ToFormula());
        Assert.Equal(typedValue.Value, formulaCopy.Value);

        Assert.Equal(bool.TrueString, formulaValue.Format());
    }

    [Fact]
    public void StringValues()
    {
        StringValue formulaValue = FormulaValue.New("test value");
        Assert.Equal(StringDataType.Instance, formulaValue.GetDataType());

        DataValue dataValue = formulaValue.ToDataValue();
        StringDataValue typedValue = Assert.IsType<StringDataValue>(dataValue);
        Assert.Equal(formulaValue.Value, typedValue.Value);

        StringValue formulaCopy = Assert.IsType<StringValue>(typedValue.ToFormula());
        Assert.Equal(typedValue.Value, formulaCopy.Value);

        Assert.Equal(formulaValue.Value, formulaValue.Format());
    }

    [Fact]
    public void DecimalValues()
    {
        DecimalValue formulaValue = FormulaValue.New(45.3m);
        Assert.Equal(NumberDataType.Instance, formulaValue.GetDataType());

        DataValue dataValue = formulaValue.ToDataValue();
        NumberDataValue typedValue = Assert.IsType<NumberDataValue>(dataValue);
        Assert.Equal(formulaValue.Value, typedValue.Value);

        DecimalValue formulaCopy = Assert.IsType<DecimalValue>(typedValue.ToFormula());
        Assert.Equal(typedValue.Value, formulaCopy.Value);

        Assert.Equal("45.3", formulaValue.Format());
    }

    [Fact]
    public void NumberValues()
    {
        NumberValue formulaValue = FormulaValue.New(3.1415926535897);
        Assert.Equal(FloatDataType.Instance, formulaValue.GetDataType());

        DataValue dataValue = formulaValue.ToDataValue();
        FloatDataValue typedValue = Assert.IsType<FloatDataValue>(dataValue);
        Assert.Equal(formulaValue.Value, typedValue.Value);

        NumberValue formulaCopy = Assert.IsType<NumberValue>(typedValue.ToFormula());
        Assert.Equal(typedValue.Value, formulaCopy.Value);

        Assert.Equal("3.1415926535897", formulaValue.Format());
    }

    [Fact]
    public void BlankValues()
    {
        BlankValue formulaValue = FormulaValue.NewBlank();
        Assert.Equal(DataType.Blank, formulaValue.GetDataType());
        Assert.IsType<BlankDataValue>(formulaValue.ToDataValue());

        Assert.Equal(string.Empty, formulaValue.Format());
    }

    [Fact]
    public void VoidValues()
    {
        VoidValue formulaValue = FormulaValue.NewVoid();
        Assert.Equal(DataType.Unspecified, formulaValue.GetDataType());
        Assert.IsType<BlankDataValue>(formulaValue.ToDataValue());
        Assert.Empty(formulaValue.Format());
    }

    /// <summary>A missing formula schema and a typed unset variable produce distinct blanks.</summary>
    [Fact]
    public void BlankCreationPreservesDeclaredTypeAndCanBePersisted()
    {
        // Arrange
        FormulaType? unknownSchema = null;
        FormulaValue? missingValue = null;

        // Act
        FormulaValue untyped = unknownSchema.NewBlank();
        FormulaValue typed = FormulaType.String.NewBlank();
        object checkpoint = missingValue.AsPortable();

        // Assert
        Assert.Equal(FormulaType.Blank, Assert.IsType<BlankValue>(untyped).Type);
        Assert.Equal(FormulaType.String, Assert.IsType<BlankValue>(typed).Type);
        Assert.IsType<BlankValue>(new PortableValue(checkpoint).ToFormula());
    }

    /// <summary>Non-scalar formula values expose their schema even when they are not workflow literals.</summary>
    [Fact]
    public void SpecialFormulaValuesExposeSchemasAndRenderDiagnostics()
    {
        // Arrange
        Color color = Color.FromArgb(20, 40, 60);
        using var document = JsonDocument.Parse("""{"item":"notebook"}""");
        FormulaValue colorValue = FormulaValue.New(color);
        FormulaValue attachment = FormulaValue.NewBlob(new byte[] { 10, 20, 30 });
        FormulaValue untyped = FormulaValue.New(new JsonUntypedObject(document.RootElement));

        // Act
        var schemas = new[] { colorValue, attachment, untyped }.Select(value => value.GetDataType()).ToArray();

        // Assert
        Assert.Equal(new DataType[] { DataType.Color, DataType.File, DataType.Any }, schemas);
        Assert.Equal(color.ToString(), colorValue.Format());
        Assert.Equal("[BlobValue]", attachment.Format());
        Assert.Equal("[BlobValue]", attachment.ToJson().GetValue<string>());
    }

    /// <summary>An untyped sequence with no concrete first item does not infer a column.</summary>
    [Fact]
    public void NullOnlyUntypedSequenceHasNoInferredColumn()
    {
        // Arrange
        object?[] source = [null];

        // Act
        var table = Assert.IsAssignableFrom<TableValue>(source.ToFormula());

        // Assert
        Assert.Empty(table.Rows);
        Assert.Empty(table.Type.FieldNames);
    }

    /// <summary>Inferring the schema of a dynamic table requires a record, not a scalar row.</summary>
    [Fact]
    public void DynamicTableSchemaRejectsScalarRows()
    {
        // Arrange
        object rows = new[] { 42 };

        // Act
        var exception = Assert.Throws<DeclarativeModelException>(() => rows.GetFormulaType());

        // Assert
        Assert.Contains(nameof(Int32), exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void DateValues()
    {
        DateTime timestamp = DateTime.UtcNow.Date;
        DateValue formulaValue = FormulaValue.NewDateOnly(timestamp);
        Assert.Equal(DataType.Date, formulaValue.GetDataType());

        DataValue dataValue = formulaValue.ToDataValue();
        DateDataValue typedValue = Assert.IsType<DateDataValue>(dataValue);
        Assert.Equal(formulaValue.GetConvertedValue(TimeZoneInfo.Utc), typedValue.Value);

        DateValue formulaCopy = Assert.IsType<DateValue>(dataValue.ToFormula());
        Assert.Equal(typedValue.Value, formulaCopy.GetConvertedValue(TimeZoneInfo.Utc));

        Assert.Equal($"{timestamp}", formulaValue.Format());
    }

    [Fact]
    public void DateTimeValues()
    {
        DateTime timestamp = DateTime.UtcNow;
        DateTimeValue formulaValue = FormulaValue.New(timestamp);
        Assert.Equal(DataType.DateTime, formulaValue.GetDataType());

        DataValue dataValue = formulaValue.ToDataValue();
        DateTimeDataValue typedValue = Assert.IsType<DateTimeDataValue>(dataValue);
        Assert.Equal(formulaValue.GetConvertedValue(TimeZoneInfo.Utc), typedValue.Value);

        DateTimeValue formulaCopy = Assert.IsType<DateTimeValue>(typedValue.ToFormula());
        Assert.Equal(typedValue.Value, formulaCopy.GetConvertedValue(TimeZoneInfo.Utc));

        Assert.Equal($"{timestamp}", formulaValue.Format());
    }

    [Fact]
    public void TimeValues()
    {
        TimeValue formulaValue = FormulaValue.New(TimeSpan.Parse("10:35"));
        Assert.Equal(DataType.Time, formulaValue.GetDataType());

        DataValue dataValue = formulaValue.ToDataValue();
        TimeDataValue typedValue = Assert.IsType<TimeDataValue>(dataValue);
        Assert.Equal(formulaValue.Value, typedValue.Value);

        TimeValue formulaCopy = Assert.IsType<TimeValue>(typedValue.ToFormula());
        Assert.Equal(typedValue.Value, formulaCopy.Value);

        Assert.Equal("10:35:00", formulaValue.Format());
    }

    [Fact]
    public void RecordValues()
    {
        RecordValue formulaValue = FormulaValue.NewRecordFromFields(
            new NamedValue("FieldA", FormulaValue.New("Value1")),
            new NamedValue("FieldB", FormulaValue.New("Value2")),
            new NamedValue("FieldC", FormulaValue.New("Value3")));
        Assert.Equal(DataType.EmptyRecord, formulaValue.GetDataType());

        RecordDataValue dataValue = formulaValue.ToRecord();
        Assert.Equal(formulaValue.Fields.Count(), dataValue.Properties.Count);
        foreach (KeyValuePair<string, DataValue> property in dataValue.Properties)
        {
            Assert.Contains(property.Key, formulaValue.Fields.Select(field => field.Name));
        }

        RecordValue formulaCopy = Assert.IsType<RecordValue>(dataValue.ToFormula(), exactMatch: false);
        Assert.Equal(formulaCopy.Fields.Count(), dataValue.Properties.Count);
        foreach (NamedValue field in formulaCopy.Fields)
        {
            Assert.Contains(field.Name, dataValue.Properties.Keys);
        }

        Assert.Equal(
            """
            {
              "FieldA": "Value1",
              "FieldB": "Value2",
              "FieldC": "Value3"
            }
            """,
            formulaValue.Format().Replace(Environment.NewLine, "\n"));

        Dictionary<string, int> source =
            new()
            {
                ["FieldA"] = 1,
                ["FieldB"] = 2,
                ["FieldC"] = 3
            };
        FormulaValue formula = source.ToFormula();
        Assert.IsType<RecordValue>(formula, exactMatch: false);
    }

    [Fact]
    public void TableValues()
    {
        RecordValue recordValue = FormulaValue.NewRecordFromFields(
            new NamedValue("FieldA", FormulaValue.New("Value1")),
            new NamedValue("FieldB", FormulaValue.New("Value2")),
            new NamedValue("FieldC", FormulaValue.New("Value3")));
        TableValue formulaValue = FormulaValue.NewTable(recordValue.Type, [recordValue]);

        TableDataValue dataValue = formulaValue.ToTable();
        Assert.Equal(formulaValue.Rows.Count(), dataValue.Values.Length);

        TableValue formulaCopy = Assert.IsType<TableValue>(dataValue.ToFormula(), exactMatch: false);
        Assert.Equal(formulaCopy.Rows.Count(), dataValue.Values.Length);

        Assert.Equal(
            """
            [
              {
                "FieldA": "Value1",
                "FieldB": "Value2",
                "FieldC": "Value3"
              }
            ]
            """,
            formulaValue.Format().Replace(Environment.NewLine, "\n"));
    }

    /// <summary>
    /// Verifies that dynamic rows retain their fields and types through object-model conversion.
    /// </summary>
    [Fact]
    public void DynamicTableRoundTripPreservesFields()
    {
        // Arrange
        ExpandoObject firstRow = new();
        ((IDictionary<string, object?>)firstRow).Add("Item", "notebook");
        ((IDictionary<string, object?>)firstRow).Add("Available", true);
        ExpandoObject secondRow = new();
        ((IDictionary<string, object?>)secondRow).Add("Item", "pencil");
        ((IDictionary<string, object?>)secondRow).Add("Available", false);
        object source = new[] { firstRow, secondRow };

        // Act
        TableType inferredType = Assert.IsAssignableFrom<TableType>(source.GetFormulaType());
        TableValue formula = Assert.IsAssignableFrom<TableValue>(source.ToFormula());
        TableValue restored = Assert.IsAssignableFrom<TableValue>(formula.ToDataValue().ToFormula());

        // Assert
        Assert.Equal(FormulaType.String, inferredType.GetFieldType("Item"));
        Assert.Equal(FormulaType.Boolean, inferredType.GetFieldType("Available"));
        Assert.Equal(["notebook", "pencil"], restored.Rows.Select(row => Assert.IsType<StringValue>(row.Value.GetField("Item")).Value));
        Assert.Equal([true, false], restored.Rows.Select(row => Assert.IsType<BooleanValue>(row.Value.GetField("Available")).Value));
    }

    /// <summary>A dynamic table retains the numeric and temporal distinctions in its field schema.</summary>
    [Fact]
    public void DynamicTableInfersScalarFieldTypes()
    {
        // Arrange
        ExpandoObject row = new();
        IDictionary<string, object?> fields = row;
        fields.Add("Units", 3);
        fields.Add("TotalUnits", 9_000_000_000L);
        fields.Add("Weight", 1.5f);
        fields.Add("Cost", 7.25m);
        fields.Add("Probability", 0.125d);
        fields.Add("Recorded", new DateTime(2026, 6, 1, 13, 30, 0, DateTimeKind.Utc));
        fields.Add("Elapsed", TimeSpan.FromMinutes(3));
        object table = new[] { row };

        // Act
        TableType inferred = Assert.IsAssignableFrom<TableType>(table.GetFormulaType());

        // Assert
        Assert.Equal(FormulaType.Decimal, inferred.GetFieldType("Units"));
        Assert.Equal(FormulaType.Decimal, inferred.GetFieldType("TotalUnits"));
        Assert.Equal(FormulaType.Decimal, inferred.GetFieldType("Weight"));
        Assert.Equal(FormulaType.Decimal, inferred.GetFieldType("Cost"));
        Assert.Equal(FormulaType.Number, inferred.GetFieldType("Probability"));
        Assert.Equal(FormulaType.DateTime, inferred.GetFieldType("Recorded"));
        Assert.Equal(FormulaType.Time, inferred.GetFieldType("Elapsed"));
    }
}
