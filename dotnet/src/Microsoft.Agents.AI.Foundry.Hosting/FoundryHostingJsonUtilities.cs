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

namespace Microsoft.Agents.AI.Foundry.Hosting;

/// <summary>
/// Provides source-generated JSON serialization utilities for Foundry Hosting.
/// </summary>
internal static partial class FoundryHostingJsonUtilities
{
    /// <summary>
    /// Serializer options for serializing tool call arguments (keeps non-ASCII readable while escaping HTML-sensitive characters).
    /// </summary>
    public static JsonSerializerOptions ArgumentsOptions { get; } = CreateArgumentsOptions();

    /// <summary>
    /// Cached <see cref="JsonTypeInfo"/> for serializing tool call arguments dictionaries.
    /// </summary>
    public static JsonTypeInfo ArgumentsDictionaryTypeInfo { get; } =
        ArgumentsOptions.GetTypeInfo(typeof(IDictionary<string, object?>));

    /// <summary>
    /// Serializer options for session state-bag entries, matching <see cref="AgentAbstractionsJsonUtilities.DefaultOptions"/>
    /// wire format (camelCase, ignore nulls, allow numbers from strings) while providing source-generated contracts.
    /// </summary>
    public static JsonSerializerOptions StateBagOptions { get; } = CreateStateBagOptions();

    private static JsonSerializerOptions CreateArgumentsOptions()
    {
        JsonSerializerOptions options = new(ArgumentsJsonContext.Default.Options)
        {
            Encoder = JavaScriptEncoder.Create(UnicodeRanges.All),
        };
        options.TypeInfoResolverChain.Clear();
        options.TypeInfoResolverChain.Add(ArgumentsJsonContext.Default);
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
    private sealed partial class ArgumentsJsonContext : JsonSerializerContext;

    [JsonSourceGenerationOptions(
        JsonSerializerDefaults.Web,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        NumberHandling = JsonNumberHandling.AllowReadingFromString)]
    [JsonSerializable(typeof(Dictionary<string, LocalMcpInvocationMap.CallEntry>))]
    [ExcludeFromCodeCoverage]
    private sealed partial class StateBagJsonContext : JsonSerializerContext;
}
