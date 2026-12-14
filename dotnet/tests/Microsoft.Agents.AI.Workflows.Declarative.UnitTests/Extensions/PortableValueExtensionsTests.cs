// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Declarative.Extensions;
using Microsoft.Agents.AI.Workflows.Declarative.Kit;
using Microsoft.Agents.AI.Workflows.Declarative.PowerFx;
using Microsoft.Extensions.AI;
using Microsoft.PowerFx.Types;

namespace Microsoft.Agents.AI.Workflows.Declarative.UnitTests.Extensions;

public sealed class PortableValueExtensionsTests
{
    [Fact]
    public void InvalidType() => TestInvalidType(IPAddress.Loopback);

    [Fact]
    public void NullType() => TestValidType<object>(null, FormulaType.Blank);

    [Fact]
    public void BooleanType() => TestValidType(true, FormulaType.Boolean);

    [Fact]
    public void StringType() => TestValidType("Hello, World!", FormulaType.String);

    [Fact]
    public void IntType() => TestValidType(int.MinValue, FormulaType.Decimal);

    [Fact]
    public void LongType() => TestValidType(long.MaxValue, FormulaType.Decimal);

    [Fact]
    public void DecimalType() => TestValidType(decimal.MaxValue, FormulaType.Decimal);

    [Fact]
    public void FloatType() => TestValidType(float.MaxValue, FormulaType.Number);

    [Fact]
    public void DoubleType() => TestValidType(double.MinValue, FormulaType.Number);

    [Fact]
    public void DateType() => TestValidType(DateTime.UtcNow.Date, FormulaType.Date);

    [Fact]
    public void DateTimeType() => TestValidType(DateTime.UtcNow, FormulaType.DateTime);

    [Fact]
    public void TimeSpanType() => TestValidType(DateTime.UtcNow.TimeOfDay, FormulaType.Time);

    [Fact]
    public void ChatMessageType() => TestValidType(new ChatMessage(ChatRole.User, "input"), RecordType.Empty());

    [Fact]
    public void ListEmptyType()
    {
        TableValue convertedValue = (TableValue)TestValidType(Array.Empty<int>(), TableType.Empty());
        Assert.Equal(0, convertedValue.Count());
    }

    [Fact]
    public void ListSimpleType()
    {
        TableValue convertedValue = (TableValue)TestValidType(new List<int> { 1, 2, 3 }, TableType.Empty());
        Assert.Equal(3, convertedValue.Count());
        RecordValue firstElement = convertedValue.Rows.First().Value;
        NamedValue recordElement = Assert.Single(firstElement.Fields);
        Assert.Equal("Value", recordElement.Name);
        DecimalValue recordValue = Assert.IsType<DecimalValue>(recordElement.Value);
        Assert.Equal(1, recordValue.Value);
    }

    [Fact]
    public void ListComplexType()
    {
        TableValue convertedValue = (TableValue)TestValidType(new List<ChatMessage> { new(ChatRole.User, "input"), new(ChatRole.Assistant, "output") }, TableType.Empty());
        Assert.Equal(2, convertedValue.Count());
        RecordValue firstElement = convertedValue.Rows.First().Value;
        StringValue typeValue = Assert.IsType<StringValue>(firstElement.GetField(TypeSchema.Discriminator));
        Assert.Equal(nameof(ChatMessage), typeValue.Value);
        StringValue textValue = Assert.IsType<StringValue>(firstElement.GetField(TypeSchema.Message.Fields.Text));
        Assert.Equal("input", textValue.Value);
    }

    [Fact]
    public void TableAsPortableUsesLegacyArrayShape()
    {
        // Arrange
        RecordType recordType = RecordType.Empty().Add("Id", FormulaType.Decimal);
        RecordValue record =
            FormulaValue.NewRecordFromFields(
                recordType,
                new NamedValue("Id", FormulaValue.New(1)));
        TableValue source = FormulaValue.NewTable(recordType, record);

        // Act
        object result = source.AsPortable();

        // Assert
        Assert.IsType<PortableValue[]>(result);
    }

    [Fact]
    public void RecordAsPortableUsesLegacyDictionaryShape()
    {
        // Arrange
        RecordValue source =
            FormulaValue.NewRecordFromFields(
                new NamedValue("Id", FormulaValue.New(1)));

        // Act
        object result = source.AsPortable();

        // Assert
        Assert.IsAssignableFrom<IDictionary<string, PortableValue>>(result);
    }

    [Fact]
    public async Task LegacyRecordTableSupportsAppendAsync()
    {
        // Arrange
        Dictionary<string, decimal>[] source = [new() { ["Id"] = 1 }];
        TableValue restored = Assert.IsAssignableFrom<TableValue>(new PortableValue(source.AsPortable()).ToFormula());
        RecordType recordType = restored.Type.ToRecord();
        RecordValue newRecord =
            FormulaValue.NewRecordFromFields(
                recordType,
                new NamedValue("Id", FormulaValue.New(2)));

        // Act
        await restored.AppendAsync(newRecord, CancellationToken.None);

        // Assert
        Assert.Equal(2, restored.Rows.Count());
    }

    [Fact]
    public async Task LegacyPrimitiveTableSupportsAppendAsync()
    {
        // Arrange
        string[] source = ["one"];
        TableValue restored = Assert.IsAssignableFrom<TableValue>(new PortableValue(source.AsPortable()).ToFormula());
        RecordType recordType = restored.Type.ToRecord();
        RecordValue newRecord =
            FormulaValue.NewRecordFromFields(
                recordType,
                new NamedValue("Value", FormulaValue.New("two")));

        // Act
        await restored.AppendAsync(newRecord, CancellationToken.None);

        // Assert
        string[] values = restored.Rows
            .Select(row => Assert.IsType<StringValue>(row.Value.GetField("Value")).Value)
            .ToArray();
        Assert.Equal(["one", "two"], values);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void LegacyDateTablePreservesFormulaType(bool includeTime)
    {
        // Arrange
        DateTime value = new(2026, 7, 27, includeTime ? 12 : 0, 0, 0, DateTimeKind.Utc);

        // Act
        TableValue restored = Assert.IsAssignableFrom<TableValue>(new PortableValue(new[] { value }.AsPortable()).ToFormula());

        // Assert
        FormulaType expectedType = includeTime ? FormulaType.DateTime : FormulaType.Date;
        Assert.Equal(expectedType, restored.Type.GetFieldType("Value"));
        Assert.Equal(expectedType, Assert.Single(restored.Rows).Value.GetField("Value").Type);
    }

    /// <summary>
    /// Verifies that nested records and blank fields survive a portable round trip.
    /// </summary>
    [Fact]
    public void NestedRecordRoundTripPreservesFields()
    {
        // Arrange
        RecordValue source = FormulaValue.NewRecordFromFields(
            new NamedValue("Label", FormulaValue.New("notebook")),
            new NamedValue("Details", FormulaValue.NewRecordFromFields(
                new NamedValue("Count", FormulaValue.New(3)),
                new NamedValue("Optional", FormulaValue.NewBlank()))));

        // Act
        RecordValue restored = Assert.IsAssignableFrom<RecordValue>(new PortableValue(source.AsPortable()).ToFormula());

        // Assert
        Assert.Equal("notebook", Assert.IsType<StringValue>(restored.GetField("Label")).Value);
        RecordValue details = Assert.IsAssignableFrom<RecordValue>(restored.GetField("Details"));
        Assert.Equal(3m, Assert.IsType<DecimalValue>(details.GetField("Count")).Value);
        Assert.Contains("Optional", details.Fields.Select(field => field.Name));
        Assert.IsType<BlankValue>(details.GetField("Optional"));
    }

    /// <summary>A directly wrapped message restores its role, identifier, and contents.</summary>
    [Fact]
    public void DirectPortableChatMessageRestoresConversationFields()
    {
        // Arrange
        ChatMessage message = new(ChatRole.Assistant, "Your order is ready.") { MessageId = "order-update" };
        PortableValue checkpoint = new(message);

        // Act
        object restored = checkpoint.ToPortableObject();

        // Assert
        var restoredMessage = Assert.IsType<ChatMessage>(restored);
        Assert.Equal(message.Role, restoredMessage.Role);
        Assert.Equal(message.MessageId, restoredMessage.MessageId);
        Assert.Equal(message.Text, Assert.IsType<TextContent>(Assert.Single(restoredMessage.Contents)).Text);
    }

    /// <summary>A nonempty legacy table with no typed first row fails with a schema diagnostic.</summary>
    [Fact]
    public void PortableTableWithBlankFirstRowReportsUnsupportedSchema()
    {
        // Arrange
        PortableValue[] rows = [new(UnassignedValue.Instance), new("notebook")];
        PortableValue checkpoint = new(rows);

        // Act
        var exception = Assert.Throws<DeclarativeModelException>(() => checkpoint.ToFormula());

        // Assert
        Assert.Contains("Unsupported table element type", exception.Message, StringComparison.Ordinal);
        Assert.Contains(FormulaType.Blank.GetType().Name, exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Omitted argument maps stay absent, while explicitly empty maps stay present.</summary>
    [Fact]
    public void NormalizePortableValuesDistinguishesAbsentFromEmptyArguments()
    {
        // Arrange
        IDictionary<string, object?>? omitted = null;
        Dictionary<string, object?> empty = [];

        // Act
        var omittedResult = omitted.NormalizePortableValues();
        var emptyResult = empty.NormalizePortableValues();

        // Assert
        Assert.Null(omittedResult);
        Assert.NotNull(emptyResult);
        Assert.Empty(emptyResult);
    }

    /// <summary>A missing JSON token is invalid rather than an explicitly supplied JSON null.</summary>
    [Fact]
    public void NormalizePortableValueDistinguishesUndefinedJsonFromNull()
    {
        // Arrange
        JsonElement undefined = default;
        using var explicitNull = JsonDocument.Parse("null");

        // Act
        var exception = Assert.Throws<DeclarativeActionException>(() => undefined.NormalizePortableValue());
        var normalized = explicitNull.RootElement.NormalizePortableValue();

        // Assert
        Assert.Contains(nameof(JsonValueKind.Undefined), exception.Message, StringComparison.Ordinal);
        Assert.Null(normalized);
    }

    /// <summary>
    /// Verifies that normalization unwraps portable arguments and materializes nested JSON arguments.
    /// </summary>
    [Fact]
    public void NormalizePortableValuesMaterializesNestedArguments()
    {
        // Arrange
        using JsonDocument document = JsonDocument.Parse("""{"flags":[true,false,null],"label":"paper","count":3,"weight":1.5}""");
        Dictionary<string, object?> inputs = new()
        {
            ["details"] = document.RootElement,
            ["item"] = new PortableValue("notebook"),
            ["quantity"] = new PortableValue(2),
            ["unit"] = "box",
        };

        // Act
        IDictionary<string, object?>? normalized = inputs.NormalizePortableValues();

        // Assert
        Assert.NotNull(normalized);
        IDictionary<string, object?> details = Assert.IsAssignableFrom<IDictionary<string, object?>>(normalized["details"]);
        Assert.Equal(new object?[] { true, false, null }, Assert.IsType<object?[]>(details["flags"]));
        Assert.Equal("paper", details["label"]);
        Assert.Equal(3d, Assert.IsType<double>(details["count"]));
        Assert.Equal(1.5d, Assert.IsType<double>(details["weight"]));
        Assert.Equal("notebook", normalized["item"]);
        Assert.Equal(2, normalized["quantity"]);
        Assert.Equal("box", normalized["unit"]);
    }

    /// <summary>Unsupported values identify the type that could not be normalized.</summary>
    [Fact]
    public void NormalizeRejectsUnsupportedPortableType()
    {
        // Arrange
        var argument = new PortableValue(new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc));

        // Act
        var exception = Assert.Throws<DeclarativeActionException>(() => argument.Normalize());

        // Assert
        Assert.Contains(nameof(DateTime), exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Portable tool arguments retain numeric precision and runtime types during normalization.</summary>
    [Fact]
    public void NormalizePortableValuesPreservesNumericTypes()
    {
        // Arrange
        Dictionary<string, object?> inputs = new()
        {
            ["sequence"] = new PortableValue(long.MaxValue),
            ["total"] = new PortableValue(0.1234567890123456789m),
            ["weight"] = new PortableValue(1.25f),
            ["average"] = new PortableValue(1.25d),
            ["rounded"] = new PortableValue(false),
        };

        // Act
        var normalized = inputs.NormalizePortableValues();

        // Assert
        Assert.NotNull(normalized);
        Assert.Equal(long.MaxValue, Assert.IsType<long>(normalized["sequence"]));
        Assert.Equal(0.1234567890123456789m, Assert.IsType<decimal>(normalized["total"]));
        Assert.Equal(1.25f, Assert.IsType<float>(normalized["weight"]));
        Assert.Equal(1.25d, Assert.IsType<double>(normalized["average"]));
        Assert.False(Assert.IsType<bool>(normalized["rounded"]));
    }

    [Fact]
    public void DictionaryType()
    {
        RecordValue convertedValue = (RecordValue)TestValidType(new Dictionary<string, int> { { "A", 1 }, { "B", 2 } }, RecordType.Empty());
        Assert.Equal(2, convertedValue.Fields.Count());
        NamedValue firstElement = convertedValue.Fields.First();
        Assert.Equal("A", firstElement.Name);
        DecimalValue firstElementValue = Assert.IsType<DecimalValue>(firstElement.Value);
        Assert.Equal(1, firstElementValue.Value);
    }

    [Fact]
    public void ObjectType()
    {
        RecordValue convertedValue = (RecordValue)TestValidType(FormulaValue.NewRecordFromFields(new NamedValue("key", FormulaValue.New(3))).ToDataValue().ToObject(), RecordType.Empty());
        Assert.Single(convertedValue.Fields);
        NamedValue firstElement = convertedValue.Fields.First();
        Assert.Equal("key", firstElement.Name);
        DecimalValue firstElementValue = Assert.IsType<DecimalValue>(firstElement.Value);
        Assert.Equal(3, firstElementValue.Value);
    }

    private static void TestInvalidType(object? sourceValue)
    {
        Assert.Throws<DeclarativeModelException>(() => sourceValue.AsPortable());

        PortableValue portableValue = new(sourceValue ?? UnassignedValue.Instance);
        Assert.Throws<DeclarativeModelException>(() => portableValue.ToFormula());
    }

    private static FormulaValue TestValidType<TValue>(TValue? sourceValue, FormulaType expectedType) where TValue : notnull
    {
        object portableObject = sourceValue.AsPortable();
        Assert.IsNotType<PortableValue>(portableObject);
        PortableValue portableValue = new(portableObject);
        FormulaValue formulaValue = portableValue.ToFormula();
        Assert.NotNull(formulaValue);
        Assert.Equal(expectedType.GetType(), formulaValue.Type.GetType());
        return formulaValue;
    }
}
