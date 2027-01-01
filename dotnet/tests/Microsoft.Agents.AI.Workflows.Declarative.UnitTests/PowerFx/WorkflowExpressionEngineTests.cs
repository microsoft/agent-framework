// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Immutable;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using Microsoft.Agents.AI.Workflows.Declarative.Extensions;
using Microsoft.Agents.AI.Workflows.Declarative.PowerFx;
using Microsoft.Agents.ObjectModel;
using Microsoft.Agents.ObjectModel.Abstractions;
using Microsoft.Agents.ObjectModel.Exceptions;
using Microsoft.PowerFx.Types;

namespace Microsoft.Agents.AI.Workflows.Declarative.UnitTests.PowerFx;

public class WorkflowExpressionEngineTests : RecalcEngineTest
{
    private static class Variables
    {
        public const string GlobalValue = nameof(GlobalValue);
        public const string BoolValue = nameof(BoolValue);
        public const string StringValue = nameof(StringValue);
        public const string IntValue = nameof(IntValue);
        public const string NumberValue = nameof(NumberValue);
        public const string EnumValue = nameof(EnumValue);
        public const string ObjectValue = nameof(ObjectValue);
        public const string ArrayValue = nameof(ArrayValue);
        public const string BlankValue = nameof(BlankValue);
    }

    public static readonly RecordValue ObjectData = FormulaValue.NewRecordFromFields(new NamedValue(nameof(EnvironmentVariableReference.SchemaName), FormulaValue.New("test")));
    public static readonly TableValue TableData = FormulaValue.NewSingleColumnTable(FormulaValue.New("a"), FormulaValue.New("b"));

    public WorkflowExpressionEngineTests(ITestOutputHelper output)
        : base(output)
    {
        this.State.Set(Variables.GlobalValue, FormulaValue.New(255), VariableScopeNames.Global);
        this.State.Set(Variables.BoolValue, FormulaValue.New(true));
        this.State.Set(Variables.StringValue, FormulaValue.New("Hello World"));
        this.State.Set(Variables.IntValue, FormulaValue.New(long.MaxValue));
        this.State.Set(Variables.NumberValue, FormulaValue.New(33.3));
        this.State.Set(Variables.EnumValue, FormulaValue.New(nameof(VariablesToClear.ConversationScopedVariables)));
        this.State.Set(Variables.ObjectValue, ObjectData);
        this.State.Set(Variables.ArrayValue, TableData);
        this.State.Set(Variables.BlankValue, FormulaValue.NewBlank());
        this.State.Bind();
    }

    /// <summary>Rendering multiple lines keeps their order and the sensitivity of an interpolated value.</summary>
    [Fact]
    public void TemplateFormatPreservesLineOrderAndSensitivity()
    {
        // Arrange
        this.State.Set("OrderCode", FormulaValue.New("R-17"), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Bind();
        TemplateLine[] template =
        [
            new([TemplateSegment.FromText("Order "), new ExpressionSegment(ValueExpression.Expression("Env.OrderCode"))]),
            TemplateLine.Parse(" is ready."),
        ];

        // Act
        var result = this.State.Evaluator.Format(template);

        // Assert
        Assert.Equal("Order R-17 is ready.", result.Value);
        Assert.Equal(SensitivityLevel.Sensitive, result.Sensitivity);
    }

    /// <summary>An omitted line or text value renders no text and adds no sensitivity.</summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void TemplateFormatTreatsMissingTextAsEmpty(bool omitLine)
    {
        // Arrange
        TemplateLine? line = omitLine ? null : new([new TextSegment.Builder { Value = null }.Build()]);

        // Act
        var result = this.State.Evaluator.Format(line);

        // Assert
        Assert.Empty(result.Value);
        Assert.Equal(SensitivityLevel.None, result.Sensitivity);
    }

    /// <summary>A malformed expression segment is diagnosed instead of being silently dropped.</summary>
    [Fact]
    public void TemplateFormatReportsExpressionSegmentWithoutExpression()
    {
        // Arrange
        TemplateLine line = new([new ExpressionSegment()]);

        // Act
        var exception = Assert.Throws<DeclarativeModelException>(() => this.State.Evaluator.Format(line));

        // Assert
        Assert.Contains(nameof(ExpressionSegment), exception.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("Value(Env.Setting)", VariableScopeNames.Environment)]
    [InlineData("Error(Env.Setting)", VariableScopeNames.Environment)]
    [InlineData("Error({Kind: ErrorKind.Custom, Message: Local.Setting})", VariableScopeNames.Local)]
    public void ExpressionErrorReturnsLabelledBlankForSensitiveInput(string expression, string scope)
    {
        // Arrange
        const string Value = "sample-setting";
        this.State.Set("Setting", FormulaValue.New(Value), scope, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act
        EvaluationResult<DataValue> result = this.State.Evaluator.GetValue(ValueExpression.Expression(expression));

        // Assert
        Assert.Equal(DataValue.Blank(), result.Value);
        Assert.Equal(SensitivityLevel.Sensitive, result.Sensitivity);
    }

    [Theory]
    [InlineData("Value(Local.Setting)")]
    [InlineData("Error(Local.Setting)")]
    public void ExpressionErrorPreservesNonSensitiveInput(string expression)
    {
        // Arrange
        const string Value = "sample-setting";
        this.State.Set("Setting", FormulaValue.New(Value), VariableScopeNames.Local);
        this.State.Bind();

        // Act
        DeclarativeActionException exception = Assert.Throws<DeclarativeActionException>(
            () => this.State.Evaluator.GetValue(ValueExpression.Expression(expression)));

        // Assert
        Assert.Contains(Value, exception.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("")]
    [InlineData(" ")]
    [InlineData("\t\r\n")]
    public void EmptyExpressionReturnsBlankWithoutSensitivity(string expressionText)
    {
        // Arrange
        ValueExpression expression = ValueExpression.Expression(expressionText);

        // Act
        EvaluationResult<DataValue> result = this.State.Evaluator.GetValue(expression);

        // Assert
        Assert.Equal(DataValue.Blank(), result.Value);
        Assert.Equal(SensitivityLevel.None, result.Sensitivity);
    }

    #region Expression Length Tests

    [Fact]
    public void ValueExpressionGetValueForExpressionOverMaximumLengthThrows()
    {
        // Arrange
        const string Expression = "1 + 1 + 1 + 1 + 1 + 1";
        WorkflowFormulaState state = new(RecalcEngineFactory.Create(maximumExpressionLength: Expression.Length - 1));

        // Act & Assert
        Assert.Throws<DeclarativeActionException>(() => state.Evaluator.GetValue(ValueExpression.Expression(Expression)));
    }

    [Fact]
    public void TemplateFormatForExpressionOverMaximumLengthThrows()
    {
        // Arrange
        const string Expression = "1 + 1 + 1 + 1 + 1 + 1";
        WorkflowFormulaState state = new(RecalcEngineFactory.Create(maximumExpressionLength: Expression.Length - 1));

        // Act & Assert
        Assert.Throws<DeclarativeActionException>(() => state.Evaluator.Format(TemplateLine.Parse($"{{{Expression}}}")));
    }

    [Fact]
    public void ValueExpressionGetValueForExpressionAtMaximumLengthEvaluates()
    {
        // Arrange
        const string Expression = "1 + 1 + 1 + 1 + 1 + 1";
        WorkflowFormulaState state = new(RecalcEngineFactory.Create(maximumExpressionLength: Expression.Length));

        // Act
        EvaluationResult<DataValue> result = state.Evaluator.GetValue(ValueExpression.Expression(Expression));

        // Assert
        Assert.Equal(NumberDataValue.Create(6), result.Value);
    }

    [Fact]
    public void ValueExpressionGetValueForExpressionOverMaximumDepthThrows()
    {
        // Arrange
        string expression = string.Join("+", Enumerable.Repeat("1", 501));
        WorkflowFormulaState state = new(RecalcEngineFactory.Create(maximumExpressionLength: 10000));

        // Act & Assert
        Assert.Throws<DeclarativeActionException>(() => state.Evaluator.GetValue(ValueExpression.Expression(expression)));
    }

    [Fact]
    public void ValueExpressionGetValueForExpressionAtMaximumDepthEvaluates()
    {
        // Arrange
        string expression = string.Join("+", Enumerable.Repeat("1", 500));
        WorkflowFormulaState state = new(RecalcEngineFactory.Create(maximumExpressionLength: 10000));

        // Act
        EvaluationResult<DataValue> result = state.Evaluator.GetValue(ValueExpression.Expression(expression));

        // Assert
        Assert.Equal(NumberDataValue.Create(500), result.Value);
    }

    [Fact]
    public void ValidateForVariableReferenceOverMaximumLengthThrows()
    {
        // Arrange
        ValueExpression expression = ValueExpression.Variable(PropertyPath.TopicVariable(Variables.StringValue));
        WorkflowFormulaState state = new(RecalcEngineFactory.Create(maximumExpressionLength: Variables.StringValue.Length));

        // Act & Assert
        Assert.Throws<DeclarativeActionException>(() => state.Evaluator.Validate(expression));
    }

    [Fact]
    public void ValueExpressionGetValueForNestedGroupsOverParserLimitThrows()
    {
        // Arrange
        string expression = $"{new string('(', 60)}1{new string(')', 60)}";

        // Act & Assert
        Assert.Throws<InvalidOperationException>(() => this.State.Evaluator.GetValue(ValueExpression.Expression(expression)));
    }

    [Fact]
    public void ValueExpressionGetValueForWideExpressionEvaluates()
    {
        // Arrange
        string expression = $"Max({string.Join(",", Enumerable.Repeat("1", 1000))})";
        WorkflowFormulaState state = new(RecalcEngineFactory.Create(maximumExpressionLength: 10000));

        // Act
        EvaluationResult<DataValue> result = state.Evaluator.GetValue(ValueExpression.Expression(expression));

        // Assert
        Assert.Equal(NumberDataValue.Create(1), result.Value);
    }

    #endregion

    #region BoolExpression Tests

    [Fact]
    public void BoolExpressionGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<ArgumentNullException>((BoolExpression)null!);

    [Fact]
    public void BoolExpressionGetValueForInvalid() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<InvalidExpressionOutputTypeException>(BoolExpression.Variable(PropertyPath.TopicVariable(Variables.StringValue)));

    [Fact]
    public void BoolExpressionGetValueForLiteral() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            BoolExpression.Literal(true),
            expectedValue: true);

    [Fact]
    public void BoolExpressionGetValueForBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            BoolExpression.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: false);

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void BoolExpressionGetValueForConditionalBlankPreservesSensitivity(bool value)
    {
        // Arrange
        this.State.Set("Setting", FormulaValue.New(value), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act & Assert
        this.EvaluateExpression(
            BoolExpression.Expression("If(Env.Setting, false)"),
            expectedValue: false,
            expectedSensitivity: SensitivityLevel.Sensitive);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void ValueExpressionGetValueForConditionalErrorPreservesSensitivity(bool value)
    {
        // Arrange
        this.State.Set("Setting", FormulaValue.New(value), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act
        EvaluationResult<DataValue> result =
            this.State.Evaluator.GetValue(ValueExpression.Expression("If(Env.Setting, 1 / 0, 1)"));

        // Assert
        Assert.Equal(SensitivityLevel.Sensitive, result.Sensitivity);
        Assert.Equal(value ? DataValue.Blank() : NumberDataValue.Create(1), result.Value);
    }

    [Theory]
    [InlineData(VariableScopeNames.Environment, "Env")]
    [InlineData(VariableScopeNames.Local, "Local")]
    public void StringExpressionGetValueForConversionErrorPreservesSensitivity(string scope, string alias)
    {
        // Arrange
        this.State.Set("Setting", FormulaValue.New("not-a-number"), scope, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act & Assert
        this.EvaluateExpression(
            StringExpression.Expression($"Text(Value({alias}.Setting))"),
            expectedValue: string.Empty,
            expectedSensitivity: SensitivityLevel.Sensitive);
    }

    [Fact]
    public void ValueExpressionGetValueForNonSensitiveErrorStillThrows()
    {
        // Arrange
        ValueExpression expression = ValueExpression.Expression("1 / 0");

        // Act & Assert
        Assert.Throws<DeclarativeActionException>(() => this.State.Evaluator.GetValue(expression));
    }

    [Theory]
    [InlineData("{ Item: Value(Env.Setting) }")]
    [InlineData("[Value(Env.Setting)]")]
    [InlineData("Table({ Item: Value(Env.Setting) })")]
    [InlineData("{ Nested: Table({ Item: Value(Env.Setting) }) }")]
    public void ValueExpressionGetValueForNestedErrorPreservesSensitivity(string expression)
    {
        // Arrange
        this.State.Set("Setting", FormulaValue.New("not-a-number"), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act & Assert
        this.EvaluateExpression(
            ValueExpression.Expression(expression),
            expectedValue: DataValue.Blank(),
            expectedSensitivity: SensitivityLevel.Sensitive);
    }

    [Theory]
    [InlineData("Value(Env.Setting)", VariableScopeNames.Environment)]
    [InlineData("Error(Env.Setting)", VariableScopeNames.Environment)]
    [InlineData("Error({Kind: ErrorKind.Custom, Message: Local.Setting})", VariableScopeNames.Local)]
    public void ExpressionErrorDiagnosticUsesReferenceName(string expression, string scope)
    {
        // Arrange
        this.State.Set("Setting", FormulaValue.New("not-a-number"), scope, SensitivityLevel.Sensitive);
        this.State.Bind();
        using StringWriter output = new();
        using TextWriterTraceListener listener = new(output);
        Trace.Listeners.Add(listener);

        try
        {
            // Act
            this.State.Evaluator.GetValue(ValueExpression.Expression(expression));
            listener.Flush();

            // Assert
            Assert.Contains($"{scope}.Setting", output.ToString());
            Assert.DoesNotContain("not-a-number", output.ToString());
        }
        finally
        {
            Trace.Listeners.Remove(listener);
        }
    }

    [Fact]
    public void BoolExpressionGetValueForVariable()
    {
        // Arrange, Act & Assert
        this.EvaluateExpression(
            BoolExpression.Variable(PropertyPath.TopicVariable(Variables.BoolValue)),
            expectedValue: true);
    }

    [Fact]
    public void BoolExpressionGetValueForFormula() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            BoolExpression.Expression("true || false"),
            expectedValue: true);

    #endregion

    #region StringExpression Tests

    [Fact]
    public void StringExpressionGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<ArgumentNullException>((StringExpression)null!);

    [Fact]
    public void StringExpressionGetValueForInvalid() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<InvalidExpressionOutputTypeException>(StringExpression.Variable(PropertyPath.TopicVariable(Variables.BoolValue)));

    [Fact]
    public void StringExpressionGetValueForStringExpressionBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            StringExpression.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: string.Empty);

    [Fact]
    public void StringExpressionGetValueForLiteral() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            StringExpression.Literal("test"),
            expectedValue: "test");

    [Fact]
    public void StringExpressionGetValueForVariable()
    {
        // Arrange, Act & Assert
        this.EvaluateExpression(
            StringExpression.Variable(PropertyPath.TopicVariable(Variables.StringValue)),
            expectedValue: "Hello World");
    }

    [Fact]
    public void StringExpressionGetValueForEnvironmentVariableIsSensitive()
    {
        // Arrange
        this.State.Set("SOME_SECRET", FormulaValue.New("secret-value"), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act & Assert
        this.EvaluateExpression(
            StringExpression.Variable(PropertyPath.Create("Env.SOME_SECRET")),
            expectedValue: "secret-value",
            expectedSensitivity: SensitivityLevel.Sensitive);
    }

    [Fact]
    public void StringExpressionGetValueForQuotedEnvironmentVariableIsSensitive()
    {
        // Arrange
        this.State.Set("API-KEY", FormulaValue.New("secret-value"), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act & Assert
        this.EvaluateExpression(
            StringExpression.Expression("Env.'API-KEY'"),
            expectedValue: "secret-value",
            expectedSensitivity: SensitivityLevel.Sensitive);
    }

    [Fact]
    public void ValueExpressionGetValueForEnvironmentScopeIsSensitive()
    {
        // Arrange
        this.State.Set("SOME_SECRET", FormulaValue.New("secret-value"), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Set("PUBLIC_VALUE", FormulaValue.New("public-value"), VariableScopeNames.Environment);
        this.State.Bind();

        // Act
        EvaluationResult<DataValue> result = this.State.Evaluator.GetValue(ValueExpression.Expression("Env"));

        // Assert
        Assert.Equal(SensitivityLevel.Sensitive, result.Sensitivity);
        Assert.NotNull(result.Value.ToObject());
    }

    [Fact]
    public void StringExpressionGetValueForComputedDottedAccessIsSensitive()
    {
        // Arrange
        TableValue secretTable = FormulaValue.NewTable(
            RecordType.Empty().Add("Value", FormulaType.String),
            new RecordValue[] { FormulaValue.NewRecordFromFields(new NamedValue("Value", FormulaValue.New("secret-value"))) });
        this.State.Set("SecretTable", secretTable, VariableScopeNames.Local, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act & Assert
        this.EvaluateExpression(
            StringExpression.Expression("First(Local.SecretTable).Value"),
            expectedValue: "secret-value",
            expectedSensitivity: SensitivityLevel.Sensitive);
    }

    [Fact]
    public void StringExpressionGetValueForEnvironmentVariableTextLiteralIsNotSensitive()
    {
        // Arrange
        this.State.Set("SOME_SECRET", FormulaValue.New("secret-value"), VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act & Assert
        this.EvaluateExpression(
            StringExpression.Expression(@"Concatenate(""Env.SOME_SECRET"", "" literal"")"),
            expectedValue: "Env.SOME_SECRET literal");
    }

    [Fact]
    public void StringExpressionGetValueForFormula() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            StringExpression.Expression(@"""A"" & ""B"""),
            expectedValue: "AB");

    [Fact]
    public void StringExpressionGetValueForRecord()
    {
        // Arrange
        RecordValue state = FormulaValue.NewRecordFromFields([new NamedValue("test", FormulaValue.New("value"))]);
        this.State.Set("TestRecord", state, VariableScopeNames.Global);
        this.State.Bind();

        // Arrange, Act & Assert
        this.EvaluateExpression(
            StringExpression.Variable(PropertyPath.Create("Global.TestRecord")),
            expectedValue:
                """
                {
                  "test": "value"
                }
                """.Replace("\n", Environment.NewLine));
    }

    #endregion

    #region IntExpression Tests

    [Theory]
    [InlineData("9223372036854775808")]
    [InlineData("-9223372036854775809")]
    public void IntExpressionGetValueForOutOfRangePreservesSensitivity(string value)
    {
        // Arrange
        this.State.Set("Setting", FormulaValue.New(decimal.Parse(value, CultureInfo.InvariantCulture)),
            VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        this.State.Bind();

        // Act
        EvaluationResult<long> result = this.State.Evaluator.GetValue(IntExpression.Expression("Env.Setting"));

        // Assert
        Assert.Equal(0, result.Value);
        Assert.Equal(SensitivityLevel.Sensitive, result.Sensitivity);
    }

    [Theory]
    [InlineData("9223372036854775808")]
    [InlineData("-9223372036854775809")]
    public void IntExpressionGetValueForNonSensitiveOutOfRangeStillThrows(string value)
    {
        // Arrange
        IntExpression expression = IntExpression.Expression(value);

        // Act & Assert
        Assert.Throws<OverflowException>(() => this.State.Evaluator.GetValue(expression));
    }

    [Fact]
    public void IntExpressionGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<ArgumentNullException>((IntExpression)null!);

    [Fact]
    public void IntExpressionGetValueForInvalid() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<InvalidExpressionOutputTypeException>(IntExpression.Variable(PropertyPath.TopicVariable(Variables.StringValue)));

    [Fact]
    public void IntExpressionGetValueForIntExpressionBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            IntExpression.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: 0);

    [Fact]
    public void IntExpressionGetValueForLiteral() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            IntExpression.Literal(7),
            expectedValue: 7);

    [Fact]
    public void IntExpressionGetValueForVariable()
    {
        // Arrange, Act & Assert
        this.EvaluateExpression(
            IntExpression.Variable(PropertyPath.TopicVariable(Variables.IntValue)),
            expectedValue: long.MaxValue);
    }

    [Fact]
    public void IntExpressionGetValueForFormula() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            IntExpression.Expression("1 + 6"),
            expectedValue: 7);

    #endregion

    #region NumberExpression Tests

    [Fact]
    public void NumberExpressionGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<ArgumentNullException>((NumberExpression)null!);

    [Fact]
    public void NumberExpressionGetValueForInvalid() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<InvalidExpressionOutputTypeException>(NumberExpression.Variable(PropertyPath.TopicVariable(Variables.StringValue)));

    [Fact]
    public void NumberExpressionGetValueForBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            NumberExpression.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: 0);

    [Fact]
    public void NumberExpressionGetValueForLiteral() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            NumberExpression.Literal(3.14),
            expectedValue: 3.14);

    [Fact]
    public void NumberExpressionGetValueForVariable() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            NumberExpression.Variable(PropertyPath.TopicVariable(Variables.NumberValue)),
            expectedValue: 33.3);

    [Fact]
    public void NumberExpressionGetValueForFormula() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            NumberExpression.Expression("31.1 + 2.2"),
            expectedValue: 33.3);

    [Theory]
    [InlineData("de-DE")]
    [InlineData("fr-FR")]
    public void NumberExpressionGetValueFormulaUsesInvariantCulture(string cultureName)
    {
        CultureInfo originalCulture = CultureInfo.CurrentCulture;
        try
        {
            CultureInfo.CurrentCulture = new CultureInfo(cultureName);
            this.EvaluateExpression(
                NumberExpression.Expression("Max(1, 2)"),
                expectedValue: 2);
            this.EvaluateExpression(
                NumberExpression.Expression("31.1 + 2.2"),
                expectedValue: 33.3);
        }
        finally
        {
            CultureInfo.CurrentCulture = originalCulture;
        }
    }

    #endregion

    #region DataValueExpression Tests

    [Fact]
    public void DataValueExpressionGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<ArgumentNullException>((ValueExpression)null!);

    [Fact]
    public void DataValueExpressionGetValueForDataValueExpressionBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ValueExpression.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: DataValue.Blank());

    [Fact]
    public void DataValueExpressionGetValueForLiteral() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ValueExpression.Literal(DataValue.Create("test")),
            expectedValue: DataValue.Create("test"));

    [Fact]
    public void DataValueExpressionGetValueForVariable()
    {
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ValueExpression.Variable(PropertyPath.TopicVariable(Variables.StringValue)),
            expectedValue: DataValue.Create("Hello World"));
    }

    [Fact]
    public void DataValueExpressionGetValueForFormula() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ValueExpression.Expression(@"""A"" & ""B"""),
            expectedValue: DataValue.Create("AB"));

    #endregion

    #region EnumExpression Tests

    [Fact]
    public void EnumExpressionGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<VariablesToClearWrapper, ArgumentNullException>((EnumExpression<VariablesToClearWrapper>)null!);

    [Fact]
    public void EnumExpressionGetValueForInvalid() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<VariablesToClearWrapper, InvalidExpressionOutputTypeException>(EnumExpression<VariablesToClearWrapper>.Variable(PropertyPath.TopicVariable(Variables.BoolValue)));

    [Fact]
    public void EnumExpressionGetValueForLiteral() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            EnumExpression<VariablesToClearWrapper>.Literal(VariablesToClearWrapper.Get(VariablesToClear.ConversationScopedVariables)),
            expectedValue: VariablesToClear.ConversationScopedVariables);

    [Fact]
    public void EnumExpressionGetValueForBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            EnumExpression<VariablesToClearWrapper>.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: VariablesToClear.ConversationScopedVariables);

    [Fact]
    public void EnumExpressionGetValueForVariable()
    {
        // Arrange, Act & Assert
        this.EvaluateExpression(
            EnumExpression<VariablesToClearWrapper>.Variable(PropertyPath.TopicVariable(Variables.EnumValue)),
            expectedValue: VariablesToClear.ConversationScopedVariables);
    }

    [Fact]
    public void EnumExpressionGetValueForFormula() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            EnumExpression<VariablesToClearWrapper>.Expression(@"""ConversationScoped"" & ""Variables"""),
            expectedValue: VariablesToClear.ConversationScopedVariables);

    /// <summary>
    /// Verifies that a numeric enum value supplied by workflow state resolves to the corresponding option.
    /// </summary>
    [Fact]
    public void EnumExpressionGetValueForNumericVariable()
    {
        // Arrange
        const VariablesToClear Expected = VariablesToClear.ConversationScopedVariables;
        this.State.Set(Variables.EnumValue, FormulaValue.New((double)Expected));
        this.State.Bind();
        var expression = EnumExpression<VariablesToClearWrapper>.Variable(PropertyPath.TopicVariable(Variables.EnumValue));

        // Act & Assert
        this.EvaluateExpression(expression, VariablesToClearWrapper.Get(Expected));
    }

    #endregion

    #region ObjectExpression Tests

    [Fact]
    public void ObjectExpressionGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<RecordDataValue, ArgumentNullException>((ObjectExpression<RecordDataValue>)null!);

    [Fact]
    public void ObjectExpressionGetValueForInvalid() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<RecordDataValue, InvalidExpressionOutputTypeException>(ObjectExpression<RecordDataValue>.Variable(PropertyPath.TopicVariable(Variables.BoolValue)));

    [Fact]
    public void ObjectExpressionGetValueForLiteral()
    {
        // Arrange, Act & Assert
        RecordDataValue.Builder recordBuilder = new();
        recordBuilder.Properties.Add(nameof(EnvironmentVariableReference.SchemaName), new StringDataValue("test"));
        RecordDataValue objectRecord = recordBuilder.Build();
        _ = new EnvironmentVariableReference.Builder() { SchemaName = "test" }.Build();
        this.EvaluateExpression(
            ObjectExpression<RecordDataValue>.Literal(objectRecord),
            expectedValue: objectRecord);
    }

    [Fact]
    public void ObjectExpressionGetValueForBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ObjectExpression<RecordDataValue>.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: null);

    [Fact]
    public void ObjectExpressionGetValueForVariable()
    {
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ObjectExpression<RecordDataValue>.Variable(PropertyPath.TopicVariable(Variables.ObjectValue)),
            expectedValue: ObjectData.ToRecord());
    }

    #endregion

    #region ArrayExpression Tests

    [Fact]
    public void ArrayExpressionGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<string, ArgumentNullException>((ArrayExpression<string>)null!);

    [Fact]
    public void ArrayExpressionGetValueForInvalid() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<string, InvalidExpressionOutputTypeException>(ArrayExpression<string>.Variable(PropertyPath.TopicVariable(Variables.BoolValue)));

    [Fact]
    public void ArrayExpressionGetValueForLiteral()
    {
        // Arrange, Act & Assert
        string[] input = ["a", "b"];
        this.EvaluateExpression(
            ArrayExpression<string>.Literal(input.ToImmutableArray()),
            expectedValue: input);
    }

    [Fact]
    public void ArrayExpressionGetValueForBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ArrayExpression<string>.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: []);

    [Fact]
    public void ArrayExpressionGetValueForVariable()
    {
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ArrayExpression<string>.Variable(PropertyPath.TopicVariable(Variables.ArrayValue)),
            expectedValue: ["a", "b"]);
    }

    [Fact]
    public void ArrayExpressionGetValueForFormula() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ArrayExpression<string>.Expression(@"[""a"", ""b""]"),
            expectedValue: ["a", "b"]);

    #endregion

    #region ArrayExpressionOnly Tests

    [Fact]
    public void ArrayExpressionOnlyGetValueForNull() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<string, ArgumentNullException>((ArrayExpressionOnly<string>)null!);

    [Fact]
    public void ArrayExpressionOnlyGetValueForInvalid() =>
        // Arrange, Act & Assert
        this.EvaluateInvalidExpression<string, InvalidExpressionOutputTypeException>(ArrayExpressionOnly<string>.Variable(PropertyPath.TopicVariable(Variables.BoolValue)));

    [Fact]
    public void ArrayExpressionOnlyGetValueForBlank() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ArrayExpressionOnly<string>.Variable(PropertyPath.TopicVariable(Variables.BlankValue)),
            expectedValue: []);

    [Fact]
    public void ArrayExpressionOnlyGetValueForVariable()
    {
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ArrayExpressionOnly<string>.Variable(PropertyPath.TopicVariable(Variables.ArrayValue)),
            expectedValue: ["a", "b"]);
    }

    [Fact]
    public void ArrayExpressionOnlyGetValueForFormula() =>
        // Arrange, Act & Assert
        this.EvaluateExpression(
            ArrayExpressionOnly<string>.Expression(@"[""a"", ""b""]"),
            expectedValue: ["a", "b"]);

    #endregion

    private EvaluationResult<bool> EvaluateExpression(BoolExpression expression, bool expectedValue, SensitivityLevel expectedSensitivity = SensitivityLevel.None)
        => this.EvaluateExpression((evaluator) => evaluator.GetValue(expression), expectedValue, expectedSensitivity);

    private void EvaluateInvalidExpression<TException>(BoolExpression expression)
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private EvaluationResult<string> EvaluateExpression(StringExpression expression, string expectedValue, SensitivityLevel expectedSensitivity = SensitivityLevel.None)
        => this.EvaluateExpression((evaluator) => evaluator.GetValue(expression), expectedValue, expectedSensitivity);

    private void EvaluateInvalidExpression<TException>(StringExpression expression)
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private EvaluationResult<long> EvaluateExpression(IntExpression expression, long expectedValue, SensitivityLevel expectedSensitivity = SensitivityLevel.None)
        => this.EvaluateExpression((evaluator) => evaluator.GetValue(expression), expectedValue, expectedSensitivity);

    private void EvaluateInvalidExpression<TException>(IntExpression expression)
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private EvaluationResult<double> EvaluateExpression(NumberExpression expression, double expectedValue, SensitivityLevel expectedSensitivity = SensitivityLevel.None)
        => this.EvaluateExpression((evaluator) => evaluator.GetValue(expression), expectedValue, expectedSensitivity);

    private void EvaluateInvalidExpression<TException>(NumberExpression expression)
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private EvaluationResult<DataValue> EvaluateExpression(ValueExpression expression, DataValue expectedValue, SensitivityLevel expectedSensitivity = SensitivityLevel.None)
        => this.EvaluateExpression((evaluator) => evaluator.GetValue(expression), expectedValue, expectedSensitivity);

    private void EvaluateInvalidExpression<TException>(ValueExpression expression)
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private EvaluationResult<TEnum> EvaluateExpression<TEnum>(EnumExpression<TEnum> expression, TEnum expectedValue, SensitivityLevel expectedSensitivity = SensitivityLevel.None)
        where TEnum : EnumWrapper
        => this.EvaluateExpression((evaluator) => evaluator.GetValue(expression), expectedValue, expectedSensitivity);

    private void EvaluateInvalidExpression<TEnum, TException>(EnumExpression<TEnum> expression)
        where TEnum : EnumWrapper
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private EvaluationResult<TValue?> EvaluateExpression<TValue>(ObjectExpression<TValue> expression, TValue? expectedValue, SensitivityLevel expectedSensitivity = SensitivityLevel.None)
        where TValue : BotElement
        => this.EvaluateExpression((evaluator) => evaluator.GetValue(expression), expectedValue, expectedSensitivity);

    private void EvaluateInvalidExpression<TValue, TException>(ObjectExpression<TValue> expression)
        where TValue : BotElement
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private ImmutableArray<TValue> EvaluateExpression<TValue>(ArrayExpression<TValue> expression, TValue[] expectedValue)
        => this.EvaluateArrayExpression((evaluator) => evaluator.GetValue(expression), expectedValue);

    private void EvaluateInvalidExpression<TValue, TException>(ArrayExpression<TValue> expression)
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private ImmutableArray<TValue> EvaluateExpression<TValue>(ArrayExpressionOnly<TValue> expression, TValue[] expectedValue)
        => this.EvaluateArrayExpression((evaluator) => evaluator.GetValue(expression), expectedValue);

    private void EvaluateInvalidExpression<TValue, TException>(ArrayExpressionOnly<TValue> expression)
        where TException : Exception
        => this.EvaluateInvalidExpression<TException>((evaluator) => evaluator.GetValue(expression));

    private EvaluationResult<TValue> EvaluateExpression<TValue>(
        Func<WorkflowExpressionEngine, EvaluationResult<TValue>> evaluator,
        TValue? expectedValue,
        SensitivityLevel expectedSensitivity = SensitivityLevel.None)
    {
        // Act
        EvaluationResult<TValue> result = evaluator.Invoke(this.State.Evaluator);

        // Assert
        Assert.Equal(expectedValue, result.Value);
        Assert.Equal(expectedSensitivity, result.Sensitivity);

        return result;
    }

    private ImmutableArray<TValue> EvaluateArrayExpression<TValue>(
        Func<WorkflowExpressionEngine, ImmutableArray<TValue>> evaluator,
        TValue[] expectedValue)
    {
        // Act
        ImmutableArray<TValue> result = evaluator.Invoke(this.State.Evaluator);

        // Assert
        Assert.Equal(expectedValue.Length, result.Length);
        Assert.Equivalent(expectedValue, result);

        return result;
    }

    private void EvaluateInvalidExpression<TException>(Action<WorkflowExpressionEngine> evaluator) where TException : Exception
    {
        // Act & Assert
        Assert.Throws<TException>(() => evaluator.Invoke(this.State.Evaluator));
    }
}
