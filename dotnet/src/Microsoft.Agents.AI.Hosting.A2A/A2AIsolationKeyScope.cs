// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Threading;

namespace Microsoft.Agents.AI.Hosting.A2A;

/// <summary>
/// Represents an isolation key resolution result, distinguishing an explicitly resolved <see langword="null"/>
/// key from an unresolved state where no boundary has evaluated the provider yet.
/// </summary>
internal readonly record struct ResolvedIsolationKey(bool IsResolved, string? Key);

/// <summary>
/// Exposes the effective <see cref="AgentIsolationKeyProvider"/> configured for an A2A server instance
/// so ASP.NET Core endpoints resolve keys using the same provider as that server's session or task store.
/// </summary>
internal interface IIsolationKeyProviderSource
{
    /// <summary>
    /// Gets the effective <see cref="AgentIsolationKeyProvider"/> for this server, or <see langword="null"/> if none is configured.
    /// </summary>
    AgentIsolationKeyProvider? IsolationKeyProvider { get; }
}

/// <summary>
/// Flows an already-resolved immutable isolation key across the external <c>A2A</c> SDK boundary.
/// </summary>
/// <remarks>
/// <para>
/// The external <c>A2A</c> contracts (<see cref="global::A2A.IA2ARequestHandler"/>,
/// <see cref="global::A2A.A2AServer"/>, <see cref="global::A2A.ITaskStore"/>, and
/// <see cref="global::A2A.IAgentHandler"/>) do not accept a caller or request context parameter,
/// and <see cref="global::A2A.A2AServer"/> dispatches execution onto background tasks that can
/// outlive the originating HTTP request.
/// </para>
/// <para>
/// ASP.NET Core A2A endpoints resolve the isolation key eagerly from <c>HttpContext</c> via
/// <see cref="AgentIsolationKeyProvider.GetIsolationKeyAsync(AgentIsolationContext, CancellationToken)"/>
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
