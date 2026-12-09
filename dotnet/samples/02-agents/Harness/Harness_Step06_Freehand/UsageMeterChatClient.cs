// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics;
using System.Globalization;
using System.Runtime.CompilerServices;
using System.Text.Json;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

namespace Harness_Step06_Freehand;

/// <summary>
/// Illustrative per-million-token pricing rates used by <see cref="UsageMeter"/> to estimate run cost.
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
    /// Illustrative default pricing (USD per 1M tokens).
    /// Rates vary by provider, deployment tier, and enterprise contract; supply your own
    /// <see cref="ModelPricing"/> instance to match your deployment.
    /// </summary>
    public static ModelPricing Default { get; } = new(
        UncachedInputPerMillion: 2.50,
        CachedInputPerMillion: 0.25,
        OutputPerMillion: 15.00);
}

/// <summary>
/// Tracks cumulative token usage, estimated USD spend, and elapsed time for a single agent run.
/// </summary>
internal sealed class UsageMeter(ModelPricing pricing, double budgetUsd, int contextLimitTokens)
{
    private readonly Stopwatch _stopwatch = Stopwatch.StartNew();

    /// <summary>Gets the configured USD budget ceiling.</summary>
    public double BudgetUsd { get; } = budgetUsd;

    /// <summary>Gets the configured estimated input-token limit.</summary>
    public int ContextLimitTokens { get; } = contextLimitTokens;

    /// <summary>Gets the number of completed model service calls.</summary>
    public int Turns { get; private set; }

    /// <summary>Gets the input token count observed on the most recent model call.</summary>
    public long LastContextTokens { get; private set; }

    /// <summary>Gets cumulative input tokens (includes cached input tokens).</summary>
    public long InputTokens { get; private set; }

    /// <summary>Gets cumulative cached input tokens.</summary>
    public long CachedInputTokens { get; private set; }

    /// <summary>Gets cumulative output tokens (includes reasoning tokens when reported as a subset).</summary>
    public long OutputTokens { get; private set; }

    /// <summary>Gets cumulative reasoning output tokens.</summary>
    public long ReasoningTokens { get; private set; }

    /// <summary>Gets elapsed wall-clock time since this meter was constructed (frozen once <see cref="StopTimer"/> is called).</summary>
    public TimeSpan Elapsed => this._stopwatch.Elapsed;

    /// <summary>Stops the elapsed timer so post-run cleanup time is excluded.</summary>
    public void StopTimer() => this._stopwatch.Stop();

    /// <summary>Gets the estimated cumulative USD cost using the configured <see cref="ModelPricing"/>.</summary>
    public double EstimatedCostUsd
    {
        get
        {
            long uncachedInput = Math.Max(0, this.InputTokens - this.CachedInputTokens);
            double inputCost = (uncachedInput * pricing.UncachedInputPerMillion
                + this.CachedInputTokens * pricing.CachedInputPerMillion) / 1_000_000.0;
            double outputCost = this.OutputTokens * pricing.OutputPerMillion / 1_000_000.0;
            return inputCost + outputCost;
        }
    }

    /// <summary>Records token usage from one completed model call.</summary>
    public void RecordTurnUsage(UsageDetails? usage)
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
    }

    /// <summary>Formats the concise one-line status footer appended to every tool result in Freehand.</summary>
    public string FormatStatusLine()
    {
        int totalSeconds = (int)this._stopwatch.Elapsed.TotalSeconds;
        return string.Create(
            CultureInfo.InvariantCulture,
            $"[turn {this.Turns} | context {this.LastContextTokens:N0} of {this.ContextLimitTokens:N0} tok | " +
            $"in {this.InputTokens:N0} (cached {this.CachedInputTokens:N0}) / " +
            $"out {this.OutputTokens:N0} (reasoning {this.ReasoningTokens:N0}) tok | " +
            $"${this.EstimatedCostUsd:F3} of ${this.BudgetUsd:F2} | {totalSeconds / 60}m{totalSeconds % 60:D2}s]");
    }

    private static long? GetAdditionalCount(UsageDetails usage, string key) =>
        usage.AdditionalCounts is not null && usage.AdditionalCounts.TryGetValue(key, out long value) ? value : null;
}

/// <summary>
/// Composable <see cref="IChatClient"/> middleware (<see cref="DelegatingChatClient"/>) that tracks per-turn usage
/// on a <see cref="UsageMeter"/> and returns a terminal assistant response before dispatching when budget or
/// estimated context limits are exceeded.
/// </summary>
/// <remarks>
/// In .NET (<c>Microsoft.Extensions.AI</c>), <see cref="DelegatingChatClient"/> registered through
/// <see cref="ChatClientBuilder"/> is the standard transportable chat-client middleware abstraction.
/// Register this middleware via <see cref="UsageMeterChatClientBuilderExtensions.UseUsageMeter"/> so it sits
/// inner to <see cref="PerServiceCallChatHistoryPersistingChatClient"/> and inspects the reconstructed
/// (and model-edited) transcript before each model call.
/// </remarks>
internal sealed class UsageMeterChatClient(IChatClient innerClient, UsageMeter meter) : DelegatingChatClient(innerClient)
{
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
        meter.RecordTurnUsage(response.Usage);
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
            foreach (UsageContent usageContent in update.Contents.OfType<UsageContent>().Where(u => u.Details is not null))
            {
                aggregatedUsage = MergeUsage(aggregatedUsage, usageContent.Details!);
            }

            yield return update;
        }

        meter.RecordTurnUsage(aggregatedUsage);
    }

    private ChatResponse? TryCreateLimitResponse(IReadOnlyList<ChatMessage> messages, ChatOptions? options)
    {
        if (meter.EstimatedCostUsd >= meter.BudgetUsd)
        {
            return new ChatResponse(new ChatMessage(ChatRole.Assistant, "Budget limit reached."));
        }

        long estimatedTokens = EstimatePendingTokens(messages, options);
        if (estimatedTokens > meter.ContextLimitTokens)
        {
            return new ChatResponse(new ChatMessage(
                ChatRole.Assistant,
                $"Context limit reached before the model call (estimated {estimatedTokens:N0} > {meter.ContextLimitTokens:N0} tokens)."));
        }

        return null;
    }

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

/// <summary>
/// <see cref="ChatClientBuilder"/> extension methods for attaching <see cref="UsageMeterChatClient"/> middleware.
/// </summary>
internal static class UsageMeterChatClientBuilderExtensions
{
    /// <summary>Adds <see cref="UsageMeterChatClient"/> middleware to the chat client pipeline.</summary>
    public static ChatClientBuilder UseUsageMeter(this ChatClientBuilder builder, UsageMeter meter)
    {
        ArgumentNullException.ThrowIfNull(builder);
        ArgumentNullException.ThrowIfNull(meter);
        return builder.Use(innerClient => new UsageMeterChatClient(innerClient, meter));
    }
}
