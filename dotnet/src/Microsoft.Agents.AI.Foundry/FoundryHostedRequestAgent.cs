// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using OpenAI;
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
        bool completedNormally = false;
        try
        {
            var effectiveOptions = PrepareOptions(options, scope.SessionIdBox);
            AgentResponse response = await this.InnerAgent.RunAsync(messages, session, effectiveOptions, cancellationToken).ConfigureAwait(false);
            completedNormally = true;
            return response;
        }
        finally
        {
            // Persist any platform-captured hosted session id even when option cloning or later agent processing fails.
            // Do not mask an already-unwinding exception if a concurrent run pinned a different id first.
            ApplySessionSticky(session, scope.SessionIdBox, throwOnConflict: completedNormally);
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
        bool completedNormally = false;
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
                    // Only surface sticky-session conflicts on normal stream exhaustion (inside the
                    // final MoveNextAsync) so DisposeAsync never masks consumer exceptions in await foreach.
                    completedNormally = true;
                    yield break;
                }

                yield return enumerator.Current;
            }
        }
        finally
        {
            bool disposeSucceeded = false;
            try
            {
                if (enumerator is not null)
                {
                    // Re-apply both run scopes before inner disposal so cleanup (including early
                    // consumer break) uses this run's scope rather than the consumer's.
                    ApplyScopes(scope);
                    await enumerator.DisposeAsync().ConfigureAwait(false);
                }

                disposeSucceeded = true;
            }
            finally
            {
                // Persist any platform-captured hosted session id even when option cloning, later
                // agent processing, consumer processing, or inner disposal fails, and on early break.
                // Surface concurrent conflicts only on normal completion so unwinding exceptions are never masked.
                ApplySessionSticky(session, scope.SessionIdBox, throwOnConflict: completedNormally && disposeSucceeded);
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
        // Unwrap any prior FoundryHostedRequestAgent wrapper so forwarding cloned prepared RunOptions
        // (such as AIAgent.CurrentRunContext.RunOptions) into a nested run never stacks wrappers or
        // leaks the parent run's hosted session id into an unpinned nested run.
        Func<IChatClient, object?>? previousFactory = chatOptions.RawRepresentationFactory;
        if (previousFactory?.Target is HostedSessionIdRawRepresentationFactory existingWrapper)
        {
            previousFactory = existingWrapper.InnerFactory;
        }

        var wrapper = new HostedSessionIdRawRepresentationFactory(previousFactory, sessionIdBox);
        chatOptions.RawRepresentationFactory = wrapper.Invoke;
    }

    private static void ApplySessionSticky(AgentSession? session, StrongBox<string?> sessionIdBox, bool throwOnConflict)
    {
        if (session is null || string.IsNullOrWhiteSpace(sessionIdBox.Value))
        {
            return;
        }

        // Enforce first-writer-wins so concurrent unpinned runs sharing an AgentSession cannot
        // silently clobber each other's captured Foundry hosted session id.
        if (!session.TrySetFoundryHostedAgentSessionIdIfUnset(sessionIdBox.Value!, out string? existingId)
            && throwOnConflict)
        {
            throw new InvalidOperationException(
                $"Concurrent Foundry hosted session conflict. The AgentSession is already pinned to hosted session '{existingId}', " +
                $"so the captured hosted session '{sessionIdBox.Value!.Trim()}' cannot overwrite it.");
        }
    }

    // Top-level CreateResponseOptions JSON paths whose Patch.Remove tombstones or explicit
    // Patch.SetNull overrides are not preserved across JSON round-trip deserialization because
    // ModelReaderWriter.Write omits removed keys and Read maps null back onto unset nullable properties.
    private static readonly byte[][] s_createResponseOptionsPatchPaths =
    [
        "$.model"u8.ToArray(),
        "$.temperature"u8.ToArray(),
        "$.top_p"u8.ToArray(),
        "$.store"u8.ToArray(),
        "$.instructions"u8.ToArray(),
        "$.max_output_tokens"u8.ToArray(),
        "$.parallel_tool_calls"u8.ToArray(),
        "$.background"u8.ToArray(),
        "$.tool_choice"u8.ToArray(),
        "$.tools"u8.ToArray(),
        "$.text"u8.ToArray(),
        "$.reasoning"u8.ToArray(),
        "$.conversation"u8.ToArray(),
        "$.previous_response_id"u8.ToArray(),
        "$.user"u8.ToArray(),
        "$.include"u8.ToArray(),
        "$.metadata"u8.ToArray(),
        "$.truncation"u8.ToArray(),
        "$.service_tier"u8.ToArray(),
        "$.max_tool_calls"u8.ToArray(),
        "$.top_logprobs"u8.ToArray(),
        "$.prompt_cache_key"u8.ToArray(),
        "$.prompt_cache_retention"u8.ToArray(),
        "$.safety_identifier"u8.ToArray(),
        "$.agent"u8.ToArray(),
    ];

    private static bool SerializedJsonContainsAgentSessionId(BinaryData serialized)
    {
        // Inspect the actual serialized JSON produced by ModelReaderWriter.Write so direct Set,
        // SetNull, Append, root Set("$", ...), seed JSON, and JSON unicode-escaped keys (such as
        // "\u0061gent_session_id") are all caught while explicitly removed patches pass cleanly.
        using JsonDocument doc = JsonDocument.Parse(serialized);
        return doc.RootElement.ValueKind == JsonValueKind.Object
            && doc.RootElement.TryGetProperty("agent_session_id"u8, out _);
    }

    private static CreateResponseOptions CloneCreateResponseOptions(CreateResponseOptions source, BinaryData serialized)
    {
        // Round-trip through ModelReaderWriter so Patch.Set("$.agent_session_id") never mutates
        // a caller-owned or shared CreateResponseOptions instance across runs or sessions.
        CreateResponseOptions cloned = ModelReaderWriter.Read<CreateResponseOptions>(serialized, ModelReaderWriterOptions.Json, OpenAIContext.Default)
            ?? new CreateResponseOptions();

        // Replay Patch.Remove tombstones and explicit Patch.SetNull overrides onto the clone so
        // downstream MEAI option population cannot re-emit fields the caller explicitly suppressed.
        foreach (byte[] path in s_createResponseOptionsPatchPaths)
        {
            if (source.Patch.IsRemoved(path))
            {
                cloned.Patch.Remove(path);
            }
            else if (source.Patch.TryGetJson(path, out ReadOnlyMemory<byte> rawJson)
                && rawJson.Span.SequenceEqual("null"u8))
            {
                cloned.Patch.SetNull(path);
            }
        }

        return cloned;
    }

    private sealed class HostedSessionIdRawRepresentationFactory
    {
        private readonly StrongBox<string?> _sessionIdBox;

        public HostedSessionIdRawRepresentationFactory(
            Func<IChatClient, object?>? innerFactory,
            StrongBox<string?> sessionIdBox)
        {
            this.InnerFactory = innerFactory;
            this._sessionIdBox = sessionIdBox;
        }

        public Func<IChatClient, object?>? InnerFactory { get; }

        public object? Invoke(IChatClient client)
        {
            object? previous = this.InnerFactory?.Invoke(client);

            // Guard against an ancestor run's wrapper executing when an intermediate layer (such as
            // ChatClientAgent) wrapped our delegate before prepared options were forwarded into a nested run.
            if (!ReferenceEquals(HostedSessionIdCaptureScope.Current, this._sessionIdBox))
            {
                return previous;
            }

            string? activeSessionId = this._sessionIdBox.Value;
            bool hasSessionId = !string.IsNullOrWhiteSpace(activeSessionId);

            if (previous is not null and not CreateResponseOptions)
            {
                if (hasSessionId)
                {
                    throw new InvalidOperationException(
                        $"ChatOptions.RawRepresentationFactory returned an instance of type '{previous.GetType().FullName}', " +
                        $"which cannot carry the Foundry hosted-agent session id. Return a {nameof(CreateResponseOptions)} instance or null.");
                }

                return previous;
            }

            if (previous is CreateResponseOptions existing)
            {
                BinaryData serialized = ModelReaderWriter.Write(existing, ModelReaderWriterOptions.Json, OpenAIContext.Default);

                // Reject pre-existing agent_session_id properties from any patch or seed JSON form so
                // callers cannot bypass session conflict checks or response session-switch validation.
                if (SerializedJsonContainsAgentSessionId(serialized))
                {
                    throw new InvalidOperationException(
                        "Do not set 'agent_session_id' directly on CreateResponseOptions.Patch. " +
                        "Pin the Foundry hosted session through CreateFoundryHostedAgentSessionAsync or ChatOptions.WithFoundryHostedAgentSessionId instead.");
                }

                if (!hasSessionId)
                {
                    return existing;
                }

                CreateResponseOptions cloned = CloneCreateResponseOptions(existing, serialized);
                cloned.Patch.Set("$.agent_session_id"u8, activeSessionId!.Trim());
                return cloned;
            }

            var responseOptions = new CreateResponseOptions();
            if (hasSessionId)
            {
                responseOptions.Patch.Set("$.agent_session_id"u8, activeSessionId!.Trim());
            }

            return responseOptions;
        }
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
