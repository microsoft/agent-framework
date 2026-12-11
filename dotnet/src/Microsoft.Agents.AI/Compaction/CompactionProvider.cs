// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Diagnostics.CodeAnalysis;
using System.Linq;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Compaction;

/// <summary>
/// A <see cref="AIContextProvider"/> that applies a <see cref="CompactionStrategy"/> to compact
/// the message list before each agent invocation.
/// </summary>
/// <remarks>
/// <para>
/// This provider performs in-run compaction by organizing messages into atomic groups (preserving
/// tool-call/result pairings) before applying compaction logic. Only included messages are forwarded
/// to the agent's underlying chat client.
/// </para>
/// <para>
/// The <see cref="CompactionProvider"/> can be added to an agent's context provider pipeline
/// via <see cref="ChatClientAgentOptions.AIContextProviders"/> or via <c>UseAIContextProviders</c>
/// on a <see cref="ChatClientBuilder"/> or <see cref="AIAgentBuilder"/>.
/// </para>
/// <para>
/// <strong>Security consideration:</strong> Adding this provider, and choosing which
/// <see cref="CompactionStrategy"/> it applies, is entirely opt-in and developer-configured. Most
/// strategies (e.g. truncation, sliding-window) only remove or reorder existing messages and carry no
/// additional risk. Strategies that generate or accept externally produced replacement content are the
/// exception: <see cref="SummarizationCompactionStrategy"/> always calls out to an LLM to produce
/// summary content, and <see cref="ChatReducerCompactionStrategy"/> rebuilds the conversation from
/// whatever its supplied <see cref="IChatReducer"/> returns, which may itself be
/// backed by an external or LLM-based service. In either case, a compromised service could inject unsafe
/// instructions that persist in chat history — see each strategy's documentation for details.
/// </para>
/// </remarks>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public sealed class CompactionProvider : AIContextProvider
{
    private readonly CompactionStrategy _compactionStrategy;
    private readonly ProviderSessionState<State> _sessionState;
    private readonly ILoggerFactory? _loggerFactory;

    /// <summary>
    /// Initializes a new instance of the <see cref="CompactionProvider"/> class.
    /// </summary>
    /// <param name="compactionStrategy">The compaction strategy to apply before each invocation.</param>
    /// <param name="stateKey">
    /// An optional key used to store the provider state in the <see cref="AgentSession.StateBag"/>.  Provide
    /// an explicit value if configuring multiple agents with different compaction strategies that will interact
    /// in the same session.
    /// </param>
    /// <param name="loggerFactory">
    /// An optional <see cref="ILoggerFactory"/> used to create a logger for provider diagnostics.
    /// When <see langword="null"/>, logging is disabled.
    /// </param>
    /// <exception cref="ArgumentNullException"><paramref name="compactionStrategy"/> is <see langword="null"/>.</exception>
    public CompactionProvider(CompactionStrategy compactionStrategy, string? stateKey = null, ILoggerFactory? loggerFactory = null)
    {
        this._compactionStrategy = Throw.IfNull(compactionStrategy);
        stateKey ??= this._compactionStrategy.GetType().Name;
        this.StateKeys = [stateKey];
        this._sessionState = new ProviderSessionState<State>(
            _ => new State(),
            stateKey,
            AgentJsonUtilities.DefaultOptions);
        this._loggerFactory = loggerFactory;
    }

    /// <inheritdoc />
    public override IReadOnlyList<string> StateKeys { get; }

    /// <summary>
    /// Applies compaction strategy to the provided message list and returns the compacted messages.
    /// This can be used for ad-hoc compaction outside of the provider pipeline.
    /// </summary>
    /// <param name="compactionStrategy">The compaction strategy to apply before each invocation.</param>
    /// <param name="messages">The messages to compact</param>
    /// <param name="logger">An optional <see cref="ILogger"/> for emitting compaction diagnostics.</param>
    /// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests.</param>
    /// <returns>An enumeration of the compacted <see cref="ChatMessage"/> instances.</returns>
    public static async Task<IEnumerable<ChatMessage>> CompactAsync(CompactionStrategy compactionStrategy, IEnumerable<ChatMessage> messages, ILogger? logger = null, CancellationToken cancellationToken = default)
    {
        Throw.IfNull(compactionStrategy);
        Throw.IfNull(messages);

        List<ChatMessage> messageList = messages as List<ChatMessage> ?? [.. messages];
        CompactionMessageIndex messageIndex = CompactionMessageIndex.Create(messageList);

        await compactionStrategy.CompactAsync(messageIndex, logger, cancellationToken).ConfigureAwait(false);

        return messageIndex.GetIncludedMessages();
    }

    /// <summary>
    /// Applies the compaction strategy to the accumulated message list before forwarding it to the agent.
    /// </summary>
    /// <param name="context">Contains the request context including all accumulated messages.</param>
    /// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests.</param>
    /// <returns>
    /// A task that represents the asynchronous operation. The task result contains an <see cref="AIContext"/>
    /// with the compacted message list.
    /// </returns>
    protected override async ValueTask<AIContext> InvokingCoreAsync(InvokingContext context, CancellationToken cancellationToken = default)
    {
#pragma warning disable MAAI001
        FeatureUsage.MarkUsed((int)FeatureIndex.CoreCompactionProvider);
#pragma warning restore MAAI001

        using Activity? activity = CompactionTelemetry.ActivitySource.StartActivity(CompactionTelemetry.ActivityNames.CompactionProviderInvoke);

        ILoggerFactory loggerFactory = this.GetLoggerFactory(context.Agent);
        ILogger logger = loggerFactory.CreateLogger<CompactionProvider>();

        AgentSession? session = context.Session;
        IEnumerable<ChatMessage>? allMessages = context.AIContext.Messages;

        if (session is null || allMessages is null)
        {
            logger.LogCompactionProviderSkipped("no session or no messages");
            return context.AIContext;
        }

        ChatClientAgentSession? chatClientSession = session.GetService<ChatClientAgentSession>();
        if (chatClientSession is not null &&
            !string.IsNullOrWhiteSpace(chatClientSession.ConversationId) &&
            !string.Equals(chatClientSession.ConversationId, PerServiceCallChatHistoryPersistingChatClient.LocalHistoryConversationId, StringComparison.Ordinal))
        {
            logger.LogCompactionProviderSkipped("session managed by remote service");
            return context.AIContext;
        }

        List<ChatMessage> messageList = allMessages as List<ChatMessage> ?? [.. allMessages];

        State state = this._sessionState.GetOrInitializeState(session);

        CompactionMessageIndex messageIndex;
        if (state.MessageGroups.Count > 0)
        {
            // Treat all messages already in the index as chat history without mutating caller-owned
            // ChatMessage instances in place. During an in-run function-calling loop (without
            // per-service-call persistence), the opening user message is still awaiting end-of-run
            // ChatHistoryProvider persistence; mutating it to ChatHistory here would cause it to be
            // filtered out of stored history and trigger a full index rebuild on the next turn.
            string? sourceId = this.GetType().FullName;
            List<CompactionMessageGroup> historicalGroups = new(state.MessageGroups.Count);
            foreach (CompactionMessageGroup group in state.MessageGroups)
            {
                historicalGroups.Add(WithChatHistoryAttribution(group, sourceId));
            }

            messageIndex = new(historicalGroups);

            // Update existing index with any new messages appended since the last call.
            messageIndex.Update(messageList);
        }
        else
        {
            // First pass — initialize the message index from scratch.
            messageIndex = CompactionMessageIndex.Create(messageList);
        }

        string strategyName = this._compactionStrategy.GetType().Name;
        int beforeMessages = messageIndex.IncludedMessageCount;
        int beforeTokens = messageIndex.IncludedTokenCount;
        logger.LogCompactionProviderApplying(beforeMessages, strategyName);

        // Snapshot mutable exclusion flags on groups shared with session state so a mid-pass exception
        // or cancellation never leaves state.MessageGroups with half-applied exclusions and lost replacements.
        List<(CompactionMessageGroup Group, bool IsExcluded, string? ExcludeReason)>? groupSnapshots = null;
        if (state.MessageGroups.Count > 0)
        {
            groupSnapshots = new(messageIndex.Groups.Count);
            foreach (CompactionMessageGroup group in messageIndex.Groups)
            {
                groupSnapshots.Add((group, group.IsExcluded, group.ExcludeReason));
            }
        }

        // Apply compaction
        bool compacted;
        try
        {
            compacted = await this._compactionStrategy.CompactAsync(
                messageIndex,
                loggerFactory.CreateLogger(this._compactionStrategy.GetType()),
                cancellationToken).ConfigureAwait(false);
        }
        catch
        {
            if (groupSnapshots is not null)
            {
                foreach ((CompactionMessageGroup group, bool isExcluded, string? excludeReason) in groupSnapshots)
                {
                    group.IsExcluded = isExcluded;
                    group.ExcludeReason = excludeReason;
                }
            }

            throw;
        }

        int afterMessages = messageIndex.IncludedMessageCount;
        int afterTokens = messageIndex.IncludedTokenCount;
        if (compacted || afterMessages < beforeMessages || afterTokens < beforeTokens)
        {
            activity?
                .SetTag(CompactionTelemetry.Tags.Compacted, true)
                .SetTag(CompactionTelemetry.Tags.BeforeMessages, beforeMessages)
                .SetTag(CompactionTelemetry.Tags.AfterMessages, afterMessages)
                .SetTag(CompactionTelemetry.Tags.BeforeTokens, beforeTokens)
                .SetTag(CompactionTelemetry.Tags.AfterTokens, afterTokens);

            logger.LogCompactionProviderApplied(beforeMessages, afterMessages, beforeTokens, afterTokens);
        }

        // Persist the index
        state.MessageGroups.Clear();
        state.MessageGroups.AddRange(messageIndex.Groups);

        // Treat compaction-generated summaries and replacements of previously stored chat history as
        // ChatHistory so end-of-run persistence does not duplicate them. When a structure-preserving
        // strategy replaces a brand-new External group (for example caller-supplied tool messages at
        // the agent level), keep its External source on the first turn so ChatHistoryProvider does not
        // silently drop both the excluded original and the replacement; the next turn will mark it as
        // ChatHistory via WithChatHistoryAttribution.
        for (int groupIndex = 0; groupIndex < messageIndex.Groups.Count; groupIndex++)
        {
            CompactionMessageGroup group = messageIndex.Groups[groupIndex];
            bool isDerivedGroup = !CompactionMessageIndex.IsRawGroup(group);

            bool shouldStampDerivedGroupAsChatHistory = false;
            if (isDerivedGroup)
            {
                if (group.Kind == CompactionGroupKind.Summary)
                {
                    shouldStampDerivedGroupAsChatHistory = true;
                }
                else
                {
                    // Walk back across any excluded intermediate derived groups (for example in a
                    // multi-stage reduction pipeline) to resolve source attribution from the original raw group.
                    int originIndex = groupIndex - 1;
                    while (originIndex >= 0
                        && messageIndex.Groups[originIndex].IsExcluded
                        && messageIndex.Groups[originIndex].IsDerived
                        && messageIndex.Groups[originIndex].Kind != CompactionGroupKind.Summary)
                    {
                        originIndex--;
                    }

                    shouldStampDerivedGroupAsChatHistory =
                        originIndex < 0
                        || !messageIndex.Groups[originIndex].IsExcluded
                        || !CompactionMessageIndex.IsRawGroup(messageIndex.Groups[originIndex])
                        || messageIndex.Groups[originIndex].Messages.All(
                            m => m.GetAgentRequestMessageSourceType() == AgentRequestMessageSourceType.ChatHistory);
                }
            }

            foreach (ChatMessage message in group.Messages)
            {
                if (message.GetAgentRequestMessageSourceType() == AgentRequestMessageSourceType.ChatHistory)
                {
                    continue;
                }

                bool isDerivedClone = shouldStampDerivedGroupAsChatHistory && !messageList.Any(x => ReferenceEquals(x, message));
                bool isSyntheticMessage = !isDerivedGroup && !messageList.Any(x => x.ContentEquals(message));
                if (isDerivedClone || isSyntheticMessage)
                {
                    message.AdditionalProperties = message.AdditionalProperties?.Clone() ?? [];
                    message.AdditionalProperties[AgentRequestMessageSourceAttribution.AdditionalPropertiesKey] =
                        new AgentRequestMessageSourceAttribution(AgentRequestMessageSourceType.ChatHistory, this.GetType().FullName);
                }
            }
        }

        return new AIContext
        {
            Instructions = context.AIContext.Instructions,
            Messages = messageIndex.GetIncludedMessages(),
            Tools = context.AIContext.Tools
        };
    }

    private ILoggerFactory GetLoggerFactory(AIAgent agent) =>
        this._loggerFactory ??
        agent.GetService<IChatClient>()?.GetService<ILoggerFactory>() ??
        NullLoggerFactory.Instance;

    private static CompactionMessageGroup WithChatHistoryAttribution(CompactionMessageGroup group, string? sourceId)
    {
        bool needsAttribution = false;
        for (int i = 0; i < group.Messages.Count; i++)
        {
            if (group.Messages[i].GetAgentRequestMessageSourceType() != AgentRequestMessageSourceType.ChatHistory)
            {
                needsAttribution = true;
                break;
            }
        }

        // Preserve the existing group reference when every message is already attributed as ChatHistory
        // so strategies tracking per-group state (such as ToolResultReductionCompactionStrategy) keep identity.
        if (!needsAttribution)
        {
            return group;
        }

        List<ChatMessage> attributedMessages = new(group.Messages.Count);
        for (int i = 0; i < group.Messages.Count; i++)
        {
            ChatMessage message = group.Messages[i];
            attributedMessages.Add(
                message.GetAgentRequestMessageSourceType() == AgentRequestMessageSourceType.ChatHistory
                    ? message
                    : message.WithAgentRequestMessageSource(AgentRequestMessageSourceType.ChatHistory, sourceId));
        }

        return new CompactionMessageGroup(
            group.Kind,
            attributedMessages,
            group.ByteCount,
            group.TokenCount,
            group.TurnIndex,
            group.IsDerived)
        {
            IsExcluded = group.IsExcluded,
            ExcludeReason = group.ExcludeReason,
        };
    }

    /// <summary>
    /// Represents the persisted state of a <see cref="CompactionProvider"/> stored in the <see cref="AgentSession.StateBag"/>.
    /// </summary>
    internal sealed class State
    {
        /// <summary>
        /// Gets or sets the message index groups used for incremental compaction updates.
        /// </summary>
        [JsonPropertyName("messagegroups")]
        public List<CompactionMessageGroup> MessageGroups { get; set; } = [];
    }
}
