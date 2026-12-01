// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.Json;
using Microsoft.Extensions.AI;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.TypeSafe;

/// <summary>
/// Converts between the Jev contract types and the provider-neutral decision types.
/// </summary>
/// <remarks>
/// <para>
/// A Binary question is a Noul, a Choice question a Choice whose labels are the candidate IDs, and a Score question a
/// Score whose rubric is the level descriptions in order. Jev keys Score probabilities by level index, so answers are
/// mapped back to the level IDs by position.
/// </para>
/// <para>
/// Jev computes its values in floating point, so a value that exceeds its bounds by less than <see cref="Tolerance"/>
/// is moved onto the bound, as <see cref="JevContractValidator"/> already accepts it. Reported distributions are kept
/// as observed without filling in absent candidates or levels or renormalizing.
/// </para>
/// </remarks>
internal static class JevDecisionMapping
{
    /// <summary>The name of the <see cref="DecisionAnswer.AdditionalProperties"/> entry that holds Jev's confidence.</summary>
    public const string ConfidenceProperty = "confidence";

    private const double Tolerance = 1e-6;

    /// <summary>Converts request-level decision inputs into a Jev state entry.</summary>
    /// <exception cref="ArgumentException">Neither <see cref="DecisionRequest.State"/> nor nonempty <see cref="DecisionRequest.Contents"/> was provided.</exception>
    /// <exception cref="NotSupportedException">The state kind or content items cannot be represented by Jev without dropping or altering inputs.</exception>
    public static JevEntry ToStateEntry(DecisionRequest request)
    {
        bool hasState = request.State is not null;
        bool hasContents = request.Contents.Count > 0;

        if (!hasState && !hasContents)
        {
            Throw.ArgumentException(nameof(request), "A decision request must provide State, nonempty Contents, or both.");
        }

        if (hasState && hasContents)
        {
            // Jev exposes a single 'state' field; wrapping State and Contents together would change the JSON schema
            // referenced by questions, while dropping Contents would violate the IDecisionClient contract.
            throw new NotSupportedException("Jev does not support combining DecisionRequest.State with DecisionRequest.Contents.");
        }

        if (request.State is { } state)
        {
            if (state.ValueKind is not (JsonValueKind.String or JsonValueKind.Object or JsonValueKind.Array))
            {
                throw new NotSupportedException($"Jev answers questions about text or a JSON object or array, but the state is a JSON {state.ValueKind}.");
            }

            return new JevEntry(state);
        }

        return ToRequiredEntry(request.Contents, "request contents");
    }

    /// <summary>Converts a decision question into the Jev question that asks it.</summary>
    public static JevQuestion ToJevQuestion(DecisionQuestion question) =>
        question switch
        {
            BinaryDecisionQuestion binary => new JevNoulQuestion
            {
                Instructions = ToOptionalEntry(binary.Instructions, $"instructions of question '{binary.Id}'"),
                Criteria = binary.TrueDescription is null && binary.FalseDescription is null
                    ? null
                    : new JevNoulCriteria
                    {
                        True = ToOptionalEntry(binary.TrueDescription, $"true description of question '{binary.Id}'"),
                        False = ToOptionalEntry(binary.FalseDescription, $"false description of question '{binary.Id}'"),
                    },
            },
            ChoiceDecisionQuestion choice => new JevChoiceQuestion
            {
                Instructions = ToOptionalEntry(choice.Instructions, $"instructions of question '{choice.Id}'"),
                Criteria = ToCriteria(choice.Id, choice.Candidates),
            },
            ScoreDecisionQuestion score => new JevScoreQuestion
            {
                Instructions = ToOptionalEntry(score.Instructions, $"instructions of question '{score.Id}'"),
                Criteria = [.. score.Levels.Select(level => ToRequiredEntry(level.Description, $"description of level '{level.Id}' in question '{score.Id}'"))],
            },
            _ => throw new NotSupportedException($"Jev does not answer {question.Kind} questions."),
        };

    /// <summary>
    /// Converts Jev's answer to a question into the decision answer.
    /// </summary>
    /// <exception cref="InvalidOperationException">The answer does not match its question.</exception>
    public static DecisionAnswer ToDecisionAnswer(DecisionQuestion question, JevResponse response) =>
        (question, response) switch
        {
            (BinaryDecisionQuestion, JevNoulResponse noul) => new BinaryDecisionAnswer(
                question.Id,
                OntoBounds(noul.Noul, 1))
            {
                RawRepresentation = noul,
            },
            (ChoiceDecisionQuestion choice, JevChoiceResponse answer) => new ChoiceDecisionAnswer(
                question.Id,
                answer.Choice,
                MapChoiceProbabilities(choice, answer))
            {
                RawRepresentation = answer,
                AdditionalProperties = Confidence(answer.Confidence),
            },
            (ScoreDecisionQuestion score, JevScoreResponse answer) => new ScoreDecisionAnswer(
                question.Id,
                OntoBounds(answer.Score, score.Levels.Count - 1),
                MapScoreProbabilities(score, answer))
            {
                RawRepresentation = answer,
                AdditionalProperties = Confidence(answer.Confidence),
            },
            _ => throw new InvalidOperationException($"The Jev answer to question '{question.Id}' does not match its {question.Kind} question."),
        };

    /// <summary>Converts Jev token usage into usage details.</summary>
    public static UsageDetails? ToUsage(JevUsage? usage) =>
        usage is { } tokens
            ? new UsageDetails { InputTokenCount = tokens.InputTokens, OutputTokenCount = tokens.OutputTokens, TotalTokenCount = tokens.InputTokens + tokens.OutputTokens }
            : null;

    private static Dictionary<string, JevEntry> ToCriteria(string questionId, IReadOnlyList<DecisionCandidate> candidates)
    {
        var criteria = new Dictionary<string, JevEntry>(candidates.Count, StringComparer.Ordinal);
        foreach (DecisionCandidate candidate in candidates)
        {
            criteria[candidate.Id] = ToRequiredEntry(candidate.Description, $"description of candidate '{candidate.Id}' in question '{questionId}'");
        }

        return criteria;
    }

    private static JevEntry? ToOptionalEntry(IList<AIContent>? contents, string context)
    {
        // An absent or empty content list stays null so optional Jev fields are omitted on the wire.
        if (contents is null || contents.Count == 0)
        {
            return null;
        }

        return ToRequiredEntry(contents, context);
    }

    private static JevEntry ToRequiredEntry(IList<AIContent> contents, string context)
    {
        if (contents.Count == 1)
        {
            return ToSingleEntry(contents[0], context);
        }

        // Multiple content items are preserved as an ordered JSON array rather than concatenated or dropped.
        var entries = new JevEntry[contents.Count];
        for (int i = 0; i < contents.Count; i++)
        {
            entries[i] = ToSingleEntry(contents[i], context);
        }

        return new JevEntry(JsonSerializer.SerializeToElement(entries, JevJsonContext.Default.JevEntryArray));
    }

    private static JevEntry ToSingleEntry(AIContent content, string context)
    {
        if (content.RawRepresentation is JevEntry rawEntry && !rawEntry.IsNull)
        {
            return rawEntry;
        }

        if (content is TextContent textContent)
        {
            return JevEntry.FromString(textContent.Text);
        }

        throw new NotSupportedException($"Jev does not support {content.GetType().Name} in {context}.");
    }

    private static List<DecisionProbability> MapChoiceProbabilities(ChoiceDecisionQuestion choice, JevChoiceResponse answer)
    {
        // Preserve only provider-reported probabilities, ordered by the question's candidates for deterministic output.
        var probabilities = new List<DecisionProbability>(answer.Probabilities.Count);
        foreach (DecisionCandidate candidate in choice.Candidates)
        {
            if (answer.Probabilities.TryGetValue(candidate.Id, out double probability))
            {
                probabilities.Add(new DecisionProbability(candidate.Id, OntoBounds(probability, 1)));
            }
        }

        return probabilities;
    }

    private static List<DecisionProbability> MapScoreProbabilities(ScoreDecisionQuestion score, JevScoreResponse answer)
    {
        var probabilities = new List<DecisionProbability>(answer.Probabilities.Count);
        for (int index = 0; index < score.Levels.Count; index++)
        {
            if (answer.Probabilities.TryGetValue(ToKey(index), out double probability))
            {
                probabilities.Add(new DecisionProbability(score.Levels[index].Id, OntoBounds(probability, 1)));
            }
        }

        return probabilities;
    }

    private static string ToKey(int index) => index.ToString(CultureInfo.InvariantCulture);

    private static double OntoBounds(double value, double maximum) =>
        value < 0 && value >= -Tolerance ? 0
        : value > maximum && value <= maximum + Tolerance ? maximum
        : value;

    private static AdditionalPropertiesDictionary Confidence(double confidence) =>
        new() { [ConfidenceProperty] = confidence };
}
