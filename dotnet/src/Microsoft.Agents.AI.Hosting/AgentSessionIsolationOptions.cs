// Copyright (c) Microsoft. All rights reserved.

using System;
using Microsoft.Extensions.DependencyInjection;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Options that control how a hosted agent's persisted sessions are isolated by caller, using the key from
/// an <see cref="IsolationKeyProvider"/>.
/// </summary>
/// <remarks>
/// <para>
/// By default, the session store registered for the agent adds the caller's isolation key to every session key,
/// so one caller can never load another caller's session, and rejects operations for which no isolation key is
/// available. This applies both when resolving <see cref="AgentSessionStore"/> directly from dependency injection
/// and when running through hosting endpoints. The agent's own partition
/// (<see cref="AgentSessionStoreKey.AgentIdPartitionName"/>) is not affected by these options.
/// </para>
/// <para>
/// To supply isolation keys, register an <see cref="IsolationKeyProvider"/> in the service collection:
/// for example, call <c>services.AddHttpContextAccessor()</c> and <c>services.UseClaimsBasedAgentIsolation(...)</c>
/// from <c>Microsoft.Agents.AI.Hosting.AspNetCore</c> to use a unique claim of the authenticated caller, or register
/// your own subclass of <see cref="IsolationKeyProvider"/>.
/// </para>
/// <para>
/// Configure these options per session store with the <c>configureIsolation</c> callback of
/// <see cref="AgentHostBuilderExtensions.WithSessionStore(IAgentHostBuilder, Func{IServiceProvider, string, AgentSessionStore}, Action{AgentSessionIsolationOptions}, ServiceLifetime)"/>
/// or the related <c>With...SessionStore</c> methods. They apply only to the agent sessions of that store. They do not
/// apply to Foundry hosting, or to the response, conversation, and task storage of the hosting protocols.
/// </para>
/// </remarks>
public sealed class AgentSessionIsolationOptions
{
    /// <summary>
    /// Gets or sets a value indicating whether the caller's isolation key from the
    /// <see cref="IsolationKeyProvider"/> is left out of the agent's session keys.
    /// </summary>
    /// <remarks>
    /// <para>
    /// Defaults to <see langword="false"/>, so the caller's isolation key is added to every session key.
    /// </para>
    /// <para>
    /// If <see langword="true"/>, the <see cref="IsolationKeyProvider"/> is not used for this agent's sessions,
    /// even when one is registered, and all callers share the agent's sessions. Sessions are still kept separate per
    /// agent. <see cref="AllowMissingIsolationKey"/> is ignored. Use this only for single-user
    /// applications, or when callers are meant to share sessions.
    /// </para>
    /// </remarks>
    public bool DisableIsolationKeyProvider { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether requests without an isolation key are allowed instead of rejected.
    /// </summary>
    /// <remarks>
    /// <para>
    /// This setting applies only when a request has no isolation key, which happens when:
    /// </para>
    /// <list type="bullet">
    /// <item><description>no <see cref="IsolationKeyProvider"/> is registered; or</description></item>
    /// <item><description>the registered provider returns <see langword="null"/> or a blank key, for example for an
    /// anonymous caller or a caller without the configured claim.</description></item>
    /// </list>
    /// <para>
    /// If <see langword="false"/> (default), creating a session key for such a request throws an
    /// <see cref="InvalidOperationException"/>. To fix this, register a provider (see
    /// <see cref="AgentSessionIsolationOptions"/>) and make sure every caller is authenticated.
    /// </para>
    /// <para>
    /// If <see langword="true"/>, such requests use session keys without an isolation partition, so all callers
    /// without a key share the agent's sessions. Requests that do have a key are still isolated. This mode is suitable
    /// for local development, or for a single-user host before a provider is added. Do not use it to hide missing
    /// caller identity in a multi-user application. Ignored when <see cref="DisableIsolationKeyProvider"/> is
    /// <see langword="true"/>.
    /// </para>
    /// </remarks>
    public bool AllowMissingIsolationKey { get; set; }
}
