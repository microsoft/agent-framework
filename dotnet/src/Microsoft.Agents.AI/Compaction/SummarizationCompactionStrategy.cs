// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Diagnostics.CodeAnalysis;
using System.Linq;
#if NET8_0_OR_GREATER
using System.Runtime.CompilerServices;
#else
using System.Reflection;
#endif
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Compaction;

/// <summary>
/// A compaction strategy that uses an LLM to summarize older portions of the conversation,
/// replacing them with a single summary message that preserves key facts and context.
/// </summary>
/// <remarks>
/// <para>
/// This strategy protects system messages and the most recent <see cref="MinimumPreservedGroups"/>
/// non-system groups. All older groups are collected and sent to the <see cref="IChatClient"/>
/// for summarization. The resulting summary replaces those messages as a single assistant message
/// with <see cref="CompactionGroupKind.Summary"/>.
/// </para>
/// <para>
/// <see cref="MinimumPreservedGroups"/> is a hard floor: even if the <see cref="CompactionStrategy.Target"/>
/// has not been reached, compaction will not touch the last <see cref="MinimumPreservedGroups"/> non-system groups.
/// </para>
/// <para>
/// The <see cref="CompactionTrigger"/> predicate controls when compaction proceeds. Use
/// <see cref="CompactionTriggers"/> for common trigger conditions such as token thresholds.
/// </para>
/// <para>
/// <strong>Security considerations:</strong> Using this strategy is an explicit opt-in — it must be
/// constructed with a summarization <see cref="IChatClient"/> and configured (e.g. via a harness
/// agent's <c>CompactionStrategy</c> option or <see cref="CompactionProvider"/>). The
/// summarized text produced by the summarization client permanently replaces the original messages in
/// chat history and is trusted the same as any other assistant message going forward. A compromised or
/// malicious summarization service could therefore return a summary containing unsafe instructions,
/// which become a persistent part of the conversation — a form of indirect prompt injection that
/// survives beyond the turn in which it was introduced. Only point <c>chatClient</c> at a summarization
/// service you trust as much as the primary model.
/// </para>
/// </remarks>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public sealed class SummarizationCompactionStrategy : CompactionStrategy
{
    /// <summary>
    /// The default summarization prompt used when none is provided.
    /// </summary>
    public const string DefaultSummarizationPrompt =
        """
        You are a conversation summarizer. Produce a concise summary of the conversation that preserves:

        - Key facts, decisions, and user preferences
        - Important context needed for future turns
        - Tool call outcomes and their significance

        Omit pleasantries and redundant exchanges. Be factual and brief.
        """;

    /// <summary>
    /// The default minimum number of most-recent non-system groups to preserve.
    /// </summary>
    public const int DefaultMinimumPreserved = 8;

    private const string NoToolCallsInstruction = "Do not call any tools. Reply with the summary text only.";
    private const string SummaryOnlyInstruction = "Reply with the summary text only.";
    private const string ToolCallRejection = "Tool calls are not available while the conversation is being summarized. Reply with the summary text only.";

    /// <summary>
    /// Initializes a new instance of the <see cref="SummarizationCompactionStrategy"/> class.
    /// </summary>
    /// <param name="chatClient">
    /// The <see cref="IChatClient"/> to use for generating summaries. A smaller, faster model is
    /// recommended, unless <see cref="PreservePromptCachePrefix"/> is enabled, which requires the agent's model
    /// to reuse its prompt cache. <strong>Security:</strong> Its output permanently replaces the original messages in
    /// chat history, so only use a summarization service you trust as much as the primary model — see
    /// the type-level security considerations for the indirect-prompt-injection risk of an untrusted
    /// summarizer.
    /// </param>
    /// <param name="trigger">
    /// The <see cref="CompactionTrigger"/> that controls when compaction proceeds.
    /// </param>
    /// <param name="minimumPreservedGroups">
    /// The minimum number of most-recent non-system message groups to preserve.
    /// This is a hard floor — compaction will not summarize groups beyond this limit,
    /// regardless of the target condition. Defaults to 8, preserving the current and recent exchanges.
    /// </param>
    /// <param name="summarizationPrompt">
    /// An optional custom system prompt for the summarization LLM call. When <see langword="null"/>,
    /// <see cref="DefaultSummarizationPrompt"/> is used.
    /// </param>
    /// <param name="target">
    /// An optional target condition that controls when compaction stops. When <see langword="null"/>,
    /// defaults to the inverse of the <paramref name="trigger"/> — compaction stops as soon as the trigger would no longer fire.
    /// </param>
    public SummarizationCompactionStrategy(
        IChatClient chatClient,
        CompactionTrigger trigger,
        int minimumPreservedGroups = DefaultMinimumPreserved,
        string? summarizationPrompt = null,
        CompactionTrigger? target = null)
        : base(trigger, target)
    {
        this.ChatClient = Throw.IfNull(chatClient);
        this.MinimumPreservedGroups = EnsureNonNegative(minimumPreservedGroups);
        this.SummarizationPrompt = summarizationPrompt ?? DefaultSummarizationPrompt;
    }

    /// <summary>
    /// Gets the chat client used for generating summaries.
    /// </summary>
    public IChatClient ChatClient { get; }

    /// <summary>
    /// Gets the minimum number of most-recent non-system groups that are always preserved.
    /// This is a hard floor that compaction cannot exceed, regardless of the target condition.
    /// </summary>
    public int MinimumPreservedGroups { get; }

    /// <summary>
    /// Gets the prompt used when requesting summaries from the chat client.
    /// </summary>
    public string SummarizationPrompt { get; }

    /// <summary>
    /// Gets or sets a value indicating whether summarization requests reuse the prompt-cache prefix of the agent's requests.
    /// </summary>
    /// <remarks>
    /// <para>
    /// By default (<see langword="false"/>), the summary is requested as a separate conversation starting with
    /// <see cref="SummarizationPrompt"/> as a system message followed by the messages being summarized, without the
    /// agent's instructions or tools. Because that request starts differently from the agent's own requests, providers
    /// with prefix-based prompt caching cannot reuse cached tokens from earlier agent turns.
    /// </para>
    /// <para>
    /// When <see langword="true"/> and the strategy runs inside a <see cref="CompactionProvider"/>, the summary request
    /// instead reuses the agent request's instructions, tools, and messages (including in-place system messages) up
    /// through the last summarized group, followed by a trailing user message containing <see cref="SummarizationPrompt"/>.
    /// Function tools are forwarded as non-invocable declarations so their definitions match while preventing invocation
    /// and approval interception; hosted tools are forwarded unchanged and remain active on the service during
    /// summarization while the prompt instructs the model not to call tools. Non-required tool modes (such as
    /// <see cref="ChatToolMode.None"/> and <see cref="ChatToolMode.Auto"/>) are preserved from the agent request so
    /// cached prefixes stay aligned and <see cref="ChatToolMode.None"/> restrictions are honored, while
    /// <see cref="RequiredChatToolMode"/> is omitted so the model is not forced to call a tool instead of summarizing.
    /// If the model still emits unanswered function calls, they are answered with a tool-rejection result and the
    /// request is retried once. If no summary text is produced, the excluded groups are restored and compaction is
    /// skipped.
    /// </para>
    /// <para>
    /// Prompt-cache reuse requires <see cref="ChatClient"/> to target the same endpoint and model as the agent. Pass the
    /// underlying model <see cref="IChatClient"/> rather than an agent-decorated pipeline, and avoid exposing unshadowed
    /// invocable or approval-required <see cref="FunctionInvokingChatClient.AdditionalTools"/>. When both the agent and
    /// summarization clients expose <see cref="ChatClientMetadata"/> and their provider name, endpoint URI, or default
    /// model conflict, the strategy falls back to the default summarization request so agent instructions, tool schemas,
    /// and hosted-tool configuration are not sent to a mismatched endpoint. Register <see cref="CompactionProvider"/>
    /// last among agent-level <see cref="AIContextProvider"/> instances so it observes instructions and tools contributed
    /// by earlier providers. When no request context is available (for example, when running through
    /// <see cref="ChatStrategyExtensions.AsChatReducer"/>, <see cref="CompactionProvider.CompactAsync"/>, or a chat
    /// history reducer), the default summarization request is used.
    /// </para>
    /// <para>
    /// <strong>Security considerations:</strong> When enabled, hosted tools (such as <see cref="HostedWebSearchTool"/>,
    /// <see cref="HostedMcpServerTool"/>, and <see cref="HostedCodeInterpreterTool"/>) and their configuration (including
    /// <see cref="HostedMcpServerTool.Headers"/>) are forwarded unchanged with non-required tool modes preserved (or left
    /// unset when the agent uses default tool choice) so provider tool prefixes remain cacheable. Although any response
    /// containing a hosted tool call or approval request is rejected before replacing history, untrusted content in
    /// summarized messages could still attempt indirect prompt injection against server-executed hosted tools during the
    /// summarization request. Avoid combining <see cref="PreservePromptCachePrefix"/> with write-capable or
    /// <see cref="HostedMcpServerToolApprovalMode.NeverRequire"/> hosted MCP tools, or with
    /// <see cref="HostedWebSearchTool"/> on conversations containing sensitive data that must not be sent in search
    /// queries.
    /// </para>
    /// </remarks>
    public bool PreservePromptCachePrefix { get; set; }

    /// <inheritdoc/>
    protected override async ValueTask<bool> CompactCoreAsync(CompactionMessageIndex index, ILogger logger, CancellationToken cancellationToken)
    {
        // Count non-system, non-excluded groups to determine which are protected
        int nonSystemIncludedCount = 0;
        for (int i = 0; i < index.Groups.Count; i++)
        {
            CompactionMessageGroup group = index.Groups[i];
            if (!group.IsExcluded && group.Kind != CompactionGroupKind.System)
            {
                nonSystemIncludedCount++;
            }
        }

        int protectedFromEnd = Math.Min(this.MinimumPreservedGroups, nonSystemIncludedCount);
        int maxSummarizable = nonSystemIncludedCount - protectedFromEnd;

        if (maxSummarizable <= 0)
        {
            return false;
        }

        // Agent-scoped decorators read AIAgent.CurrentRunContext and mutate live session state (pending
        // tool approvals, chat history) or re-enter CompactionProvider. Fail closed before marking groups
        // or calling the model when an agent-decorated pipeline is supplied during an active agent run.
        if (AIAgent.CurrentRunContext is not null && HasAgentPipelineMiddleware(this.ChatClient))
        {
            logger.LogSummarizationFailed(0, "The summarization ChatClient cannot contain agent-scoped pipeline middleware during an active agent run.");
            return false;
        }

        // When enabled and request context is available, repeat the agent's request prefix so prefix-based
        // prompt caches can serve the shared instructions, tools, and conversation messages from cache.
        ChatOptions? requestOptions = this.PreservePromptCachePrefix ? index.RequestOptions : null;
        if (requestOptions is not null &&
            !IsCompatibleClientMetadata(index.RequestClientMetadata, this.ChatClient.GetService<ChatClientMetadata>()))
        {
            // Prompt-cache reuse requires the same provider, endpoint, and model; falling back also prevents
            // forwarding agent instructions and HostedMcpServerTool.Headers credentials to a mismatched endpoint.
            logger.LogPromptCachePrefixSkippedClientMismatch();
            requestOptions = null;
        }

        if (requestOptions?.Tools is { Count: > 0 } &&
            this.ChatClient.GetService<ImageGeneratingChatClient>() is not null &&
            requestOptions.Tools.Any(static tool => tool is HostedImageGenerationTool))
        {
            // ImageGeneratingChatClient replaces HostedImageGenerationTool with invocable local AIFunction
            // instances, which would allow local image generation during compaction. Fall back to the
            // tool-free default summarization request instead of forwarding HostedImageGenerationTool.
            requestOptions = null;
        }

        List<AITool>? declarationTools = requestOptions?.Tools is { Count: > 0 }
            ? [.. requestOptions.Tools.Select(static tool => tool is AIFunctionDeclaration declaration ? new NonInvocableFunctionDeclaration(declaration) : tool)]
            : null;

        // FunctionInvokingChatClient resolves AdditionalTools alongside ChatOptions.Tools and checks
        // AdditionalTools independently for ApprovalRequiredAIFunction. Fail closed before marking groups
        // or calling the model when AdditionalTools exposes an unshadowed invocable or approval-required tool.
        if (HasUnsafeAdditionalTools(this.ChatClient, declarationTools))
        {
            logger.LogSummarizationFailed(0, "The summarization ChatClient cannot use unshadowed invocable or approval-required FunctionInvokingChatClient.AdditionalTools during compaction.");
            return false;
        }

        // Mark oldest non-system groups for summarization one at a time until the target is met.
        // Track excluded groups and restore them in finally unless a summary group is committed,
        // covering cancellation, throwing target predicates, LLM failures, and rejected responses.
        List<ChatMessage> summarizationMessages = requestOptions is null ? [new ChatMessage(ChatRole.System, this.SummarizationPrompt)] : [];
        List<CompactionMessageGroup> excludedGroups = [];
        bool committed = false;
        try
        {
            int insertIndex = -1;
            int summarizedMessageCount = 0;

            for (int i = 0; i < index.Groups.Count && excludedGroups.Count < maxSummarizable; i++)
            {
                CompactionMessageGroup group = index.Groups[i];
                if (group.IsExcluded)
                {
                    continue;
                }

                if (group.Kind == CompactionGroupKind.System)
                {
                    // System messages are never summarized, but prefix-preserving requests must keep them in place
                    // so the rendered message prefix matches prior agent requests.
                    if (requestOptions is not null)
                    {
                        summarizationMessages.AddRange(group.Messages);
                    }

                    continue;
                }

                if (insertIndex < 0)
                {
                    insertIndex = i;
                }

                // Collect messages from this group for summarization
                summarizationMessages.AddRange(group.Messages);
                summarizedMessageCount += group.Messages.Count;

                group.IsExcluded = true;
                group.ExcludeReason = $"Summarized by {nameof(SummarizationCompactionStrategy)}";
                excludedGroups.Add(group);

                // Stop marking when target condition is met
                if (this.Target(index))
                {
                    break;
                }
            }

            ChatOptions? summarizationOptions = null;
            if (requestOptions is not null)
            {
                string trailingInstruction = declarationTools is not null ? NoToolCallsInstruction : SummaryOnlyInstruction;
                summarizationMessages.Add(new ChatMessage(ChatRole.User, $"{this.SummarizationPrompt}\n\n{trailingInstruction}"));

                // Preserve non-required tool modes (such as ChatToolMode.None or ChatToolMode.Auto) so we
                // never relax a caller's ChatToolMode.None prohibition on hosted tools and keep tool_choice
                // aligned with the agent's cached prefix. Omit RequiredChatToolMode, which would force the
                // model to call a tool instead of replying with summary text.
                ChatToolMode? summarizationToolMode = requestOptions.ToolMode is RequiredChatToolMode
                    ? null
                    : requestOptions.ToolMode;

                summarizationOptions = new ChatOptions
                {
                    Instructions = requestOptions.Instructions,
                    Tools = declarationTools,
                    ToolMode = summarizationToolMode,
                };
            }

            // Generate summary using the chat client (single LLM call for all marked groups)
            int summarized = excludedGroups.Count;
            if (logger.IsEnabled(LogLevel.Debug))
            {
                logger.LogSummarizationStarting(summarized, summarizedMessageCount, this.ChatClient.GetType().Name);
            }

            using Activity? summarizeActivity = CompactionTelemetry.ActivitySource.StartActivity(CompactionTelemetry.ActivityNames.Summarize);
            summarizeActivity?.SetTag(CompactionTelemetry.Tags.GroupsSummarized, summarized);

            ChatResponse response;
            List<FunctionCallContent>? unansweredCalls = null;
            bool hasDisallowedContent = false;
            try
            {
                response = await this.ChatClient.GetResponseAsync(
                    summarizationMessages,
                    summarizationOptions,
                    cancellationToken).ConfigureAwait(false);

                if (summarizationOptions is not null)
                {
                    (unansweredCalls, hasDisallowedContent) = InspectPrefixResponse(response);
                    if (!hasDisallowedContent &&
                        unansweredCalls.Count > 0 &&
                        unansweredCalls.All(static call => !string.IsNullOrWhiteSpace(call.CallId)))
                    {
                        // Answer unanswered calls rather than mutating tools or tool choice, which would
                        // invalidate the cached prefix, then give the model one chance to reply with text.
                        summarizationMessages = [.. summarizationMessages, .. response.Messages, CreateToolCallRejection(unansweredCalls)];
                        response = await this.ChatClient.GetResponseAsync(
                            summarizationMessages,
                            summarizationOptions,
                            cancellationToken).ConfigureAwait(false);
                        (unansweredCalls, hasDisallowedContent) = InspectPrefixResponse(response);
                    }
                }
            }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                logger.LogSummarizationFailed(summarized, ex.Message);

                return false;
            }

            string summaryText;
            if (summarizationOptions is not null)
            {
                summaryText = ExtractFinalSummaryText(response);
                if (hasDisallowedContent || unansweredCalls is { Count: > 0 } || string.IsNullOrWhiteSpace(summaryText))
                {
                    logger.LogSummarizationFailed(summarized, "The response did not contain a summary.");

                    return false;
                }
            }
            else
            {
                summaryText = string.IsNullOrWhiteSpace(response.Text) ? "[Summary unavailable]" : response.Text;
            }

            summarizeActivity?.SetTag(CompactionTelemetry.Tags.SummaryLength, summaryText.Length);

            // Insert a summary group at the position of the first summarized group
            ChatMessage summaryMessage = new(ChatRole.Assistant, $"[Summary]\n{summaryText}");
            (summaryMessage.AdditionalProperties ??= [])[CompactionMessageGroup.SummaryPropertyKey] = true;

            index.InsertGroup(insertIndex, CompactionGroupKind.Summary, [summaryMessage]);
            committed = true;

            logger.LogSummarizationCompleted(summaryText.Length, insertIndex);

            return true;
        }
        finally
        {
            if (!committed && excludedGroups.Count > 0)
            {
                RestoreGroups(excludedGroups);
            }
        }
    }

    private static bool IsCompatibleClientMetadata(ChatClientMetadata? agentMetadata, ChatClientMetadata? summarizerMetadata)
    {
        if (agentMetadata is null || summarizerMetadata is null)
        {
            return true;
        }

        if (!string.IsNullOrWhiteSpace(agentMetadata.ProviderName) &&
            !string.IsNullOrWhiteSpace(summarizerMetadata.ProviderName) &&
            !string.Equals(agentMetadata.ProviderName, summarizerMetadata.ProviderName, StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        if (agentMetadata.ProviderUri is not null &&
            summarizerMetadata.ProviderUri is not null &&
            !EndpointUrisMatch(agentMetadata.ProviderUri, summarizerMetadata.ProviderUri))
        {
            return false;
        }

        if (!string.IsNullOrWhiteSpace(agentMetadata.DefaultModelId) &&
            !string.IsNullOrWhiteSpace(summarizerMetadata.DefaultModelId) &&
            !string.Equals(agentMetadata.DefaultModelId, summarizerMetadata.DefaultModelId, StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        return true;
    }

    private static bool EndpointUrisMatch(Uri left, Uri right)
    {
        if (!left.IsAbsoluteUri || !right.IsAbsoluteUri)
        {
            return string.Equals(left.OriginalString.TrimEnd('/'), right.OriginalString.TrimEnd('/'), StringComparison.OrdinalIgnoreCase);
        }

        return string.Equals(left.Scheme, right.Scheme, StringComparison.OrdinalIgnoreCase) &&
               string.Equals(left.Host, right.Host, StringComparison.OrdinalIgnoreCase) &&
               left.Port == right.Port &&
               string.Equals(left.AbsolutePath.TrimEnd('/'), right.AbsolutePath.TrimEnd('/'), StringComparison.Ordinal) &&
               string.Equals(left.Query, right.Query, StringComparison.Ordinal);
    }

    private static bool HasAgentPipelineMiddleware(IChatClient chatClient) =>
        chatClient.GetService<ApprovalResponseBindingChatClient>() is not null ||
        chatClient.GetService<ApprovalNotRequiredFunctionBypassingChatClient>() is not null ||
        chatClient.GetService<InvocableFunctionBypassingChatClient>() is not null ||
        chatClient.GetService<MessageInjectingChatClient>() is not null ||
        chatClient.GetService<PerServiceCallChatHistoryPersistingChatClient>() is not null ||
        chatClient.GetService<AIContextProviderChatClient>() is not null;

    private static bool HasUnsafeAdditionalTools(IChatClient chatClient, List<AITool>? declarationTools)
    {
        HashSet<string>? shadowedNames = null;
        List<FunctionInvokingChatClient>? visited = null;
        IChatClient? current = chatClient;

        // DelegatingChatClient.GetService<FunctionInvokingChatClient>() returns only the outermost layer.
        // Walk past each discovered FunctionInvokingChatClient so nested invocation layers cannot hide
        // unshadowed invocable or approval-required AdditionalTools behind an outer layer with none.
        while (current is not null)
        {
            FunctionInvokingChatClient? ficc = current.GetService<FunctionInvokingChatClient>();
            if (ficc is null)
            {
                return false;
            }

            if (ficc.AdditionalTools is { Count: > 0 } additionalTools)
            {
                if (shadowedNames is null && declarationTools is { Count: > 0 })
                {
                    shadowedNames = new HashSet<string>(StringComparer.Ordinal);
                    for (int i = 0; i < declarationTools.Count; i++)
                    {
                        if (declarationTools[i] is AIFunctionDeclaration declaration)
                        {
                            shadowedNames.Add(declaration.Name);
                        }
                    }
                }

                for (int i = 0; i < additionalTools.Count; i++)
                {
                    AITool tool = additionalTools[i];
                    if (tool.GetService<ApprovalRequiredAIFunction>() is not null)
                    {
                        return true;
                    }

                    if (tool is AIFunction && shadowedNames?.Contains(tool.Name) is not true)
                    {
                        return true;
                    }
                }
            }

            visited ??= [];
            for (int i = 0; i < visited.Count; i++)
            {
                if (ReferenceEquals(visited[i], ficc))
                {
                    return true;
                }
            }

            visited.Add(ficc);

            if (!TryGetInnerClient(ficc, out current))
            {
                return true;
            }
        }

        return false;
    }

#if NET8_0_OR_GREATER
    [UnsafeAccessor(UnsafeAccessorKind.Method, Name = "get_InnerClient")]
    private static extern IChatClient GetDelegatingInnerClient(DelegatingChatClient client);

    private static bool TryGetInnerClient(DelegatingChatClient client, out IChatClient? innerClient)
    {
        innerClient = GetDelegatingInnerClient(client);
        return true;
    }
#else
    private static readonly PropertyInfo? s_delegatingInnerClientProperty =
        typeof(DelegatingChatClient).GetProperty("InnerClient", BindingFlags.Instance | BindingFlags.NonPublic);

    private static bool TryGetInnerClient(DelegatingChatClient client, out IChatClient? innerClient)
    {
        if (s_delegatingInnerClientProperty is null)
        {
            innerClient = null;
            return false;
        }

        innerClient = s_delegatingInnerClientProperty.GetValue(client) as IChatClient;
        return true;
    }
#endif

    private static (List<FunctionCallContent> UnansweredCalls, bool HasDisallowedContent) InspectPrefixResponse(ChatResponse response)
    {
        List<FunctionCallContent>? unansweredCalls = null;
        bool hasDisallowedContent = false;

        for (int i = 0; i < response.Messages.Count; i++)
        {
            IList<AIContent> contents = response.Messages[i].Contents;
            for (int j = 0; j < contents.Count; j++)
            {
                switch (contents[j])
                {
                    case InputRequestContent:
                        // Approval or user-input requests are incomplete turns whose accompanying assistant
                        // text must never be stored as a conversation summary.
                        hasDisallowedContent = true;
                        break;

                    case FunctionCallContent { InformationalOnly: false } call:
                        (unansweredCalls ??= []).Add(call);
                        break;

                    case FunctionResultContent result when !string.IsNullOrEmpty(result.CallId) && unansweredCalls is not null:
                        // Consume the earliest preceding open call with the same CallId so a result from an
                        // earlier FICC iteration cannot mask a later unanswered call that reuses the same ID.
                        for (int k = 0; k < unansweredCalls.Count; k++)
                        {
                            if (string.Equals(unansweredCalls[k].CallId, result.CallId, StringComparison.Ordinal))
                            {
                                unansweredCalls.RemoveAt(k);
                                break;
                            }
                        }

                        break;

                    case ToolCallContent when contents[j] is not FunctionCallContent:
                        // Hosted or non-function tool calls indicate the model did not follow the summary-only instruction.
                        hasDisallowedContent = true;
                        break;
                }
            }
        }

        return (unansweredCalls ?? [], hasDisallowedContent);
    }

    private static string ExtractFinalSummaryText(ChatResponse response)
    {
        int lastToolMessageIndex = -1;
        int lastToolContentIndex = -1;

        for (int i = response.Messages.Count - 1; i >= 0; i--)
        {
            ChatMessage message = response.Messages[i];
            if (message.Role == ChatRole.Tool)
            {
                lastToolMessageIndex = i;
                lastToolContentIndex = message.Contents.Count - 1;
                break;
            }

            for (int j = message.Contents.Count - 1; j >= 0; j--)
            {
                if (message.Contents[j] is ToolCallContent or ToolResultContent)
                {
                    lastToolMessageIndex = i;
                    lastToolContentIndex = j;
                    break;
                }
            }

            if (lastToolMessageIndex >= 0)
            {
                break;
            }
        }

        if (lastToolMessageIndex < 0)
        {
            return response.Text;
        }

        // Ignore assistant preamble that preceded intermediate tool calls or results (for example, when an
        // inner FunctionInvokingChatClient handled an unknown tool call before the final reply).
        List<string>? trailingParts = null;
        for (int i = lastToolMessageIndex; i < response.Messages.Count; i++)
        {
            ChatMessage message = response.Messages[i];
            if (message.Role != ChatRole.Assistant)
            {
                continue;
            }

            int startContent = i == lastToolMessageIndex ? lastToolContentIndex + 1 : 0;
            for (int j = startContent; j < message.Contents.Count; j++)
            {
                if (message.Contents[j] is TextContent { Text.Length: > 0 } textContent)
                {
                    (trailingParts ??= []).Add(textContent.Text);
                }
            }
        }

        return trailingParts is null ? string.Empty : string.Concat(trailingParts);
    }

    private static ChatMessage CreateToolCallRejection(List<FunctionCallContent> unansweredCalls) =>
        new(ChatRole.Tool, [.. unansweredCalls.Select(static call => new FunctionResultContent(call.CallId, ToolCallRejection))]);

    private static void RestoreGroups(List<CompactionMessageGroup> groups)
    {
        for (int i = 0; i < groups.Count; i++)
        {
            groups[i].IsExcluded = false;
            groups[i].ExcludeReason = null;
        }
    }

    /// <summary>
    /// Exposes an <see cref="AIFunctionDeclaration"/> as a non-invocable declaration without
    /// delegating <see cref="AITool.GetService"/> to the wrapped declaration.
    /// </summary>
    /// <remarks>
    /// <see cref="AIFunction.AsDeclarationOnly"/> delegates <see cref="AITool.GetService"/> to the inner function,
    /// which allows <see cref="FunctionInvokingChatClient"/> to still discover <see cref="ApprovalRequiredAIFunction"/>
    /// wrappers and convert model tool calls into approval requests instead of returning them for rejection.
    /// </remarks>
    private sealed class NonInvocableFunctionDeclaration : AIFunctionDeclaration
    {
        private readonly AIFunctionDeclaration _innerDeclaration;

        public NonInvocableFunctionDeclaration(AIFunctionDeclaration innerDeclaration)
        {
            this._innerDeclaration = innerDeclaration;
        }

        public override string Name => this._innerDeclaration.Name;

        public override string Description => this._innerDeclaration.Description;

        public override JsonElement JsonSchema => this._innerDeclaration.JsonSchema;

        public override JsonElement? ReturnJsonSchema => this._innerDeclaration.ReturnJsonSchema;

        public override IReadOnlyDictionary<string, object?> AdditionalProperties => this._innerDeclaration.AdditionalProperties;

        public override string ToString() => this._innerDeclaration.ToString();
    }
}
