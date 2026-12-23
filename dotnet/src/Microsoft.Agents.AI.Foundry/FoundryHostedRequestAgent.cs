// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using OpenAI.Responses;

#pragma warning disable OPENAI001
#pragma warning disable SCME0001
#pragma warning disable MEAI001

namespace Microsoft.Agents.AI.Foundry;

/// <summary>
/// Delegating agent that applies Foundry hosted-agent request context:
/// resolves the sticky hosted-agent session id, injects <c>agent_session_id</c> into the
/// Responses body, stamps the session's <c>x-ms-user-identity</c>, and writes the
/// platform-returned session id back onto the <see cref="AgentSession"/>.
/// </summary>
/// <remarks>
/// Streaming applies the run's snapshotted <see cref="HostedSessionIdCaptureScope"/> and
/// <see cref="UserIdentityScope"/> before cloning run options, before each iterator advancement,
/// and before inner disposal. An async iterator resumes in the consumer's execution context, so
/// both scopes must be assigned again after each yield and during disposal.
/// </remarks>
internal sealed class FoundryHostedRequestAgent : DelegatingAIAgent
{
    public FoundryHostedRequestAgent(AIAgent innerAgent)
        : base(innerAgent)
    {
    }

    /// <inheritdoc/>
    protected override async Task<AgentResponse> RunCoreAsync(
        IEnumerable<ChatMessage> messages,
        AgentSession? session = null,
        AgentRunOptions? options = null,
        CancellationToken cancellationToken = default)
    {
        var scope = ResolveRunScope(session, options);
        // Apply both scopes before option cloning so extensible ChatOptions.Clone() runs under
        // this run's scope rather than inheriting an outer run's identity or capture box.
        ApplyScopes(scope);
        try
        {
            var effectiveOptions = PrepareOptions(options, scope.SessionIdBox);
            return await this.InnerAgent.RunAsync(messages, session, effectiveOptions, cancellationToken).ConfigureAwait(false);
        }
        finally
        {
            // Persist any platform-captured hosted session id even when option cloning or later agent processing fails.
            ApplySessionSticky(session, scope.SessionIdBox);
        }
    }

    /// <inheritdoc/>
    protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
        IEnumerable<ChatMessage> messages,
        AgentSession? session = null,
        AgentRunOptions? options = null,
        [EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        var scope = ResolveRunScope(session, options);
        // Apply both scopes before option cloning and enumerator creation so extensible
        // ChatOptions.Clone() executes under this run's scope rather than an outer run's scope.
        ApplyScopes(scope);
        IAsyncEnumerator<AgentResponseUpdate>? enumerator = null;
        try
        {
            var effectiveOptions = PrepareOptions(options, scope.SessionIdBox);
            enumerator = this.InnerAgent
                .RunStreamingAsync(messages, session, effectiveOptions, cancellationToken)
                .GetAsyncEnumerator(cancellationToken);

            while (true)
            {
                // Async iterators resume in the consumer's ExecutionContext after each yield return,
                // so re-apply both run scopes before every inner iterator advancement.
                ApplyScopes(scope);
                if (!await enumerator.MoveNextAsync().ConfigureAwait(false))
                {
                    yield break;
                }

                yield return enumerator.Current;
            }
        }
        finally
        {
            try
            {
                if (enumerator is not null)
                {
                    // Re-apply both run scopes before inner disposal so cleanup (including early
                    // consumer break) uses this run's scope rather than the consumer's.
                    ApplyScopes(scope);
                    await enumerator.DisposeAsync().ConfigureAwait(false);
                }
            }
            finally
            {
                // Persist any platform-captured hosted session id even when option cloning, later
                // agent processing, or inner disposal fails, and when the consumer disposes early.
                ApplySessionSticky(session, scope.SessionIdBox);
            }
        }
    }

    private static RunScope ResolveRunScope(AgentSession? session, AgentRunOptions? options)
    {
        ChatOptions? chatOptions = options is ChatClientAgentRunOptions cro ? cro.ChatOptions : null;

        string? sessionHostedId = session?.FoundryHostedAgentSessionId;
        string? optionsHostedId = chatOptions?.GetFoundryHostedAgentSessionId();

        if (!string.IsNullOrWhiteSpace(sessionHostedId)
            && !string.IsNullOrWhiteSpace(optionsHostedId)
            && !string.Equals(sessionHostedId, optionsHostedId, StringComparison.Ordinal))
        {
            throw new InvalidOperationException(
                """
                The hosted-agent session id provided via ChatOptions is different from the id stored on the provided AgentSession.
                Only one hosted-agent session id can be used for a run.
                """);
        }

        string? resolvedHostedId = !string.IsNullOrWhiteSpace(optionsHostedId) ? optionsHostedId : sessionHostedId;
        var sessionIdBox = new StrongBox<string?>(resolvedHostedId);

        // Snapshot user identity once per run so concurrent session mutations cannot alter an
        // in-flight streaming or multi-round turn.
        string? userIdentity = session?.FoundryHostedAgentUserIdentity;

        return new RunScope(sessionIdBox, userIdentity);
    }

    private static ChatClientAgentRunOptions PrepareOptions(AgentRunOptions? options, StrongBox<string?> sessionIdBox)
    {
        // Always ensure ChatOptions + factory so (a) an existing id is sent on every service call
        // and (b) a platform-created id captured mid-run is sent on later function-loop calls.
        var effectiveOptions = EnsureChatOptions(options, out ChatOptions chatOptions);
        AttachHostedSessionIdFactory(chatOptions, sessionIdBox);
        return effectiveOptions;
    }

    private static void ApplyScopes(RunScope scope)
    {
        // Always assign both scopes (including null UserIdentity) so a nested Foundry run does
        // not inherit a parent AsyncLocal value or mutate a parent run's session capture box.
        HostedSessionIdCaptureScope.Current = scope.SessionIdBox;
        UserIdentityScope.Current = scope.UserIdentity;
    }

    private static ChatClientAgentRunOptions EnsureChatOptions(AgentRunOptions? options, out ChatOptions chatOptions)
    {
        if (options is ChatClientAgentRunOptions existing)
        {
            // Clone so per-run RawRepresentationFactory wrapping does not mutate caller-owned options
            // or stack factories when the same instance is reused across runs.
            var clone = (ChatClientAgentRunOptions)existing.Clone();
            clone.ChatOptions ??= new ChatOptions();
            chatOptions = clone.ChatOptions;
            return clone;
        }

        chatOptions = new ChatOptions();
        var specialized = new ChatClientAgentRunOptions(chatOptions);
        if (options is not null)
        {
            // Preserve base AgentRunOptions fields when upgrading a plain options instance.
#pragma warning disable MEAI001 // ResponseContinuationToken is experimental
            specialized.ContinuationToken = options.ContinuationToken;
#pragma warning restore MEAI001
            specialized.AllowBackgroundResponses = options.AllowBackgroundResponses;
            specialized.ResponseFormat = options.ResponseFormat;
            specialized.AdditionalProperties = options.AdditionalProperties?.Clone();
        }

        return specialized;
    }

    private static void AttachHostedSessionIdFactory(ChatOptions chatOptions, StrongBox<string?> sessionIdBox)
    {
        var previousFactory = chatOptions.RawRepresentationFactory;
        chatOptions.RawRepresentationFactory = client =>
        {
            object? previous = previousFactory?.Invoke(client);
            if (previous is not null and not CreateResponseOptions)
            {
                return previous;
            }

            var responseOptions = previous as CreateResponseOptions ?? new CreateResponseOptions();
            if (!string.IsNullOrWhiteSpace(sessionIdBox.Value))
            {
                responseOptions.Patch.Set("$.agent_session_id"u8, sessionIdBox.Value);
            }

            return responseOptions;
        };
    }

    private static void ApplySessionSticky(AgentSession? session, StrongBox<string?> sessionIdBox)
    {
        if (session is null || string.IsNullOrWhiteSpace(sessionIdBox.Value))
        {
            return;
        }

        session.FoundryHostedAgentSessionId = sessionIdBox.Value!;
    }

    private sealed class RunScope
    {
        public RunScope(StrongBox<string?> sessionIdBox, string? userIdentity)
        {
            this.SessionIdBox = sessionIdBox;
            this.UserIdentity = userIdentity;
        }

        public StrongBox<string?> SessionIdBox { get; }
        public string? UserIdentity { get; }
    }
}
