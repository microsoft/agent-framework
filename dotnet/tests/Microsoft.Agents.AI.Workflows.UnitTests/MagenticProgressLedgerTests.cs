// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.Json.Serialization.Metadata;
using Microsoft.Agents.AI.Workflows.Specialized.Magentic;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public class MagenticProgressLedgerTests
{
    public record KVPair(string key);
    public record AnswerReasonPair(bool answer, string reason);

    /// <summary>A custom ledger slot honors supplied JSON number handling instead of the workflow default.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void CustomSlot_ReadsNumericAnswers(bool useCustomOptions)
    {
        // Arrange
        JsonSerializerOptions? options = useCustomOptions
            ? new JsonSerializerOptions { TypeInfoResolver = new DefaultJsonTypeInfoResolver(), NumberHandling = JsonNumberHandling.Strict }
            : null;
        options?.MakeReadOnly();
        NumericSlot slot = new(options);
        using JsonDocument document = JsonDocument.Parse("""{"attempt":{"answer":"3"}}""");

        // Act
        bool hasAnswer = slot.TryGetValueFrom(document.RootElement, out int answer);

        // Assert
        Assert.Equal(!useCustomOptions, hasAnswer);
        Assert.Equal(useCustomOptions ? 0 : 3, answer);
    }

    private sealed record NumericSlot(JsonSerializerOptions? Options)
        : ProgressLedgerSlot<int>("attempt", "How many attempts have been made?", SerializerOptions: Options)
    {
        protected internal override string SchemaType => "number";
    }

    /// <summary>Missing or malformed explanations do not invalidate an otherwise usable answer.</summary>
    [Theory]
    [InlineData("{}", null)]
    [InlineData("""{"next_speaker":null}""", null)]
    [InlineData("""{"next_speaker":{"answer":"CodeExecutor"}}""", "CodeExecutor")]
    [InlineData("""{"next_speaker":{"answer":"CodeExecutor","reason":null}}""", "CodeExecutor")]
    [InlineData("""{"next_speaker":{"answer":"CodeExecutor","reason":42}}""", "CodeExecutor")]
    public void NextSpeakerSlot_IgnoresMissingOrMalformedReasons(string json, string? expectedAnswer)
    {
        // Arrange
        MagenticProgressLedger ledger = new(TestTeamNames, []);
        using JsonDocument document = JsonDocument.Parse(json);

        // Act
        bool hasReason = ledger.NextSpeakerSlot.TryGetReasonFrom(document.RootElement, out string? reason);
        bool hasAnswer = ledger.NextSpeakerSlot.TryGetValueFrom(document.RootElement, out string? answer);

        // Assert
        Assert.False(hasReason);
        Assert.Null(reason);
        Assert.Equal(expectedAnswer is not null, hasAnswer);
        Assert.Equal(expectedAnswer, answer);
    }

    /// <summary>Prompt formatting indents multiline questions and keeps custom guidance in the answer schema.</summary>
    [Fact]
    public void FormatQuestions_PreservesMultilineGuidanceAcrossCalls()
    {
        // Arrange
        StringProgressLedgerSlot slot = new("next_action", "Choose the action.  \r\n\r\nUse the most recent result.", "short phrase");
        MagenticProgressLedger ledger = new(TestTeamNames, [slot]);

        // Act
        var formatted = ledger.FormatQuestions();
        var repeated = ledger.FormatQuestions();

        // Assert
        Assert.Contains("    - Choose the action.\n      Use the most recent result.", formatted.QuestionBlock, StringComparison.Ordinal);
        Assert.Contains("\"next_action\": {", formatted.AnswerSchema, StringComparison.Ordinal);
        Assert.Contains("\"answer\": string(short phrase)", formatted.AnswerSchema, StringComparison.Ordinal);
        Assert.Equal(formatted, repeated);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Test_ExtractJson_SucceedsWhenInBlockQuote(bool isTagged)
    {
        // Arrange
        string json = isTagged
                    ? "```json\n{\"key\": \"value\"}\n```"
                    : "```{\"key\": \"value\"}```";

        string embedded = $"Some text before the JSON block.\n{json}\nSome text after the JSON block.";
        ChatMessage message = new(ChatRole.Assistant, embedded);

        // Act
        JsonElement element = message.ExtractJson();

        // Assert
        KVPair? result = element.Deserialize<KVPair>();

        Assert.NotNull(result);
        Assert.Equal("value", result.key);
    }

    [Fact]
    public void Test_ExtractJson_SucceedsWhenScanning()
    {
        // Arrange
        ChatMessage message = new(ChatRole.Assistant,
"""
    Some text before the JSON embed.
    {"key": "value"}

    Some text after the JSON embed.        
""");

        // Act
        JsonElement element = message.ExtractJson();

        // Assert
        KVPair? result = element.Deserialize<KVPair>();

        Assert.NotNull(result);
        Assert.Equal("value", result.key);
    }

    [Fact]
    public void Test_ExtractJson_FailsWhenUnbalanced()
    {
        // Arrange
        ChatMessage message = new(ChatRole.Assistant,
"""
    Some text before the JSON embed.
    {"key": { "key2": "value" }

    Some text after the JSON embed.
""");

        // Act
        void action() => _ = message.ExtractJson();

        // Assert
        Assert.ThrowsAny<Exception>(action);
    }

    [Fact]
    public void Test_ExtractJson_FailsWhenNoJson()
    {
        // Arrange
        ChatMessage message = new(ChatRole.Assistant,
"""
    Some text, without JSON
""");

        // Act
        void action() => _ = message.ExtractJson();

        // Assert
        Assert.ThrowsAny<Exception>(action);
    }

    [Fact]
    public void Test_ExtractJson_SuceedsWithQuotesBrackets()
    {
        // Arrange
        ChatMessage message = new(ChatRole.Assistant,
"""
    {"reason":"the output contained }", "answer": false}
""");

        // Act
        JsonElement element = message.ExtractJson();

        // Assert
        AnswerReasonPair? result = element.Deserialize<AnswerReasonPair>();

        Assert.NotNull(result);
        Assert.Equal("the output contained }", result.reason);
        Assert.False(result.answer);
    }

    public static readonly string TestTeamNames = string.Join(", ", ["CodingAgent", "CodeExecutor", "WebSurferAgent", "FileSurferAgent"]);

    [Fact]
    public void Test_ProgressLedgerState_IsEmptyWhenStarted()
    {
        // Arrange/Act
        MagenticProgressLedger ledger = new(TestTeamNames, []);

        // Assert
        Assert.Null(ledger.State);
        Assert.False(ledger.IsStarted);

        Assert.False(ledger.TryGetCurrentSlotValue(TestProgressLedgerState.CustomSlot1, out _));
        Assert.False(ledger.TryGetCurrentSlotValue(TestProgressLedgerState.CustomSlot2, out _));
    }

    [Theory]
    [InlineData(0, "RequiredOnly")]
    [InlineData(1, "IncludeCustom")]
    public void Test_ProgressLedgerState_IsNotEmptyWhenRestored(int caseIndex, string _)
    {
        // Arrange
        TestProgressLedgerState state = TestProgressLedgerState.Working[caseIndex];
        JsonElement element = state.ToJson();

        // Act
        MagenticProgressLedger ledger = new(TestTeamNames, [], element);

        // Assert
        Assert.Equal(element, ledger.State);
        state.Validate(ledger);
    }

    [Theory]
    [InlineData(0, "RequiredOnly")]
    [InlineData(1, "IncludeCustom")]
    public void Test_ProgressLedgerState_SwitchesToStartedWhenStateUpdates(int caseIndex, string _)
    {
        // Arrange
        MagenticProgressLedger ledger = new(TestTeamNames, []);
        TestProgressLedgerState targetState = TestProgressLedgerState.Working[caseIndex];
        JsonElement element = targetState.ToJson();
        Assert.Null(ledger.State);

        // Act
        Assert.True(ledger.TryUpdateState(element));

        // Assert
        Assert.Equal(element, ledger.State);
        targetState.Validate(ledger);
    }

    [Theory]
    [InlineData(0, "is_request_satisfied")]
    [InlineData(1, "is_in_loop")]
    [InlineData(2, "is_progress_being_made")]
    [InlineData(3, "instruction_or_question")]
    [InlineData(4, "next_speaker")]
    public void Test_ProgressLedgerState_FailsToUpdateWhenRequiredAnswersMissing(int caseIndex, string _)
    {
        // Arrange
        MagenticProgressLedger ledger = new(TestTeamNames, []);
        TestProgressLedgerState targetState = TestProgressLedgerState.MissingRequired[caseIndex];
        JsonElement element = targetState.ToJson();
        Assert.Null(ledger.State);

        // Act
        Assert.False(ledger.TryUpdateState(element));
        Assert.Null(ledger.State);
    }

    /// <summary>
    /// An invalid prediction must not replace the last usable plan or prevent a later update.
    /// </summary>
    [Theory]
    [InlineData("null")]
    [InlineData("{}")]
    [InlineData("""{"answer":null}""")]
    [InlineData("""{"answer":42}""")]
    public void Test_ProgressLedgerState_PreservesLastValidStateUntilNextValidUpdate(string invalidSpeaker)
    {
        // Arrange
        TestProgressLedgerState previous = TestProgressLedgerState.Default;
        JsonElement previousState = previous.ToJson();
        MagenticProgressLedger ledger = new(TestTeamNames, [], previousState);
        using JsonDocument invalid = JsonDocument.Parse($$"""
            {
                "is_request_satisfied": {"answer": true},
                "is_in_loop": {"answer": true},
                "is_progress_being_made": {"answer": true},
                "instruction_or_question": {"answer": "Discard this plan"},
                "next_speaker": {{invalidSpeaker}}
            }
            """);

        // Act
        bool updated = ledger.TryUpdateState(invalid.RootElement);

        // Assert
        Assert.False(updated);
        Assert.Equal(previousState, ledger.State);
        previous.Validate(ledger);

        TestProgressLedgerState next = previous with
        {
            next_speaker = new("CodeExecutor", "Ready to execute"),
            instruction_or_question = new("Run the next step", "A valid plan"),
            is_progress_being_made = new(true, "Ready")
        };
        JsonElement nextState = next.ToJson();
        Assert.True(ledger.TryUpdateState(nextState));
        Assert.Equal(nextState, ledger.State);
        next.Validate(ledger);
        Assert.True(ledger.NextSpeakerSlot.TryGetReasonFrom(nextState, out string? reason));
        Assert.Equal("Ready to execute", reason);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void Test_ProgressLedgerState_GeneratesCorrectSchema(bool includeCustom)
    {
        // Arrange
        MagenticProgressLedger ledger = new(TestTeamNames, includeCustom
                                                           ? [TestProgressLedgerState.CustomSlot1, TestProgressLedgerState.CustomSlot2]
                                                           : []);

        // Act
        (string questionBlock, string answerSchema) = ledger.FormatQuestions();

        foreach (ProgressLedgerSlot slot in ledger.Slots)
        {
            // Best-efforts validation: I do not want to make it super-brittle and check for 1:1: with the template
            // since that is effectively checking that string formatting works right to some extent.
            Assert.Contains(slot.Question, questionBlock);
            Assert.Contains(slot.Key, answerSchema);
            Assert.Contains(slot.SchemaType, answerSchema);

            if (!string.IsNullOrWhiteSpace(slot.SchemaTypeSuffix))
            {
                Assert.Contains(slot.SchemaTypeSuffix, answerSchema);
            }
        }
    }
}
