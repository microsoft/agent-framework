// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using System.Text.Json.Serialization.Metadata;
using System.Text.Unicode;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Foundry.Hosting;

/// <summary>
/// Provides source-generated JSON serialization utilities for the Foundry Responses hosting protocol.
/// </summary>
internal static partial class FoundryResponsesJsonUtilities
{
    /// <summary>
    /// Serializer options for Responses wire payloads. Preserves non-ASCII characters while
    /// continuing to escape HTML-sensitive characters, chained with
    /// <see cref="AgentAbstractionsJsonUtilities.DefaultOptions"/> for MEAI and primitive types.
    /// </summary>
    public static JsonSerializerOptions DefaultOptions { get; } = CreateDefaultOptions();

    /// <summary>
    /// Serializer options for session state-bag entries, matching <see cref="AgentAbstractionsJsonUtilities.DefaultOptions"/>
    /// wire format (camelCase, ignore nulls, allow numbers from strings) while providing source-generated contracts.
    /// </summary>
    public static JsonSerializerOptions StateBagOptions { get; } = CreateStateBagOptions();

    /// <summary>
    /// Source-generated <see cref="JsonTypeInfo{T}"/> for <see cref="string"/> using default JSON escaping.
    /// </summary>
    public static JsonTypeInfo<string> StringTypeInfo => ResponsesJsonContext.Default.String;

    /// <summary>
    /// Source-generated <see cref="JsonTypeInfo{T}"/> for deserializing <see cref="Dictionary{TKey, TValue}"/> tool arguments.
    /// </summary>
    public static JsonTypeInfo<Dictionary<string, object?>> DictionaryStringObjectTypeInfo =>
        ResponsesJsonContext.Default.DictionaryStringObject;

    /// <summary>
    /// Cached <see cref="JsonTypeInfo"/> for serializing <see cref="IDictionary{TKey, TValue}"/> with <see cref="DefaultOptions"/>.
    /// </summary>
    public static JsonTypeInfo ArgumentsDictionaryTypeInfo { get; } =
        DefaultOptions.GetTypeInfo(typeof(IDictionary<string, object?>));

    /// <summary>
    /// Cached <see cref="JsonTypeInfo"/> for serializing <see cref="IEnumerable{T}"/> of <see cref="AIContent"/>
    /// with <see cref="DefaultOptions"/>, including covariant arrays such as <c>TextContent[]</c>.
    /// </summary>
    public static JsonTypeInfo AIContentEnumerableTypeInfo { get; } =
        DefaultOptions.GetTypeInfo(typeof(IEnumerable<AIContent>));

    /// <summary>
    /// Cached <see cref="JsonTypeInfo"/> for polymorphic <see cref="object"/> serialization with <see cref="DefaultOptions"/>.
    /// </summary>
    /// <remarks>
    /// Using the <see cref="object"/> contract preserves ancestor <see cref="JsonPolymorphicAttribute"/>
    /// discriminators (such as <c>$type</c> on <see cref="AIContent"/>),
    /// resolves interface contracts for concrete arrays and collections (such as <c>AIContent[]</c> and
    /// <c>List&lt;AIContent&gt;</c>), and handles internal <see cref="JsonValue"/> subclasses.
    /// </remarks>
    public static JsonTypeInfo ObjectTypeInfo { get; } =
        DefaultOptions.GetTypeInfo(typeof(object));

    /// <summary>
    /// Cached <see cref="JsonTypeInfo"/> for serializing <see cref="JsonElement"/> with <see cref="DefaultOptions"/>.
    /// </summary>
    public static JsonTypeInfo JsonElementTypeInfo { get; } =
        DefaultOptions.GetTypeInfo(typeof(JsonElement));

    private static JsonSerializerOptions CreateDefaultOptions()
    {
        // Keep non-ASCII characters as-is while continuing to escape HTML-sensitive characters.
        JsonSerializerOptions options = new(ResponsesJsonContext.Default.Options)
        {
            Encoder = JavaScriptEncoder.Create(UnicodeRanges.All),
        };
        options.TypeInfoResolverChain.Clear();
        options.TypeInfoResolverChain.Add(ResponsesJsonContext.Default);
        options.TypeInfoResolverChain.Add(AgentAbstractionsJsonUtilities.DefaultOptions.TypeInfoResolver!);
        options.MakeReadOnly();
        return options;
    }

    private static JsonSerializerOptions CreateStateBagOptions()
    {
        JsonSerializerOptions options = new(StateBagJsonContext.Default.Options)
        {
            Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
        };
        options.TypeInfoResolverChain.Clear();
        options.TypeInfoResolverChain.Add(StateBagJsonContext.Default);
        options.TypeInfoResolverChain.Add(AgentAbstractionsJsonUtilities.DefaultOptions.TypeInfoResolver!);
        options.MakeReadOnly();
        return options;
    }

    // Avoid registering sibling IReadOnlyDictionary<,> alongside IDictionary<,> because STJ
    // throws Ambiguous matches for BCL dictionaries implementing both interfaces.
    [JsonSerializable(typeof(object))]
    [JsonSerializable(typeof(Dictionary<string, object?>))]
    [JsonSerializable(typeof(IDictionary<string, object?>))]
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
    private sealed partial class ResponsesJsonContext : JsonSerializerContext;

    [JsonSourceGenerationOptions(
        JsonSerializerDefaults.Web,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        NumberHandling = JsonNumberHandling.AllowReadingFromString)]
    [JsonSerializable(typeof(Dictionary<string, ToolApprovalIdMap.ApprovalEntry>))]
    [JsonSerializable(typeof(LocalMcpCallIdMap.CallEntry), TypeInfoPropertyName = "LocalMcpCallEntry")]
    [JsonSerializable(typeof(Dictionary<string, LocalMcpCallIdMap.CallEntry>), TypeInfoPropertyName = "LocalMcpCallEntryMap")]
    [JsonSerializable(typeof(NativeMcpCallIdMap.CallEntry), TypeInfoPropertyName = "NativeMcpCallEntry")]
    [JsonSerializable(typeof(Dictionary<string, NativeMcpCallIdMap.CallEntry>), TypeInfoPropertyName = "NativeMcpCallEntryMap")]
    [JsonSerializable(typeof(Dictionary<string, string>))]
    [ExcludeFromCodeCoverage]
    private sealed partial class StateBagJsonContext : JsonSerializerContext;
}
