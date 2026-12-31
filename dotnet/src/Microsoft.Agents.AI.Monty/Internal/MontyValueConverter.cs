// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Buffers;
using System.Collections.Generic;
using System.Globalization;
using System.Numerics;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization.Metadata;
using Google.Protobuf;
using Microsoft.Extensions.AI;
using Monty.V1;

namespace Microsoft.Agents.AI.Monty.Internal;

internal static class MontyValueConverter
{
    private const int MaxDepth = 64;
    private const int MaxBigIntegerBytes = 1_800;
    private static readonly int s_maxBigIntegerDigits = (int)Math.Ceiling(MaxBigIntegerBytes * 8 * Math.Log10(2));

    public static JsonElement Decode(Arena arena, uint root, int maxBytes)
    {
        var buffer = new ArrayBufferWriter<byte>();
        using var writer = new Utf8JsonWriter(buffer);
        var decoder = new Decoder(arena, writer, maxBytes, "Monty final result");
        decoder.Write(root);
        writer.Flush();
        return JsonElement.Parse(buffer.WrittenSpan);
    }

    public static string DecodeString(Arena arena, uint root) =>
        root < arena.Nodes.Count && arena.Nodes[(int)root].KindCase == MontyNode.KindOneofCase.Str
            ? arena.Nodes[(int)root].Str
            : throw new InvalidOperationException("Monty value is not a string.");

    public static AIFunctionArguments DecodeArguments(FunctionCall call, int maxBytes, out int bytes)
    {
        var arguments = new AIFunctionArguments();
        var buffer = new ArrayBufferWriter<byte>();
        using var writer = new Utf8JsonWriter(buffer);
        var decoder = new Decoder(call.Values, writer, maxBytes, "Monty tool arguments");
        writer.WriteStartObject();
        foreach (var pair in call.Kwargs)
        {
            writer.WritePropertyName(DecodeString(call.Values, pair.Key));
            decoder.Write(pair.Value);
        }
        writer.WriteEndObject();
        writer.Flush();
        bytes = buffer.WrittenCount;
        if (bytes > maxBytes)
        {
            throw new InvalidOperationException($"Monty tool arguments exceeded the {maxBytes}-byte limit.");
        }

        foreach (var property in JsonElement.Parse(buffer.WrittenSpan).EnumerateObject())
        {
            if (!arguments.TryAdd(property.Name, property.Value))
            {
                throw new InvalidOperationException("Duplicate Monty tool argument.");
            }
        }
        return arguments;
    }

    // An arena is a DAG: a small message can describe a deeply nested or exponentially
    // large tree. Charge every visit and the actual escaped JSON, across all arguments.
    private sealed class Decoder(Arena arena, Utf8JsonWriter writer, int maxBytes, string description)
    {
        private int _visited;

        public void Write(uint index)
        {
            if (index >= arena.Nodes.Count || writer.CurrentDepth >= MaxDepth || ++this._visited > MontyProtocolValidator.MaxArenaNodes)
            {
                throw new InvalidOperationException("Invalid or excessively nested Monty value.");
            }
            var node = arena.Nodes[(int)index];
            switch (node.KindCase)
            {
                case MontyNode.KindOneofCase.None_:
                    writer.WriteNullValue();
                    break;
                case MontyNode.KindOneofCase.Boolean:
                    writer.WriteBooleanValue(node.Boolean);
                    break;
                case MontyNode.KindOneofCase.Int:
                    writer.WriteNumberValue(node.Int);
                    break;
                case MontyNode.KindOneofCase.Float when double.IsFinite(node.Float):
                    writer.WriteNumberValue(node.Float);
                    break;
                case MontyNode.KindOneofCase.List:
                case MontyNode.KindOneofCase.Tuple:
                case MontyNode.KindOneofCase.Set:
                case MontyNode.KindOneofCase.FrozenSet:
                    writer.WriteStartArray();
                    foreach (uint child in (node.List ?? node.Tuple ?? node.Set ?? node.FrozenSet).Items)
                    {
                        this.Write(child);
                    }
                    writer.WriteEndArray();
                    break;
                case MontyNode.KindOneofCase.Dict:
                    writer.WriteStartObject();
                    var keys = new HashSet<string>(StringComparer.Ordinal);
                    foreach (var pair in node.Dict.Pairs)
                    {
                        var key = ScalarText(arena.Nodes[(int)pair.Key]);
                        if (!keys.Add(key))
                        {
                            throw new InvalidOperationException("Duplicate Monty dictionary key after conversion to text.");
                        }
                        writer.WritePropertyName(key);
                        this.Write(pair.Value);
                    }
                    writer.WriteEndObject();
                    break;
                case MontyNode.KindOneofCase.Exception:
                    writer.WriteStartObject();
                    writer.WriteString("type", node.Exception.ExcType);
                    writer.WriteString("message", node.Exception.Arg);
                    writer.WriteEndObject();
                    break;
                default:
                    writer.WriteStringValue(ScalarText(node));
                    break;
            }

            if (writer.BytesCommitted + writer.BytesPending > maxBytes)
            {
                throw new InvalidOperationException($"{description} exceeded the {maxBytes}-byte limit.");
            }
        }
    }

    private static string ScalarText(MontyNode node) => node.KindCase switch
    {
        MontyNode.KindOneofCase.Str => node.Str,
        MontyNode.KindOneofCase.Path => node.Path,
        MontyNode.KindOneofCase.Decimal => node.Decimal,
        MontyNode.KindOneofCase.None_ => "null",
        MontyNode.KindOneofCase.Int => node.Int.ToString(CultureInfo.InvariantCulture),
        MontyNode.KindOneofCase.Float when double.IsFinite(node.Float) => node.Float.ToString("R", CultureInfo.InvariantCulture),
        MontyNode.KindOneofCase.Boolean => node.Boolean ? "true" : "false",
        // Limit the cost of binary-to-decimal conversion independently of the wire frame size.
        MontyNode.KindOneofCase.Bigint when node.Bigint.Magnitude.Length <= MaxBigIntegerBytes =>
            (node.Bigint.Negative ? "-" : "") +
            new BigInteger(node.Bigint.Magnitude.Span, isUnsigned: true, isBigEndian: true).ToString(CultureInfo.InvariantCulture),
        MontyNode.KindOneofCase.Date => FormattableString.Invariant(
            $"{node.Date.Year:D4}-{node.Date.Month:D2}-{node.Date.Day:D2}"),
        MontyNode.KindOneofCase.Datetime => FormatDateTime(node.Datetime),
        MontyNode.KindOneofCase.Time => FormattableString.Invariant(
            $"{node.Time.Hour:D2}:{node.Time.Minute:D2}:{node.Time.Second:D2}.{node.Time.Microsecond:D6}") +
            (node.Time.HasOffsetSeconds ? Offset(node.Time.OffsetSeconds) : string.Empty),
        MontyNode.KindOneofCase.Timedelta => FormattableString.Invariant(
            $"{node.Timedelta.Days} days, {node.Timedelta.Seconds} seconds, {node.Timedelta.Microseconds} microseconds"),
        _ => throw new InvalidOperationException($"Monty value type {node.KindCase} is not JSON-safe."),
    };

    private static string FormatDateTime(global::Monty.V1.DateTime value) =>
        FormattableString.Invariant(
            $"{value.Year:D4}-{value.Month:D2}-{value.Day:D2}T{value.Hour:D2}:{value.Minute:D2}:{value.Second:D2}.{value.Microsecond:D6}") +
        (value.HasOffsetSeconds ? Offset(value.OffsetSeconds) : string.Empty);

    private static string Offset(int offsetSeconds)
    {
        if (offsetSeconds is <= -86_400 or >= 86_400)
        {
            throw new InvalidOperationException("Invalid Monty time zone offset.");
        }
        var offset = TimeSpan.FromSeconds(Math.Abs(offsetSeconds));
        return (offsetSeconds < 0 ? "-" : "+") +
            offset.ToString(offset.Seconds == 0 ? @"hh\:mm" : @"hh\:mm\:ss", CultureInfo.InvariantCulture);
    }

    public static bool TryGetHostResult(object? value, int maxBytes, out JsonElement json, out long bytes)
    {
        if (value is null or JsonElement)
        {
            json = value is JsonElement element ? element : default;
            bytes = json.ValueKind == JsonValueKind.Undefined ? 4 : JsonMarshal.GetRawUtf8Value(json).Length;
            return bytes <= maxBytes;
        }

        if (TrySerializeBounded(value, AIJsonUtilities.DefaultOptions.GetTypeInfo(value.GetType()), maxBytes, out var utf8))
        {
            json = JsonElement.Parse(utf8.Span);
            bytes = utf8.Length;
            return true;
        }

        json = default;
        bytes = maxBytes + 1L; // Only a lower bound is known when serialization stops early.
        return false;
    }

    public static bool TrySerializeBounded(object value, JsonTypeInfo typeInfo, int maxBytes, out ReadOnlyMemory<byte> json)
    {
        // Reject oversized strings before the JSON encoder allocates scratch space for escaping.
        if (value is string text && text.Length + 2L > maxBytes)
        {
            json = default;
            return false;
        }

        var options = typeInfo.Options;
        var buffer = new ResultBuffer(maxBytes);
        try
        {
            using var writer = new Utf8JsonWriter(buffer, new JsonWriterOptions { Encoder = options.Encoder, Indented = options.WriteIndented });
            JsonSerializer.Serialize(writer, value, typeInfo);
            writer.Flush();
            json = buffer.WrittenMemory;
            return true;
        }
        catch (InvalidOperationException) when (buffer.LimitExceeded)
        {
            json = default;
            return false;
        }
    }

    private sealed class ResultBuffer(int maxBytes) : IBufferWriter<byte>
    {
        private readonly ArrayBufferWriter<byte> _buffer = new();

        public ReadOnlyMemory<byte> WrittenMemory => this._buffer.WrittenMemory;

        public bool LimitExceeded { get; private set; }

        public void Advance(int count)
        {
            this.CheckSize(count, maxBytes - this._buffer.WrittenCount);
            this._buffer.Advance(count);
        }

        public Memory<byte> GetMemory(int sizeHint = 0)
        {
            // Utf8JsonWriter requests at least 4 KiB on growth and reserves up to three bytes
            // per UTF-16 character plus punctuation. Charge actual bytes in Advance, but don't
            // let a single oversized token force an unbounded reservation.
            int remaining = maxBytes - this._buffer.WrittenCount;
            this.CheckSize(sizeHint, Math.Max(4096, 3L * remaining + 16));
            return this._buffer.GetMemory(sizeHint);
        }

        public Span<byte> GetSpan(int sizeHint = 0) => this.GetMemory(sizeHint).Span;

        private void CheckSize(int count, long limit)
        {
            if (count > limit)
            {
                this.LimitExceeded = true;
                throw new InvalidOperationException("Serialized JSON exceeded the byte limit.");
            }
        }
    }

    public static uint Append(Arena arena, JsonElement value) => Append(arena, value, 0);

    private static uint Append(Arena arena, JsonElement value, int depth)
    {
        // A tool can return a JsonElement parsed with a higher depth limit than our serializer.
        if (depth >= MaxDepth)
        {
            throw new InvalidOperationException("Excessively nested Monty host result.");
        }

        var node = new MontyNode();
        switch (value.ValueKind)
        {
            case JsonValueKind.Null:
            case JsonValueKind.Undefined:
                node.None = new Unit();
                break;
            case JsonValueKind.True:
            case JsonValueKind.False:
                node.Boolean = value.GetBoolean();
                break;
            case JsonValueKind.String:
                node.Str = value.GetString();
                break;
            case JsonValueKind.Number:
                var raw = JsonMarshal.GetRawUtf8Value(value);
                if (value.TryGetInt64(out long integer))
                {
                    node.Int = integer;
                }
                else if (raw.IndexOfAny((byte)'.', (byte)'e', (byte)'E') < 0)
                {
                    node.Bigint = ParseBigInteger(raw);
                }
                else if (value.TryGetDouble(out double number) && double.IsFinite(number))
                {
                    node.Float = number;
                }
                else
                {
                    throw new InvalidOperationException("Invalid numeric host result.");
                }
                break;
            case JsonValueKind.Array:
                node.List = new Indexes();
                foreach (var item in value.EnumerateArray())
                {
                    node.List.Items.Add(Append(arena, item, depth + 1));
                }
                break;
            case JsonValueKind.Object:
                node.Dict = new NodePairs();
                foreach (var property in value.EnumerateObject())
                {
                    node.Dict.Pairs.Add(new NodePair
                    {
                        Key = AppendNode(arena, new MontyNode { Str = property.Name }),
                        Value = Append(arena, property.Value, depth + 1),
                    });
                }
                break;
            default:
                throw new InvalidOperationException("Invalid JSON host result.");
        }
        return AppendNode(arena, node);
    }

    private static BigInt ParseBigInteger(ReadOnlySpan<byte> digits)
    {
        bool negative = digits[0] == '-';
        if (negative)
        {
            digits = digits[1..];
        }

        // Bound the decimal conversion first, then check the exact magnitude at the digit boundary.
        if (digits.Length > s_maxBigIntegerDigits ||
            !BigInteger.TryParse(Encoding.ASCII.GetString(digits), NumberStyles.None, CultureInfo.InvariantCulture, out var magnitude) ||
            magnitude.GetByteCount(isUnsigned: true) > MaxBigIntegerBytes)
        {
            throw new InvalidOperationException("Monty host result exceeds the integer magnitude limit.");
        }
        return new BigInt
        {
            Negative = negative,
            Magnitude = ByteString.CopyFrom(magnitude.ToByteArray(isUnsigned: true, isBigEndian: true)),
        };
    }

    private static uint AppendNode(Arena arena, MontyNode node)
    {
        if (arena.Nodes.Count >= MontyProtocolValidator.MaxArenaNodes)
        {
            throw new InvalidOperationException("Monty host result exceeds the arena node limit.");
        }
        arena.Nodes.Add(node);
        arena.NodeCount = (uint)arena.Nodes.Count;
        return arena.NodeCount - 1;
    }
}
