// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.AI.Evaluation;

namespace Microsoft.Agents.AI.UnitTests;

/// <summary>
/// Tests for the evaluation types: <see cref="LocalEvaluator"/>, <see cref="FunctionEvaluator"/>,
/// <see cref="EvalChecks"/>, and <see cref="AgentEvaluationResults"/>.
/// </summary>
public sealed class EvaluationTests
{
    /// <summary>Without a user turn, the conversation is evaluated as a response to an empty query.</summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void SplitConversation_NoUserTurnPreservesAllResponseMessages(bool full)
    {
        // Arrange
        ChatMessage[] conversation =
        [
            new(ChatRole.System, "Report the state of the batch."),
            new(ChatRole.Assistant, "The batch completed."),
        ];
        var splitter = full ? ConversationSplitters.Full : ConversationSplitters.LastTurn;

        // Act
        var (query, response) = splitter.Split(conversation);

        // Assert
        Assert.Empty(query);
        Assert.Equal(conversation, response);
    }

    /// <summary>A completed item passes only when every evaluator explicitly reports a pass.</summary>
    [Theory]
    [InlineData(true, true)]
    [InlineData(false, false)]
    [InlineData(null, false)]
    public void DetailedItemPassRequiresAllEvaluatorDecisions(bool? secondDecision, bool expectedPassed)
    {
        // Arrange
        EvalItemResult complete = new("evaluated", "completed",
            [new EvalScoreResult("relevance", 4, Passed: true), new EvalScoreResult("clarity", 4, secondDecision)]);
        EvalItemResult noScores = new("no-results", "completed", []);

        // Act
        bool completePassed = complete.IsPassed;
        bool noScoresPassed = noScores.IsPassed;

        // Assert
        Assert.Equal(expectedPassed, completePassed);
        Assert.False(noScoresPassed);
    }

    private static EvalItem CreateItem(
        string query = "What is the weather?",
        string response = "The weather in Seattle is sunny and 72°F.",
        IReadOnlyList<ChatMessage>? conversation = null)
    {
        conversation ??= new List<ChatMessage>
        {
            new(ChatRole.User, query),
            new(ChatRole.Assistant, response),
        };

        return new EvalItem(query, response, conversation);
    }

    // ---------------------------------------------------------------
    // EvalItem tests
    // ---------------------------------------------------------------

    [Fact]
    public void EvalItem_Constructor_SetsProperties()
    {
        // Arrange & Act
        var item = CreateItem();

        // Assert
        Assert.Equal("What is the weather?", item.Query);
        Assert.Equal("The weather in Seattle is sunny and 72°F.", item.Response);
        Assert.Equal(2, item.Conversation.Count);
        Assert.Null(item.ExpectedOutput);
        Assert.Null(item.Context);
        Assert.Null(item.Tools);
    }

    [Fact]
    public void EvalItem_OptionalProperties_CanBeSet()
    {
        // Arrange & Act
        var item = CreateItem();
        item.ExpectedOutput = "sunny";
        item.Context = "Weather data for Seattle";

        // Assert
        Assert.Equal("sunny", item.ExpectedOutput);
        Assert.Equal("Weather data for Seattle", item.Context);
    }

    // ---------------------------------------------------------------
    // LocalEvaluator tests
    // ---------------------------------------------------------------

    [Fact]
    public async Task LocalEvaluator_WithPassingCheck_ReturnsPassedResultAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            FunctionEvaluator.Create("always_pass", (string _) => true));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.Equal("LocalEvaluator", results.ProviderName);
        Assert.Equal(1, results.Total);
        Assert.Equal(1, results.Passed);
        Assert.Equal(0, results.Failed);
        Assert.True(results.AllPassed);
    }

    [Fact]
    public async Task LocalEvaluator_WithFailingCheck_ReturnsFailedResultAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            FunctionEvaluator.Create("always_fail", (string _) => false));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.Equal(1, results.Total);
        Assert.Equal(0, results.Passed);
        Assert.Equal(1, results.Failed);
        Assert.False(results.AllPassed);
    }

    [Fact]
    public async Task LocalEvaluator_WithMultipleChecks_AllChecksRunAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            FunctionEvaluator.Create("check1", (string _) => true),
            FunctionEvaluator.Create("check2", (string _) => true));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.Equal(1, results.Total);
        Assert.True(results.AllPassed);
        var itemResult = results.Items[0];
        Assert.Equal(2, itemResult.Metrics.Count);
        Assert.True(itemResult.Metrics.ContainsKey("check1"));
        Assert.True(itemResult.Metrics.ContainsKey("check2"));
    }

    [Fact]
    public async Task LocalEvaluator_WithMultipleItems_EvaluatesAllAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            EvalChecks.KeywordCheck("weather"));

        var items = new List<EvalItem>
        {
            CreateItem(response: "The weather is sunny."),
            CreateItem(response: "I don't know about that topic."),
        };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.Equal(2, results.Total);
        Assert.Equal(1, results.Passed);
        Assert.Equal(1, results.Failed);
    }

    [Fact]
    public async Task LocalEvaluator_WithZeroChecks_ItemsHaveZeroMetricsAndFailAsync()
    {
        // A LocalEvaluator with no checks produces items with 0 metrics.
        // Items with 0 metrics count as failed (the Metrics.Count > 0 guard in ItemPassed).
        var evaluator = new LocalEvaluator();
        var items = new List<EvalItem> { CreateItem(response: "anything") };

        var results = await evaluator.EvaluateAsync(items);

        Assert.Equal(1, results.Total);
        Assert.Equal(0, results.Passed);
        Assert.Equal(1, results.Failed);
        var item = Assert.Single(results.Items);
        Assert.Empty(item.Metrics);
    }

    [Fact]
    public async Task LocalEvaluator_WithCancelledToken_ThrowsOperationCanceledExceptionAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            FunctionEvaluator.Create("check", (string _) => true));
        var items = new List<EvalItem> { CreateItem() };
        using var cts = new CancellationTokenSource();
        cts.Cancel();

        // Act & Assert
        await Assert.ThrowsAsync<OperationCanceledException>(
            () => evaluator.EvaluateAsync(items, cancellationToken: cts.Token));
    }

    // ---------------------------------------------------------------
    // FunctionEvaluator tests
    // ---------------------------------------------------------------

    [Fact]
    public async Task FunctionEvaluator_ResponseOnly_PassesResponseAsync()
    {
        // Arrange
        var check = FunctionEvaluator.Create("length_check",
            (string response) => response.Length > 10);

        var evaluator = new LocalEvaluator(check);
        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.True(results.AllPassed);
    }

    [Fact]
    public async Task FunctionEvaluator_WithExpected_PassesExpectedAsync()
    {
        // Arrange
        var check = FunctionEvaluator.Create("contains_expected",
            (string response, string? expectedOutput) =>
                expectedOutput != null && response.Contains(expectedOutput, StringComparison.OrdinalIgnoreCase));

        var evaluator = new LocalEvaluator(check);
        var item = CreateItem();
        item.ExpectedOutput = "sunny";
        var items = new List<EvalItem> { item };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.True(results.AllPassed);
    }

    [Fact]
    public async Task FunctionEvaluator_FullItem_AccessesAllFieldsAsync()
    {
        // Arrange
        var check = FunctionEvaluator.Create("full_check",
            (EvalItem item) => item.Query.Contains("weather", StringComparison.OrdinalIgnoreCase)
                && item.Response.Length > 0);

        var evaluator = new LocalEvaluator(check);
        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.True(results.AllPassed);
    }

    [Fact]
    public async Task FunctionEvaluator_WithCheckResult_ReturnsCustomReasonAsync()
    {
        // Arrange
        var check = FunctionEvaluator.Create("custom_check",
            (EvalItem item) => new EvalCheckResult(true, "Custom reason", "custom_check"));

        var evaluator = new LocalEvaluator(check);
        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.True(results.AllPassed);
        var metric = results.Items[0].Get<BooleanMetric>("custom_check");
        Assert.Equal("Custom reason", metric.Reason);
    }

    // ---------------------------------------------------------------
    // EvalChecks tests
    // ---------------------------------------------------------------

    [Fact]
    public async Task KeywordCheck_AllKeywordsPresent_PassesAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            EvalChecks.KeywordCheck("weather", "sunny"));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.True(results.AllPassed);
    }

    [Fact]
    public async Task KeywordCheck_MissingKeyword_FailsAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            EvalChecks.KeywordCheck("snow"));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.False(results.AllPassed);
    }

    [Fact]
    public async Task KeywordCheck_CaseInsensitiveByDefault_PassesAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            EvalChecks.KeywordCheck("WEATHER", "SUNNY"));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.True(results.AllPassed);
    }

    [Fact]
    public async Task KeywordCheck_CaseSensitive_FailsOnWrongCaseAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            EvalChecks.KeywordCheck(caseSensitive: true, "WEATHER"));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.False(results.AllPassed);
    }

    [Fact]
    public async Task ToolCalledCheck_ToolPresent_PassesAsync()
    {
        // Arrange
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "What is the weather?"),
            new(ChatRole.Assistant, new List<AIContent>
            {
                new FunctionCallContent("call1", "get_weather", new Dictionary<string, object?> { ["city"] = "Seattle" }),
            }),
            new(ChatRole.Tool, new List<AIContent>
            {
                new FunctionResultContent("call1", "72°F and sunny"),
            }),
            new(ChatRole.Assistant, "The weather is sunny and 72°F."),
        };

        var item = CreateItem(conversation: conversation);
        var evaluator = new LocalEvaluator(
            EvalChecks.ToolCalledCheck("get_weather"));

        // Act
        var results = await evaluator.EvaluateAsync(new List<EvalItem> { item });

        // Assert
        Assert.True(results.AllPassed);
    }

    [Fact]
    public async Task ToolCalledCheck_ToolMissing_FailsAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            EvalChecks.ToolCalledCheck("get_weather"));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.False(results.AllPassed);
    }

    // ---------------------------------------------------------------
    // AgentEvaluationResults tests
    // ---------------------------------------------------------------

    [Fact]
    public void AgentEvaluationResults_AllPassed_WhenAllMetricsGood()
    {
        // Arrange
        var evalResult = new EvaluationResult();
        evalResult.Metrics["check"] = new BooleanMetric("check", true)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Good,
                Failed = false,
            },
        };

        // Act
        var results = new AgentEvaluationResults("test", new[] { evalResult });

        // Assert
        Assert.True(results.AllPassed);
        Assert.Equal(1, results.Passed);
        Assert.Equal(0, results.Failed);
    }

    [Fact]
    public void AgentEvaluationResults_NotAllPassed_WhenMetricFailed()
    {
        // Arrange
        var evalResult = new EvaluationResult();
        evalResult.Metrics["check"] = new BooleanMetric("check", false)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Unacceptable,
                Failed = true,
            },
        };

        // Act
        var results = new AgentEvaluationResults("test", new[] { evalResult });

        // Assert
        Assert.False(results.AllPassed);
        Assert.Equal(0, results.Passed);
        Assert.Equal(1, results.Failed);
    }

    [Fact]
    public void AssertAllPassed_ThrowsOnFailure()
    {
        // Arrange
        var evalResult = new EvaluationResult();
        evalResult.Metrics["check"] = new BooleanMetric("check", false)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Unacceptable,
                Failed = true,
            },
        };

        var results = new AgentEvaluationResults("test", new[] { evalResult });

        // Act & Assert
        var ex = Assert.Throws<InvalidOperationException>(() => results.AssertAllPassed());
        Assert.Contains("0 passed", ex.Message);
        Assert.Contains("1 failed", ex.Message);
    }

    [Fact]
    public void AssertAllPassed_DoesNotThrowOnSuccess()
    {
        // Arrange
        var evalResult = new EvaluationResult();
        evalResult.Metrics["check"] = new BooleanMetric("check", true)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Good,
                Failed = false,
            },
        };

        var results = new AgentEvaluationResults("test", new[] { evalResult });

        // Act & Assert (no exception)
        results.AssertAllPassed();
    }

    [Fact]
    public void AssertAllPassed_WithReportAndSubResults_IdentifiesOnlyFailingAgents()
    {
        // Arrange
        var passing = new AgentEvaluationResults("test", [new EvaluationResult(new BooleanMetric("check", true))]);
        var failing = new AgentEvaluationResults("test", [new EvaluationResult(new BooleanMetric("check", false))]);
        var reportUrl = new Uri("https://example.com/evaluations/weather");
        var results = new AgentEvaluationResults("workflow", [])
        {
            ReportUrl = reportUrl,
            SubResults = new Dictionary<string, AgentEvaluationResults>
            {
                ["forecast"] = passing,
                ["summary"] = failing,
            },
        };

        // Act
        var exception = Assert.Throws<InvalidOperationException>(() => results.AssertAllPassed("Weather evaluation failed."));

        // Assert
        Assert.StartsWith("Weather evaluation failed.", exception.Message);
        Assert.Contains(reportUrl.AbsoluteUri, exception.Message);
        Assert.Contains("Failed agents: summary.", exception.Message);
        Assert.DoesNotContain("forecast", exception.Message);
    }

    [Fact]
    public void AgentEvaluationResults_NumericMetric_HighScorePasses()
    {
        // Arrange
        var evalResult = new EvaluationResult();
        evalResult.Metrics["relevance"] = new NumericMetric("relevance", 4.5);

        // Act
        var results = new AgentEvaluationResults("test", new[] { evalResult });

        // Assert
        Assert.True(results.AllPassed);
    }

    [Fact]
    public void AgentEvaluationResults_NumericMetric_WithFailedInterpretation_Fails()
    {
        // Arrange — numeric metric with Interpretation.Failed = true should fail.
        var evalResult = new EvaluationResult();
        evalResult.Metrics["relevance"] = new NumericMetric("relevance", 2.0)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Unacceptable,
                Failed = true,
            },
        };

        // Act
        var results = new AgentEvaluationResults("test", new[] { evalResult });

        // Assert
        Assert.False(results.AllPassed);
    }

    [Fact]
    public void AgentEvaluationResults_NumericMetric_WithoutInterpretation_Passes()
    {
        // Arrange — numeric metric without Interpretation is informational; should not fail.
        var evalResult = new EvaluationResult();
        evalResult.Metrics["relevance"] = new NumericMetric("relevance", 2.0);

        // Act
        var results = new AgentEvaluationResults("test", new[] { evalResult });

        // Assert
        Assert.True(results.AllPassed);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void AgentEvaluationResults_MetricWithErrorDiagnostic_Fails(bool withNonFailingInterpretation)
    {
        // Arrange
        EvaluationMetric metric = withNonFailingInterpretation
            ? new NumericMetric("Relevance", 5.0)
            {
                Interpretation = new EvaluationMetricInterpretation(EvaluationRating.Exceptional, failed: false),
            }
            : new EvaluationMetric("Relevance");
        metric.AddDiagnostics(EvaluationDiagnostic.Error("Evaluator failed."));
        var evalResult = new EvaluationResult(metric);

        // Act
        var results = new AgentEvaluationResults("test", [evalResult]);

        // Assert
        Assert.Equal(1, results.Total);
        Assert.Equal(0, results.Passed);
        Assert.Equal(1, results.Failed);
        Assert.False(results.AllPassed);
        var exception = Assert.Throws<InvalidOperationException>(() => results.AssertAllPassed());
        Assert.Contains("0 passed", exception.Message, StringComparison.Ordinal);
        Assert.Contains("1 failed", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void AgentEvaluationResults_MetricWithNonErrorDiagnostics_Passes()
    {
        // Arrange
        var scoredMetric = new NumericMetric("Relevance", 5.0)
        {
            Interpretation = new EvaluationMetricInterpretation(EvaluationRating.Exceptional, failed: false),
        };
        scoredMetric.AddDiagnostics(
            EvaluationDiagnostic.Informational("Model's evaluation chain of thought."),
            EvaluationDiagnostic.Warning("Non-fatal evaluation warning."));

        var informationalMetric = new NumericMetric("LatencyMs", 120.0);
        informationalMetric.AddDiagnostics(
            EvaluationDiagnostic.Informational("Timing note."),
            EvaluationDiagnostic.Warning("Timing jitter."));

        var evalResult = new EvaluationResult(scoredMetric, informationalMetric);

        // Act
        var results = new AgentEvaluationResults("test", [evalResult]);

        // Assert
        Assert.Equal(1, results.Total);
        Assert.Equal(1, results.Passed);
        Assert.Equal(0, results.Failed);
        Assert.True(results.AllPassed);
        results.AssertAllPassed();
    }

    [Fact]
    public void AgentEvaluationResults_SubResults_AllPassedChecksChildren()
    {
        // Arrange
        var passResult = new EvaluationResult();
        passResult.Metrics["check"] = new BooleanMetric("check", true)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Good,
                Failed = false,
            },
        };

        var failResult = new EvaluationResult();
        failResult.Metrics["check"] = new BooleanMetric("check", false)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Unacceptable,
                Failed = true,
            },
        };

        var results = new AgentEvaluationResults("test", Array.Empty<EvaluationResult>())
        {
            SubResults = new Dictionary<string, AgentEvaluationResults>
            {
                ["agent1"] = new("test", new[] { passResult }),
                ["agent2"] = new("test", new[] { failResult }),
            },
        };

        // Assert
        Assert.False(results.AllPassed);
    }

    // ---------------------------------------------------------------
    // RubricScore tests
    // ---------------------------------------------------------------

    [Fact]
    public void RubricScore_Constructor_SetsAllProperties()
    {
        // Arrange & Act
        var dim = new RubricScore("clarity", Score: 4, Applicable: true, Weight: 2, Reason: "clear");

        // Assert
        Assert.Equal("clarity", dim.Id);
        Assert.Equal(4, dim.Score);
        Assert.True(dim.Applicable);
        Assert.Equal(2, dim.Weight);
        Assert.Equal("clear", dim.Reason);
    }

    [Fact]
    public void RubricScore_NonApplicable_AllowsNullScore()
    {
        // Arrange & Act
        var dim = new RubricScore("safety", Score: null, Applicable: false, Weight: 1, Reason: "n/a");

        // Assert
        Assert.Null(dim.Score);
        Assert.False(dim.Applicable);
    }

    [Fact]
    public void EvalScoreResult_Dimensions_DefaultsToNull()
    {
        // Arrange & Act
        var score = new EvalScoreResult("relevance", 0.8, Passed: true);

        // Assert
        Assert.Null(score.Dimensions);
    }

    [Fact]
    public void EvalScoreResult_Dimensions_CanBeInitialized()
    {
        // Arrange
        var dimensions = new List<RubricScore>
        {
            new("clarity", 4, true, 1, "ok"),
            new("safety", null, false, 1, "n/a"),
        };

        // Act
        var score = new EvalScoreResult("custom-rubric", 0.75, Passed: true)
        {
            Dimensions = dimensions,
        };

        // Assert
        Assert.NotNull(score.Dimensions);
        Assert.Equal(2, score.Dimensions.Count);
        Assert.Equal("clarity", score.Dimensions[0].Id);
        Assert.False(score.Dimensions[1].Applicable);
    }

    // ---------------------------------------------------------------
    // GeneratedEvaluatorRef tests
    // ---------------------------------------------------------------

    [Fact]
    public void GeneratedEvaluatorRef_Constructor_DefaultsVersionAndDisplayNameToNull()
    {
        // Arrange & Act
        var @ref = new GeneratedEvaluatorRef("policy-rubric");

        // Assert
        Assert.Equal("policy-rubric", @ref.Name);
        Assert.Null(@ref.Version);
        Assert.Null(@ref.DisplayName);
    }

    [Fact]
    public void GeneratedEvaluatorRef_Constructor_AcceptsVersionAndDisplayName()
    {
        // Arrange & Act
        var @ref = new GeneratedEvaluatorRef("policy-rubric", Version: "3", DisplayName: "Policy Quality");

        // Assert
        Assert.Equal("3", @ref.Version);
        Assert.Equal("Policy Quality", @ref.DisplayName);
    }

    [Fact]
    public void GeneratedEvaluatorRef_Latest_ProducesVersionlessReference()
    {
        // Arrange & Act
        var @ref = GeneratedEvaluatorRef.Latest("policy-rubric", displayName: "Policy");

        // Assert
        Assert.Equal("policy-rubric", @ref.Name);
        Assert.Null(@ref.Version);
        Assert.Equal("Policy", @ref.DisplayName);
    }

    // ---------------------------------------------------------------
    // Assertion helper tests (AssertScoreAtLeast / AssertDimensionScoreAtLeast / AssertNoFailedItems)
    // ---------------------------------------------------------------

    private static AgentEvaluationResults BuildResultsWithDetailed(params EvalItemResult[] detailed)
        => new("test", Array.Empty<EvaluationResult>())
        {
            DetailedItems = detailed,
        };

    [Fact]
    public void AssertScoreAtLeast_AboveThreshold_DoesNotThrow()
    {
        // Arrange
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("relevance", 0.9, Passed: true),
            new EvalScoreResult("coherence", 0.85, Passed: true),
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert
        results.AssertScoreAtLeast(0.8);
    }

    [Fact]
    public void AssertScoreAtLeast_BelowThreshold_ThrowsWithOffender()
    {
        // Arrange
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("relevance", 0.5, Passed: false),
            new EvalScoreResult("coherence", 0.9, Passed: true),
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert
        var ex = Assert.Throws<InvalidOperationException>(() => results.AssertScoreAtLeast(0.8));
        Assert.Contains("item-1/relevance=0.500", ex.Message);
        Assert.Contains("0.8", ex.Message);
    }

    [Fact]
    public void AssertScoreAtLeast_EvaluatorFilter_OnlyChecksMatchingName()
    {
        // Arrange — coherence is below threshold but we filter to relevance.
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("relevance", 0.9, Passed: true),
            new EvalScoreResult("coherence", 0.4, Passed: false),
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert — filtered to relevance, so no throw.
        results.AssertScoreAtLeast(0.8, evaluator: "relevance");
    }

    [Fact]
    public void AssertScoreAtLeast_RecursesIntoSubResults()
    {
        // Arrange
        var failing = new EvalItemResult("sub-1", "pass", new[]
        {
            new EvalScoreResult("relevance", 0.2, Passed: false),
        });
        var sub = BuildResultsWithDetailed(failing);

        var top = new AgentEvaluationResults("top", Array.Empty<EvaluationResult>())
        {
            SubResults = new Dictionary<string, AgentEvaluationResults> { ["agent"] = sub },
        };

        // Act & Assert
        var ex = Assert.Throws<InvalidOperationException>(() => top.AssertScoreAtLeast(0.8));
        Assert.Contains("sub-1/relevance", ex.Message);
    }

    [Fact]
    public void AssertDimensionScoreAtLeast_AboveThreshold_DoesNotThrow()
    {
        // Arrange
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("policy", 0.9, Passed: true)
            {
                Dimensions =
                [
                    new RubricScore("clarity", Score: 4, Applicable: true, Weight: 1, Reason: "ok"),
                    new RubricScore("safety", Score: 5, Applicable: true, Weight: 1, Reason: "ok"),
                ],
            },
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert
        results.AssertDimensionScoreAtLeast("clarity", 3.0);
    }

    [Fact]
    public void AssertDimensionScoreAtLeast_BelowThreshold_ThrowsWithOffender()
    {
        // Arrange
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("policy", 0.6, Passed: false)
            {
                Dimensions =
                [
                    new RubricScore("clarity", Score: 2, Applicable: true, Weight: 1, Reason: "weak"),
                ],
            },
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert
        var ex = Assert.Throws<InvalidOperationException>(
            () => results.AssertDimensionScoreAtLeast("clarity", 3.0, evaluator: "policy"));
        Assert.Contains("item-1/policy/clarity=2", ex.Message);
    }

    [Fact]
    public void AssertDimensionScoreAtLeast_NonApplicable_SkippedByDefault()
    {
        // Arrange — score=null + applicable=false should NOT trip the assertion by default.
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("policy", 1.0, Passed: true)
            {
                Dimensions =
                [
                    new RubricScore("optional", Score: null, Applicable: false, Weight: 1, Reason: "n/a"),
                ],
            },
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert
        results.AssertDimensionScoreAtLeast("optional", 3.0);
    }

    /// <summary>A dimension marked applicable cannot pass a score gate without a numeric score.</summary>
    [Fact]
    public void AssertDimensionScoreAtLeast_ApplicableNullScoreReportsOffender()
    {
        // Arrange
        var detailed = new EvalItemResult("item-1", "pass",
        [
            new EvalScoreResult("writing", 1.0, Passed: true)
            {
                Dimensions = [new RubricScore("clarity", Score: null, Applicable: true, Weight: 1, Reason: "not scored")],
            },
        ]);
        var results = BuildResultsWithDetailed(detailed);

        // Act
        var error = Assert.Throws<InvalidOperationException>(
            () => results.AssertDimensionScoreAtLeast("clarity", 3.0, evaluator: "writing", requireApplicable: true));

        // Assert
        Assert.Contains("item-1/writing/clarity=null", error.Message, StringComparison.Ordinal);
        Assert.DoesNotContain("not applicable", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void AssertDimensionScoreAtLeast_RequireApplicable_ThrowsWhenMissing()
    {
        // Arrange — dimension never produced an applicable score on the item.
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("policy", 1.0, Passed: true)
            {
                Dimensions =
                [
                    new RubricScore("optional", Score: null, Applicable: false, Weight: 1, Reason: "n/a"),
                ],
            },
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert
        var ex = Assert.Throws<InvalidOperationException>(
            () => results.AssertDimensionScoreAtLeast("optional", 3.0, requireApplicable: true));
        Assert.Contains("not applicable", ex.Message);
        Assert.Contains("item-1", ex.Message);
    }

    [Fact]
    public void AssertDimensionScoreAtLeast_UnknownDimension_ThrowsWhenDimensionDataExists()
    {
        // Arrange
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("policy", 1.0, Passed: true)
            {
                Dimensions =
                [
                    new RubricScore("clarity", Score: 4, Applicable: true, Weight: 1, Reason: "ok"),
                ],
            },
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert
        var ex = Assert.Throws<InvalidOperationException>(
            () => results.AssertDimensionScoreAtLeast("typo_dimension", 3.0));
        Assert.Contains("typo_dimension", ex.Message);
        Assert.Contains("not found", ex.Message);
    }

    /// <summary>Workflow-level gates find dimension data in child results and respect evaluator filtering.</summary>
    [Fact]
    public void AssertDimensionScoreAtLeast_UsesMatchingChildEvaluator()
    {
        // Arrange
        var child = BuildResultsWithDetailed(new EvalItemResult("draft-1", "completed",
        [
            new EvalScoreResult("writing", 0.9, Passed: true)
            {
                Dimensions = [new RubricScore("clarity", Score: 4, Applicable: true, Weight: 1, Reason: "clear")],
            },
            new EvalScoreResult("policy", 0.4, Passed: false)
            {
                Dimensions = [new RubricScore("clarity", Score: 2, Applicable: true, Weight: 1, Reason: "unclear")],
            },
        ]));
        var top = new AgentEvaluationResults("workflow", [])
        {
            SubResults = new Dictionary<string, AgentEvaluationResults>
            {
                ["empty"] = BuildResultsWithDetailed(),
                ["writer"] = child,
            },
        };

        // Act
        top.AssertDimensionScoreAtLeast("clarity", 3, evaluator: "writing");
        var low = Assert.Throws<InvalidOperationException>(() => top.AssertDimensionScoreAtLeast("clarity", 3, evaluator: "policy"));
        var missing = Assert.Throws<InvalidOperationException>(() => top.AssertDimensionScoreAtLeast("accuracy", 3, evaluator: "writing"));

        // Assert
        Assert.Contains("draft-1/policy/clarity=2", low.Message, StringComparison.Ordinal);
        Assert.DoesNotContain("not found", low.Message, StringComparison.Ordinal);
        Assert.Contains("Dimension 'accuracy' was not found", missing.Message, StringComparison.Ordinal);
        Assert.Contains("evaluator 'writing'", missing.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void AssertNoFailedItems_AllPassing_DoesNotThrow()
    {
        // Arrange
        var detailed = new EvalItemResult("item-1", "pass", new[]
        {
            new EvalScoreResult("relevance", 0.9, Passed: true),
        });
        var results = BuildResultsWithDetailed(detailed);

        // Act & Assert
        results.AssertNoFailedItems();
    }

    [Fact]
    public void AssertNoFailedItems_FailedOrErrored_ThrowsWithStatuses()
    {
        // Arrange
        var failed = new EvalItemResult("item-1", "fail", new[]
        {
            new EvalScoreResult("relevance", 0.2, Passed: false),
        });
        var errored = new EvalItemResult("item-2", "errored", Array.Empty<EvalScoreResult>());
        var results = BuildResultsWithDetailed(failed, errored);

        // Act & Assert
        var ex = Assert.Throws<InvalidOperationException>(() => results.AssertNoFailedItems());
        Assert.Contains("item-1:fail", ex.Message);
        Assert.Contains("item-2:errored", ex.Message);
    }

    /// <summary>A large evaluation failure reports representative items and the number omitted.</summary>
    [Fact]
    public void AssertNoFailedItems_SummarizesLongFailureList()
    {
        // Arrange
        var results = BuildResultsWithDetailed(
            Enumerable.Range(1, 8).Select(i => new EvalItemResult($"example-{i}", "fail", [new EvalScoreResult("relevance", 0.2, Passed: false)])).ToArray());

        // Act
        var exception = Assert.Throws<InvalidOperationException>(() => results.AssertNoFailedItems());

        // Assert
        Assert.Contains("example-1:fail", exception.Message, StringComparison.Ordinal);
        Assert.Contains("example-5:fail", exception.Message, StringComparison.Ordinal);
        Assert.DoesNotContain("example-6:fail", exception.Message, StringComparison.Ordinal);
        Assert.Contains("(+3 more)", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void AssertNoFailedItems_RecursesIntoSubResults()
    {
        // Arrange
        var failed = new EvalItemResult("sub-1", "fail", new[]
        {
            new EvalScoreResult("relevance", 0.1, Passed: false),
        });
        var sub = BuildResultsWithDetailed(failed);
        var top = new AgentEvaluationResults("top", Array.Empty<EvaluationResult>())
        {
            SubResults = new Dictionary<string, AgentEvaluationResults> { ["agent"] = sub },
        };

        // Act & Assert
        var ex = Assert.Throws<InvalidOperationException>(() => top.AssertNoFailedItems());
        Assert.Contains("sub-1:fail", ex.Message);
    }

    // ---------------------------------------------------------------
    // Mixed evaluator tests
    // ---------------------------------------------------------------

    [Fact]
    public async Task LocalEvaluator_MixedChecks_ReportsCorrectCountsAsync()
    {
        // Arrange
        var evaluator = new LocalEvaluator(
            EvalChecks.KeywordCheck("weather"),
            EvalChecks.KeywordCheck("snow"),
            FunctionEvaluator.Create("is_long", (string r) => r.Length > 5));

        var items = new List<EvalItem> { CreateItem() };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert
        Assert.Equal(1, results.Total);

        // One item with 3 checks: "weather" passes, "snow" fails, "is_long" passes
        // The item has one failed metric so it should count as failed
        Assert.Equal(0, results.Passed);
        Assert.Equal(1, results.Failed);
    }

    // ---------------------------------------------------------------
    // Conversation Split tests
    // ---------------------------------------------------------------

    private static List<ChatMessage> CreateMultiTurnConversation()
    {
        return new List<ChatMessage>
        {
            new(ChatRole.User, "What's the weather in Seattle?"),
            new(ChatRole.Assistant, "Seattle is 62°F and cloudy."),
            new(ChatRole.User, "And Paris?"),
            new(ChatRole.Assistant, "Paris is 68°F and partly sunny."),
            new(ChatRole.User, "Compare them."),
            new(ChatRole.Assistant, "Seattle is cooler; Paris is warmer and sunnier."),
        };
    }

    [Fact]
    public void Split_LastTurn_SplitsAtLastUserMessage()
    {
        // Arrange
        var conversation = CreateMultiTurnConversation();
        var item = new EvalItem("Compare them.", "Seattle is cooler; Paris is warmer and sunnier.", conversation);

        // Act
        var (query, response) = item.Split(ConversationSplitters.LastTurn);

        // Assert — query includes everything up to and including "Compare them."
        Assert.Equal(5, query.Count);
        Assert.Equal(ChatRole.User, query[query.Count - 1].Role);
        Assert.Contains("Compare", query[query.Count - 1].Text);

        // Response is the final assistant message
        Assert.Single(response);
        Assert.Equal(ChatRole.Assistant, response[0].Role);
    }

    [Fact]
    public void Split_Full_SplitsAtFirstUserMessage()
    {
        // Arrange
        var conversation = CreateMultiTurnConversation();
        var item = new EvalItem("What's the weather in Seattle?", "Full trajectory", conversation);

        // Act
        var (query, response) = item.Split(ConversationSplitters.Full);

        // Assert — query is just the first user message
        Assert.Single(query);
        Assert.Contains("Seattle", query[0].Text);

        // Response is everything after
        Assert.Equal(5, response.Count);
    }

    [Fact]
    public void Split_Full_IncludesSystemMessagesInQuery()
    {
        // Arrange
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.System, "You are a weather assistant."),
            new(ChatRole.User, "What's the weather?"),
            new(ChatRole.Assistant, "It's sunny."),
        };

        var item = new EvalItem("What's the weather?", "It's sunny.", conversation);

        // Act
        var (query, response) = item.Split(ConversationSplitters.Full);

        // Assert — system message + first user message
        Assert.Equal(2, query.Count);
        Assert.Equal(ChatRole.System, query[0].Role);
        Assert.Equal(ChatRole.User, query[1].Role);
        Assert.Single(response);
    }

    [Fact]
    public void Split_DefaultIsLastTurn()
    {
        // Arrange
        var conversation = CreateMultiTurnConversation();
        var item = new EvalItem("Compare them.", "response", conversation);

        // Act — no split specified
        var (query, response) = item.Split();

        // Assert — same as LastTurn
        Assert.Equal(5, query.Count);
        Assert.Single(response);
    }

    [Fact]
    public void Split_SplitterProperty_UsedWhenNoExplicitSplit()
    {
        // Arrange
        var conversation = CreateMultiTurnConversation();
        var item = new EvalItem("query", "response", conversation)
        {
            Splitter = ConversationSplitters.Full,
        };

        // Act — no explicit split, should use Splitter
        var (query, response) = item.Split();

        // Assert — Full split
        Assert.Single(query);
        Assert.Equal(5, response.Count);
    }

    [Fact]
    public void Split_ExplicitSplitter_OverridesSplitterProperty()
    {
        // Arrange
        var conversation = CreateMultiTurnConversation();
        var item = new EvalItem("query", "response", conversation)
        {
            Splitter = ConversationSplitters.Full,
        };

        // Act — explicit LastTurn overrides Full
        var (query, response) = item.Split(ConversationSplitters.LastTurn);

        // Assert — LastTurn behavior
        Assert.Equal(5, query.Count);
        Assert.Single(response);
    }

    [Fact]
    public void Split_WithToolMessages_PreservesToolPairs()
    {
        // Arrange
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "What's the weather?"),
            new(ChatRole.Assistant, new List<AIContent>
            {
                new FunctionCallContent("c1", "get_weather", new Dictionary<string, object?> { ["city"] = "Seattle" }),
            }),
            new(ChatRole.Tool, new List<AIContent>
            {
                new FunctionResultContent("c1", "62°F, cloudy"),
            }),
            new(ChatRole.Assistant, "Seattle is 62°F and cloudy."),
            new(ChatRole.User, "Thanks!"),
            new(ChatRole.Assistant, "You're welcome!"),
        };

        var item = new EvalItem("Thanks!", "You're welcome!", conversation);

        // Act
        var (query, response) = item.Split(ConversationSplitters.LastTurn);

        // Assert — tool messages stay in query context
        Assert.Equal(5, query.Count);
        Assert.Equal(ChatRole.Tool, query[2].Role);
        Assert.Single(response);
    }

    [Fact]
    public void ConversationSplitters_LastTurn_CanBeUsedAsCustomFallback()
    {
        // Arrange
        var conversation = CreateMultiTurnConversation();

        // Act — use ConversationSplitters.LastTurn directly
        var (query, response) = ConversationSplitters.LastTurn.Split(conversation);

        // Assert
        Assert.Equal(5, query.Count);
        Assert.Single(response);
    }

    // ---------------------------------------------------------------
    // PerTurnItems tests
    // ---------------------------------------------------------------

    [Fact]
    public void PerTurnItems_SplitsMultiTurnConversation()
    {
        // Arrange
        var conversation = CreateMultiTurnConversation();

        // Act
        var items = EvalItem.PerTurnItems(conversation);

        // Assert — 3 user messages = 3 items
        Assert.Equal(3, items.Count);

        // First turn: "What's the weather in Seattle?"
        Assert.Contains("Seattle", items[0].Query);
        Assert.Contains("62°F", items[0].Response);
        Assert.Equal(2, items[0].Conversation.Count);

        // Second turn: "And Paris?"
        Assert.Contains("Paris", items[1].Query);
        Assert.Contains("68°F", items[1].Response);
        Assert.Equal(4, items[1].Conversation.Count);

        // Third turn: "Compare them."
        Assert.Contains("Compare", items[2].Query);
        Assert.Contains("cooler", items[2].Response);
        Assert.Equal(6, items[2].Conversation.Count);
    }

    [Fact]
    public void PerTurnItems_PropagatesToolsAndContext()
    {
        // Arrange
        var conversation = CreateMultiTurnConversation();

        // Act
        var items = EvalItem.PerTurnItems(
            conversation,
            context: "Weather database");

        // Assert
        Assert.All(items, item => Assert.Equal("Weather database", item.Context));
    }

    [Fact]
    public void PerTurnItems_SingleTurn_ReturnsOneItem()
    {
        // Arrange
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "Hello"),
            new(ChatRole.Assistant, "Hi there!"),
        };

        // Act
        var items = EvalItem.PerTurnItems(conversation);

        // Assert
        Assert.Single(items);
        Assert.Equal("Hello", items[0].Query);
        Assert.Equal("Hi there!", items[0].Response);
    }

    // ---------------------------------------------------------------
    // Custom IConversationSplitter tests
    // ---------------------------------------------------------------

    [Fact]
    public void Split_CustomSplitter_IsUsed()
    {
        // Arrange — splitter that splits before a tool call message
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "Remember this"),
            new(ChatRole.Assistant, "Storing..."),
            new(ChatRole.User, "What did I say?"),
            new(ChatRole.Assistant, new List<AIContent>
            {
                new FunctionCallContent("c1", "retrieve_memory"),
            }),
            new(ChatRole.Tool, new List<AIContent>
            {
                new FunctionResultContent("c1", "You said: Remember this"),
            }),
            new(ChatRole.Assistant, "You said 'Remember this'."),
        };

        var splitter = new MemorySplitter();
        var item = new EvalItem("What did I say?", "You said 'Remember this'.", conversation);

        // Act
        var (query, response) = item.Split(splitter);

        // Assert — split before the tool call
        Assert.Equal(3, query.Count);
        Assert.Equal(3, response.Count);
    }

    [Fact]
    public void Split_CustomSplitter_WorksAsItemProperty()
    {
        // Arrange — custom splitter set on the item (simulating call-site override)
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "Remember this"),
            new(ChatRole.Assistant, "Storing..."),
            new(ChatRole.User, "What did I say?"),
            new(ChatRole.Assistant, new List<AIContent>
            {
                new FunctionCallContent("c1", "retrieve_memory"),
            }),
            new(ChatRole.Tool, new List<AIContent>
            {
                new FunctionResultContent("c1", "You said: Remember this"),
            }),
            new(ChatRole.Assistant, "You said 'Remember this'."),
        };

        var item = new EvalItem("What did I say?", "You said 'Remember this'.", conversation)
        {
            Splitter = new MemorySplitter(),
        };

        // Act — no explicit splitter, uses item.Splitter
        var (query, response) = item.Split();

        // Assert — custom splitter was used
        Assert.Equal(3, query.Count);
        Assert.Equal(3, response.Count);
    }

    private sealed class MemorySplitter : IConversationSplitter
    {
        public (IReadOnlyList<ChatMessage> QueryMessages, IReadOnlyList<ChatMessage> ResponseMessages) Split(
            IReadOnlyList<ChatMessage> conversation)
        {
            for (int i = 0; i < conversation.Count; i++)
            {
                var msg = conversation[i];
                if (msg.Role == ChatRole.Assistant && msg.Contents != null)
                {
                    foreach (var content in msg.Contents)
                    {
                        if (content is FunctionCallContent fc && fc.Name == "retrieve_memory")
                        {
                            return (
                                conversation.Take(i).ToList(),
                                conversation.Skip(i).ToList());
                        }
                    }
                }
            }

            // Fallback to last-turn split
            return ConversationSplitters.LastTurn.Split(conversation);
        }
    }

    // ---------------------------------------------------------------
    // ExpectedToolCall tests
    // ---------------------------------------------------------------

    [Fact]
    public void ExpectedToolCall_NameOnly()
    {
        var tc = new ExpectedToolCall("get_weather");
        Assert.Equal("get_weather", tc.Name);
        Assert.Null(tc.Arguments);
    }

    [Fact]
    public void ExpectedToolCall_NameAndArgs()
    {
        var args = new Dictionary<string, object> { ["location"] = "NYC" };
        var tc = new ExpectedToolCall("get_weather", args);
        Assert.Equal("get_weather", tc.Name);
        Assert.NotNull(tc.Arguments);
        Assert.Equal("NYC", tc.Arguments["location"]);
    }

    [Fact]
    public void EvalItem_ExpectedToolCalls_DefaultNull()
    {
        var item = CreateItem();
        Assert.Null(item.ExpectedToolCalls);
    }

    [Fact]
    public void EvalItem_ExpectedToolCalls_CanBeSet()
    {
        var item = CreateItem();
        item.ExpectedToolCalls = new List<ExpectedToolCall>
        {
            new("get_weather", new Dictionary<string, object> { ["location"] = "NYC" }),
            new("book_flight"),
        };

        Assert.NotNull(item.ExpectedToolCalls);
        Assert.Equal(2, item.ExpectedToolCalls.Count);
        Assert.Equal("get_weather", item.ExpectedToolCalls[0].Name);
        Assert.Null(item.ExpectedToolCalls[1].Arguments);
    }

    [Fact]
    public async Task LocalEvaluator_PopulatesInputItems_ForAuditingAsync()
    {
        // Arrange
        var check = FunctionEvaluator.Create("is_sunny",
            (string response) => response.Contains("sunny", StringComparison.OrdinalIgnoreCase));

        var evaluator = new LocalEvaluator(check);
        var items = new List<EvalItem>
        {
            CreateItem(query: "Weather?", response: "It's sunny!"),
            CreateItem(query: "Temp?", response: "72 degrees"),
        };

        // Act
        var results = await evaluator.EvaluateAsync(items);

        // Assert — InputItems carries the original query/response for auditing
        Assert.NotNull(results.InputItems);
        Assert.Equal(2, results.InputItems.Count);
        Assert.Equal("Weather?", results.InputItems[0].Query);
        Assert.Equal("It's sunny!", results.InputItems[0].Response);
        Assert.Equal("Temp?", results.InputItems[1].Query);
        Assert.Equal("72 degrees", results.InputItems[1].Response);

        // Results and InputItems are positionally correlated
        Assert.Equal(results.Items.Count, results.InputItems.Count);
    }

    // ---------------------------------------------------------------
    // AgentEvaluationResults tests
    // ---------------------------------------------------------------

    [Fact]
    public void AllPassed_EmptyItems_NoSubResults_ReturnsFalseAsync()
    {
        var results = new AgentEvaluationResults("test", Array.Empty<EvaluationResult>());
        Assert.False(results.AllPassed);
        Assert.Equal(0, results.Total);
    }

    [Fact]
    public void AllPassed_SubResultsAllPass_OverallFails_ReturnsFalseAsync()
    {
        // Overall has a failing item
        var failMetric = new BooleanMetric("check", false)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Unacceptable,
                Failed = true,
            },
        };
        var failResult = new EvaluationResult();
        failResult.Metrics["check"] = failMetric;

        var overall = new AgentEvaluationResults("test", new[] { failResult });

        // Sub-results all pass
        var passMetric = new BooleanMetric("check", true)
        {
            Interpretation = new EvaluationMetricInterpretation
            {
                Rating = EvaluationRating.Good,
                Failed = false,
            },
        };
        var passResult = new EvaluationResult();
        passResult.Metrics["check"] = passMetric;

        overall.SubResults = new Dictionary<string, AgentEvaluationResults>
        {
            ["agent1"] = new AgentEvaluationResults("sub", new[] { passResult }),
        };

        // Overall has a failing item, so AllPassed should be false
        Assert.False(overall.AllPassed);
    }

    // ---------------------------------------------------------------
    // Agent evaluation orchestration tests
    // ---------------------------------------------------------------

    [Fact]
    public async Task EvaluateAsync_WithRepetitions_SharesRunsAcrossEvaluatorsAsync()
    {
        // Arrange
        var queries = new[] { "Seattle weather?", "Portland weather?" };
        var outputs = new[] { "Sunny", "Rainy" };
        var tool = AIFunctionFactory.Create(() => "forecast", "get_forecast");
        var agent = new TestAIAgent
        {
            GetServiceFunc = (type, _) => type == typeof(ChatOptions) ? new ChatOptions { Tools = [tool] } : null,
        };
        var requests = new List<string>();
        agent.RunAsyncFunc = (messages, _, _, _) =>
        {
            var message = Assert.Single(messages);
            Assert.Equal(ChatRole.User, message.Role);
            requests.Add(message.Text);
            var output = Array.IndexOf(queries, message.Text);
            return Task.FromResult(new AgentResponse(
            [
                new(ChatRole.Assistant, [new FunctionCallContent("call-1", "get_forecast")]),
                new(ChatRole.Tool, [new FunctionResultContent("call-1", outputs[output])]),
                new(ChatRole.Assistant, outputs[output]),
            ]));
        };
        IAgentEvaluator[] evaluators =
        [
            new LocalEvaluator(EvalChecks.ContainsExpected()),
            new LocalEvaluator(EvalChecks.ToolCallArgsMatch()),
        ];
        var expectedCall = new ExpectedToolCall("get_forecast");

        // Act
        var results = await agent.EvaluateAsync(queries, evaluators,
            expectedOutput: outputs,
            expectedToolCalls: [[expectedCall], [expectedCall]],
            splitter: ConversationSplitters.Full,
            numRepetitions: 2);

        // Assert
        Assert.Equal([queries[0], queries[1], queries[0], queries[1]], requests);
        Assert.Equal(2, results.Count);
        Assert.All(results, result =>
        {
            Assert.True(result.AllPassed);
            Assert.Equal(4, result.Total);
            Assert.NotNull(result.InputItems);
            Assert.Equal(requests, result.InputItems.Select(item => item.Query));
            Assert.All(result.InputItems, item =>
            {
                Assert.Same(tool, Assert.Single(item.Tools!));
                Assert.Same(ConversationSplitters.Full, item.Splitter);
            });
        });
    }

    [Fact]
    public async Task EvaluateAsync_WithExistingResponse_PassesItToMeaiWithoutRunningAgentAsync()
    {
        // Arrange
        var agent = new TestAIAgent();
        using var chatClient = new StubChatClient();
        var configuration = new ChatConfiguration(chatClient);
        var evaluator = new StubEvaluator();
        var reply = new ChatMessage(ChatRole.Assistant, "Sunny");
        var expectedCall = new ExpectedToolCall("get_forecast");

        // Act
        var results = await agent.EvaluateAsync([new AgentResponse(reply)], ["Seattle weather?"], evaluator, configuration,
            expectedOutput: ["Sunny"], expectedToolCalls: [[expectedCall]]);

        // Assert
        var (messages, response, receivedConfiguration) = Assert.Single(evaluator.Calls);
        var query = Assert.Single(messages);
        Assert.Equal(ChatRole.User, query.Role);
        Assert.Equal("Seattle weather?", query.Text);
        Assert.Same(reply, Assert.Single(response.Messages));
        Assert.Same(configuration, receivedConfiguration);
        var item = Assert.Single(results.InputItems!);
        Assert.Equal("Sunny", item.ExpectedOutput);
        Assert.Equal(expectedCall, Assert.Single(item.ExpectedToolCalls!));
    }

    [Fact]
    public void BuildEvalItem_SetsPropertiesCorrectly()
    {
        var userMsg = new ChatMessage(ChatRole.User, "test query");
        var assistantMsg = new ChatMessage(ChatRole.Assistant, "response");
        var inputMessages = new List<ChatMessage> { userMsg };
        var response = new AgentResponse(assistantMsg);

        var item = AgentEvaluationExtensions.BuildEvalItem("test query", response, inputMessages, null);

        Assert.Equal("test query", item.Query);
        Assert.NotNull(item.RawResponse);
    }

    [Fact]
    public void BuildEvalItem_DoesNotMutateInputMessages()
    {
        // Arrange
        var userMsg = new ChatMessage(ChatRole.User, "hello");
        var assistantMsg = new ChatMessage(ChatRole.Assistant, "world");
        var inputMessages = new List<ChatMessage> { userMsg };
        var response = new AgentResponse(assistantMsg);

        // Act
        var item = AgentEvaluationExtensions.BuildEvalItem("hello", response, inputMessages, null);

        // Assert — input list is not mutated
        Assert.Single(inputMessages);
        Assert.Equal(userMsg, inputMessages[0]);

        // But the EvalItem's conversation includes the response message
        Assert.Equal(2, item.Conversation.Count);
    }

    // ---------------------------------------------------------------
    // BuildItemsFromResponses validation tests
    // ---------------------------------------------------------------

    [Fact]
    public void BuildItemsFromResponses_MismatchedQueryAndResponseCount_Throws()
    {
        var queries = new[] { "q1", "q2" };
        var responses = new[] { new AgentResponse(new ChatMessage(ChatRole.Assistant, "a1")) };

        var ex = Assert.Throws<ArgumentException>(
            () => AgentEvaluationExtensions.BuildItemsFromResponses(null!, responses, queries, null, null));
        Assert.Contains("queries", ex.Message);
        Assert.Contains("responses", ex.Message);
    }

    [Fact]
    public void BuildItemsFromResponses_MismatchedExpectedOutput_Throws()
    {
        var queries = new[] { "q1" };
        var responses = new[] { new AgentResponse(new ChatMessage(ChatRole.Assistant, "a1")) };
        var expectedOutput = new[] { "e1", "e2" };

        var ex = Assert.Throws<ArgumentException>(
            () => AgentEvaluationExtensions.BuildItemsFromResponses(null!, responses, queries, expectedOutput, null));
        Assert.Contains("expectedOutput", ex.Message);
    }

    [Fact]
    public void BuildItemsFromResponses_MismatchedExpectedToolCalls_Throws()
    {
        var queries = new[] { "q1" };
        var responses = new[] { new AgentResponse(new ChatMessage(ChatRole.Assistant, "a1")) };
        var expectedToolCalls = new[] { new[] { new ExpectedToolCall("t1") }, new[] { new ExpectedToolCall("t2") } };

        var ex = Assert.Throws<ArgumentException>(
            () => AgentEvaluationExtensions.BuildItemsFromResponses(
                null!, responses, queries, null, expectedToolCalls));
        Assert.Contains("expectedToolCalls", ex.Message);
    }

    // ---------------------------------------------------------------
    // EvalChecks tests
    // ---------------------------------------------------------------

    [Fact]
    public void NonEmpty_PassesForNonEmptyResponse()
    {
        var check = EvalChecks.NonEmpty();
        var item = new EvalItem(query: "hello", response: "world");
        var result = check(item);
        Assert.True(result.Passed);
    }

    [Fact]
    public void NonEmpty_FailsForEmptyResponse()
    {
        var check = EvalChecks.NonEmpty();
        var item = new EvalItem(query: "hello", response: string.Empty);
        var result = check(item);
        Assert.False(result.Passed);
    }

    [Fact]
    public void NonEmpty_FailsForWhitespaceResponse()
    {
        var check = EvalChecks.NonEmpty();
        var item = new EvalItem(query: "hello", response: "   ");
        var result = check(item);
        Assert.False(result.Passed);
    }

    [Fact]
    public void ContainsExpected_PassesWhenResponseContainsExpected()
    {
        var check = EvalChecks.ContainsExpected();
        var item = new EvalItem(query: "What is 2+2?", response: "The answer is 4.")
        {
            ExpectedOutput = "4",
        };
        var result = check(item);
        Assert.True(result.Passed);
    }

    [Fact]
    public void ContainsExpected_FailsWhenResponseMissesExpected()
    {
        var check = EvalChecks.ContainsExpected();
        var item = new EvalItem(query: "What is 2+2?", response: "I don't know.")
        {
            ExpectedOutput = "4",
        };
        var result = check(item);
        Assert.False(result.Passed);
    }

    [Fact]
    public void ContainsExpected_FailsWhenNoExpectedOutput()
    {
        var check = EvalChecks.ContainsExpected();
        var item = new EvalItem(query: "hello", response: "world");
        var result = check(item);
        Assert.False(result.Passed);
        Assert.Contains("not set", result.Reason, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void ContainsExpected_CaseSensitive_FailsOnCaseMismatch()
    {
        var check = EvalChecks.ContainsExpected(caseSensitive: true);
        var item = new EvalItem(query: "q", response: "HELLO")
        {
            ExpectedOutput = "hello",
        };
        var result = check(item);
        Assert.False(result.Passed);
    }

    [Fact]
    public void ContainsExpected_CaseInsensitive_PassesOnCaseMismatch()
    {
        var check = EvalChecks.ContainsExpected(caseSensitive: false);
        var item = new EvalItem(query: "q", response: "HELLO")
        {
            ExpectedOutput = "hello",
        };
        var result = check(item);
        Assert.True(result.Passed);
    }

    [Fact]
    public void HasImageContent_PassesWhenConversationContainsImage()
    {
        var check = EvalChecks.HasImageContent();
        var item = new EvalItem(
            conversation:
            [
                new(ChatRole.User,
                [
                    new TextContent("Describe this"),
                    new UriContent(new Uri("https://example.com/img.png"), "image/png"),
                ]),
                new(ChatRole.Assistant, "It's an image."),
            ]);
        var result = check(item);
        Assert.True(result.Passed);
    }

    [Fact]
    public void HasImageContent_FailsWhenNoImageInConversation()
    {
        var check = EvalChecks.HasImageContent();
        var item = new EvalItem(query: "hello", response: "world");
        var result = check(item);
        Assert.False(result.Passed);
    }

    [Fact]
    public void ToolCallsPresent_PassesWhenConversationHasToolCalls()
    {
        var check = EvalChecks.ToolCallsPresent();
        var item = new EvalItem(
            conversation:
            [
                new(ChatRole.User, "What's the weather?"),
                new(ChatRole.Assistant,
                [
                    new FunctionCallContent("c1", "get_weather", new Dictionary<string, object?> { ["location"] = "Seattle" }),
                ]),
                new(ChatRole.Tool,
                [
                    new FunctionResultContent("c1", "72F sunny"),
                ]),
                new(ChatRole.Assistant, "It's 72F and sunny."),
            ]);
        var result = check(item);
        Assert.True(result.Passed);
    }

    [Fact]
    public void ToolCallsPresent_FailsWhenNoToolCalls()
    {
        var check = EvalChecks.ToolCallsPresent();
        var item = new EvalItem(query: "hello", response: "world");
        var result = check(item);
        Assert.False(result.Passed);
    }

    [Fact]
    public void ToolCalledCheck_AnyMode_PassesWhenAtLeastOneFound()
    {
        var check = EvalChecks.ToolCalledCheck(ToolCalledMode.Any, "get_weather", "get_time");
        var item = new EvalItem(
            conversation:
            [
                new(ChatRole.User, "What time is it?"),
                new(ChatRole.Assistant, [new FunctionCallContent("c1", "get_time")]),
                new(ChatRole.Tool, [new FunctionResultContent("c1", "3pm")]),
                new(ChatRole.Assistant, "It's 3pm."),
            ]);
        var result = check(item);
        Assert.True(result.Passed);
    }

    [Fact]
    public void ToolCalledCheck_AnyMode_FailsWhenNoneFound()
    {
        var check = EvalChecks.ToolCalledCheck(ToolCalledMode.Any, "get_weather", "get_time");
        var item = new EvalItem(query: "hello", response: "world");
        var result = check(item);
        Assert.False(result.Passed);
    }

    [Fact]
    public void ToolCallArgsMatch_PassesWhenArgsSubsetMatch()
    {
        var check = EvalChecks.ToolCallArgsMatch();
        var item = new EvalItem(
            conversation:
            [
                new(ChatRole.User, "Weather in NYC?"),
                new(ChatRole.Assistant,
                [
                    new FunctionCallContent("c1", "get_weather", new Dictionary<string, object?> { ["location"] = "NYC", ["units"] = "F" }),
                ]),
                new(ChatRole.Tool, [new FunctionResultContent("c1", "72F")]),
                new(ChatRole.Assistant, "72F."),
            ])
        {
            ExpectedToolCalls = [new ExpectedToolCall("get_weather", new Dictionary<string, object> { ["location"] = "NYC" })],
        };
        var result = check(item);
        Assert.True(result.Passed);
        Assert.Equal("tool_call_args_match", result.CheckName);
    }

    [Fact]
    public void ToolCallArgsMatch_FailsWhenArgsMismatch()
    {
        var check = EvalChecks.ToolCallArgsMatch();
        var item = new EvalItem(
            conversation:
            [
                new(ChatRole.User, "Weather in NYC?"),
                new(ChatRole.Assistant,
                [
                    new FunctionCallContent("c1", "get_weather", new Dictionary<string, object?> { ["location"] = "LA" }),
                ]),
                new(ChatRole.Tool, [new FunctionResultContent("c1", "90F")]),
                new(ChatRole.Assistant, "90F."),
            ])
        {
            ExpectedToolCalls = [new ExpectedToolCall("get_weather", new Dictionary<string, object> { ["location"] = "NYC" })],
        };
        var result = check(item);
        Assert.False(result.Passed);
    }

    [Fact]
    public void ToolCallArgsMatch_MatchesTypedExpectationsAgainstJsonArguments()
    {
        // Arrange
        using var json = JsonDocument.Parse("""{"city":"Seattle","scale":1.5,"includeWind":true,"includeRain":false,"hours":[9,12]}""");
        var arguments = json.RootElement.EnumerateObject()
            .ToDictionary(property => property.Name, property => (object?)property.Value);
        var item = CreateItem(conversation:
        [
            new(ChatRole.User, "Forecast for Seattle"),
            new(ChatRole.Assistant, [new FunctionCallContent("call-1", "get_forecast", arguments)]),
            new(ChatRole.Tool, [new FunctionResultContent("call-1", "Sunny")]),
            new(ChatRole.Assistant, "Sunny"),
        ]);
        var expected = new Dictionary<string, object>
        {
            ["city"] = "Seattle",
            ["scale"] = 1.5,
            ["includeWind"] = true,
            ["includeRain"] = false,
            ["hours"] = "[9,12]",
        };
        item.ExpectedToolCalls = [new ExpectedToolCall("get_forecast", expected)];
        var check = EvalChecks.ToolCallArgsMatch();

        // Act
        var match = check(item);
        expected["includeRain"] = true;
        var mismatch = check(item);

        // Assert
        Assert.True(match.Passed, match.Reason);
        Assert.False(mismatch.Passed);
        Assert.Contains("get_forecast: args mismatch", mismatch.Reason);
    }

    [Fact]
    public void ToolCallArgsMatch_PassesWhenNoExpectedToolCalls()
    {
        var check = EvalChecks.ToolCallArgsMatch();
        var item = new EvalItem(query: "hello", response: "world");
        var result = check(item);
        Assert.True(result.Passed);
    }

    [Fact]
    public void ToolCallArgsMatch_NameOnlyMatch_PassesWhenArgsNull()
    {
        var check = EvalChecks.ToolCallArgsMatch();
        var item = new EvalItem(
            conversation:
            [
                new(ChatRole.User, "Run the tool"),
                new(ChatRole.Assistant, [new FunctionCallContent("c1", "my_tool", new Dictionary<string, object?> { ["x"] = "1" })]),
                new(ChatRole.Tool, [new FunctionResultContent("c1", "done")]),
                new(ChatRole.Assistant, "Done."),
            ])
        {
            // Expected tool call with no arguments constraint (name-only match)
            ExpectedToolCalls = [new ExpectedToolCall("my_tool")],
        };
        var result = check(item);
        Assert.True(result.Passed);
    }

    [Fact]
    public void ToolCallArgsMatch_FailsWhenToolNotCalled()
    {
        var check = EvalChecks.ToolCallArgsMatch();
        var item = new EvalItem(query: "hello", response: "world")
        {
            ExpectedToolCalls = [new ExpectedToolCall("missing_tool")],
        };
        var result = check(item);
        Assert.False(result.Passed);
        Assert.Contains("not called", result.Reason);
    }

    // ---------------------------------------------------------------
    // EvalItem constructor with splitter tests
    // ---------------------------------------------------------------

    [Fact]
    public void EvalItem_ConversationConstructor_LastTurnSplitter_ExtractsLastTurn()
    {
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "First question"),
            new(ChatRole.Assistant, "First answer"),
            new(ChatRole.User, "Second question"),
            new(ChatRole.Assistant, "Second answer"),
        };

        var item = new EvalItem(conversation, ConversationSplitters.LastTurn);

        Assert.Equal("Second question", item.Query);
        Assert.Equal("Second answer", item.Response);
        Assert.Equal(conversation, item.Conversation);
        Assert.Equal(ConversationSplitters.LastTurn, item.Splitter);
    }

    [Fact]
    public void EvalItem_ConversationConstructor_FullSplitter_ExtractsFromFirstUser()
    {
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "First question"),
            new(ChatRole.Assistant, "First answer"),
            new(ChatRole.User, "Second question"),
            new(ChatRole.Assistant, "Second answer"),
        };

        var item = new EvalItem(conversation, ConversationSplitters.Full);

        Assert.Equal("First question", item.Query);
        Assert.Equal("First answer Second answer", item.Response);
    }

    [Fact]
    public void EvalItem_ConversationConstructor_NullSplitter_DefaultsToLastTurn()
    {
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "Q1"),
            new(ChatRole.Assistant, "A1"),
            new(ChatRole.User, "Q2"),
            new(ChatRole.Assistant, "A2"),
        };

        var item = new EvalItem(conversation, splitter: null);

        // Default is LastTurn, so should get the last user message
        Assert.Equal("Q2", item.Query);
        Assert.Equal("A2", item.Response);
    }

    // ---------------------------------------------------------------
    // EvalItem.PerTurnItems edge case tests
    // ---------------------------------------------------------------

    [Fact]
    public void PerTurnItems_EmptyConversation_ReturnsEmpty()
    {
        var result = EvalItem.PerTurnItems(new List<ChatMessage>());
        Assert.Empty(result);
    }

    [Fact]
    public void PerTurnItems_NoUserMessages_ReturnsEmpty()
    {
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.System, "You are a helpful assistant."),
            new(ChatRole.Assistant, "Hello! How can I help?"),
        };

        var result = EvalItem.PerTurnItems(conversation);
        Assert.Empty(result);
    }

    [Fact]
    public void PerTurnItems_SystemAndAssistantOnly_ReturnsEmpty()
    {
        var conversation = new List<ChatMessage>
        {
            new(ChatRole.System, "Be helpful"),
            new(ChatRole.Assistant, "First"),
            new(ChatRole.Assistant, "Second"),
        };

        var result = EvalItem.PerTurnItems(conversation);
        Assert.Empty(result);
    }

    // ---------------------------------------------------------------
    // MeaiEvaluatorAdapter tests
    // ---------------------------------------------------------------

    [Fact]
    public async Task MeaiEvaluatorAdapter_PassesQueryMessagesAndResponse_ToEvaluatorAsync()
    {
        // Arrange: a stub evaluator that records what it receives
        var stub = new StubEvaluator();
        var adapter = new MeaiEvaluatorAdapter(stub, new ChatConfiguration(new StubChatClient()));

        var conversation = new List<ChatMessage>
        {
            new(ChatRole.User, "What is 2+2?"),
            new(ChatRole.Assistant, "4"),
        };
        var items = new List<EvalItem>
        {
            new("What is 2+2?", "4", conversation),
        };

        // Act
        var results = await adapter.EvaluateAsync(items);

        // Assert: evaluator was called once with correct data
        Assert.Single(stub.Calls);

        // The adapter passes Split() query messages (not the full conversation)
        var (messages, response, _) = stub.Calls[0];
        Assert.Single(messages);
        Assert.Equal(ChatRole.User, messages[0].Role);
        Assert.Equal("What is 2+2?", messages[0].Text);

        // Response should be a ChatResponse with the assistant text
        Assert.Equal("4", response.Messages.Last().Text);

        // Results should have inputItems populated
        Assert.NotNull(results.InputItems);
        Assert.Single(results.InputItems);
        Assert.Equal("StubEvaluator", results.ProviderName);
    }

    [Fact]
    public async Task MeaiEvaluatorAdapter_SyntheticResponse_WhenNoRawResponseAsync()
    {
        // When RawResponse is null, the adapter creates a synthetic ChatResponse
        var stub = new StubEvaluator();
        var adapter = new MeaiEvaluatorAdapter(stub, new ChatConfiguration(new StubChatClient()));

        var items = new List<EvalItem>
        {
            new("query", "my response"),
        };

        await adapter.EvaluateAsync(items);

        var (_, response, _) = stub.Calls[0];
        Assert.Equal(ChatRole.Assistant, response.Messages.Last().Role);
        Assert.Equal("my response", response.Messages.Last().Text);
    }

    [Fact]
    public async Task MeaiEvaluatorAdapter_MultipleItems_AggregatesResultsAsync()
    {
        var stub = new StubEvaluator();
        var adapter = new MeaiEvaluatorAdapter(stub, new ChatConfiguration(new StubChatClient()));

        var items = new List<EvalItem>
        {
            new("q1", "r1"),
            new("q2", "r2"),
        };

        var results = await adapter.EvaluateAsync(items);

        Assert.Equal(2, stub.Calls.Count);
        Assert.Equal(2, results.Items.Count);
        Assert.Equal(2, results.Total);
    }

    [Fact]
    public async Task EvaluateAsync_CompositeEvaluatorWithThrowingEvaluator_CountsItemAsFailedAsync()
    {
        // Arrange
        var agent = new TestAIAgent
        {
            RunAsyncFunc = (_, _, _, _) => Task.FromResult(new AgentResponse(new ChatMessage(ChatRole.Assistant, "Paris."))),
        };
        using var chatClient = new StubChatClient();
        var evaluator = new CompositeEvaluator(new ThrowingEvaluator("Relevance"));

        // Act
        var results = await agent.EvaluateAsync(
            ["What is the capital of France?"],
            evaluator,
            new ChatConfiguration(chatClient));

        // Assert
        Assert.Equal(1, results.Total);
        Assert.Equal(0, results.Passed);
        Assert.Equal(1, results.Failed);
        Assert.False(results.AllPassed);
        var metric = Assert.Single(results.Items[0].Metrics.Values);
        Assert.Equal("Relevance", metric.Name);
        Assert.Null(metric.Interpretation);
        Assert.True(metric.ContainsDiagnostics(static d => d.Severity == EvaluationDiagnosticSeverity.Error));
        Assert.Throws<InvalidOperationException>(() => results.AssertAllPassed());
    }

    [Fact]
    public async Task EvaluateAsync_CompositeEvaluatorWithMixedPassingAndThrowingEvaluators_CountsItemAsFailedAsync()
    {
        // Arrange
        var agent = new TestAIAgent
        {
            RunAsyncFunc = (_, _, _, _) => Task.FromResult(new AgentResponse(new ChatMessage(ChatRole.Assistant, "Paris."))),
        };
        using var chatClient = new StubChatClient();
        var evaluator = new CompositeEvaluator(new StubEvaluator(), new ThrowingEvaluator("Relevance"));

        // Act
        var results = await agent.EvaluateAsync(
            ["What is the capital of France?"],
            evaluator,
            new ChatConfiguration(chatClient));

        // Assert
        Assert.Equal(1, results.Total);
        Assert.Equal(0, results.Passed);
        Assert.Equal(1, results.Failed);
        Assert.False(results.AllPassed);
        Assert.Equal(2, results.Items[0].Metrics.Count);
        Assert.True(results.Items[0].Metrics.ContainsKey("stub_check"));
        Assert.True(results.Items[0].Metrics["Relevance"].ContainsDiagnostics(static d => d.Severity == EvaluationDiagnosticSeverity.Error));
        Assert.Throws<InvalidOperationException>(() => results.AssertAllPassed());
    }

    /// <summary>Stub IEvaluator that always throws to exercise CompositeEvaluator error diagnostics.</summary>
    private sealed class ThrowingEvaluator(string metricName) : IEvaluator
    {
        public IReadOnlyCollection<string> EvaluationMetricNames { get; } = [metricName];

        public ValueTask<EvaluationResult> EvaluateAsync(
            IEnumerable<ChatMessage> messages,
            ChatResponse modelResponse,
            ChatConfiguration? chatConfiguration = null,
            IEnumerable<EvaluationContext>? additionalContext = null,
            CancellationToken cancellationToken = default)
        {
            throw new InvalidOperationException("HTTP 400 (invalid_request_error: unsupported_value): temperature");
        }
    }

    /// <summary>Stub IEvaluator that records calls and returns a fixed BooleanMetric.</summary>
    private sealed class StubEvaluator : IEvaluator
    {
        public List<(List<ChatMessage> Messages, ChatResponse Response, ChatConfiguration Config)> Calls { get; } = new();

        public IReadOnlyCollection<string> EvaluationMetricNames { get; } = ["stub_check"];

        public ValueTask<EvaluationResult> EvaluateAsync(
            IEnumerable<ChatMessage> messages,
            ChatResponse modelResponse,
            ChatConfiguration? chatConfiguration = null,
            IEnumerable<EvaluationContext>? additionalContext = null,
            CancellationToken cancellationToken = default)
        {
            this.Calls.Add((messages.ToList(), modelResponse, chatConfiguration!));
            var result = new EvaluationResult(new BooleanMetric("stub_check", true));
            return new ValueTask<EvaluationResult>(result);
        }
    }

    /// <summary>Minimal IChatClient stub for ChatConfiguration (never called).</summary>
    private sealed class StubChatClient : IChatClient
    {
        public void Dispose()
        {
        }

        public Task<ChatResponse> GetResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default)
        {
            throw new NotImplementedException();
        }

        public IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default)
        {
            throw new NotImplementedException();
        }

        public object? GetService(Type serviceType, object? serviceKey = null)
        {
            return null;
        }
    }
}
