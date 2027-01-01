// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI;

/// <summary>
/// A delegating chat client that normalizes each service response as soon as the inner <see cref="IChatClient"/>
/// returns it so that messages re-sent inside a run match messages replayed from chat history on later runs,
/// preserving provider prompt-cache prefixes.
/// </summary>
/// <remarks>
/// <para>
/// <see cref="ChatClientAgent"/> stamps <see cref="ChatMessage.AuthorName"/> on response messages at the end of a run.
/// By that time, <see cref="FunctionInvokingChatClient"/> has already re-sent intermediate assistant messages (such as
/// tool calls) without the author name, while chat history replays them with the name on later runs. Providers that
/// serialize the author name (such as OpenAI Chat Completions) then see a different request prefix on the next turn and
/// cannot reuse their prompt cache. Per-service-call persistence and compaction layers also observe or clone responses
/// before the run ends, causing stored history to drop <see cref="ChatMessage.AuthorName"/>.
/// </para>
/// <para>
/// Positioned below <see cref="FunctionInvokingChatClient"/>, per-service-call persistence, and compaction, and above
/// telemetry and the leaf <see cref="IChatClient"/>, this decorator applies response-level normalizations as each
/// response or streaming update arrives. Outside an agent run, or when the running agent has no name, responses pass
/// through unchanged. An existing <see cref="ChatMessage.AuthorName"/> is never overwritten.
/// </para>
/// </remarks>
internal sealed class PromptCachePreservingChatClient : DelegatingChatClient
{
    /// <summary>
    /// Initializes a new instance of the <see cref="PromptCachePreservingChatClient"/> class.
    /// </summary>
    /// <param name="innerClient">The underlying chat client that handles the core operations.</param>
    public PromptCachePreservingChatClient(IChatClient innerClient)
        : base(innerClient)
    {
    }

    /// <inheritdoc/>
    public override async Task<ChatResponse> GetResponseAsync(
        IEnumerable<ChatMessage> messages,
        ChatOptions? options = null,
        CancellationToken cancellationToken = default)
    {
        // Capture the agent name before awaiting the inner client so attribution reflects the invoking run context.
        string? agentName = GetAgentName();

        ChatResponse response = await base.GetResponseAsync(messages, options, cancellationToken).ConfigureAwait(false);

        if (agentName is not null)
        {
            foreach (ChatMessage message in response.Messages)
            {
                message.AuthorName ??= agentName;
            }
        }

        return response;
    }

    /// <inheritdoc/>
    public override async IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
        IEnumerable<ChatMessage> messages,
        ChatOptions? options = null,
        [EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        string? agentName = GetAgentName();

        await foreach (ChatResponseUpdate update in base.GetStreamingResponseAsync(messages, options, cancellationToken).ConfigureAwait(false))
        {
            if (agentName is not null && update is not null)
            {
                update.AuthorName ??= agentName;
            }

            yield return update!;
        }
    }

    private static string? GetAgentName() => AIAgent.CurrentRunContext?.Agent.Name;
}
