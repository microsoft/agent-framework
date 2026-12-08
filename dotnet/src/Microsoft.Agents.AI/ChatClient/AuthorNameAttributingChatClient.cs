// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI;

/// <summary>
/// A delegating chat client that sets <see cref="ChatMessage.AuthorName"/> to the name of the running
/// <see cref="ChatClientAgent"/> on each response message and streaming update as soon as the inner client returns it.
/// </summary>
/// <remarks>
/// <para>
/// <see cref="ChatClientAgent"/> also sets the author name on its response messages at the end of a run. By then,
/// <see cref="FunctionInvokingChatClient"/> has already sent the run's intermediate assistant messages, such as tool calls,
/// back to the service without the name, while chat history replays them with the name on later runs. Services that
/// serialize the author name, such as OpenAI Chat Completions, then receive a request prefix that differs from the one they
/// saw before, which defeats prompt caching. Positioned between <see cref="FunctionInvokingChatClient"/> and the leaf
/// <see cref="IChatClient"/>, this decorator sets the name when each message is produced, so the messages sent within a run
/// match the ones persisted to and replayed from chat history.
/// </para>
/// <para>
/// The name is read from the <see cref="ChatClientAgent"/> in <see cref="AIAgent.CurrentRunContext"/>. Outside of an agent
/// run, or when the agent has no name, responses pass through unchanged. An author name that is already set is not overwritten.
/// </para>
/// </remarks>
internal sealed class AuthorNameAttributingChatClient : DelegatingChatClient
{
    /// <summary>
    /// Initializes a new instance of the <see cref="AuthorNameAttributingChatClient"/> class.
    /// </summary>
    /// <param name="innerClient">The underlying chat client that will handle the core operations.</param>
    public AuthorNameAttributingChatClient(IChatClient innerClient)
        : base(innerClient)
    {
    }

    /// <inheritdoc/>
    public override async Task<ChatResponse> GetResponseAsync(
        IEnumerable<ChatMessage> messages,
        ChatOptions? options = null,
        CancellationToken cancellationToken = default)
    {
        ChatResponse response = await base.GetResponseAsync(messages, options, cancellationToken).ConfigureAwait(false);

        if (GetAgentName() is string agentName)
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
            update.AuthorName ??= agentName;
            yield return update;
        }
    }

    private static string? GetAgentName() =>
        AIAgent.CurrentRunContext?.Agent.GetService<ChatClientAgent>()?.Name;
}
