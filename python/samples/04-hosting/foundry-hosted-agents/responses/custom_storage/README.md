# Custom session storage (Responses protocol)

This sample implements custom **MAF agent-session persistence**, including user
and sandbox isolation and optimistic concurrency. Native approval state is part
of the same `AgentSession` snapshot. The outer Responses store remains
host-managed; there is no separate function-approval store. This is not a workflow example.

## Identity and storage keys

For hosted requests, `FoundryRequestScope.from_context(config, platform_context)`
requires the platform-configured sandbox ID and trusted user/call IDs. A request
whose `agent_session_id` differs from `FOUNDRY_AGENT_SESSION_ID` fails closed.
The provider resolves this scope **before** creating a backend client.

The Cosmos partition key is `/scope_key`: the same bounded, framed hash of
**trusted user + sandbox** used by the default hosted store. Each item ID hashes
the host's response/conversation lookup key inside that partition. Changing the
call ID does not change the namespace. Changing either the user or the sandbox
does. No raw platform IDs or tokens are written into document keys or logs.

The storage key is not `AgentSession.session_id`. A host may save one MAF
snapshot under a response ID and a conversation ID; each key has its own ETag.
The snapshot's inner `session_id` is preserved when loading. Keys are not built
from caller model options or an inner model-service session ID.

Cosmos items have a 2 MB service limit. Before a create or replacement, this
sample checks the complete compact, escaped-JSON snapshot against a conservative
**2,000,000-byte budget**, leaving room for service metadata. Oversized state
fails explicitly before a backend write; a service 413 also becomes an
actionable size error. Reduce the state or start a new conversation instead of
retrying an oversized snapshot. This per-item check is not an aggregate storage
quota; see [Retention and limits](#retention-and-limits).

**Existing unscoped data is not migrated.** The old `/user_id` container layout
and connection-string configuration are intentionally replaced. Use a new
container partitioned by `/scope_key` and start fresh conversations; do not fall
back to user-only documents or silently copy old snapshots.

## Conditional writes and deletes

Each request receives a new store view with its own per-key ETags; only the
Cosmos client/pool is shared. A loaded snapshot is replaced with
`MatchConditions.IfNotModified` and the **loaded ETag**. A missing or never-loaded
key is **create-only**, never an unconditional upsert. Successful writes refresh
that key's ETag without changing another key's token.

HTTP 409/412 conflicts raise an explicit error. Reload and reconsider the turn;
do not retry the stale write as an unconditional update. A delete also uses the
loaded ETag (loading first if necessary), so it cannot remove another request's
newer snapshot. An absent delete is idempotent. Missing ETags and mismatched
stored scope fail closed; other Cosmos failures propagate without a local
fallback.

Local runs use isolated in-memory snapshots with the same conditional behavior.
They are lost when the process exits and are **single-user development only**:
local headers/session selectors are not a trusted platform authentication
boundary. Explicit local sessions have separate namespaces.

## Cosmos prerequisites

Create the database/container separately and set:

```text
AZURE_COSMOS_ENDPOINT=https://<account>.documents.azure.com:443/
COSMOS_DATABASE_NAME=<database>
COSMOS_CONTAINER_NAME=<container-with-partition-key-/scope_key>
```

The container must have a **positive default time to live** (`defaultTtl`, in
seconds), for example 30 days:

```bash
az cosmosdb sql container create \
  --account-name <account> --resource-group <resource-group> \
  --database-name <database> --name <container> \
  --partition-key-path /scope_key --ttl 2592000
```

Before the first session read or write, the hosted provider reads the container
settings once. The Responses host loads session state before dispatching the
agent, so invalid container settings fail before model or tool execution. It
fails closed if the partition key is not `/scope_key`, or if `defaultTtl` is
missing, `null`, or `-1` (no default expiry). The sample does not change
container settings; the operator owns them.

The hosted provider uses `azure.identity.aio.ManagedIdentityCredential`, with
the platform-provided `FOUNDRY_AGENT_INSTANCE_CLIENT_ID` when present. Grant that
managed identity **Cosmos DB Built-in Data Contributor** at the narrowest
applicable container scope using Cosmos **data-plane RBAC**, not an account
management role. No Cosmos account key, connection string, password or raw
credential is deployed. The container is not provisioned by `main.py`.

The model also requires access to the configured Foundry project. Local model
calls use `AzureCliCredential` (`az login`); they do not require Cosmos.

## Retention and limits

This sample sets up **expiry only**. It is not a complete retention or quota
design. Know these limits before you use it as a starting point:

- **TTL counts from the last write.** Snapshot items do not set their own `ttl`,
  so every save restarts the container's default expiry. TTL is inactivity
  retention, not a maximum age.
- **Expiry is not deletion on time.** Cosmos DB hides expired items from reads at
  once, but deletes them in the background with spare request units. Storage
  can stay in use for a while. TTL is not a quota.
- **Turning on or shortening TTL applies to existing data.** Items older than the
  new value expire immediately. Items that already set their own `ttl` (for
  example `-1`) keep it; audit old data before you rely on the default.
- **Expired snapshots break continuations.** A `previous_response_id` whose
  snapshot expired can no longer continue. Each snapshot expires on its own,
  so a conversation head can expire while some response snapshots remain, or
  the reverse. An absent head is not a full reset of that user's data.
- **There are no quotas.** Nothing limits the number of snapshots or the total
  bytes per user or sandbox, and nothing rejects new conversations when a user
  is over a limit.

To make this robust for production, you would also need, among other things:

- Per-user and per-sandbox quotas with admission control before the agent runs.
- Atomic usage accounting (for example, a counter document updated in the same
  partition with a transactional batch).
- Transactional writes of the conversation head and its response snapshot, so
  that one cannot exist without the other.
- A clear client experience for expired history, and monitoring of storage,
  request units, and expired-item cleanup.

## Run

Set `FOUNDRY_PROJECT_ENDPOINT` and `FOUNDRY_MODEL`, then follow
the [parent local-host instructions](../../README.md#running-the-agent-host-locally).

```bash
curl -X POST http://localhost:8088/responses \
  -H "Content-Type: application/json" \
  -d '{"input":"Hi"}'
```

The host uses `history_source="host_managed"` and a request-owned agent/client
factory. It reconstructs history from the outer transcript rather than retaining
it on Python instances or enabling inner model storage. Outer `store=false`
does not access/write this custom session store.

For hosted use, configure the endpoint/database/container in `azure.yaml` and
follow the [parent deployment instructions](../../README.md#deploying-the-agent-to-foundry).
The provider closes the Cosmos client and its own credential at shutdown;
request clients are closed after their request, including failed tool entry and
cancellation.

Live Cosmos access and deployment need separately approved resources and
permissions.
