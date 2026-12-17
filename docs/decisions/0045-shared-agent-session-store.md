---
status: proposed
contact: rogerbarreto
date: 2026-09-01
deciders: rogerbarreto
consulted: []
informed: []
---

# Shared AgentSessionStore abstraction

## Context and Problem Statement

.NET has two public `AgentSessionStore` abstract classes. `Microsoft.Agents.AI.Hosting` defines a store
whose lookup creates a session when no value exists. `Microsoft.Agents.AI.Foundry.Hosting` defines a store
whose lookup returns `null`, accepts an explicit user partition, and provides a separate convenience method
that creates a session when needed. The types cannot be used interchangeably, so storage integrations depend
on a specific hosting protocol package instead of the core agent abstractions.

## Decision Drivers

- One storage contract must work across all hosting packages.
- Storage implementations must depend only on `Microsoft.Agents.AI.Abstractions`.
- A lookup must distinguish a missing value from a stored value without creating state as a side effect.
- The contract must support any number of isolation dimensions without privileging user identity.
- Existing Foundry storage behavior and per-user isolation must remain unchanged.

## Considered Options

1. Promote the Foundry Hosting contract to `Microsoft.Agents.AI.Abstractions`.
2. Promote the conventional Hosting contract and adapt Foundry Hosting to it.
3. Add a third contract and keep adapters for both existing contracts.
4. Represent session identity as an immutable key with arbitrary named partitions.

## Decision Outcome

Chosen option: **Promote the Foundry Hosting contract to `Microsoft.Agents.AI.Abstractions`**.

`AgentSessionStore` moves to the `Microsoft.Agents.AI` namespace and keeps the Foundry Hosting behavior:

- The abstraction and every public implementation start as experimental under diagnostic `MAAI001`.
- `GetSessionAsync` returns `AgentSession?` and returns `null` when no session is stored.
- `GetOrCreateSessionAsync` performs the explicit lookup or creation operation.
- `SaveSessionAsync`, `DeleteSessionAsync`, and both lookup methods receive an `AgentSessionStoreKey`.
- `AgentSessionStoreKey.SessionId` identifies the logical session.
- `AgentSessionStoreKey.Partitions` holds zero or more named isolation dimensions. Every partition is
  part of identity and implementations cannot ignore unknown partitions.
- Keys without partitions expose `Partitions = null`, avoiding dictionary allocations. Omitted, null,
  and empty constructor inputs all represent the same unpartitioned identity.
- Partition order does not affect identity. Physical encoding remains the responsibility of each store.
- `GetService(Type, object?)` and `GetService<TService>(object?)` retain service discovery from conventional
  Hosting. Stores can expose themselves, underlying implementations, or additional capabilities.
- `DeleteSessionAsync` is abstract, like `GetSessionAsync` and `SaveSessionAsync`, so the store remains the
  single owner of the whole session lifecycle. It removes the stored session and treats a missing session as
  a no-op. Decorators forward it, applying the same key transformation used for lookup and save.

The duplicate types in `Microsoft.Agents.AI.Hosting` and `Microsoft.Agents.AI.Foundry.Hosting` are removed.
Both packages reference the shared type directly.

`DelegatingAgentSessionStore` lives in the `Microsoft.Agents.AI` package beside `ChatClientAgent`, providing
the common decorator base without requiring a hosting-protocol package. Its service queries check the
outer instance first, then forward to the inner store.

Stores do not discover the agent identity or the caller from hosting wrappers. The code that handles a
request builds the complete key, and stores only read it:

- The agent identity is a partition named by the `AgentSessionStoreKey.AgentIdPartitionName` constant
  (`agentId`). A2A, AG-UI, and OpenAI hosting set it to the hosted registration name, else `AIAgent.Name`, and
  reject agents without a name, because `AIAgent.Id` is not stable across restarts. Foundry hosting, which
  hosts one agent per container, uses `name:{AIAgent.Name}`, else `default`. Callers that share one store
  between agents outside hosting add it themselves. Stores may
  treat it specially; Azure Blob Storage and Foundry State Store map it to the agent component they already
  used, so existing data keeps its physical key.
- Conventional Hosting adds the value from `IsolationKeyProvider` under the `isolation` partition.
  `WithSessionStore(...)` (and the related `With...SessionStore` helpers) wraps the keyed
  `AgentSessionStore` registered in DI with an internal ambient isolation decorator so direct DI consumers
  (such as application-owned endpoints) honor `AgentSessionIsolationOptions` (`DisableIsolationKeyProvider`,
  `AllowMissingIsolationKey`) automatically.
  Hosting endpoints build keys with only the session id and `agentId`. At the start of each run, they read
  the caller's key once, unwrap any DI-level ambient isolation decorator, and wrap the underlying store in an
  internal store that pins that key as the `isolation` partition for the whole run. Background work uses the
  key read during the original request.
- Protocol-specific hosting can add named partitions such as `user`, `tenant`, or `chat` before loading the
  session. Foundry hosting sets `agentId` to its existing `name:{Name}` or `default` identity.

This removes the hosting-only `AIHostAgent` and `FoundryHostingAgent` wrappers and the public
`IsolationKeyScopedAgentSessionStore`, so a store behaves the same in hosted and non-hosted applications.

Azure Blob Storage, filesystem storage, and Foundry State Store each encode the session id and every
partition into their own collision-safe physical key. Version 1 Azure
Blob keys are not read because the package is still preview and the previous format cannot distinguish
all partition combinations safely.

Provider-specific metadata does not belong in `AgentSessionStoreKey`. For example, Foundry item tags can
be exposed by an overload or options type on `FoundryAgentSessionStore` without adding tags to Abstractions.

## Consequences

Positive:

- Storage implementations can be shared by Foundry Hosting, conventional Hosting, and future protocols.
- Missing session handling is explicit and consistent.
- Isolation dimensions are explicit, composable, and independent from any hosting protocol.
- `Microsoft.Agents.AI.Abstractions` owns the contract alongside `AIAgent` and `AgentSession`.

Negative:

- This is a source-breaking change for implementations of the preview Hosting contract.
- Callers must construct an `AgentSessionStoreKey`; unpartitioned sessions use only `SessionId`.
- Every store implementation must provide `DeleteSessionAsync`.

## More Information

- [ADR-0035](0035-hosted-per-user-session-storage-isolation.md) records the earlier Foundry-specific user partition.
- [ADR-0036](0036-dotnet-hosting-protocol-helpers.md) records the previous conventional Hosting contract.
