---
status: proposed
date: 2026-11-10
deciders: ["@eavanvalkenburg"]
---

# Python Foundry hosting contracts

In this ADR, **AgentServer SDK** refers to `azure-ai-agentserver-core`,
`azure-ai-agentserver-responses`, and `azure-ai-agentserver-invocations`.
**OpenAI Python SDK** refers to the `openai` package.

## Context and Problem Statement

Foundry agent and native workflow hosting have different construction and state-ownership contracts.
A combined constructor exposes settings that apply to only one execution model and makes required
workflow inputs appear optional. Hosting also spans several distinct concerns: caller-visible
persistence, agent history, workflow checkpoints, downstream inference storage, background execution,
and recovery.

The public API must make these boundaries explicit without duplicating protocol engines or implying
stronger persistence and execution guarantees than the underlying systems provide.

## Decision Drivers

- Make required inputs and state ownership visible in public signatures.
- Resolve identity-dependent resources from trusted request context.
- Treat caller-supplied transcript content, links, and endpoints as untrusted unless the developer opts in.
- Isolate workflow execution state without cloning graphs or redesigning Core.
- Use consistent terminology while preserving protocol-specific request contracts.
- Expose supported configuration rather than the upstream AgentServer SDK's entire options surface.

## Considered Options

- Separate agent and workflow hosts: explicit contracts, at the cost of more public entry points.
- One host with typed configuration groups: fewer entry points, but extra configuration layers.
- One flat constructor: fewer types, but conditional requirements and invalid setting combinations.

## Decision Outcome

Choose separate agent and native workflow hosts. Share protocol internals, but keep construction,
configuration, and state ownership specific to each execution model.

The decisions below define the intended hosting contracts, not the implementation status of each feature.

### Host boundaries

Use `ResponsesHostServer` and `InvocationsHostServer` for agents, and
`ResponsesWorkflowHostServer` and `InvocationsWorkflowHostServer` for native workflows.
Agent hosts reject `WorkflowAgent`; workflow hosts require a factory returning a native `Workflow`.
Do not silently unwrap agents, migrate their state, or retain a combined-host compatibility shim.

Workflow hosts expose checkpoint storage rather than agent-session storage or agent history settings.
Both Invocations hosts inherit directly from the AgentServer SDK host and own their mode-specific construction,
parsing, state, and execution. Do not retain a private combined host or replace it with a mode-switching
base or mixin. Share small identity, wire, and streaming-cleanup helpers rather than duplicating protocol
logic. Group each protocol into agent, workflow, and shared modules,
with cross-protocol request contracts and factory resolution in a central shared module.

Keep all hosts in one package. Responses is the initial stable-surface target; Invocations and Toolbox
remain experimental. Separate classes do not require separate distribution packages.

### Request adaptation and construction

Use `parse_input` for custom input adaptation across both protocols. Agent parsers on both protocols return
the shared `ParsedHostedAgentRequest(messages, options, stream, background)`; workflow parsers return `WorkflowTurn`
containing either typed start input or complete pending replies.
Parsing does not replace the host's checkpoint and pending-authority validation.
Default agent parsers consume only the input and host-owned protocol fields; other request fields are never
forwarded implicitly as run options. An `extra_fields` policy (`warn` by default, `ignore`, or `error`)
reports them. Explicit run options come only from a custom parser's `ParsedHostedAgentRequest.options` (agents) or
`WorkflowTurn.client_kwargs` (workflows); there is no separate option hook.
Default agent parsers accept only input a user may author. The Responses default accepts user-role messages and
approval replies; the Invocations default accepts user-role text. Other roles and item types (`system`, `developer`,
`assistant`, tool calls, call outputs, reasoning, item references) are rejected with HTTP 400 before a response is
created or stored.
"Call output" is Responses protocol terminology for the result of a tool call that the caller ran: a
`function_call_output` or `computer_call_output` item, which the host translates to Agent Framework `*_result` content
(`function_result` or `computer_tool_result`) in a `tool` role message. The default rejects call outputs because the
host cannot tell a call that the agent handed to the caller from a call that the host runs itself and that an earlier
turn, for example a failed one, left without a result; binding a call output to an unanswered call in the transcript
accepts both. A host whose agent has caller-run tools (declaration-only or user-input function tools, computer use,
caller-defined tools) therefore supplies `parse_input` and accepts tool results there, which makes that ambiguity an
explicit developer decision. With a parser the host does not bind a tool result to the transcript. Without one, a turn
in which the agent asks the caller to run a tool fails with an error that names `parse_input`, because the caller could
never return the result.
In both parser modes approvals stay host authority: the caller sends the decision and the host runs the tool. A tool
result for a call that waits for approval fails the request before the agent is resolved or a session is saved, for
every history source, because pending approvals live in the native session; no later turn can continue from the
rejected response.
The AgentServer Responses SDK also stores the input of a turn that the host fails later, so host-managed history
replays stored caller input only when the selected parser accepted it.
For named conversations, failed turns are excluded using the last committed session head, including after a later
successful retry or a continuation from that response ID; the history limit applies after this exclusion.
Host output is identified by the `response_id` the AgentServer Responses SDK records on output items. There is no host switch that widens this policy: a developer who wants more converts
the input in `parse_input`, where `ResponsesRequest.get_input_messages()` remains the unfiltered standard conversion.
File IDs and URLs inside user messages pass to the model provider unchanged; filtering them is also a parser concern.
Use `ResponsesRequest` for the Responses wrapper, including factory inputs.
Resolve AgentServer Responses SDK input references asynchronously before invoking a factory or parser. The wrapper's current-turn
input and workflow-reply helpers then perform no I/O and are synchronous. Preserve a copied wire payload in
`raw_request` and expose normalized `ChatOptions` through `options`, excluding only input and outer host controls.
Retain other caller settings, including model, instructions, tools, metadata, and provider-specific fields.
This view does not grant permission to forward them: parsers must select or validate the fields they permit.
Do not automatically collect unknown fields into `extra_body`. When a caller uses the OpenAI Python SDK's
`extra_body=` argument, the client merges its entries into the top-level HTTP JSON body before sending the request.
A raw HTTP caller can instead send a literal `extra_body` JSON field, which remains a dictionary in
`request.options`; the host does not automatically parse or forward it. A custom parser must select and validate
any values it passes to an inner client. Do not repack the whole request: an outbound `extra_body` can override
host storage controls.
Do not retain aliases for the former parser keywords or request-type name.

Agent hosts accept an instance or a sync/async factory. Agent and workflow factories on all four hosts
receive the request through one rule. A parameter named `request` that accepts a keyword receives it as
`factory(request=request)`. Otherwise the first positional parameter receives it as `factory(request)`; that
parameter has no default, or is `*args`. Additional parameters must have defaults; the factory may ignore the
request. Reject zero-argument factories, factories with only optional parameters that are not named `request`,
and implicit `**kwargs`-only factories rather than guessing which parameter represents request context.
Validate the signature before invocation and choose the call form from the signature alone. Never retry a
factory-body exception with a different call shape: that could duplicate side effects.

Responses agent factories receive trusted scope and current-turn input; Invocations agent factories
receive the Starlette `Request`. Keep the protocol-specific request types rather than forcing identical
factory signatures.

Use one order of parser and factory for each kind of host, on both protocols. Agent hosts call `parse_input`
and then the factory, so input that the parser rejects builds no agent. Workflow hosts call the factory, load
the stored workflow state, and then call `parse_input`. A workflow parser decodes replies against the pending
requests of the stored checkpoint, and the host needs the built workflow to load and check that checkpoint.
Loading the checkpoint without the workflow would split the state checks in two, so the workflow hosts accept
the cost instead: a request that the parser rejects has built a workflow and read the state. Nothing is
entered, claimed or run for it.

Native workflow factories are request-aware and must allocate fresh workflows, executors, agents,
clients, providers, and mutable tools. A new graph wrapper around shared executors is not isolation.
Reject known shared execution resources rather than cloning them. This guard cannot prove that arbitrary
application globals are isolated. Keep workflow names and executor IDs stable for checkpoint restoration.

Construct tool objects inside the workflow factory as the default. Module-level `@tool` decoration
constructs one shared wrapper with its own lifetime counters and any captured resources. The current
ownership guard rejects reused function-tool objects without attempting to infer function purity.
A function may be defined elsewhere and wrapped inside the factory, but developers remain responsible
for captured or externally shared state. Fresh wrappers do not clone that state or establish isolation.

Close factory-owned context-managed agents for the request, including failure and cancellation cleanup.
Applications own cleanup of other resources they create; caller-owned shared resources must not be closed.
State needed across requests belongs in supported stores, not request-owned instance fields.

### Failure reporting

Sort every failed request into one class on all four hosts, and report each class in one way for each protocol.
The class answers who must act. The caller corrects the request, or reloads the state and sends a fitting turn.
The developer or the operator handles everything else.

The Responses protocol has no handler-raised HTTP 400: the AgentServer Responses SDK creates the response
before the host runs. A Responses host therefore reports a failure as `response.failed` with a code, and uses
the codes of the OpenAI service: `invalid_prompt` for a caller mistake, `conversation_locked` for a turn that
lost to another request, `server_error` for the rest. The Invocations protocol defines no error body. An
Invocations host uses the HTTP status that RFC 9110 gives each class and one error object,
`{"message", "code", "status"}`: inside `{"error": {...}}` for a JSON body, which is the envelope that the
AgentServer SDK uses for its own errors, and as the data of an SSE `error` event after the stream started.

| Failure | Responses | Invocations |
| --- | --- | --- |
| Body is not JSON or not an object | HTTP 400 (SDK) | 400 `invalid_request` |
| Request rejected with `InvalidHostedRequest` (default policy, `parse_input`, factory) | `invalid_prompt`, message | 400 `invalid_request`, message |
| `parse_input` or factory raises another exception or returns the wrong type; setup does not permit the turn | `server_error` | 500 `request_preparation_failed` |
| Turn has a wrong type or option | `invalid_prompt`, reason | 400 `invalid_workflow_turn`, reason |
| Turn does not fit the stored state | `invalid_prompt`, reason | 409 `invalid_workflow_turn`, reason |
| A turn already runs in this process for the session or named conversation | HTTP 400 `conversation_locked` | 400 `conversation_locked` |
| Another request advanced the state first | `conversation_locked` | 409 `session_conflict` or `workflow_conflict` |
| Workflow lineage is blocked; a service-backed conversation carries an earlier turn's claim | `invalid_prompt` | 409 `workflow_blocked` |
| Output cannot be sent | `server_error` | 500 `invalid_workflow_output` |
| Agent, workflow or storage fails | `server_error` | 500 `invocation_failed` or `workflow_invocation_failed` |

Return only the message of an `InvalidHostedRequest` and host-authored text. Log every other exception and
replace its text, so that library exception text never reaches the caller. Classify by the place of the failure,
not by the type of a developer's exception: an exception from `parse_input` or a factory is wrapped before the
host maps it, so its type cannot select a caller-visible code. A `TypeError` or `ValueError` from a parser is
therefore an internal failure on every host; `InvalidHostedRequest` is the one way to reject input. The single
exception is an Invocations parser that lets a JSON decoding error escape: the parser reads the raw body itself,
so the host reports the caller's malformed body as 400 `invalid_request` with fixed text.

On the Responses workflow host, `invalid_prompt` and `conversation_locked` state that the stored workflow is
unchanged. Report them only after the turn's claim is released; when that write fails, report `server_error`.

Run one turn at a time for a session or a named conversation in one process, and reject a second request at
once with HTTP 400 `conversation_locked`. Do not make it wait. The AgentServer Responses SDK reads the
conversation history before it calls the host, so a turn that waited would run on history from before the
first turn ended. A wait also needs a limit, and a background turn can hold a conversation for a long time.
Rejecting is what the OpenAI service does, so its clients see a result that they know, and it needs no
setting. The key on
the Invocations hosts is the session. The key on the Responses hosts is the trusted user and the named
conversation: two requests from one `previous_response_id` are a legal fork on the agent host, and the workflow
host decides them at its claim. The Responses hosts check on the create route, before the SDK creates a
response; a request that passes the check at the same instant as another fails in the handler, before its agent
or workflow runs. A recovered response is never rejected, because it is the turn that was running. The check
covers one process only. The stores' conditional writes stay the authority across processes.

### Trust boundaries

Trusted request context exists only behind the Foundry platform, which authenticates callers, supplies the user,
call, and sandbox identity, and removes client copies of the identity headers. Hosted requests without that
identity fail closed, and default state is namespaced by user and sandbox.

Running a host outside Foundry is a single-developer, single-agent test mode on the developer's own machine.
It has no authentication, trusts client-supplied identity, does not partition agent sessions by user, and binds all
interfaces by default. Do not add code that makes this mode appear multi-user safe; document it as unsupported for
anything else.

Platform identity is not passed to tools as runtime kwargs. Core MCP tools forward every runtime kwarg whose name
the server declares, so tools read identity from the AgentServer request context instead.

`FoundryToolbox` sends the agent's Entra token and platform headers to its endpoint, so it requires an HTTPS
Foundry host unless the developer passes `allow_non_foundry_endpoint=True`. All four hosts relay OAuth consent
links, and only for origins on an allowlist that defaults to the known Foundry consent origins; a supplied list
replaces the default, and the default is exported so that it can be extended. A link outside the allowlist fails
the turn instead of reaching the caller.

A caller-supplied response ID is reserved by the AgentServer Responses SDK only while its execution or replay is retained. The agent
host therefore checks its session store for an existing snapshot before running the agent, so a reused ID fails
before any tool side effect rather than at the final create-if-absent write. The AgentServer Responses SDK may still record the failed
duplicate in the response store; preventing that needs an AgentServer SDK pre-creation hook.

Neither Foundry hosted agents nor the AgentServer SDK define a request-body limit, and hosting does not invent
one. Hosting enforces the Responses protocol's 50 MB per-file limit on inline file data.

### Persistence and history ownership

Regular agents continue through agent-session storage. Native workflows continue through their exact
scoped checkpoints, including pending-reply authority. Neither execution model converts the other's state.
Native workflow agents use checkpoint-owned history, not private inference-service continuation.

Keep three storage decisions distinct:

- The wire-level `store` flag controls caller-facing Responses persistence.
- The constructor's `response_store` selects the backend for that persistence.
- `history_source` selects who supplies prior messages to the model.

Use `history_source="host_managed"` by default, with `"agent_managed"` and `"inference_service"`
as explicit alternatives. `agent_managed` permits developer-owned history providers or downstream
service storage; it is not restricted to `HistoryProvider`. Remove the constructor `store=` alias,
including acceptance of `None`, without changing the wire flag or downstream storage controls.

Keep the workflow records and checkpoints of earlier turns by default on both workflow hosts, and let the
application opt in to deletion with `reclaim_superseded_state=True`. Kept state costs storage until the store's
expiry; deleted state ends the replay of an earlier Invocations call ID and the recovery of an earlier
completed Responses background response. Neither host can know which the application prefers, so the default
is the one that loses nothing. When reclaim is on, it lags one turn: a turn keeps the turn that it continued
from. A request from another process that read the workflow head before the claim then still finds that turn
and loses with a conflict, not with a storage error.

Limit the copy of a turn's output that a workflow record stores, with `max_stored_output_bytes` on both
workflow hosts. That copy serves replay of an Invocations call ID and recovery of a Responses background
response; it is a convenience, and the workflow state does not depend on it. Passing the limit therefore
leaves out the copy and never fails a turn that can finish. Count stored output, not stream deltas: the
Invocations host stores adjacent text-only updates of one message as one frame. Keep the pending
`request_info` frames past the limit, because a caller that lost the response needs their request IDs to
continue. Fail the turn only when the frames that must wait for the commit pass the limit, because the host
cannot hold an unbounded amount in memory.

The Invocations protocol defines no continuation and no `store` flag, so the Invocations workflow host keeps
one lineage for each trusted user and sandbox session and stores every turn. The Responses workflow host
follows its protocol: one lineage for each response chain or conversation, and no stored state for
`store=false`. This difference follows from the protocols and is documented, not removed.

### Background execution and recovery

Treat outer background execution, inner inference-service background execution, and recovery permission
as separate controls. Use `background_source="host_managed"` by default. Retain `"inference_service"`
for supported regular agents with inference-service history and outer-background passthrough.
Reject hidden provider background under an outer foreground request.

Outer workflow background must not enable background on constituent agents. Native inner provider
background is unsupported. Do not introduce a per-agent workflow-host background switch.
Recovery permission neither selects an execution mode nor guarantees exactly-once external side effects.

Recovery repeats different steps on the two Responses hosts, and that difference stays. The workflow host
restores the turn and its kwargs from the checkpoint and does not call `parse_input`: the replies of the turn
are no longer pending in that checkpoint, so a second parse could not decode them. The agent host stores no
parsed turn. It calls `parse_input` again, ignores the messages because the provider job holds the input, and
applies the options to each poll. Storing the parsed turn on the agent host would make the two hosts equal,
but it adds a stored copy of caller input and options to every background turn for a path that only
provider-background turns can take. Document the difference instead, and tell the parser through
`request.is_recovery`. Both factories run again on recovery.

### Supported host settings

Expose supported first-class settings and construct AgentServer SDK options internally, without another framework
options wrapper. Validate framework-owned settings and their applicability before side effects.
Remove variadic constructor `**kwargs` from all four public hosts. Unknown top-level names fail through
Python argument binding, including removed names supplied as `None`.

Expose `agent_server_kwargs: Mapping[str, Any] | None = None` as a separate, caller-owned AgentServer SDK boundary.
Expand its entries only into the upstream AgentServer SDK constructor, without inspecting, validating, filtering,
or mutating the contents. Let Python and the AgentServer SDK report invalid arguments and duplicate keyword
collisions; do not add a reserved-key blacklist or a custom merge policy. This does not remove validation
of framework parameters, caller model options, hooks, or execution policies.

| Setting | Contract |
| --- | --- |
| `log_level=None` | Available on all four hosts as `Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] \| None`, forwarded unchanged to the AgentServer SDK constructor. `None` preserves the AgentServer SDK default. |
| `max_history_items: int \| None = None` | `None` supplies no framework override and inherits the installed supported AgentServer SDK's default. Positive caps count prior history items and apply only to regular host-managed agent history. |
| `sse_keep_alive_interval_seconds: int \| None = None` | Available on all four framed-SSE hosts. Explicit values must be positive; zero and negative values are invalid. `None` inherits a positive `SSE_KEEPALIVE_INTERVAL`, otherwise disables heartbeats. No separate force-disable switch. |
| `shutdown_grace_period_seconds: int = 10` | Responses hosts. Shutdown waiting, not a per-request timeout. Also document the upstream reuse for DELETE waiting on response persistence. |
| `shutdown_grace_period_seconds: int \| None = None` | Invocations hosts. Forwarded to the AgentServer SDK constructor as `graceful_shutdown_timeout`. `None` supplies no override, so that adding the setting changes no deployed host's timeout. |
| `on_shutdown=None` | Available on all four hosts. Handlers registered with `shutdown_handler` are chained after it; none replaces host cleanup or an earlier handler. |
| `allowed_oauth_consent_origins=None` | Available on all four hosts. `None` allows the known Foundry consent origins; a sequence replaces them. |
| `reclaim_superseded_state: bool = False` | Both workflow hosts. `False` keeps the workflow state of earlier turns until the store's expiry; `True` deletes it, one turn late. |
| `max_stored_output_bytes: int = 4194304` | Both workflow hosts. Limits the copy of a turn's output in the workflow record. Passing it leaves out the copy and does not fail the turn. |
| `resilient_background: bool = False` | Permit recovery of eligible background work without selecting background execution. |

Protocol-specific settings stay on the hosts whose protocol defines them. `prefix`, `response_store`, and
`background_recovery` exist only on the Responses hosts: the AgentServer Invocations SDK serves fixed routes, the
Invocations protocol defines no response object and the hosts register no route that reads a stored result, and
the Invocations hosts have no background mode. `openapi_spec` exists only on the Invocations hosts.

Do not interpret a history limit of `None` as unlimited, map it to `-1`, or raise the dependency floor
to obtain a particular AgentServer SDK default. History caps do not limit tokens, turns, retention, or checkpoints.
Heartbeats are not model or request timeouts.

Configure inference defaults on agents and clients, not through host `default_model`. Do not expose
host span callbacks, server-version stamping, or steering settings. Retain framework observability
and keep steering disabled. Removing host defaults does not redefine caller-supplied request models
or other request-option precedence.

### Approvals and consent

The native agent owns approval tracking, pending snapshots, policy decisions, binding, consumption,
and execution in its `AgentSession`. Hosting persists the complete session rather than implementing a
second approval store or a Foundry-specific approval dictionary in session state.
Native workflow pending authority remains checkpoint-owned.

AgentServer's wire IDs differ from native approval IDs. Retain only transport correlation in the
response item's internal metadata; it is not executable authority. Correlate each wire item to the
session and to an occurrence token on the native pending request snapshot, even if a provider reuses
an identical call ID. The native session must still contain the matching pending request. Save that
session before publishing a resumable approval. Remove the separate approval-store configuration and
exports without silently migrating old pending work or wire records without occurrence correlation.

This migration preserves Core's existing session-level guarantees. Durable single-consumption across
workers and independently restored old snapshots requires separate native session-store coordination.
Do not implement that guarantee in a hosting-specific approval manager.
Until then, document that an approved function can run more than once: when a client switches between
a response chain and a conversation, continues from an older snapshot, or retries after the host stops
during dispatch and before the session is saved. A durable dispatched or outcome-unknown state is
tracked in #10650.

For #9530, both Responses hosts require complete MCP approval batches. The agent host validates all
unanswered approvals already issued to the client before agent initialization or dispatch and rejects
missing, duplicate, unknown, stale, or mismatched replies without changing pending approval state. A
complete batch may mix approvals and rejections but not new user messages. Approvals queued by
`ToolApprovalMiddleware` are issued one at a time; each response can reveal the next approval. Existing
agent-host partial `function_call_output` continuations remain supported for hosts that accept tool results
through `parse_input`. Native workflows require a complete batch of all pending replies.

Clients must submit every decision in the currently issued MCP batch together, then check the next
response for additional approvals. Retry an invalid batch against the original continuation.

Under #9537, the hosts validate approval batches in the request handler and fail invalid batches with
a terminal `response.failed` event using `invalid_prompt`. The AgentServer Responses SDK does not expose a public
preflight hook or request context before response creation, so the hosts cannot safely return HTTP 400
before streaming without relying on private AgentServer SDK APIs. Treat HTTP 400 preflight as blocked on an upstream
public AgentServer SDK API; do not call private AgentServer SDK methods or move `response.created` to simulate pre-header behavior.

Report a pause of an Invocations agent turn in the same frame as the Invocations workflow host,
`{"type": "request_info", "request_id", "data"}`, with HTTP 200: in `requests` beside `response` for a JSON
request, and as `request_info` events before `done` for a stream. Send the frames after the session is saved, so
that every request ID refers to durable state. An earlier design returned empty text for a pause, which left
the caller without the request and without a way to answer it.

Bind an Invocations approval reply through the session only, because the protocol has no response store. Issue
an opaque request ID for each pending approval, and keep its native request ID and occurrence token in private
session state, as the Responses agent host does. Accept a reply as `function_approval_response` content from
either parser, and read only its ID and decision: the executable call comes from the session. Check the batch
before the agent runs, with the rules of the Responses agent host: exactly the issued batch, no duplicate, no
mix with new input, no tool result for a call that waits for approval. A rejected reply changes no state.
Decision records (#10019) stay on the Responses agent host for now.

OAuth consent takes no reply on Invocations: the user completes it in the browser and the caller sends a new
message, so a consent frame has no request ID. A tool that the caller runs needs `parse_input`, as on the
Responses agent host, because only a parser can accept a tool result. Without one the turn fails instead of
asking for a result that the host could never accept.

Represent invocation-time OAuth consent as structured consent with incomplete response status.
Pair each OAuth-interrupted invocation with one terminal result and preserve every authorized batch result.
OAuth consent does not suspend sibling calls: let the batch finish under its configured concurrency,
then return all consent requests with the complete results. Existing pre-execution approval gating
remains unchanged; eager execution before approval is separate vNext work tracked in #10334.
Require `store=true` so continuation can retain the required state;
do not support ephemeral consent under `store=false`.
Preserve results rather than cancelling or automatically replaying completed calls.
For inference-service history, reconcile a fully terminal batch before publishing consent and retain the accepted
continuation even when the service's reconciliation output is rejected. When another call still requires approval
or other input, publish both requests and retain completed results and unsent caller input in the native pending
batch until that call is resolved. Submit the real results together on continuation without replaying completed
calls or fabricating a terminal result for a pending call.
This behavior depends on the coordinated native Core change; select and validate the released Core
dependency floor during release preparation rather than adding a hosting-only compatibility fallback.

### Unresolved boundaries

Do not infer a single-target restriction or a multi-target router without a documented Foundry platform
contract. Request `model` is not implicitly an agent selector.

Broader option precedence and validation details require separate design. The host split does not
authorize removing existing hooks or applying workflow-only assumptions to regular agents.

Keep current dependency requirements and the steering guard until published-wheel compatibility and
concurrent queue-overflow behavior are verified. An upstream merge alone is not release evidence.
These decisions do not redesign Core, concurrency, checkpoints, retries, or external exactly-once execution.

## Consequences

- Public signatures identify execution models and their state owners.
- Shared internals avoid duplicate engines without obscuring public contracts.
- Request-aware factories support identity-dependent resources but require deliberate isolation and cleanup.
- The API migration breaks combined-host construction, wrapper hosting, unnamed or zero-argument agent factories, old parser/request names, source literals, and the storage-backend alias.
- AgentServer SDK constructor arguments move from arbitrary top-level keywords to the explicit, unvalidated `agent_server_kwargs` mapping. The public AgentServer SDK options bag is replaced by supported first-class settings.
- Settings, authority, and consent changes require their own implementation and correctness validation; recording a decision does not establish that it has shipped.

## Validation

Cover public imports and signatures, invalid construction before AgentServer SDK side effects, sync/async factory
invocation, failure/cancellation cleanup, and rejection of shared workflow resources.
Exercise streaming and non-streaming execution, session/checkpoint continuation, pending replies,
and model-free process crash/recovery. Validate maintained samples against public exports.
Offline checks do not establish live Foundry deployment compatibility.
