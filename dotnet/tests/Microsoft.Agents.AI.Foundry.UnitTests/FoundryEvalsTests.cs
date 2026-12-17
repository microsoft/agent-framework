// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using Azure.AI.Projects;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.AI.Evaluation;

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Tests for <see cref="FoundryEvals"/> internal helpers.
/// </summary>
public sealed class FoundryEvalsTests
{
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task EvaluateAsync_DefaultCriteria_MapToolDefinitionsOnlyWhenPresentAsync(bool hasTools)
    {
        // Arrange
        using var service = new EvalService(
            """{"id":"eval-1"}""", """{"id":"run-1"}""", """{"status":"completed"}""", """{"data":[]}""");
        var evaluator = new FoundryEvals(service.Client, "judge");
        var item = new EvalItem("Question", "Answer");
        if (hasTools)
        {
            item.Tools = [AIFunctionFactory.Create((string city) => city, name: "lookup")];
        }

        // Act
        await evaluator.EvaluateAsync([item]);

        // Assert
        using var definition = JsonDocument.Parse(service.Requests[0].Body!);
        var criteria = definition.RootElement.GetProperty("testing_criteria").EnumerateArray().ToArray();
        var taskAdherence = Assert.Single(criteria, criterion => criterion.GetProperty("name").GetString() == FoundryEvals.TaskAdherence);
        var mapping = taskAdherence.GetProperty("data_mapping");
        Assert.Equal(hasTools, mapping.TryGetProperty("tool_definitions", out var toolMapping));
        if (hasTools)
        {
            Assert.Equal("{{item.tool_definitions}}", toolMapping.GetString());
        }

        var relevance = Assert.Single(criteria, criterion => criterion.GetProperty("name").GetString() == FoundryEvals.Relevance);
        Assert.False(relevance.GetProperty("data_mapping").TryGetProperty("tool_definitions", out _));
        Assert.Equal(hasTools, criteria.Any(criterion => criterion.GetProperty("name").GetString() == FoundryEvals.ToolCallAccuracy));
    }

    /// <summary>Tool-aware evaluations supply tool definitions and add a default tool criterion only when needed.</summary>
    [Theory]
    [InlineData(false, FoundryEvals.ToolCallAccuracy)]
    [InlineData(true, FoundryEvals.ToolSelection)]
    public async Task EvaluateAsync_SubmitsToolCriteriaAndDefinitionsAsync(bool specifyToolEvaluator, string expectedEvaluator)
    {
        // Arrange
        using var service = new EvalService(
            """{"id":"eval-1"}""", """{"id":"run-1"}""", """{"status":"completed"}""", """{"data":[]}""");
        FoundryEvaluatorSpec[] criteria = [new GeneratedEvaluatorRef("policy-rubric", "3"), FoundryEvals.Relevance];
        if (specifyToolEvaluator)
        {
            criteria = [.. criteria, FoundryEvals.ToolSelection];
        }

        var evaluator = new FoundryEvals(service.Client, "judge", criteria);
        var lookup = AIFunctionFactory.Create((string city) => city, name: "lookup");
        var item = new EvalItem("What is the forecast for Seattle?", "Cloudy.") { Tools = [lookup] };

        // Act
        await evaluator.EvaluateAsync([item]);

        // Assert
        var definitionBody = service.Requests[0].Body;
        Assert.NotNull(definitionBody);
        using var definition = JsonDocument.Parse(definitionBody);
        Assert.Collection(definition.RootElement.GetProperty("testing_criteria").EnumerateArray(),
            rubric =>
            {
                Assert.Equal("policy-rubric", rubric.GetProperty("name").GetString());
                Assert.Equal("{{item.tool_definitions}}", rubric.GetProperty("data_mapping").GetProperty("tool_definitions").GetString());
            },
            relevance => Assert.Equal(FoundryEvals.Relevance, relevance.GetProperty("name").GetString()),
            tool => Assert.Equal(expectedEvaluator, tool.GetProperty("name").GetString()));
        var runBody = service.Requests[1].Body;
        Assert.NotNull(runBody);
        using var run = JsonDocument.Parse(runBody);
        var row = Assert.Single(run.RootElement.GetProperty("data_source").GetProperty("source").GetProperty("content").EnumerateArray());
        var toolDefinition = Assert.Single(row.GetProperty("item").GetProperty("tool_definitions").EnumerateArray());
        Assert.Equal("lookup", toolDefinition.GetProperty("name").GetString());
        Assert.Equal("string", toolDefinition.GetProperty("parameters").GetProperty("properties").GetProperty("city").GetProperty("type").GetString());
    }

    /// <summary>Partial provider output retains usable details without inventing token counts or text.</summary>
    [Fact]
    public async Task EvaluateAsync_PartialSampleFieldsPreserveAvailableDetailsAsync()
    {
        // Arrange
        using var service = new EvalService(
            """{"id":"eval-1"}""",
            """{"id":"run-1"}""",
            """{"status":"completed"}""",
            """
            {"data":[
                {"id":"item-1","status":"failed","results":[{"name":null,"passed":false}],"sample":{
                    "error":{"message":"Incomplete sample"},
                    "usage":{"total_tokens":8},
                    "input":[{"role":"system","content":"Instructions"},{"role":"user","content":null},{"role":"user","content":"Hello"}],
                    "output":[{"role":"assistant","content":null},{"role":"assistant","content":"Hi"}]}},
                {"results":[{"passed":false}],"sample":{"error":{"code":"unavailable"}}},
                {"id":null,"status":null,"sample":{"error":{"code":"timeout"}}}
            ]}
            """);
        var evaluator = new FoundryEvals(service.Client, "judge", FoundryEvals.Relevance);

        // Act
        var result = await evaluator.EvaluateAsync([new EvalItem("Hello", "Hi"), new EvalItem("Second", "Answer"), new EvalItem("Third", "Answer")]);

        // Assert
        Assert.NotNull(result.DetailedItems);
        Assert.Collection(result.DetailedItems,
            item =>
            {
                Assert.Null(item.ErrorCode);
                Assert.Equal("Incomplete sample", item.ErrorMessage);
                Assert.NotNull(item.TokenUsage);
                var usage = Assert.Single(item.TokenUsage);
                Assert.Equal("total_tokens", usage.Key);
                Assert.Equal(8, usage.Value);
                Assert.Equal("Hello", item.InputText?.Trim());
                Assert.Equal("Hi", item.OutputText?.Trim());
                var score = Assert.Single(item.Scores);
                Assert.Equal("unknown", score.Name);
                Assert.False(score.Passed);
            },
            item =>
            {
                Assert.Empty(item.ItemId);
                Assert.Empty(item.Status);
                Assert.Equal("unavailable", item.ErrorCode);
                Assert.Null(item.ErrorMessage);
                Assert.Null(item.TokenUsage);
                Assert.Null(item.InputText);
                Assert.Null(item.OutputText);
                var score = Assert.Single(item.Scores);
                Assert.Equal("unknown", score.Name);
                Assert.False(score.Passed);
            },
            item =>
            {
                Assert.Empty(item.ItemId);
                Assert.Empty(item.Status);
                Assert.Equal("timeout", item.ErrorCode);
                Assert.Empty(item.Scores);
            });
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task EvaluateAsync_PartialPagedResults_PreservesDetailsAndPadsMissingItemAsync(bool hasExplicitCursor)
    {
        // Arrange
        const string Run = """
            {
                "status": "completed",
                "report_url": "https://report.example/quality",
                "per_testing_criteria_results": [
                    {"testing_criteria": "relevance", "passed": 1, "failed": 0}
                ]
            }
            """;
        const string FirstPage = """
            {
                "has_more": true,
                "data": [{
                    "id": "item-1",
                    "status": "pass",
                    "results": [
                        {"name": "relevance", "score": 4.5, "passed": true, "sample": {
                            "properties": {"dimension_scores": [{"id": "quality", "score": 5, "applicable": true, "weight": 2}]}
                        }},
                        {"name": "informational"}
                    ],
                    "sample": {
                        "input": [{"role": "system", "content": "Be concise"}, {"role": "user", "content": "Hello"}],
                        "output": [{"role": "assistant", "content": "Hi there"}],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
                    },
                    "datasource_item": {"resp_id": "response-1"}
                }]
            }
            """;
        const string SecondPage = """
            {
                "data": [{
                    "id": "item-2",
                    "status": "fail",
                    "results": [{"name": "relevance", "passed": false}],
                    "sample": {"error": {"code": "unavailable", "message": "No answer"}},
                    "datasource_item": {"response_id": "response-2"}
                }]
            }
            """;
        string firstPage = hasExplicitCursor ? FirstPage.Insert(1, "\"last_id\":\"next-page\",") : FirstPage;
        using var service = new EvalService(
            """{"id":"eval-1"}""", """{"id":"run-1"}""", Run, firstPage, SecondPage);
        string[] evaluators = ["relevance"];
        var evaluator = new FoundryEvals(service.Client, "judge", evaluators);
        EvalItem[] inputs = [
            new("Hello", "Hi there") { Context = "Greeting", ExpectedOutput = "Hi" },
            new("Question two", "Answer two"),
            new("Question three", "Answer three"),
        ];

        // Act
        AgentEvaluationResults result = await evaluator.EvaluateAsync(inputs, "Quality");

        // Assert
        Assert.Equal(5, service.Requests.Count);
        using var definition = JsonDocument.Parse(service.Requests[0].Body!);
        var config = definition.RootElement.GetProperty("data_source_config");
        Assert.Equal("custom", config.GetProperty("type").GetString());
        var schema = config.GetProperty("item_schema").GetProperty("properties");
        Assert.True(schema.TryGetProperty("context", out _));
        Assert.True(schema.TryGetProperty("ground_truth", out _));
        var criterion = Assert.Single(definition.RootElement.GetProperty("testing_criteria").EnumerateArray());
        Assert.Equal("relevance", criterion.GetProperty("name").GetString());
        Assert.Equal("judge", criterion.GetProperty("initialization_parameters").GetProperty("deployment_name").GetString());
        using var run = JsonDocument.Parse(service.Requests[1].Body!);
        Assert.Equal("Quality Run", run.RootElement.GetProperty("name").GetString());
        var rows = run.RootElement.GetProperty("data_source").GetProperty("source").GetProperty("content");
        Assert.Equal(inputs.Length, rows.GetArrayLength());
        Assert.Equal("Greeting", rows[0].GetProperty("item").GetProperty("context").GetString());
        Assert.Equal("Hi", rows[0].GetProperty("item").GetProperty("ground_truth").GetString());
        Assert.False(rows[1].GetProperty("item").TryGetProperty("ground_truth", out _));
        Assert.DoesNotContain("after=", service.Requests[3].Uri.Query, StringComparison.Ordinal);
        Assert.Contains(hasExplicitCursor ? "after=next-page" : "after=item-1", service.Requests[4].Uri.Query, StringComparison.Ordinal);

        Assert.Equal("eval-1", result.EvalId);
        Assert.Equal("run-1", result.RunId);
        Assert.Equal("completed", result.Status);
        Assert.Equal(new Uri("https://report.example/quality"), result.ReportUrl);
        Assert.Equal(new PerEvaluatorResult(1, 0), result.PerEvaluator!["relevance"]);
        Assert.Same(inputs, result.InputItems);
        Assert.Equal(1, result.Passed);
        Assert.Equal(2, result.Failed);
        Assert.Collection(result.Items,
            item =>
            {
                var metric = Assert.IsType<NumericMetric>(Assert.Single(item.Metrics).Value);
                Assert.Equal(4.5, metric.Value);
                Assert.Equal(EvaluationRating.Good, metric.Interpretation!.Rating);
            },
            item =>
            {
                var metric = Assert.IsType<BooleanMetric>(Assert.Single(item.Metrics).Value);
                Assert.False(metric.Value);
                Assert.True(metric.Interpretation!.Failed);
            },
            item => Assert.Empty(item.Metrics));
        Assert.Collection(result.DetailedItems!,
            item =>
            {
                Assert.Equal("response-1", item.ResponseId);
                Assert.Equal("Hello", item.InputText);
                Assert.Equal("Hi there", item.OutputText);
                Assert.Equal(5, item.TokenUsage!["total_tokens"]);
                Assert.Equal(2, item.TokenUsage["completion_tokens"]);
                var dimension = Assert.Single(item.Scores[0].Dimensions!);
                Assert.Equal("quality", dimension.Id);
                Assert.Equal(5, dimension.Score);
                Assert.Equal(2, dimension.Weight);
                Assert.Contains(item.Scores, score => string.Equals(score.Name, "informational", StringComparison.Ordinal) && score.Passed is null);
            },
            item =>
            {
                Assert.Equal("response-2", item.ResponseId);
                Assert.Equal("unavailable", item.ErrorCode);
                Assert.Equal("No answer", item.ErrorMessage);
            });
    }

    [Fact]
    public async Task EvaluateAsync_MissingExpectedOutputForOneItem_FailsBeforeSendingAsync()
    {
        // Arrange
        using var service = new EvalService();
        var evaluator = new FoundryEvals(service.Client, "judge", FoundryEvals.Similarity);
        EvalItem[] inputs = [new("First", "One") { ExpectedOutput = "One" }, new("Second", "Two")];

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(() => evaluator.EvaluateAsync(inputs));

        // Assert
        Assert.Contains(FoundryEvals.Similarity, exception.Message, StringComparison.Ordinal);
        Assert.Contains(nameof(EvalItem.ExpectedOutput), exception.Message, StringComparison.Ordinal);
        Assert.Empty(service.Requests);
    }

    [Theory]
    [InlineData("""{"status":"failed","error":{"message":"No evaluator results"}}""", "failed", "No evaluator results")]
    [InlineData("""{"status":"failed","error":null}""", "failed", "no details available")]
    [InlineData("""{"status":"canceled"}""", "canceled", "no details available")]
    public async Task EvaluateAsync_UnsuccessfulRun_ReportsStatusAndSkipsOutputFetchAsync(string statusJson, string status, string error)
    {
        // Arrange
        using var service = new EvalService("""{"id":"eval-1"}""", """{"id":"run-1"}""", statusJson);
        var evaluator = new FoundryEvals(service.Client, "judge");

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            () => evaluator.EvaluateAsync([new EvalItem("Question", "Answer")]));

        // Assert
        Assert.Contains($"run-1 {status}", exception.Message, StringComparison.Ordinal);
        Assert.Contains(error, exception.Message, StringComparison.Ordinal);
        Assert.Equal(3, service.Requests.Count);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task EvaluateTracesAsync_WithResponseOrTraceIds_SendsMatchingDataSourceAsync(bool useResponseIds)
    {
        // Arrange
        using var service = new EvalService(
            """{"id":"trace-eval"}""", """{"id":"trace-run"}""", """{"status":"completed"}""", """{"data":[]}""");
        string[] evaluators = ["coherence"];

        // Act
        var result = await FoundryEvals.EvaluateTracesAsync(
            service.Client, "judge",
            responseIds: useResponseIds ? ["response-1", "response-2"] : [],
            traceIds: ["trace-1"],
            agentId: "agent-1",
            lookbackHours: 6,
            evaluators: evaluators);

        // Assert
        Assert.Equal("trace-run", result.RunId);
        Assert.Equal("completed", result.Status);
        Assert.Null(result.ReportUrl);
        Assert.Empty(result.Items);
        using var definition = JsonDocument.Parse(service.Requests[0].Body!);
        var config = definition.RootElement.GetProperty("data_source_config");
        Assert.Equal(useResponseIds ? "responses" : "traces", config.GetProperty("scenario").GetString());
        var criterion = Assert.Single(definition.RootElement.GetProperty("testing_criteria").EnumerateArray());
        Assert.Equal("coherence", criterion.GetProperty("name").GetString());
        Assert.False(criterion.TryGetProperty("data_mapping", out _));
        using var run = JsonDocument.Parse(service.Requests[1].Body!);
        var source = run.RootElement.GetProperty("data_source");
        if (useResponseIds)
        {
            var retrieval = source.GetProperty("item_generation_params");
            Assert.Equal("{{item.resp_id}}", retrieval.GetProperty("data_mapping").GetProperty("response_id").GetString());
            Assert.Equal(["response-1", "response-2"], retrieval.GetProperty("source").GetProperty("content")
                .EnumerateArray().Select(row => row.GetProperty("item").GetProperty("resp_id").GetString()));
            Assert.False(source.TryGetProperty("trace_ids", out _));
        }
        else
        {
            Assert.Equal(6, source.GetProperty("lookback_hours").GetInt32());
            Assert.Equal("agent-1", source.GetProperty("agent_id").GetString());
            Assert.Equal("trace-1", Assert.Single(source.GetProperty("trace_ids").EnumerateArray()).GetString());
        }
    }

    [Fact]
    public async Task EvaluateFoundryTargetAsync_PollsUntilCompletedAndSendsQueriesInOrderAsync()
    {
        // Arrange
        using var service = new EvalService(
            """{"id":"target-eval"}""", """{"id":"target-run"}""", """{"status":"in_progress"}""",
            """{"status":"completed","report_url":"https://report.example/target"}""", """{"data":[]}""");
        var target = new Dictionary<string, object> { ["type"] = "azure_ai_agent", ["name"] = "test-agent" };

        // Act
        var result = await FoundryEvals.EvaluateFoundryTargetAsync(
            service.Client, "judge", target, ["Capital of France?", "Capital of Italy?"],
            evaluators: Array.Empty<string>(),
            evalName: "Geography", pollIntervalSeconds: 0.001);

        // Assert
        Assert.Equal("target-eval", result.EvalId);
        Assert.Equal("completed", result.Status);
        Assert.Equal(new Uri("https://report.example/target"), result.ReportUrl);
        Assert.Equal(5, service.Requests.Count);
        Assert.Equal(service.Requests[2].Uri, service.Requests[3].Uri);
        using var definition = JsonDocument.Parse(service.Requests[0].Body!);
        Assert.Equal("target_completions", definition.RootElement.GetProperty("data_source_config").GetProperty("scenario").GetString());
        Assert.Equal(["relevance", "coherence", "task_adherence"], definition.RootElement.GetProperty("testing_criteria")
            .EnumerateArray().Select(criterion => criterion.GetProperty("name").GetString()));
        using var run = JsonDocument.Parse(service.Requests[1].Body!);
        Assert.Equal("Geography Run", run.RootElement.GetProperty("name").GetString());
        var source = run.RootElement.GetProperty("data_source");
        Assert.Equal("test-agent", source.GetProperty("target").GetProperty("name").GetString());
        Assert.Equal(["Capital of France?", "Capital of Italy?"], source.GetProperty("source").GetProperty("content")
            .EnumerateArray().Select(row => row.GetProperty("item").GetProperty("query").GetString()));
    }

    [Theory]
    [InlineData(false, "target")]
    [InlineData(true, "testQueries")]
    public async Task EvaluateFoundryTargetAsync_InvalidTargetOrQueries_FailsBeforeSendingAsync(bool hasTargetType, string paramName)
    {
        // Arrange
        using var service = new EvalService();
        var target = new Dictionary<string, object>();
        if (hasTargetType)
        {
            target["type"] = "azure_ai_agent";
        }

        // Act
        await Assert.ThrowsAsync<ArgumentException>(paramName, () => FoundryEvals.EvaluateFoundryTargetAsync(
            service.Client, "judge", target, hasTargetType ? [] : ["Question"], evaluators: Array.Empty<FoundryEvaluatorSpec>()));

        // Assert
        Assert.Empty(service.Requests);
    }

    [Fact]
    public async Task EvaluateFoundryTargetAsync_UnserializableTarget_FailsBeforeCreatingEvaluationAsync()
    {
        // Arrange: a cyclic target dictionary fails during serialization and must fail before
        // creating an orphan evaluation definition on the server.
        using var service = new EvalService();
        var target = new Dictionary<string, object> { ["type"] = "azure_ai_agent" };
        target["self"] = target;

        // Act
        await Assert.ThrowsAsync<JsonException>(() => FoundryEvals.EvaluateFoundryTargetAsync(
            service.Client, "judge", target, ["Question"], evaluators: [FoundryEvals.Relevance]));

        // Assert
        Assert.Empty(service.Requests);
    }

    [Fact]
    public async Task EvaluateFoundryTargetAsync_NestedBclDictionariesAndCommonTypes_SerializesCleanlyAsync()
    {
        // Arrange
        using var service = new EvalService(
            """{"id":"target-eval"}""", """{"id":"target-run"}""", """{"status":"completed"}""", """{"data":[]}""");
        var target = new Dictionary<string, object>
        {
            ["type"] = "azure_ai_agent",
            ["name"] = "support-agent",
            ["ro"] = new System.Collections.ObjectModel.ReadOnlyDictionary<string, object?>(new Dictionary<string, object?> { ["region"] = "eastus" }),
            ["concurrent"] = new System.Collections.Concurrent.ConcurrentDictionary<string, object?>(new Dictionary<string, object?> { ["retries"] = 3 }),
            ["tags"] = new[] { "prod", "aot" },
            ["items"] = new List<object?> { "a", 2, true },
            ["headers"] = new Dictionary<string, string> { ["env"] = "staging" },
        };

        // Act
        await FoundryEvals.EvaluateFoundryTargetAsync(
            service.Client, "judge", target, ["Hello"], evaluators: [FoundryEvals.Relevance]);

        // Assert
        using var runDoc = JsonDocument.Parse(service.Requests[1].Body!);
        JsonElement wireTarget = runDoc.RootElement.GetProperty("data_source").GetProperty("target");
        Assert.Equal("eastus", wireTarget.GetProperty("ro").GetProperty("region").GetString());
        Assert.Equal(3, wireTarget.GetProperty("concurrent").GetProperty("retries").GetInt32());
        Assert.Equal(["prod", "aot"], wireTarget.GetProperty("tags").EnumerateArray().Select(e => e.GetString()));
        Assert.Equal(3, wireTarget.GetProperty("items").GetArrayLength());
        Assert.Equal("staging", wireTarget.GetProperty("headers").GetProperty("env").GetString());
    }

    [Theory]
    [InlineData(0, 10, "pollIntervalSeconds")]
    [InlineData(1, -1, "timeoutSeconds")]
    public void Constructor_NonPositivePollingOptions_Throws(double interval, double timeout, string paramName)
    {
        // Arrange
        using var service = new EvalService();

        // Act & Assert
        Assert.Throws<ArgumentOutOfRangeException>(paramName, () => new FoundryEvals(service.Client, "judge", null, interval, timeout));
    }

    [Fact]
    public void FilterToolEvaluators_AllToolEvaluators_NoTools_ThrowsArgumentException()
    {
        // All configured evaluators are tool-type, but no items have tools.
        var evaluators = new FoundryEvaluatorSpec[] { "tool_call_accuracy", "tool_selection" };

        var ex = Assert.Throws<ArgumentException>(
            () => FoundryEvals.FilterToolEvaluators(evaluators, hasTools: false));

        Assert.Contains("tool definitions", ex.Message);
    }

    [Fact]
    public void FilterToolEvaluators_MixedEvaluators_NoTools_FiltersToolOnes()
    {
        var evaluators = new FoundryEvaluatorSpec[] { "relevance", "tool_call_accuracy", "coherence" };

        var result = FoundryEvals.FilterToolEvaluators(evaluators, hasTools: false);

        Assert.Equal(2, result.Length);
        Assert.Contains((FoundryEvaluatorSpec)"relevance", result);
        Assert.Contains((FoundryEvaluatorSpec)"coherence", result);
        Assert.DoesNotContain((FoundryEvaluatorSpec)"tool_call_accuracy", result);
    }

    [Fact]
    public void FilterToolEvaluators_HasTools_ReturnsAllEvaluators()
    {
        var evaluators = new FoundryEvaluatorSpec[] { "relevance", "tool_call_accuracy" };

        var result = FoundryEvals.FilterToolEvaluators(evaluators, hasTools: true);

        Assert.Equal(evaluators, result);
    }

    [Fact]
    public void FilterToolEvaluators_PreservesRubricRefs_WhenNoTools()
    {
        // Rubric refs are tool-aware but never tool-required, so they must survive filtering
        // when no items carry tool definitions.
        var rubric = new GeneratedEvaluatorRef("policy-rubric", Version: "3");
        var evaluators = new FoundryEvaluatorSpec[] { "relevance", rubric, "tool_call_accuracy" };

        var result = FoundryEvals.FilterToolEvaluators(evaluators, hasTools: false);

        Assert.Equal(2, result.Length);
        Assert.Contains((FoundryEvaluatorSpec)"relevance", result);
        Assert.Contains(result, s => s.IsRubric && s.GeneratedRef!.Name == "policy-rubric");
        Assert.DoesNotContain((FoundryEvaluatorSpec)"tool_call_accuracy", result);
    }

    // ---------------------------------------------------------------
    // FoundryEvals.ParseRubricScores tests
    // ---------------------------------------------------------------

    [Fact]
    public void ParseRubricScores_CanonicalDimensionScoresKey_ParsesAllFields()
    {
        // Per Microsoft Learn docs, runtime output uses properties.dimension_scores.
        const string Json = """
        {
          "properties": {
            "dimension_scores": [
              { "id": "intent_recognition", "score": 5, "applicable": true, "weight": 9, "reason": "Identified correctly." },
              { "id": "general_quality",    "score": 4, "applicable": true, "weight": 5, "reason": "Strong overall." }
            ]
          }
        }
        """;
        using var doc = JsonDocument.Parse(Json);

        var result = FoundryEvals.ParseRubricScores(doc.RootElement);

        Assert.NotNull(result);
        Assert.Equal(2, result!.Count);
        Assert.Equal(["intent_recognition", "general_quality"], result.Select(r => r.Id));
        Assert.Equal([5, 4], result.Select(r => r.Score));
        Assert.Equal([9, 5], result.Select(r => r.Weight));
        Assert.True(result[0].Applicable);
        Assert.Equal("Identified correctly.", result[0].Reason);
    }

    [Fact]
    public void ParseRubricScores_LegacyRubricScoresKey_StillSupported()
    {
        // Preview builds used the rubric_scores key; we still accept it for back-compat.
        const string Json = """
        {
          "properties": {
            "rubric_scores": [
              { "id": "a", "score": 3, "applicable": true, "weight": 1, "reason": "r" }
            ]
          }
        }
        """;
        using var doc = JsonDocument.Parse(Json);

        var result = FoundryEvals.ParseRubricScores(doc.RootElement);

        Assert.NotNull(result);
        Assert.Single(result!);
        Assert.Equal("a", result[0].Id);
    }

    [Fact]
    public void ParseRubricScores_TopLevelKey_FallsBack()
    {
        // Defensive fallback when SDK shape omits the 'properties' wrapper.
        const string Json = """
        {
          "dimension_scores": [
            { "id": "x", "score": 2, "applicable": true, "weight": 1, "reason": "" }
          ]
        }
        """;
        using var doc = JsonDocument.Parse(Json);

        var result = FoundryEvals.ParseRubricScores(doc.RootElement);

        Assert.NotNull(result);
        Assert.Single(result!);
        Assert.Equal("x", result[0].Id);
    }

    [Fact]
    public void ParseRubricScores_NoRubricKeys_ReturnsNull()
    {
        const string Json = """
        { "properties": { "other_field": [] } }
        """;
        using var doc = JsonDocument.Parse(Json);

        var result = FoundryEvals.ParseRubricScores(doc.RootElement);

        Assert.Null(result);
    }

    [Fact]
    public void ParseRubricScores_SkipsMalformedEntries()
    {
        // Entries missing weight or applicable are skipped, but well-formed siblings are kept.
        const string Json = """
        {
          "properties": {
            "dimension_scores": [
              { "id": "good", "score": 3, "applicable": true, "weight": 1, "reason": "ok" },
              { "id": "bad-no-weight", "score": 2, "applicable": true, "reason": "x" },
              { "id": "bad-no-applicable", "score": 2, "weight": 1, "reason": "x" }
            ]
          }
        }
        """;
        using var doc = JsonDocument.Parse(Json);

        var result = FoundryEvals.ParseRubricScores(doc.RootElement);

        Assert.NotNull(result);
        Assert.Single(result!);
        Assert.Equal("good", result[0].Id);
    }

    [Fact]
    public void ParseRubricScores_UnusableNestedScores_FallsBackToTopLevelScores()
    {
        // Arrange
        using var sample = JsonDocument.Parse("""
            {
                "properties": {
                    "dimension_scores": {"id":"not-an-array"},
                    "rubric_scores": [{"id":false,"applicable":true,"weight":1}]
                },
                "dimension_scores": [
                    {"id": 17, "score": 3.75, "applicable": true, "weight": 2, "reason": "Good answer"},
                    {"id": "", "score": 5, "applicable": true, "weight": 1}
                ]
            }
            """);

        // Act
        var result = FoundryEvals.ParseRubricScores(sample.RootElement);

        // Assert
        Assert.NotNull(result);
        var score = Assert.Single(result);
        Assert.Equal("17", score.Id);
        Assert.Equal(3, score.Score);
        Assert.Equal(2, score.Weight);
        Assert.True(score.Applicable);
        Assert.Equal("Good answer", score.Reason);
    }

    [Fact]
    public void ParseRubricScores_NonApplicableDimension_KeepsNullScoreWhenMissing()
    {
        // Non-applicable dimensions can legitimately omit score (or set it to null).
        const string Json = """
        {
          "properties": {
            "dimension_scores": [
              { "id": "skipped", "applicable": false, "weight": 5, "reason": "n/a" }
            ]
          }
        }
        """;
        using var doc = JsonDocument.Parse(Json);

        var result = FoundryEvals.ParseRubricScores(doc.RootElement);

        Assert.NotNull(result);
        Assert.Single(result!);
        Assert.Equal("skipped", result[0].Id);
        Assert.False(result[0].Applicable);
        Assert.Null(result[0].Score);
    }

    // ---------------------------------------------------------------
    // FoundryEvaluatorSpec validation tests
    // ---------------------------------------------------------------

    [Fact]
    public void FoundryEvaluatorSpec_Default_IsNotValid()
    {
        var spec = default(FoundryEvaluatorSpec);
        Assert.False(spec.IsValid);
        Assert.Null(spec.BuiltinName);
        Assert.Null(spec.GeneratedRef);
    }

    [Fact]
    public void FoundryEvaluatorSpec_EnsureValid_DefaultThrows()
    {
        var spec = default(FoundryEvaluatorSpec);
        var ex = Assert.Throws<ArgumentException>(() => spec.EnsureValid("evaluators"));
        Assert.Equal("evaluators", ex.ParamName);
    }

    [Fact]
    public void FoundryEvaluatorSpec_EnsureValid_BuiltinPasses()
    {
        var spec = (FoundryEvaluatorSpec)"relevance";
        spec.EnsureValid(); // does not throw
    }

    [Fact]
    public void FoundryEvaluatorSpec_EnsureValid_RubricPasses()
    {
        var spec = (FoundryEvaluatorSpec)new GeneratedEvaluatorRef("r", "1");
        spec.EnsureValid(); // does not throw
    }

    /// <summary>Diagnostics distinguish an unpinned rubric from a pinned version, an empty spec, and a built-in.</summary>
    [Fact]
    public void FoundryEvaluatorSpec_DescribesEvaluatorKindAndVersion()
    {
        // Arrange
        FoundryEvaluatorSpec builtin = "relevance";
        FoundryEvaluatorSpec latest = new GeneratedEvaluatorRef("policy", Version: null);
        FoundryEvaluatorSpec pinned = new GeneratedEvaluatorRef("policy", "3");
        FoundryEvaluatorSpec sameVersion = new GeneratedEvaluatorRef("policy", "3");

        // Act
        string[] labels = [builtin.ToString(), latest.ToString(), pinned.ToString(), default(FoundryEvaluatorSpec).ToString()];

        // Assert
        Assert.Equal(["relevance", "GeneratedEvaluatorRef(policy@latest)", "GeneratedEvaluatorRef(policy@3)", "<empty>"], labels);
        Assert.NotEqual(latest, pinned);
        Assert.NotEqual((object)builtin, "relevance");
        Assert.Equal(pinned, sameVersion);
    }

    [Fact]
    public void EnsureAllSpecsValid_DefaultEntry_ThrowsWithParamName()
    {
        var specs = new FoundryEvaluatorSpec[] { "relevance", default };
        var ex = Assert.Throws<ArgumentException>(
            () => FoundryEvals.EnsureAllSpecsValid(specs, "evaluators"));
        Assert.Equal("evaluators", ex.ParamName);
        Assert.Contains("index 1", ex.Message);
    }

    [Fact]
    public void EnsureAllSpecsValid_AllValid_DoesNotThrow()
    {
        var specs = new FoundryEvaluatorSpec[]
        {
            "relevance",
            new GeneratedEvaluatorRef("policy", "1"),
        };
        FoundryEvals.EnsureAllSpecsValid(specs, "evaluators");
    }

    /// <summary>Inline JSONL evals emit valid wire payloads with no duplicate "type" properties across all content types.</summary>
    [Fact]
    public async Task EvaluateAsync_InlineJsonlWirePayload_ProducesExactShapeWithoutDuplicatePropertiesAsync()
    {
        // Arrange
        Assert.False(JsonSerializer.IsReflectionEnabledByDefault);
        using var service = new EvalService(
            """{"id":"eval-1"}""", """{"id":"run-1"}""", """{"status":"completed"}""", """{"data":[]}""");
        using var argElementDoc = JsonDocument.Parse("""{"unit":"celsius","days":3}""");
        using var resultDoc = JsonDocument.Parse("""{"temp":18,"sunny":true}""");
        var lookup = AIFunctionFactory.Create((string city) => city, name: "get_weather", description: "Looks up weather");
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, [
                new TextContent("Check Seattle weather"),
                new UriContent(new Uri("https://example.test/sky.png"), "image/png"),
            ]),
            new(ChatRole.Assistant, [
                new FunctionCallContent("call_1", "get_weather", new Dictionary<string, object?>
                {
                    ["city"] = "Seattle",
                    ["count"] = 2,
                    ["nested"] = new Dictionary<string, object?> { ["flag"] = true },
                    ["extra"] = argElementDoc.RootElement.Clone(),
                    ["optional"] = null,
                }),
                new FunctionCallContent("call_2", "ping"),
            ]),
            new(ChatRole.Tool, [
                new FunctionResultContent("call_1", resultDoc),
                new FunctionResultContent("call_2", new Dictionary<string, object?> { ["ok"] = true }),
            ]),
            new(ChatRole.Assistant, "It is 18C and sunny in Seattle."),
        };
        var item = new EvalItem(
            query: "Check Seattle weather",
            response: "It is 18C and sunny in Seattle.",
            conversation: conversation)
        {
            Context = "Weather report",
            ExpectedOutput = "18C sunny",
            Tools = [lookup],
        };
        var evaluator = new FoundryEvals(service.Client, "judge", FoundryEvals.Relevance, FoundryEvals.Similarity);

        // Act
        await evaluator.EvaluateAsync([item], "Wire Check");

        // Assert
        string createEvalBody = service.Requests[0].Body!;
        string createRunBody = service.Requests[1].Body!;
        AssertNoDuplicateJsonProperties(createEvalBody);
        AssertNoDuplicateJsonProperties(createRunBody);

        using var evalDoc = JsonDocument.Parse(createEvalBody);
        var dsConfig = evalDoc.RootElement.GetProperty("data_source_config");
        Assert.Equal("custom", dsConfig.GetProperty("type").GetString());
        Assert.True(dsConfig.GetProperty("include_sample_schema").GetBoolean());
        Assert.Equal("object", dsConfig.GetProperty("item_schema").GetProperty("type").GetString());

        using var runDoc = JsonDocument.Parse(createRunBody);
        var dataSource = runDoc.RootElement.GetProperty("data_source");
        Assert.Equal("jsonl", dataSource.GetProperty("type").GetString());
        Assert.Equal("file_content", dataSource.GetProperty("source").GetProperty("type").GetString());

        var wireItem = Assert.Single(dataSource.GetProperty("source").GetProperty("content").EnumerateArray()).GetProperty("item");
        Assert.False(wireItem.TryGetProperty("type", out _));
        Assert.False(wireItem.TryGetProperty("$type", out _));
        Assert.Equal("Weather report", wireItem.GetProperty("context").GetString());
        Assert.Equal("18C sunny", wireItem.GetProperty("ground_truth").GetString());

        var queryContents = wireItem.GetProperty("query_messages")[0].GetProperty("content");
        Assert.Equal("text", queryContents[0].GetProperty("type").GetString());
        Assert.Equal("input_image", queryContents[1].GetProperty("type").GetString());

        var responseMessages = wireItem.GetProperty("response_messages");
        var toolCalls = responseMessages[0].GetProperty("content");
        Assert.Equal("tool_call", toolCalls[0].GetProperty("type").GetString());
        Assert.Equal("Seattle", toolCalls[0].GetProperty("arguments").GetProperty("city").GetString());
        Assert.Equal(2, toolCalls[0].GetProperty("arguments").GetProperty("count").GetInt32());
        Assert.True(toolCalls[0].GetProperty("arguments").GetProperty("nested").GetProperty("flag").GetBoolean());
        Assert.Equal("celsius", toolCalls[0].GetProperty("arguments").GetProperty("extra").GetProperty("unit").GetString());
        Assert.Equal(JsonValueKind.Null, toolCalls[0].GetProperty("arguments").GetProperty("optional").ValueKind);
        Assert.False(toolCalls[1].TryGetProperty("arguments", out _));

        var toolResult1 = responseMessages[1].GetProperty("content")[0];
        Assert.Equal("tool_result", toolResult1.GetProperty("type").GetString());
        Assert.Equal(18, toolResult1.GetProperty("tool_result").GetProperty("temp").GetInt32());

        var toolResult2 = responseMessages[2].GetProperty("content")[0];
        Assert.Equal("tool_result", toolResult2.GetProperty("type").GetString());
        Assert.True(toolResult2.GetProperty("tool_result").GetProperty("ok").GetBoolean());
    }

    /// <summary>Responses, traces, and target-completion wire payloads contain exact discriminators and no duplicate keys.</summary>
    [Fact]
    public async Task EvaluateTracesAndTargetAsync_AllWireModes_ProduceExactShapeWithoutDuplicatePropertiesAsync()
    {
        // Arrange & Act: responses mode
        using (var responsesService = new EvalService(
            """{"id":"e1"}""", """{"id":"r1"}""", """{"status":"completed"}""", """{"data":[]}"""))
        {
            await FoundryEvals.EvaluateTracesAsync(
                responsesService.Client, "judge", responseIds: ["resp_1"], evaluators: [FoundryEvals.Coherence]);

            string evalBody = responsesService.Requests[0].Body!;
            string runBody = responsesService.Requests[1].Body!;
            AssertNoDuplicateJsonProperties(evalBody);
            AssertNoDuplicateJsonProperties(runBody);

            using var evalDoc = JsonDocument.Parse(evalBody);
            Assert.Equal("azure_ai_source", evalDoc.RootElement.GetProperty("data_source_config").GetProperty("type").GetString());
            Assert.Equal("responses", evalDoc.RootElement.GetProperty("data_source_config").GetProperty("scenario").GetString());

            using var runDoc = JsonDocument.Parse(runBody);
            var ds = runDoc.RootElement.GetProperty("data_source");
            Assert.Equal("azure_ai_responses", ds.GetProperty("type").GetString());
            var item = Assert.Single(ds.GetProperty("item_generation_params").GetProperty("source").GetProperty("content").EnumerateArray()).GetProperty("item");
            Assert.False(item.TryGetProperty("type", out _));
            Assert.Equal("resp_1", item.GetProperty("resp_id").GetString());
        }

        // Arrange & Act: traces mode
        using (var tracesService = new EvalService(
            """{"id":"e2"}""", """{"id":"r2"}""", """{"status":"completed"}""", """{"data":[]}"""))
        {
            await FoundryEvals.EvaluateTracesAsync(
                tracesService.Client, "judge", traceIds: ["trace_1"], agentId: "agent_1", lookbackHours: 12, evaluators: [FoundryEvals.Coherence]);

            string evalBody = tracesService.Requests[0].Body!;
            string runBody = tracesService.Requests[1].Body!;
            AssertNoDuplicateJsonProperties(evalBody);
            AssertNoDuplicateJsonProperties(runBody);

            using var evalDoc = JsonDocument.Parse(evalBody);
            Assert.Equal("azure_ai_source", evalDoc.RootElement.GetProperty("data_source_config").GetProperty("type").GetString());
            Assert.Equal("traces", evalDoc.RootElement.GetProperty("data_source_config").GetProperty("scenario").GetString());

            using var runDoc = JsonDocument.Parse(runBody);
            var ds = runDoc.RootElement.GetProperty("data_source");
            Assert.Equal("azure_ai_traces", ds.GetProperty("type").GetString());
            Assert.Equal(12, ds.GetProperty("lookback_hours").GetInt32());
            Assert.Equal("agent_1", ds.GetProperty("agent_id").GetString());
        }

        // Arrange & Act: target completions mode (with nested dictionary and primitive values)
        using (var targetService = new EvalService(
            """{"id":"e3"}""", """{"id":"r3"}""", """{"status":"completed"}""", """{"data":[]}"""))
        {
            var target = new Dictionary<string, object>
            {
                ["type"] = "azure_ai_agent",
                ["name"] = "support-agent",
                ["version"] = 2,
                ["metadata"] = new Dictionary<string, object?> { ["region"] = "westus", ["canary"] = true },
                ["tags"] = new[] { "prod", "aot" },
            };

            await FoundryEvals.EvaluateFoundryTargetAsync(
                targetService.Client, "judge", target, ["How do I reset?"], evaluators: [FoundryEvals.Relevance]);

            string evalBody = targetService.Requests[0].Body!;
            string runBody = targetService.Requests[1].Body!;
            AssertNoDuplicateJsonProperties(evalBody);
            AssertNoDuplicateJsonProperties(runBody);

            using var evalDoc = JsonDocument.Parse(evalBody);
            Assert.Equal("azure_ai_source", evalDoc.RootElement.GetProperty("data_source_config").GetProperty("type").GetString());
            Assert.Equal("target_completions", evalDoc.RootElement.GetProperty("data_source_config").GetProperty("scenario").GetString());

            using var runDoc = JsonDocument.Parse(runBody);
            var ds = runDoc.RootElement.GetProperty("data_source");
            Assert.Equal("azure_ai_target_completions", ds.GetProperty("type").GetString());
            var wireTarget = ds.GetProperty("target");
            Assert.Equal("azure_ai_agent", wireTarget.GetProperty("type").GetString());
            Assert.Equal("support-agent", wireTarget.GetProperty("name").GetString());
            Assert.Equal(2, wireTarget.GetProperty("version").GetInt32());
            Assert.True(wireTarget.GetProperty("metadata").GetProperty("canary").GetBoolean());
            Assert.Equal(["prod", "aot"], wireTarget.GetProperty("tags").EnumerateArray().Select(e => e.GetString()));
            var item = Assert.Single(ds.GetProperty("source").GetProperty("content").EnumerateArray()).GetProperty("item");
            Assert.False(item.TryGetProperty("type", out _));
            Assert.Equal("How do I reset?", item.GetProperty("query").GetString());
        }
    }

    private static void AssertNoDuplicateJsonProperties(string json)
    {
        var reader = new Utf8JsonReader(Encoding.UTF8.GetBytes(json));
        var propertyScopes = new Stack<HashSet<string>>();

        while (reader.Read())
        {
            switch (reader.TokenType)
            {
                case JsonTokenType.StartObject:
                    propertyScopes.Push(new HashSet<string>(StringComparer.Ordinal));
                    break;
                case JsonTokenType.EndObject:
                    _ = propertyScopes.Pop();
                    break;
                case JsonTokenType.PropertyName:
                    string name = reader.GetString()!;
                    Assert.True(propertyScopes.Peek().Add(name), $"Duplicate JSON property '{name}' found in payload: {json}");
                    break;
            }
        }
    }

    private sealed class EvalService : IDisposable
    {
        private readonly HttpClient _httpClient;

        public EvalService(params string[] responses)
        {
            var remaining = new Queue<string>(responses);
            var handler = new HttpHandlerAssert(async request =>
            {
                string? body = request.Content is null ? null : await request.Content.ReadAsStringAsync();
                this.Requests.Add((request.RequestUri!, body));
                Assert.True(remaining.TryDequeue(out var response), $"Unexpected evaluation request: {request.Method} {request.RequestUri}");
                return new HttpResponseMessage(request.Method == HttpMethod.Post ? HttpStatusCode.Created : HttpStatusCode.OK)
                {
                    Content = new StringContent(response, Encoding.UTF8, "application/json"),
                };
            })
            {
                CheckCertificateRevocationList = true,
            };
            this._httpClient = new HttpClient(handler);
            this.Client = new AIProjectClient(
                new Uri("https://test.services.ai.azure.com/api/projects/test"),
                new FakeAuthenticationTokenProvider(),
                new AIProjectClientOptions { Transport = new HttpClientPipelineTransport(this._httpClient) });
        }

        public AIProjectClient Client { get; }

        public List<(Uri Uri, string? Body)> Requests { get; } = [];

        public void Dispose() => this._httpClient.Dispose();
    }
}
