// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using A2A;

namespace Microsoft.Agents.AI.Hosting.A2A;

/// <summary>
/// Represents an isolation key resolution result, distinguishing an explicitly resolved <see langword="null"/>
/// key from an unresolved state where no boundary has evaluated the provider yet.
/// </summary>
internal readonly record struct ResolvedIsolationKey(bool IsResolved, string? Key);

/// <summary>
/// Describes the isolation policy of a registered A2A server so ASP.NET Core endpoints avoid invoking
/// an <see cref="IsolationKeyProvider"/> when isolation is disabled for that agent and respect any
/// explicit provider attached to a pre-wrapped task store.
/// </summary>
internal interface IA2AIsolationPolicy
{
    /// <summary>
    /// Gets a value indicating whether caller isolation is explicitly disabled for this server's agent.
    /// </summary>
    bool IsIsolationDisabled { get; }

    /// <summary>
    /// Gets an explicit provider attached to a pre-wrapped task store, or <see langword="null"/> to resolve
    /// the provider from the current request's service provider.
    /// </summary>
    IsolationKeyProvider? OverrideKeyProvider { get; }
}

/// <summary>
/// Flows an already-resolved immutable isolation key across the external <c>A2A</c> SDK boundary.
/// </summary>
/// <remarks>
/// <para>
/// The external <c>A2A</c> contracts (<see cref="IA2ARequestHandler"/>,
/// <see cref="A2AServer"/>, <see cref="ITaskStore"/>, and
/// <see cref="IAgentHandler"/>) do not accept a caller or request context parameter,
/// and <see cref="A2AServer"/> dispatches execution onto background tasks that can
/// outlive the originating HTTP request.
/// </para>
/// <para>
/// ASP.NET Core A2A endpoints resolve the isolation key eagerly from <c>HttpContext</c> via
/// <see cref="IsolationKeyProvider.GetIsolationKeyAsync(IsolationKeyContext, CancellationToken)"/>
/// and push only the immutable resolved key here. Neither <c>HttpContext</c> nor <c>ClaimsPrincipal</c>
/// is ever stored in ambient state, and detached tasks safely inherit the immutable key value.
/// </para>
/// </remarks>
internal static class A2AIsolationKeyScope
{
    private static readonly AsyncLocal<ResolvedIsolationKey> s_current = new();

    /// <summary>
    /// Gets the resolved isolation key for the current asynchronous flow, if one was pushed at an entry boundary.
    /// </summary>
    public static ResolvedIsolationKey Current => s_current.Value;

    /// <summary>
    /// Pushes an immutable resolved isolation key for the current asynchronous flow until the returned scope is disposed.
    /// </summary>
    /// <param name="isolationKey">
    /// The resolved isolation key, or <see langword="null"/> (or whitespace) when resolution produced no key.
    /// </param>
    public static IDisposable Push(string? isolationKey)
        => new Scope(new ResolvedIsolationKey(
            IsResolved: true,
            Key: string.IsNullOrWhiteSpace(isolationKey) ? null : isolationKey));

    /// <summary>
    /// Clears any ambient resolved isolation key for the current asynchronous flow until the returned scope is disposed,
    /// preventing an outer A2A scope from bleeding into an unisolated or isolation-disabled in-process endpoint call.
    /// </summary>
    public static IDisposable Clear() => new Scope(default);

    /// <summary>
    /// Ensures that a resolved scope carries a non-blank isolation key when strict enforcement is active.
    /// </summary>
    public static void EnsureRequiredKey(ResolvedIsolationKey resolved)
    {
        if (string.IsNullOrWhiteSpace(resolved.Key))
        {
            throw CreateMissingKeyException();
        }
    }

    internal static InvalidOperationException CreateMissingKeyException()
        => new("Agent isolation key is required but was not provided by the configured IsolationKeyProvider.");

    /// <summary>
    /// Resolves and captures the isolation key before invoking an A2A operation that may access storage or detach from the caller.
    /// </summary>
    public static async Task<TResponse> ExecuteWithCapturedKeyAsync<TResponse>(
        Func<CancellationToken, ValueTask<string?>> resolveKeyAsync,
        Func<Task<TResponse>> invokeAsync,
        bool requireKey,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await resolveKeyAsync(cancellationToken).ConfigureAwait(false);
        if (requireKey && string.IsNullOrWhiteSpace(isolationKey))
        {
            throw CreateMissingKeyException();
        }

        using (Push(isolationKey))
        {
            return await invokeAsync().ConfigureAwait(false);
        }
    }

    /// <summary>
    /// Resolves and captures the isolation key before enumerating a streaming operation that may detach from the caller,
    /// forwarding the combined method and enumerator cancellation token to the inner stream.
    /// </summary>
    public static async IAsyncEnumerable<StreamResponse> ExecuteStreamingWithCapturedKeyAsync(
        Func<CancellationToken, ValueTask<string?>> resolveKeyAsync,
        Func<CancellationToken, IAsyncEnumerable<StreamResponse>> invokeAsync,
        bool requireKey,
        [EnumeratorCancellation] CancellationToken cancellationToken)
    {
        string? isolationKey = await resolveKeyAsync(cancellationToken).ConfigureAwait(false);
        if (requireKey && string.IsNullOrWhiteSpace(isolationKey))
        {
            throw CreateMissingKeyException();
        }

        // The base server starts execution on its first iteration, which runs inside this scope.
        using (Push(isolationKey))
        {
            await foreach (StreamResponse response in invokeAsync(cancellationToken).WithCancellation(cancellationToken).ConfigureAwait(false))
            {
                yield return response;
            }
        }
    }

    private sealed class Scope : IDisposable
    {
        private readonly ResolvedIsolationKey _previous;
        private bool _disposed;

        public Scope(ResolvedIsolationKey value)
        {
            this._previous = s_current.Value;
            s_current.Value = value;
        }

        public void Dispose()
        {
            if (!this._disposed)
            {
                s_current.Value = this._previous;
                this._disposed = true;
            }
        }
    }
}
