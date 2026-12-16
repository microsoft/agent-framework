// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.AgentServer.Core.Storage;
using Azure.Core;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Foundry.Hosting;

/// <summary>
/// Provides an <see cref="AgentSessionStore"/> that persists the agent-framework's serialized
/// <see cref="AgentSession"/> state through <see cref="FoundryStateStore"/>.
/// </summary>
/// <remarks>
/// <para>
/// The AgentServer SDK selects the backend. In Foundry hosting it writes to the platform's durable
/// state store, so a session survives container replacement and is visible to every instance of the
/// agent. Outside Foundry hosting it uses the SDK's local state-store fallback under
/// <c>~/.agentserver/state_stores</c>.
/// </para>
/// <para>
/// Layout. All sessions live in one state store, named <see cref="DefaultStoreName"/> unless
/// overridden, and each agent and <see cref="AgentSessionStoreKey"/> pair is one item in it. The item
/// key is a hash of an unambiguous encoding of the hosted registration identity and session key.
/// Hashing is required because the platform limits an item key to 128
/// characters. The readable encoding is stored alongside the session so an item can still be traced
/// back to its partition.
/// </para>
/// <para>
/// Sessions an earlier release saved under a legacy agent identity are still read, see
/// <see cref="FoundrySessionIdentity.GetLegacy(string)"/>. Such a session is read only when
/// nothing is saved under the current identity, is saved back under the current identity, and is deleted
/// together with it.
/// </para>
/// <para>
/// Logical isolation is expressed through <see cref="AgentSessionStoreKey.Partitions"/> rather than
/// through the state store's own <c>userIsolation</c> option. That option is fixed when the store is
/// created, while session partitions may vary per request.
/// </para>
/// <para>
/// The bound state store is resolved once, on first use, and reused for the lifetime of this
/// instance. Resolving it costs one round trip (plus one more the very first time, to create the
/// store), so it deliberately does not happen per request.
/// </para>
/// <para>
/// Every key must carry the <see cref="AgentSessionStoreKey.AgentIdPartitionName"/> partition, which selects the
/// agent component of the item key. The Foundry response handler adds it to every key, including for unnamed agents.
/// </para>
/// </remarks>
internal sealed partial class FoundryAgentSessionStore : AgentSessionStore
{
    /// <summary>
    /// The default state-store name used to hold every agent session persisted by this store.
    /// </summary>
    public const string DefaultStoreName = "agent-framework/sessions";

    /// <summary>The item-body field holding the serialized session JSON.</summary>
    private const string SessionField = "session";

    /// <summary>The item-body field holding the readable logical key, for traceability.</summary>
    private const string KeyField = "key";

    private readonly FoundryStateStoreBinding _binding;
    private readonly ILogger _logger;

    /// <summary>
    /// Initializes a new instance of the <see cref="FoundryAgentSessionStore"/> class.
    /// </summary>
    /// <param name="endpoint">
    /// The Foundry project endpoint. Used only in Foundry hosting. When <see langword="null"/>,
    /// it is read from the <c>FOUNDRY_PROJECT_ENDPOINT</c> environment variable. Outside Foundry
    /// hosting, the AgentServer SDK ignores it and uses its local state-store fallback.
    /// </param>
    /// <param name="credential">
    /// The credential used to authenticate to the Foundry storage API. May be <see langword="null"/>
    /// outside Foundry hosting, where the AgentServer SDK uses its local state-store fallback.
    /// </param>
    /// <param name="storeName">The state-store name to hold the sessions. Defaults to <see cref="DefaultStoreName"/>.</param>
    /// <param name="itemTtlSeconds">
    /// How long a session survives without being written, in seconds. Defaults to the platform
    /// default of 30 days; <c>-1</c> means never expire. A write renews the window, a read does
    /// not. The value only takes effect when this store is created for the first time, because the
    /// platform fixes it at creation.
    /// </param>
    /// <param name="loggerFactory">Creates the logger this store reports through.</param>
    public FoundryAgentSessionStore(
        Uri? endpoint = null,
        TokenCredential? credential = null,
        string storeName = DefaultStoreName,
        int itemTtlSeconds = FoundryStateStore.DefaultItemTtlSeconds,
        ILoggerFactory? loggerFactory = null)
    {
        _ = Throw.IfNullOrWhitespace(storeName);

        this.StoreName = storeName;
        this._logger = (loggerFactory ?? NullLoggerFactory.Instance).CreateLogger<FoundryAgentSessionStore>();
        this._binding = new(cancellationToken => FoundryStateStore.GetOrCreateAsync(
            storeName,
            credential,
            endpoint,
            description: "Agent Framework hosted agent sessions.",
            itemTtlSeconds: itemTtlSeconds,
            cancellationToken: cancellationToken));
    }

    /// <summary>
    /// Initializes a new instance of the <see cref="FoundryAgentSessionStore"/> class over a
    /// caller-supplied state store. Used by tests to substitute the platform client.
    /// </summary>
    /// <param name="storeFactory">Resolves the bound state store on first use.</param>
    /// <param name="storeName">The state-store name, for diagnostics.</param>
    /// <param name="loggerFactory">Creates the logger this store reports through.</param>
    internal FoundryAgentSessionStore(
        Func<CancellationToken, Task<FoundryStateStore>> storeFactory,
        string storeName = DefaultStoreName,
        ILoggerFactory? loggerFactory = null)
    {
        _ = Throw.IfNull(storeFactory);

        this._binding = new(storeFactory);
        this.StoreName = storeName;
        this._logger = (loggerFactory ?? NullLoggerFactory.Instance).CreateLogger<FoundryAgentSessionStore>();
    }

    /// <summary>Gets the state-store name that holds the sessions.</summary>
    public string StoreName { get; }

    /// <inheritdoc/>
    public override async ValueTask SaveSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        AgentSession session,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);
        _ = Throw.IfNull(session);

        string logicalKey = FoundryAgentSessionKeyEncoder.BuildLogicalKey(key);
        JsonElement serialized = await agent.SerializeSessionAsync(session, cancellationToken: cancellationToken).ConfigureAwait(false);
        BinaryData sessionData = ToBinaryData(serialized);

        FoundryStateStore store = await this.GetStoreAsync(cancellationToken).ConfigureAwait(false);

        await store.SetItemAsync(
            FoundryAgentSessionKeyEncoder.BuildStorageKey(logicalKey),
            new Dictionary<string, BinaryData>
            {
                [SessionField] = sessionData,
                [KeyField] = ToJsonString(logicalKey),
            },
            cancellationToken: cancellationToken).ConfigureAwait(false);
    }

    /// <inheritdoc/>
    public override async ValueTask<AgentSession?> GetSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);

        AgentSessionStoreKey? legacyKey = GetLegacyKey(key);
        FoundryStateStore store = await this.GetStoreAsync(cancellationToken).ConfigureAwait(false);

        // GetItemAsync already answers null for an item that is not there, which is exactly the
        // "nothing stored" result this method contracts to return.
        StateStoreItem? item = await GetItemAsync(store, key, cancellationToken).ConfigureAwait(false);
        if (item is null && legacyKey is not null)
        {
            // A session saved by a release through 1.28.0 may sit under the legacy identity. It is read only
            // when nothing is saved under the current identity, and the next save stores it under the current
            // identity, so this read-through stops being reached for that session after one turn.
            item = await GetItemAsync(store, legacyKey, cancellationToken).ConfigureAwait(false);
            if (item is not null)
            {
                LogSessionReadFromLegacyIdentity(this._logger, key.SessionId, this.StoreName);
            }
        }

        if (!FoundryStateStoreJson.TryGetField(item, SessionField, out BinaryData? sessionData))
        {
            return null;
        }

        ReadOnlyMemory<byte> bytes = sessionData.ToMemory();
        // Parse and clone so the document buffer can be released.
        using JsonDocument document = JsonDocument.Parse(bytes);
        JsonElement element = document.RootElement.Clone();
        return await agent.DeserializeSessionAsync(element, cancellationToken: cancellationToken).ConfigureAwait(false);
    }

    /// <inheritdoc/>
    public override async ValueTask DeleteSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);

        AgentSessionStoreKey? legacyKey = GetLegacyKey(key);
        FoundryStateStore store = await this.GetStoreAsync(cancellationToken).ConfigureAwait(false);

        if (legacyKey is not null)
        {
            // Delete the fallback first. If cancellation interrupts the second delete, the authoritative
            // current copy remains readable instead of the older fallback bringing the session back.
            try
            {
                await DeleteItemAsync(store, legacyKey, cancellationToken).ConfigureAwait(false);
            }
            catch (FoundryStorageNotFoundException)
            {
                // Most sessions never had a legacy copy, so its absence is the expected case and is not logged.
            }
        }

        try
        {
            await DeleteItemAsync(store, key, cancellationToken).ConfigureAwait(false);
        }
        catch (FoundryStorageNotFoundException ex)
        {
            // Nothing stored for this key, so deletion remains idempotent.
            LogSessionNotFound(this._logger, key.SessionId, this.StoreName, ex);
        }
    }

    /// <summary>
    /// Gets the same key with the agent identity that releases through 1.28.0 may have used instead, or
    /// <see langword="null"/> when there is none. Every other part of the key, including the user partition, is kept.
    /// </summary>
    private static AgentSessionStoreKey? GetLegacyKey(AgentSessionStoreKey key)
        => FoundrySessionIdentity.GetLegacy(FoundryAgentSessionKeyEncoder.GetAgentIdentity(key)) is { } legacyIdentity
            ? key.WithPartition(AgentSessionStoreKey.AgentIdPartitionName, legacyIdentity)
            : null;

    private static Task<StateStoreItem?> GetItemAsync(
        FoundryStateStore store,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken)
        => store.GetItemAsync(
            FoundryAgentSessionKeyEncoder.BuildStorageKey(FoundryAgentSessionKeyEncoder.BuildLogicalKey(key)),
            cancellationToken);

    private static Task<DeletedStateStoreItem> DeleteItemAsync(
        FoundryStateStore store,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken)
        => store.DeleteItemAsync(
            FoundryAgentSessionKeyEncoder.BuildStorageKey(FoundryAgentSessionKeyEncoder.BuildLogicalKey(key)),
            cancellationToken: cancellationToken);

    /// <summary>
    /// Resolves the bound state store, creating it on the platform the first time. See
    /// <see cref="FoundryStateStoreBinding"/> for the caching and failure behaviour.
    /// </summary>
    private ValueTask<FoundryStateStore> GetStoreAsync(CancellationToken cancellationToken)
        => this._binding.GetAsync(cancellationToken);

    private static BinaryData ToBinaryData(JsonElement element) => FoundryStateStoreJson.ToBinaryData(element);

    private static BinaryData ToJsonString(string value) => FoundryStateStoreJson.ToJsonString(value);

    [LoggerMessage(LogLevel.Debug, "Session '{SessionId}' was not found in the Foundry state store '{StoreName}'. Nothing to delete.", EventId = 0)]
    private static partial void LogSessionNotFound(
        ILogger logger,
        string sessionId,
        string storeName,
        Exception exception);

    [LoggerMessage(LogLevel.Debug, "Session '{SessionId}' was read from the location an earlier release saved it under in the Foundry state store '{StoreName}'. Its next save uses the current location.", EventId = 0)]
    private static partial void LogSessionReadFromLegacyIdentity(
        ILogger logger,
        string sessionId,
        string storeName);
}
