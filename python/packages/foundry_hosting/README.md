# Foundry Hosting

This package is the shared, protocol-neutral core for hosting Agent Framework agents and workflows on the Foundry
Agent Server, which can be hosted on Foundry infrastructure. It provides state stores, request scopes, Foundry OAuth
consent handling and the shared host machinery. Each protocol ships in its own package:

| Package | Hosts | Status |
| --- | --- | --- |
| [`agent-framework-foundry-hosting-responses`](../foundry_hosting_responses/README.md) | `ResponsesHostServer`, `ResponsesWorkflowHostServer` | Release candidate |
| [`agent-framework-foundry-hosting-invocations`](../foundry_hosting_invocations/README.md) | `InvocationsHostServer`, `InvocationsWorkflowHostServer` | Release candidate |
| [`agent-framework-foundry-hosting-a2a`](../foundry_hosting_a2a/README.md) | `A2AHostServer`, `A2AWorkflowHostServer` | Experimental (alpha) |

Install the protocol package you serve; it installs this package. Import every host and shared type from
`agent_framework.foundry`. `FoundryToolbox` lives in `agent-framework-foundry`.

This README documents the shared concepts and the Responses and Invocations hosts. See the
[A2A package README](../foundry_hosting_a2a/README.md) for A2A.

In this README, **AgentServer SDK** refers to `azure-ai-agentserver-core`,
`azure-ai-agentserver-responses`, and `azure-ai-agentserver-invocations`.
**OpenAI Python SDK** refers to the `openai` package.

## Choose the host

Use `ResponsesHostServer` or `InvocationsHostServer` for agents. Use
`ResponsesWorkflowHostServer` or `InvocationsWorkflowHostServer` for native workflows.
Each host lives in its protocol package, with matching lazy exports under `agent_framework.foundry`.

### Breaking changes

- Install `agent-framework-foundry-hosting-responses` or `agent-framework-foundry-hosting-invocations` for the
  hosts; `agent-framework-foundry-hosting` alone no longer contains them. Imports from `agent_framework.foundry`
  are unchanged. `FoundryToolbox` moved to `agent-framework-foundry`.
- Move native workflows from `ResponsesHostServer` or `InvocationsHostServer` to the corresponding workflow host.
  Agent hosts still take `agent=`.
- Rename `parse_response` and `parse_request` to `parse_input`, `HostedResponseRequest` to `ResponsesRequest`,
  and `InvocationRun` to `ParsedHostedAgentRequest`. These aliases are not retained.
- Use `ParsedHostedAgentRequest.options` for agent run options and `WorkflowTurn.client_kwargs` for workflow options.
  The former `prepare_options` hook is removed. `ParsedHostedAgentRequest` uses `ChatOptions` by default and supports
  provider-specific `ChatOptions` extensions for typed option keys.
- In Responses parsers, replace `request.request` with `request.raw_request` or `request.options`. The input and
  workflow response helpers are now synchronous.
- The default Responses parser accepts only user messages and approval replies. It now also restricts attachment URIs
  to `https`, `data` and invocator-scoped `file` references. Use `parse_input` to accept other input or to change the
  URI policy; see [Responses input policy](#responses-input-policy).
- OAuth consent links default to known Foundry origins. `FoundryToolbox` rejects non-Foundry endpoints unless
  `allow_non_foundry_endpoint=True` is set.
- Native workflow hosts no longer pass `session_id`, `user_id`, and `call_id` as tool runtime kwargs. Read trusted
  identity from `azure.ai.agentserver.core.get_request_context()` instead.
- Rename history and background source values as shown below. The defaults and meanings are described in
  [Responses agent history and storage](#responses-agent-history-and-storage).

| Setting | Previous value | New value |
| --- | --- | --- |
| `history_source` | `"agent_server"` | `"host_managed"` |
| `history_source` | `"agent"` | `"agent_managed"` |
| `history_source` | `"service"` | `"inference_service"` |
| `background_source` | `"agent_server"` | `"host_managed"` |
| `background_source` | `"provider"` | `"inference_service"` |
| Responses host option | `resilient_background` | `background_recovery` |

- Replace the removed constructor `store=` backend alias with `response_store=`. The request's wire-level `store`
  flag keeps its meaning.
- Rename the Responses host option `resilient_background=` to `background_recovery=`. The AgentServer SDK option
  remains named `resilient_background`; the hosting API maps the new name to it.
- Workflow hosts require a request-aware factory and explicit parser. They do not accept `WorkflowAgent` or convert
  agent state. See [Native Responses workflows](#native-responses-workflows) and
  [Native Invocations workflows](#native-invocations-workflows).
- Every Invocations failure carries one error object, `{"error": {"message", "code", "status"}}`; a non-streaming
  failure was `{"error": "text"}`. Several status codes and Responses error codes changed with it. Only
  `InvalidHostedRequest` from a parser reaches the caller as its mistake. See [Request failures](#request-failures).
- A second request for a busy Invocations session or a busy named Responses conversation is rejected with
  HTTP 400 `conversation_locked`; an Invocations request waited before. See [One turn at a time](#one-turn-at-a-time).
- `InvocationsHostServer` keeps its sessions in the `agent_sessions` store with an `invocations/` key prefix; the
  default store was `invocation_sessions`. It reports an agent's pause as `request_info` frames. See
  [Agent Sessions](#agent-sessions) and
  [Pauses](#pauses-approvals-oauth-consent-and-tools-that-the-caller-runs).
- Workflow hosts keep the workflow state of earlier turns unless `reclaim_superseded_state=True`; the Invocations
  host deleted it before. A turn whose output passes `max_stored_output_bytes` no longer fails. See
  [Workflow checkpoints](#workflow-checkpoints).
- A custom `SessionStore` reports a lost conditional write with `AgentSessionConflictError`.

The protocol sections below document request fields, parser behavior, storage, and migration details.

## Explicit host configuration

Responses hosts construct the upstream
[`ResponsesServerOptions`](https://pypi.org/project/azure-ai-agentserver-responses/) internally.
Use first-class host parameters rather than importing an AgentServer SDK options bag:

| Parameter | Available on | Meaning and AgentServer SDK consumer |
| --- | --- | --- |
| `log_level=None` | All four hosts | A literal `"DEBUG"`, `"INFO"`, `"WARNING"`, `"ERROR"`, or `"CRITICAL"`, forwarded unchanged to the AgentServer SDK constructor. `None` preserves the AgentServer SDK default. |
| `max_history_items: int \| None = None` | Responses agent host, with `history_source="host_managed"` | A positive cap on prior outer history items, passed to the AgentServer SDK history loader as `default_fetch_history_count`. `None` supplies no override and inherits the installed supported AgentServer SDK's default. |
| `sse_keep_alive_interval_seconds: int \| None = None` | All four hosts with framed SSE | A positive streaming heartbeat interval in seconds. Responses forwards it to AgentServer SDK streaming routes; Invocations sets the host's AgentServer SDK heartbeat configuration. `None` inherits `SSE_KEEPALIVE_INTERVAL` or the installed AgentServer SDK default. |
| `shutdown_grace_period_seconds: int = 10` | Both Responses hosts | A positive shutdown wait in seconds. The AgentServer SDK also uses it when DELETE waits for response persistence. It is not a request or inference timeout. |
| `shutdown_grace_period_seconds: int \| None = None` | Both Invocations hosts | A positive shutdown wait in seconds, passed to the AgentServer SDK constructor as `graceful_shutdown_timeout`. It limits the shutdown handlers and the server's drain of open connections. `None` supplies no override and keeps `AGENTSERVER_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS` or the installed AgentServer SDK default (30 seconds with `azure-ai-agentserver-core` 2.3.0). It is not a request or inference timeout. |
| `on_shutdown=None` | All four hosts | A sync or async callable run during graceful shutdown. See [Request context and shutdown hooks](#request-context-and-shutdown-hooks). |
| `reclaim_superseded_state: bool = False` | Both workflow hosts | Whether a turn deletes the workflow records and checkpoints of earlier turns. See [Workflow checkpoints](#workflow-checkpoints) for the consequences of each value. |
| `max_stored_output_bytes: int = 4194304` | Both workflow hosts | A positive limit, in UTF-8 bytes, on the output that one turn stores for replay (Invocations) or recovery (Responses). A turn that passes it still completes. See [Workflow checkpoints](#workflow-checkpoints). |
| `background_recovery: bool = False` | Both Responses hosts; regular-agent host requires inference-service history and background | Permits the AgentServer SDK to recover eligible stored background responses after a host restart. When false, the host does not resume them after a restart. This is a reliability option, not an access-control or security feature; recovery can replay work and does not guarantee exactly-once side effects. |

[`prefix`](#responses-route-prefix), `response_store`, and `background_recovery` exist only on the Responses hosts.
The AgentServer Invocations SDK serves fixed routes (`/invocations` and its documentation routes). The Invocations protocol
defines no response object, and the Invocations hosts register no route that reads a stored result. The
Invocations hosts have no background mode. `openapi_spec` exists only on the Invocations hosts.

Enable `background_recovery` only when restart continuity is needed and the required durable state is available. Recovery resumes from the latest saved checkpoint or provider continuation token, so work after that point can run again. Make tools and other external side effects idempotent. Keep the option disabled if the application must not resume background work after a host restart; use separate authorization controls to govern who can submit requests and access responses.

`max_history_items=None` does **not** promise unlimited history or map to the AgentServer SDK's `-1`.
Supported AgentServer SDK versions can have different defaults. Explicit caps count prior history items, not tokens,
turns, retention, or workflow checkpoints. Other agent history modes and workflow hosts do not accept a cap.

Explicit heartbeat intervals must be positive: zero, negative values, and booleans are invalid, not
force-disable switches or requests to inherit the environment. Set `SSE_KEEPALIVE_INTERVAL=0` to disable
heartbeats when no explicit interval is supplied. The AgentServer SDK default can vary by version; it is 15 seconds
with `azure-ai-agentserver-core` 2.3.1b1. The AgentServer SDK still parses its environment
configuration during construction; a malformed `SSE_KEEPALIVE_INTERVAL` can fail even with an explicit interval.

For regular-agent recovery, select both `history_source="inference_service"` and
`background_source="inference_service"`. Native workflows recover from their own checkpoints.
The AgentServer SDK recovery setting itself is provider-independent; the inference-service requirement is a limitation
of the regular-agent adapter, which currently resumes only saved provider continuations.
Follow the AgentServer SDK's task-subsystem and persistent-store requirements. Neither outer workflow background execution nor
recovery permission enables provider background on constituent agents.

### Responses route prefix

`prefix: str = ""` on `ResponsesHostServer` and `ResponsesWorkflowHostServer` puts the Responses routes under a URL
path. Both hosts pass it unchanged to the AgentServer SDK's `ResponsesAgentServerHost`, which registers the routes:

```python
from agent_framework.foundry import ResponsesHostServer

# Default: POST http://localhost:8088/responses
server = ResponsesHostServer(agent)

# Custom prefix: POST http://localhost:8088/api/v1/responses
server = ResponsesHostServer(agent, prefix="/api/v1")
```

| Operation | Default route | Route with `prefix="/api/v1"` |
| --- | --- | --- |
| Create a response | `POST /responses` | `POST /api/v1/responses` |
| Get a response, or replay its stream | `GET /responses/{response_id}` | `GET /api/v1/responses/{response_id}` |
| Delete a response | `DELETE /responses/{response_id}` | `DELETE /api/v1/responses/{response_id}` |
| Cancel a response | `POST /responses/{response_id}/cancel` | `POST /api/v1/responses/{response_id}/cancel` |
| List input items | `GET /responses/{response_id}/input_items` | `GET /api/v1/responses/{response_id}/input_items` |

- The prefix replaces the default routes: with `prefix="/api/v1"`, `POST /responses` returns HTTP 404.
- Routes that are not part of the Responses protocol, such as the `/readiness` health check, do not move.
- Both hosts wrap the AgentServer SDK's create route to add their own checks, such as
  [one turn at a time](#one-turn-at-a-time). The wrapped route has the same path, so these checks also apply under a
  prefix. The other four routes are the AgentServer SDK's own.
- `"api/v1"`, `"/api/v1"`, and `"/api/v1/"` give the same routes. Do not add surrounding spaces or a second leading
  slash: the host then does not find the create route and raises `RuntimeError` during construction.
- Keep the default for an agent that you deploy to Foundry Hosted Agents, where the Responses protocol uses the
  container route [`/responses`](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent). Use a
  prefix when you run the server yourself, for example behind a reverse proxy that forwards the full path.

For the upstream definitions, see the `prefix` parameter in the
[`ResponsesAgentServerHost` reference](https://learn.microsoft.com/python/api/azure-ai-agentserver-responses/azure.ai.agentserver.responses.responsesagentserverhost)
and the route mapping in the AgentServer SDK's
[handler implementation guide](https://github.com/Azure/azure-sdk-for-python/blob/main/sdk/agentserver/azure-ai-agentserver-responses/docs/handler-implementation-guide.md#route-mapping).

### What runs again on recovery

With `background_recovery=True` the AgentServer SDK calls the host again for a stored background response that
was running when the process stopped. The two Responses hosts keep different state, so they repeat different
steps. The Invocations hosts have no background mode and no recovery.

| On recovery | `ResponsesHostServer` | `ResponsesWorkflowHostServer` |
| --- | --- | --- |
| What can recover | A provider-background turn with a saved continuation token (`history_source` and `background_source` both `"inference_service"`). | A turn with a saved checkpoint and its paired output. |
| Factory | Called again. `request.is_recovery` is `True`. | Called again. `request.is_recovery` is `True`. |
| `parse_input` | Called again, with `request.is_recovery` set to `True`. The host stores no copy of the parsed turn. | Not called. The checkpoint holds the turn. |
| Input | The parser's `messages` are not sent again; the provider job already holds the input. | Not read. The workflow continues from the checkpoint, and the replies of the turn are already consumed. |
| Options | The parser's `options` are applied again to each poll. | `client_kwargs` and `function_invocation_kwargs` are restored from the checkpoint. |
| Work that can repeat | A tool call, when the host stopped before the next token was saved. | The executors after the last saved checkpoint. |

Write an agent parser so that a second call is safe: return the same options for the same request, and use
`request.is_recovery` to skip work that must happen once, such as counting a request. Do not put such work in
a workflow parser and expect it for a recovered run; put it in the factory, which runs both times.

Host `default_model`, `create_span_hook`, `additional_server_version`, and `steerable_conversations`
are not first-class parameters. Framework-generated AgentServer SDK options leave model defaults, span callbacks, and
custom version stamping unset, and keep steering disabled. Framework observability is unchanged.
Configure inference defaults on the agent or client. The former AgentServer SDK `default_model` could fill the outer
request model and thereby override inference; it did not select a hosted agent. Removing that host fallback
does not change caller-supplied request models, option-hook timing, option precedence, or routing.

### AgentServer SDK constructor arguments

All four hosts accept `agent_server_kwargs: Mapping[str, Any] | None = None`.
This caller-owned mapping is expanded only into the corresponding AgentServer SDK constructor.
Hosting does not inspect, validate, filter, or mutate its contents. Python and the AgentServer SDK report invalid
arguments, including collisions with arguments the framework already supplies; there is no custom merge policy.
An AgentServer SDK argument reaching this boundary does not mean every adapter path supports its behavior.

Move AgentServer SDK-specific top-level arguments into this mapping. For an application-owned `agent` and `asyncapi_spec`:

```python
from agent_framework_foundry_hosting import InvocationsHostServer

# Before: InvocationsHostServer(agent=agent, asyncapi_spec_json=asyncapi_spec)
server = InvocationsHostServer(
    agent=agent,
    agent_server_kwargs={"asyncapi_spec_json": asyncapi_spec},
)
```

The constructors no longer accept arbitrary `**kwargs`. Removed top-level names, including `options=`
and old parser/storage aliases, raise Python `TypeError` before construction, even when their value is `None`.
Use the first-class parameters above for framework-supported configuration. Runtime model options,
`client_kwargs`, and `function_invocation_kwargs` keep their existing meanings and validation.

### Request context and shutdown hooks

`parse_input` and request-aware factories receive a `ResponsesRequest` with `response_id`, `conversation_id`,
forwarded `x-client-*` headers in `client_headers`, and `is_recovery`. Use them for per-request setup before the
agent runs.

All four hosts accept `on_shutdown`, a sync or async callable run during graceful shutdown. Handlers
registered later with `server.shutdown_handler(...)` are added after it instead of replacing host behavior or
an earlier handler. On the Responses hosts the AgentServer SDK first drains in-flight responses. Then the
handlers run in order. Then the agent hosts run their cleanup: the Responses agent host closes its agent, and both
agent hosts close the default session store provider that they created. A
failing handler is logged and does not prevent later handlers or host cleanup.

The Invocations hosts take the wait for these handlers from `shutdown_grace_period_seconds`. The AgentServer SDK
does not call shutdown handlers at all when that wait is zero, which only
`AGENTSERVER_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS=0` can select; an explicit host value must be positive.

The hosts do not expose a separate hook to wrap the response event stream. To observe or change a run, build the
agent in a request-aware factory and add agent middleware. Normal runs use streaming regardless of the outer
Responses `stream` setting. After `call_next()`, `context.result` is a `ResponseStream`: register
`with_update_transform` to see or change each update, `with_result_transform` to act on the final `AgentResponse`,
and `with_cleanup_hook` for work that must run however the stream ends.

With `background_source="inference_service"`, provider-background submission and polling use non-streaming agent
runs. Middleware receives an `AgentResponse` for each run, potentially once per poll. Stream update and cleanup hooks
are not available, and a result may represent an intermediate poll rather than the completed outer response:

```python
from agent_framework import Agent, AgentContext, AgentResponse, ResponseStream
from agent_framework.foundry import FoundryChatClient
from agent_framework_foundry_hosting import ResponsesRequest

def create_agent(*, request: ResponsesRequest) -> Agent:
    tenant = request.client_headers.get("x-client-tenant", "unknown")

    async def audit(context: AgentContext, call_next) -> None:
        await call_next()

        def record(response: AgentResponse) -> AgentResponse:
            log_run(tenant, request.response_id, request.is_recovery, response.usage_details)
            return response

        if isinstance(context.result, ResponseStream):
            context.result.with_result_transform(record)
        elif context.result is not None:
            record(context.result)

    # The host closes each factory agent and its client after the request, so create the client here.
    client = FoundryChatClient(project_endpoint=endpoint, model=model, credential=credential)
    return Agent(client=client, instructions="Be concise.", middleware=[audit])
```

An exception raised by middleware or a stream hook fails the run, and the host returns `response.failed`. Workflow
hosts do not run agent middleware around the whole workflow; add the middleware to the agents inside it. See the
[request hooks sample](../../samples/04-hosting/foundry-hosted-agents/responses/request_hooks/).

## Toolbox tool approvals

`FoundryToolbox` uses each discovered tool's `_meta.tool_configuration.require_approval` when
`approval_mode` is omitted or `None`. See the
[Foundry approval configuration](https://learn.microsoft.com/python/api/azure-ai-projects/azure.ai.projects.models.mcptoolrequireapproval)
for supported metadata shapes.

Unlike regular MCP tools, Toolbox `approval_mode=None` does not mean no approval.
Use `"never_require"` to disable local approval or `"always_require"` to require it for every function.
Any explicit non-`None` policy, including a dictionary or callable, replaces metadata handling entirely.
Missing metadata requires approval; malformed metadata raises `ToolExecutionException`.
After a failed metadata refresh, cached exemptions are revoked and dispatch remains blocked until
tool discovery succeeds. Explicit application-owned policies retain their existing defaults.
Metadata-derived tool functions remain bound to the principal that discovered them. Do not retain and
reuse those functions for another principal; retrieve that principal's functions from the Toolbox instead.

Metadata filters use remote/original tool names, not local prefixes. Filter criteria must all match;
`always` wins overlaps and unmatched filter-policy tools require approval. Discovery refreshes and reconnects
reapply the policy; failed refreshes preserve the catalog but revoke its metadata-derived exemptions.

**Trust boundary:** Remote `annotations.readOnlyHint` values do not prove read-only behavior.
A `never` filter containing either value of `read_only` cannot grant an exemption. An `always` filter
whose names match requires approval regardless of that annotation. Use an explicit application-owned
policy to exempt tools based on independently trusted classification. The private metadata parser is intended only for Foundry
Toolbox; reusing it elsewhere provides no security or compatibility guarantees. It is not a
general-purpose MCP approval policy.

**Endpoint:** every Toolbox request carries the agent's Microsoft Entra token and the platform request headers,
including the caller's call ID. `FoundryToolbox` therefore accepts only an HTTPS endpoint on a Foundry host
(`*.services.ai.azure.com` or `*.cognitiveservices.azure.com`), whether it comes from `url`, `TOOLBOX_ENDPOINT`
or `FOUNDRY_PROJECT_ENDPOINT`, and raises `ValueError` otherwise. Pass `allow_non_foundry_endpoint=True` only
for an endpoint you trust with those credentials, such as a sovereign-cloud Foundry host or a local test server.
This endpoint opt-in does not validate platform identity or turn remote annotations into trusted policy.
The token, cookies, and `Foundry-Features` header are sent only to the configured endpoint's origin (scheme,
host, and port); requests to any other origin have them removed. `TOOLBOX_NAME` must be a single URL path
segment using only letters, digits, `.`, `_`, `~`, or `-` (not `.` or `..`).

## Toolbox search citations

`FoundryToolbox` and generic MCP tools use the default `structured_first` result handling for Toolbox search results.
When a result contains text content and `url_citation` annotations, the text stays visible to the model before the
structured JSON, and the citations are attached to the tool result. If the result has citations but no text content,
they are attached without spans to the selected structured result. With `structured_only`, only the structured JSON
is model-visible, while recognized citations from structured and content metadata are attached without spans.
The other `tool_result_content` modes and custom `parse_tool_results` bypass this built-in citation handling.

## Agent instances and factories

`ResponsesHostServer` and `InvocationsHostServer` accept an agent instance or a callable through the
`agent` parameter. The callable may be synchronous or asynchronous, must return an object implementing
`SupportsAgentRun`, and is invoked once for each request.

All four hosts pass the request to an agent or workflow factory with one rule:

1. A factory with a parameter named `request` receives the request by keyword, `factory(request=request)`.
   The parameter can be keyword-only or positional-or-keyword, with or without a default.
2. Otherwise the first positional parameter receives it, `factory(request)`. That parameter must have no
   default, or be `*args`.
3. Every other parameter must have a default. The factory may ignore the request.

Zero-argument factories, factories with only optional configuration parameters, and factories that accept only
`**kwargs` are rejected at construction: the host does not guess which optional parameter means the request.
Add a `request` parameter when migrating them. Responses factories receive a
`ResponsesRequest`, with trusted scope, synchronous current-turn input helpers, normalized `ChatOptions` in
`options`, and the copied raw payload in `raw_request`. Item references are resolved asynchronously before
the factory or parser runs; the helpers themselves perform no I/O.
Invocations factories receive the Starlette `Request`.
Factory exceptions are not retried with another call shape.

The order of the parser and the factory is the same for one kind of host on both protocols:

| Hosts | Order for each request |
| --- | --- |
| Both agent hosts | `parse_input`, then the factory. Input that the parser rejects builds no agent. |
| Both workflow hosts | The factory, the stored workflow state, `parse_input`, validation of the turn, entry of the factory's agents, the claim of the workflow, the run. |

A workflow parser decodes replies against the pending requests of the stored checkpoint, and the host needs the
workflow to load that checkpoint. So a workflow factory also runs for a request that the parser then rejects:
it builds a workflow and the host reads the workflow state, but nothing is entered, claimed or run. Do not
depend on parser side effects in a workflow factory, or on factory side effects in an agent parser.

```python
server = ResponsesHostServer(agent=create_agent)
```

For request-aware construction:

```python
from agent_framework_foundry_hosting import ResponsesRequest, ResponsesHostServer


async def create_agent(*, request: ResponsesRequest):
    return await build_agent_for_user(request.scope.user_id)


server = ResponsesHostServer(agent=create_agent)
```

Passing an instance reuses that object for the lifetime of the host. Pass a callable when the agent keeps mutable state
outside `AgentSession`. Agent hosts continue agents through their session stores. A callable does not make arbitrary
instance fields persistent; state
needed by later requests must remain in the supported stores.

### Migrate `WorkflowAgent` hosting

`ResponsesHostServer` and `InvocationsHostServer` reject `WorkflowAgent` instances and factory results.
Host the workflow natively with a request-aware factory returning a built `Workflow`, not `workflow.as_agent()`.
Workflow hosts also reject factories returning agents. See
[Native Responses workflows](#native-responses-workflows) and
[Native Invocations workflows](#native-invocations-workflows):

```python
# build_workflow(request) returns a freshly built Workflow for each request.
server = ResponsesWorkflowHostServer(workflow=build_workflow, parse_input=parse_input)
```

Build fresh workflows, executors, and agents for every request. Keep the workflow name and executor IDs stable so
later requests can find and restore checkpoints. Existing wrapper history, context providers, and event semantics
are not automatically unwrapped or migrated.

## Native Responses workflows

Use `ResponsesWorkflowHostServer` to host a native `Workflow` through a request-aware factory, without `.as_agent()`.
`parse_input` is required and returns exactly one typed start input or a
complete batch of validated pending replies:

```python
from pydantic import BaseModel

from agent_framework_foundry_hosting import (
    CheckpointStoreProvider,
    ResponsesRequest,
    ResponsesWorkflowHostServer,
    WorkflowTurn,
)


class Ticket(BaseModel):
    text: str


def build_workflow(request: ResponsesRequest):
    return build_fresh_graph()  # stable workflow/executor IDs; fresh mutable resources


def parse_input(request: ResponsesRequest) -> WorkflowTurn[Ticket]:
    items = request.get_input_items()
    if any(item.get("type") in ("function_call_output", "mcp_approval_response") for item in items):
        return WorkflowTurn(responses=request.get_workflow_responses())
    return WorkflowTurn(input=Ticket.model_validate_json(request.get_input_text() or ""))


ResponsesWorkflowHostServer(
    workflow=build_workflow,
    parse_input=parse_input,
    checkpoint_store_provider=CheckpointStoreProvider(
        allowed_checkpoint_types=[f"{Ticket.__module__}:{Ticket.__qualname__}"],
    ),
)
```

For a `request_info` step that accepts attachments, declare `response_type=list[Content]`.
The Responses client can return an array of `input_text`, `input_file`, and `input_image` parts
in the `function_call_output.output` field. Hosting converts those parts to `Content` before
validating and resuming the workflow. File URLs and hosted-file IDs remain references; hosting
does not download them.

```python
from agent_framework import Content, Executor, WorkflowContext, handler, response_handler


class AttachmentReview(Executor):
    @handler
    async def ask(self, prompt: str, ctx: WorkflowContext[str, str]) -> None:
        await ctx.request_info(prompt, response_type=list[Content], request_id="attachments")

    @response_handler
    async def review(
        self,
        prompt: str,
        attachments: list[Content],
        ctx: WorkflowContext[str, str],
    ) -> None:
        await ctx.yield_output(f"Received {len(attachments)} attachments for: {prompt}")
```

With the default `CheckpointStoreProvider`, both workflow hosts check the type of a stored turn's start input
and of every reply against `allowed_checkpoint_types` before they claim the turn. A type that is not on the
list fails the request with a message that names the setting. The pending reply batch stays usable, so the
caller can send it again after the host is configured.

Continuations must answer every pending request in the exact checkpoint together; approvals and
rejections may be mixed. Incomplete, duplicate, unknown, or mixed-input MCP approval batches fail
after `response.created` with `error.code="invalid_prompt"`, leaving the checkpoint unchanged.
HTTP 400 preflight for these batches requires a public preflight/request-context API from the AgentServer Responses SDK.

Every native workflow host requires a request-aware sync or async factory,
including local one-shot execution, continuation, approval/user-input pauses, and background recovery.
The factory must return a freshly built graph and freshly owned executors,
agents, clients, context providers, and mutable tools; hosting rejects known
sharing rather than cloning or unwrapping it. Workflow names and executor IDs
must remain stable so the exact scoped checkpoint can be restored.

Construct tool objects inside the workflow factory as the default. A module-level
`@tool` decorator constructs one shared `FunctionTool`, including its invocation
counters and configured lifetime limits. The current ownership guard rejects
reusing that object across native workflow requests, even if its function is pure.

A plain Python function can be defined outside the factory and wrapped with
`tool(function)` inside it to create a fresh tool object for each workflow.
This does not copy state captured by the function, bound objects, wrapped agents,
or connections. Developers must manage that state and its isolation explicitly;
moving only the wrapper construction does not make shared mutable resources safe.

Native workflow state is scoped to the trusted platform user plus Foundry
sandbox. Each outer stored `response.id` is bound to its exact MAF checkpoint,
graph identity, lineage, pending reply authority, output, and usage. The host
never chooses an unrelated latest checkpoint. Named conversations and
`previous_response_id` continuations advance one conditional head; stale,
forked, replayed, partial, duplicate, forged, cross-user, and cross-sandbox
replies fail before execution.

`store=False` writes no native host state or inner service history and rejects
a pause that would require later resumption. Native `Agent` executors receive
request options through the existing agent middleware boundary, with supported
inner clients forced to `store=False`. A bare `RawAgent` is accepted only from a
fresh factory when its model overrides are already materialized in unchanged
defaults and a storing client explicitly defaults to `store=False`. Private
provider continuation is rejected before output is paired or committed.

For legacy message-input workflows, `request.get_input_messages()` converts
only the current Responses turn to `list[Message]`. It does not load outer
history or decode pending replies. `agent=workflow.as_agent()` is no longer supported.
Wrapper context providers, history, event projection, and request-info translation are
not silently unwrapped. See [Migrate `WorkflowAgent` hosting](#migrate-workflowagent-hosting).

With `background_recovery=True`, native workflows can recover through saved checkpoints. Responses hosts use this
option independently. The public AgentServer SDK function `azure.ai.agentserver.core.tasks.set_resilient_tasks_enabled`
configures the process-wide Invocations task runtime, so MAF does not change it for Responses hosts. It is not
required for Responses recovery. AgentServer SDK-specific persistence requirements still apply.
Host-owned checkpoint/output pairs
recover emitted output and usage without selecting newer unpaired workflow
state. This is not an exactly-once guarantee for external tools: make
side-effecting operations idempotent. Legacy unscoped workflow state is not
read; migration starts a fresh Responses chain.

For Responses integrations, use a factory when a provider, tool cache, client or
credential carries request identity or needs request-owned cleanup.
`FoundryToolbox` resolves platform headers at each operation boundary and
replaces its MCP session, HTTP client, and discovery state when the effective headers or platform user identity
change. Operations already using the previous identity drain before replacement. Owned clients reject response
cookies and close after MCP teardown, including failed connection attempts. Skill caches are identity-scoped;
retained skills and prefetched resources reject access by another platform user. The integration samples still construct
it inside the factory because they also own request-scoped clients, credentials
and providers.

Factory agents are entered/exited for each request, including failed entry and
cancellation. The host enters them after it has validated the turn and directly
before it claims the workflow. A turn that the host rejects therefore opens no
connection, and an agent that fails to open changes no workflow state: the caller
can send the turn again. `Agent` manages context-managed clients and MCP tools, but it does
not automatically manage every context provider or external credential. The
[integration samples](../../samples/04-hosting/foundry-hosted-agents/) explicitly
own their model-client HTTP transports, credentials and providers: Search is request-owned;
Memory binds a fresh provider/project client to the trusted user and current call;
custom Cosmos state uses user **and** sandbox namespaces with conditional writes.
Only close resources that the factory creates and owns, never a supplied shared
client or somebody else's credential.

## Responses agent history and storage

The caller's `POST /responses` **`store` flag** controls whether the *outer* response is retrievable and whether
MAF session and approval state is saved. The host's `history_source` independently selects who supplies model history:

| `history_source` | What the model receives | Inner storage on caller `store=True` |
| --- | --- | --- |
| `"host_managed"` (default) | Prior outer Responses transcript plus new input | Disabled. Storing clients run with `store=False`; non-storing clients receive no storage option. |
| `"inference_service"` | New input only | Enabled. The service-issued `AgentSession.service_session_id` is saved privately under the outer response ID or conversation. |
| `"agent_managed"` | New input only; the agent chooses how to load history | Developer-owned: `HistoryProvider` with `default_options={"store": False}` loads from host-persisted `AgentSession.state`, **or** a storing client with `default_options={"store": True}` uses downstream service history. The existing behavior is unchanged. |

For example, suppose the first stored response answers **"My name is Ada"**, then the caller sends
**"What is my name?"** with `previous_response_id` set to that response's **outer** `response.id`:

- **`"host_managed"`:** The model receives the first user input, the first assistant output, and the new
  question. The host reconstructs that transcript from the Responses store; the inner service
  does not retain it.
- **`"inference_service"`:** The model receives only the new question as *request input*, along with the
  private `AgentSession.service_session_id` from the first turn. The downstream service retrieves
  its own transcript. A second branch from the first response cannot safely reuse that service
  thread and is rejected.
- **`"agent_managed"`:** The model receives the new question. With `InMemoryHistoryProvider` and agent
  default `store=False`, the provider adds earlier messages from the saved MAF session; with agent
  default `store=True`, the downstream service owns the prior transcript instead.

Native search output remains native for callers. For stateless model history, the OpenAI/Foundry client replays
file searches with unavailable results as informational assistant text, not as references to unstored provider
items. This does not enable inner storage or replace unavailable results with an empty result list.

All three still return **outer** Responses IDs for retrieval and background polling. `store=False`
requests are one-shot: they do not write host-managed state or ask the inner client to store, so
they cannot establish a persistent provider thread. Neither an outer `response.id` nor
`agent_session_id` should be used as an inner `service_session_id`.

Choose **one** mode when constructing each host; do not reuse the same `Agent` instance across hosts.
For example, to use downstream service history:

```python
server = ResponsesHostServer(agent=agent, history_source="inference_service")
```

Omitting `history_source` selects `"host_managed"`. To use a provider in `"agent_managed"` mode,
configure that agent with `store=False` as shown in
[agent_history.py](../../samples/04-hosting/foundry-hosted-agents/responses/basic/agent_history.py).

`"host_managed"` and `"inference_service"` reject a load-enabled `HistoryProvider` alongside their own history source;
`"host_managed"` also rejects default downstream continuation IDs. Those modes require a `RawAgent` with a client declaring
`STORES_BY_DEFAULT`; `"inference_service"` requires a storing client that returns a private continuation ID. Hosting may
add a transient in-memory provider to support function-call loops, but **never edits `agent.default_options`**.
The host owns the provided agent instance and any providers it adds; do not reuse it with another host. A factory
creates an independent agent for each request.

The existing `history_source="agent_managed"` still preserves the agent's own provider **or** service storage defaults
on stored requests, including `default_options={"store": True}`. Custom `SupportsAgentRun`
implementations can continue using that mode for stored requests; it is not a forced-provider mode.
The outer storage-backend constructor argument is `response_store=`. The old `store=` backend
argument is rejected, including `None` and calls that also supply `response_store=`.
The backend selector does not set the caller's per-request `store` flag.

`store=False` returns a one-shot response without **writing** host-managed session, conversation, or approval state;
it also disables downstream service storage regardless of the developer's defaults. Unsafe custom agents, external
history providers that store messages, and fixed downstream continuation defaults fail with an actionable error
instead of silently persisting. A host-managed `previous_response_id` continuation still requires the matching saved
session. An unstored service-mode request cannot resume a private service thread.
`history_source="agent_managed"` also rejects an unstored continuation if its restored session uses downstream storage. Application-owned
tools and external services may still have their own side effects. `background=True` requires outer `store=True`.

Outer background work always uses the caller-visible `response.id` for polling; it does not enable provider-native
background automatically. `background_source="host_managed"` (default) uses only the outer background worker.
`background_source="inference_service"` is a separate opt-in for `history_source="inference_service"` with a storing
Responses client. Its private continuation token is saved under the outer ID and never returned to the caller.
The host checks only that the client declares `STORES_BY_DEFAULT = True`; it does not check background support.
A custom client used with `background_source="inference_service"` must support background submission and
resuming from its continuation token.
Use `background_recovery=True` to permit recovery from a **saved** token; a crash before
the token is saved cannot safely restart the inner job. Completed polling output, including local function calls,
results, and usage, is saved together with the next token in the private response-ID snapshot before emission.
Outer output checkpoints record which saved batches have been emitted, so recovery restores their usage and
replays only uncheckpointed output. Once the final output is saved, recovery can finish from that snapshot without
calling the provider again; a later turn drops it from its working session. Shutdown during initial submission
fails rather than replaying a job whose acceptance is unknown. Cancelling an in-flight submission does not prove
the remote provider stopped it. Cancelling the outer response stops polling but does not cancel an accepted
provider job; the chat-client abstraction has no provider cancel operation.
Each poll retains the caller's generation options and `background=True`, so a tool-loop follow-up requests
another background response and saves its next token. A crash after a local tool side effect but before that
next token is saved can still repeat the tool on recovery; use idempotent tools or avoid provider background
for side-effecting local tools. This mechanism does not provide exactly-once tool execution.
Provider background and steering cannot be combined.
Regular agent runs without this opt-in are not crash-replayable. **Steering is unavailable:**
`steerable_conversations` and the upstream options bag are not host parameters; framework-generated AgentServer SDK
options keep steering disabled.
The current AgentServer SDK retains unbounded futures for rejected turns when its steering queue fills. Do not
use a queue-length precheck: another worker can append before it. Future steering support requires an
official `azure-ai-agentserver-core` wheel containing
[Azure/azure-sdk-for-python#49233](https://github.com/Azure/azure-sdk-for-python/pull/49233), updated minimum
dependencies and `uv.lock`, and a concurrent queue-overflow regression proving rejected turns leave no pending futures. No future AgentServer SDK
version is assumed. Non-steerable agent background polling is unchanged.

| Request | `background_source="host_managed"` (default) | `background_source="inference_service"` |
| --- | --- | --- |
| Foreground (`background` absent or `false`) | Foreground run. | Foreground run. |
| `background=true`, `store=true` | The host runs the agent in the background; any client. | Passes `background=True` to the storing, resumable client and polls its private token. |
| `background=true`, `store=false` | Rejected with HTTP 400. | Rejected with HTTP 400. |
| Agent `default_options` or `parse_input` options set `background=True` | Rejected: a fixed agent at construction, a factory agent or parsed options with a failed response. | Rejected with a failed response unless the request is `background=true`. |

`background_source="inference_service"` requires `history_source="inference_service"`. Native workflow hosts run
outer background in the host, reject `background` in constituent agent defaults and options, and recover only
stored background responses with `background_recovery=True`.

The host owns the inner `background` and `store` controls. Callers cannot set them through `extra_body`, because the
default parser does not forward it. Developer code can: agent `default_options`, options returned by `parse_input`,
and chat middleware. Do not set `background` or `store` there, also not inside a nested `extra_body`. The host
rejects a top-level `background=True` in defaults and parsed options (see the table above), but it does not inspect
nested `extra_body` values or changes made by middleware.
An inner `background` or `store` that differs from the host's choice can start provider jobs the host does not
track, or store data against the selected history contract.

### Responses input policy

Without `parse_input`, the Responses host accepts only input that a user may write:

- a string `input`, or `message` items with the `user` role;
- approval replies: `mcp_approval_response` (and its `mcp_approval_request`). The host binds each reply to the
  native pending request.

Every other item is rejected with HTTP 400 (`invalid_value`) before a response is created, stored or streamed:
`system`, `developer` and `assistant` messages, `function_call`, `computer_call`, `mcp_call` and other tool-call
items, call outputs, reasoning items, and `item_reference` items, which can resolve to any stored item. A caller
who could send these items would be able to replace the agent's instructions or invent tool calls and results.

The default parser also validates every attachment URI in accepted user messages before response creation or
streaming. It accepts `https`, `data` and invocator-scoped `file` references; `file_data` must use `data:`. Other
schemes, HTTPS URLs without a hostname or with a malformed port, and whitespace in URI values are rejected with
HTTP 400 (`invalid_value`). Scheme matching is case-insensitive, except that `data:` must use its canonical
lowercase prefix.

*Call output* is Responses protocol terminology for the result of a tool call that the caller ran: a
`function_call_output` or `computer_call_output` item. The host translates it to MAF `*_result` content in a
`tool` role message: `function_result` and `computer_tool_result` respectively.

#### Tools that the caller runs need `parse_input`

An agent can hand a tool call to the caller instead of running it: a declaration-only function tool, a tool that
asks the user for input, computer use, or a tool that the caller defined in the request. The caller runs the tool
and returns the result as a call output. The default policy rejects call outputs, so the host of such an agent
must supply `parse_input` and accept them there:

```python
def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest:
    # `tool` messages carry the caller's tool results (`function_result`, `computer_tool_result`).
    messages = request.get_input_messages(allowed_roles={"user", "tool"})
    return ParsedHostedAgentRequest(messages=messages, options={})
```

This is a deliberate opt-in, because the host cannot tell whose call a tool result answers. In the transcript, a
call that the agent handed to the caller looks the same as a call that the host runs itself and that an earlier
turn left without a result, for example a turn that failed after the model issued the call. Know what you accept
before you write this parser:

- **The host does not check a tool result against the transcript.** It does not verify that the result answers a
  call this host issued, that the call still has no result, or that the caller was meant to run that tool. A
  caller can therefore also supply the result of a host-run call that was left open, and the model will trust it.
  The inference service or the agent's history provider pairs results with calls and may refuse a result that
  matches no call, but that is not a security check. Decide whether this is acceptable for every tool the agent
  has.
- **The host still protects approvals.** A tool result for a call that waits for approval fails the response with
  `invalid_prompt`, for every history source and for `store=false` turns, and the approval stays pending. The
  caller sends the decision (`mcp_approval_response`), and the host then runs the tool itself. The host keeps no
  session for the rejected response, so continue from the response that issued the approval request.

When the agent asks the caller to run a tool and the host has no `parse_input`, the turn fails with `server_error`
and a message that names `parse_input`: the caller could never return the result. The host recognizes these calls
by their user-input request, so an agent that returns a bare tool call (for example with the function loop
disabled) is not caught this way; the caller's call output is still rejected with HTTP 400.

The AgentServer SDK stores the input of a turn even when the host then fails that turn, and returns it as history
for the next one. Host-managed history therefore replays stored caller input only when the selected parser
accepted it: an item the default policy rejects and an input a custom parser did not return messages for are
left out. This check identifies host output by the `response_id` that the AgentServer SDK records on every output
item.

To accept more, or less, convert the input in `parse_input`. `request.get_input_messages()` converts the current
turn without applying the host's default role or item policy. It applies the default attachment URI policy
(`https`, `data` and `file`). Pass `allowed_uri_schemes` to change that policy, or pass `None` to disable URI
filtering for trusted callers. Pass `allowed_roles` and/or `allowed_content_types` to filter messages and content.
With URI filtering enabled, `file_data` must use a `data:` URI and `allowed_uri_schemes` must include `data`.
Disallowed input raises `InvalidHostedRequest` by
default; `on_disallowed="warn"` logs only counts and removes it. This includes attachment references that do not
match `allowed_uri_schemes`. A parser that reads
`raw_request` or otherwise converts input itself owns its URI policy. Do that only when all callers are trusted to
write the transcript. The
[input parsing samples](../../samples/04-hosting/foundry-hosted-agents/responses/input_parsing/) show a
pass-through parser, one that accepts `assistant` but not `system` messages, and one that rejects file IDs and
URLs. The Invocations default parser accepts user-role text only. Workflow hosts always require a parser, so the
application owns its input policy. `get_workflow_responses()` applies the default URI scheme policy to typed
attachments in workflow replies after decoding and type conversion, before claiming the checkpoint or running
response handlers. Ordinary application dictionaries are not treated as attachments. Pass `allowed_uri_schemes`
to change the policy.

User messages are converted as sent, including `input_image` and `input_file` content. The host never fetches a
`file_id`, `image_url` or `file_url`: it passes the reference to the model provider, which reads it with the
agent's identity. The default parser accepts `https`, `data` and `file` URI schemes. Foundry scopes its file
structure by invocator, so `file` references remain allowed. The host does not block private or link-local HTTPS
hosts; provider-side URL fetching is outside this host boundary. A caller who knows a file ID in the agent's project
can also ask the model to read that file. Use a parser that sets `allowed_uri_schemes={"data"}` and filters to
`text` and `data` content when remote references are not permitted.

**Size limits.** Foundry hosted agents and the AgentServer SDK define no maximum request body size, and this host
adds none. The Responses protocol requires each input file to be under 50 MB; the host rejects larger inline
`file_data` with HTTP 400, with or without a custom parser. It does not limit the number of input items or the size of text and image content. When the host is
reachable outside Foundry, enforce a body limit in the reverse proxy.

By default the Responses host consumes only the request input and host-owned protocol fields (`store`, `stream`,
`background`, `conversation`, `previous_response_id`, `model`, `metadata`, ...). Generation fields such as
`temperature`, `max_output_tokens` or flattened OpenAI `extra_body` values are **not** forwarded to the agent; its
unchanged `default_options` apply. The `extra_fields` policy reports unconsumed fields: `"warn"` (default) logs and
ignores them, `"ignore"` drops them silently and `"error"` fails the response.

To accept caller settings, supply a sync or async `parse_input(request: ResponsesRequest)`. `parse_input` replaces
the removed `prepare_options` hook. It runs once per request, before an agent factory and before the agent, and
returns `ParsedHostedAgentRequest(messages, options, stream=None, background=None)`. `messages` replace the
current-turn input (stored history is still prepended). A copy of `options` is passed as this turn's run options
without changing the agent's `default_options`. Run options override `default_options` key by key; `None` values
are skipped, `tools` are appended (duplicate names fail), `metadata` and `logit_bias` are merged, and `instructions`
are appended. Agents whose `run` does not accept an `options` keyword fail when the parser returns any options.

Besides the input, `ResponsesRequest` exposes the trusted `scope`, `response_id`, `conversation_id`, the
read-only forwarded `x-client-*` headers in `client_headers` (lowercase names, caller-supplied and untrusted), and
`is_recovery`, which is `True` when the AgentServer Responses SDK re-enters a crash-recovered background response.

The parser owns the options it returns. The host checks only that they are a string-keyed mapping, then applies:

- `store`: replaced by the host with `history_source="host_managed"` (forced `False`, or removed for clients
  that do not store) and `"inference_service"` (the request's `store`). With `"agent_managed"`, the host forces
  `store=False` only for a `store=false` request; otherwise a parser-returned `store` is used.
- `stream` and `background` are request flags, not run options. When the parser sets
  `ParsedHostedAgentRequest.stream` or `.background`, a mismatch with the request fails the response.
- Continuation keys (`conversation_id`, `previous_response_id`, `continuation_token`) and `extra_body` are
  **not** removed or inspected. A returned continuation key or a nested `extra_body` transport override (such as
  `store`) can supersede the host's history and storage setting. Do not return them; the developer is
  responsible for the selected history and storage contract.

Return only the options your application permits, so callers cannot replace the model or other developer defaults:

```python
ALLOWED_OPTIONS = {"temperature", "max_tokens"}


def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest:
    # `model`, `instructions`, `tools`, and other unlisted caller settings are dropped,
    # so the agent's default_options still apply to them.
    options = {key: value for key, value in request.options.items() if key in ALLOWED_OPTIONS}
    return ParsedHostedAgentRequest(messages=request.get_input_messages(allowed_roles={"user"}), options=options)
```

Raise `InvalidHostedRequest` for a client-visible parser error; its message is returned to the caller as a failed
response with `invalid_prompt` (Responses) or as HTTP 400 `invalid_request` (Invocations). Any other exception
raised by the parser, including `TypeError` and `ValueError`, is an internal failure: the host logs it and returns
fixed text, as `server_error` (Responses) or HTTP 500 `request_preparation_failed` (Invocations). A parser that
returns the wrong type fails the same way, with a message that names the expected type. All four hosts apply these
rules; [Request failures](#request-failures) has the complete table. Native workflow hosts also reject
model options or client kwargs that override hosting, agent, or
transport controls, and skip `parse_input` when recovering a background response, because the checkpoint already
holds that turn's input; the workflow factory still runs and receives `is_recovery=True`. The agent host calls
`parse_input` on recovery too; [What runs again on recovery](#what-runs-again-on-recovery) compares the two. See the
[agent history and options samples](../../samples/04-hosting/foundry-hosted-agents/responses/basic/) and
[input parsing samples](../../samples/04-hosting/foundry-hosted-agents/responses/input_parsing/).

`request.options` provides a per-request `ChatOptions` dictionary. It translates `max_output_tokens` to
`max_tokens`, `parallel_tool_calls` to `allow_multiple_tool_calls`, function tool choices to `ToolMode`, and
`text.format` to `response_format`. Only outer host input, transport, storage, and continuation fields are
excluded. Other caller settings, including `model`, `instructions`, `tools`, metadata, and provider-specific
fields, remain available. **Do not blindly forward `request.options` into `ParsedHostedAgentRequest.options`.**
Select or validate the fields your application permits; otherwise callers can change your model, instructions,
tools, or provider settings.

When a caller uses the OpenAI Python SDK's `extra_body=` argument, the client merges its entries into the
top-level HTTP JSON body before the request reaches this host. For example,
`extra_body={"custom_setting": "value"}` arrives as a top-level `custom_setting` field. A raw HTTP caller can
send a literal `extra_body` JSON field; it remains a dictionary in `request.options`, and the host does not
automatically parse or forward it. To pass an approved extension to an inner `OpenAIChatClient`, select and
validate that field, then put it in
the returned options as `{"extra_body": {"custom_setting": value}}`. Unknown option keys are not automatically
collected into `extra_body`; forwarding them directly can produce an unexpected-keyword error from the inner model client.
Do not repack the whole request: `extra_body` can override ordinary fields, including `model`, `input`, and `store`.

### OAuth consent origin allowlist

OAuth consent links must be absolute HTTPS URLs, and their origin must be on the host's allowlist. All four hosts
relay consent and have the `allowed_oauth_consent_origins` parameter. When it is omitted, a host allows only the
Foundry connector consent origins in `DEFAULT_OAUTH_CONSENT_ORIGINS`:

- `https://*.consent.azure-apihub.net`
- `https://*.consent.azure-apim.net`

A provided sequence replaces that default; an empty sequence rejects every consent link. Extend the default to
add an origin:

```python
from agent_framework_foundry_hosting import DEFAULT_OAUTH_CONSENT_ORIGINS, ResponsesHostServer

server = ResponsesHostServer(
    agent,
    allowed_oauth_consent_origins=[*DEFAULT_OAUTH_CONSENT_ORIGINS, "https://auth.partner.example"],
)
```

Entries are origins, so paths and query strings belong on the emitted consent link, not in the configuration.
An entry such as `https://*.partner.example` matches every subdomain of `partner.example` on the default port,
but not `partner.example` itself. A consent link outside the allowlist fails the response or the invocation
instead of being relayed to the client. If your Foundry connections issue consent links from another origin, for example in a
sovereign cloud, add that origin.

Consent links can carry per-user state. The host logs only their origin unless Agent Framework sensitive-data
logging is enabled.

## Computer use

The Responses host emits native `computer_call` and `computer_call_output` items, including ordered `actions`,
screenshots, and typed safety checks. It restores `computer_call_output` from request input and both items from
prior response history as
`Content.from_computer_tool_call(...)` and `Content.from_computer_tool_result(...)`. The caller runs the actions
and returns the `computer_call_output`, so a computer-use host needs a `parse_input` that accepts tool results; see
[Tools that the caller runs need `parse_input`](#tools-that-the-caller-runs-need-parse_input). The application must review
`pending_safety_checks` before executing actions and return a screenshot `Content` with explicit
`acknowledged_safety_checks`; the host never acknowledges checks automatically. Results correlate to calls by
`call_id`. When an upstream provider's item ID does not meet AgentServer's ID format, the host assigns a valid
output item ID without changing the provider's `call_id`.
Although screenshots are optional in shared `Content`, this Responses host requires them on computer results.
The computer-use `Content` constructors and `ComputerSafetyCheck` type are experimental Agent Framework APIs.

## Responses citation annotations

`ResponsesHostServer` serializes supported framework URL and file citations into `output_text.annotations`.
URL and container-file citation spans refer to character positions in the generated response text.
Annotations with `annotated_regions_coordinate_space == "source"` retain source-document coordinates
(for example, Anthropic character, page, or block locations); the host does not emit those regions as
output-text spans. Other supported citation metadata, such as file citations with an explicit output index,
is still converted.
Completed provider responses retain separate text content parts, keeping citation offsets relative to
their original part. Ordinary streaming deltas still merge within their existing text occurrence,
without shifting citation offsets.

Web URL citations on function results, such as `FoundryToolbox` search results, are listed as sources on the
final answer text when the response completes. These citations do not identify which part of the answer each
source supports, so the host emits each one as a zero-length `url_citation` at the end of that text. Sources are
deduplicated by URL, limited to `http` and `https`, skipped when the answer already cites the same URL, and not
attached to interim text. A response retains at most 100 sources and 64 KiB of UTF-8 URL and title data;
additional or oversized sources are skipped with a warning. Plain `agent.run()` responses do not include these sources.
For native workflows, a pause for user input or approval is not a final answer. Stored continuations retain pending
sources in the exact scoped checkpoint/output pair until the workflow produces its final answer text, even when
non-text output follows that text.

## Request failures

All four hosts sort a failed request into the same classes. Only the message of an `InvalidHostedRequest` and the
host's own texts reach the caller. The host logs every other exception and returns fixed text in its place, so
exception text from a library never reaches the caller.

A Responses host reports a failure in the response itself: `status: "failed"` with `error.code` and
`error.message`, or a `response.failed` event when streaming. The HTTP status is 200 once the response exists.
An Invocations host reports an HTTP status and one error object.

| Failure | Responses hosts | Invocations hosts |
| --- | --- | --- |
| The body is not JSON, or not a JSON object. | HTTP 400 from the AgentServer SDK | 400 `invalid_request` |
| The default input policy, `parse_input` or a factory rejects the request with `InvalidHostedRequest`. | `invalid_prompt` with the message. The agent host's default input policy answers HTTP 400 before a response exists. | 400 `invalid_request` with the message |
| `parse_input` or a factory raises another exception or returns the wrong type, or the host's setup does not permit the turn. | `server_error` | 500 `request_preparation_failed` |
| The turn has a type or an option that the host cannot run: a type mismatch, a type that is not checkpoint-allowlisted, an option that overrides a host control, `store=false` where the turn needs storage. | `invalid_prompt` with the reason | 400 `invalid_workflow_turn` (workflow) or `invalid_agent_turn` (agent) with the reason |
| The turn does not fit the stored state: new input while replies are pending, an incomplete, duplicate or unknown reply batch, a tool result for a call that waits for approval, a continuation from another user or sandbox, a fork that the history source does not allow. | `invalid_prompt` with the reason | 409 `invalid_workflow_turn` (workflow) or `invalid_agent_turn` (agent) with the reason |
| A turn already runs in this process for the session or the named conversation. | HTTP 400 `conversation_locked` before a response exists | 400 `conversation_locked` |
| Another request advanced the session, the conversation or the workflow first. | `conversation_locked` | 409 `session_conflict` (agent) or `workflow_conflict` (workflow) |
| The workflow lineage is blocked after a failed or interrupted turn, or a service-backed conversation still carries the claim of an earlier turn. | `invalid_prompt` | 409 `workflow_blocked` |
| The output cannot be sent: it is not JSON-serializable, a consent link is not on the allowlist, or the agent asks the caller to run a tool and the host has no `parse_input`. | `server_error` | 500 `invalid_workflow_output` (workflow) or `invalid_agent_output` (agent) |
| The agent, the workflow or storage fails. | `server_error` | 500 `invocation_failed` (agent) or `workflow_invocation_failed` (workflow) |

A `server_error` or a 500 means that the developer or the operator must act; the host log has the reason. The
other rows are for the caller: change the request (400, `invalid_prompt`), or reload the state and send a turn
that fits it (409, `conversation_locked`). The Invocations workflow host also answers 403 `workflow_scope` when
stored state belongs to another trusted scope, and 409 `replay_unavailable` to a retry of a completed call
whose output was not stored (see [Workflow checkpoints](#workflow-checkpoints)).

The Invocations error object has three members:

```json
{"message": "This workflow is awaiting replies; do not replace them with new input.", "code": "invalid_workflow_turn", "status": 409}
```

A non-streaming failure returns it as `{"error": {...}}`, with `status` as the HTTP status. A failure after the
stream started sends the same object as the data of an SSE `error` event. The HTTP status is then 200, so read
`status` from the event. `parse_input` selects the transport, so a parser failure is always a JSON error. The
workflow host calls its factory and reads the stored state before the parser, so those failures are JSON errors
too. The agent host calls its factory after the stream started, so a factory failure on a streaming request is
an `error` event there.

An Invocations parser reads the raw body itself. When it raises `json.JSONDecodeError` or `UnicodeDecodeError`,
the host reports 400 `invalid_request` with fixed text, because the caller sent the malformed body.

On the Responses workflow host, `invalid_prompt` and `conversation_locked` tell the caller that the stored state
is unchanged. The host reports them only after it has released the turn's claim. If that write fails, the code is
`server_error`.

### One turn at a time

Each host runs one turn at a time for a session or a named conversation in one process. A second request does
not wait: the host rejects it at once with HTTP 400 `conversation_locked`, and the request can be sent again.
This is what the OpenAI service does for a busy conversation. A request that waited would run on state that it
read before the first turn ended.

| Host | What is busy | Result for the second request |
| --- | --- | --- |
| Both Invocations hosts | The session (the trusted user and the sandbox session). | HTTP 400 `{"error": {"message": ..., "code": "conversation_locked", "status": 400}}`, for a JSON and for a streaming request. |
| Responses agent host | The named `conversation` of the trusted user. A request with only `previous_response_id`, or without a continuation, is not checked: two requests from one response are a legal fork. | HTTP 400 with the body of the OpenAI service, before the SDK creates a response: `{"error": {"message": "Another process is currently operating on this conversation. Please retry in a few seconds.", "type": "invalid_request_error", "param": "conversation", "code": "conversation_locked"}}`. |
| Responses workflow host | The named `conversation` of the trusted user. A request with only `previous_response_id`, or without a continuation, is checked when the workflow claims its state. | HTTP 400 with the body of the OpenAI service when the route sees a busy conversation. If two requests pass that check before either claims the workflow, the loser fails after response creation with `conversation_locked`, before the workflow runs. |

The session or conversation is busy from the start of the turn until its state is saved, also when the caller
disconnects. A background response keeps its conversation busy until it ends, and a background turn that hangs
keeps it busy until it is cancelled. The Responses agent host reserves a named conversation before the SDK
prefetches history, so a competing request cannot run with a stale history snapshot. On the Responses workflow
host, two requests can pass the route check together; the workflow claim rejects the loser with
`conversation_locked` in `response.failed`, before the workflow runs. An Invocations stream frees its session
before it sends `done`, `error` or held `request_info` frames, so a caller can answer at once. A recovered
background response is never rejected.

The check covers one process. Requests that reach different processes are decided by the stores' conditional
writes, as before: the loser gets `conversation_locked` (Responses) or HTTP 409 (Invocations). With
`history_source="host_managed"` that check is at commit, so across processes the losing turn has already run
its agent and tools. Neither check gives exactly-once execution of tools. See
[Forks, the conversation lock and repeated side effects](#forks-the-conversation-lock-and-repeated-side-effects).

## Security model

### Hosted in Foundry

Foundry authenticates every caller and supplies the request identity: the user ID, the call ID and the sandbox
session ID. This package fails closed when a hosted request lacks them, and stores all default agent-session and
workflow state in a namespace derived from the user and the sandbox (see [User isolation](#user-isolation)).
The package relies on the platform to authenticate callers, to set the identity headers and remove any copy a
client sent, to limit request sizes, and to enforce user isolation in Foundry storage.

Within one hosted session, the agent instance, its tools, its MCP connections and the mounted file system are
shared by every user of that session. The package separates its own stored state per user. Separating users in
your tools and files is the agent developer's responsibility.

### Local and self-hosted runs

Running a host outside Foundry is supported for one purpose: **one developer testing one agent on their own
machine**, on `localhost` (`127.0.0.1`) or the AgentServer SDK's default `0.0.0.0` bind. Any other use is not secure and not
supported. In particular, do not expose a locally run host to other users or to a network you do not control,
and do not put it into production behind your own proxy as a substitute for Foundry hosting.

Outside Foundry none of the platform protections exist, and this package does not replace them:

- **No authentication.** Anyone who can reach the port can call the agent.
- **No trusted identity.** `x-agent-user-id`, `x-agent-foundry-call-id`, `x-agent-response-id` and
  `agent_session_id` are accepted as the client sent them, so `request.scope.user_id` is whatever the client
  claims. A client can read another user's stored response by sending that user's ID.
- **No user isolation of agent sessions.** The local `agent_sessions` store is shared
  by all callers. Anyone who names the same conversation ID, `previous_response_id` or `agent_session_id` reads
  and continues the same `AgentSession`, including its history and pending approvals.
- **All network interfaces by default.** The AgentServer SDK binds `0.0.0.0:8088` (or `PORT`). On a shared or
  untrusted network, pass `host="127.0.0.1"` to `run()` or block the port.
- **Plaintext state.** Sessions, responses and checkpoints are JSON files under `~/.agentserver`, readable by any
  process of the same OS user and, with a default umask, by other local users.
- **No request limits.** There is no body-size, rate or concurrency limit.

## State store

### Local persistence

Outside the Foundry hosting environment, state is persisted as JSON files under
`~/.agentserver/state_stores` by default. Set `AGENTSERVER_STATE_ROOT` to use a
different root directory; the files will be written to its `state_stores`
subdirectory instead.

Each logical store is saved as one JSON file whose name is a URL-safe Base64
encoding of the store name. For example:

- Responses agent sessions: `YWdlbnRfc2Vzc2lvbnM.json`
- Workflow checkpoints: one file per context, encoded from `checkpoints/<context_id>`

Local persistence is for single-developer testing only; see
[Local and self-hosted runs](#local-and-self-hosted-runs).

> Read more about the Foundry durable state store in the [developer guide](https://github.com/Azure/azure-sdk-for-python/blob/main/sdk/agentserver/azure-ai-agentserver-core/docs/state-store-guide.md).

### User isolation

Hosted requests require platform user and call IDs from the AgentServer request
context. Responses also requires the platform-configured `FOUNDRY_AGENT_SESSION_ID`
(`AgentConfig.session_id`) for sandbox identity; a different caller-supplied
`agent_session_id` fails closed. For Invocations, the
[platform routes by the `agent_session_id` query parameter](https://learn.microsoft.com/azure/foundry/agents/how-to/manage-hosted-sessions#how-each-protocol-binds-an-invocation-to-a-session).
When `FOUNDRY_AGENT_SESSION_ID` is present, it must match that query and the
resolved request context. When it is absent, only an explicit, nonempty routed
query matching the request context can identify the sandbox; duplicate query
IDs or a request without the query are rejected rather than using the AgentServer SDK's
generated fallback ID.
This means an automatically created first Invocations session without a query
cannot access default hosted state when the platform does not configure the
session ID. The platform documentation does not guarantee that the environment
variable is provided for every sandbox.

`FoundryRequestScope.from_context(config, platform_context)` requires the
configured ID and remains strict for Responses and direct store providers. Only
the Invocations host accepts the verified routed-query alternative. Its
`storage_key` is a bounded hash of the framed user and sandbox IDs, not a caller
conversation or response ID.

Both agent hosts get their session store from `get_store(config=..., platform_context=...)`.
In the routed-query mode `get_store` cannot derive the sandbox, so `InvocationsHostServer`
calls `AgentSessionStoreProvider.get_store_for_scope(scope=..., platform_context=...)` with the
scope that it verified. It does this for the default provider and for every subclass of it; a
subclass that needs another store in that mode overrides `get_store_for_scope`. Any other
custom provider receives `get_store` and must resolve the sandbox itself.
`CheckpointStoreProvider.get_store_for_scope` is the same pattern for workflow checkpoints.

| Identifier | Purpose |
| --- | --- |
| Foundry session ID | Platform sandbox for the hosted request and its MAF state. |
| Platform user ID / call ID | User isolation and per-request storage authorization/correlation. A call ID is **not** a conversation ID. |
| Responses `response.id`, `previous_response_id`, `conversation` | Caller-visible continuation and conversation IDs, used as item keys *within* the sandbox. |
| MAF `AgentSession.session_id` / `service_session_id` | Inner agent state and optional downstream service continuation; neither identifies the Foundry sandbox. |
| Workflow checkpoint ID | Inner workflow state within a checkpoint context, not a Foundry session ID. |

The default hosted MAF session and checkpoint stores use a `v2` namespace
derived from the hashed platform identity, with `user_isolation=True` and an explicit
platform `call_id` on each item operation. Checkpoint context IDs are hashed as well.
The same user in two hosted sandboxes cannot read the other's default MAF state.
Locally, the existing single-user store names and file-based fallback remain unchanged;
direct store constructors without a trusted `scope` also retain their existing local
behavior. Applications that supply custom store providers must implement equivalent
hosted user and sandbox isolation.

**Existing hosted state is not migrated.** The default stores never fall back to
legacy unscoped `agent_sessions`, `invocation_sessions`,
`checkpoints/<context_id>`, or `function_approvals` data: an old MAF session,
workflow checkpoint, or pending approval cannot be resumed through the new
default hosted stores. Start a fresh Responses conversation rather than reusing
an old `previous_response_id` or conversation ID; Invocations starts with an
empty MAF session in its scoped store. The separate AgentServer response store
is not migrated by this change. Recovering old state requires a separately
designed migration that verifies the original user's and sandbox's ownership;
reading unscoped data by user alone is not safe.

### Agent Sessions

`ResponsesHostServer` and `InvocationsHostServer` persist the Agent Framework `AgentSession`
durably. By default they use `FoundryAgentSessionStore`, backed by Foundry storage when hosted
and file-based storage locally. Both agent hosts use the `agent_sessions` logical store by default.
Responses keys are response and conversation IDs. `InvocationsHostServer` prefixes its keys with
`invocations/` when it uses its own default provider, so a Responses conversation and an Invocations
session with the same ID are different items. `AgentSession.session_id` does not carry the prefix.

The prefix applies only to the default provider that `InvocationsHostServer` creates. With a provider that
you pass in `agent_session_store_provider`, the host writes unprefixed keys, so sessions that an application
already stored stay readable. If you give one provider, or two providers with one store name, to a Responses
host and an Invocations host, their keys share one namespace: use different store names. The pre-RC
`InvocationsHostServer` used the default store `invocation_sessions` with unprefixed keys. To keep reading
those sessions, pass `AgentSessionStoreProvider(store_name="invocation_sessions")`.

Each stored agent turn saves a snapshot under its **own** outer `response.id`. For a named `conversation`, a
separate mutable conversation-head key is also updated. Loaded MAF sessions use PR1's ETag condition for that key:
a competing turn that advanced the head causes a visible conflict rather than a stale overwrite. In
`"host_managed"` mode this check happens at commit, so a losing turn in another process has already run its agent
and tools. In one process the host rejects a second request on a busy named conversation before it runs; see
[One turn at a time](#one-turn-at-a-time). A superseded
steered turn saves its response snapshot but skips the head update. In `"inference_service"` or `"agent_managed"` history mode, a
stored named-conversation turn first claims that head with a conditional write *before* calling the inner agent.
Another request that read the old head loses the CAS; one that reads the claim fails with `invalid_prompt` before
touching the provider.
The claim is cleared when the winning turn successfully commits the new head. If a dispatched turn fails or is
cancelled, the claim remains: the provider may already have changed its thread, so start a new conversation
instead of retrying this one blindly. A recovered provider-background turn must still own the same claim.
The committed head also records its completing outer response ID. If a crash occurs after the head write but before
outer completion, that response can recover its saved final output without reclaiming or rewriting the head.
A different in-flight claim or completing response is not accepted as ownership.
When continuing by `previous_response_id`, the prior response is claimed with a conditional write **after**
the input is validated, so an invalid approval response does not consume a usable parent. A second branch
cannot reuse the same downstream service thread; attempting to fork a named service conversation is also rejected.
New hosted keys are created only if absent. Custom store providers must provide equivalent scoped conditional
writes for concurrent turns, including the pre-dispatch claim. Local callers can still upsert directly without
first loading a session.

A session store reports a lost conditional write by raising `AgentSessionConflictError` from `set`. The default
store does this. A custom `SessionStore` must raise the same class; both agent hosts recognize it by type and
return their conflict result with the host's own text. A store built directly on `FoundryStateStore` can also
let the Foundry storage conflict propagate. Every other exception from `set`, also a `RuntimeError` with the
same text, is a storage failure and returns a server error.

A response ID identifies one session snapshot. The AgentServer SDK rejects a second `POST /responses` with the
same caller-supplied response ID (`x-agent-response-id`) while the first execution or its replay is retained. After
that, the host checks the session store before running the agent: a stored request whose response ID already has
a snapshot fails without invoking the agent or its tools, and the existing session snapshot is kept. Custom session
stores must return the existing snapshot from `get` for this check to work. The check costs one additional session
read per stored request. It cannot stop the AgentServer Responses SDK from recording the failed duplicate in the response store under
the same ID, so do not reuse response IDs.

#### Branching and failed turns

In the default `"host_managed"` history mode, every stored response keeps its own session snapshot. To branch a
conversation, send a new turn with only `previous_response_id` set to an earlier response. The branch sees the
history up to that response and nothing after it. It does not change the named conversation: later turns that use
`conversation` continue from the conversation head and do not see the branch. Each branch is a separate response
chain; there is no API to list, rename, or merge branches. Services that keep their own thread
(`"inference_service"`) still allow only one child per response and reject forks of a named conversation.

The AgentServer SDK currently stores the input of a failed turn in the conversation history
([Azure/azure-sdk-for-python#48929](https://github.com/Azure/azure-sdk-for-python/issues/48929)). The host does not
replay those items: it tracks the committed history boundary in the session snapshot, skips items written after it
by failed turns, and applies `max_history_items` to the committed items only. The failed items still exist in the
response store, so clients that read conversation items directly can see them until the AgentServer SDK fix ships.

If the host pauses for OAuth consent before the agent runs, the pending input is not part of model history.
After granting consent, resend any input the agent should process. Host-managed history only replays prior
agent output that the response store can verify. The host reads each response that contributed output to the
selected history once per request. Use `max_history_items` to limit the history window.

See the [custom storage provider sample](../../samples/04-hosting/foundry-hosted-agents/responses/custom_storage/)
for an example that uses an in-memory session store locally and Azure Cosmos DB when hosted.

Native Responses refusal parts are stored as text carrying
`additional_properties["model_output_kind"] == "refusal"` and emitted as
`response.refusal.*` events when streamed back to clients.

`InvocationsHostServer` restores sessions from its configured store. When hosted, `AgentSession.session_id` is an
opaque composite identifier that preserves the boundaries between the platform session ID
and user ID. Consumers must use it as a whole and must not parse it or depend on its internal
representation. Repeated requests for the same identifier pair restore the saved session.
Locally, the platform session ID is used unchanged.

Both hosts accept `agent_session_store_provider` to select a `StoreProvider[SessionStore]`.
Session state must support `AgentSession` serialization. Use `register_state_type()` codecs for
custom types; unsupported live objects fail during persistence. Restored sessions preserve
state, not Python object identity. New default stores expire saved sessions 30 days after
their last write; an invocation after expiry starts a fresh session.
Existing stores retain their creation-time settings, and custom providers own their retention
policies.

When hosted, `AgentSessionStoreProvider` reuses up to 256 resolved Foundry storage clients across requests instead
of resolving the store on every read and write. These clients share one credential and one HTTP connection pool
owned by the provider. Request identity is still read from each request. Additional scopes beyond the retained
cache limit and local stores use a store per operation. This bounds retained cache entries, not total concurrent
operations. The provider cache is bound to the event loop where it is first used; close a caller-owned provider
on that same loop. Hosts close their default provider at shutdown; if you pass your own `AgentSessionStoreProvider`,
call `await provider.aclose()` when you no longer need it. Closing cancels pending store resolutions, waits for
active cached operations to finish, and later operations open and close a store per operation.

Default hosted stores reject stale ETag and duplicate-create writes for
overlapping turns instead of overwriting a newer MAF session. This does not
provide transactions or exactly-once execution for agent/tool side effects;
applications still need to coordinate overlapping requests. Independent local
applications should use separate state roots or store providers.

### Workflow checkpoints

`ResponsesWorkflowHostServer` and `InvocationsWorkflowHostServer` persist native workflow checkpoints.
By default, they use the `FoundryCheckpointStore`, backed by Foundry storage when hosted and file-based storage
locally. Stored checkpoints are scoped under `checkpoints`.

Each turn writes one workflow record and at least two checkpoints. `reclaim_superseded_state` on both workflow
hosts selects what happens to the state of earlier turns:

| | `False` (default) | `True` |
| --- | --- | --- |
| Stored state | Every turn's record and checkpoints stay until the store's expiry (30 days after the last write for the default stores). | The current turn and the turn that it continued from. A turn deletes older records and checkpoints when it claims the workflow. |
| Storage growth | Grows with each turn. An Invocations sandbox has one lineage, so its state grows for the life of the sandbox. | Bounded. |
| Retry of an earlier Invocations call ID | Replays the stored output of any earlier turn. | Replays the current turn and the turn before it. An older call ID starts normal turn validation. |
| Continuation from an earlier response (Responses) | Fails with `invalid_prompt`: the continuation is stale or forked. | Fails with `invalid_prompt`: the previous response has no completed checkpoint. |
| Recovery of a completed background response (Responses) | Returns the stored output while the record exists. | Fails once two later turns have claimed the workflow. |
| Cost | None. | Each claim lists the stored checkpoints of the lineage and deletes the superseded ones. The default checkpoint store reads every checkpoint to list them. |
| `GET /responses/{id}` | Not affected: the response store is separate. | Not affected. |
| Custom checkpoint store | Owns its retention. | Must support `delete`. |

Reclaim lags one turn on purpose. A request from another process that read the workflow head just before a
claim still finds the turn that it continues from, so it loses with a conflict and not with a storage error.
A failed deletion is logged and a later claim tries again; it never changes a committed result.

Each workflow record also stores a copy of the turn's output. `max_stored_output_bytes` (4 MiB by default)
limits that copy on both workflow hosts. The limit never fails a turn that can still finish: the caller of
the request receives the full output, and the workflow state advances.

| | `InvocationsWorkflowHostServer` | `ResponsesWorkflowHostServer` |
| --- | --- | --- |
| What the copy is for | A retry of the same call ID replays it without running the workflow again. | Background recovery continues from it. `GET /responses/{id}` reads the separate response store, which this setting does not limit. |
| What the limit counts | The UTF-8 size of the stored `output` and `request_info` frames. Adjacent frames that only append plain text to one message of one executor are stored as one frame, so a long streamed answer is one frame and not one frame for each model update. A replay returns the stored frames. | The UTF-8 size of the response snapshot that is paired with each checkpoint. It holds output items, never stream deltas. |
| Past the limit | The host stores no output for the turn. When the turn paused, it still stores the `request_info` frames and the frames after them, so a retry returns the request IDs to answer. A retry of a turn without stored frames gets HTTP 409 `replay_unavailable`; the turn itself completed, so continue with the next turn. | The record keeps the response ID and the host's internal metadata, without output. Recovery of that response then fails with `server_error`. A turn that had completed stays committed and later turns continue from it. A turn that had not completed blocks its lineage, as any failed turn does. |

One case does fail a turn on the Invocations host. Frames from the first `request_info` of a turn on are held
back until the turn is committed, so that an emitted request ID always refers to durable state. The host must
keep those frames in memory. When they pass the limit on their own, the turn fails with HTTP 500
`invalid_workflow_output`. The held frames are sent merged, in the stored form. The agent hosts have no such
setting: the Invocations agent host stores no output, and the Responses agent host stores output only in the
response store.

### Function approvals

The native agent tracks pending approvals, validates decisions, and consumes them
in its `AgentSession`. Hosting persists and restores the complete native session
through `agent_session_store_provider`; it does not maintain a second approval store.
An approval reply must continue the issuing session through `previous_response_id`
or a named conversation. The wire approval ID alone does not establish authority.
`InvocationsHostServer` applies the same rules to the session of its sandbox; its wire shape is described in
[Pauses](#pauses-approvals-oauth-consent-and-tools-that-the-caller-runs).

Custom agents must establish matching native pending state by the end of a run
that emits an approval request and emit every newly pending, unqueued approval in
the batch. Hosting rejects unmatched, unrecorded, or omitted approvals before
publishing any approval item; it does not register approvals on an agent's behalf.
When `ToolApprovalMiddleware` queues approvals, the agent host issues the visible
approval first and issues each queued approval in a later response after the
previous decision.

AgentServer requires its own wire-ID format. The adapter stores native-ID, session-ID,
and occurrence correlation in the response item's internal metadata, which the AgentServer Responses SDK
removes from client-facing responses. The occurrence is recorded in the existing
native pending request snapshot. Hosting resolves the wire metadata through the
scoped response provider, independently of model-history limits, then delegates
binding and consumption to Core. Native workflow authority remains in its exact checkpoint.

**An approved call can run more than once.** The hosts do not guarantee that an approved function runs
exactly once. See [Forks, the conversation lock and repeated side effects](#forks-the-conversation-lock-and-repeated-side-effects).

**Continuation batches (#9530):** `ResponsesHostServer` requires one decision for
every unanswered MCP approval already issued to the client. A complete batch may
mix approvals and rejections. Middleware-queued approvals are issued one at a time,
so clients answer the current issued batch before continuing with the next
approval. Missing, duplicate, unknown, stale, or mismatched decisions fail before
the agent runs, without changing the pending session. Do not combine an approval
reply with a new user message. With a `parse_input` that accepts tool results, a batch
may include `function_call_output` items for calls that the caller runs; partial
function-output continuations without approval replies retain their existing
agent-host behavior. `ResponsesWorkflowHostServer`
requires the complete pending workflow batch, including MCP approvals and function
outputs. Native Invocations workflows also require their complete pending reply batch.

Clients must send all decisions in the currently issued MCP batch together. After
each response, they must check for another approval request before continuing.
**Partial approval replies (#9537):** the AgentServer Responses SDK does not expose a public preflight hook
or request context before response creation. The hosts therefore cannot safely return
HTTP 400 for an incomplete or invalid MCP approval batch before streaming. These
invalid continuations fail after `response.created` with `error.code="invalid_prompt"`
and do not dispatch the agent or consume pending approval state. HTTP 400 preflight
requires an upstream public AgentServer SDK API.
Pre-execution approval gating is unchanged; eager execution is separate vNext work tracked by #10334.
The workflow-as-agent adapter is no longer hosted; native workflows follow the workflow rules above.

**Decision records (#10019):** when the agent host consumes approval replies, it appends a
record to private session state, saved with the same guarded session write. Each record holds
the approver's platform user ID (from the request identity headers, never from run state), the
caller-facing and native approval IDs, the function call ID and name, a SHA-256 of the canonical
arguments, the decision, any reason, and a UTC timestamp. Only the last 100 records are kept.
Native workflows and `InvocationsHostServer` do not write decision records.

**MCP call identity (#8418):** when a hosted `mcp_call` answers an approval this host issued,
its `approval_request_id` is the caller-facing approval ID, including in stored history. The
field is omitted when the mapping is unavailable.

Remove `function_approval_store_provider` and imports of `FunctionApprovalStore`,
`FoundryFunctionApprovalStore`, and `FunctionApprovalStoreProvider` when upgrading.
Old approval-store records and wire approvals emitted before occurrence correlation
are not migrated. Start a fresh conversation rather than resuming those approvals.

Approval output waits for native finalization, and the session is saved before
an approval request is published. This preserves Core's existing session-level
guarantees, not durable single-consumption across
concurrent workers or independently restored old snapshots. Stronger session-store
coordination is separate work.

#### Forks, the conversation lock and repeated side effects

Response chaining with `previous_response_id` can continue from any valid earlier response. This is intended. The
Responses protocol gives no reason to forbid a fork, also not at an approval boundary. A continuation never changes
the earlier response or its stored state: the host does not mark a response as used, because other branches can
depend on it. Two continuations from the same response can therefore carry the same approval, and the approved
function can run in both. Only the same user in the same sandbox can do this.

When a developer enables response chaining, the developer accepts this risk. These mechanisms limit it; none of them
makes a function run exactly once:

- **The conversation lock.** The lock in [One turn at a time](#one-turn-at-a-time) serializes overlapping turns of
  one named `conversation` or one Invocations session in one process. It does not reject a later turn that sends
  the same decision again, it does not check `previous_response_id` chains, and it covers one process only.
- **The conditional write of a conversation head.** A named `conversation` advances its head with a conditional
  write, so only one of two competing turns is committed. With `history_source="host_managed"` that check is at
  commit, so the losing turn has already run its agent and tools.
- **The workflow host's continuation checks.** `ResponsesWorkflowHostServer` keeps one workflow head for each
  response chain or conversation. It rejects a stale or forked continuation with `invalid_prompt` before the
  workflow runs. `InvocationsWorkflowHostServer` keeps one lineage for each session and accepts replies only for
  the requests that are pending in its current checkpoint.

An agent that requires approval inside a workflow has more limits:

- The pending approval is part of the workflow checkpoint, not of an `AgentSession`. The agent-host rules in this
  section (session snapshots, decision records, forks from `previous_response_id`) do not apply to it.
- A recovered background response continues from the last saved checkpoint. An approved function that ran after
  that checkpoint runs again. See [What runs again on recovery](#what-runs-again-on-recovery).
- The workflow host cannot tell whether an approved function finished when the process stopped during the turn.

On the agent hosts, a function stays pending until its turn completes and the host saves the session. If the host
stops while the approved function runs, a retry can run it again.

Make functions with side effects idempotent, or deduplicate them in the application, for example with the approval
ID or the function call ID. To prevent forks in the agent host, continue with a named `conversation` instead of
`previous_response_id`.

## Invocations agent requests and wire compatibility

By default, `POST /invocations` accepts `{"messages": "Hi", "stream": false}`. `messages` is a string, a serialized
MAF `Message` or `Content` object, or a non-empty list of them. To answer approval requests, send `responses`
instead of `messages`; see [Pauses](#pauses-approvals-oauth-consent-and-tools-that-the-caller-runs). Other keys are
not used as run options; the
`extra_fields` policy reports them (`"warn"` default, `"ignore"` or `"error"`). Invocations does not support
background execution, so `background: true` is rejected. A `RawAgent` must not set `background=True` in
`default_options`; `background=False` remains valid.

Applications can supply a sync or async `parse_input(request)` that returns
`ParsedHostedAgentRequest(messages, options, stream)`, the same type used by the Responses host, to accept their own
JSON shape and explicit run options. A **copy** of the options is used for this turn without changing the agent's
`default_options`. The parser owns the options it returns: the host checks that they are a string-keyed
mapping and rejects `background=True`, as `ResponsesHostServer` does for a request that is not a background
request. The host cannot poll a provider-background job, so such a request fails with HTTP 500
`request_preparation_failed` before the agent runs. The host forwards every other option without inspecting keys
or `extra_body` contents. Agents that cannot accept runtime
options fail when run; streaming failures are reported in an SSE `error` event. Raise `InvalidHostedRequest` to
report a client input error; other parser exceptions are internal failures.

### Pauses: approvals, OAuth consent and tools that the caller runs

The agent can pause a turn to ask the caller for something. A pause is HTTP 200 and carries `request_info`
frames, the frame that `InvocationsWorkflowHostServer` uses, without `source_executor_id`:

- Non-streaming: `{"response": "<text so far>", "requests": [<frame>, ...]}`. `requests` is present only
  when the agent paused, so a turn without a pause keeps the body `{"response": "..."}`.
- Streaming: text deltas stay live. One `event: request_info` for each frame follows after the session is saved,
  directly before `done`. If the session cannot be saved, the host sends an `error` event and no frame.

| The agent asks for | Frame | What the caller does |
| --- | --- | --- |
| Approval of a tool call | `{"type": "request_info", "request_id": "apr_...", "data": {"type": "function_approval_request", "id": "apr_...", "function_call": {...}}}` | Shows `data.function_call` to the user and replies with the decision. |
| OAuth consent | `{"type": "request_info", "data": {"type": "oauth_consent_request", "consent_link": "https://..."}}`. There is no `request_id`, because consent takes no reply. | Sends the user to `consent_link`. After consent, sends the next turn as a new message. |
| A tool that the caller runs | `{"type": "request_info", "request_id": "<call ID>", "data": {"type": "function_call", "call_id": "<call ID>", "name": "...", "arguments": "..."}}` | Runs the tool and returns the result through `parse_input`. |

The default body for approval decisions is `responses`, keyed by `request_id`. It cannot be combined with
`messages`:

```json
{"responses": {"apr_59e4b16ef564fee4f18cf128af0e2860": {"approved": true}}, "stream": false}
```

A custom `parse_input` returns each decision as `function_approval_response` content in `messages`, with `id`
set to the `request_id`. When the caller sends the frame's `data` back, this is
`Content.from_dict(data).to_function_approval_response(approved)`. The host reads only the `id` and the
decision from that content. It takes the function call from the session, so a caller cannot change the call
that it approves.

The host checks a reply before the agent runs, and a reply that it rejects changes nothing (HTTP 409
`invalid_agent_turn`, see [Request failures](#request-failures)):

- A `request_id` is opaque and names one issued request. The ID of an earlier request cannot approve a later
  one, also when the model reuses its call ID.
- Answer the complete batch that was issued: one decision for each pending approval, without duplicates or
  unknown IDs. A batch may mix approvals and rejections.
- Do not combine decisions with new input. The result of a tool that the caller runs is not new input: when
  one batch asks for an approval and for such a tool, send the decision and the result together.
- A tool result cannot answer a call that waits for approval: the caller sends the decision, and the host runs
  the tool.

A turn that leaves issued approvals pending, for example a reply to only a part of a batch, sends their frames
again with the same request IDs.

A tool that the caller runs needs `parse_input`, as on `ResponsesHostServer`: the default body cannot carry a
tool result. Without a parser, a turn in which the agent asks the caller to run a tool fails with HTTP 500
`invalid_agent_output` and a message that names `parse_input`. A consent link must be on the host's
[allowlist](#oauth-consent-origin-allowlist); another link fails the turn with the same code. A consent error
that the Foundry gateway reports when the host opens a factory's agent, or when the agent runs, becomes consent
frames too.

Known limits. The Invocations protocol has no route that returns a stored result, so a caller that loses a
pause response sees the pending approval requests again only with its next turn, and the request of a tool that
the caller runs is not sent again. The session is saved also when a run fails, so "changes nothing" holds for a
turn that the host rejects before the run. A turn whose requests the host cannot send (HTTP 500
`invalid_agent_output`) is not recorded in the session either, so the session does not wait for an answer that
no caller can give; tools that already ran in that turn are not undone. The host writes no
[decision records](#function-approvals), and an approved call can run more than once under the conditions
described there.

### Output and errors

Non-streaming success is JSON `{"response": "..."}`. Streaming success is real SSE
`event: delta` with `{"text": "..."}`, followed by `event: done` with the platform sandbox `session_id`.
Text replacement snapshots emit only the suffix not already streamed; identical snapshots emit no extra delta.
A snapshot that rewrites or removes already-streamed text fails with an SSE `error`, since deltas cannot retract text.
The `done` event is sent only after the final MAF `ResponseStream` is finalized and the session is persisted.
Every failure carries one error object, `{"message", "code", "status"}`: in a JSON body as `{"error": {...}}`, or
as the data of an SSE `error` event once the stream started. Client validation errors are HTTP 400
`invalid_request`. Provider errors are logged and replaced by fixed text with HTTP 500 `invocation_failed`; a
cross-process ETag conflict is HTTP 409 `session_conflict`. [Request failures](#request-failures) lists every
class. A stream may emit deltas before an error. The host runs one turn at a time for a session in one
process and rejects a second request with HTTP 400 `conversation_locked`; see
[One turn at a time](#one-turn-at-a-time). A CAS conflict can still follow external tool effects in separate
processes; the host does not guarantee exactly-once execution. See the
[Invocations agent/parser example](../../samples/04-hosting/foundry-hosted-agents/invocations/basic/).

## Native Invocations workflows

Host a native workflow with an explicit application parser rather than wrapping it
with `workflow.as_agent()`, which agent hosts reject (see
[Migrate `WorkflowAgent` hosting](#migrate-workflowagent-hosting)):

```python
from agent_framework_foundry_hosting import CheckpointStoreProvider, InvocationsWorkflowHostServer

server = InvocationsWorkflowHostServer(
    workflow=build_workflow,
    parse_input=parse_input,
    checkpoint_store_provider=CheckpointStoreProvider(
        allowed_checkpoint_types=["my_app:Ticket", "my_app:TicketState"]
    ),
)
```

The sync/async parser receives the raw Starlette `Request` and must return either
`WorkflowTurn(input=typed_input, stream=...)` or
`WorkflowTurn(responses={request_id: typed_reply, ...}, stream=...)`. There is no
default workflow JSON schema. Validate your application input and reply types,
including duplicate fields or decisions, in the parser; the host additionally
validates the entire reply batch against its exact pending checkpoint.

A sync/async `build_workflow(request)` factory returns a **built**, fresh `Workflow`,
with stable name, executor IDs and graph identity. Build fresh executors, agents,
clients, providers and tools for each request; allocation must not execute tools or
workflow side effects. Both hosted and local workflows require a factory; built instances
are rejected at construction. Factory-owned agents are entered and
closed per turn. The host enters them after it has validated the turn and directly
before it claims the workflow, so an agent that fails to open returns HTTP 500 for
that request only and does not block the sandbox. Applications must explicitly own external credentials/providers
through their resource-managing agent subclasses. Do not configure another
checkpoint store on `WorkflowBuilder` or share mutable graphs between requests.

Native `AgentExecutor` graphs support `Agent` and constrained bare `RawAgent`.
For `Agent`, hosting applies options through a request-owned agent middleware
policy, disables inner service storage and preserves the developer's defaults.
A bare `RawAgent` must come from a validated fresh factory with a client declaring
its storage capability. A storing raw client requires explicit factory default
`store=False`; requested model overrides must already be materialized and matched
in that fresh agent's defaults. Unsafe/custom agents, mismatched overrides and
unexpected downstream continuation are rejected before successful output or
commit. The host never forwards duplicate `options=` through client kwargs, and
caller JSON cannot assert factory ownership.

The Responses protocol defines continuation: a request names a `previous_response_id`
or a `conversation`, and `store=false` asks for a turn without stored state.
`ResponsesWorkflowHostServer` therefore keeps one workflow lineage for each response
chain or conversation, and honors `store=false`. The Invocations protocol defines no
continuation: the host receives a sandbox session ID and nothing else. This host
therefore keeps exactly one lineage for each trusted user and sandbox session, and it
stores every turn. An application that needs several independent workflow instances
for one user uses one sandbox session for each, or keeps them apart in its own
workflow state. A turn without stored state is not available on this host.

The workflow uses one fixed Invocations lineage inside the trusted user and
platform sandbox scope. Later turns restore the **exact** committed checkpoint,
not a workflow name's unrelated latest checkpoint. Graph changes, stale writers,
forged/cross-scope/replayed decisions and duplicate authority fail before
executor/response-handler dispatch. Reply with the complete pending batch:
partial, unallowlisted, or invalid batches do not claim or consume any usable
authority, so the complete valid batch can be retried. Native factories
and explicit `client_kwargs`/`function_invocation_kwargs` keep their existing
purposes; they do not introduce arbitrary entry-state or per-executor run-option
APIs. Host-controlled identity, storage and execution controls cannot be supplied
as caller generation settings. The host does not pass the platform identity to tools as
runtime kwargs, because MCP tools forward every runtime kwarg whose name their server
declares. Tools read the trusted user and call IDs from
`azure.ai.agentserver.core.get_request_context()`.

Non-streaming responses are JSON `{"output": [...]}` containing typed `output` and
`request_info` event objects. JSON primitives, dataclasses, Pydantic models and
framework `Message`, `Content` and response values retain their supported encoding.
`date` and `datetime` values are written as ISO 8601 text, the same text that
`ResponsesWorkflowHostServer` writes.
All nested mappings, including mappings returned by model/dataclass/framework
serializers, require string keys before JSON conversion so key coercion cannot
silently collide. Private provider continuation tokens are omitted;
unsupported/nonfinite/circular values fail explicitly. Streaming emits framed
`output`/`request_info` SSE,
then `done` with the **sandbox** `session_id`. Live output is provisional until
`done`; pending authority and following frames are buffered until the exact cursor
is conditionally committed. The stored copy of a turn's output is limited by
`max_stored_output_bytes`; see [Workflow checkpoints](#workflow-checkpoints) for what
it counts and what happens past it. A conflict,
encoding failure, execution failure or
interruption cannot emit successful completion; [Request failures](#request-failures)
lists the status and code of each. Failed claimed turns are blocked
to avoid replaying uncertain effects; start a new sandbox instead of blindly
retrying non-idempotent work. Checkpoints do not provide exactly-once tool effects.
If a connection drops after commit, retrying the same trusted user/sandbox/call ID
replays that response's complete stored snapshot without executing the workflow or
replacing its head. A different call ID starts normal turn validation and cannot
retrieve that snapshot.
Local callers also use a request-aware factory, including one-shot non-pausing
runs. Each request receives a fresh graph; a continuation restores and consumes
its durable reply from the exact scoped checkpoint.
The host keeps the records and checkpoints of earlier turns until the store's
expiry. Set `reclaim_superseded_state=True` to delete them as the workflow
advances; [Workflow checkpoints](#workflow-checkpoints) lists what each value
costs. Custom checkpoint providers own their conditional delete and retention
behavior.

The existing Invocations sandbox-routing and trusted user/call requirements apply,
including the verified `agent_session_id` query alternative when the platform
does not configure `FOUNDRY_AGENT_SESSION_ID`. Body/header IDs cannot establish
sandbox routing or select private checkpoints. The agent path still uses its
session store, existing hooks/defaults and JSON/`delta` SSE
contract. Agent-only `extra_fields` and
`agent_session_store_provider` are rejected for native workflows rather than
silently reinterpreted.

See the [typed Ticket/review example](../../samples/04-hosting/foundry-hosted-agents/invocations/basic/README.md#native-workflow-with-typed-tickets)
for the parser, stable graph, checkpoint type allowlist, pending replies,
JSON/SSE and local/hosted migration guidance.
