// Copyright (c) Microsoft. All rights reserved.

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Options for configuring <see cref="IsolationKeyScopedAgentSessionStore"/>.
/// </summary>
public sealed class IsolationKeyScopedAgentSessionStoreOptions
{
    /// <summary>
    /// Gets or sets a value indicating whether an exception should be thrown when the isolation key cannot be determined.
    /// </summary>
    /// <remarks>
    /// <para>
    /// If <see langword="true"/> (default), the store will throw an <see cref="System.InvalidOperationException"/>
    /// when <see cref="AgentIsolationKeyProvider.GetIsolationKeyAsync(AgentIsolationContext, System.Threading.CancellationToken)"/> returns <see langword="null"/>.
    /// </para>
    /// <para>
    /// If <see langword="false"/>, the original <see cref="AgentSessionStoreKey"/> is passed through without
    /// an <c>isolation</c> partition when the provider returns <see langword="null"/>. This mode is suitable
    /// for development scenarios or environments where not all requests have isolation keys.
    /// </para>
    /// </remarks>
    public bool Strict { get; set; } = true;
}
