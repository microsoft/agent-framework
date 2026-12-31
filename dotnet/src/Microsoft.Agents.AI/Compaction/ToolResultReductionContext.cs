// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics.CodeAnalysis;
using System.Text.Json;
using Microsoft.Extensions.AI;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.Agents.AI.Compaction;

/// <summary>
/// Provides context to a <see cref="ToolResultReducer"/> when evaluating or reducing a single
/// <see cref="FunctionResultContent"/> inside a <see cref="CompactionGroupKind.ToolCall"/> group.
/// </summary>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public sealed class ToolResultReductionContext
{
    internal ToolResultReductionContext(
        string toolName,
        FunctionCallContent functionCall,
        FunctionResultContent functionResult,
        CompactionMessageGroup group,
        CompactionMessageIndex index)
    {
        this.ToolName = toolName;
        this.FunctionCall = functionCall;
        this.FunctionResult = functionResult;
        this.Group = group;
        this.Index = index;
    }

    /// <summary>
    /// Gets the name of the tool associated with this result.
    /// </summary>
    public string ToolName { get; }

    /// <summary>
    /// Gets the tool call identifier pairing <see cref="FunctionCall"/> and <see cref="FunctionResult"/>.
    /// </summary>
    public string CallId => this.FunctionResult.CallId;

    /// <summary>
    /// Gets the matching <see cref="FunctionCallContent"/>, including its invocation arguments.
    /// </summary>
    public FunctionCallContent FunctionCall { get; }

    /// <summary>
    /// Gets the original <see cref="FunctionResultContent"/> being evaluated for reduction.
    /// </summary>
    public FunctionResultContent FunctionResult { get; }

    /// <summary>
    /// Gets the <see cref="CompactionMessageGroup"/> containing the tool call and its results.
    /// </summary>
    public CompactionMessageGroup Group { get; }

    /// <summary>
    /// Gets the <see cref="CompactionMessageIndex"/> currently being compacted, including token counts and tokenizer.
    /// </summary>
    public CompactionMessageIndex Index { get; }

    /// <summary>
    /// Extracts a string representation of <see cref="FunctionResultContent.Result"/>, unwrapping
    /// <see cref="JsonElement"/> values produced by <see cref="AIFunctionFactory"/>.
    /// </summary>
    /// <returns>
    /// <see langword="null"/> if <see cref="FunctionResultContent.Result"/> is <see langword="null"/> or a JSON null;
    /// the unescaped string for string and JSON string values; the raw JSON text for JSON objects, arrays, numbers, and booleans;
    /// or <see cref="object.ToString"/> for other result types.
    /// </returns>
    public string? GetResultAsString() =>
        this.FunctionResult.Result switch
        {
            null => null,
            string text => text,
            JsonElement element => element.ValueKind switch
            {
                JsonValueKind.Null or JsonValueKind.Undefined => null,
                JsonValueKind.String => element.GetString(),
                _ => element.GetRawText(),
            },
            object value => value.ToString(),
        };

    /// <summary>
    /// Creates a replacement <see cref="FunctionResultContent"/> carrying <paramref name="reducedResult"/>
    /// while preserving <see cref="CallId"/>, <see cref="FunctionResultContent.Exception"/>,
    /// <see cref="AIContent.Annotations"/>, and <see cref="AIContent.AdditionalProperties"/>.
    /// </summary>
    /// <param name="reducedResult">The reduced tool result value (for example a <see cref="string"/>, <see cref="JsonElement"/>, or <see langword="null"/>).</param>
    /// <returns>A new <see cref="FunctionResultContent"/> with <see cref="AIContent.RawRepresentation"/> cleared.</returns>
    public FunctionResultContent CreateReducedResult(object? reducedResult)
    {
        // Leave RawRepresentation null so provider adapters serialize reducedResult rather than
        // re-emitting the original unreduced provider payload.
        FunctionResultContent clone = new(this.FunctionResult.CallId, reducedResult)
        {
            Exception = this.FunctionResult.Exception,
        };

        if (this.FunctionResult.Annotations is { Count: > 0 } annotations)
        {
            clone.Annotations = [.. annotations];
        }

        if (this.FunctionResult.AdditionalProperties is { Count: > 0 } additionalProperties)
        {
            clone.AdditionalProperties = additionalProperties.Clone();
        }

        return clone;
    }
}
