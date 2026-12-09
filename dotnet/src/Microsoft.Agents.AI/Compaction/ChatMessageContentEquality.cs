// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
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

    private static bool JsonNumberEqualsObject(JsonElement element, object value) =>
        value switch
        {
            byte b => element.TryGetDecimal(out decimal d) && d == b,
            sbyte sb => element.TryGetDecimal(out decimal d) && d == sb,
            short s => element.TryGetDecimal(out decimal d) && d == s,
            ushort us => element.TryGetDecimal(out decimal d) && d == us,
            int i => element.TryGetDecimal(out decimal d) && d == i,
            uint ui => element.TryGetDecimal(out decimal d) && d == ui,
            long l => element.TryGetDecimal(out decimal d) && d == l,
            ulong ul => element.TryGetDecimal(out decimal d) && d == ul,
            decimal dec => element.TryGetDecimal(out decimal d) && d == dec,
            float f => element.TryGetDouble(out double dbl) && dbl.Equals(f),
            double dblVal => element.TryGetDouble(out double dbl) && dbl.Equals(dblVal),
            _ => false,
        };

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
                if (left.TryGetDecimal(out decimal leftDecimal) && right.TryGetDecimal(out decimal rightDecimal))
                {
                    return leftDecimal == rightDecimal;
                }

                if (left.TryGetDouble(out double leftDouble) && right.TryGetDouble(out double rightDouble))
                {
                    return leftDouble == rightDouble;
                }

                return string.Equals(left.GetRawText(), right.GetRawText(), StringComparison.Ordinal);

            case JsonValueKind.True:
            case JsonValueKind.False:
            case JsonValueKind.Null:
            case JsonValueKind.Undefined:
                return true;

            default:
                return string.Equals(left.GetRawText(), right.GetRawText(), StringComparison.Ordinal);
        }
    }

    private static bool HostedFileContentEquals(HostedFileContent a, HostedFileContent b) =>
        string.Equals(a.FileId, b.FileId, StringComparison.Ordinal) &&
        string.Equals(a.MediaType, b.MediaType, StringComparison.Ordinal) &&
        string.Equals(a.Name, b.Name, StringComparison.Ordinal);
}
