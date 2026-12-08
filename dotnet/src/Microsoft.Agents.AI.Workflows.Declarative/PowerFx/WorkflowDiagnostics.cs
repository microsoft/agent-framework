// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using Microsoft.Agents.AI.Workflows.Declarative.Extensions;
using Microsoft.Agents.ObjectModel;
using Microsoft.Agents.ObjectModel.Abstractions;
using Microsoft.Agents.ObjectModel.Analysis;
using Microsoft.Agents.ObjectModel.PowerFx;
using Microsoft.Extensions.Configuration;
using Microsoft.PowerFx.Types;

namespace Microsoft.Agents.AI.Workflows.Declarative.PowerFx;

internal sealed record class WorkflowTypeInfo(ISet<string> EnvironmentVariables, IList<VariableInformationDiagnostic> UserVariables);

internal static class WorkflowDiagnostics
{
    private static readonly WorkflowFeatureConfiguration s_semanticFeatureConfig = new();

    public static void SetFoundryProduct()
    {
        if (!ProductContext.IsLocalScopeSupported())
        {
            ProductContext.SetContext(Product.Foundry);
        }
    }

    public static WorkflowTypeInfo Describe<TElement>(this TElement workflowElement) where TElement : BotElement, IDialogBase
    {
        SemanticModel semanticModel = workflowElement.GetSemanticModel(new PowerFxExpressionChecker(s_semanticFeatureConfig), s_semanticFeatureConfig);

        return
            new WorkflowTypeInfo(
                semanticModel.GetAllEnvironmentVariablesReferencedInTheBot(),
                [.. semanticModel.GetVariables(workflowElement.SchemaName.Value).Where(x => !x.IsSystemVariable).Select(v => v.ToDiagnostic())]);
    }

    public static void Initialize<TElement>(
        this WorkflowFormulaState scopes,
        TElement workflowElement,
        IConfiguration? configuration,
        IEnumerable<string>? allowedEnvironmentVariables,
        bool allowProcessEnvironmentVariableFallback) where TElement : BotElement, IDialogBase
    {
        scopes.InitializeSystem();
        scopes.Evaluator.Validate(workflowElement);

        SemanticModel semanticModel = workflowElement.GetSemanticModel(new PowerFxExpressionChecker(s_semanticFeatureConfig), s_semanticFeatureConfig);
        scopes.InitializeEnvironment(semanticModel, configuration, allowedEnvironmentVariables, allowProcessEnvironmentVariableFallback);
        scopes.InitializeDefaults(semanticModel, workflowElement.SchemaName.Value);
    }

    private static void InitializeEnvironment(
        this WorkflowFormulaState scopes,
        SemanticModel semanticModel,
        IConfiguration? configuration,
        IEnumerable<string>? allowedEnvironmentVariables,
        bool allowProcessEnvironmentVariableFallback)
    {
        HashSet<string> allowedVariables = new(allowedEnvironmentVariables ?? [], StringComparer.Ordinal);
        foreach (string variableName in semanticModel.GetAllEnvironmentVariablesReferencedInTheBot())
        {
            if (!allowedVariables.Contains(variableName))
            {
                continue;
            }

            string? environmentValue = configuration?[variableName];
            if (environmentValue is null && allowProcessEnvironmentVariableFallback)
            {
                environmentValue = Environment.GetEnvironmentVariable(variableName);
            }

            FormulaValue variableValue = string.IsNullOrEmpty(environmentValue) ? FormulaType.String.NewBlank() : FormulaValue.New(environmentValue);
            scopes.Set(variableName, variableValue, VariableScopeNames.Environment, SensitivityLevel.Sensitive);
        }
    }

    private static void InitializeDefaults(this WorkflowFormulaState scopes, SemanticModel semanticModel, string schemaName)
    {
        foreach (VariableInformationDiagnostic variableDiagnostic in semanticModel.GetVariables(schemaName).Where(x => !x.IsSystemVariable).Select(v => v.ToDiagnostic()))
        {
            if (variableDiagnostic?.Path?.VariableName is null)
            {
                continue;
            }

            FormulaValue defaultValue = variableDiagnostic.ConstantValue?.ToFormula() ?? variableDiagnostic.Type.NewBlank();

            if (variableDiagnostic.Path.NamespaceAlias?.Equals(VariableScopeNames.System, StringComparison.OrdinalIgnoreCase) is true &&
                !SystemScope.AllNames.Contains(variableDiagnostic.Path.VariableName))
            {
                throw new DeclarativeModelException($"Variable '{variableDiagnostic.Path.VariableName}' is not a supported system variable.");
            }

            scopes.Set(variableDiagnostic.Path.VariableName, defaultValue, variableDiagnostic.Path.NamespaceAlias ?? WorkflowFormulaState.DefaultScopeName);
        }
    }

    private sealed class WorkflowFeatureConfiguration : IFeatureConfiguration
    {
        public long GetInt64Value(string settingName, long defaultValue) => defaultValue;

        public string GetStringValue(string settingName, string defaultValue) => defaultValue;

        public bool IsEnvironmentFeatureEnabled(string featureName, bool defaultValue) => true;

        public bool IsTenantFeatureEnabled(string featureName, bool defaultValue) => true;
    }
}
