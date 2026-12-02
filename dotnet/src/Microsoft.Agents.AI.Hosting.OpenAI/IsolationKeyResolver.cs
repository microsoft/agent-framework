// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Threading;
using System.Threading.Tasks;

namespace Microsoft.Agents.AI.Hosting.OpenAI;

/// <summary>
/// Represents an isolation key resolution result, distinguishing an explicitly resolved <see langword="null"/>
/// key from an unresolved state.
/// </summary>
internal readonly record struct ResolvedIsolationKey(bool IsResolved, string? Key);

/// <summary>
/// Caches explicit isolation key resolutions per <see cref="AgentIsolationKeyProvider"/> instance for a single
/// HTTP request so validation, response creation, and session binding share consistent results without calling
/// the same provider multiple times.
/// </summary>
internal sealed class OpenAIIsolationRequestContext
{
    private Dictionary<AgentIsolationKeyProvider, string?>? _resolvedByProvider;

    public OpenAIIsolationRequestContext(AgentIsolationContext context)
    {
        this.Context = context ?? throw new ArgumentNullException(nameof(context));
    }

    public AgentIsolationContext Context { get; }

    public ResolvedIsolationKey SessionIsolationKey { get; set; }

    public async ValueTask<string?> ResolveAsync(
        AgentIsolationKeyProvider provider,
        CancellationToken cancellationToken)
    {
        if (this._resolvedByProvider is not null && this._resolvedByProvider.TryGetValue(provider, out string? cached))
        {
            return cached;
        }

        string? key = await provider.GetIsolationKeyAsync(this.Context, cancellationToken).ConfigureAwait(false);
        key = string.IsNullOrWhiteSpace(key) ? null : key;
        (this._resolvedByProvider ??= new Dictionary<AgentIsolationKeyProvider, string?>(ReferenceEqualityComparer.Instance))[provider] = key;
        return key;
    }

#pragma warning disable MAAI001
    public async ValueTask<ResolvedIsolationKey> ResolveForSessionStoreAsync(
        AgentSessionStore? sessionStore,
        CancellationToken cancellationToken)
    {
        if (sessionStore?.GetService<IsolationKeyScopedAgentSessionStore>() is not { } isolationStore)
        {
            return default;
        }

        AgentIsolationKeyProvider? storeProvider = isolationStore.GetService<AgentIsolationKeyProvider>();
        string? key = storeProvider is null
            ? null
            : await this.ResolveAsync(storeProvider, cancellationToken).ConfigureAwait(false);

        var resolved = new ResolvedIsolationKey(IsResolved: true, Key: key);
        this.SessionIsolationKey = resolved;
        return resolved;
    }
#pragma warning restore MAAI001
}

/// <summary>
/// Resolves the isolation key for the caller and composes storage identifiers that are scoped to it.
/// </summary>
/// <remarks>
/// <para>
/// This mirrors the scoping performed by <see cref="IsolationKeyScopedAgentSessionStore"/>: a
/// client-supplied identifier is rewritten to <c>{escapedIsolationKey}::{identifier}</c> before it reaches
/// storage, so an identifier belonging to another caller resolves into a namespace that does not contain
/// their data.
/// </para>
/// </remarks>
internal sealed class IsolationKeyResolver
{
    private readonly AgentIsolationKeyProvider? _keyProvider;
    private readonly bool _strict;
    private readonly bool _hasResolvedKey;
    private readonly string? _resolvedKey;

    /// <summary>
    /// Initializes a new instance of the <see cref="IsolationKeyResolver"/> class.
    /// </summary>
    /// <param name="keyProvider">The provider used to resolve the isolation key, or <see langword="null"/> when isolation is not configured.</param>
    /// <param name="strict">When <see langword="true"/>, an <see cref="InvalidOperationException"/> is thrown if the key cannot be determined.</param>
    public IsolationKeyResolver(AgentIsolationKeyProvider? keyProvider, bool strict)
    {
        this._keyProvider = keyProvider;
        this._strict = strict;
    }

    private IsolationKeyResolver(string? resolvedKey)
    {
        this._hasResolvedKey = true;
        this._resolvedKey = string.IsNullOrWhiteSpace(resolvedKey) ? null : resolvedKey;
    }

    /// <summary>
    /// Creates a resolver bound to an already-resolved isolation key so downstream operations do not re-query the provider.
    /// </summary>
    public static IsolationKeyResolver ForResolvedKey(string? key) => new(key);

    /// <summary>
    /// Resolves the isolation key for the current caller without request-specific context.
    /// </summary>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The isolation key, or <see langword="null"/> when isolation is not configured.</returns>
    /// <exception cref="InvalidOperationException">Isolation is configured but no key could be resolved.</exception>
    public ValueTask<string?> GetKeyAsync(CancellationToken cancellationToken)
        => this.GetKeyAsync(AgentIsolationContext.Empty, cancellationToken);

    /// <summary>
    /// Resolves the isolation key for the specified explicit <paramref name="context"/>.
    /// </summary>
    /// <param name="context">The explicit caller and request context.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The isolation key, or <see langword="null"/> when isolation is not configured.</returns>
    /// <exception cref="InvalidOperationException">Isolation is configured but no key could be resolved.</exception>
    public async ValueTask<string?> GetKeyAsync(AgentIsolationContext? context, CancellationToken cancellationToken)
    {
        if (this._hasResolvedKey)
        {
            return this._resolvedKey;
        }

        string? key = this._keyProvider is null
            ? null
            : await this._keyProvider.GetIsolationKeyAsync(context ?? AgentIsolationContext.Empty, cancellationToken).ConfigureAwait(false);

        return this.ValidateKey(key);
    }

    /// <summary>
    /// Resolves the isolation key using a request-scoped cache so the same provider is evaluated at most once per request.
    /// </summary>
    public async ValueTask<string?> GetKeyAsync(OpenAIIsolationRequestContext? requestContext, CancellationToken cancellationToken)
    {
        if (this._hasResolvedKey)
        {
            return this._resolvedKey;
        }

        string? key;
        if (this._keyProvider is null)
        {
            key = null;
        }
        else if (requestContext is not null)
        {
            key = await requestContext.ResolveAsync(this._keyProvider, cancellationToken).ConfigureAwait(false);
        }
        else
        {
            key = await this._keyProvider.GetIsolationKeyAsync(AgentIsolationContext.Empty, cancellationToken).ConfigureAwait(false);
        }

        return this.ValidateKey(key);
    }

    /// <summary>
    /// Resolves the isolation key and composes a storage identifier scoped to it.
    /// </summary>
    /// <param name="id">The bare identifier supplied by the caller.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The scoped identifier, or <paramref name="id"/> when isolation is not configured.</returns>
    public ValueTask<string> ScopeIdAsync(string id, CancellationToken cancellationToken)
        => this.ScopeIdAsync(id, (AgentIsolationContext?)null, cancellationToken);

    /// <summary>
    /// Resolves the isolation key for <paramref name="context"/> and composes a storage identifier scoped to it.
    /// </summary>
    /// <param name="id">The bare identifier supplied by the caller.</param>
    /// <param name="context">The explicit caller and request context.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The scoped identifier, or <paramref name="id"/> when isolation is not configured.</returns>
    public async ValueTask<string> ScopeIdAsync(string id, AgentIsolationContext? context, CancellationToken cancellationToken)
        => ScopeId(id, await this.GetKeyAsync(context, cancellationToken).ConfigureAwait(false));

    /// <summary>
    /// Resolves the isolation key using <paramref name="requestContext"/> and composes a storage identifier scoped to it.
    /// </summary>
    public async ValueTask<string> ScopeIdAsync(string id, OpenAIIsolationRequestContext? requestContext, CancellationToken cancellationToken)
        => ScopeId(id, await this.GetKeyAsync(requestContext, cancellationToken).ConfigureAwait(false));

    private string? ValidateKey(string? key)
    {
        if (string.IsNullOrWhiteSpace(key))
        {
            if (this._strict)
            {
                throw new InvalidOperationException(
                    "Agent isolation key is required but was not provided by the configured AgentIsolationKeyProvider. " +
                    "Ensure the endpoints require an authenticated caller (for example by calling RequireAuthorization()) " +
                    "and that the configured claim type is present on that caller.");
            }

            return null;
        }

        return key;
    }

    /// <summary>
    /// Prefixes a bare identifier with the escaped isolation key, or returns it unchanged when no key applies.
    /// </summary>
    /// <param name="id">The bare identifier.</param>
    /// <param name="key">The isolation key, or <see langword="null"/> when isolation is not configured.</param>
    /// <returns>The scoped identifier.</returns>
    public static string ScopeId(string id, string? key)
        => key is null ? id : $"{EscapeIsolationKey(key)}::{id}";

    /// <summary>
    /// Determines whether an identifier belongs to the supplied isolation key.
    /// </summary>
    /// <param name="scopedId">The scoped identifier.</param>
    /// <param name="key">The isolation key, or <see langword="null"/> when isolation is not configured.</param>
    /// <returns><see langword="true"/> when the identifier belongs to the supplied isolation key; otherwise, <see langword="false"/>.</returns>
    public static bool IsInScope(string scopedId, string? key)
        => key is null || scopedId.StartsWith(GetPrefix(key), StringComparison.Ordinal);

    /// <summary>
    /// Strips the isolation key prefix from a scoped identifier, or returns it unchanged when the prefix is absent.
    /// </summary>
    /// <param name="scopedId">The scoped identifier.</param>
    /// <param name="key">The isolation key, or <see langword="null"/> when isolation is not configured.</param>
    /// <returns>The bare identifier.</returns>
    public static string UnscopeId(string scopedId, string? key)
    {
        if (key is null)
        {
            return scopedId;
        }

        string prefix = GetPrefix(key);

        return scopedId.StartsWith(prefix, StringComparison.Ordinal)
            ? scopedId.Substring(prefix.Length)
            : scopedId;
    }

    private static string GetPrefix(string key) => $"{EscapeIsolationKey(key)}::";

    /// <summary>
    /// Escapes special characters in the isolation key so that scoped identifiers remain unambiguous.
    /// </summary>
    /// <remarks>
    /// Backslashes are escaped first (<c>\</c> becomes <c>\\</c>), then colons (<c>:</c> becomes <c>\:</c>),
    /// matching <see cref="IsolationKeyScopedAgentSessionStore"/>.
    /// For example, the input key <c>tenant\region:alice</c> is escaped as
    /// <c>tenant\\region\:alice</c>.
    /// </remarks>
    private static string EscapeIsolationKey(string key) => key.Replace("\\", "\\\\").Replace(":", "\\:");
}
