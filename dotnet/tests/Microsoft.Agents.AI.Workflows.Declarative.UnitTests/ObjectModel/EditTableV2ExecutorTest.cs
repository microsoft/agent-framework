// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Declarative.Extensions;
using Microsoft.Agents.AI.Workflows.Declarative.Kit;
using Microsoft.Agents.AI.Workflows.Declarative.ObjectModel;
using Microsoft.Agents.AI.Workflows.Declarative.PowerFx;
using Microsoft.Agents.ObjectModel;
using Microsoft.PowerFx.Types;
using Moq;

namespace Microsoft.Agents.AI.Workflows.Declarative.UnitTests.ObjectModel;

/// <summary>
/// Tests for <see cref="EditTableV2Executor"/>.
/// </summary>
public sealed class EditTableV2ExecutorTest(ITestOutputHelper output) : WorkflowActionExecutorTest(output)
{
    [Theory]
    [InlineData(SensitivityLevel.None)]
    [InlineData(SensitivityLevel.Sensitive)]
    public async Task RemoveWithBlankValueDoesNotQueueValueUpdatesAsync(SensitivityLevel sensitivity)
    {
        // Arrange
        FormulaValue table = this.State.Engine.Eval("Table({id: 1})");
        this.State.Set("MyTable", table);
        this.State.Set("Setting", FormulaValue.New(false), VariableScopeNames.Environment, sensitivity);
        this.State.Bind();
        EditTableV2 model = this.CreateModel(
            nameof(RemoveWithBlankValueDoesNotQueueValueUpdatesAsync), "MyTable",
            new RemoveItemOperation.Builder
            {
                Value = ValueExpression.Expression("If(Env.Setting, Table({id: 1}))").ToBuilder()
            }.Build());
        EditTableV2Executor action = new(model, this.State);
        Mock<IWorkflowContext> context = new();

        // Act
        await action.HandleAsync(new ActionExecutorResult(action.Id), context.Object);

        // Assert
        context.Verify(c => c.QueueStateUpdateAsync(
            It.IsAny<string>(), It.IsAny<object>(), VariableScopeNames.Local, It.IsAny<CancellationToken>()), Times.Never);
        Assert.Same(table, this.State.Get("MyTable"));
        Assert.Equal(sensitivity, this.State.GetSensitivity("MyTable"));
        if (sensitivity == SensitivityLevel.Sensitive)
        {
            context.Verify(c => c.QueueStateUpdateAsync(
                "MyTable", sensitivity, WorkflowFormulaState.GetSensitivityScopeName(VariableScopeNames.Local),
                It.IsAny<CancellationToken>()), Times.Once);
        }
    }

    [Theory]
    [InlineData("Table({id: 1})")]
    [InlineData("Blank()")]
    [InlineData("\"sample\"")]
    public async Task EditWithLabeledTargetPreservesSensitivityAsync(string expression)
    {
        // Arrange
        this.State.Set("MyTable", this.State.Engine.Eval(expression), sensitivity: SensitivityLevel.Sensitive);
        EditTableV2 model = this.CreateModel(
            nameof(EditWithLabeledTargetPreservesSensitivityAsync), "MyTable", new ClearItemsOperation.Builder().Build());
        EditTableV2Executor action = new(model, this.State);

        // Act
        await this.ExecuteAsync(action);

        // Assert
        Assert.Empty(Assert.IsAssignableFrom<TableValue>(this.State.Get("MyTable")).Rows);
        Assert.Equal(SensitivityLevel.Sensitive, this.State.GetSensitivity("MyTable"));
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task RemoveWithConditionalValuePreservesSensitivityAsync(bool setting)
    {
        // Arrange
        this.State.Set("MyTable", this.State.Engine.Eval("Table({id: 1})"));
        this.State.Set("Setting", FormulaValue.New(setting), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        EditTableV2 model = this.CreateModel(
            nameof(RemoveWithConditionalValuePreservesSensitivityAsync),
            "MyTable",
            new RemoveItemOperation.Builder
            {
                Value = ValueExpression.Expression("If(Env.Setting, Table({id: 1}))").ToBuilder()
            }.Build());

        // Act
        await this.ExecuteAsync(new EditTableV2Executor(model, this.State));

        // Assert
        TableValue result = Assert.IsAssignableFrom<TableValue>(this.State.Get("MyTable"));
        Assert.Equal(setting ? 0 : 1, result.Rows.Count());
        Assert.Equal(SensitivityLevel.Sensitive, this.State.GetSensitivity("MyTable"));
    }

    [Fact]
    public void InvalidModelNullItemsVariable()
    {
        // Arrange
        EditTableV2 model = new EditTableV2.Builder
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(InvalidModelNullItemsVariable)),
            ItemsVariable = null,
            ChangeType = new AddItemOperation.Builder
            {
                Value = new ValueExpression.Builder(ValueExpression.Literal(new StringDataValue("test")))
            }.Build()
        }.Build();

        // Act, Assert
        DeclarativeModelException exception = Assert.Throws<DeclarativeModelException>(() => new EditTableV2Executor(model, this.State));
        Assert.Contains("required", exception.Message, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task InvalidModelVariableNotTableAsync()
    {
        // Arrange
        this.State.Set("NotATable", FormulaValue.New("I am a string"));

        EditTableV2 model = this.CreateModel(
            nameof(InvalidModelVariableNotTableAsync),
            "NotATable",
            new AddItemOperation.Builder
            {
                Value = new ValueExpression.Builder(ValueExpression.Literal(new StringDataValue("test")))
            }.Build());

        EditTableV2Executor action = new(model, this.State);

        // Act & Assert
        await Assert.ThrowsAsync<DeclarativeActionException>(async () => await this.ExecuteAsync(action));
    }

    [Fact]
    public async Task InvalidModelAddItemOperationNullValueAsync()
    {
        // Arrange
        EditTableV2 model = new EditTableV2.Builder
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(InvalidModelAddItemOperationNullValueAsync)),
            ItemsVariable = PropertyPath.Create(FormatVariablePath("TestTable")),
            ChangeType = new AddItemOperation.Builder
            {
                Value = null
            }.Build()
        }.Build();

        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        TableValue tableValue = FormulaValue.NewTable(recordType);
        this.State.Set("TestTable", tableValue);

        // Act, Assert
        EditTableV2Executor action = new(model, this.State);
        await Assert.ThrowsAsync<DeclarativeActionException>(async () => await this.ExecuteAsync(action));
    }

    [Fact]
    public async Task InvalidModelRemoveItemOperationNullValueAsync()
    {
        // Arrange
        EditTableV2 model = new EditTableV2.Builder
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(InvalidModelRemoveItemOperationNullValueAsync)),
            ItemsVariable = PropertyPath.Create(FormatVariablePath("TestTable")),
            ChangeType = new RemoveItemOperation.Builder
            {
                Value = null
            }.Build()
        }.Build();

        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        TableValue tableValue = FormulaValue.NewTable(recordType);
        this.State.Set("TestTable", tableValue);

        // Act, Assert
        EditTableV2Executor action = new(model, this.State);
        await Assert.ThrowsAsync<DeclarativeActionException>(async () => await this.ExecuteAsync(action));
    }

    [Fact]
    public async Task RemoveItemOperationNonTableValueAsync()
    {
        // Arrange
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        TableValue tableValue = FormulaValue.NewTable(recordType, record1);
        this.State.Set("TestTable", tableValue);

        // Set a string value instead of a table for removal
        this.State.Set("RemoveItems", FormulaValue.New("NotATable"));

        EditTableV2 model = new EditTableV2.Builder
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(nameof(RemoveItemOperationNonTableValueAsync)),
            ItemsVariable = PropertyPath.Create(FormatVariablePath("TestTable")),
            ChangeType = new RemoveItemOperation.Builder
            {
                Value = new ValueExpression.Builder(ValueExpression.Variable(PropertyPath.TopicVariable("RemoveItems")))
            }.Build()
        }.Build();

        // Act
        EditTableV2Executor action = new(model, this.State);
        await this.ExecuteAsync(action);

        // Assert: When the remove value is not a table, no removal occurs, so the table should be unchanged
        FormulaValue value = this.State.Get("TestTable");
        Assert.IsAssignableFrom<TableValue>(value);
        TableValue resultTable = (TableValue)value;
        Assert.Single(resultTable.Rows);
    }

    [Fact]
    public async Task AddItemOperationWithSingleFieldRecordAsync()
    {
        // Arrange: Create an empty table with single field
        RecordType recordType = RecordType.Empty().Add("Name", FormulaType.String);
        TableValue tableValue = FormulaValue.NewTable(recordType);
        this.State.Set("TestTable", tableValue);

        // Arrange, Act, Assert
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(AddItemOperationWithSingleFieldRecordAsync),
            variableName: "TestTable",
            changeType: this.CreateAddItemOperation(new RecordDataValue.Builder
            {
                Properties =
                {
                    ["Name"] = new StringDataValue("John")
                }
            }.Build()),
            verifyAction: (variableName, resultTable) =>
                Assert.Equal("John", Assert.Single(resultTable.Rows).Value.GetField("Name").ToObject())
            );
    }

    [Fact]
    public async Task AddItemOperationWithScalarValueAsync()
    {
        // Arrange: Create an empty table with single field
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        TableValue tableValue = FormulaValue.NewTable(recordType);
        this.State.Set("TestTable", tableValue);

        // Act & Assert
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(AddItemOperationWithScalarValueAsync),
            variableName: "TestTable",
            changeType: this.CreateAddItemOperation(new StringDataValue("TestValue")),
            verifyAction: (variableName, resultTable) =>
                Assert.Equal("TestValue", Assert.Single(resultTable.Rows).Value.GetField("Value").ToObject())
            );
    }

    [Fact]
    public async Task ConsecutiveAddItemOperationsPreserveTableAsync()
    {
        // Arrange
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue initialRecord = FormulaValue.NewRecordFromFields(
            recordType,
            new NamedValue("Value", FormulaValue.New("Initial")));
        this.State.Set("TestTable", FormulaValue.NewTable(recordType, initialRecord));

        EditTableV2 firstAdd = this.CreateModel(
            nameof(ConsecutiveAddItemOperationsPreserveTableAsync),
            "TestTable",
            this.CreateAddItemOperation(new StringDataValue("First")));
        EditTableV2 secondAdd = this.CreateModel(
            nameof(ConsecutiveAddItemOperationsPreserveTableAsync),
            "TestTable",
            this.CreateAddItemOperation(new StringDataValue("Second")));

        // Act
        await this.ExecuteAsync(new EditTableV2Executor(firstAdd, this.State));
        await this.ExecuteAsync(new EditTableV2Executor(secondAdd, this.State));

        // Assert
        TableValue resultTable = Assert.IsAssignableFrom<TableValue>(this.State.Get("TestTable"));
        string[] values = resultTable.Rows
            .Select(row => Assert.IsType<StringValue>(row.Value.GetField("Value")).Value)
            .ToArray();
        Assert.Equal(["Initial", "First", "Second"], values);
    }

    [Fact]
    public async Task ClearItemsOperationAsync()
    {
        // Arrange: Create a table with some items
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        RecordValue record2 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item2")));
        TableValue tableValue = FormulaValue.NewTable(recordType, record1, record2);
        this.State.Set("TestTable", tableValue);

        // Act & Assert
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(ClearItemsOperationAsync),
            variableName: "TestTable",
            changeType: new ClearItemsOperation.Builder().Build(),
            verifyAction: (_, resultTable) =>
            {
                Assert.Empty(resultTable.Rows);
                Assert.Equal(FormulaType.String, resultTable.Type.GetFieldType("Value"));
            });
    }

    [Fact]
    public async Task ClearThenRestoreThenAddPreservesTableAsync()
    {
        // Arrange
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        RecordValue record2 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item2")));
        this.State.Set("TestTable", FormulaValue.NewTable(recordType, record1, record2));

        EditTableV2 clearAction = this.CreateModel(
            nameof(ClearThenRestoreThenAddPreservesTableAsync),
            "TestTable",
            new ClearItemsOperation.Builder().Build());
        EditTableV2 addAction = this.CreateModel(
            nameof(ClearThenRestoreThenAddPreservesTableAsync),
            "TestTable",
            this.CreateAddItemOperation(new StringDataValue("Item3")));

        // Act
        await this.ExecuteAsync(new EditTableV2Executor(clearAction, this.State));
        this.State.Set("TestTable", new PortableValue(this.State.Get("TestTable").AsPortable()).ToFormula());
        await this.ExecuteAsync(new EditTableV2Executor(addAction, this.State));

        // Assert
        TableValue resultTable = Assert.IsAssignableFrom<TableValue>(this.State.Get("TestTable"));
        Assert.Equal("Item3", Assert.Single(resultTable.Rows).Value.GetField("Value").ToObject());
    }

    [Fact]
    public async Task RemoveItemOperationAsync()
    {
        // Arrange: Create a table with some items
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        RecordValue record2 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item2")));
        TableValue tableValue = FormulaValue.NewTable(recordType, record1, record2);
        this.State.Set("TestTable", tableValue);

        // Act & Assert
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(RemoveItemOperationAsync),
            variableName: "TestTable",
            changeType: this.CreateRemoveItemOperation("Item1"),
            verifyAction: (_, resultTable) =>
                Assert.Equal("Item2", Assert.Single(resultTable.Rows).Value.GetField("Value").ToObject()));
    }

    [Fact]
    public async Task RemoveAllThenRestoreThenAddPreservesTableAsync()
    {
        // Arrange
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        RecordValue record2 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item2")));
        this.State.Set("TestTable", FormulaValue.NewTable(recordType, record1, record2));

        EditTableV2 removeAction = this.CreateModel(
            nameof(RemoveAllThenRestoreThenAddPreservesTableAsync),
            "TestTable",
            this.CreateRemoveItemOperation("Item1", "Item2"));
        EditTableV2 addAction = this.CreateModel(
            nameof(RemoveAllThenRestoreThenAddPreservesTableAsync),
            "TestTable",
            this.CreateAddItemOperation(new StringDataValue("Item3")));

        // Act
        await this.ExecuteAsync(new EditTableV2Executor(removeAction, this.State));
        this.State.Set("TestTable", new PortableValue(this.State.Get("TestTable").AsPortable()).ToFormula());
        await this.ExecuteAsync(new EditTableV2Executor(addAction, this.State));

        // Assert
        TableValue resultTable = Assert.IsAssignableFrom<TableValue>(this.State.Get("TestTable"));
        Assert.Equal("Item3", Assert.Single(resultTable.Rows).Value.GetField("Value").ToObject());
    }

    [Fact]
    public async Task TakeLastItemOperationWithItemsAsync()
    {
        // Arrange: Create a table with some items
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        RecordValue record2 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item2")));
        RecordValue record3 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item3")));
        TableValue tableValue = FormulaValue.NewTable(recordType, record1, record2, record3);
        this.State.Set("TestTable", tableValue);

        // Act
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(TakeLastItemOperationWithItemsAsync),
            variableName: "TestTable",
            changeType: new TakeLastItemOperation.Builder
            {
                ResultVariable = PropertyPath.Create(FormatVariablePath("TakenItem"))
            }.Build(),
            verifyAction: (_, resultTable) =>
            {
                string[] values = resultTable.Rows
                    .Select(row => Assert.IsType<StringValue>(row.Value.GetField("Value")).Value)
                    .ToArray();
                Assert.Equal(["Item1", "Item2"], values);
            });

        // Assert
        RecordValue resultRecord = Assert.IsAssignableFrom<RecordValue>(this.State.Get("TakenItem"));
        Assert.Equal("Item3", resultRecord.GetField("Value").ToObject());
    }

    [Fact]
    public async Task TakeLastItemOperationEmptyTableAsync()
    {
        // Arrange: Create an empty table
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        TableValue tableValue = FormulaValue.NewTable(recordType);
        this.State.Set("TestTable", tableValue);
        this.State.Set("TakenItem", FormulaValue.NewRecordFromFields(new NamedValue("Value", FormulaValue.New("stale"))));

        // Act
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(TakeLastItemOperationEmptyTableAsync),
            variableName: "TestTable",
            changeType: new TakeLastItemOperation.Builder
            {
                ResultVariable = PropertyPath.Create(FormatVariablePath("TakenItem"))
            }.Build());

        // Assert
        Assert.IsType<BlankValue>(this.State.Get("TakenItem"));
    }

    [Fact]
    public async Task TakeFirstItemOperationWithItemsAsync()
    {
        // Arrange: Create a table with some items
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        RecordValue record2 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item2")));
        RecordValue record3 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item3")));
        TableValue tableValue = FormulaValue.NewTable(recordType, record1, record2, record3);
        this.State.Set("TestTable", tableValue);

        // Act
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(TakeFirstItemOperationWithItemsAsync),
            variableName: "TestTable",
            changeType: new TakeFirstItemOperation.Builder
            {
                ResultVariable = PropertyPath.Create(FormatVariablePath("TakenItem"))
            }.Build(),
            verifyAction: (_, resultTable) =>
            {
                string[] values = resultTable.Rows
                    .Select(row => Assert.IsType<StringValue>(row.Value.GetField("Value")).Value)
                    .ToArray();
                Assert.Equal(["Item2", "Item3"], values);
            });

        // Assert
        RecordValue resultRecord = Assert.IsAssignableFrom<RecordValue>(this.State.Get("TakenItem"));
        Assert.Equal("Item1", resultRecord.GetField("Value").ToObject());
    }

    [Fact]
    public async Task TakeFirstItemOperationWithoutResultPreservesTableAsync()
    {
        // Arrange
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        RecordValue record2 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item2")));
        this.State.Set("TestTable", FormulaValue.NewTable(recordType, record1, record2));

        // Act & Assert
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(TakeFirstItemOperationWithoutResultPreservesTableAsync),
            variableName: "TestTable",
            changeType: new TakeFirstItemOperation.Builder().Build(),
            verifyAction: (_, resultTable) =>
                Assert.Equal("Item2", Assert.Single(resultTable.Rows).Value.GetField("Value").ToObject()));
    }

    [Fact]
    public async Task TakeLastThenAddPreservesTableAsync()
    {
        // Arrange
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        RecordValue record1 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item1")));
        RecordValue record2 = FormulaValue.NewRecordFromFields(recordType, new NamedValue("Value", FormulaValue.New("Item2")));
        this.State.Set("TestTable", FormulaValue.NewTable(recordType, record1, record2));

        EditTableV2 takeAction = this.CreateModel(
            nameof(TakeLastThenAddPreservesTableAsync),
            "TestTable",
            new TakeLastItemOperation.Builder
            {
                ResultVariable = PropertyPath.Create(FormatVariablePath("TakenItem"))
            }.Build());
        EditTableV2 addAction = this.CreateModel(
            nameof(TakeLastThenAddPreservesTableAsync),
            "TestTable",
            this.CreateAddItemOperation(new StringDataValue("Item3")));

        // Act
        await this.ExecuteAsync(new EditTableV2Executor(takeAction, this.State));
        await this.ExecuteAsync(new EditTableV2Executor(addAction, this.State));

        // Assert
        TableValue resultTable = Assert.IsAssignableFrom<TableValue>(this.State.Get("TestTable"));
        string[] values = resultTable.Rows
            .Select(row => Assert.IsType<StringValue>(row.Value.GetField("Value")).Value)
            .ToArray();
        Assert.Equal(["Item1", "Item3"], values);
        Assert.Equal("Item2", Assert.IsAssignableFrom<RecordValue>(this.State.Get("TakenItem")).GetField("Value").ToObject());
    }

    [Fact]
    public async Task TakeFirstItemOperationEmptyTableAsync()
    {
        // Arrange: Create an empty table
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        TableValue tableValue = FormulaValue.NewTable(recordType);
        this.State.Set("TestTable", tableValue);
        this.State.Set("TakenItem", FormulaValue.NewRecordFromFields(new NamedValue("Value", FormulaValue.New("stale"))));

        // Act
        await this.ExecuteTestAsync<TableValue>(
            displayName: nameof(TakeFirstItemOperationEmptyTableAsync),
            variableName: "TestTable",
            changeType: new TakeFirstItemOperation.Builder
            {
                ResultVariable = PropertyPath.Create(FormatVariablePath("TakenItem"))
            }.Build());

        // Assert
        Assert.IsType<BlankValue>(this.State.Get("TakenItem"));
    }

    private async Task ExecuteTestAsync<TValue>(
        string displayName,
        string variableName,
        EditTableOperation changeType,
        Action<string, TValue>? verifyAction = null) where TValue : FormulaValue
    {
        // Arrange
        EditTableV2 model = this.CreateModel(displayName, variableName, changeType);

        EditTableV2Executor action = new(model, this.State);

        // Act
        await this.ExecuteAsync(action);

        // Assert
        VerifyModel(model, action);
        FormulaValue value = this.State.Get(variableName);
        TValue typedValue = Assert.IsAssignableFrom<TValue>(value);
        verifyAction?.Invoke(variableName, typedValue);
    }

    private EditTableV2 CreateModel(string displayName, string variableName, EditTableOperation changeType)
    {
        EditTableV2.Builder actionBuilder = new()
        {
            Id = this.CreateActionId(),
            DisplayName = this.FormatDisplayName(displayName),
            ItemsVariable = PropertyPath.Create(FormatVariablePath(variableName)),
            ChangeType = changeType
        };

        return AssignParent<EditTableV2>(actionBuilder);
    }

    private AddItemOperation CreateAddItemOperation(DataValue value)
    {
        return new AddItemOperation.Builder
        {
            Value = new ValueExpression.Builder(ValueExpression.Literal(value))
        }.Build();
    }

    private RemoveItemOperation CreateRemoveItemOperation(params string[] itemValues)
    {
        // Create a table with the item to remove
        RecordType recordType = RecordType.Empty().Add("Value", FormulaType.String);
        TableValue tableToRemove =
            FormulaValue.NewTable(
                recordType,
                itemValues.Select(
                    itemValue =>
                        FormulaValue.NewRecordFromFields(
                            recordType,
                            new NamedValue("Value", FormulaValue.New(itemValue)))));

        // Store in state for expression evaluation
        this.State.Set("RemoveItems", tableToRemove);
        this.State.Bind();

        return new RemoveItemOperation.Builder
        {
            Value = new ValueExpression.Builder(ValueExpression.Variable(PropertyPath.TopicVariable("RemoveItems")))
        }.Build();
    }
}
