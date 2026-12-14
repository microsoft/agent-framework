// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using System.Text.Json.Serialization.Metadata;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Foundry;

/// <summary>
/// Internal wire-format models for the OpenAI Evals API.
/// </summary>
/// <remarks>
/// <para>
/// The OpenAI .NET SDK (as of 2.9.1) marks its <c>EvaluationClient</c> as experimental
/// and exposes only protocol-level methods that accept <c>BinaryContent</c> and return
/// <c>ClientResult</c> — no strongly typed request or response models are provided.
/// </para>
/// <para>
/// These internal models replace hand-built <c>Dictionary&lt;string, object&gt;</c> payloads
/// with compile-time–safe types that are serialized via a source-generated
/// <see cref="JsonSerializerContext"/> (<see cref="FoundryEvalJsonContext"/>).
/// When the SDK ships typed models, these should be replaced.
/// </para>
/// </remarks>
// -----------------------------------------------------------------------
// Message content items (polymorphic by "type" discriminator)
// -----------------------------------------------------------------------

[JsonPolymorphic(TypeDiscriminatorPropertyName = "type")]
[JsonDerivedType(typeof(WireTextContent), "text")]
[JsonDerivedType(typeof(WireImageContent), "input_image")]
[JsonDerivedType(typeof(WireToolCallContent), "tool_call")]
[JsonDerivedType(typeof(WireToolResultContent), "tool_result")]
internal abstract class WireContentItem
{
}

internal sealed class WireTextContent : WireContentItem
{
    [JsonPropertyName("text")]
    public required string Text { get; init; }
}

internal sealed class WireImageContent : WireContentItem
{
    [JsonPropertyName("image_url")]
    public required string ImageUrl { get; init; }

    [JsonPropertyName("detail")]
    public string Detail { get; init; } = "auto";
}

internal sealed class WireToolCallContent : WireContentItem
{
    [JsonPropertyName("tool_call_id")]
    public required string ToolCallId { get; init; }

    [JsonPropertyName("name")]
    public required string Name { get; init; }

    [JsonPropertyName("arguments")]
    public JsonElement? Arguments { get; init; }
}

internal sealed class WireToolResultContent : WireContentItem
{
    [JsonPropertyName("tool_result")]
    public required JsonElement ToolResult { get; init; }
}

// -----------------------------------------------------------------------
// Message
// -----------------------------------------------------------------------

internal sealed class WireMessage
{
    [JsonPropertyName("role")]
    public required string Role { get; init; }

    [JsonPropertyName("content")]
    public required List<WireContentItem> Content { get; init; }

    [JsonPropertyName("tool_call_id")]
    public string? ToolCallId { get; init; }
}

// -----------------------------------------------------------------------
// Eval item payload (a single JSONL row sent to the Evals API)
// -----------------------------------------------------------------------

internal sealed class WireEvalItemPayload
{
    [JsonPropertyName("query")]
    public required string Query { get; init; }

    [JsonPropertyName("response")]
    public required string Response { get; init; }

    [JsonPropertyName("query_messages")]
    public required List<WireMessage> QueryMessages { get; init; }

    [JsonPropertyName("response_messages")]
    public required List<WireMessage> ResponseMessages { get; init; }

    [JsonPropertyName("context")]
    public string? Context { get; init; }

    [JsonPropertyName("ground_truth")]
    public string? GroundTruth { get; init; }

    [JsonPropertyName("tool_definitions")]
    public List<WireToolDefinition>? ToolDefinitions { get; init; }
}

internal sealed class WireToolDefinition
{
    [JsonPropertyName("name")]
    public string? Name { get; init; }

    [JsonPropertyName("description")]
    public string? Description { get; init; }

    [JsonPropertyName("parameters")]
    public JsonElement? Parameters { get; init; }
}

// -----------------------------------------------------------------------
// Testing criteria (evaluator definitions within an eval)
// -----------------------------------------------------------------------

internal sealed class WireTestingCriterion
{
    [JsonPropertyName("type")]
    public string Type { get; init; } = "azure_ai_evaluator";

    [JsonPropertyName("name")]
    public required string Name { get; init; }

    [JsonPropertyName("evaluator_name")]
    public required string EvaluatorName { get; init; }

    [JsonPropertyName("evaluator_version")]
    public string? EvaluatorVersion { get; init; }

    [JsonPropertyName("initialization_parameters")]
    public required WireInitParams InitializationParameters { get; init; }

    [JsonPropertyName("data_mapping")]
    public Dictionary<string, string>? DataMapping { get; init; }
}

internal sealed class WireInitParams
{
    [JsonPropertyName("deployment_name")]
    public required string DeploymentName { get; init; }
}

// -----------------------------------------------------------------------
// Item schema (for custom JSONL data source definitions)
// -----------------------------------------------------------------------

internal sealed class WireItemSchema
{
    [JsonPropertyName("type")]
    public string Type { get; init; } = "object";

    [JsonPropertyName("properties")]
    public required Dictionary<string, WireSchemaProperty> Properties { get; init; }

    [JsonPropertyName("required")]
    public required List<string> Required { get; init; }
}

internal sealed class WireSchemaProperty
{
    [JsonPropertyName("type")]
    public required string Type { get; init; }
}

// -----------------------------------------------------------------------
// Create evaluation request
// -----------------------------------------------------------------------

internal sealed class WireCreateEvalRequest
{
    [JsonPropertyName("name")]
    public required string Name { get; init; }

    [JsonPropertyName("data_source_config")]
    public required WireDataSourceConfig DataSourceConfig { get; init; }

    [JsonPropertyName("testing_criteria")]
    public required List<WireTestingCriterion> TestingCriteria { get; init; }
}

// Data source configuration variants (polymorphic by "type" discriminator;
// derived types intentionally omit a Type property to avoid duplicate "type" keys on the wire)

[JsonPolymorphic(TypeDiscriminatorPropertyName = "type")]
[JsonDerivedType(typeof(WireCustomDataSourceConfig), "custom")]
[JsonDerivedType(typeof(WireAzureAiDataSourceConfig), "azure_ai_source")]
internal abstract class WireDataSourceConfig
{
}

internal sealed class WireCustomDataSourceConfig : WireDataSourceConfig
{
    [JsonPropertyName("item_schema")]
    public required WireItemSchema ItemSchema { get; init; }

    [JsonPropertyName("include_sample_schema")]
    public bool IncludeSampleSchema { get; init; } = true;
}

internal sealed class WireAzureAiDataSourceConfig : WireDataSourceConfig
{
    [JsonPropertyName("scenario")]
    public required string Scenario { get; init; }
}

// -----------------------------------------------------------------------
// Create evaluation run request
// -----------------------------------------------------------------------

internal sealed class WireCreateRunRequest
{
    [JsonPropertyName("name")]
    public required string Name { get; init; }

    [JsonPropertyName("data_source")]
    public required WireDataSource DataSource { get; init; }
}

// -----------------------------------------------------------------------
// Data source variants (used in run requests; polymorphic by "type" discriminator;
// derived types intentionally omit a Type property to avoid duplicate "type" keys on the wire)
// -----------------------------------------------------------------------

[JsonPolymorphic(TypeDiscriminatorPropertyName = "type")]
[JsonDerivedType(typeof(WireJsonlDataSource), "jsonl")]
[JsonDerivedType(typeof(WireResponsesDataSource), "azure_ai_responses")]
[JsonDerivedType(typeof(WireTracesDataSource), "azure_ai_traces")]
[JsonDerivedType(typeof(WireTargetCompletionsDataSource), "azure_ai_target_completions")]
internal abstract class WireDataSource
{
}

internal sealed class WireJsonlDataSource : WireDataSource
{
    [JsonPropertyName("source")]
    public required WireFileContentSource<WireEvalItemPayload> Source { get; init; }
}

internal sealed class WireFileContentSource<TItem>
{
    [JsonPropertyName("type")]
    public string Type { get; init; } = "file_content";

    [JsonPropertyName("content")]
    public required List<WireItemWrapper<TItem>> Content { get; init; }
}

internal sealed class WireItemWrapper<TItem>
{
    [JsonPropertyName("item")]
    public required TItem Item { get; init; }
}

internal sealed class WireResponsesDataSource : WireDataSource
{
    [JsonPropertyName("item_generation_params")]
    public required WireResponseRetrievalParams ItemGenerationParams { get; init; }
}

internal sealed class WireResponseRetrievalParams
{
    [JsonPropertyName("type")]
    public string Type { get; init; } = "response_retrieval";

    [JsonPropertyName("data_mapping")]
    public required Dictionary<string, string> DataMapping { get; init; }

    [JsonPropertyName("source")]
    public required WireFileContentSource<WireResponseIdItem> Source { get; init; }
}

internal sealed class WireTracesDataSource : WireDataSource
{
    [JsonPropertyName("lookback_hours")]
    public int LookbackHours { get; init; }

    [JsonPropertyName("trace_ids")]
    public List<string>? TraceIds { get; init; }

    [JsonPropertyName("agent_id")]
    public string? AgentId { get; init; }
}

internal sealed class WireTargetCompletionsDataSource : WireDataSource
{
    [JsonPropertyName("target")]
    public required JsonElement Target { get; init; }

    [JsonPropertyName("source")]
    public required WireFileContentSource<WireQueryItem> Source { get; init; }
}

// -----------------------------------------------------------------------
// Small item payloads used inside WireItemWrapper<TItem>
// -----------------------------------------------------------------------

internal sealed class WireResponseIdItem
{
    [JsonPropertyName("resp_id")]
    public required string RespId { get; init; }
}

internal sealed class WireQueryItem
{
    [JsonPropertyName("query")]
    public required string Query { get; init; }
}

// -----------------------------------------------------------------------
// Source-generated JSON serialization utilities for Foundry Evals
// -----------------------------------------------------------------------

internal static class FoundryEvalJsonUtilities
{
    private static readonly JsonElement s_emptyStringElement =
        JsonSerializer.SerializeToElement(string.Empty, FoundryEvalJsonContext.Default.String);

    public static JsonSerializerOptions DefaultOptions { get; } = CreateDefaultOptions();

    private static readonly JsonTypeInfo s_dictionaryTypeInfo =
        DefaultOptions.GetTypeInfo(typeof(IDictionary<string, object?>));

    private static readonly JsonTypeInfo s_aiContentEnumerableTypeInfo =
        DefaultOptions.GetTypeInfo(typeof(IEnumerable<AIContent>));

    // Using the object contract preserves ancestor [JsonPolymorphic] discriminators (such as
    // "$type" on AIContent), resolves interface contracts for concrete arrays/lists, and handles
    // internal JsonValue subclasses.
    private static readonly JsonTypeInfo s_objectTypeInfo =
        DefaultOptions.GetTypeInfo(typeof(object));

    private static JsonSerializerOptions CreateDefaultOptions()
    {
        JsonSerializerOptions options = new(FoundryEvalJsonContext.Default.Options);
        options.TypeInfoResolverChain.Clear();
        // Put our source-generated context first so wire and common dictionary types always
        // resolve without reflection, then chain AgentAbstractionsJsonUtilities (which includes
        // AIJsonUtilities) for primitives, JsonNode, MEAI types, and optional reflection fallback.
        options.TypeInfoResolverChain.Add(FoundryEvalJsonContext.Default);
        options.TypeInfoResolverChain.Add(AgentAbstractionsJsonUtilities.DefaultOptions.TypeInfoResolver!);
        options.MakeReadOnly();
        return options;
    }

    public static JsonElement SerializeArgumentsToElement(IDictionary<string, object?> arguments) =>
        JsonSerializer.SerializeToElement(arguments, s_dictionaryTypeInfo);

    public static JsonElement SerializeTargetToElement(IDictionary<string, object> target) =>
        JsonSerializer.SerializeToElement(target, s_dictionaryTypeInfo);

    public static JsonElement SerializeToolResultToElement(object? result) =>
        result switch
        {
            null => s_emptyStringElement,
            string s => s.Length == 0
                ? s_emptyStringElement
                : JsonSerializer.SerializeToElement(s, FoundryEvalJsonContext.Default.String),
            JsonElement je => je.ValueKind == JsonValueKind.Undefined
                ? s_emptyStringElement
                : je.Clone(),
            JsonDocument jd => jd.RootElement.Clone(),
            IDictionary<string, object?> dict => JsonSerializer.SerializeToElement(dict, s_dictionaryTypeInfo),
            // IReadOnlyDictionary<string, object?> is intentionally not registered alongside
            // IDictionary<string, object?> because STJ throws Ambiguous matches on BCL dictionaries
            // that implement both sibling interfaces. Copy read-only-only wrappers before serializing.
            IReadOnlyDictionary<string, object?> readOnlyDict => SerializeReadOnlyDictionaryToElement(readOnlyDict),
            // Match covariant sequences (such as TextContent[] or List<TextContent>) explicitly because
            // STJ's ObjectConverter inspects Type.GetInterfaces(), which does not list covariant interfaces.
            IEnumerable<AIContent> aiContents => JsonSerializer.SerializeToElement(aiContents, s_aiContentEnumerableTypeInfo),
            _ => JsonSerializer.SerializeToElement(result, s_objectTypeInfo),
        };

    private static JsonElement SerializeReadOnlyDictionaryToElement(IReadOnlyDictionary<string, object?> readOnlyDict)
    {
        var copy = new Dictionary<string, object?>(readOnlyDict.Count, StringComparer.Ordinal);
        foreach (KeyValuePair<string, object?> kvp in readOnlyDict)
        {
            copy[kvp.Key] = kvp.Value;
        }

        return JsonSerializer.SerializeToElement(copy, s_dictionaryTypeInfo);
    }
}

[JsonSourceGenerationOptions(
    PropertyNamingPolicy = JsonKnownNamingPolicy.SnakeCaseLower,
    DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull)]
[JsonSerializable(typeof(WireCreateEvalRequest))]
[JsonSerializable(typeof(WireCreateRunRequest))]
[JsonSerializable(typeof(object))]
[JsonSerializable(typeof(IDictionary<string, object?>))]
[JsonSerializable(typeof(Dictionary<string, object?>))]
[JsonSerializable(typeof(IDictionary<string, string>))]
[JsonSerializable(typeof(Dictionary<string, string>))]
[JsonSerializable(typeof(IDictionary<string, int>))]
[JsonSerializable(typeof(Dictionary<string, int>))]
[JsonSerializable(typeof(IDictionary<string, bool>))]
[JsonSerializable(typeof(Dictionary<string, bool>))]
[JsonSerializable(typeof(IDictionary<string, double>))]
[JsonSerializable(typeof(Dictionary<string, double>))]
[JsonSerializable(typeof(IList<object?>))]
[JsonSerializable(typeof(IEnumerable<object?>))]
[JsonSerializable(typeof(List<object?>))]
[JsonSerializable(typeof(object?[]))]
[JsonSerializable(typeof(List<string>))]
[JsonSerializable(typeof(string[]))]
[JsonSerializable(typeof(byte))]
[JsonSerializable(typeof(byte[]))]
[JsonSerializable(typeof(Guid))]
[JsonSerializable(typeof(DateOnly))]
[JsonSerializable(typeof(TimeOnly))]
[JsonSerializable(typeof(int[]))]
[JsonSerializable(typeof(List<int>))]
[JsonSerializable(typeof(long[]))]
[JsonSerializable(typeof(List<long>))]
[JsonSerializable(typeof(double[]))]
[JsonSerializable(typeof(List<double>))]
[JsonSerializable(typeof(float[]))]
[JsonSerializable(typeof(List<float>))]
[JsonSerializable(typeof(decimal[]))]
[JsonSerializable(typeof(List<decimal>))]
[JsonSerializable(typeof(bool[]))]
[JsonSerializable(typeof(List<bool>))]
[JsonSerializable(typeof(string))]
[JsonSerializable(typeof(JsonElement))]
[JsonSerializable(typeof(JsonNode))]
[ExcludeFromCodeCoverage]
internal sealed partial class FoundryEvalJsonContext : JsonSerializerContext;
