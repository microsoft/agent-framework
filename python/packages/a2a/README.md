# Get Started with Microsoft Agent Framework A2A

Please install this package via pip:

```bash
pip install agent-framework-a2a --pre
```

## A2A Agent Integration

The A2A agent integration enables communication with remote A2A-compliant agents using the standardized A2A protocol. This allows your Agent Framework applications to connect to agents running on different platforms, languages, or services.

### A2AAgent (Client)

The `A2AAgent` class is a client that wraps an A2A Client to connect the Agent Framework with external A2A-compliant agents.

```python
from agent_framework.a2a import A2AAgent

# Connect to a remote A2A agent
a2a_agent = A2AAgent(url="http://remote-agent/a2a")
response = await a2a_agent.run("Hello!")
```

**Breaking change:** HTTP clients created by `A2AAgent` no longer persist response cookies. This prevents
one run's cookies from being reused by another run through the same agent.
Connection pooling and cleanup of internally created clients are unchanged.

If the remote service requires cookies for authentication, sessions, or load-balancer affinity, explicitly supply an
`httpx.AsyncClient` using `http_client=`. Its cookie behavior is preserved.
Scope that client to the intended authenticated user or security context and
manage its lifetime; do not share a user-specific cookie jar across users.

**Breaking change:** When `A2AAgent` builds its own A2A client from `url=` or `agent_card=`, it rejects a supplied
HTTP client with `follow_redirects=True`. Supply a client with `follow_redirects=False` (the HTTPX default) and
keep redirects disabled while the agent uses it. A caller-built `client=` manages its own redirect policy.

Supplied HTTP clients remain caller-owned even when `client=` is also provided.
Applications that previously relied on the agent closing a supplied HTTP client
in that combination must now close it explicitly.

#### Agent card URL validation

An `AgentCard` fetched from a remote peer is untrusted: its interface URLs decide where `A2AAgent` sends prompts and
any credentials from `auth_interceptor` or `http_client`. When `A2AAgent` creates its client from `agent_card=`, it
validates those URLs first:

```python
card = await A2ACardResolver(httpx_client=http_client, base_url="https://agent.example.com").get_agent_card()

async with A2AAgent(agent_card=card, allowed_hosts=["agent.example.com"]) as agent:
    response = await agent.run("Hello!")
```

- `allowed_hosts` lists the hosts the card's interface URLs may point to. Each entry is a DNS name or IP literal with
  an optional port; an entry without a port allows any port on that host. `None` allows any host, and an empty list
  allows none.
- Only absolute `https` interface URLs are used. Set `allow_insecure_http=True` to also accept `http`, for example for
  local development.
- Interface URLs containing user information, such as `user:password@host`, are rejected so credentials in a remote
  card cannot override caller authentication.
- Interfaces that fail these checks are skipped, including in the transport-negotiation fallback. If none remain,
  `ValueError` is raised. The filtered card used for endpoint selection omits signatures; interceptors receive the
  original card, with its signatures intact, including during transport fallback. The caller's card is not modified.

A URL passed with `url=` and a caller-built `client=` are trusted and not checked; `allowed_hosts` and
`allow_insecure_http` are rejected in those cases.

**Breaking change:** `allowed_hosts` is required when `A2AAgent` creates its client from `agent_card=`, and cards that
list only `http` interface URLs are rejected unless `allow_insecure_http=True` is set.

### A2AExecutor (Hosting)

The `A2AExecutor` class bridges local AI agents built with the `agent_framework` library to the A2A protocol, allowing them to be hosted and accessed by other A2A-compliant clients.

For this hosting example, install the A2A SDK HTTP server extra:

```bash
pip install "a2a-sdk[http-server]>=1.0.0,<2"
```

```python
from agent_framework.a2a import A2AExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from starlette.applications import Starlette

# Create an A2A executor for your agent
executor = A2AExecutor(agent=my_agent)

# Set up the request handler and server application
request_handler = DefaultRequestHandler(
    agent_executor=executor,
    task_store=InMemoryTaskStore(),
    agent_card=my_agent_card,
)

app = Starlette(
    routes=[
        *create_agent_card_routes(my_agent_card),
        *create_jsonrpc_routes(request_handler, "/"),
    ]
)
```

`A2AExecutor` creates a fresh `AgentSession` for each request by default. To retain complete session snapshots across
requests, explicitly pass a core `SessionStore` and a `session_id_resolver`:

```python
from agent_framework import SessionStore
from agent_framework.a2a import A2AExecutor

executor = A2AExecutor(
    agent=my_agent,
    session_store=SessionStore(),
    session_id_resolver=resolve_trusted_caller_session_id,
)
```

The resolver receives the A2A server's `ServerCallContext` and the client-provided conversation ID. Derive its opaque
result from a stable, trusted caller identity and that context ID; never use the raw context ID alone to address
persisted state. For unauthenticated callers, either keep persistence disabled or deliberately provide an isolated
anonymous scope. Executors sharing the same `SessionStore` object serialize turns with the same resolved ID within
one process and event loop. Separate store objects (even if backed by the same data store), or sharing across processes
or event loops, require external turn coordination. The selected store owns persistence durability, retention and
expiry. An absent or expired snapshot starts a fresh session. Successful runs save the full session snapshot before the
A2A task is marked complete. A failure or cancellation before saving leaves the previous snapshot unchanged.
Once a save starts, the executor holds the session lock until the write settles, even if cancellation arrives.
The SDK can report the task as cancelled before the write settles. The next turn for that session still waits for
the lock and may see the completed turn in the saved snapshot. Configure I/O timeouts in the store or its backend
where supported, since the lock stays held until the write settles.

### Basic Usage Example

See the [A2A agent examples](../../samples/04-hosting/a2a/) which demonstrate:

- Connecting to remote A2A agents
- Hosting local agents via A2A protocol
- Sending messages and receiving responses
- Handling different content types (text, files, data)
- Streaming responses and real-time interaction

## Security considerations

The hosting example above focuses on protocol wiring and does not add authentication or authorization by itself. Production A2A hosts should protect their HTTP or JSON-RPC entry points with the deployment's normal auth layer and verify that each caller is allowed to access the requested agent, task, or session.

Task, thread, context, and session identifiers used by an A2A host are routing handles, not bearer credentials. Do not rely on client-supplied identifiers alone to select or mutate persisted state; bind them to authenticated user, tenant, or workspace context first.
