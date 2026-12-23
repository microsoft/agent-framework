// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Nodes;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.AgentHooks.UnitTests;

public class AgentHooksCodecTests
{
    /// <summary>A hook can return an attachment by itself or alongside shorthand text.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void WireToContents_PreservesAttachmentInSingleAndMixedContent(bool withCaption)
    {
        // Arrange
        byte[] bytes = [1, 2, 3];
        var wire = Assert.IsType<JsonArray>(Wire.ContentsToWire([new DataContent(bytes, "image/png")]));
        var attachment = Assert.IsType<JsonObject>(Assert.Single(wire)).DeepClone();
        JsonNode value = withCaption ? new JsonArray(JsonValue.Create("Floor plan"), attachment) : attachment;

        // Act
        var contents = Wire.WireToContents(value, "output");

        // Assert
        if (withCaption)
        {
            Assert.Equal(2, contents.Count);
            Assert.Equal("Floor plan", Assert.IsType<TextContent>(contents[0]).Text);
        }
        else
        {
            Assert.Single(contents);
        }

        var image = Assert.IsType<DataContent>(contents[^1]);
        Assert.Equal("image/png", image.MediaType);
        Assert.Equal(bytes, image.Data.ToArray());
    }

    /// <summary>A transform can change one message's role and remove another without reassigning their identities.</summary>
    [Fact]
    public void InputCodecReplacesRoleChangedMessageAndPreservesUnchangedMessage()
    {
        // Arrange
        var first = new ChatMessage(ChatRole.User, "Opening") { MessageId = "opening" };
        var removed = new ChatMessage(ChatRole.User, "Unneeded detail") { MessageId = "detail" };
        var last = new ChatMessage(ChatRole.User, "Question") { MessageId = "question" };
        List<ChatMessage> messages = [first, removed, last];
        var (before, _, _) = InputCodec.ToWire(messages);
        var after = (JsonObject)before.DeepClone();
        after["content"] = new JsonArray(
            new JsonObject { ["role"] = "system", ["content"] = "Opening" },
            Wire.MessageToWire(last));

        // Act
        InputCodec.WriteBack(messages, before, after);

        // Assert
        Assert.Collection(messages,
            replacement =>
            {
                Assert.NotSame(first, replacement);
                Assert.Equal(ChatRole.System, replacement.Role);
                Assert.Equal("Opening", replacement.Text);
                Assert.Null(replacement.MessageId);
            },
            unchanged => Assert.Same(last, unchanged));
        Assert.Equal(ChatRole.User, first.Role);
        Assert.Equal("Unneeded detail", removed.Text);
    }

    [Fact]
    public void WireEqualityDistinguishesBoolFromNumber()
    {
        // Assert
        Assert.False(Wire.WireEquals(JsonValue.Create(true), JsonValue.Create(1)));
        Assert.False(Wire.WireEquals(JsonValue.Create(false), JsonValue.Create(0)));
        Assert.True(Wire.WireEquals(JsonValue.Create(1), JsonValue.Create(1)));
    }

    [Fact]
    public void InputCodecMapsRolesOntoTheSpecEnum()
    {
        // Arrange / Act / Assert: user and system pass through; anything else is external.
        Assert.Equal("user", Wire.InputRole(ChatRole.User));
        Assert.Equal("system", Wire.InputRole(ChatRole.System));
        Assert.Equal("external", Wire.InputRole(ChatRole.Assistant));
        Assert.Equal("external", Wire.InputRole(ChatRole.Tool));
    }

    [Fact]
    public void InputCodecRebuildsMessageListsWithoutShiftingOriginals()
    {
        // Arrange
        var instruction = new ChatMessage(ChatRole.System, "Be concise");
        var first = new ChatMessage(ChatRole.User, "First question") { MessageId = "first" };
        var second = new ChatMessage(ChatRole.User, "Second question") { MessageId = "second" };
        List<ChatMessage> messages = [instruction, first, second];
        var (before, content, role) = InputCodec.ToWire(messages);
        var entries = Assert.IsType<JsonArray>(content);
        Assert.Equal("user", role);
        Assert.True(JsonNode.DeepEquals(
            JsonNode.Parse("""[{"role":"system","content":"Be concise"},{"role":"user","content":"First question"},{"role":"user","content":"Second question"}]"""),
            entries));
        var after = (JsonObject)before.DeepClone();
        after["content"] = new JsonArray(
            entries[0]!.DeepClone(),
            new JsonObject { ["role"] = "user", ["content"] = "Background" },
            entries[1]!.DeepClone(),
            new JsonObject { ["role"] = "user", ["content"] = "Updated question" });

        // Act
        InputCodec.WriteBack(messages, before, after);

        // Assert
        Assert.Collection(messages,
            item => Assert.Same(instruction, item),
            item =>
            {
                Assert.Equal(ChatRole.User, item.Role);
                Assert.Equal("Background", item.Text);
                Assert.Null(item.MessageId);
            },
            item =>
            {
                Assert.Same(first, item);
                Assert.Equal("First question", item.Text);
            },
            item =>
            {
                Assert.Same(second, item);
                Assert.Equal("second", item.MessageId);
                Assert.Equal("Updated question", item.Text);
            });
        Assert.True(JsonNode.DeepEquals(after, InputCodec.ToWire(messages).Payload));
    }

    [Fact]
    public void InputCodecWritesBackRoleOnlyWithoutReplacingRichContent()
    {
        // Arrange
        var image = new DataContent(new byte[] { 1, 2, 3 }, "image/png");
        var original = new ChatMessage(ChatRole.Assistant, [image]);
        List<ChatMessage> messages = [original];
        var (before, _, role) = InputCodec.ToWire(messages);
        Assert.Equal("external", role);
        var after = (JsonObject)before.DeepClone();
        after["role"] = "user";

        // Act
        InputCodec.WriteBack(messages, before, after);

        // Assert
        Assert.Same(original, Assert.Single(messages));
        Assert.Equal(ChatRole.User, original.Role);
        Assert.Same(image, Assert.Single(original.Contents));
        Assert.True(JsonNode.DeepEquals(after, InputCodec.ToWire(messages).Payload));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void InputCodecDecodesRichContentWithoutTreatingItAsMessages(bool withCaption)
    {
        // Arrange
        var image = new DataContent(new byte[] { 1, 2, 3 }, "image/png");
        var original = new ChatMessage(ChatRole.User, "See attachment");
        List<ChatMessage> messages = [original];
        var (before, _, _) = InputCodec.ToWire(messages);
        var after = (JsonObject)before.DeepClone();
        var imageWire = Assert.IsType<JsonArray>(Wire.ContentsToWire([image]))[0]!.DeepClone();
        after["content"] = withCaption ? new JsonArray(JsonValue.Create("Caption"), imageWire) : imageWire;

        // Act
        InputCodec.WriteBack(messages, before, after);

        // Assert
        Assert.Same(original, Assert.Single(messages));
        var contents = original.Contents;
        if (withCaption)
        {
            Assert.Equal(2, contents.Count);
            Assert.Equal("Caption", Assert.IsType<TextContent>(contents[0]).Text);
        }
        else
        {
            Assert.Single(contents);
        }

        var decoded = Assert.IsType<DataContent>(contents[^1]);
        Assert.Equal("image/png", decoded.MediaType);
        Assert.Equal(image.Data.ToArray(), decoded.Data.ToArray());
    }

    /// <summary>Invalid input role transformations leave the original message list untouched.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void InputCodecRejectsInvalidRoleWithoutChangingMessages(bool multipleMessages)
    {
        // Arrange
        var original = new ChatMessage(ChatRole.User, "Question");
        List<ChatMessage> messages = [original];
        if (multipleMessages)
        {
            messages.Add(new ChatMessage(ChatRole.User, "Follow-up"));
        }

        var (before, _, _) = InputCodec.ToWire(messages);
        var after = (JsonObject)before.DeepClone();
        after["role"] = multipleMessages ? JsonValue.Create("system") : JsonValue.Create(3);

        // Act
        var exception = Assert.Throws<AgentHooksWriteBackException>(() => InputCodec.WriteBack(messages, before, after));

        // Assert
        Assert.Contains("changed the input role", exception.Message, StringComparison.Ordinal);
        Assert.Same(original, messages[0]);
        Assert.True(JsonNode.DeepEquals(before, InputCodec.ToWire(messages).Payload));
    }

    /// <summary>A hook can expand a single input into a message list without losing the original message identity.</summary>
    [Fact]
    public void InputCodecExpandsSingleInputAndDefaultsAppendedRole()
    {
        // Arrange
        var original = new ChatMessage(ChatRole.User, "Question") { MessageId = "input-1" };
        List<ChatMessage> messages = [original];
        var (before, _, _) = InputCodec.ToWire(messages);
        var after = (JsonObject)before.DeepClone();
        after["content"] = new JsonArray(InputCodec.MessageToWire(original), new JsonObject { ["content"] = "One more detail" });

        // Act
        InputCodec.WriteBack(messages, before, after);

        // Assert
        Assert.Collection(messages,
            item => Assert.Same(original, item),
            item =>
            {
                Assert.Equal(ChatRole.User, item.Role);
                Assert.Equal("One more detail", item.Text);
            });
        Assert.Equal("input-1", original.MessageId);
    }

    /// <summary>Invalid input patch shapes report a diagnostic without rewriting the native message.</summary>
    [Theory]
    [InlineData("""["replacement"]""", "input object target")]
    [InlineData("""{"role":null,"content":"replacement"}""", "changed the input role")]
    public void InputCodecRejectsIncompletePatchWithoutChangingMessage(string json, string diagnostic)
    {
        // Arrange
        var original = new ChatMessage(ChatRole.User, "Question");
        List<ChatMessage> messages = [original];
        var (before, _, _) = InputCodec.ToWire(messages);

        // Act
        var exception = Assert.Throws<AgentHooksWriteBackException>(() => InputCodec.WriteBack(messages, before, JsonNode.Parse(json)));

        // Assert
        Assert.Contains(diagnostic, exception.Message, StringComparison.Ordinal);
        Assert.Same(original, Assert.Single(messages));
        Assert.True(JsonNode.DeepEquals(before, InputCodec.ToWire(messages).Payload));
    }

    [Fact]
    public void ToolArgumentsCodecMergesOnlyChangedKeys()
    {
        // Arrange: a non-JSON-native original value that a faithful projection cannot
        // round-trip; the transform touches a different key.
        var opaque = new byte[] { 1, 2, 3 };
        var arguments = new AIFunctionArguments { ["location"] = "Paris", ["blob"] = opaque };
        var before = ToolArgumentsCodec.ToWire(arguments);
        var after = (JsonObject)before.DeepClone();
        after["location"] = "Berlin";

        // Act
        _ = ToolArgumentsCodec.WriteBack(arguments, before, after, out var merged);

        // Assert: only the changed key was taken from the wire; the untouched key keeps
        // its original native value by identity.
        Assert.NotNull(merged);
        Assert.Equal("Berlin", (merged!["location"] as JsonNode)?.GetValue<string>());
        Assert.Same(opaque, merged["blob"]);
    }

    [Fact]
    public void ToolArgumentsCodecUntouchedTargetIsANoOp()
    {
        // Arrange
        var arguments = new AIFunctionArguments { ["location"] = "Paris" };
        var before = ToolArgumentsCodec.ToWire(arguments);

        // Act
        _ = ToolArgumentsCodec.WriteBack(arguments, before, before.DeepClone(), out var merged);

        // Assert
        Assert.Null(merged);
    }

    /// <summary>A hook can edit a structured argument without mutating the caller's JSON or dropping an explicit null.</summary>
    [Fact]
    public void ToolArgumentsCodecIsolatesChangesToStructuredArguments()
    {
        // Arrange
        JsonObject filter = new() { ["category"] = "books" };
        AIFunctionArguments arguments = new() { ["filter"] = filter, ["limit"] = null };
        var before = ToolArgumentsCodec.ToWire(arguments);
        var after = (JsonObject)before.DeepClone();
        after["filter"] = new JsonObject { ["category"] = "music" };

        // Act
        _ = ToolArgumentsCodec.WriteBack(arguments, before, after, out var updated);

        // Assert
        Assert.NotNull(updated);
        Assert.True(before.ContainsKey("limit"));
        Assert.Null(before["limit"]);
        Assert.True(updated.ContainsKey("limit"));
        Assert.Null(updated["limit"]);
        Assert.True(JsonNode.DeepEquals(after["filter"], Assert.IsType<JsonObject>(updated["filter"])));
        Assert.Equal("books", filter["category"]?.GetValue<string>());
        Assert.Same(filter, arguments["filter"]);
        Assert.NotSame(filter, before["filter"]);
    }

    [Fact]
    public void ToolArgumentsCodecNonObjectTransformFailsClosed()
    {
        // Arrange
        var arguments = new AIFunctionArguments { ["location"] = "Paris" };
        var before = ToolArgumentsCodec.ToWire(arguments);

        // Act / Assert
        _ = Assert.Throws<AgentHooksWriteBackException>(
            () => ToolArgumentsCodec.WriteBack(arguments, before, JsonValue.Create("nope"), out _));
    }

    [Fact]
    public void MessageListWriteBackMatchesByIdentityNotPosition()
    {
        // Arrange: three originals; the transform removes the middle one.
        List<ChatMessage> originals =
        [
            new ChatMessage(ChatRole.User, "first"),
            new ChatMessage(ChatRole.User, "second"),
            new ChatMessage(ChatRole.User, "third"),
        ];
        List<JsonObject> before = [.. originals.Select(Wire.MessageToWire)];
        var after = new JsonArray(before[0].DeepClone(), before[2].DeepClone());

        // Act
        var result = Wire.WriteBackMessageList(originals, before, after, "test");

        // Assert: removal did not shift content onto the wrong original.
        Assert.Equal(2, result.Count);
        Assert.Same(originals[0], result[0]);
        Assert.Same(originals[2], result[1]);
        Assert.Equal("third", result[1].Text);
    }

    [Fact]
    public void ModelResponseCodecSurfacesHostedToolCallsInContent()
    {
        // Arrange: one host-executed call and one service-executed (informational) call.
        var hostCall = new FunctionCallContent("call-1", "local_tool", new Dictionary<string, object?>());
        var hostedCall = new FunctionCallContent("call-2", "hosted_tool", new Dictionary<string, object?>())
        {
            InformationalOnly = true,
        };
        var response = new ChatResponse(new ChatMessage(ChatRole.Assistant, [hostCall, hostedCall]));

        // Act
        var wire = ModelResponseCodec.ToWire(response);

        // Assert: the host-executed call rides tool_calls; the hosted call is part of
        // the response content, where it stays interceptable.
        var calls = Assert.IsType<JsonArray>(wire["tool_calls"]);
        Assert.Single(calls);
        Assert.Equal("local_tool", calls[0]?["name"]?.GetValue<string>());
        Assert.Contains("hosted_tool", wire["content"]?.ToJsonString(), StringComparison.Ordinal);
    }

    [Fact]
    public void ModelResponseCodecReconcilesToolCallsAndFinishReason()
    {
        // Arrange
        var unchanged = new FunctionCallContent("kept", "forecast");
        var updated = new FunctionCallContent("updated", "forecast", new Dictionary<string, object?> { ["city"] = "Paris" });
        var removed = new FunctionCallContent("removed", "forecast");
        var first = new ChatMessage(ChatRole.Assistant, [unchanged, updated]);
        var last = new ChatMessage(ChatRole.Assistant, [new TextContent("Checking"), removed]);
        var response = new ChatResponse([first, last]) { FinishReason = ChatFinishReason.Stop };
        var before = ModelResponseCodec.ToWire(response);
        var after = (JsonObject)before.DeepClone();
        after["finish_reason"] = ChatFinishReason.ToolCalls.Value;
        after["tool_calls"] = JsonNode.Parse("""
            [
                {"id":"kept","name":"forecast","args":{}},
                {"id":"updated","name":"forecast","args":{"city":"Berlin"}},
                {"id":"added","name":"current_time","args":{"timezone":null}}
            ]
            """);

        // Act
        bool changed = ModelResponseCodec.WriteBack(response, before, after);

        // Assert
        Assert.True(changed);
        Assert.Equal(ChatFinishReason.ToolCalls, response.FinishReason);
        Assert.Collection(response.Messages, item => Assert.Same(first, item), item => Assert.Same(last, item));
        Assert.Collection(first.Contents,
            item => Assert.Same(unchanged, item),
            item =>
            {
                var call = Assert.IsType<FunctionCallContent>(item);
                Assert.Equal("updated", call.CallId);
                Assert.Equal("Berlin", Assert.IsAssignableFrom<JsonNode>(call.Arguments!["city"]).GetValue<string>());
            });
        Assert.Collection(last.Contents,
            item => Assert.Equal("Checking", Assert.IsType<TextContent>(item).Text),
            item =>
            {
                var call = Assert.IsType<FunctionCallContent>(item);
                Assert.Equal("added", call.CallId);
                Assert.Equal("current_time", call.Name);
                Assert.Null(call.Arguments!["timezone"]);
            });
        Assert.True(JsonNode.DeepEquals(after, ModelResponseCodec.ToWire(response)));
    }

    /// <summary>A no-op response transform preserves the original message and its native contents.</summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void ModelResponseCodecUnchangedTransformPreservesResponse(bool omitTransform)
    {
        // Arrange
        var text = new TextContent("Original");
        var message = new ChatMessage(ChatRole.Assistant, [text]);
        var response = new ChatResponse(message) { FinishReason = ChatFinishReason.Stop };
        var before = ModelResponseCodec.ToWire(response);

        // Act
        bool changed = ModelResponseCodec.WriteBack(response, before, omitTransform ? null : before.DeepClone());

        // Assert
        Assert.False(changed);
        Assert.Same(message, Assert.Single(response.Messages));
        Assert.Same(text, Assert.Single(message.Contents));
        Assert.Equal(ChatFinishReason.Stop, response.FinishReason);
    }

    /// <summary>Renaming a tool call preserves its identifier, arguments, and unrelated message contents.</summary>
    [Fact]
    public void ModelResponseCodecRenamesToolCallWithoutReplacingOtherMessages()
    {
        // Arrange
        var other = new ChatMessage(ChatRole.Assistant, "Checking availability");
        var originalContents = other.Contents;
        var call = new FunctionCallContent("call-1", "lookup", new Dictionary<string, object?> { ["item"] = "notebook" });
        var response = new ChatResponse([other, new ChatMessage(ChatRole.Assistant, [call])]);
        var before = ModelResponseCodec.ToWire(response);
        var after = (JsonObject)before.DeepClone();
        var updated = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(after["tool_calls"])));
        updated["name"] = "check_inventory";

        // Act
        bool changed = ModelResponseCodec.WriteBack(response, before, after);

        // Assert
        Assert.True(changed);
        Assert.Same(other, response.Messages[0]);
        Assert.Same(originalContents, other.Contents);
        var renamed = Assert.IsType<FunctionCallContent>(Assert.Single(response.Messages[1].Contents));
        Assert.Equal("check_inventory", renamed.Name);
        Assert.Equal(call.CallId, renamed.CallId);
        Assert.True(JsonNode.DeepEquals(after, ModelResponseCodec.ToWire(response)));
    }

    [Fact]
    public void ModelResponseCodecCreatesAssistantMessageForToolOnlyResponse()
    {
        // Arrange
        var response = new ChatResponse();
        var before = ModelResponseCodec.ToWire(response);
        var after = (JsonObject)before.DeepClone();
        after["tool_calls"] = JsonNode.Parse("""[{"id":"call","name":"forecast","args":{}}]""");

        // Act
        bool changed = ModelResponseCodec.WriteBack(response, before, after);

        // Assert
        Assert.True(changed);
        var message = Assert.Single(response.Messages);
        Assert.Equal(ChatRole.Assistant, message.Role);
        Assert.Equal("call", Assert.IsType<FunctionCallContent>(Assert.Single(message.Contents)).CallId);
        Assert.True(JsonNode.DeepEquals(after, ModelResponseCodec.ToWire(response)));
    }

    [Theory]
    [InlineData(null)]
    [InlineData("Updated answer")]
    public void ModelResponseCodecRetainsToolCallsWhenVisibleContentChanges(string? text)
    {
        // Arrange
        var call = new FunctionCallContent("call", "forecast");
        var response = new ChatResponse(new ChatMessage(ChatRole.Assistant, [new TextContent("Original answer"), call]));
        var originalMessages = response.Messages;
        var before = ModelResponseCodec.ToWire(response);
        var after = (JsonObject)before.DeepClone();
        after["content"] = text;

        // Act
        bool changed = ModelResponseCodec.WriteBack(response, before, after);

        // Assert
        Assert.True(changed);
        Assert.Same(originalMessages, response.Messages);
        var message = Assert.Single(response.Messages);
        Assert.Equal(ChatRole.Assistant, message.Role);
        Assert.Same(call, Assert.Single(message.Contents.OfType<FunctionCallContent>()));
        Assert.True(JsonNode.DeepEquals(after, ModelResponseCodec.ToWire(response)));
    }

    /// <summary>Projection keeps wire arguments detached from mutable native JSON and handles circular application data.</summary>
    [Fact]
    public void ArgumentsToWire_DetachesJsonAndRepresentsCircularMetadata()
    {
        // Arrange
        JsonObject filter = new() { ["category"] = "books" };
        Dictionary<string, object?> circular = new();
        circular["parent"] = circular;
        Dictionary<string, object?> arguments = new()
        {
            ["filter"] = filter,
            ["metadata"] = circular,
        };

        // Act
        JsonObject projection = Wire.ArgumentsToWire(arguments);
        var projectedFilter = Assert.IsType<JsonObject>(projection["filter"]);
        projectedFilter["category"] = "stationery";

        // Assert
        Assert.Equal("books", filter["category"]?.GetValue<string>());
        Assert.Equal("System.Collections.Generic.Dictionary`2[System.String,System.Object]", projection["metadata"]?.GetValue<string>());
    }

    /// <summary>Structured response content retains explicit roles and defaults an omitted role to assistant.</summary>
    [Fact]
    public void ModelResponseCodecWritesBackStructuredContent()
    {
        // Arrange
        var response = new ChatResponse(new ChatMessage(ChatRole.Assistant, "Original"));
        var before = ModelResponseCodec.ToWire(response);
        var after = (JsonObject)before.DeepClone();
        after["content"] = JsonNode.Parse(
            """[{"role":"system","content":"Context"},{"content":"Replacement"}]""");

        // Act
        bool changed = ModelResponseCodec.WriteBack(response, before, after);

        // Assert
        Assert.True(changed);
        Assert.Collection(response.Messages,
            item =>
            {
                Assert.Equal(ChatRole.System, item.Role);
                Assert.Equal("Context", item.Text);
            },
            item =>
            {
                Assert.Equal(ChatRole.Assistant, item.Role);
                Assert.Equal("Replacement", item.Text);
            });
    }

    /// <summary>Malformed response updates leave the original text and finish reason untouched.</summary>
    [Theory]
    [InlineData("""["replacement"]""", "response object")]
    [InlineData("""{"content":"Original","tool_calls":[],"finish_reason":4}""", "finish_reason a string")]
    [InlineData("""{"content":false,"tool_calls":[],"finish_reason":"stop"}""", "unsupported content")]
    [InlineData("""{"content":[{"role":"assistant"}],"tool_calls":[],"finish_reason":"stop"}""", "without role/content")]
    public void ModelResponseCodecRejectsMalformedResponseUpdates(string json, string diagnostic)
    {
        // Arrange
        var original = new ChatMessage(ChatRole.Assistant, "Original");
        var response = new ChatResponse(original) { FinishReason = ChatFinishReason.Stop };
        var before = ModelResponseCodec.ToWire(response);
        var after = JsonNode.Parse(json);

        // Act
        var exception = Assert.Throws<AgentHooksWriteBackException>(() => ModelResponseCodec.WriteBack(response, before, after));

        // Assert
        Assert.Contains(diagnostic, exception.Message, StringComparison.Ordinal);
        Assert.Same(original, Assert.Single(response.Messages));
        Assert.True(JsonNode.DeepEquals(before, ModelResponseCodec.ToWire(response)));
    }

    [Theory]
    [InlineData(false, """{"output_token_count":0}""")]
    [InlineData(true, """{"input_token_count":12,"output_token_count":0,"total_token_count":12,"cached_tokens":5}""")]
    public void WireUsageIncludesReportedCountsOnly(bool includeMoreCounts, string expectedJson)
    {
        // Arrange
        var usage = new UsageDetails { OutputTokenCount = 0 };
        if (includeMoreCounts)
        {
            usage.InputTokenCount = 12;
            usage.TotalTokenCount = 12;
            usage.AdditionalCounts = new() { ["cached_tokens"] = 5 };
        }

        // Act
        var wire = Wire.UsageToWire(usage);

        // Assert
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(expectedJson), wire));
    }

    [Theory]
    [InlineData("""[{"id":"","name":"tool","args":{}}]""")] // empty id
    [InlineData("""[{"id":1,"name":"tool","args":{}}]""")] // non-string id
    [InlineData("""[{"name":"tool","args":{}}]""")] // missing id
    [InlineData("""[{"id":"c1","name":"","args":{}}]""")] // empty name
    [InlineData("""[{"id":"c1","args":{}}]""")] // missing name
    [InlineData("""[{"id":"c1","name":"tool"}]""")] // missing args
    [InlineData("""[{"id":"c1","name":"tool","args":"nope"}]""")] // non-object args
    [InlineData("""[{"id":"c1","name":"a","args":{}},{"id":"c1","name":"b","args":{}}]""")] // duplicate ids
    public void ToolCallTransformValidationFailsClosedOnMalformedShapes(string toolCallsJson)
    {
        // Arrange: a transform that adds/reshapes tool calls with an invalid shape must
        // fail closed instead of producing malformed native calls.
        var response = new ChatResponse(new ChatMessage(ChatRole.Assistant, "text"));
        var before = ModelResponseCodec.ToWire(response);
        var after = (JsonObject)before.DeepClone();
        after["tool_calls"] = JsonNode.Parse(toolCallsJson);

        // Act / Assert
        _ = Assert.Throws<AgentHooksWriteBackException>(() => ModelResponseCodec.WriteBack(response, before, after));
    }

    [Fact]
    public void MessageListWriteBackDefaultsMissingRoleToUserMatchingPython()
    {
        // Arrange: the merged Python codec defaults a missing per-message role to "user"
        // in message-list write-backs (str(item.get("role") or "user")); this port
        // mirrors that documented behavior exactly.
        List<ChatMessage> originals = [new ChatMessage(ChatRole.User, "original")];
        List<JsonObject> before = [.. originals.Select(Wire.MessageToWire)];
        var after = new JsonArray(new JsonObject { ["content"] = "rewritten" });

        // Act
        var result = Wire.WriteBackMessageList(originals, before, after, "test");

        // Assert: the role-less entry adopted the user default, so the original user
        // message was mutated in place rather than replaced.
        Assert.Same(originals[0], Assert.Single(result));
        Assert.Equal("rewritten", result[0].Text);
        Assert.Equal(ChatRole.User, result[0].Role);
    }

    [Fact]
    public void ResponseContentWriteBackDefaultsMissingRoleToAssistantMatchingPython()
    {
        // Arrange: the merged Python response codec defaults a missing role to
        // "assistant" (str(wire_message.get("role") or "assistant")); mirrored here.
        var response = new ChatResponse(new ChatMessage(ChatRole.Assistant, "original"));
        var before = ModelResponseCodec.ToWire(response);
        var after = (JsonObject)before.DeepClone();
        after["content"] = new JsonArray(new JsonObject { ["content"] = "rewritten" });

        // Act
        _ = ModelResponseCodec.WriteBack(response, before, after);

        // Assert
        var message = Assert.Single(response.Messages);
        Assert.Equal(ChatRole.Assistant, message.Role);
        Assert.Equal("rewritten", message.Text);
    }

    [Fact]
    public void ToolResultCodecUntouchedTargetKeepsOriginalIdentity()
    {
        // Arrange
        var original = new Dictionary<string, object?> { ["value"] = 42 };
        var wire = ToolResultCodec.ToWire(original);

        // Act
        var result = ToolResultCodec.WriteBack(original, wire, wire?.DeepClone());

        // Assert
        Assert.Same(original, result);
    }

    [Fact]
    public void ToolResultCodecPreservesTextContentWrappers()
    {
        // Arrange: the canonical single-text-content result shape.
        List<AIContent> original = [new TextContent("raw")];
        var wire = ToolResultCodec.ToWire(original);

        // Act
        var result = ToolResultCodec.WriteBack(original, wire, JsonValue.Create("clean"));

        // Assert
        var contents = Assert.IsType<List<AIContent>>(result);
        Assert.Equal("clean", Assert.IsType<TextContent>(contents[0]).Text);
    }

    /// <summary>A null tool result replacement clears the payload instead of implicitly retaining it.</summary>
    [Fact]
    public void ToolResultCodecAcceptsExplicitNullReplacement()
    {
        // Arrange
        List<AIContent> original = [new TextContent("Draft")];
        var before = ToolResultCodec.ToWire(original);

        // Act
        var result = ToolResultCodec.WriteBack(original, before, after: null);

        // Assert
        Assert.Null(result);
        Assert.Equal("Draft", Assert.IsType<TextContent>(Assert.Single(original)).Text);
    }

    [Fact]
    public void ToolResultCodecProjectsMultipleContentsInOrder()
    {
        // Arrange
        List<AIContent> original =
        [
            new TextContent("first"),
            new FunctionResultContent("call-1", JsonNode.Parse("""{"count":2}""")),
            new TextContent("last"),
        ];

        // Act
        var projected = ToolResultCodec.ToWire(original);

        // Assert
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""["first",{"count":2},"last"]"""), projected));
    }

    [Fact]
    public void ToolResultCodecWritesBackTextWithoutChangingTheNativeShape()
    {
        // Arrange
        var originalContent = new TextContent("raw");
        var after = JsonValue.Create("updated");

        // Act
        var stringResult = ToolResultCodec.WriteBack("raw", ToolResultCodec.ToWire("raw"), after);
        var contentResult = ToolResultCodec.WriteBack(originalContent, ToolResultCodec.ToWire(originalContent), after);

        // Assert
        Assert.Equal("updated", Assert.IsType<string>(stringResult));
        Assert.Equal("updated", Assert.IsType<TextContent>(contentResult).Text);
        Assert.Equal("raw", originalContent.Text);
    }

    [Fact]
    public void OutputCodecUntouchedTargetIsANoOp()
    {
        // Arrange
        var message = new ChatMessage(ChatRole.Assistant, "answer");
        var response = new AgentResponse(message);
        var before = OutputCodec.ToWire(response);

        // Act
        bool changed = OutputCodec.WriteBack(response, before, new JsonObject { ["content"] = before?.DeepClone() });

        // Assert
        Assert.False(changed);
        Assert.Same(message, response.Messages.Single());
    }

    /// <summary>A text transform keeps the original response message and its metadata.</summary>
    [Fact]
    public void OutputCodecReplacesSingleMessageTextInPlace()
    {
        // Arrange
        var message = new ChatMessage(ChatRole.Assistant, "draft") { MessageId = "answer-1" };
        var response = new AgentResponse(message);
        var before = OutputCodec.ToWire(response);

        // Act
        bool changed = OutputCodec.WriteBack(response, before, new JsonObject { ["content"] = "final" });

        // Assert
        Assert.True(changed);
        Assert.Same(message, Assert.Single(response.Messages));
        Assert.Equal("answer-1", message.MessageId);
        Assert.Equal("final", message.Text);
    }

    /// <summary>A hook can replace multiple draft messages with a single formatted answer.</summary>
    [Fact]
    public void OutputCodecReplacesMultipleMessagesWithAssistantText()
    {
        // Arrange
        var first = new ChatMessage(ChatRole.Assistant, "first");
        var second = new ChatMessage(ChatRole.Assistant, "second");
        var response = new AgentResponse([first, second]);
        var before = Assert.IsType<JsonArray>(OutputCodec.ToWire(response));

        // Act
        bool changed = OutputCodec.WriteBack(response, before, new JsonObject { ["content"] = "first and second" });

        // Assert
        Assert.True(changed);
        var answer = Assert.Single(response.Messages);
        Assert.Equal(ChatRole.Assistant, answer.Role);
        Assert.Equal("first and second", answer.Text);
        Assert.NotSame(first, answer);
        Assert.NotSame(second, answer);
    }

    /// <summary>Missing hook output leaves the response alone; explicit null content clears it.</summary>
    [Fact]
    public void OutputCodecDistinguishesMissingOutputFromNullContent()
    {
        // Arrange
        var response = new AgentResponse(new ChatMessage(ChatRole.Assistant, "draft"));
        var before = OutputCodec.ToWire(response);

        // Act
        bool missingChanged = OutputCodec.WriteBack(response, before, after: null);
        var retained = Assert.Single(response.Messages);
        bool cleared = OutputCodec.WriteBack(response, before, new JsonObject { ["content"] = null });

        // Assert
        Assert.False(missingChanged);
        Assert.Equal("draft", retained.Text);
        Assert.True(cleared);
        Assert.Empty(response.Messages);
    }

    /// <summary>A structured output rewrite preserves unchanged messages and edits matching messages in place.</summary>
    [Fact]
    public void OutputCodecReconcilesStructuredMessagesWithoutLosingTheirIdentity()
    {
        // Arrange
        var first = new ChatMessage(ChatRole.Assistant, "Draft title") { MessageId = "title" };
        var second = new ChatMessage(ChatRole.Assistant, "Draft paragraph") { MessageId = "paragraph" };
        var response = new AgentResponse([first, second]);
        var before = Assert.IsType<JsonArray>(OutputCodec.ToWire(response));
        var after = new JsonObject
        {
            ["content"] = new JsonArray(
                new JsonObject { ["role"] = "assistant", ["content"] = "Final title" },
                before[1]?.DeepClone(),
                new JsonObject { ["role"] = "assistant", ["content"] = "Conclusion" })
        };

        // Act
        bool changed = OutputCodec.WriteBack(response, before, after);

        // Assert
        Assert.True(changed);
        Assert.Collection(response.Messages,
            message =>
            {
                Assert.Same(first, message);
                Assert.Equal("title", message.MessageId);
                Assert.Equal("Final title", message.Text);
            },
            message =>
            {
                Assert.Same(second, message);
                Assert.Equal("Draft paragraph", message.Text);
            },
            message =>
            {
                Assert.Equal(ChatRole.Assistant, message.Role);
                Assert.Equal("Conclusion", message.Text);
            });
    }

    [Fact]
    public void OutputCodecUnsupportedTransformFailsClosed()
    {
        // Arrange
        var response = new AgentResponse(new ChatMessage(ChatRole.Assistant, "answer"));
        var before = OutputCodec.ToWire(response);

        // Act / Assert: a non-object output target cannot be written back.
        _ = Assert.Throws<AgentHooksWriteBackException>(
            () => OutputCodec.WriteBack(response, before, JsonValue.Create(42)));
    }

    [Fact]
    public void WireToContentsDecodesRichContentAndFailsClosedOnGarbage()
    {
        // Arrange
        var text = Wire.WireToContents(JsonValue.Create("plain"), "test");

        // Assert: strings decode as text content.
        Assert.Equal("plain", Assert.IsType<TextContent>(Assert.Single(text)).Text);

        // Assert: a round-tripped rich content object decodes back to its type.
        var image = new DataContent(new byte[] { 1, 2, 3 }, "image/png");
        var projected = Wire.ContentsToWire([new TextContent("t"), image]);
        var decoded = Wire.WireToContents(projected, "test");
        Assert.Equal(2, decoded.Count);
        _ = Assert.IsType<DataContent>(decoded[1]);

        // Assert: an unsupported item fails closed instead of being dropped.
        _ = Assert.Throws<AgentHooksWriteBackException>(
            () => Wire.WireToContents(new JsonArray(new JsonObject { ["no_type"] = "x" }), "test"));
    }

    /// <summary>A hook that returns an unknown content type gets a codec diagnostic, not a serializer exception.</summary>
    [Fact]
    public void WireToContentsReportsUnknownRichContentType()
    {
        // Arrange
        var value = new JsonObject { ["$type"] = "unrecognized-content" };

        // Act
        var error = Assert.Throws<AgentHooksWriteBackException>(() => Wire.WireToContents(value, "output"));

        // Assert
        Assert.Contains("output", error.Message, StringComparison.Ordinal);
        Assert.Contains("undecodable content item", error.Message, StringComparison.Ordinal);
    }

    /// <summary>Missing usage and a provider reporting zero tokens remain distinct in the hook projection.</summary>
    [Fact]
    public void WireUsageDistinguishesUnreportedFromZeroCounts()
    {
        // Arrange
        var noCounts = new UsageDetails();
        var zero = new UsageDetails { TotalTokenCount = 0 };

        // Act
        var unknown = Wire.UsageToWire(noCounts);
        var reported = Wire.UsageToWire(zero);

        // Assert
        Assert.Null(unknown);
        Assert.NotNull(reported);
        var count = Assert.Single(reported);
        Assert.Equal("total_token_count", count.Key);
        Assert.Equal(0L, Assert.IsType<JsonValue>(count.Value, exactMatch: false).GetValue<long>());
    }
}
