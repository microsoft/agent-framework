// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using System.Text.Json.Serialization.Metadata;
using System.Text.Unicode;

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
    /// Cached <see cref="JsonTypeInfo"/> for serializing <see cref="IReadOnlyDictionary{TKey, TValue}"/> with <see cref="DefaultOptions"/>.
    /// </summary>
    public static JsonTypeInfo ReadOnlyArgumentsDictionaryTypeInfo { get; } =
        DefaultOptions.GetTypeInfo(typeof(IReadOnlyDictionary<string, object?>));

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

    [JsonSerializable(typeof(Dictionary<string, object?>))]
    [JsonSerializable(typeof(IDictionary<string, object?>))]
    [JsonSerializable(typeof(IReadOnlyDictionary<string, object?>))]
    [JsonSerializable(typeof(Dictionary<string, string>))]
    [JsonSerializable(typeof(List<object?>))]
    [JsonSerializable(typeof(object?[]))]
    [JsonSerializable(typeof(List<string>))]
    [JsonSerializable(typeof(string[]))]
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
