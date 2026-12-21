// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Tests for <see cref="FoundryEvalConverter"/>.
/// </summary>
public sealed class FoundryEvalConverterTests
{
    // ---------------------------------------------------------------
    // ResolveEvaluator tests
    // ---------------------------------------------------------------

    [Fact]
    public void ResolveEvaluator_QualityShortNames_ResolvesToBuiltin()
    {
        Assert.Equal("builtin.relevance", FoundryEvalConverter.ResolveEvaluator("relevance"));
        Assert.Equal("builtin.coherence", FoundryEvalConverter.ResolveEvaluator("coherence"));
    }

    [Fact]
    public void ResolveEvaluator_FullyQualifiedName_ReturnsSame()
    {
        Assert.Equal("builtin.relevance", FoundryEvalConverter.ResolveEvaluator("builtin.relevance"));
    }

    [Fact]
    public void ResolveEvaluator_UnknownName_ThrowsArgumentException()
    {
        var ex = Assert.Throws<ArgumentException>(
            () => FoundryEvalConverter.ResolveEvaluator("gobblygook"));
        Assert.Contains("gobblygook", ex.Message);
    }

    [Fact]
    public void ResolveEvaluator_AgentEvaluators_ResolveCorrectly()
    {
        Assert.Equal("builtin.intent_resolution", FoundryEvalConverter.ResolveEvaluator("intent_resolution"));
        Assert.Equal("builtin.tool_call_accuracy", FoundryEvalConverter.ResolveEvaluator("tool_call_accuracy"));
    }
    // ---------------------------------------------------------------
    // FoundryEvalConverter.ConvertMessage tests
    // ---------------------------------------------------------------

    [Fact]
    public void ConvertMessage_PlainText_ProducesTextContent()
    {
        var msg = new ChatMessage(ChatRole.User, "Hello world");
        var output = FoundryEvalConverter.ConvertMessage(msg);

        Assert.Single(output);
        Assert.Equal("user", output[0].Role);
        var text = Assert.IsType<WireTextContent>(Assert.Single(output[0].Content));
        Assert.Equal("Hello world", text.Text);
    }

    [Fact]
    public void ConvertMessage_ImageUri_ProducesInputImage()
    {
        var msg = new ChatMessage(ChatRole.User,
        [
            new UriContent(new Uri("https://example.com/img.png"), "image/png"),
        ]);
        var output = FoundryEvalConverter.ConvertMessage(msg);

        Assert.Single(output);
        Assert.IsType<WireImageContent>(Assert.Single(output[0].Content));
    }

    [Fact]
    public void ConvertMessage_FunctionCall_ProducesToolCallContent()
    {
        var msg = new ChatMessage(ChatRole.Assistant,
        [
            new FunctionCallContent("c1", "get_weather", new Dictionary<string, object?> { ["city"] = "Seattle" }),
        ]);
        var output = FoundryEvalConverter.ConvertMessage(msg);

        Assert.Single(output);
        var toolCall = Assert.IsType<WireToolCallContent>(Assert.Single(output[0].Content));
        Assert.Equal("c1", toolCall.ToolCallId);
        Assert.Equal("get_weather", toolCall.Name);
    }

    [Fact]
    public void ConvertMessage_FunctionCallWithoutArguments_OmitsArguments()
    {
        var msg = new ChatMessage(ChatRole.Assistant,
        [
            new FunctionCallContent("c1", "list_items"),
        ]);
        var output = FoundryEvalConverter.ConvertMessage(msg);

        var toolCall = Assert.IsType<WireToolCallContent>(Assert.Single(output[0].Content));
        Assert.Null(toolCall.Arguments);
    }

    [Fact]
    public void ConvertMessage_FunctionResults_FanOutToSeparateMessages()
    {
        var msg = new ChatMessage(ChatRole.Tool,
        [
            new FunctionResultContent("c1", "72F sunny"),
            new FunctionResultContent("c2", "Paris 68F"),
        ]);
        var output = FoundryEvalConverter.ConvertMessage(msg);

        Assert.Equal(2, output.Count);
        Assert.All(output, m => Assert.Equal("tool", m.Role));
        Assert.Equal("c1", output[0].ToolCallId);
        Assert.Equal("c2", output[1].ToolCallId);
    }

    [Fact]
    public void ConvertMessage_EmptyContent_ProducesEmptyTextFallback()
    {
        var msg = new ChatMessage(ChatRole.Assistant, Array.Empty<AIContent>());
        var output = FoundryEvalConverter.ConvertMessage(msg);

        Assert.Single(output);
        var text = Assert.IsType<WireTextContent>(Assert.Single(output[0].Content));
        Assert.Equal(string.Empty, text.Text);
    }

    /// <summary>Unsupported attachments are not emitted as images and supported text remains intact.</summary>
    [Fact]
    public void ConvertMessage_OmitsNonImageAttachmentsAndEmptyText()
    {
        // Arrange
        byte[] bytes = [1, 2];
        var message = new ChatMessage(ChatRole.User,
        [
            new TextContent(string.Empty),
            new UriContent(new Uri("https://example.test/notes.txt"), "text/plain"),
            new DataContent(bytes, "application/octet-stream"),
            new TextContent("Summarize the note")
        ]);

        // Act
        var output = FoundryEvalConverter.ConvertMessage(message);

        // Assert
        var projected = Assert.Single(output);
        Assert.Equal("user", projected.Role);
        Assert.Equal("Summarize the note", Assert.IsType<WireTextContent>(Assert.Single(projected.Content)).Text);
    }

    /// <summary>Tool results take precedence over message text and keep their correlation identifiers.</summary>
    [Fact]
    public void ConvertMessage_ToolResultsOverrideTextAndNormalizeEmptyResult()
    {
        // Arrange
        var message = new ChatMessage(ChatRole.Assistant,
        [
            new TextContent("Looking up the title"),
            new FunctionResultContent("call_title", null),
            new FunctionResultContent("call_page", "Page 1")
        ]);

        // Act
        var output = FoundryEvalConverter.ConvertMessage(message);

        // Assert
        Assert.Collection(output,
            item => AssertResult(item, "call_title", string.Empty),
            item => AssertResult(item, "call_page", "Page 1"));

        static void AssertResult(WireMessage item, string id, string text)
        {
            Assert.Equal("tool", item.Role);
            Assert.Equal(id, item.ToolCallId);
            JsonElement toolResult = Assert.IsType<WireToolResultContent>(Assert.Single(item.Content)).ToolResult;
            Assert.Equal(JsonValueKind.String, toolResult.ValueKind);
            Assert.Equal(text, toolResult.GetString());
        }
    }

    [Fact]
    public void ConvertMessage_MixedContent_ProducesAllContentTypes()
    {
        var msg = new ChatMessage(ChatRole.User,
        [
            new TextContent("Describe this"),
            new UriContent(new Uri("https://example.com/img.png"), "image/png"),
        ]);
        var output = FoundryEvalConverter.ConvertMessage(msg);

        Assert.Single(output);
        Assert.Equal(2, output[0].Content.Count);
        Assert.IsType<WireTextContent>(output[0].Content[0]);
        Assert.IsType<WireImageContent>(output[0].Content[1]);
    }

    // ---------------------------------------------------------------
    // FoundryEvalConverter.ConvertEvalItem tests
    // ---------------------------------------------------------------

    [Fact]
    public void ConvertEvalItem_BasicItem_HasQueryAndResponse()
    {
        var item = new EvalItem(query: "What is AI?", response: "Artificial Intelligence.");
        var payload = FoundryEvalConverter.ConvertEvalItem(item);

        Assert.Equal("What is AI?", payload.Query);
        Assert.Equal("Artificial Intelligence.", payload.Response);
        Assert.NotNull(payload.QueryMessages);
        Assert.NotNull(payload.ResponseMessages);
    }

    [Fact]
    public void ConvertEvalItem_WithContext_IncludesContextField()
    {
        var item = new EvalItem(query: "q", response: "r")
        {
            Context = "Some grounding context",
        };
        var payload = FoundryEvalConverter.ConvertEvalItem(item);

        Assert.Equal("Some grounding context", payload.Context);
    }

    [Fact]
    public void ConvertEvalItem_WithoutContext_OmitsContextField()
    {
        var item = new EvalItem(query: "q", response: "r");
        var payload = FoundryEvalConverter.ConvertEvalItem(item);

        Assert.Null(payload.Context);
    }

    [Fact]
    public void ConvertEvalItem_WithExpectedOutput_PopulatesGroundTruth()
    {
        // Arrange
        var item = new EvalItem(query: "q", response: "r")
        {
            ExpectedOutput = "the golden answer",
        };

        // Act
        var payload = FoundryEvalConverter.ConvertEvalItem(item);

        // Assert
        Assert.Equal("the golden answer", payload.GroundTruth);
    }

    [Fact]
    public void ConvertEvalItem_WithoutExpectedOutput_OmitsGroundTruth()
    {
        // Arrange
        var item = new EvalItem(query: "q", response: "r");

        // Act
        var payload = FoundryEvalConverter.ConvertEvalItem(item);

        // Assert
        Assert.Null(payload.GroundTruth);
    }

    // ---------------------------------------------------------------
    // FoundryEvalConverter.BuildTestingCriteria tests
    // ---------------------------------------------------------------

    [Fact]
    public void BuildTestingCriteria_QualityEvaluator_UsesStringDataMapping()
    {
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            ["relevance"], "gpt-4o-mini", includeDataMapping: true);

        Assert.Single(criteria);
        var entry = criteria[0];
        Assert.Equal("azure_ai_evaluator", entry.Type);
        Assert.Equal("builtin.relevance", entry.EvaluatorName);

        Assert.NotNull(entry.DataMapping);
        var mapping = entry.DataMapping;
        Assert.Equal("{{item.query}}", mapping["query"]);
        Assert.Equal("{{item.response}}", mapping["response"]);
    }

    [Fact]
    public void BuildTestingCriteria_AgentEvaluator_UsesConversationArrayMapping()
    {
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            ["intent_resolution"], "gpt-4o-mini", includeDataMapping: true);

        Assert.Single(criteria);
        var mapping = criteria[0].DataMapping;
        Assert.NotNull(mapping);
        Assert.Equal("{{item.query_messages}}", mapping["query"]);
        Assert.Equal("{{item.response_messages}}", mapping["response"]);
    }

    [Fact]
    public void BuildTestingCriteria_ToolEvaluator_IncludesToolDefinitions()
    {
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            ["tool_call_accuracy"], "gpt-4o-mini", includeDataMapping: true, includeToolDefinitions: true);

        Assert.Single(criteria);
        var mapping = criteria[0].DataMapping;
        Assert.NotNull(mapping);
        Assert.True(mapping.ContainsKey("tool_definitions"));
        Assert.Equal("{{item.tool_definitions}}", mapping["tool_definitions"]);
    }

    [Theory]
    [InlineData("intent_resolution")]
    [InlineData("task_adherence")]
    [InlineData("task_completion")]
    [InlineData("task_navigation_efficiency")]
    public void BuildTestingCriteria_AgentToolEvaluator_IncludesToolDefinitions(string evaluator)
    {
        // Arrange
        // Act
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            [evaluator], "gpt-4o-mini", includeDataMapping: true, includeToolDefinitions: true);

        // Assert
        Assert.Single(criteria);
        var mapping = criteria[0].DataMapping;
        Assert.NotNull(mapping);
        Assert.True(mapping.TryGetValue("tool_definitions", out var toolDefinitions));
        Assert.Equal("{{item.tool_definitions}}", toolDefinitions);
    }

    [Fact]
    public void BuildTestingCriteria_GroundednessEvaluator_IncludesContext()
    {
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            ["groundedness"], "gpt-4o-mini", includeDataMapping: true);

        Assert.Single(criteria);
        var mapping = criteria[0].DataMapping;
        Assert.NotNull(mapping);
        Assert.True(mapping.ContainsKey("context"));
        Assert.Equal("{{item.context}}", mapping["context"]);
    }

    [Fact]
    public void BuildTestingCriteria_SimilarityEvaluator_IncludesGroundTruth()
    {
        // Act
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            ["similarity"], "gpt-4o-mini", includeDataMapping: true);

        // Assert
        Assert.Single(criteria);
        Assert.Equal("builtin.similarity", criteria[0].EvaluatorName);
        var mapping = criteria[0].DataMapping;
        Assert.NotNull(mapping);
        Assert.True(mapping.ContainsKey("ground_truth"));
        Assert.Equal("{{item.ground_truth}}", mapping["ground_truth"]);
    }

    [Fact]
    public void BuildTestingCriteria_NonGroundTruthEvaluator_OmitsGroundTruth()
    {
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            ["relevance"], "gpt-4o-mini", includeDataMapping: true);

        var mapping = criteria[0].DataMapping;
        Assert.NotNull(mapping);
        Assert.False(mapping.ContainsKey("ground_truth"));
    }

    [Fact]
    public void BuildTestingCriteria_WithoutDataMapping_OmitsMappingField()
    {
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            ["relevance"], "gpt-4o-mini", includeDataMapping: false);

        Assert.Single(criteria);
        Assert.Null(criteria[0].DataMapping);
    }

    [Fact]
    public void BuildTestingCriteria_WithRubricRef_EmitsAzureAiEvaluatorWithVersion()
    {
        var rubric = new GeneratedEvaluatorRef("policy-rubric", Version: "3", DisplayName: "Policy");
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            [rubric], "gpt-4o-mini", includeDataMapping: true);

        Assert.Single(criteria);
        var entry = criteria[0];
        Assert.Equal("azure_ai_evaluator", entry.Type);
        Assert.Equal("Policy", entry.Name);
        Assert.Equal("policy-rubric", entry.EvaluatorName);
        Assert.Equal("3", entry.EvaluatorVersion);
        Assert.Equal("gpt-4o-mini", entry.InitializationParameters.DeploymentName);

        var mapping = entry.DataMapping;
        Assert.NotNull(mapping);
        Assert.Equal("{{item.query_messages}}", mapping["query"]);
        Assert.Equal("{{item.response_messages}}", mapping["response"]);
        Assert.False(mapping.ContainsKey("tool_definitions"));
    }

    [Fact]
    public void BuildTestingCriteria_WithVersionlessRubricRef_OmitsVersionField()
    {
        var rubric = GeneratedEvaluatorRef.Latest("policy-rubric");
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            [rubric], "gpt-4o-mini", includeDataMapping: false);

        Assert.Single(criteria);
        var entry = criteria[0];
        Assert.Equal("policy-rubric", entry.Name); // falls back to Name when DisplayName is null
        Assert.Equal("policy-rubric", entry.EvaluatorName);
        Assert.Null(entry.EvaluatorVersion);
        Assert.Null(entry.DataMapping);
    }

    [Fact]
    public void BuildTestingCriteria_RubricRefWithTools_IncludesToolDefinitions()
    {
        var rubric = new GeneratedEvaluatorRef("tool-aware-rubric", Version: "1");
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            [rubric], "gpt-4o-mini", includeDataMapping: true, includeToolDefinitions: true);

        Assert.Single(criteria);
        var mapping = criteria[0].DataMapping;
        Assert.NotNull(mapping);
        Assert.True(mapping.ContainsKey("tool_definitions"));
        Assert.Equal("{{item.tool_definitions}}", mapping["tool_definitions"]);
    }

    [Fact]
    public void BuildTestingCriteria_MixedSpecs_PreservesOrder()
    {
        var rubric = new GeneratedEvaluatorRef("policy-rubric", Version: "2");
        var criteria = FoundryEvalConverter.BuildTestingCriteria(
            ["relevance", rubric, "coherence"], "gpt-4o-mini", includeDataMapping: false);

        Assert.Equal(3, criteria.Count);
        Assert.Equal("builtin.relevance", criteria[0].EvaluatorName);
        Assert.Equal("policy-rubric", criteria[1].EvaluatorName);
        Assert.Equal("2", criteria[1].EvaluatorVersion);
        Assert.Equal("builtin.coherence", criteria[2].EvaluatorName);
    }

    // ---------------------------------------------------------------
    // FoundryEvalConverter.BuildItemSchema tests
    // ---------------------------------------------------------------

    [Fact]
    public void BuildItemSchema_Default_HasQueryResponseAndConversationFields()
    {
        var schema = FoundryEvalConverter.BuildItemSchema();

        Assert.True(schema.Properties.ContainsKey("query"));
        Assert.True(schema.Properties.ContainsKey("response"));
        Assert.True(schema.Properties.ContainsKey("query_messages"));
        Assert.True(schema.Properties.ContainsKey("response_messages"));
        Assert.False(schema.Properties.ContainsKey("context"));
        Assert.False(schema.Properties.ContainsKey("tool_definitions"));
    }

    [Fact]
    public void BuildItemSchema_WithContext_IncludesContextProperty()
    {
        var schema = FoundryEvalConverter.BuildItemSchema(hasContext: true);

        Assert.True(schema.Properties.ContainsKey("context"));
    }

    [Fact]
    public void BuildItemSchema_WithTools_IncludesToolDefinitionsProperty()
    {
        var schema = FoundryEvalConverter.BuildItemSchema(hasTools: true);

        Assert.True(schema.Properties.ContainsKey("tool_definitions"));
    }

    [Fact]
    public void BuildItemSchema_WithGroundTruth_IncludesGroundTruthProperty()
    {
        // Act
        var schema = FoundryEvalConverter.BuildItemSchema(hasGroundTruth: true);

        // Assert
        Assert.True(schema.Properties.ContainsKey("ground_truth"));
        Assert.Equal("string", schema.Properties["ground_truth"].Type);
    }

    [Fact]
    public void BuildItemSchema_WithoutGroundTruth_OmitsGroundTruthProperty()
    {
        var schema = FoundryEvalConverter.BuildItemSchema();

        Assert.False(schema.Properties.ContainsKey("ground_truth"));
    }

    // ---------------------------------------------------------------
    // FoundryEvalConverter.FindMissingGroundTruthEvaluators tests
    // ---------------------------------------------------------------

    [Fact]
    public void FindMissingGroundTruthEvaluators_NoGroundTruth_ReturnsSimilarity()
    {
        // Act
        var missing = FoundryEvalConverter.FindMissingGroundTruthEvaluators(
            ["similarity", "relevance"], hasGroundTruth: false);

        // Assert
        Assert.Single(missing);
        Assert.Equal("similarity", missing[0]);
    }

    [Fact]
    public void FindMissingGroundTruthEvaluators_HasGroundTruth_ReturnsEmpty()
    {
        var missing = FoundryEvalConverter.FindMissingGroundTruthEvaluators(
            ["similarity"], hasGroundTruth: true);

        Assert.Empty(missing);
    }

    [Fact]
    public void FindMissingGroundTruthEvaluators_NoGroundTruthEvaluators_ReturnsEmpty()
    {
        var missing = FoundryEvalConverter.FindMissingGroundTruthEvaluators(
            ["relevance", "coherence"], hasGroundTruth: false);

        Assert.Empty(missing);
    }

    [Fact]
    public void FindMissingGroundTruthEvaluators_IgnoresRubricRefs()
    {
        // Rubric refs are not ground-truth–dependent and must be skipped even when
        // no items carry ExpectedOutput.
        var rubric = new GeneratedEvaluatorRef("policy-rubric", Version: "1");
        var missing = FoundryEvalConverter.FindMissingGroundTruthEvaluators(
            [rubric, "relevance"], hasGroundTruth: false);

        Assert.Empty(missing);
    }

    // ---------------------------------------------------------------
    // FoundryEvalConverter.ConvertMessage DataContent test
    // ---------------------------------------------------------------

    [Fact]
    public void ConvertMessage_DataContent_ProducesInputImage()
    {
        var imageBytes = new byte[] { 0x89, 0x50, 0x4E, 0x47 }; // PNG magic bytes
        var msg = new ChatMessage(ChatRole.User,
        [
            new TextContent("Describe this image"),
            new DataContent(imageBytes, "image/png"),
        ]);

        var output = FoundryEvalConverter.ConvertMessage(msg);

        Assert.Single(output);
        Assert.Equal(2, output[0].Content.Count);
        var text = Assert.IsType<WireTextContent>(output[0].Content[0]);
        Assert.Equal("Describe this image", text.Text);
        var image = Assert.IsType<WireImageContent>(output[0].Content[1]);
        Assert.Contains("data:image/png;base64,", image.ImageUrl);
    }

    [Fact]
    public void ConvertMessage_ToolResultVariants_SerializeToJsonElements()
    {
        // Arrange
        using var jsonDoc = JsonDocument.Parse("""{"status":"ok"}""");
        var readOnlyResult = new ReadOnlyMap(new Dictionary<string, object?> { ["region"] = "westus" });
        var message = new ChatMessage(ChatRole.Tool,
        [
            new FunctionResultContent("c_element", jsonDoc.RootElement.Clone()),
            new FunctionResultContent("c_undefined", default(JsonElement)),
            new FunctionResultContent("c_readonly", readOnlyResult),
            new FunctionResultContent("c_number", 42),
        ]);

        // Act
        var output = FoundryEvalConverter.ConvertMessage(message);
        JsonElement nullElement = FoundryEvalJsonUtilities.SerializeToolResultToElement(null);

        // Assert
        Assert.Equal(4, output.Count);
        Assert.Equal("ok", Assert.IsType<WireToolResultContent>(Assert.Single(output[0].Content)).ToolResult.GetProperty("status").GetString());
        Assert.Equal(string.Empty, Assert.IsType<WireToolResultContent>(Assert.Single(output[1].Content)).ToolResult.GetString());
        Assert.Equal("westus", Assert.IsType<WireToolResultContent>(Assert.Single(output[2].Content)).ToolResult.GetProperty("region").GetString());
        Assert.Equal(42, Assert.IsType<WireToolResultContent>(Assert.Single(output[3].Content)).ToolResult.GetInt32());
        Assert.Equal(JsonValueKind.String, nullElement.ValueKind);
        Assert.Equal(string.Empty, nullElement.GetString());
    }

    [Fact]
    public void ConvertMessage_PolymorphicAIContentAndJsonValueResults_PreserveDiscriminatorAndSerialize()
    {
        // Arrange
        AIContent[] multiBlock = [new TextContent("first"), new TextContent("second")];
        var contentList = new List<AIContent> { new TextContent("listed") };
        TextContent[] textArray = [new TextContent("typed")];
        var message = new ChatMessage(ChatRole.Tool,
        [
            new FunctionResultContent("c_single", new TextContent("solo")),
            new FunctionResultContent("c_array", multiBlock),
            new FunctionResultContent("c_list", contentList),
            new FunctionResultContent("c_text_array", textArray),
            new FunctionResultContent("c_jv_str", System.Text.Json.Nodes.JsonValue.Create("hello")),
            new FunctionResultContent("c_jv_int", System.Text.Json.Nodes.JsonValue.Create(42)),
            new FunctionResultContent("c_jv_parsed", System.Text.Json.Nodes.JsonNode.Parse("\"parsed\"")),
        ]);

        // Act
        var output = FoundryEvalConverter.ConvertMessage(message);

        // Assert
        Assert.Equal(7, output.Count);
        JsonElement single = Assert.IsType<WireToolResultContent>(Assert.Single(output[0].Content)).ToolResult;
        Assert.Equal("text", single.GetProperty("$type").GetString());
        Assert.Equal("solo", single.GetProperty("text").GetString());

        JsonElement array = Assert.IsType<WireToolResultContent>(Assert.Single(output[1].Content)).ToolResult;
        Assert.Equal(2, array.GetArrayLength());
        Assert.Equal("text", array[0].GetProperty("$type").GetString());
        Assert.Equal("first", array[0].GetProperty("text").GetString());

        JsonElement list = Assert.IsType<WireToolResultContent>(Assert.Single(output[2].Content)).ToolResult;
        Assert.Equal("listed", list[0].GetProperty("text").GetString());

        JsonElement typed = Assert.IsType<WireToolResultContent>(Assert.Single(output[3].Content)).ToolResult;
        Assert.Equal("typed", typed[0].GetProperty("text").GetString());

        Assert.Equal("hello", Assert.IsType<WireToolResultContent>(Assert.Single(output[4].Content)).ToolResult.GetString());
        Assert.Equal(42, Assert.IsType<WireToolResultContent>(Assert.Single(output[5].Content)).ToolResult.GetInt32());
        Assert.Equal("parsed", Assert.IsType<WireToolResultContent>(Assert.Single(output[6].Content)).ToolResult.GetString());
    }

    [Fact]
    public void ConvertMessage_NestedBclDictionariesAndCommonTypes_SerializeWithoutAmbiguity()
    {
        // Arrange
        var timestamp = new DateTimeOffset(2026, 12, 14, 10, 30, 0, TimeSpan.Zero);
        var args = new Dictionary<string, object?>
        {
            ["ro"] = new System.Collections.ObjectModel.ReadOnlyDictionary<string, object?>(new Dictionary<string, object?> { ["a"] = 1 }),
            ["concurrent"] = new System.Collections.Concurrent.ConcurrentDictionary<string, object?>(new Dictionary<string, object?> { ["b"] = true }),
            ["immutable"] = System.Collections.Immutable.ImmutableDictionary<string, object?>.Empty.Add("c", "ok"),
            ["sorted"] = new SortedDictionary<string, object?> { ["d"] = 2.5 },
            ["str_map"] = new Dictionary<string, string> { ["k"] = "v" },
            ["ro_list"] = new System.Collections.ObjectModel.ReadOnlyCollection<object?>(new List<object?> { "p", 5 }),
            ["obj_array"] = new object?[] { "x", true },
            ["str_set"] = new HashSet<string> { "tag" },
            ["str_array"] = new[] { "a", "b" },
            ["timestamp"] = timestamp,
        };
        var callMsg = new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "run", args)]);
        var resultMsg = new ChatMessage(ChatRole.Tool,
        [
            new FunctionResultContent("c1", new HashSet<string> { "done" }),
            new FunctionResultContent("c2", timestamp),
        ]);

        // Act
        var callOutput = FoundryEvalConverter.ConvertMessage(callMsg);
        var resultOutput = FoundryEvalConverter.ConvertMessage(resultMsg);

        // Assert
        JsonElement wireArgs = Assert.IsType<WireToolCallContent>(Assert.Single(Assert.Single(callOutput).Content)).Arguments!.Value;
        Assert.Equal(1, wireArgs.GetProperty("ro").GetProperty("a").GetInt32());
        Assert.True(wireArgs.GetProperty("concurrent").GetProperty("b").GetBoolean());
        Assert.Equal("ok", wireArgs.GetProperty("immutable").GetProperty("c").GetString());
        Assert.Equal(2.5, wireArgs.GetProperty("sorted").GetProperty("d").GetDouble());
        Assert.Equal("v", wireArgs.GetProperty("str_map").GetProperty("k").GetString());
        Assert.Equal(2, wireArgs.GetProperty("ro_list").GetArrayLength());
        Assert.Equal("x", wireArgs.GetProperty("obj_array")[0].GetString());
        Assert.Equal("tag", Assert.Single(wireArgs.GetProperty("str_set").EnumerateArray()).GetString());
        Assert.Equal(2, wireArgs.GetProperty("str_array").GetArrayLength());
        Assert.Equal(timestamp, wireArgs.GetProperty("timestamp").GetDateTimeOffset());

        Assert.Equal("done", Assert.Single(Assert.IsType<WireToolResultContent>(Assert.Single(resultOutput[0].Content)).ToolResult.EnumerateArray()).GetString());
        Assert.Equal(timestamp, Assert.IsType<WireToolResultContent>(Assert.Single(resultOutput[1].Content)).ToolResult.GetDateTimeOffset());
    }

    private sealed class ReadOnlyMap(Dictionary<string, object?> inner) : IReadOnlyDictionary<string, object?>
    {
        public object? this[string key] => inner[key];
        public IEnumerable<string> Keys => inner.Keys;
        public IEnumerable<object?> Values => inner.Values;
        public int Count => inner.Count;
        public bool ContainsKey(string key) => inner.ContainsKey(key);
        public IEnumerator<KeyValuePair<string, object?>> GetEnumerator() => inner.GetEnumerator();
        public bool TryGetValue(string key, out object? value) => inner.TryGetValue(key, out value);
        System.Collections.IEnumerator System.Collections.IEnumerable.GetEnumerator() => inner.GetEnumerator();
    }
}
