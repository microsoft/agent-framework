// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Compaction;

/// <summary>
/// Content-based equality comparison for <see cref="ChatMessage"/> instances.
/// </summary>
internal static class ChatMessageContentEquality
{
    /// <summary>
    /// Determines whether two <see cref="ChatMessage"/> instances represent the same message by content.
    /// </summary>
    /// <remarks>
    /// When both messages define a <see cref="ChatMessage.MessageId"/>, identity is determined solely
    /// by that identifier.  Otherwise, the comparison falls through to <see cref="ChatMessage.Role"/>,
    /// <see cref="ChatMessage.AuthorName"/>, and each item in <see cref="ChatMessage.Contents"/>.
    /// </remarks>
    internal static bool ContentEquals(this ChatMessage? message, ChatMessage? other)
    {
        if (ReferenceEquals(message, other))
        {
            return true;
        }

        if (message is null || other is null)
        {
            return false;
        }

        // A matching MessageId is sufficient.
        if (message.MessageId is not null && other.MessageId is not null)
        {
            return string.Equals(message.MessageId, other.MessageId, StringComparison.Ordinal);
        }

        if (message.Role != other.Role)
        {
            return false;
        }

        if (!string.Equals(message.AuthorName, other.AuthorName, StringComparison.Ordinal))
        {
            return false;
        }

        return ContentsEqual(message.Contents, other.Contents);
    }

    private static bool ContentsEqual(IList<AIContent> left, IList<AIContent> right)
    {
        if (left.Count != right.Count)
        {
            return false;
        }

        for (int i = 0; i < left.Count; i++)
        {
            if (!ContentItemEquals(left[i], right[i]))
            {
                return false;
            }
        }

        return true;
    }

    private static bool ContentItemEquals(AIContent left, AIContent right)
    {
        if (ReferenceEquals(left, right))
        {
            return true;
        }

        if (left.GetType() != right.GetType())
        {
            return false;
        }

        return (left, right) switch
        {
            (TextContent a, TextContent b) => TextContentEquals(a, b),
            (TextReasoningContent a, TextReasoningContent b) => TextReasoningContentEquals(a, b),
            (DataContent a, DataContent b) => DataContentEquals(a, b),
            (UriContent a, UriContent b) => UriContentEquals(a, b),
            (ErrorContent a, ErrorContent b) => ErrorContentEquals(a, b),
            (FunctionCallContent a, FunctionCallContent b) => FunctionCallContentEquals(a, b),
            (FunctionResultContent a, FunctionResultContent b) => FunctionResultContentEquals(a, b),
            (HostedFileContent a, HostedFileContent b) => HostedFileContentEquals(a, b),
            (AIContent a, AIContent b) => a.GetType() == b.GetType(),
        };
    }

    private static bool TextContentEquals(TextContent a, TextContent b) =>
        string.Equals(a.Text, b.Text, StringComparison.Ordinal);

    private static bool TextReasoningContentEquals(TextReasoningContent a, TextReasoningContent b) =>
        string.Equals(a.Text, b.Text, StringComparison.Ordinal) &&
        string.Equals(a.ProtectedData, b.ProtectedData, StringComparison.Ordinal);

    private static bool DataContentEquals(DataContent a, DataContent b) =>
        string.Equals(a.MediaType, b.MediaType, StringComparison.Ordinal) &&
        string.Equals(a.Name, b.Name, StringComparison.Ordinal) &&
        a.Data.Span.SequenceEqual(b.Data.Span);

    private static bool UriContentEquals(UriContent a, UriContent b) =>
        Equals(a.Uri, b.Uri) &&
        string.Equals(a.MediaType, b.MediaType, StringComparison.Ordinal);

    private static bool ErrorContentEquals(ErrorContent a, ErrorContent b) =>
        string.Equals(a.Message, b.Message, StringComparison.Ordinal) &&
        string.Equals(a.ErrorCode, b.ErrorCode, StringComparison.Ordinal) &&
        Equals(a.Details, b.Details);

    private static bool FunctionCallContentEquals(FunctionCallContent a, FunctionCallContent b) =>
        string.Equals(a.CallId, b.CallId, StringComparison.Ordinal) &&
        string.Equals(a.Name, b.Name, StringComparison.Ordinal) &&
        ArgumentsEqual(a.Arguments, b.Arguments);

    private static bool FunctionResultContentEquals(FunctionResultContent a, FunctionResultContent b) =>
        string.Equals(a.CallId, b.CallId, StringComparison.Ordinal) &&
        ValuesEqual(a.Result, b.Result);

    private static bool ArgumentsEqual(IDictionary<string, object?>? left, IDictionary<string, object?>? right)
    {
        if (ReferenceEquals(left, right))
        {
            return true;
        }

        if (left is null || right is null)
        {
            return false;
        }

        if (left.Count != right.Count)
        {
            return false;
        }

        foreach (KeyValuePair<string, object?> entry in left)
        {
            if (!right.TryGetValue(entry.Key, out object? value) || !ValuesEqual(entry.Value, value))
            {
                return false;
            }
        }

        return true;
    }

    private const int MaxJsonComparisonDepth = 64;

    internal static bool ValuesEqual(object? left, object? right)
    {
        if (ReferenceEquals(left, right))
        {
            return true;
        }

        if (left is null || right is null)
        {
            return false;
        }

        // JsonElement does not override Equals for value equality, formatting may differ after
        // session serialization, and CLR primitives stored in object? properties deserialize back as JsonElement.
        if (left is JsonElement leftJson)
        {
            return right is JsonElement rightJson
                ? JsonElementsEqual(leftJson, rightJson)
                : JsonElementEqualsObject(leftJson, right);
        }

        if (right is JsonElement rightOnlyJson)
        {
            return JsonElementEqualsObject(rightOnlyJson, left);
        }

        return Equals(left, right);
    }

    private static bool JsonElementEqualsObject(JsonElement element, object value) =>
        element.ValueKind switch
        {
            JsonValueKind.String => value is string text && string.Equals(element.GetString(), text, StringComparison.Ordinal),
            JsonValueKind.True => value is true,
            JsonValueKind.False => value is false,
            JsonValueKind.Number => JsonNumberEqualsObject(element, value),
            _ => false,
        };

    private static bool JsonNumberEqualsObject(JsonElement element, object value)
    {
        // Finite floating-point values can lose precision or overflow when converted to decimal, so
        // compare them via the exact JSON token representation written by Utf8JsonWriter.
        if (value is double doubleValue)
        {
            return !double.IsNaN(doubleValue) && !double.IsInfinity(doubleValue) &&
                NormalizeJsonNumber(element.GetRawText()) == NormalizeJsonNumber(FormatJsonNumber(doubleValue));
        }

        if (value is float floatValue)
        {
            return !float.IsNaN(floatValue) && !float.IsInfinity(floatValue) &&
                NormalizeJsonNumber(element.GetRawText()) == NormalizeJsonNumber(FormatJsonNumber(floatValue));
        }

        return value is IConvertible and not string and not bool and not char and not DateTime
            && element.TryGetDecimal(out decimal jsonNumber)
            && TryConvertToDecimal(value, out decimal objectNumber)
            && jsonNumber == objectNumber;
    }

    private static string FormatJsonNumber(double value)
    {
        using MemoryStream stream = new(32);
        using (Utf8JsonWriter writer = new(stream))
        {
            writer.WriteNumberValue(value);
        }

        return Encoding.UTF8.GetString(stream.GetBuffer(), 0, (int)stream.Length);
    }

    private static string FormatJsonNumber(float value)
    {
        using MemoryStream stream = new(24);
        using (Utf8JsonWriter writer = new(stream))
        {
            writer.WriteNumberValue(value);
        }

        return Encoding.UTF8.GetString(stream.GetBuffer(), 0, (int)stream.Length);
    }

    private static bool TryConvertToDecimal(object value, out decimal result)
    {
        try
        {
            result = Convert.ToDecimal(value, CultureInfo.InvariantCulture);
            return true;
        }
        catch (Exception ex) when (ex is OverflowException or FormatException or InvalidCastException)
        {
            result = 0;
            return false;
        }
    }

    private static bool JsonElementsEqual(JsonElement left, JsonElement right, int depth = 0)
    {
        if (left.ValueKind != right.ValueKind)
        {
            return false;
        }

        if (depth >= MaxJsonComparisonDepth)
        {
            return string.Equals(left.GetRawText(), right.GetRawText(), StringComparison.Ordinal);
        }

        switch (left.ValueKind)
        {
            case JsonValueKind.Object:
                int leftCount = 0;
                foreach (JsonProperty property in left.EnumerateObject())
                {
                    leftCount++;
                    if (!right.TryGetProperty(property.Name, out JsonElement rightValue) ||
                        !JsonElementsEqual(property.Value, rightValue, depth + 1))
                    {
                        return false;
                    }
                }

                int rightCount = 0;
                foreach (JsonProperty _ in right.EnumerateObject())
                {
                    rightCount++;
                }

                return leftCount == rightCount;

            case JsonValueKind.Array:
                if (left.GetArrayLength() != right.GetArrayLength())
                {
                    return false;
                }

                JsonElement.ArrayEnumerator leftEnum = left.EnumerateArray();
                JsonElement.ArrayEnumerator rightEnum = right.EnumerateArray();
                while (leftEnum.MoveNext() && rightEnum.MoveNext())
                {
                    if (!JsonElementsEqual(leftEnum.Current, rightEnum.Current, depth + 1))
                    {
                        return false;
                    }
                }

                return true;

            case JsonValueKind.String:
                return string.Equals(left.GetString(), right.GetString(), StringComparison.Ordinal);

            case JsonValueKind.Number:
                return JsonNumbersEqual(left, right);

            default:
                return true;
        }
    }

    private static bool JsonNumbersEqual(JsonElement left, JsonElement right)
    {
        if (left.TryGetDecimal(out decimal leftDecimal) && right.TryGetDecimal(out decimal rightDecimal))
        {
            return leftDecimal == rightDecimal;
        }

        // Compare arbitrary-precision JSON numbers losslessly beyond decimal range without
        // falling back to lossy IEEE-754 double conversion.
        return NormalizeJsonNumber(left.GetRawText()) == NormalizeJsonNumber(right.GetRawText());
    }

    private static (bool IsNegative, string Digits, long Exponent) NormalizeJsonNumber(string raw)
    {
        int pos = 0;
        bool isNegative = pos < raw.Length && raw[pos] == '-';
        if (isNegative)
        {
            pos++;
        }

        int expIndex = raw.IndexOfAny(['e', 'E'], pos);
        int mantissaEnd = expIndex >= 0 ? expIndex : raw.Length;
        long exponent = 0;
        if (expIndex >= 0 && long.TryParse(raw.Substring(expIndex + 1), NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out long parsedExp))
        {
            exponent = parsedExp;
        }

        int dotIndex = raw.IndexOf('.', pos);
        string mantissa;
        if (dotIndex >= 0 && dotIndex < mantissaEnd)
        {
            int fractionalDigits = mantissaEnd - dotIndex - 1;
            exponent -= fractionalDigits;
            StringBuilder mantissaBuilder = new(mantissaEnd - pos - 1);
            mantissaBuilder.Append(raw, pos, dotIndex - pos);
            mantissaBuilder.Append(raw, dotIndex + 1, fractionalDigits);
            mantissa = mantissaBuilder.ToString();
        }
        else
        {
            mantissa = raw.Substring(pos, mantissaEnd - pos);
        }

        int firstNonZero = 0;
        while (firstNonZero < mantissa.Length && mantissa[firstNonZero] == '0')
        {
            firstNonZero++;
        }

        if (firstNonZero == mantissa.Length)
        {
            return (false, "0", 0);
        }

        int lastNonZero = mantissa.Length - 1;
        while (lastNonZero > firstNonZero && mantissa[lastNonZero] == '0')
        {
            lastNonZero--;
            exponent++;
        }

        return (isNegative, mantissa.Substring(firstNonZero, lastNonZero - firstNonZero + 1), exponent);
    }

    private static bool HostedFileContentEquals(HostedFileContent a, HostedFileContent b) =>
        string.Equals(a.FileId, b.FileId, StringComparison.Ordinal) &&
        string.Equals(a.MediaType, b.MediaType, StringComparison.Ordinal) &&
        string.Equals(a.Name, b.Name, StringComparison.Ordinal);
}
