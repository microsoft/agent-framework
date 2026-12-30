// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.AI;
using Monty.V1;

namespace Microsoft.Agents.AI.Monty.Internal;

internal static class InstructionBuilder
{
    private static readonly HashSet<string> s_pythonKeywords = new(StringComparer.Ordinal)
    {
        "False", "None", "True", "and", "as", "assert", "async", "await", "break",
        "class", "continue", "def", "del", "elif", "else", "except", "finally", "for",
        "from", "global", "if", "import", "in", "is", "lambda", "nonlocal", "not",
        "or", "pass", "raise", "return", "try", "while", "with", "yield",
    };

    private static readonly HashSet<string> s_reservedNames = new(StringComparer.Ordinal)
    {
        "call_tool", "asyncio", "Any", "__debug__", "__import__", "Ellipsis", "NotImplemented",
        "abs", "aiter", "all", "anext", "any", "ascii", "bin", "bool", "breakpoint", "bytearray",
        "bytes", "callable", "chr", "classmethod", "compile", "complex", "delattr", "dict", "dir",
        "divmod", "enumerate", "eval", "exec", "filter", "float", "format", "frozenset", "getattr",
        "globals", "hasattr", "hash", "help", "hex", "id", "input", "int", "isinstance", "issubclass",
        "iter", "len", "list", "locals", "map", "max", "memoryview", "min", "next", "object", "oct",
        "open", "ord", "pow", "print", "property", "range", "repr", "reversed", "round", "set",
        "setattr", "slice", "sorted", "staticmethod", "str", "sum", "super", "tuple", "type", "vars", "zip",
        "BaseException", "Exception", "ArithmeticError", "AssertionError", "AttributeError", "EOFError",
        "FileExistsError", "FileNotFoundError", "ImportError", "IndexError", "IsADirectoryError", "KeyError",
        "KeyboardInterrupt", "LookupError", "MemoryError", "ModuleNotFoundError", "NameError", "NotADirectoryError", "NotImplementedError",
        "OSError", "OverflowError", "PermissionError", "RecursionError", "RuntimeError", "StopIteration",
        "SyntaxError", "SystemExit", "TimeoutError", "TypeError", "UnboundLocalError", "UnicodeDecodeError", "UnicodeEncodeError",
        "UnicodeError", "ValueError", "ZeroDivisionError",
    };

    public static string BuildContextInstructions() =>
        "You can execute Python code in a Monty sandbox by calling `execute_code`. "
        + "Monty has no ambient filesystem, environment, network, or subprocess access. "
        + "Tools listed in the execute_code description are available only inside generated code "
        + "as typed async functions or through `await call_tool(\"<name>\", **kwargs)`. "
        + "Use keyword arguments. Await each tool, or combine independent calls with `await asyncio.gather(...)`. "
        + "Interpreter state does not persist between execute_code calls.";

    public static string BuildExecuteCodeDescription(
        IReadOnlyList<AIFunction> tools,
        IReadOnlyList<MontyFileMount> mounts,
        Func<AIFunction, bool>? useFullToolSchema)
    {
        var builder = new StringBuilder();
        builder.Append("Executes a Python subset in a fresh Monty worker process. ");
        builder.Append("Pass the complete source through the `code` parameter. ");
        builder.Append("Returns captured output and the final expression value.");

        if (tools.Count > 0)
        {
            builder.AppendLine();
            builder.AppendLine();
            builder.AppendLine("Available async host tools (use keyword arguments only):");

            foreach (var tool in tools.OrderBy(static tool => tool.Name, StringComparer.Ordinal))
            {
                var schema = tool.JsonSchema;
                var parameters = ReadParameters(schema);
                var full = useFullToolSchema?.Invoke(tool) is true || !IsSimpleSchema(schema, parameters);
                bool direct = CanCallDirectly(tool.Name);
                builder.Append("- `").Append(tool.Name);
                if (direct && !full)
                {
                    builder.Append('(').AppendJoin(", ", parameters.Select(static p => p.Signature)).Append(')');
                }
                builder.Append('`');
                if (!direct)
                {
                    builder.Append(" (use call_tool)");
                    if (!full && parameters.Count != 0)
                    {
                        builder.Append(" Parameters: ").AppendJoin(", ", parameters.Select(static p => p.Signature));
                    }
                }
                if (!string.IsNullOrWhiteSpace(tool.Description))
                {
                    builder.Append(": ");
                    builder.Append(tool.Description);
                }

                if (full && schema.ValueKind != JsonValueKind.Undefined)
                {
                    builder.Append(" Parameters: ").Append(schema.GetRawText());
                }
                else
                {
                    foreach (var parameter in parameters)
                    {
                        AppendParameterDetails(builder, parameter);
                    }
                }
                builder.AppendLine();
            }

            builder.AppendLine();
            builder.Append("Use `await tool_name(value=1)` or `await call_tool(\"tool-name\", value=1)` for fallback names. ");
            builder.Append("Use `await asyncio.gather(...)` for independent calls.");
        }

        if (mounts.Count > 0)
        {
            builder.AppendLine();
            builder.AppendLine();
            builder.Append("Filesystem mounts (working directory: `").Append(mounts[0].MountPath).AppendLine("`):");
            foreach (var mount in mounts)
            {
                builder.Append("- `").Append(mount.MountPath).Append("` (").Append(mount.Mode);
                if (mount.WriteBytesLimit is { } limit)
                {
                    builder.Append(", write limit ").Append(limit).Append(" bytes");
                }
                if (mount.CaptureWrites && mount.Mode != MontyFileMountMode.ReadOnly)
                {
                    builder.Append(", changed files returned subject to capture limits");
                }
                builder.AppendLine(")");
            }
        }
        else
        {
            builder.AppendLine();
            builder.AppendLine();
            builder.Append("Filesystem access is unavailable.");
        }

        return builder.ToString().TrimEnd();
    }

    public static Feed BuildPrelude(IReadOnlyList<AIFunction> tools)
    {
        // Monty resolves *all* outstanding external futures together. A guest coroutine keeps
        // an unawaited call out of that set. This separate feed never shadows the typed stubs.
        var feed = new Feed { SkipTypeCheck = true, Values = new Arena() };
        var code = new StringBuilder(
            """
            import asyncio
            def _monty_bind(func):
                async def invoke(*args, **kwargs):
                    return await func(*args, **kwargs)
                return invoke

            """);
        foreach (var name in tools.Select(static t => t.Name).Where(CanCallDirectly).Prepend("call_tool"))
        {
            var index = (uint)feed.Values.Nodes.Count;
            var alias = $"_monty_{index}";
            feed.Values.Nodes.Add(new MontyNode { Function = new Function { Name = name, IsAsync = true } });
            feed.Inputs.Add(new NamedRef { Name = alias, Value = index });
            code.Append(name).Append(" = _monty_bind(").Append(alias).AppendLine(")");
            code.Append(alias).AppendLine(" = None");
        }

        feed.Values.NodeCount = (uint)feed.Values.Nodes.Count;
        feed.Code = code.AppendLine("_monty_bind = None").ToString();
        return feed;
    }

    public static string BuildTypeStubs(IReadOnlyList<AIFunction> tools)
    {
        var builder = new StringBuilder();
        builder.AppendLine("import asyncio as asyncio");
        builder.AppendLine("from typing import Any");
        builder.AppendLine("async def call_tool(name: str, /, **kwargs: Any) -> Any: ...");

        foreach (var tool in tools)
        {
            if (!CanCallDirectly(tool.Name))
            {
                continue;
            }

            builder.Append("async def ").Append(tool.Name).Append('(');
            var parameters = ReadParameters(tool.JsonSchema);
            if (!HasFixedParameters(tool.JsonSchema, parameters))
            {
                builder.Append("**kwargs: Any");
            }
            else if (parameters.Count != 0)
            {
                builder.Append("*, ").AppendJoin(", ", parameters.Select(static p => p.Signature));
            }

            builder.Append(") -> ").Append(PythonType(tool.ReturnJsonSchema ?? default)).AppendLine(": ...");
        }

        return builder.ToString();
    }

    private sealed record Parameter(string Name, JsonElement Schema, bool Required)
    {
        public string Signature => $"{this.Name}: {PythonType(this.Schema)}{(this.Required ? "" : " = ...")}";
    }

    private static bool HasProperties(JsonElement schema) =>
        schema.ValueKind == JsonValueKind.Object
        && schema.TryGetProperty("properties", out var properties)
        && properties.ValueKind == JsonValueKind.Object;

    private static List<Parameter> ReadParameters(JsonElement schema)
    {
        if (!HasProperties(schema))
        {
            return [];
        }

        var required = schema.TryGetProperty("required", out var requiredElement)
            && requiredElement.ValueKind == JsonValueKind.Array
                ? requiredElement.EnumerateArray().Where(static item => item.ValueKind == JsonValueKind.String)
                    .Select(static item => item.GetString()).ToHashSet(StringComparer.Ordinal)
                : new HashSet<string?>(StringComparer.Ordinal);

        return schema.GetProperty("properties").EnumerateObject()
            .Select(p => new Parameter(p.Name, p.Value, required.Contains(p.Name))).ToList();
    }

    private static bool HasFixedParameters(JsonElement schema, List<Parameter> parameters) =>
        HasProperties(schema)
        && (!schema.TryGetProperty("additionalProperties", out var additional) || additional.ValueKind == JsonValueKind.False)
        && parameters.All(static p => IsPythonIdentifier(p.Name))
        && parameters.DistinctBy(static p => p.Name, StringComparer.Ordinal).Count() == parameters.Count;

    private static bool IsSimpleSchema(JsonElement schema, List<Parameter> parameters) =>
        HasFixedParameters(schema, parameters)
        && schema.EnumerateObject().All(static property =>
            property.Name is "type" or "properties" or "required" or "additionalProperties" or "title" or "description" or "$schema")
        && parameters.All(static p => p.Schema.ValueKind == JsonValueKind.Object
            && p.Schema.EnumerateObject().All(static property => property.Name is "type" or "description" or "enum" or "default" or "title"));

    private static void AppendParameterDetails(StringBuilder builder, Parameter parameter)
    {
        foreach (var property in parameter.Schema.EnumerateObject())
        {
            if (property.Name is "description" or "enum" or "default")
            {
                builder.Append(' ').Append(parameter.Name).Append(' ').Append(property.Name)
                    .Append(": ").Append(property.Value).Append('.');
            }
        }
    }

    private static string PythonType(JsonElement schema)
    {
        if (schema.ValueKind != JsonValueKind.Object || !schema.TryGetProperty("type", out var type))
        {
            return "Any";
        }

        if (type.ValueKind == JsonValueKind.Array && type.GetArrayLength() > 0)
        {
            return string.Join(" | ", type.EnumerateArray().Select(static t => TypeName(t)));
        }

        return TypeName(type);

        static string TypeName(JsonElement type) => (type.ValueKind == JsonValueKind.String ? type.GetString() : null) switch
        {
            "string" => "str",
            "integer" => "int",
            "number" => "float",
            "boolean" => "bool",
            "null" => "None",
            "object" => "dict[str, Any]",
            "array" => "list[Any]",
            _ => "Any",
        };
    }

    private static bool CanCallDirectly(string name) =>
        IsPythonIdentifier(name) && !s_reservedNames.Contains(name)
        && !name.StartsWith("_monty_", StringComparison.Ordinal);

    private static bool IsPythonIdentifier(string value)
    {
        if (string.IsNullOrEmpty(value)
            || s_pythonKeywords.Contains(value)
            || !(value[0] == '_' || char.IsAsciiLetter(value[0])))
        {
            return false;
        }

        for (var index = 1; index < value.Length; index++)
        {
            if (!(value[index] == '_' || char.IsAsciiLetterOrDigit(value[index])))
            {
                return false;
            }
        }

        return true;
    }
}
