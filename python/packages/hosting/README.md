# agent-framework-hosting

Shared execution-state helpers for app-owned Agent Framework hosting.

This package keeps Agent Framework state separate from web-framework concerns:

- `AgentState` — pairs an agent target with a core `SessionStore`
  (`session_id -> AgentSession`).
- `WorkflowState` — resolves a workflow target, including direct `Workflow`
  instances, workflow factories, `WorkflowBuilder`, and orchestration builders.

The experimental `SessionStore` and `FileSessionStore` implementations live in
`agent-framework-core` and are imported from `agent_framework`. `SessionStore`
provides `get`/`set`/`delete` by an app-selected id. Each
successful `get` returns an independent copy, so a run works from a snapshot
instead of mutating an older continuation point in place. The store does not
know how to create a new value for an id it hasn't seen before — use
`AgentState.get_or_create_session(...)` for that, since only the state object
has both the store and the resolved target. Workflow
checkpointing should use the existing `CheckpointStorage` abstraction directly;
if an app needs per-session resume, keep a small app-owned cursor such as
`session_id -> checkpoint_id`.

`SessionStore` accepts opaque non-empty IDs so custom database and Redis
implementations can use their native key contracts. `FileSessionStore` limits
its direct keys to 128 ASCII letters, digits, `-`, and `_`. `AgentState` passes
the app-selected ID to the configured store unchanged; each store implementation
owns any validation or normalization required by its backend. This does not
replace parameterized queries or backend-specific validation in custom stores.

`FileSessionStore` uses msgspec JSON. Register custom objects placed in
`AgentSession.state` explicitly before sessions are saved or restored:

```python
from agent_framework import register_state_type


class MyState:
    ...


# Register at module import time, before any provider instance is created.
register_state_type(MyState, type_id="my_state")
```

Classes with `to_dict()` / `from_dict()` methods and explicitly registered
Pydantic models receive default codecs. Other classes can provide `encoder=`
and `decoder=` callbacks. Keep registration at module level so importing the
module prepares cold-start session restoration before its context provider is
instantiated. Unregistered Pydantic models still use legacy same-process
auto-registration for now, but emit `DeprecationWarning`; cold-start
deserialization is not guaranteed on that path.

JSON is the default file format. Use MessagePack for a compact binary file:

```python
store = FileSessionStore("storage/sessions", serialization_format="msgpack")
```

Use FastAPI, Starlette, Azure Functions, Django, or another framework for route
registration, auth, middleware, response construction, and background work.

> The core `SessionStore` is an in-memory `dict` with no eviction — every
> id ever stored stays resolvable for the life of the process. That is
> intentional: protocols such as OpenAI Responses'
> `previous_response_id` are designed to let a caller continue from *any*
> earlier point in a conversation, not just the latest turn, so every id
> handed out needs to stay independently resolvable. If you back the store
> with real storage (Redis, a database, ...), you are responsible for that
> store's own TTL/eviction policy; this in-memory reference implementation
> does not model that concern.

## Quickstart

```python
from agent_framework import FileSessionStore
from agent_framework.openai import OpenAIChatClient
from agent_framework_hosting import AgentState

agent = OpenAIChatClient().as_agent(name="Assistant")
state = AgentState(agent, session_store=FileSessionStore("storage/sessions"))
session = await state.get_or_create_session("conversation-1")
result = await (await state.get_target()).run("Hello", session=session)
await state.set_session("conversation-1", session)
```

`get_or_create_session(...)` returns a working copy. Save the updated session after
each successful run so the next request with the same id retains its state.

If a protocol mints a new continuation id on every response, store the session
explicitly after `run(...)` returns. `run(...)` may update the session, so store
the post-run object:

```python
session = await state.get_or_create_session(previous_response_id)
result = await (await state.get_target()).run("Hello", session=session)
await state.set_session(response_id, session)
```

This response-keyed pattern supports simultaneous branches: callers may read
the same `previous_response_id`, receive independent working copies, and store
each result under a different new response id. A stable `conversation_id` is
different: explicitly write the completed session back under that same id to
advance its mutable head, and ensure only one caller advances it at a time.
`AgentState` does not provide that application-level locking or optimistic
concurrency control.

### Session owners

`AgentState` treats a session id as an opaque key. It does not know who owns the
session. Anyone who has the id can continue the session, and
`get_or_create_session(...)` creates a session for any unknown id. That is fine
for ids your app mints and keeps private. It is not enough when the id comes
from the caller (an A2A `context_id`, an MCP tool argument) or can leak (logs,
shared links), and more than one user reaches the same state.

Bind the id to the authenticated principal with `scoped_session_key(...)`, and
use the scoped key for every read and write:

```python
from agent_framework_hosting import scoped_session_key

agent = await state.get_target()
if previous_response_id is None:
    session = agent.create_session()
else:
    session = await state.get_or_create_session(scoped_session_key(authenticated_user_id, previous_response_id))
result = await agent.run("Hello", session=session)
await state.set_session(scoped_session_key(authenticated_user_id, response_id), session)
```

The key is the SHA-256 hex digest of the framed `[owner, session_id]` pair, so
the same id under another owner resolves to a different session. Your app
derives the owner from its own authentication, never from request fields the
caller controls. Sessions stored under raw ids are not reachable through scoped
keys, so turning scoping on starts new sessions.

Use scoped keys on every route that reads or writes the same store. A route that
accepts raw ids could otherwise address a scoped session by its key. The key
does not hold the owner or session id in plain text, but it is not a secret:
predictable values can be recovered by guessing.

Targets can be direct instances, synchronous factories, asynchronous factories,
or awaitables:

```python
state = AgentState(create_agent)  # cached by default
state = AgentState(create_agent, cache_target=False)
```

`WorkflowState` mirrors this shape for workflow targets:

```python
from agent_framework import InMemoryCheckpointStorage
from agent_framework_hosting import WorkflowState

state = WorkflowState(create_workflow)
storage = InMemoryCheckpointStorage()
result = await (await state.get_target()).run("Hello", checkpoint_storage=storage)
latest = await storage.get_latest(workflow_name=(await state.get_target()).name)
```

A `Workflow` instance allows only one active run, and it keeps its state between
runs. An `AgentExecutor` keeps one `AgentSession` (history, pending approvals,
and standing approval rules) between runs. Hosts that need
simultaneous or independent runs should pass a factory that creates the
workflow and its executors on every call, and set `cache_target=False`:

```python
from agent_framework import Agent, AgentExecutor, Workflow, WorkflowBuilder
from agent_framework_hosting import WorkflowState


def create_workflow() -> Workflow:
    writer = AgentExecutor(Agent(client=client, name="writer"))
    return WorkflowBuilder(start_executor=writer).build()


state = WorkflowState(create_workflow, cache_target=False)
```

`WorkflowState` also accepts an unbuilt workflow builder directly:

```python
from agent_framework import WorkflowBuilder
from agent_framework_hosting import WorkflowState

builder = WorkflowBuilder(start_executor=executor)
state = WorkflowState(builder)  # calls builder.build() when the target is resolved
```

This is structural: orchestration builders from `agent_framework_orchestrations`
(`SequentialBuilder`, `ConcurrentBuilder`, `HandoffBuilder`, `GroupChatBuilder`,
and `MagenticBuilder`) also work because they expose the same zero-argument
`build() -> Workflow` method.

With `cache_target=False`, a builder returns a new `Workflow` for each call, but
the new workflow reuses the executors registered on the builder. An
`AgentExecutor` created before the builder therefore carries its session from
one request to the next. Use a builder for independent requests only when it
creates its executors in `build()`. The orchestration builders do this for the
agents you give them, but they share any executor instance you pass in.

### When caching a workflow is safe

`WorkflowState` caches the resolved workflow by default, so every call uses the
same workflow and executors. Caching is safe when:

- one trusted caller or conversation uses the state, such as local development
  or a single-user bot;
- no executor keeps state for a caller, such as a workflow of plain function
  executors; or
- you resume human-in-the-loop requests in memory with `run(responses=...)` and
  one caller owns the workflow.

Caching is not safe when different users or conversations call the same target
and the workflow has `AgentExecutor` instances or other executors that keep
state. Use a factory that creates the workflow and its executors, with
`cache_target=False`, for those callers.

`WorkflowState` emits one `UserWarning` when it shares `AgentExecutor`
instances between calls: when it caches a workflow that has them, or when
`cache_target=False` resolves a workflow that reuses them. The check includes
sub-workflows in a `WorkflowExecutor`, such as the approval step that
`with_request_info()` adds. It does not detect other stateful executors. If
your app meets one of the safe cases above, filter the warning:

```python
import warnings

warnings.filterwarnings("ignore", message="WorkflowState", category=UserWarning)
```

### Workflow agents

`AgentState` does not accept `WorkflowAgent` or `FunctionalWorkflowAgent`
targets (from `workflow.as_agent()`) and raises `TypeError`. One workflow agent
keeps workflow state and pending requests in memory between runs, so one
instance would serve every session. Host graph workflows with `WorkflowState`.

Cross-channel identity linking, multicast delivery, background runs,
continuation tokens, and durable delivery runners are follow-up enhancements,
not part of this v1 state surface.
