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

Supplied HTTP clients remain caller-owned even when `client=` is also provided.
Applications that previously relied on the agent closing a supplied HTTP client
in that combination must now close it explicitly.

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

### Hosting workflow agents

`A2AExecutor` gives each A2A context its own `AgentSession`, but a `WorkflowAgent` does not pass that session to the `AgentExecutor` instances inside its workflow. Each `AgentExecutor` keeps its own session, conversation history, and pending approvals between runs. To keep that state from crossing contexts, `A2AExecutor` binds a hosted `WorkflowAgent`'s `AgentExecutor` instances (including those in nested workflows) and their sessions to the first A2A context they serve. A request from another context fails before the workflow runs and returns a generic failure message.

To serve several A2A contexts with a workflow, create the workflow, its `AgentExecutor` instances, the `WorkflowAgent`, and the `A2AExecutor` for each context. Alternatively, host a plain agent, but note that `A2AExecutor` creates a fresh session for every request: a stock agent's in-memory conversation history is not retained between turns. Configure persistent history separately if multi-turn continuation is required.

`A2AExecutor` rejects configured tools created by `WorkflowAgent.as_tool()`, including tools on nested agents and tools supplied through `run_kwargs`. A fresh tool session does not isolate the workflow's internal executors. Host the workflow directly or build a fresh workflow and executors inside the tool function for each invocation. The check cannot inspect custom tool code or tools injected later by a context provider or middleware; hosts must ensure those tools do not reuse workflow state across contexts.
