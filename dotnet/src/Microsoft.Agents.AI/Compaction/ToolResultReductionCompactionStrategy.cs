// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Compaction;

/// <summary>
/// A compaction strategy that selectively reduces individual <see cref="FunctionResultContent"/> payloads
/// while preserving the atomic tool-call and tool-result message structure and tool call identifier parity.
/// </summary>
/// <remarks>
/// <para>
/// Unlike <see cref="ToolResultCompactionStrategy"/>, which collapses entire older tool-call groups into
/// a single <see cref="CompactionGroupKind.Summary"/> assistant message, this strategy keeps the assistant
/// tool-call messages, reasoning messages, and tool-result messages intact so active or multi-turn tool loops
/// retain valid call/result pairing.
/// </para>
/// <para>
/// When <see cref="CompactionStrategy.Trigger"/> fires, eligible <see cref="CompactionGroupKind.ToolCall"/>
/// groups outside the trailing <see cref="MinimumPreservedGroups"/> window are processed oldest-first,
/// stopping as soon as <see cref="CompactionStrategy.Target"/> returns <see langword="true"/>.
/// </para>
/// <para>
/// <see cref="MinimumPreservedGroups"/> defaults to <c>0</c> (<see cref="DefaultMinimumPreserved"/>) so
/// oversized tool results can be reduced even on the current turn. This strategy composes naturally ahead
/// of <see cref="ToolResultCompactionStrategy"/> in a <see cref="PipelineCompactionStrategy"/>: shrink large
/// payloads while keeping structure first, then collapse older groups into summaries later.
/// </para>
/// <para>
/// <strong>Security consideration:</strong> Tool result reducers run developer-supplied logic on tool outputs.
/// If a reducer calls an external service or LLM to transform results, treat that service with the same trust
/// requirements as the primary model because its output enters the model's conversation context.
/// </para>
/// </remarks>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public sealed class ToolResultReductionCompactionStrategy : CompactionStrategy
{
    private const string ReducedStagesPropertyKey = "_microsoft_agents_ai_reduced_stages";

    private static readonly IReadOnlyDictionary<string, ToolResultReducer> s_emptyReducers =
        new Dictionary<string, ToolResultReducer>(0, StringComparer.Ordinal);

    // Marker persisted on each reduced FunctionResultContent so repeated passes, session JSON
    // round-trips, and later pipeline stages all remember which reduction stages already ran.
    private readonly string _stageMarker;

    /// <summary>
    /// The default minimum number of most-recent non-system groups to preserve untouched.
    /// Defaults to <c>0</c> so oversized tool results can be reduced even on the current turn.
    /// </summary>
    public const int DefaultMinimumPreserved = 0;

    /// <summary>
    /// Initializes a new instance of the <see cref="ToolResultReductionCompactionStrategy"/> class
    /// using a single reducer applied to all tool results.
    /// </summary>
    /// <param name="reducer">
    /// The <see cref="ToolResultReducer"/> invoked for each <see cref="FunctionResultContent"/>.
    /// </param>
    /// <param name="trigger">
    /// The <see cref="CompactionTrigger"/> that controls when reduction proceeds.
    /// </param>
    public ToolResultReductionCompactionStrategy(
        ToolResultReducer reducer,
        CompactionTrigger trigger)
        : this(reducer, trigger, DefaultMinimumPreserved, target: null, stageId: null)
    {
    }

    /// <summary>
    /// Initializes a new instance of the <see cref="ToolResultReductionCompactionStrategy"/> class
    /// using a single reducer applied to all tool results with explicit preservation and target settings.
    /// </summary>
    /// <param name="reducer">
    /// The <see cref="ToolResultReducer"/> invoked for each <see cref="FunctionResultContent"/>.
    /// </param>
    /// <param name="trigger">
    /// The <see cref="CompactionTrigger"/> that controls when reduction proceeds.
    /// </param>
    /// <param name="minimumPreservedGroups">
    /// The minimum number of most-recent non-system message groups to preserve untouched.
    /// </param>
    /// <param name="target">
    /// An optional target condition that controls when reduction stops. When <see langword="null"/>,
    /// defaults to the inverse of <paramref name="trigger"/>.
    /// </param>
    public ToolResultReductionCompactionStrategy(
        ToolResultReducer reducer,
        CompactionTrigger trigger,
        int minimumPreservedGroups,
        CompactionTrigger? target)
        : this(reducer, trigger, minimumPreservedGroups, target, stageId: null)
    {
    }

    /// <summary>
    /// Initializes a new instance of the <see cref="ToolResultReductionCompactionStrategy"/> class
    /// using a single reducer applied to all tool results with explicit preservation, target, and stage identity settings.
    /// </summary>
    /// <param name="reducer">
    /// The <see cref="ToolResultReducer"/> invoked for each <see cref="FunctionResultContent"/>.
    /// </param>
    /// <param name="trigger">
    /// The <see cref="CompactionTrigger"/> that controls when reduction proceeds.
    /// </param>
    /// <param name="minimumPreservedGroups">
    /// The minimum number of most-recent non-system message groups to preserve untouched.
    /// </param>
    /// <param name="target">
    /// An optional target condition that controls when reduction stops. When <see langword="null"/>,
    /// defaults to the inverse of <paramref name="trigger"/>.
    /// </param>
    /// <param name="stageId">
    /// An optional serialization-stable identifier for this reduction stage. Provide a distinct value when
    /// composing multiple factory-created strategy instances that share the same reducer delegate method.
    /// When <see langword="null"/>, a deterministic identifier is derived from the configured reducers and preservation floor.
    /// </param>
    public ToolResultReductionCompactionStrategy(
        ToolResultReducer reducer,
        CompactionTrigger trigger,
        int minimumPreservedGroups,
        CompactionTrigger? target,
        string? stageId)
        : base(trigger, target)
    {
        this.DefaultReducer = Throw.IfNull(reducer);
        this.ToolResultReducers = s_emptyReducers;
        this.MinimumPreservedGroups = EnsureNonNegative(minimumPreservedGroups);
        (this.StageId, this._stageMarker) = this.ResolveStageIdentity(stageId);
    }

    /// <summary>
    /// Initializes a new instance of the <see cref="ToolResultReductionCompactionStrategy"/> class
    /// using per-tool reducers and an optional fallback reducer for unregistered tools.
    /// </summary>
    /// <param name="toolResultReducers">
    /// A dictionary mapping tool names to <see cref="ToolResultReducer"/> delegates.
    /// </param>
    /// <param name="trigger">
    /// The <see cref="CompactionTrigger"/> that controls when reduction proceeds.
    /// </param>
    /// <param name="minimumPreservedGroups">
    /// The minimum number of most-recent non-system message groups to preserve untouched.
    /// Defaults to <see cref="DefaultMinimumPreserved"/> (<c>0</c>).
    /// </param>
    /// <param name="target">
    /// An optional target condition that controls when reduction stops. When <see langword="null"/>,
    /// defaults to the inverse of <paramref name="trigger"/>.
    /// </param>
    /// <param name="defaultReducer">
    /// An optional fallback <see cref="ToolResultReducer"/> applied when a tool name is not present
    /// in <paramref name="toolResultReducers"/>. When <see langword="null"/>, unregistered tools are left untouched.
    /// </param>
    /// <param name="stageId">
    /// An optional serialization-stable identifier for this reduction stage. Provide a distinct value when
    /// composing multiple factory-created strategy instances that share the same reducer delegate method.
    /// When <see langword="null"/>, a deterministic identifier is derived from the configured reducers and preservation floor.
    /// </param>
    public ToolResultReductionCompactionStrategy(
        IReadOnlyDictionary<string, ToolResultReducer> toolResultReducers,
        CompactionTrigger trigger,
        int minimumPreservedGroups = DefaultMinimumPreserved,
        CompactionTrigger? target = null,
        ToolResultReducer? defaultReducer = null,
        string? stageId = null)
        : base(trigger, target)
    {
        this.ToolResultReducers = ValidateAndSnapshotReducers(Throw.IfNull(toolResultReducers));
        this.DefaultReducer = defaultReducer;
        this.MinimumPreservedGroups = EnsureNonNegative(minimumPreservedGroups);
        (this.StageId, this._stageMarker) = this.ResolveStageIdentity(stageId);
    }

    /// <summary>
    /// Gets the minimum number of most-recent non-system groups that are always preserved untouched.
    /// </summary>
    public int MinimumPreservedGroups { get; }

    /// <summary>
    /// Gets the dictionary mapping tool names to their registered <see cref="ToolResultReducer"/> delegates.
    /// </summary>
    public IReadOnlyDictionary<string, ToolResultReducer> ToolResultReducers { get; }

    /// <summary>
    /// Gets the optional fallback <see cref="ToolResultReducer"/> applied to tools not registered in
    /// <see cref="ToolResultReducers"/>.
    /// </summary>
    public ToolResultReducer? DefaultReducer { get; }

    /// <summary>
    /// Gets the serialization-stable identifier used to track which tool results have already been
    /// reduced by this strategy stage.
    /// </summary>
    public string StageId { get; }

    /// <inheritdoc/>
    internal override bool SupportsSingleGroupCompaction => true;

    /// <inheritdoc/>
    protected override async ValueTask<bool> CompactCoreAsync(CompactionMessageIndex index, ILogger logger, CancellationToken cancellationToken)
    {
        if (this.ToolResultReducers.Count == 0 && this.DefaultReducer is null)
        {
            return false;
        }

        List<int> eligibleIndices = ToolCallGroupHelpers.GetEligibleToolCallGroupIndices(index, this.MinimumPreservedGroups);
        if (eligibleIndices.Count == 0)
        {
            return false;
        }

        bool compacted = false;
        int offset = 0;

        for (int e = 0; e < eligibleIndices.Count; e++)
        {
            int idx = eligibleIndices[e] + offset;
            (bool groupCompacted, bool targetMet) = await this.TryReduceToolGroupAsync(index, idx, cancellationToken).ConfigureAwait(false);

            if (groupCompacted)
            {
                offset++; // ReplaceGroup inserts one derived replacement immediately after the excluded original
                compacted = true;
            }

            if (targetMet)
            {
                break;
            }
        }

        return compacted;
    }

    private async ValueTask<(bool GroupCompacted, bool TargetMet)> TryReduceToolGroupAsync(
        CompactionMessageIndex index,
        int groupIndex,
        CancellationToken cancellationToken)
    {
        CompactionMessageGroup originalGroup = index.Groups[groupIndex];
        Dictionary<string, FunctionCallContent> callsByCallId = [];
        for (int i = 0; i < originalGroup.Messages.Count; i++)
        {
            IList<AIContent>? contents = originalGroup.Messages[i].Contents;
            if (contents is null)
            {
                continue;
            }

            for (int j = 0; j < contents.Count; j++)
            {
                if (contents[j] is FunctionCallContent fcc && fcc.CallId is not null)
                {
                    callsByCallId[fcc.CallId] = fcc;
                }
            }
        }

        if (callsByCallId.Count == 0)
        {
            return (false, false);
        }

        bool groupReplaced = false;
        int replacementIndex = groupIndex + 1;
        List<ChatMessage>? workingMessages = null;

        for (int i = 0; i < originalGroup.Messages.Count; i++)
        {
            IList<AIContent>? contents = originalGroup.Messages[i].Contents;
            if (contents is null || contents.Count == 0)
            {
                continue;
            }

            for (int j = 0; j < contents.Count; j++)
            {
                if (contents[j] is not FunctionResultContent frc
                    || frc.CallId is null
                    || this.HasStageMarker(frc)
                    || !callsByCallId.TryGetValue(frc.CallId, out FunctionCallContent? matchingCall)
                    || !this.TryResolveReducer(matchingCall.Name, out ToolResultReducer? reducer))
                {
                    continue;
                }

                CompactionMessageGroup activeGroup = groupReplaced ? index.Groups[replacementIndex] : originalGroup;
                ToolResultReductionContext context = new(matchingCall.Name, matchingCall, frc, activeGroup, index);
                FunctionResultContent? reduced = await reducer(context, cancellationToken).ConfigureAwait(false);

                if (reduced is null || ReferenceEquals(reduced, frc))
                {
                    index.RecordEvaluatedReductionStage(frc, this._stageMarker);
                    continue;
                }

                // Enforce strict CallId parity so a faulty reducer cannot break assistant/tool pairing.
                if (!string.Equals(reduced.CallId, frc.CallId, StringComparison.Ordinal))
                {
                    throw new InvalidOperationException(
                        $"Tool result reducer for '{matchingCall.Name}' returned CallId '{reduced.CallId}' instead of '{frc.CallId}'.");
                }

                if (FunctionResultValuesEqual(frc, reduced))
                {
                    index.RecordEvaluatedReductionStage(frc, this._stageMarker);
                    continue;
                }

                FunctionResultContent normalized = this.NormalizeReplacement(index, frc, reduced);

                // Lazily clone every message in the derived replacement group (including AdditionalProperties)
                // so CompactionProvider attribution never mutates caller-owned ChatMessage instances.
                workingMessages ??= CloneGroupMessages(originalGroup.Messages);

                ChatMessage targetMessage = workingMessages[i];
                if (ReferenceEquals(targetMessage.Contents, originalGroup.Messages[i].Contents))
                {
                    targetMessage.Contents = [.. originalGroup.Messages[i].Contents];
                }

                targetMessage.Contents[j] = normalized;
                // Clear RawRepresentation on modified clones so provider adapters serialize
                // the updated Contents instead of the original unreduced provider object.
                targetMessage.RawRepresentation = null;

                if (!groupReplaced)
                {
                    index.ReplaceGroup(
                        groupIndex,
                        CompactionGroupKind.ToolCall,
                        [.. workingMessages],
                        $"Reduced by {nameof(ToolResultReductionCompactionStrategy)}");
                    groupReplaced = true;
                }
                else
                {
                    index.UpdateDerivedGroup(
                        replacementIndex,
                        CompactionGroupKind.ToolCall,
                        [.. workingMessages]);
                }

                // Re-evaluate Target after every accepted result so parallel tool results stop
                // reducing as soon as the budget is met, leaving later results at full fidelity.
                if (this.Target(index))
                {
                    return (true, true);
                }
            }
        }

        return (groupReplaced, false);
    }

    private static List<ChatMessage> CloneGroupMessages(IReadOnlyList<ChatMessage> messages)
    {
        List<ChatMessage> clones = new(messages.Count);
        for (int i = 0; i < messages.Count; i++)
        {
            ChatMessage original = messages[i];
            ChatMessage clone = original.Clone();
            clone.AdditionalProperties = original.AdditionalProperties?.Clone();
            clones.Add(clone);
        }

        return clones;
    }

    private FunctionResultContent NormalizeReplacement(CompactionMessageIndex index, FunctionResultContent original, FunctionResultContent candidate)
    {
        // Always produce a strategy-owned FunctionResultContent with RawRepresentation cleared
        // so provider adapters (such as OpenAI Responses) cannot bypass Result by serializing
        // an original provider item carried in RawRepresentation.
        FunctionResultContent normalized = new(candidate.CallId, candidate.Result)
        {
            Exception = candidate.Exception,
        };

        if (candidate.Annotations is { Count: > 0 } annotations)
        {
            normalized.Annotations = [.. annotations];
        }

        AdditionalPropertiesDictionary properties = candidate.AdditionalProperties?.Clone() ?? [];

        // Carry forward persisted markers from candidate/original AND any transient no-op stages
        // recorded on the index during this pipeline pass so earlier stages do not re-run on
        // downstream replacements (for example when a JSON stage returned null and a later stage
        // converted the payload to plain text).
        List<string> mergedStages = [];
        AddUniqueStages(mergedStages, GetReducedStages(candidate) ?? GetReducedStages(original));
        if (index.GetEvaluatedReductionStages(original) is { Count: > 0 } transientStages)
        {
            for (int i = 0; i < transientStages.Count; i++)
            {
                if (!mergedStages.Contains(transientStages[i]))
                {
                    mergedStages.Add(transientStages[i]);
                }
            }
        }

        if (!mergedStages.Contains(this._stageMarker))
        {
            mergedStages.Add(this._stageMarker);
        }

        properties[ReducedStagesPropertyKey] = string.Join("\n", mergedStages);

        normalized.AdditionalProperties = properties;
        return normalized;
    }

    private static void AddUniqueStages(List<string> target, string? serializedStages)
    {
        if (string.IsNullOrEmpty(serializedStages))
        {
            return;
        }

        foreach (string stage in serializedStages!.Split(['\n'], StringSplitOptions.RemoveEmptyEntries))
        {
            if (!target.Contains(stage))
            {
                target.Add(stage);
            }
        }
    }

    private bool HasStageMarker(FunctionResultContent content)
    {
        string? stages = GetReducedStages(content);
        if (string.IsNullOrEmpty(stages))
        {
            return false;
        }

        foreach (string stage in stages!.Split('\n'))
        {
            if (string.Equals(stage, this._stageMarker, StringComparison.Ordinal))
            {
                return true;
            }
        }

        return false;
    }

    private (string StageId, string StageMarker) ResolveStageIdentity(string? stageId)
    {
        if (stageId is not null)
        {
            Throw.IfNullOrWhitespace(stageId);
            if (stageId.IndexOfAny(['\r', '\n']) >= 0)
            {
                throw new ArgumentException("Stage identifier cannot contain line breaks.", nameof(stageId));
            }

            // Prefix explicit stage markers internally so they never collide with auto-generated "v1:" IDs.
            return (stageId, $"custom:{stageId}");
        }

        string generated = this.BuildStageId();
        return (generated, generated);
    }

    private static string? GetReducedStages(FunctionResultContent content)
    {
        if (content.AdditionalProperties?.TryGetValue(ReducedStagesPropertyKey, out object? value) is not true)
        {
            return null;
        }

        return value switch
        {
            string text => text,
            JsonElement element when element.ValueKind == JsonValueKind.String => element.GetString(),
            _ => null,
        };
    }

    private string BuildStageId()
    {
        StringBuilder builder = new();
        builder.Append("v1:");
        builder.Append(this.MinimumPreservedGroups);

        if (this.DefaultReducer is not null)
        {
            builder.Append("|*=");
            AppendDelegateIdentity(builder, this.DefaultReducer);
        }

        if (this.ToolResultReducers.Count > 0)
        {
            string[] toolNames = [.. this.ToolResultReducers.Keys];
            Array.Sort(toolNames, StringComparer.Ordinal);
            for (int i = 0; i < toolNames.Length; i++)
            {
                string toolName = toolNames[i];
                builder.Append('|');
                builder.Append(toolName);
                builder.Append('=');
                AppendDelegateIdentity(builder, this.ToolResultReducers[toolName]);
            }
        }

        return builder.ToString();
    }

    private static void AppendDelegateIdentity(StringBuilder builder, Delegate reducer)
    {
        MethodInfo method = reducer.Method;
        if (method.DeclaringType?.FullName is string declaringType)
        {
            builder.Append(declaringType);
            builder.Append('.');
        }

        builder.Append(method.Name);
    }

    private bool TryResolveReducer(string toolName, [NotNullWhen(true)] out ToolResultReducer? reducer)
    {
        if (this.ToolResultReducers.TryGetValue(toolName, out reducer))
        {
            return true;
        }

        if (this.DefaultReducer is not null)
        {
            reducer = this.DefaultReducer;
            return true;
        }

        reducer = null;
        return false;
    }

    private static IReadOnlyDictionary<string, ToolResultReducer> ValidateAndSnapshotReducers(
        IReadOnlyDictionary<string, ToolResultReducer> toolResultReducers)
    {
        // Snapshot mutable standard dictionaries while preserving their exact comparer; for other
        // IReadOnlyDictionary implementations (such as ReadOnlyDictionary, FrozenDictionary, or
        // custom comparer-backed implementations), validate entries and retain the supplied instance
        // so its lookup semantics are never silently replaced with ordinal comparison.
        if (toolResultReducers is Dictionary<string, ToolResultReducer> dictionary)
        {
            Dictionary<string, ToolResultReducer> copy = new(dictionary.Count, dictionary.Comparer);
            foreach (KeyValuePair<string, ToolResultReducer> entry in dictionary)
            {
                if (entry.Value is null)
                {
                    throw new ArgumentException($"Reducer for tool '{entry.Key}' cannot be null.", nameof(toolResultReducers));
                }

                copy[entry.Key] = entry.Value;
            }

            return copy;
        }

        foreach (KeyValuePair<string, ToolResultReducer> entry in toolResultReducers)
        {
            if (entry.Value is null)
            {
                throw new ArgumentException($"Reducer for tool '{entry.Key}' cannot be null.", nameof(toolResultReducers));
            }
        }

        return toolResultReducers;
    }

    private static bool FunctionResultValuesEqual(FunctionResultContent original, FunctionResultContent candidate) =>
        Equals(original.Exception, candidate.Exception) &&
        ChatMessageContentEquality.ValuesEqual(original.Result, candidate.Result);
}
