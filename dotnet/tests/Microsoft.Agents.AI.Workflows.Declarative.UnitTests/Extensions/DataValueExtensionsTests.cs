// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections;
using System.Collections.Generic;
using System.Collections.Immutable;
using System.Linq;
using Microsoft.Agents.AI.Workflows.Declarative.Extensions;
using Microsoft.Agents.AI.Workflows.Declarative.Kit;
using Microsoft.Agents.AI.Workflows.Declarative.PowerFx;
using Microsoft.Agents.ObjectModel;
using Microsoft.Extensions.AI;
using Microsoft.PowerFx.Types;

namespace Microsoft.Agents.AI.Workflows.Declarative.UnitTests.Extensions;

public sealed class DataValueExtensionsTests
{
    /// <summary>A table without rows becomes an empty typed formula table and an empty CLR sequence.</summary>
    [Fact]
    public void EmptyTable_ConvertsWithoutInferringColumns()
    {
        // Arrange
        DataValue table = DataValue.EmptyTable;

        // Act
        FormulaValue formula = table.ToFormula();
        object? converted = table.ToObject();

        // Assert
        Assert.Empty(Assert.IsAssignableFrom<TableValue>(formula).Rows);
        Assert.Empty(Assert.IsAssignableFrom<IEnumerable<object>>(converted));
    }

    /// <summary>CLR state turns a dictionary into named fields and a nested sequence into ordered table rows.</summary>
    [Fact]
    public void ToDataValue_ConvertsNestedClrRecordAndSequence()
    {
        // Arrange
        object source = new Dictionary<string, object?>
        {
            ["Label"] = "supplies",
            ["Items"] = new[] { "notebook", "pencil" },
            ["Notes"] = null,
        };

        // Act
        var record = Assert.IsType<RecordDataValue>(source.ToDataValue());

        // Assert
        Assert.Equal("supplies", Assert.IsType<StringDataValue>(record.Properties["Label"]).Value);
        var items = Assert.IsType<TableDataValue>(record.Properties["Items"]);
        Assert.Collection(items.Values,
            row => Assert.Equal("notebook", Assert.IsType<StringDataValue>(row.Properties["Value"]).Value),
            row => Assert.Equal("pencil", Assert.IsType<StringDataValue>(row.Properties["Value"]).Value));
        Assert.IsType<BlankDataValue>(record.Properties["Notes"]);
    }

    /// <summary>An unsupported CLR scalar cannot silently become a blank workflow value.</summary>
    [Fact]
    public void ToDataValue_RejectsUnsupportedClrValue()
    {
        // Arrange
        object source = Guid.Empty;

        // Act
        var exception = Assert.Throws<DeclarativeModelException>(() => source.ToDataValue());

        // Assert
        Assert.Contains(nameof(Guid), exception.Message, StringComparison.Ordinal);
    }

    /// <summary>A file schema maps to a blob, but a file reference is not a materialized formula or CLR literal.</summary>
    [Fact]
    public void FileLiteralReportsUnsupportedConversionWithoutReadingTheFile()
    {
        // Arrange
        DataValue file = FileDataValue.Create(new ConversationFileReference("inventory-attachment"));

        // Act
        var formula = Assert.IsType<ErrorValue>(file.ToFormula());
        var exception = Assert.Throws<DeclarativeModelException>(() => file.ToObject());

        // Assert
        Assert.Equal(FormulaType.Blob, DataType.File.ToFormulaType());
        Assert.Contains(nameof(FileDataValue), Assert.Single(formula.Errors).Message, StringComparison.Ordinal);
        Assert.Contains(nameof(FileDataValue), exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Specialized declared schemas retain their Power Fx counterpart.</summary>
    [Fact]
    public void SpecializedSchemasPreserveFormulaTypes()
    {
        // Arrange
        DataType[] types = [DataType.Color, DataType.Guid, DataType.Any, DataType.Unspecified];

        // Act
        var actual = types.Select(type => type.ToFormulaType()).ToArray();

        // Assert
        Assert.Equal(new[] { FormulaType.Color, FormulaType.Guid, FormulaType.UntypedObject, FormulaType.Unknown }, actual);
    }

    /// <summary>Tagged dynamic rows preserve their field names and values at the CLR boundary.</summary>
    [Fact]
    public void ToObject_RestoresTaggedDynamicRows()
    {
        // Arrange
        RecordDataValue first = CreateRow("notebook", 3);
        RecordDataValue second = CreateRow("pencil", 8);
        DataValue table = DataValue.TableFromRecords(first, second);

        // Act
        object? row = first.ToObject();
        object? rows = table.ToObject();

        // Assert
        VerifyRow(Assert.IsAssignableFrom<IDictionary<string, object?>>(row), "notebook", 3);
        Assert.Collection(Assert.IsAssignableFrom<IEnumerable<IDictionary<string, object?>>>(rows),
            item => VerifyRow(item, "notebook", 3),
            item => VerifyRow(item, "pencil", 8));

        static RecordDataValue CreateRow(string name, int count) => DataValue.RecordFromFields(
            new KeyValuePair<string, DataValue>(TypeSchema.Discriminator, StringDataValue.Create("ExpandoObject")),
            new KeyValuePair<string, DataValue>("Name", StringDataValue.Create(name)),
            new KeyValuePair<string, DataValue>("Count", NumberDataValue.Create(count)));

        static void VerifyRow(IDictionary<string, object?> fields, string name, int count)
        {
            Assert.Equal(name, Assert.IsType<string>(fields["Name"]));
            Assert.Equal(count, Assert.IsType<decimal>(fields["Count"]));
        }
    }

    /// <summary>A scalar <c>Value</c> column remains a row field rather than being interpreted as a nested record.</summary>
    [Fact]
    public void ToObject_PreservesScalarValueColumn()
    {
        // Arrange
        DataValue table = DataValue.TableFromRecords(DataValue.RecordFromFields(
            new KeyValuePair<string, DataValue>("Value", StringDataValue.Create("notebook"))));

        // Act
        object? value = table.ToObject();

        // Assert
        var row = Assert.Single(Assert.IsAssignableFrom<IEnumerable<object>>(value));
        var field = Assert.Single(Assert.IsAssignableFrom<IDictionary<string, object?>>(row));
        Assert.Equal("Value", field.Key);
        Assert.Equal("notebook", field.Value);
    }

    /// <summary>An option literal projects its stable name into a formula or a CLR value.</summary>
    [Fact]
    public void OptionLiteral_ProjectsItsName()
    {
        // Arrange
        DataValue literal = new OptionDataValue.Builder { Value = "submitted", OptionSetName = "OrderStatus" }.Build();

        // Act
        FormulaValue formula = literal.ToFormula();
        object? value = literal.ToObject();

        // Assert
        Assert.Equal("submitted", Assert.IsType<StringValue>(formula).Value);
        Assert.Equal("submitted", Assert.IsType<string>(value));
    }

    /// <summary>Converting table records to CLR values preserves names, row order, and temporal types.</summary>
    [Fact]
    public void ToObject_ConvertsTableRecordsInOrder()
    {
        // Arrange
        DateTime date = new(2026, 6, 1);
        DateTime appointment = date.AddHours(13);
        TimeSpan duration = TimeSpan.FromMinutes(45);
        RecordDataValue first = DataValue.RecordFromFields(
            new KeyValuePair<string, DataValue>("Start", DateTimeDataValue.Create(appointment)),
            new KeyValuePair<string, DataValue>("Duration", TimeDataValue.Create(duration)));
        RecordDataValue second = DataValue.RecordFromFields(
            new KeyValuePair<string, DataValue>("Start", DateDataValue.Create(date)),
            new KeyValuePair<string, DataValue>("Duration", DataValue.Blank()));
        DataValue table = DataValue.TableFromRecords(first, second);

        // Act
        var records = Assert.IsAssignableFrom<IEnumerable<object>>(table.ToObject());

        // Assert
        Assert.Collection(records,
            row =>
            {
                var fields = Assert.IsAssignableFrom<IDictionary<string, object?>>(row);
                Assert.Equal(appointment, Assert.IsType<DateTime>(fields["Start"]));
                Assert.Equal(duration, Assert.IsType<TimeSpan>(fields["Duration"]));
            },
            row =>
            {
                var fields = Assert.IsAssignableFrom<IDictionary<string, object?>>(row);
                Assert.Equal(date, Assert.IsType<DateTime>(fields["Start"]));
                Assert.Null(fields["Duration"]);
            });
    }

    /// <summary>Workflow state reconstructs typed chat messages from both a single record and a conversation table.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ToObject_RestoresChatMessageRecordsAndTables(bool wrapRows)
    {
        // Arrange
        const string Question = "Is the notebook available?";
        const string Answer = "Three are available.";
        RecordDataValue message = CreateMessage("User", Question);
        RecordDataValue response = CreateMessage("Agent", Answer);
        DataValue table = wrapRows
            ? DataValue.TableFromRecords(Wrap(message), Wrap(response))
            : DataValue.TableFromRecords(message, response);

        // Act
        object? restoredMessage = message.ToObject();
        object? restoredConversation = table.ToObject();

        // Assert
        VerifyMessage(ChatRole.User, Question, Assert.IsType<ChatMessage>(restoredMessage));
        Assert.Collection(Assert.IsType<ChatMessage[]>(restoredConversation),
            item => VerifyMessage(ChatRole.User, Question, item),
            item => VerifyMessage(ChatRole.Assistant, Answer, item));

        static RecordDataValue CreateMessage(string role, string text) => DataValue.RecordFromFields(
            new KeyValuePair<string, DataValue>(TypeSchema.Discriminator, StringDataValue.Create(nameof(ChatMessage))),
            new KeyValuePair<string, DataValue>(TypeSchema.Message.Fields.Role, StringDataValue.Create(role)),
            new KeyValuePair<string, DataValue>(TypeSchema.Message.Fields.Content, DataValue.TableFromRecords(
                DataValue.RecordFromFields(new KeyValuePair<string, DataValue>(TypeSchema.MessageContent.Fields.Value, StringDataValue.Create(text))))));

        static RecordDataValue Wrap(RecordDataValue message) =>
            DataValue.RecordFromFields(new KeyValuePair<string, DataValue>("Value", message));

        static void VerifyMessage(ChatRole role, string text, ChatMessage actual)
        {
            Assert.Equal(role, actual.Role);
            Assert.Equal(text, Assert.IsType<TextContent>(Assert.Single(actual.Contents)).Text);
        }
    }

    [Fact]
    public void ToDataValueWithNull()
    {
        // Arrange
        object? value = null;

        // Act
        DataValue result = value.ToDataValue();

        // Assert
        Assert.IsType<BlankDataValue>(result);
    }

    [Fact]
    public void ToDataValueWithUnassignedValue()
    {
        // Arrange
        object value = UnassignedValue.Instance;

        // Act
        DataValue result = value.ToDataValue();

        // Assert
        Assert.IsType<BlankDataValue>(result);
    }

    [Fact]
    public void ToDataValueWithBooleanTrue()
    {
        // Arrange
        const bool Value = true;

        // Act
        DataValue result = Value.ToDataValue();

        // Assert
        BooleanDataValue boolValue = Assert.IsType<BooleanDataValue>(result);
        Assert.True(boolValue.Value);
    }

    [Fact]
    public void ToDataValueWithBooleanFalse()
    {
        // Arrange
        const bool Value = false;

        // Act
        DataValue result = Value.ToDataValue();

        // Assert
        BooleanDataValue boolValue = Assert.IsType<BooleanDataValue>(result);
        Assert.False(boolValue.Value);
    }

    [Fact]
    public void ToDataValueWithInt()
    {
        // Arrange
        const int Value = 42;

        // Act
        DataValue result = Value.ToDataValue();

        // Assert
        NumberDataValue numberValue = Assert.IsType<NumberDataValue>(result);
        Assert.Equal(42, numberValue.Value);
    }

    [Fact]
    public void ToDataValueWithLong()
    {
        // Arrange
        const long Value = 9876543210L;

        // Act
        DataValue result = Value.ToDataValue();

        // Assert
        NumberDataValue numberValue = Assert.IsType<NumberDataValue>(result);
        Assert.Equal(9876543210L, numberValue.Value);
    }

    [Fact]
    public void ToDataValueWithFloat()
    {
        // Arrange
        const float Value = 3.14f;

        // Act
        DataValue result = Value.ToDataValue();

        // Assert
        FloatDataValue floatValue = Assert.IsType<FloatDataValue>(result);
        Assert.Equal(3.14f, floatValue.Value, precision: 2);
    }

    [Fact]
    public void ToDataValueWithDecimal()
    {
        // Arrange
        const decimal Value = 123.456m;

        // Act
        DataValue result = Value.ToDataValue();

        // Assert
        NumberDataValue numberValue = Assert.IsType<NumberDataValue>(result);
        Assert.Equal(123.456m, numberValue.Value);
    }

    [Fact]
    public void ToDataValueWithDouble()
    {
        // Arrange
        const double Value = 2.71828;

        // Act
        DataValue result = Value.ToDataValue();

        // Assert
        FloatDataValue floatValue = Assert.IsType<FloatDataValue>(result);
        Assert.Equal(2.71828, floatValue.Value, precision: 5);
    }

    [Fact]
    public void ToDataValueWithString()
    {
        // Arrange
        const string Value = "Test String";

        // Act
        DataValue result = Value.ToDataValue();

        // Assert
        StringDataValue stringValue = Assert.IsType<StringDataValue>(result);
        Assert.Equal("Test String", stringValue.Value);
    }

    [Fact]
    public void ToDataValueWithDateTimeZeroTime()
    {
        // Arrange
        DateTime value = new(2025, 10, 17, 0, 0, 0);

        // Act
        DataValue result = value.ToDataValue();

        // Assert
        DateDataValue dateValue = Assert.IsType<DateDataValue>(result);
        Assert.Equal(new DateTime(2025, 10, 17), dateValue.Value);
    }

    [Fact]
    public void ToDataValueWithDateTimeNonZeroTime()
    {
        // Arrange
        DateTime value = new(2025, 10, 17, 14, 30, 45);

        // Act
        DataValue result = value.ToDataValue();

        // Assert
        DateTimeDataValue dateTimeValue = Assert.IsType<DateTimeDataValue>(result);
        Assert.Equal(new DateTime(2025, 10, 17, 14, 30, 45), dateTimeValue.Value.DateTime);
    }

    [Fact]
    public void ToDataValueWithTimeSpan()
    {
        // Arrange
        TimeSpan value = TimeSpan.FromHours(2.5);

        // Act
        DataValue result = value.ToDataValue();

        // Assert
        TimeDataValue timeValue = Assert.IsType<TimeDataValue>(result);
        Assert.Equal(TimeSpan.FromHours(2.5), timeValue.Value);
    }

    [Fact]
    public void ToDataValueWithDataValue()
    {
        // Arrange
        DataValue value = StringDataValue.Create("Already a DataValue");

        // Act
        DataValue result = value.ToDataValue();

        // Assert
        Assert.Same(value, result);
    }

    [Fact]
    public void ToDataValueWithFormulaValue()
    {
        // Arrange
        FormulaValue value = FormulaValue.New(123);

        // Act
        DataValue result = value.ToDataValue();

        // Assert
        NumberDataValue numberValue = Assert.IsType<NumberDataValue>(result);
        Assert.Equal(123, numberValue.Value);
    }

    [Fact]
    public void ToFormulaWithNull()
    {
        // Arrange
        DataValue? value = null;

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        Assert.IsType<BlankValue>(result);
    }

    [Fact]
    public void ToFormulaWithBlankDataValue()
    {
        // Arrange
        DataValue value = DataValue.Blank();

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        Assert.IsType<BlankValue>(result);
    }

    [Fact]
    public void ToFormulaWithBooleanDataValue()
    {
        // Arrange
        DataValue value = BooleanDataValue.Create(true);

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        BooleanValue boolValue = Assert.IsType<BooleanValue>(result);
        Assert.True(boolValue.Value);
    }

    [Fact]
    public void ToFormulaWithNumberDataValue()
    {
        // Arrange
        DataValue value = NumberDataValue.Create(99.5m);

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        DecimalValue decimalValue = Assert.IsType<DecimalValue>(result);
        Assert.Equal(99.5m, decimalValue.Value);
    }

    [Fact]
    public void ToFormulaWithFloatDataValue()
    {
        // Arrange
        DataValue value = FloatDataValue.Create(1.23);

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        NumberValue numberValue = Assert.IsType<NumberValue>(result);
        Assert.Equal(1.23, numberValue.Value, precision: 2);
    }

    [Fact]
    public void ToFormulaWithStringDataValue()
    {
        // Arrange
        DataValue value = StringDataValue.Create("Test");

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        StringValue stringValue = Assert.IsType<StringValue>(result);
        Assert.Equal("Test", stringValue.Value);
    }

    [Fact]
    public void ToFormulaWithDateTimeDataValue()
    {
        // Arrange
        DateTime dateTime = new(2025, 10, 17, 12, 0, 0);
        DataValue value = DateTimeDataValue.Create(dateTime);

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        DateTimeValue dateTimeValue = Assert.IsType<DateTimeValue>(result);
        Assert.Equal(dateTime, dateTimeValue.GetConvertedValue(TimeZoneInfo.Utc));
    }

    [Fact]
    public void ToFormulaWithDateDataValue()
    {
        // Arrange
        DateTime date = new(2025, 10, 17);
        DataValue value = DateDataValue.Create(date);

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        DateValue dateValue = Assert.IsType<DateValue>(result);
        Assert.Equal(date, dateValue.GetConvertedValue(TimeZoneInfo.Utc));
    }

    [Fact]
    public void ToFormulaWithTimeDataValue()
    {
        // Arrange
        TimeSpan time = TimeSpan.FromHours(3);
        DataValue value = TimeDataValue.Create(time);

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        TimeValue timeValue = Assert.IsType<TimeValue>(result);
        Assert.Equal(time, timeValue.Value);
    }

    [Fact]
    public void ToFormulaWithRecordDataValue()
    {
        // Arrange
        DataValue value = DataValue.RecordFromFields(
            new KeyValuePair<string, DataValue>("Name", StringDataValue.Create("John")),
            new KeyValuePair<string, DataValue>("Age", NumberDataValue.Create(30)));

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        RecordValue recordValue = Assert.IsType<RecordValue>(result, exactMatch: false);
        Assert.Equal(2, recordValue.Fields.Count());
    }

    [Fact]
    public void ToFormulaWithTableDataValue()
    {
        // Arrange
        RecordDataValue record = DataValue.RecordFromFields(
            new KeyValuePair<string, DataValue>("Field", StringDataValue.Create("Value")));
        DataValue value = DataValue.TableFromRecords(ImmutableArray.Create(record));

        // Act
        FormulaValue result = value.ToFormula();

        // Assert
        TableValue tableValue = Assert.IsType<TableValue>(result, exactMatch: false);
        Assert.Single(tableValue.Rows);
    }

    [Fact]
    public void ToFormulaTypeWithNull()
    {
        // Arrange
        DataValue? value = null;

        // Act
        FormulaType result = value.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.Blank, result);
    }

    [Fact]
    public void ToFormulaTypeWithBooleanDataValue()
    {
        // Arrange
        DataValue value = BooleanDataValue.Create(true);

        // Act
        FormulaType result = value.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.Boolean, result);
    }

    [Fact]
    public void ToFormulaTypeWithStringDataValue()
    {
        // Arrange
        DataValue value = StringDataValue.Create("Test");

        // Act
        FormulaType result = value.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.String, result);
    }

    [Fact]
    public void DataTypeToFormulaTypeWithNull()
    {
        // Arrange
        DataType? type = null;

        // Act
        FormulaType result = type.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.Blank, result);
    }

    [Fact]
    public void DataTypeToFormulaTypeWithBooleanDataType()
    {
        // Arrange
        DataType type = BooleanDataType.Instance;

        // Act
        FormulaType result = type.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.Boolean, result);
    }

    [Fact]
    public void DataTypeToFormulaTypeWithNumberDataType()
    {
        // Arrange
        DataType type = NumberDataType.Instance;

        // Act
        FormulaType result = type.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.Decimal, result);
    }

    [Fact]
    public void DataTypeToFormulaTypeWithFloatDataType()
    {
        // Arrange
        DataType type = FloatDataType.Instance;

        // Act
        FormulaType result = type.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.Number, result);
    }

    [Fact]
    public void DataTypeToFormulaTypeWithStringDataType()
    {
        // Arrange
        DataType type = StringDataType.Instance;

        // Act
        FormulaType result = type.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.String, result);
    }

    [Fact]
    public void DataTypeToFormulaTypeWithDateTimeDataType()
    {
        // Arrange
        DataType type = DateTimeDataType.Instance;

        // Act
        FormulaType result = type.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.DateTime, result);
    }

    [Fact]
    public void DataTypeToFormulaTypeWithDateDataType()
    {
        // Arrange
        DataType type = DateDataType.Instance;

        // Act
        FormulaType result = type.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.Date, result);
    }

    [Fact]
    public void DataTypeToFormulaTypeWithTimeDataType()
    {
        // Arrange
        DataType type = TimeDataType.Instance;

        // Act
        FormulaType result = type.ToFormulaType();

        // Assert
        Assert.Equal(FormulaType.Time, result);
    }

    [Fact]
    public void ToObjectWithNull()
    {
        // Arrange
        DataValue? value = null;

        // Act
        object? result = value.ToObject();

        // Assert
        Assert.Null(result);
    }

    [Fact]
    public void ToObjectWithBlankDataValue()
    {
        // Arrange
        DataValue value = DataValue.Blank();

        // Act
        object? result = value.ToObject();

        // Assert
        Assert.Null(result);
    }

    [Fact]
    public void ToObjectWithBooleanDataValue()
    {
        // Arrange
        DataValue value = BooleanDataValue.Create(true);

        // Act
        object? result = value.ToObject();

        // Assert
        Assert.IsType<bool>(result);
        Assert.True((bool)result);
    }

    [Fact]
    public void ToObjectWithNumberDataValue()
    {
        // Arrange
        DataValue value = NumberDataValue.Create(42.5m);

        // Act
        object? result = value.ToObject();

        // Assert
        Assert.IsType<decimal>(result);
        Assert.Equal(42.5m, (decimal)result);
    }

    [Fact]
    public void ToObjectWithStringDataValue()
    {
        // Arrange
        DataValue value = StringDataValue.Create("Hello");

        // Act
        object? result = value.ToObject();

        // Assert
        Assert.IsType<string>(result);
        Assert.Equal("Hello", (string)result);
    }

    [Fact]
    public void ToClrTypeWithBooleanDataType()
    {
        // Arrange
        DataType type = BooleanDataType.Instance;

        // Act
        Type result = type.ToClrType();

        // Assert
        Assert.Equal(typeof(bool), result);
    }

    [Fact]
    public void ToClrTypeWithNumberDataType()
    {
        // Arrange
        DataType type = NumberDataType.Instance;

        // Act
        Type result = type.ToClrType();

        // Assert
        Assert.Equal(typeof(decimal), result);
    }

    [Fact]
    public void ToClrTypeWithFloatDataType()
    {
        // Arrange
        DataType type = FloatDataType.Instance;

        // Act
        Type result = type.ToClrType();

        // Assert
        Assert.Equal(typeof(double), result);
    }

    [Fact]
    public void ToClrTypeWithStringDataType()
    {
        // Arrange
        DataType type = StringDataType.Instance;

        // Act
        Type result = type.ToClrType();

        // Assert
        Assert.Equal(typeof(string), result);
    }

    [Fact]
    public void ToClrTypeWithDateTimeDataType()
    {
        // Arrange
        DataType type = DateTimeDataType.Instance;

        // Act
        Type result = type.ToClrType();

        // Assert
        Assert.Equal(typeof(DateTime), result);
    }

    [Fact]
    public void ToClrTypeWithTimeDataType()
    {
        // Arrange
        DataType type = TimeDataType.Instance;

        // Act
        Type result = type.ToClrType();

        // Assert
        Assert.Equal(typeof(TimeSpan), result);
    }

    /// <summary>
    /// Converting numeric table data back to a CLR list preserves the single-column rows and order.
    /// </summary>
    [Fact]
    public void AsListPreservesFloatingPointTableValues()
    {
        // Arrange
        DataValue table = DataValue.TableFromValues([FloatDataValue.Create(-2.5), FloatDataValue.Create(0.25)]);

        // Act
        IList<Dictionary<string, object?>>? rows = table.AsList<Dictionary<string, object?>>();

        // Assert
        Assert.NotNull(rows);
        Assert.Collection(rows,
            row => Assert.Equal(-2.5, Assert.IsType<double>(row["Value"])),
            row => Assert.Equal(0.25, Assert.IsType<double>(row["Value"])));
    }

    [Fact]
    public void AsListWithNull()
    {
        // Arrange
        DataValue? value = null;

        // Act
        IList<string>? result = value.AsList<string>();

        // Assert
        Assert.Null(result);
    }

    [Fact]
    public void AsListWithBlankDataValue()
    {
        // Arrange
        DataValue value = DataValue.Blank();

        // Act
        IList<string>? result = value.AsList<string>();

        // Assert
        Assert.Null(result);
    }

    [Fact]
    public void NewBlankWithNullDataType()
    {
        // Arrange
        DataType? type = null;

        // Act
        FormulaValue result = type.NewBlank();

        // Assert
        Assert.IsType<BlankValue>(result);
    }

    [Fact]
    public void NewBlankWithBooleanDataType()
    {
        // Arrange
        DataType type = BooleanDataType.Instance;

        // Act
        FormulaValue result = type.NewBlank();

        // Assert
        Assert.IsType<BlankValue>(result);
    }

    [Fact]
    public void ToRecordValueWithRecordDataValue()
    {
        // Arrange
        RecordDataValue recordDataValue = DataValue.RecordFromFields(
            new KeyValuePair<string, DataValue>("Field1", StringDataValue.Create("Value1")),
            new KeyValuePair<string, DataValue>("Field2", NumberDataValue.Create(123)));

        // Act
        RecordValue result = recordDataValue.ToRecordValue();

        // Assert
        Assert.NotNull(result);
        Assert.Equal(2, result.Fields.Count());

        Assert.NotNull(result.GetField("Field1"));
        Assert.NotNull(result.GetField("Field2"));
    }

    [Fact]
    public void ToRecordTypeWithRecordDataType()
    {
        // Arrange
        RecordDataType recordDataType = new RecordDataType.Builder
        {
            Properties =
            {
                ["Name"] = new PropertyInfo.Builder
                {
                    Type = StringDataType.Instance
                }.Build(),
                ["Count"] = new PropertyInfo.Builder
                {
                    Type = NumberDataType.Instance
                }.Build()
            }
        }.Build();

        // Act
        RecordType result = recordDataType.ToRecordType();

        // Assert
        Assert.NotNull(result);
        IEnumerable<NamedFormulaType> fieldTypes = result.GetFieldTypes();
        List<NamedFormulaType> fieldTypesList = fieldTypes.ToList();
        Assert.Equal(2, fieldTypesList.Count);

        IEnumerable<string> fieldNames = fieldTypesList.Select(f => f.Name.Value);
        Assert.Contains("Name", fieldNames);
        Assert.Contains("Count", fieldNames);

        NamedFormulaType nameField = fieldTypesList.First(f => f.Name.Value == "Name");
        NamedFormulaType countField = fieldTypesList.First(f => f.Name.Value == "Count");
        Assert.Equal(FormulaType.String, nameField.Type);
        Assert.Equal(FormulaType.Decimal, countField.Type);
    }

    [Fact]
    public void ToRecordValueWithDictionary()
    {
        // Arrange
        IDictionary dictionary = new Dictionary<string, object>
        {
            ["Key1"] = "Value1",
            ["Key2"] = 42
        };

        // Act
        RecordDataValue result = dictionary.ToRecordValue();

        // Assert
        Assert.NotNull(result);
        Assert.Equal(2, result.Properties.Count);
        Assert.True(result.Properties.ContainsKey("Key1"));
        Assert.True(result.Properties.ContainsKey("Key2"));
    }

    [Fact]
    public void ToTableValueWithEmptyEnumerable()
    {
        // Arrange
        IEnumerable enumerable = Array.Empty<object>();

        // Act
        TableDataValue result = enumerable.ToTableValue();

        // Assert
        Assert.NotNull(result);
        Assert.Empty(result.Values);
    }

    [Fact]
    public void ToTableValueWithDictionaryEnumerable()
    {
        // Arrange
        IEnumerable enumerable = new List<IDictionary>
        {
            new Dictionary<string, object> { ["Name"] = "Alice", ["Age"] = 30 },
            new Dictionary<string, object> { ["Name"] = "Bob", ["Age"] = 25 }
        };

        // Act
        TableDataValue result = enumerable.ToTableValue();

        // Assert
        Assert.NotNull(result);
    }

    [Fact]
    public void ToTableValueWithPrimitiveEnumerable()
    {
        // Arrange
        IEnumerable enumerable = new List<int> { 1, 2, 3 };

        // Act
        TableDataValue result = enumerable.ToTableValue();

        // Assert
        Assert.NotNull(result);
        Assert.Equal(3, result.Values.Length);
    }
}
