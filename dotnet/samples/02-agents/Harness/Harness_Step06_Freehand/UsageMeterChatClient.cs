// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics;
using System.Globalization;
using System.Runtime.CompilerServices;
using System.Text.Json;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

namespace Harness_Step06_Freehand;

/// <summary>
/// Per-million-token pricing table used by <see cref="UsageMeterChatClient"/> to estimate run cost.
/// </summary>
/// <param name="UncachedInputPerMillion">USD per 1M uncached input tokens.</param>
/// <param name="CachedInputPerMillion">USD per 1M cached input tokens.</param>
/// <param name="OutputPerMillion">USD per 1M output tokens (reasoning tokens are billed at this rate when included in output).</param>
internal sealed record ModelPricing(
    double UncachedInputPerMillion,
    double CachedInputPerMillion,
    double OutputPerMillion)
{
    /// <summary>
    /// Returns illustrative list-price estimates per 1M tokens for common OpenAI/Foundry model families.
    /// Adjust these values to match your deployment's pricing tier.
    /// </summary>
    public static ModelPricing ForModel(string modelName)
    {
        if (modelName.Contains("gpt-5.4-mini", StringComparison.OrdinalIgnoreCase)
            || modelName.Contains("mini", StringComparison.OrdinalIgnoreCase))
        {
            return new ModelPricing(UncachedInputPerMillion: 0.75, CachedInputPerMillion: 0.075, OutputPerMillion: 4.50);
        }

        if (modelName.Contains("gpt-5.6-sol", StringComparison.OrdinalIgnoreCase)
            || modelName.Contains("sol", StringComparison.OrdinalIgnoreCase))
        {
            return new ModelPricing(UncachedInputPerMillion: 2.50, CachedInputPerMillion: 0.25, OutputPerMillion: 15.00);
        }

        if (modelName.Contains("gpt-5.4", StringComparison.OrdinalIgnoreCase))
        {
            return new ModelPricing(UncachedInputPerMillion: 2.50, CachedInputPerMillion: 0.25, OutputPerMillion: 15.00);
        }

        if (modelName.Contains("gpt-6", StringComparison.OrdinalIgnoreCase))
        {
            return new ModelPricing(UncachedInputPerMillion: 10.00, CachedInputPerMillion: 1.00, OutputPerMillion: 50.00);
        }

        return new ModelPricing(UncachedInputPerMillion: 2.50, CachedInputPerMillion: 0.25, OutputPerMillion: 15.00);
    }
}

/// <summary>
/// Delegating <see cref="IChatClient"/> that tracks per-turn usage, tool calls, and estimated cost,
/// and stops the run cleanly when budget or context-size limits are reached.
/// </summary>
/// <remarks>
/// Place this decorator inner to <see cref="PerServiceCallChatHistoryPersistingChatClient"/> (and inner
/// to any compaction provider) so that pre-call context checks inspect the exact message list dispatched
/// to the model, and terminal limit responses are persisted cleanly by outer history middleware.
/// </remarks>
internal sealed class UsageMeterChatClient : DelegatingChatClient
{
    private readonly ModelPricing _pricing;
    private readonly double _budgetUsd;
    private readonly int? _contextLimitTokens;
    private readonly Stopwatch _stopwatch = Stopwatch.StartNew();
    private readonly Dictionary<string, int> _toolCallsByName = new(StringComparer.Ordinal);

    /// <summary>
    /// Initializes a new instance of the <see cref="UsageMeterChatClient"/> class.
    /// </summary>
    /// <param name="innerClient">The inner chat client representing the model endpoint.</param>
    /// <param name="pricing">Token pricing table used to estimate spend.</param>
    /// <param name="budgetUsd">Maximum allowed estimated spend in USD before stopping the run.</param>
    /// <param name="contextLimitTokens">
    /// Optional estimated input-token limit checked before each model call. Set to a positive number
    /// for Freehand runs where the model must self-manage its context; set to <see langword="null"/> when
    /// an outer compaction strategy manages context size instead.
    /// </param>
    public UsageMeterChatClient(
        IChatClient innerClient,
        ModelPricing pricing,
        double budgetUsd,
        int? contextLimitTokens = null)
        : base(innerClient)
    {
        this._pricing = pricing;
        this._budgetUsd = budgetUsd;
        this._contextLimitTokens = contextLimitTokens;
    }

    /// <summary>Gets the number of completed model service calls.</summary>
    public int Turns { get; private set; }

    /// <summary>Gets the input token count observed on the very first model call (static prefix + task prompt).</summary>
    public long FirstTurnInputTokens { get; private set; }

    /// <summary>Gets the input token count observed on the most recent model call.</summary>
    public long LastContextTokens { get; private set; }

    /// <summary>Gets the peak single-call input token count observed during the run.</summary>
    public long PeakContextTokens { get; private set; }

    /// <summary>Gets cumulative input tokens (includes cached input tokens).</summary>
    public long InputTokens { get; private set; }

    /// <summary>Gets cumulative cached input tokens.</summary>
    public long CachedInputTokens { get; private set; }

    /// <summary>Gets cumulative output tokens (includes reasoning tokens when reported as a subset).</summary>
    public long OutputTokens { get; private set; }

    /// <summary>Gets cumulative reasoning output tokens.</summary>
    public long ReasoningTokens { get; private set; }

    /// <summary>Gets total number of tool calls requested by the model across all turns.</summary>
    public int TotalToolCalls { get; private set; }

    /// <summary>Gets per-tool call counts keyed by tool name.</summary>
    public IReadOnlyDictionary<string, int> ToolCallsByName => this._toolCallsByName;

    /// <summary>Gets a value indicating whether the run stopped because the USD budget was exhausted.</summary>
    public bool BudgetExceeded { get; private set; }

    /// <summary>Gets a value indicating whether the run stopped because pending context exceeded the limit.</summary>
    public bool ContextLimitExceeded { get; private set; }

    /// <summary>Gets elapsed wall-clock time since this meter was constructed (frozen once <see cref="StopTimer"/> is called).</summary>
    public TimeSpan Elapsed => this._stopwatch.Elapsed;

    /// <summary>Stops the elapsed timer so subsequent disposal or external verification time is excluded.</summary>
    public void StopTimer() => this._stopwatch.Stop();

    /// <summary>Gets the estimated cumulative USD cost using the configured <see cref="ModelPricing"/>.</summary>
    public double EstimatedCostUsd
    {
        get
        {
            long uncachedInput = Math.Max(0, this.InputTokens - this.CachedInputTokens);
            double inputCost = (uncachedInput * this._pricing.UncachedInputPerMillion
                + this.CachedInputTokens * this._pricing.CachedInputPerMillion) / 1_000_000.0;
            double outputCost = this.OutputTokens * this._pricing.OutputPerMillion / 1_000_000.0;
            return inputCost + outputCost;
        }
    }

    /// <summary>
    /// Formats the concise one-line status footer appended to every tool result in Freehand.
    /// </summary>
    public string FormatStatusLine()
    {
        int totalSeconds = (int)this._stopwatch.Elapsed.TotalSeconds;
        string contextPart = this._contextLimitTokens is int limit
            ? $"context {this.LastContextTokens.ToString("N0", CultureInfo.InvariantCulture)} of {limit.ToString("N0", CultureInfo.InvariantCulture)} tok"
            : $"context {this.LastContextTokens.ToString("N0", CultureInfo.InvariantCulture)} tok";

        return string.Create(
            CultureInfo.InvariantCulture,
            $"[turn {this.Turns} | {contextPart} | " +
            $"in {this.InputTokens:N0} (cached {this.CachedInputTokens:N0}) / " +
            $"out {this.OutputTokens:N0} (reasoning {this.ReasoningTokens:N0}) tok | " +
            $"${this.EstimatedCostUsd:F3} of ${this._budgetUsd:F2} | {totalSeconds / 60}m{totalSeconds % 60:D2}s]");
    }

    /// <inheritdoc />
    public override async Task<ChatResponse> GetResponseAsync(
        IEnumerable<ChatMessage> messages,
        ChatOptions? options = null,
        CancellationToken cancellationToken = default)
    {
        List<ChatMessage> messageList = messages as List<ChatMessage> ?? [.. messages];
        if (this.TryCreateLimitResponse(messageList, options) is { } limitResponse)
        {
            return limitResponse;
        }

        ChatResponse response = await base.GetResponseAsync(messageList, options, cancellationToken).ConfigureAwait(false);
        this.RecordResponse(response.Usage, response.Messages);
        return response;
    }

    /// <inheritdoc />
    public override async IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
        IEnumerable<ChatMessage> messages,
        ChatOptions? options = null,
        [EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        List<ChatMessage> messageList = messages as List<ChatMessage> ?? [.. messages];
        if (this.TryCreateLimitResponse(messageList, options) is { } limitResponse)
        {
            yield return new ChatResponseUpdate(ChatRole.Assistant, limitResponse.Text);
            yield break;
        }

        UsageDetails? aggregatedUsage = null;

        await foreach (ChatResponseUpdate update in base.GetStreamingResponseAsync(messageList, options, cancellationToken).ConfigureAwait(false))
        {
            foreach (AIContent content in update.Contents)
            {
                if (content is UsageContent usageContent && usageContent.Details is not null)
                {
                    aggregatedUsage = MergeUsage(aggregatedUsage, usageContent.Details);
                }
                else if (content is FunctionCallContent call)
                {
                    this.RecordToolCall(call.Name);
                }
            }

            yield return update;
        }

        this.RecordTurnUsage(aggregatedUsage);
    }

    private ChatResponse? TryCreateLimitResponse(IReadOnlyList<ChatMessage> messages, ChatOptions? options)
    {
        if (this.EstimatedCostUsd >= this._budgetUsd)
        {
            this.BudgetExceeded = true;
            return new ChatResponse(new ChatMessage(ChatRole.Assistant, "Budget limit reached."));
        }

        if (this._contextLimitTokens is int limit)
        {
            long estimatedTokens = EstimatePendingTokens(messages, options);
            if (estimatedTokens > limit)
            {
                this.ContextLimitExceeded = true;
                return new ChatResponse(new ChatMessage(
                    ChatRole.Assistant,
                    $"Context limit reached before the model call (estimated {estimatedTokens:N0} > {limit:N0} tokens)."));
            }
        }

        return null;
    }

    private void RecordResponse(UsageDetails? usage, IList<ChatMessage> messages)
    {
        foreach (ChatMessage msg in messages)
        {
            foreach (FunctionCallContent call in msg.Contents.OfType<FunctionCallContent>())
            {
                this.RecordToolCall(call.Name);
            }
        }

        this.RecordTurnUsage(usage);
    }

    private void RecordToolCall(string? toolName)
    {
        string key = string.IsNullOrEmpty(toolName) ? "(unnamed)" : toolName;
        this._toolCallsByName[key] = this._toolCallsByName.TryGetValue(key, out int count) ? count + 1 : 1;
        this.TotalToolCalls++;
    }

    private void RecordTurnUsage(UsageDetails? usage)
    {
        this.Turns++;
        if (usage is null)
        {
            return;
        }

        long input = usage.InputTokenCount ?? 0;
        long output = usage.OutputTokenCount ?? 0;
        long cached = usage.CachedInputTokenCount
            ?? GetAdditionalCount(usage, "InputTokenDetails.CachedTokenCount")
            ?? 0;
        long reasoning = usage.ReasoningTokenCount
            ?? GetAdditionalCount(usage, "OutputTokenDetails.ReasoningTokenCount")
            ?? 0;

        this.InputTokens += input;
        this.CachedInputTokens += cached;
        this.OutputTokens += output;
        this.ReasoningTokens += reasoning;
        this.LastContextTokens = input;

        if (this.Turns == 1)
        {
            this.FirstTurnInputTokens = input;
        }

        if (input > this.PeakContextTokens)
        {
            this.PeakContextTokens = input;
        }
    }

    private static long? GetAdditionalCount(UsageDetails usage, string key) =>
        usage.AdditionalCounts is not null && usage.AdditionalCounts.TryGetValue(key, out long value) ? value : null;

    private static UsageDetails MergeUsage(UsageDetails? current, UsageDetails incoming)
    {
        if (current is null)
        {
            return new UsageDetails
            {
                InputTokenCount = incoming.InputTokenCount,
                OutputTokenCount = incoming.OutputTokenCount,
                TotalTokenCount = incoming.TotalTokenCount,
                CachedInputTokenCount = incoming.CachedInputTokenCount,
                ReasoningTokenCount = incoming.ReasoningTokenCount,
                AdditionalCounts = incoming.AdditionalCounts is not null ? new(incoming.AdditionalCounts) : null,
            };
        }

        current.Add(incoming);
        return current;
    }

    private static long EstimatePendingTokens(IReadOnlyList<ChatMessage> messages, ChatOptions? options)
    {
        long chars = options?.Instructions?.Length ?? 0;
        if (options?.Tools is not null)
        {
            foreach (AITool tool in options.Tools)
            {
                chars += (tool.Name?.Length ?? 0) + (tool.Description?.Length ?? 0) + 200;
            }
        }

        foreach (ChatMessage message in messages)
        {
            chars += JsonSerializer.Serialize(message, AgentAbstractionsJsonUtilities.DefaultOptions).Length;
        }

        return chars / 4;
    }
}
