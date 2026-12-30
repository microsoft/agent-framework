# Foundry Hosting: pre-RC to RC and stable migration

This guide helps migrate an existing Python application using `agent-framework-foundry-hosting` from a
pre-release API to an RC or stable API. It covers application code, clients, configuration, and persisted-state
cutover, not just renamed imports. The mappings describe the breaking API changes introduced by the RC-era
hosting API; apply them where the old and new versions have those contracts, and account for any additional
changes in the stable release you deploy.

## Identify the old and new APIs

Do not infer an application's API from a branch name, a remembered version number, or this guide alone.
First identify the exact `agent-framework-foundry-hosting` version and dependency set used by the application,
then select the intended RC or stable version. Consult the package metadata, lockfile, release notes, and
documentation for those old and new versions. Compare their public exports and host signatures before applying
the mappings below; for a stable version, also check for changes made after the RC.

The hosts now ship in protocol packages; see [Install the protocol package](#install-the-protocol-package).
Installing a protocol package also installs `agent-framework-foundry-hosting` and a compatible Core dependency;
no separate installation is needed. Update the application's lockfile using the new package's
constraints, and import hosting APIs from `agent_framework.foundry`. Check the new package's feature
lifecycle before relying on experimental APIs such as Invocations or Toolbox.

Throughout this guide, **old** means the pre-RC API being migrated, and **new** means the selected RC or stable
API. The migration mappings describe changes introduced by the RC-era API; they are not a substitute for
checking later changes in the new release.

**AgentServer SDK** refers to the `azure-ai-agentserver-core`, `azure-ai-agentserver-responses`, and
`azure-ai-agentserver-invocations` packages, not Agent Framework or the OpenAI SDK.

## Install the protocol package

`agent-framework-foundry-hosting` is now the shared, protocol-neutral core. Replace it in requirements, PEP 723
headers, `pyproject.toml` files and container images with the package for each protocol you serve:

| Hosts used | Package to install |
| --- | --- |
| `ResponsesHostServer`, `ResponsesWorkflowHostServer` | `agent-framework-foundry-hosting-responses` |
| `InvocationsHostServer`, `InvocationsWorkflowHostServer` | `agent-framework-foundry-hosting-invocations` |
| `A2AHostServer`, `A2AWorkflowHostServer` (new, experimental) | `agent-framework-foundry-hosting-a2a` |

Imports from `agent_framework.foundry` do not change. Code that imported hosts directly from
`agent_framework_foundry_hosting` must import from `agent_framework.foundry` or from the protocol package module,
such as `agent_framework_foundry_hosting_responses`. `FoundryToolbox` moved to `agent-framework-foundry`; import it
from `agent_framework.foundry` as before. When it runs inside a hosted agent, the Toolbox still resolves the platform
request headers and handles Foundry OAuth consent.

## Migration order

1. Inventory hosting imports, host construction, agent/workflow factories, request parsers, AgentServer SDK options,
   custom stores, approval handling, HTTP clients, and deployment files. Include tests and dependency pins.
2. Select the correct agent or workflow host below. Do not mechanically replace every `ResponsesHostServer`
   or `InvocationsHostServer`: those names remain correct for agents.
3. Apply the public-name and constructor changes. Remove obsolete keywords entirely, including those set to `None`.
4. Make input acceptance and caller-option forwarding explicit. This is an application policy decision, not
   a search-and-replace. Preserve only the inputs and options the application intends to authorize.
5. Migrate workflow ownership, trusted tool identity, and approval persistence. Decide how to retire outstanding
   pre-RC approvals before enabling traffic.
6. Update affected clients and deployment configuration, then exercise the acceptance checklist at the end.
   Do not claim completion based only on successful imports or a single-turn response.

Examples below are focused replacements. Names such as `agent`, `build_fresh_graph`, `response_backend`, and
`asyncapi_spec` stand for application-owned objects or functions, not additional package APIs.

## 1. Choose the execution model and update imports

| Existing use | New API replacement |
| --- | --- |
| `ResponsesHostServer(agent=agent_or_factory)` | Keep `ResponsesHostServer`; migrate factory signatures and configuration. |
| `InvocationsHostServer(agent=agent_or_factory)` | Keep `InvocationsHostServer`; migrate its parser and clients. |
| `ResponsesHostServer(workflow=..., parse_response=...)` | `ResponsesWorkflowHostServer(workflow=..., parse_input=...)` |
| `InvocationsHostServer(workflow=..., parse_request=...)` | `InvocationsWorkflowHostServer(workflow=..., parse_input=...)` |
| Either agent host with `workflow.as_agent()` / `WorkflowAgent` | Build and host the native `Workflow` with the corresponding workflow host. |

Agent hosts reject `WorkflowAgent`, including factory results. Workflow hosts reject agents and built workflow
instances; they require a factory even for a local, single-turn workflow.

### Public names and hooks

| Old API | New API action |
| --- | --- |
| `HostedResponseRequest` | Import and annotate with `ResponsesRequest`. |
| `InvocationRun(messages, options=..., stream=False)` | `ParsedHostedAgentRequest(messages, options=..., stream=None, background=None)`; `options` is now required, so pass `{}` when empty. |
| Invocations `parse_request=`; Responses workflow `parse_response=` | Rename to `parse_input=`; keep the protocol-specific argument and execution-model-specific return type described below. |
| `prepare_options(request, options)` | Move selection/validation into `parse_input`; return options on `ParsedHostedAgentRequest`, not a bare mapping. Workflows use `WorkflowTurn.client_kwargs`. |
| `unsupported_options=` | Remove. There is no equivalent ignore-unsupported-agent-options policy. An agent must accept `options=` if the parser returns nonempty options. |
| `response_input_messages(request)` | `request.get_input_messages()`, synchronously; apply input filters deliberately. |
| `request.request` | `request.raw_request` for the copied wire payload, or `request.options` for normalized caller options. |
| `request.set_options(...)` | Remove; return the desired options in `ParsedHostedAgentRequest`. |
| `await request.get_input_items()` / `get_input_text()` / `get_workflow_responses()` | Remove `await` from these calls. They are synchronous on `ResponsesRequest`; a parser itself may still be async. Text input without text now returns `""`, not `None`. |
| `function_approval_store_provider=` and `FunctionApprovalStore`, `FoundryFunctionApprovalStore`, `FunctionApprovalStoreProvider` | Remove. Persist the native agent session through `agent_session_store_provider`. |

The renamed/removed names have no compatibility aliases. Replace existing imports from
`agent_framework_foundry_hosting` with `agent_framework.foundry`. Do not import from private `_request`,
`_responses`, `_invocations`, `_state_store`, or workflow modules. For example:

```python
from agent_framework.foundry import (
    InvalidHostedRequest,
    InvocationsHostServer,
    InvocationsWorkflowHostServer,
    ParsedHostedAgentRequest,
    ResponsesHostServer,
    ResponsesRequest,
    ResponsesWorkflowHostServer,
    WorkflowTurn,
)
```

`StoreProvider`, `ContextScopedStoreProvider`, `AgentSessionStoreProvider`, `CheckpointStoreProvider`,
`FoundryAgentSessionStore`, `FoundryCheckpointStore`, and `FoundryRequestScope` remain public.

## 2. Make factories request-aware

In the pre-RC API, agent factories were called without arguments:

```python
def create_agent():
    return build_agent()


server = ResponsesHostServer(agent=create_agent)
```

The new API passes the request to a sync or async agent factory, by keyword when the factory has a parameter
named `request`:

```python
from agent_framework.foundry import ResponsesHostServer, ResponsesRequest


def create_agent(*, request: ResponsesRequest):
    return build_agent_for_user(request.scope.user_id)


server = ResponsesHostServer(agent=create_agent)
```

Declare a **parameter that receives the request**, even when unused. A parameter named `request` receives it
by keyword (`def create_agent(*, request)`, `def create_agent(request)`, `def create_agent(request=None)`).
Without that name, the first positional parameter receives it (`def create_agent(context)`,
`def create_agent(request, /)`, `def create_agent(*args)`); it must have no default. A zero-argument factory,
a factory with only optional configuration parameters, and a catch-all `**kwargs` are rejected at construction.
Other factory parameters must have defaults. Factory exceptions do not trigger a retry with a different signature.
Workflow factories follow the same rule, so a keyword-only `request` also works there. One edge changes for
workflow factories: a factory whose only parameters are optional and not named `request` used to receive the
request in its first parameter and is now rejected.
Invocations agent factories instead receive a Starlette `Request`. On both agent hosts, `parse_input` runs
before the factory, so do not depend on factory side effects during parsing. On both workflow hosts the factory
runs before `parse_input`, because the parser decodes replies against the stored checkpoint, which the host
loads with the workflow. The pre-RC Invocations host called the parser first for a workflow. A request that the
parser rejects now also builds a workflow and reads the workflow state; it still opens no connection. A failure
of the workflow factory on a streaming request is now a JSON error and no longer an SSE `error` event.

Passing an agent instance still reuses it across requests. A factory does not persist arbitrary fields between
turns: put durable state in `AgentSession` or the supported stores. Factory-created context-managed agents are
entered and closed for the request. Create request-owned clients/tools inside the factory; explicitly manage
credentials and context providers that the agent does not manage. Do not close caller-owned shared resources.

## 3. Replace the Responses options hook with an input parser

### Default Responses input handling

For an agent that needs no custom input or caller-selected generation options, omit `parse_input`:

```python
from agent_framework.foundry import ResponsesHostServer

server = ResponsesHostServer(agent=agent)
```

The host uses its built-in input handling; there is no default callback to import or register. This default:

- Accepts a string or user-role messages, as well as approval replies, which are bound to native pending state.
  It rejects caller-written system, developer, or assistant messages, tool calls, call outputs, reasoning, and
  `item_reference` items with HTTP 400 before response creation. A call output is the Responses protocol item for
  a caller-supplied tool result (`function_call_output` or `computer_call_output`), which the host translates to
  MAF `*_result` content. An agent with tools that the caller runs therefore needs a parser; see
  [Tools that the caller runs require a parser](#tools-that-the-caller-runs-require-a-parser).
- Processes outer protocol fields such as `store`, `stream`, `background`, `conversation`, and
  `previous_response_id`. Fields such as `model` and `metadata` may be consumed by the outer protocol without
  becoming inner agent options.
- Does **not** forward caller generation settings such as `temperature`, `max_output_tokens`, or extension fields
  to the agent. The agent's unchanged defaults apply. For example, if the agent defaults to `temperature=0.2`
  and a request supplies `temperature=0.8`, the default host warns and the agent uses `0.2`.
- Applies `extra_fields="warn"` by default to unconsumed fields: it logs and ignores them. Set `"ignore"` to drop
  them silently or `"error"` to reject them with HTTP 400 (`unsupported_parameter`). The public
  `RESPONSES_ALLOWED_REQUEST_FIELDS` export lists the fields the default parser consumes without this policy.

User messages can include file and image references. The default parser accepts `https`, `data`, and
invocator-scoped `file` attachment URIs. It rejects invalid or disallowed URIs with HTTP 400 (`invalid_value`)
before creating a response. Inline `file_data` must use `data:`. If an existing caller uses another scheme,
change the caller to use a supported scheme or supply a custom parser with an explicit allowlist.
The model provider accesses references using the agent's identity.
The `extra_fields` policy applies only to the default agent parser, not to a custom parser or workflow host.
Workflow hosts require an explicit parser; Invocations has its own default request shape described below.

### Migrate a custom options hook

The old API automatically translated and forwarded generation fields, then ran `prepare_options`. If the
application relied on that behavior, removing the hook and using the new default above changes the effective
options. To keep caller-selected settings, choose which ones to allow and return them from `parse_input`.

Before:

```python
from agent_framework.foundry import ResponsesHostServer


def prepare_options(request, options):
    options.pop("max_tokens", None)
    return options


server = ResponsesHostServer(agent=agent, prepare_options=prepare_options)
```

After, deliberately allowing only caller temperature and keeping every other generation default:

```python
from agent_framework import ChatOptions
from agent_framework.foundry import ParsedHostedAgentRequest, ResponsesHostServer, ResponsesRequest


def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest:
    options: ChatOptions = {}
    temperature = request.options.get("temperature")
    if temperature is not None:
        options["temperature"] = temperature
    return ParsedHostedAgentRequest(
        messages=request.get_input_messages(allowed_roles={"user"}),
        options=options,
    )


server = ResponsesHostServer(agent=agent, parse_input=parse_input)
```

This example intentionally narrows the old hook's permissive behavior; it does not forward all the other fields
the old hook left intact. Inventory the application's intended options and validate their values before returning
them. Use provider-specific option types, for example `ParsedHostedAgentRequest[FoundryChatOptions]`, when needed.
The `ChatOptions` types are TypedDicts, not runtime validators.

`parse_input(request)` may be sync or async and returns one `ParsedHostedAgentRequest`. Its `messages` replace
the current turn's input, not previously committed host-managed history. The host still restores the session and
prepends history when that mode requires it. Returned options are copied for the run; agent defaults are not mutated.
Run options override defaults key by key, with the existing Core merge behavior: `None` is skipped, instructions
are appended, tools are appended (duplicate names fail), and metadata/logit-bias mappings are merged.

`ResponsesRequest.options` is a fresh copy of normalized caller settings, **not an authorization allowlist**:

- `max_output_tokens` becomes `max_tokens`; `parallel_tool_calls` becomes `allow_multiple_tool_calls`.
- Representable function `tool_choice` values become framework tool modes; `text.format` becomes `response_format`.
  Conflicting aliases or unrepresentable choices raise `InvalidHostedRequest` when `options` is accessed.
  Read `raw_request` to explicitly handle a provider-supported choice that cannot be normalized.
- Model, instructions, tools, metadata, and provider-specific fields remain available. Do not blindly return
  the whole dictionary.
- The request shape depends on how the **caller invoking the host** constructs its HTTP request:
  - **Direct HTTP:** If the caller sends a literal `"extra_body": {"custom_setting": {"level": "high"}}`
    JSON field, the host's custom parser sees that dictionary in `request.options["extra_body"]`. If the caller
    instead sends `custom_setting` as a top-level field, it appears in `request.options["custom_setting"]`.
  - **OpenAI Python SDK:** If the caller invokes the host using
    `client.responses.create(..., extra_body={"custom_setting": {"level": "high"}})`, the OpenAI SDK merges those
    entries into the top-level HTTP JSON body. The host's custom parser sees the dictionary in
    `request.options["custom_setting"]`, not `request.options["extra_body"]`; the nested value stays intact.

  The host does not automatically forward generation options or `extra_body` to the agent. A custom parser chooses
  what to pass; for an inner client that requires `extra_body`, return the chosen extension as
  `options={"extra_body": {"custom_setting": value}}`.

`stream` and `background` belong on `ParsedHostedAgentRequest`, not in generation options. For Responses, leave
them `None` to use the outer request's values, or set matching booleans; a mismatch fails the response.
Invocations defaults them to false and rejects background execution.

### A custom parser owns the role and item policy

If existing callers intentionally supply assistant history or another rejected shape, either change those clients
to use hosted continuation or write a parser with an explicit input policy. `get_input_messages()` does not
apply the host's default role or item policy, but it does apply the default attachment URI policy. Use
`allowed_roles` and `allowed_content_types` to restrict the parsed messages. Pass `allowed_uri_schemes` with
the full set of schemes the application accepts; include `data` if you accept `file_data`. Pass
`allowed_uri_schemes=None` to disable URI filtering only for trusted callers. Disallowed input raises
`InvalidHostedRequest` by default. Use `on_disallowed="warn"` only if you intend to log counts and drop
disallowed material instead.

Even role-filtered input can contain file IDs, URLs, or images. Restrict content too if callers must not use
the agent's access to those references. A parser that converts `raw_request` itself must enforce its own URI
policy. Input helpers do not load prior history or fetch referenced files. See the
[Responses input policy](README.md#responses-input-policy) for details.

`ResponsesRequest` also exposes trusted `scope`, `response_id`, `conversation_id`, `is_recovery`, and forwarded,
lowercase `x-client-*` values in `client_headers`. Those client headers remain untrusted. Item references are
resolved before a custom parser/factory runs; the synchronous helpers perform no I/O.

### Tools that the caller runs require a parser

Some agents hand tool calls to the caller: declaration-only function tools, tools that ask the user for input,
computer use, or tools that the caller defines in the request. The caller runs the tool and returns the result as
a `function_call_output` or `computer_call_output` item. The default input rejects these items with HTTP 400, and
without a parser a turn in which the agent asks the caller to run a tool fails with `server_error` and a message
that names `parse_input`.

Supply a parser that accepts `tool` messages, which carry `function_result` and `computer_tool_result` content:

```python
def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest:
    messages = request.get_input_messages(allowed_roles={"user", "tool"})
    return ParsedHostedAgentRequest(messages=messages, options={})
```

Make this choice deliberately. The host cannot tell a call that the agent handed to the caller from a call that
the host runs itself and that an earlier turn, for example a failed one, left without a result. With such a
parser the host does not check a tool result against the transcript, so a caller can answer either kind of call.
The one check that remains in both modes protects approvals: a tool result for a call that waits for approval
fails the response with `invalid_prompt`, and the approval stays pending. The package README describes the
[trade-off](README.md#tools-that-the-caller-runs-need-parse_input) in full.

Host-managed conversations that already hold caller tool results do not carry over. The default policy leaves the
stored results out of the history, and a newly added parser rejects history that was stored before it tracked
parsed input. Start new conversations for these agents.

### `extra_fields` is not a renamed `unsupported_options`

Both agent hosts now accept `extra_fields="warn"` (default), `"ignore"`, or `"error"`. This governs **unconsumed
wire fields in the default parser**, not an agent's ability to accept options. Public
`RESPONSES_ALLOWED_REQUEST_FIELDS` and `INVOCATIONS_ALLOWED_REQUEST_FIELDS` expose those field sets. For
Invocations, extra body keys are likewise not run options. Do not replace `unsupported_options="error"` with
`extra_fields="error"` and assume behavior is preserved: select options explicitly and ensure the agent's
`run` accepts them.

Raise `InvalidHostedRequest` with a safe message for intentional client-visible parser errors.
Other exceptions raised inside a parser, including `TypeError` and `ValueError`, are treated as internal failures
and sanitized. Responses parser errors generally appear as `response.failed` after creation, not HTTP 400:
`invalid_prompt` for `InvalidHostedRequest`, `server_error` for internal parser failures. Invocations uses
HTTP 400 `invalid_request` for `InvalidHostedRequest` and HTTP 500 `request_preparation_failed` for internal
parser failures. All four hosts apply these rules. Three cases differ from the pre-RC hosts:

- The pre-RC Invocations host returned the message of any `TypeError` or `ValueError` from the parser as
  HTTP 400. Both Invocations hosts now return HTTP 500 with fixed text. Raise `InvalidHostedRequest` for input
  that the caller must correct.
- A parser that returns the wrong type was reported as the caller's mistake (`invalid_prompt`, HTTP 400). It is
  now `server_error` or HTTP 500 `request_preparation_failed`, with a message that names the expected type.
- An Invocations parser that lets `json.JSONDecodeError` or `UnicodeDecodeError` escape gets HTTP 400
  `invalid_request` with the fixed text `The request body is not valid JSON.`

## 4. Migrate Invocations requests and clients

### Default request shape changes

Before:

```json
{"message": "Hello", "options": {"temperature": 0.2}, "stream": false}
```

After, when no caller options are needed:

```json
{"messages": "Hello", "stream": false}
```

The new default accepts a string, a serialized MAF user `Message` with `contents`, a text `Content`, or a nonempty
list of those values. It accepts user-role text only and discards message/content metadata during conversion;
it does not accept OpenAI's `content` field as MAF `contents`. Other roles, rich content, and application-specific
payloads need a parser. A top-level `options` object is not automatically forwarded.

For an existing custom `parse_request`, rename it to `parse_input`, replace `InvocationRun` with
`ParsedHostedAgentRequest`, supply `options` explicitly, and merge any `prepare_options` logic into it.
The argument remains a raw Starlette `Request`, not `ResponsesRequest`. It has no Responses input helpers.

To retain an application's old `message`/`options` body while migrating callers separately, an explicit adapter
can authorize that shape. This example allows only temperature and validates its value:

```python
from agent_framework import ChatOptions
from agent_framework.foundry import InvalidHostedRequest, InvocationsHostServer, ParsedHostedAgentRequest
from starlette.requests import Request


async def parse_input(request: Request) -> ParsedHostedAgentRequest:
    try:
        body = await request.json()
    except ValueError as exc:
        raise InvalidHostedRequest("Expected JSON.") from exc
    if not isinstance(body, dict) or set(body) - {"message", "options", "stream"}:
        raise InvalidHostedRequest("Expected message, optional options, and optional stream.")
    if not isinstance(body.get("message"), str):
        raise InvalidHostedRequest("message must be a string.")
    raw_options = body.get("options", {})
    if not isinstance(raw_options, dict) or set(raw_options) - {"temperature"}:
        raise InvalidHostedRequest("Only temperature is accepted in options.")
    options: ChatOptions = {}
    if "temperature" in raw_options:
        value = raw_options["temperature"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 2:
            raise InvalidHostedRequest("temperature must be between 0 and 2.")
        options["temperature"] = value
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise InvalidHostedRequest("stream must be a boolean.")
    return ParsedHostedAgentRequest(messages=body["message"], options=options, stream=stream)


server = InvocationsHostServer(agent=agent, parse_input=parse_input)
```

Adapt the option range to the actual model. This adapter does not revive legacy output formatting or accept
arbitrary execution controls. Custom parser options otherwise pass through without key inspection, so retaining
the former host's restrictions is now application code's responsibility.

### Remove legacy output compatibility

`legacy_wire_format` is removed, including `legacy_wire_format=False`. Applications previously opting into
`True` must update their clients: non-streaming success is JSON `{"response": "..."}`, not plain text.
Streaming is framed SSE, not arbitrary text chunks:

```text
event: delta
data: {"text": "Hello"}

event: done
data: {"session_id": "platform-sandbox-id"}

```

Parse complete SSE frames across network chunks; tolerate heartbeat comments, concatenate `delta.text`, and
treat only `done` as successful completion. An `error` frame or disconnect without `done` is not success,
even after visible deltas. `done` follows stream finalization and session persistence. HTTP errors before
streaming remain JSON; persistence conflicts can be HTTP 409 or an SSE `error`, both carrying
`code="session_conflict", status=409`. Replacement text snapshots emit only new suffixes; a rewrite of text
already streamed fails rather than emitting duplicate or retracting text.

### Invocations errors are one object

Every Invocations failure now carries the same object. Before, a non-streaming failure was `{"error": "text"}`
and only a streaming `error` event had `code` and `status`:

```json
{"error": {"message": "messages is required.", "code": "invalid_request", "status": 400}}
```

Clients that read `body["error"]` as text must read `body["error"]["message"]`. The SSE `error` event keeps its
shape. Use `code` to decide what to do, not the message text. Status codes that changed:

| Failure | Before | Now |
| --- | --- | --- |
| A workflow turn that does not fit the stored state (new input while replies are pending; an incomplete, duplicate or unknown reply batch) | 400 | 409 `invalid_workflow_turn` |
| A workflow turn with a wrong type or option | 400 | 400 `invalid_workflow_turn` |
| `parse_input` returns the wrong type | 400 | 500 `request_preparation_failed` |
| A workflow factory returns agents with defaults that the host cannot run | 400 | 500 `request_preparation_failed` |
| An agent or workflow factory raises | 500 `invocation_failed` or `workflow_invocation_failed` | 500 `request_preparation_failed` |

Responses clients see two code changes in `response.failed`. A caller mistake in a continuation is now
`invalid_prompt` with its reason on both Responses hosts; the workflow host reported `server_error` with fixed
text for some of them (new input while replies are pending, `store=false` with `previous_response_id`, state of
another user or sandbox), and the agent host for others (`store=false` on service-managed history, a fork of a
service-managed response, a consent or approval continuation with `store=false`). A turn that lost to another
request is now `conversation_locked` instead of `server_error` or `invalid_prompt`. The package README has the
[complete table](README.md#request-failures).

### A busy session or conversation rejects the second request

The pre-RC Invocations host made a second request for one session wait, without a time limit, until the first
turn ended. The Responses agent host ran both turns of a named conversation and failed the loser when it saved. All four hosts now reject the second request at once with HTTP 400 `conversation_locked`, the
result of the OpenAI service for a busy conversation. The request did not run, so send it again after a short
wait. Client libraries do not usually retry an HTTP 400 on their own, so add that retry to clients that send
requests for one session or conversation in parallel. Requests for different sessions or conversations are not
affected.
The package README describes [the check](README.md#one-turn-at-a-time).

The pre-RC **default** already used JSON/framed SSE; only opted-in legacy clients need that output-format
migration. Native workflow clients keep their separate JSON `{"output": [...]}` and `output`/`request_info` SSE
contract, followed by `done` with the sandbox ID. Do not parse workflow output as agent `delta` events.

### Responses clients: terminal status, search output, and history

Responses clients keep their protocol, but must not assume every successful HTTP exchange or ended stream
means a completed answer:

- Provider `content_filter` produces `response.incomplete` with reason `content_filter`; a `length` finish
  produces reason `max_output_tokens`. Inspect terminal response status and `incomplete_details`.
  Execution failures produce `response.failed`, including after partial output.
- Native search content is emitted as `file_search_call` / `web_search_call` output and corresponding search
  lifecycle events. Update exhaustive output/event dispatchers instead of assuming every tool event is a
  generic function call or every output item is text. Custom search producers must supply a valid web-search
  action; invalid output fails rather than becoming a malformed wire item.
- URL citations from function/Toolbox search results may appear as sources on final answer text. These are
  zero-length annotations at the end of the text, not claimed answer-span attribution. Do not render them
  as highlighted answer ranges. Custom MCP `parse_tool_results` or `tool_result_content` policies replace
  built-in citation handling; verify them if the application depends on search prose or annotations.
- Host-managed history now excludes uncommitted failed-turn input and input rejected or omitted by the selected
  parser, even if the AgentServer response store still lists those items. History caps count committed prior items.
  Do not depend on a failed turn teaching the next turn something.
- In host-managed mode, continuing an earlier response with `previous_response_id` alone can branch without
  advancing its named conversation head. Service-owned histories remain linear and reject forks.
  Choose one continuation pattern deliberately; it is not an approval deduplication mechanism.

## 5. Move native workflows to their own hosts

Before:

```python
from agent_framework.foundry import ResponsesHostServer

server = ResponsesHostServer(workflow=build_workflow, parse_response=parse_response)
```

After, for an application whose workflow starts from text and can pause for replies:

```python
from agent_framework.foundry import ResponsesRequest, ResponsesWorkflowHostServer, WorkflowTurn


def build_workflow(request: ResponsesRequest):
    return build_fresh_graph()


def parse_input(request: ResponsesRequest) -> WorkflowTurn[str]:
    items = request.get_input_items()
    if any(item.get("type") in {"function_call_output", "mcp_approval_response"} for item in items):
        return WorkflowTurn(responses=request.get_workflow_responses())
    return WorkflowTurn(input=request.get_input_text())


server = ResponsesWorkflowHostServer(workflow=build_workflow, parse_input=parse_input)
```

For an authorized workflow generation override, select it explicitly and return, for example,
`WorkflowTurn(input=typed_input, client_kwargs={"options": {"temperature": 0.2}})`.
Do not pass the entire `request.options` as workflow kwargs; host/agent controls are rejected there too.

For Invocations, use `InvocationsWorkflowHostServer(workflow=build_workflow, parse_input=parse_input)`.
Both callbacks receive a Starlette `Request`; the parser must decode the application's start/reply JSON into
`WorkflowTurn(input=typed_input, stream=...)` or `WorkflowTurn(responses={request_id: typed_reply}, stream=...)`.
There is no default workflow body schema. Keep duplicate-decision and application-type validation in that parser.

Required workflow changes and retained constraints:

- Always return a freshly built `Workflow` from a request-aware sync/async factory. Replace even a single-use,
  built workflow passed directly to the old host. Keep graph name and executor IDs stable across requests.
- Build fresh executors, agents, clients, context providers, and mutable tools. A module-level `@tool` creates
  a shared mutable `FunctionTool`; wrap a plain function with `tool(function)` inside the factory instead.
  Captured/shared resources still need explicit ownership; a fresh wrapper does not clone them.
- `WorkflowAgent` conversion is a redesign, not an unwrap operation: decide how wrapper history, context
  providers, event projection, and request-info semantics map to typed native inputs, outputs, and checkpoints.
- Retain `checkpoint_store_provider`, including explicit `allowed_checkpoint_types` for application dataclasses
  or models. Do not configure another checkpoint store on `WorkflowBuilder`.
- Keep `WorkflowTurn.client_kwargs` and `function_invocation_kwargs` for their existing model/tool purposes.
  They are not arbitrary workflow entry state or per-executor `run` parameters. `Agent` executors receive model
  options through host middleware; bare `RawAgent` executors require supported, explicitly non-storing clients
  and matching materialized defaults. Custom agents are not an automatic substitute.
- Remove `agent_session_store_provider`, approval-store settings, `history_source`, `background_source`,
  `extra_fields`, `max_history_items`, and agent option hooks from workflow construction.
- Workflow tools no longer receive injected `session_id`, `user_id`, and `call_id` runtime kwargs.
  Read platform identity through `azure.ai.agentserver.core.get_request_context()` inside the tool instead.
  A payload field or forwarded client header is not a trusted replacement.

Native workflows continue from the exact scoped checkpoint, not a workflow name's latest checkpoint.
Reply to the complete pending batch together; incomplete, duplicate, stale, forged, or cross-scope replies must
not dispatch handlers. Responses parsers use `get_workflow_responses()` for those validated replies; the
message-conversion helper is for start inputs, not checkpoint selection or approval decoding.
`get_workflow_responses()` applies the same default URI allowlist to URI fields on typed `Content` replies,
regardless of content type. Opaque `file_id` fields are not URIs and are not filtered. If an
existing reply uses another scheme, update the caller or pass `allowed_uri_schemes` explicitly. A disallowed
attachment fails validation before the host claims the checkpoint or runs a response handler. This filtering
does not apply to ordinary application dictionaries or to Invocations requests.
Workflow `store=False` remains one-shot and cannot support a pause requiring later resumption.
Native workflows disable inner service storage and reject private provider continuation.

On background recovery, a Responses workflow skips `parse_input` because the stored checkpoint owns the input,
but still calls the fresh workflow factory with `is_recovery=True`. A Responses agent calls its parser again.

**Workflow state of earlier turns is kept by default.** Both workflow hosts have `reclaim_superseded_state`,
with the default `False`: every turn's workflow record and checkpoints stay until the store's expiry. The pre-RC
Invocations host always deleted superseded workflow state, and the Responses host never did. An Invocations
workflow host that depends on that deletion to bound its storage must now pass `reclaim_superseded_state=True`. With `True`, a turn keeps the turn that it continued from and
deletes older ones, so one more turn stays stored than before. The package README lists the
[consequences of each value](README.md#workflow-checkpoints).

**The stored copy of a turn's output has one limit, and passing it no longer fails the turn.** The pre-RC
Invocations host failed a workflow turn, and blocked its sandbox, when the turn produced more than 4096 frames
or 4 MiB of frames; every streamed model update counted as one frame. Both workflow hosts now have
`max_stored_output_bytes` (4 MiB by default). The count of frames is gone, and adjacent text updates of one
message are stored as one frame. A turn that passes the limit completes; only the stored copy is left out, so
a retry of that call ID gets HTTP 409 `replay_unavailable` (Invocations) and background recovery of that
response fails (Responses). Clients that retry a call ID after a lost connection must handle
`replay_unavailable` as "the call completed". A replay returns the merged frames, so do not depend on the
number of `output` frames of a replay.

## 6. Replace AgentServer SDK options bags and loose constructor kwargs

All four hosts have explicit signatures. Unknown top-level kwargs raise `TypeError` before construction.
Do not hide removed framework settings in `agent_server_kwargs` to bypass the migration.

| Previous configuration | New API replacement or decision |
| --- | --- |
| Responses `store=response_backend` constructor alias | `response_store=response_backend`, on either Responses host. The request's JSON `store` flag is unchanged. |
| `options=ResponsesServerOptions(...)` | Remove the bag and map supported settings to the first-class parameters below. |
| AgentServer `default_fetch_history_count=N` inside the options bag | `max_history_items=N`, only on the Responses agent host with `history_source="host_managed"`. |
| AgentServer `sse_keep_alive_interval_seconds=N` inside the bag | First-class `sse_keep_alive_interval_seconds=N`, on any host. |
| AgentServer `shutdown_grace_period_seconds=N` inside the bag | First-class parameter on either Responses host; default `10`. |
| AgentServer `resilient_background=True`, or top-level `resilient_background=` | `background_recovery=True`, on either Responses host, subject to eligibility below. The underlying AgentServer property retains its old name. |
| AgentServer `default_model` | Configure inference defaults on the agent/client. There is no corresponding first-class host parameter. |
| `create_span_hook`, `additional_server_version` | No first-class replacement; generated AgentServer options leave these unset. Framework observability is unchanged. |
| `steerable_conversations` | No supported steering migration. Generated AgentServer options disable it; do not enable via a passthrough workaround. |
| `log_level=` | Still a first-class setting on all hosts; `None` retains the AgentServer default. |
| AgentServer-specific top-level kwargs, e.g. `asyncapi_spec_json=` | Move supported AgentServer constructor arguments into `agent_server_kwargs={...}`. Invocations `openapi_spec=` remains first-class. |

`max_history_items=None` inherits the installed supported AgentServer SDK's history default: it does **not** mean
unlimited or AgentServer `-1`. Explicit history caps must be positive integers and count prior items, not tokens or turns.
Explicit heartbeat intervals and shutdown waits must also be positive integers, not booleans.
Heartbeat `None` inherits `SSE_KEEPALIVE_INTERVAL` or the AgentServer SDK default; to disable heartbeats use
`SSE_KEEPALIVE_INTERVAL=0` with no explicit interval. The AgentServer SDK still parses that environment variable
even if an explicit interval is given, so remove malformed values. Shutdown grace is not a model/request timeout.

`agent_server_kwargs` is expanded only into the AgentServer SDK constructor, without filtering, validation,
mutation, or a merge policy. Python and AgentServer SDK errors, including collisions with framework-supplied
arguments, remain errors. An accepted AgentServer argument does not prove the adapter supports the requested
behavior.

```python
from agent_framework.foundry import InvocationsHostServer

server = InvocationsHostServer(
    agent=agent,
    agent_server_kwargs={"asyncapi_spec_json": asyncapi_spec},
)
```

Both Responses hosts add `on_shutdown=` for a sync/async cleanup callback. Later `shutdown_handler(...)`
registrations append instead of replacing host cleanup: AgentServer SDK drain, callbacks in order, then host-owned
cleanup. For stream observation use agent middleware and `ResponseStream` hooks; there is no separate host stream hook.
Provider-background submission/polling is non-streaming at the agent boundary, so middleware sees individual
`AgentResponse` values, potentially intermediate polls, rather than stream-update hooks.

## 7. Rename history/background modes without changing ownership

| Setting | Old value | New value |
| --- | --- | --- |
| `history_source` | `"agent_server"` | `"host_managed"` (still default) |
| `history_source` | `"agent"` | `"agent_managed"` |
| `history_source` | `"service"` | `"inference_service"` |
| `background_source` | `"agent_server"` | `"host_managed"` (still default) |
| `background_source` | `"provider"` | `"inference_service"` |

These are Responses **agent** settings; do not add them to workflow or Invocations hosts.
Keep the prior mode's semantics:

- `host_managed`: prepend the outer Responses transcript, disable inner service storage, and reject competing
  load-enabled history providers. For a non-storing client the host removes the storage option.
- `inference_service`: pass new input and restore the private service continuation; the client must declare
  `STORES_BY_DEFAULT=True` and actually return a usable continuation. Inner storage follows the outer `store`.
  Do not also load a competing `HistoryProvider`.
- `agent_managed`: pass new input; on stored requests preserve the agent's own history provider **or** service
  storage defaults. It does not force provider-based history. With `store=false`, the host forces inner storage
  off and rejects unsafe restored downstream continuations.

The outer request's `store` still controls response retrieval and host session/approval persistence.
`store=False` writes no host-managed continuation state and disables downstream storage; application tools
can still have external side effects. Do not confuse `response_store=` (backend selection) with that flag.
The outer response ID, MAF session ID, private service continuation, and Foundry sandbox ID remain distinct.
Continue/poll using outer IDs; do not return or inject the private continuation as a sandbox ID.

For provider background and restart recovery, the old options bag:

```python
from agent_framework.foundry import ResponsesHostServer
from azure.ai.agentserver.responses import ResponsesServerOptions

ResponsesHostServer(
    agent=agent,
    history_source="service",
    background_source="provider",
    options=ResponsesServerOptions(resilient_background=True),
)
```

becomes:

```python
from agent_framework.foundry import ResponsesHostServer

ResponsesHostServer(
    agent=agent,
    history_source="inference_service",
    background_source="inference_service",
    background_recovery=True,
)
```

Regular-agent recovery requires **both** inference-service mode selections, an actually storing/resumable
Responses client, eligible stored background requests, saved private continuation state, and the AgentServer SDK's
durable storage/recovery prerequisites. The host checks `STORES_BY_DEFAULT=True`, not whether a custom client
really supports background submission and resumption. Implement and verify both operations for a custom client.
`background_recovery` defaults to false and permits recovery; it does not enable provider background by itself.
Foreground requests remain foreground. Outer `background=true` requires `store=true` in either mode.

With the default `background_source="host_managed"`, only the outer worker runs in the background;
do not set provider `background=True` in agent defaults or parser options. Native workflows likewise use
outer host background and recover from their own checkpoints with `background_recovery=True`, not provider jobs.
Responses recovery does not require the application to call
`azure.ai.agentserver.core.tasks.set_resilient_tasks_enabled`; that AgentServer SDK switch configures the
process-wide Invocations task runtime. Do not add it solely to enable Responses recovery.

Keep side effects idempotent. Recovery can replay work after the last saved token/checkpoint, and a crash before
initial provider acceptance is saved cannot safely resubmit that job. Cancelling outer polling does not cancel
an accepted provider job. These are reliability boundaries, not access-control or exactly-once guarantees.
The documented inner background/store ownership contract does not imply runtime enforcement of nested
`extra_body` or middleware overrides.

## 8. Migrate approvals, consent, and persisted state deliberately

### Native session approvals replace the separate approval store

Remove `function_approval_store_provider` and all three removed approval-store imports. Custom storage must
serialize and restore the **complete native `AgentSession`**, including its pending approvals; copying only
message history is insufficient. A custom agent emitting an approval must have already established the matching
native pending request and emit all newly pending, unqueued approvals. Hosting no longer registers a second
approval record on its behalf.

Clients must continue the issuing session through `previous_response_id` or a named conversation; a wire approval
ID alone is insufficient. Send a decision for every currently issued MCP approval in one batch, without a new user
message. Rejections may be mixed with approvals. After each response, check again: middleware-queued approvals
are issued in later batches. Native workflows require their complete pending reply batch, including user input.
Invalid/incomplete Responses approval batches fail after `response.created` with `error.code="invalid_prompt"`,
not an HTTP 400 preflight; they do not consume pending authority.

**Cutover decision:** drain outstanding old-version approvals before upgrading, or abandon them and start fresh
conversations on the new API. Old separate approval-store records and wire approvals emitted before occurrence correlation
are not migrated. Do not copy records or infer ownership from a wire ID to make an old approval work.

**Known limitation:** the new API described here does not provide durable exactly-once approval dispatch (#10650).
Older response snapshots, switching between response-chain and named-conversation snapshots, different workers,
or a crash during an approved tool can repeat execution. Native-session validation and conditional writes do not
eliminate these windows. Make side-effecting tools idempotent or deduplicate in the application using stable call
or approval identity; do not treat a named conversation alone as a complete fix.

### The Invocations agent host reports pauses

Before, the Invocations agent host returned HTTP 200 with `{"response": ""}`, or a stream with only `done`, when
the agent paused for an approval, for OAuth consent, or for a tool that the caller runs. The caller could not see
the request and could not answer it. `InvocationsHostServer` now sends each request as a `request_info` frame:
in `requests` beside `response` for a JSON request, and as `event: request_info` before `done` for a stream.
The default body accepts approval decisions as `{"responses": {"<request_id>": {"approved": true}}}`, and the host
has the `allowed_oauth_consent_origins` parameter of the other three hosts. The package README describes
[the frames and the rules](README.md#pauses-approvals-oauth-consent-and-tools-that-the-caller-runs).

The change is additive for a turn without a pause. Three cases change for existing clients:

- A client that treats `{"response": ""}` as a finished turn must read `requests`, and a streaming client must
  handle the `request_info` event.
- A turn in which the agent asks the caller to run a tool now fails with HTTP 500 `invalid_agent_output` when the
  host has no `parse_input`, instead of returning empty text. Supply `parse_input` to accept the tool result.
- A consent link whose origin is not on the allowlist fails the turn. Add the origin to
  `allowed_oauth_consent_origins` if your connections issue links from another origin.

### Consent links and Toolbox endpoints are separate trust decisions

In the old API, omitted/`None` consent allowlists permitted any otherwise safe absolute HTTPS origin. In the new API, omitted/`None`
uses `DEFAULT_OAUTH_CONSENT_ORIGINS`:

```text
https://*.consent.azure-apihub.net
https://*.consent.azure-apim.net
```

Both Responses hosts and the Invocations workflow host expose `allowed_oauth_consent_origins`.
A supplied list **replaces** defaults; `[]` rejects every consent link. To extend rather than replace:

```python
from agent_framework.foundry import DEFAULT_OAUTH_CONSENT_ORIGINS, ResponsesHostServer

server = ResponsesHostServer(
    agent=agent,
    allowed_oauth_consent_origins=[*DEFAULT_OAUTH_CONSENT_ORIGINS, "https://auth.partner.example"],
)
```

Entries are origins, not complete authorization URLs. `https://*.partner.example` matches subdomains on the
default HTTPS port, not the apex `partner.example`. Add verified sovereign/custom origins explicitly;
unallowlisted links fail the response rather than being relayed.

Separately, `FoundryToolbox` now rejects non-HTTPS/non-Foundry endpoints by default, whether selected from `url`,
`TOOLBOX_ENDPOINT`, or `FOUNDRY_PROJECT_ENDPOINT`. Accepted hosts are under `*.services.ai.azure.com` or
`*.cognitiveservices.azure.com`. For a genuinely trusted alternate endpoint, including a local test endpoint
or a sovereign-cloud host, explicitly set `allow_non_foundry_endpoint=True` on the Toolbox. This opts into
sending the Entra token and platform headers there; it does not change consent-origin policy.

When the Toolbox builds its endpoint from `FOUNDRY_PROJECT_ENDPOINT` and `TOOLBOX_NAME`, use the Toolbox
name as one URL path segment. It may contain letters (`A-Z`, `a-z`), digits, `.`, `_`, `~`, and `-`, but must
not be `.` or `..`. Do not put a path, query, or percent-encoded name in `TOOLBOX_NAME`.

When `approval_mode` is omitted or `None`, the Toolbox still uses discovered metadata, but the defaults have
changed. A tool with missing approval metadata now requires approval, where it previously did not. A `never`
filter with `read_only` no longer grants an exemption. An `always` filter requires approval when its
tool-name criteria match, regardless of the remote `readOnlyHint`. Review affected tools before upgrading. Keep
the new approval requirement unless your application can independently verify which tools to exempt; in that
case, supply an explicit policy for those tools. Existing explicit policies still replace metadata handling.

If metadata refresh fails, the Toolbox revokes cached exemptions and blocks tool calls until discovery
succeeds. Metadata-derived functions are bound to the identity that discovered them. If your application
caches these functions, obtain them again under the current caller's identity instead of reusing them across
callers. See [Toolbox tool approvals](README.md#toolbox-tool-approvals).

Validated **invocation-time** Toolbox OAuth consent errors now enter the native user-input-required flow.
For Responses, use `store=true`: the response is incomplete and contains `oauth_consent_request` alongside paired
tool results. Completed sibling results are retained; the protected operation is not automatically retried.
After the user completes consent, continue the same conversation or response chain with a new user turn.
Do not fabricate an `mcp_approval_response` for a consent link: OAuth consent and native function-policy approval
are separate steps, and a tool may need both. Code calling Toolbox directly may now receive
`UserInputRequiredException`; do not turn it into an automatic retry. Generic MCP tools do not gain this
Foundry-specific error translation.

### Verify persisted-state compatibility for the actual old and new versions

Do not infer persistence compatibility from the label “pre-RC.” Hosting state formats and namespace policies can
change across prereleases. Inspect the old and new implementations and the application's actual stored
data: determine whether hosted keys are scoped to both trusted user and sandbox, whether state is serialized as
an `AgentSession` or workflow checkpoint, which schema/namespace version it uses, and whether writes use
conditional create/ETag semantics. Preserve compatible state when both versions agree; do not delete all state
or require fresh conversations without evidence that the new version cannot read it.

If the old version uses the legacy unscoped `agent_sessions`, `invocation_sessions`, `checkpoints/<context_id>`, or
separate approval data described here, and the new version has no migration path for those records, start fresh
Responses conversations and Invocations sessions or design a separate migration that proves original user and
sandbox ownership. The independent AgentServer response store is not automatically migrated by this package.
Back up state and define cutover/rollback behavior; do not assume new-version pending approval snapshots can
be round-tripped through the pre-RC adapter.

**Invocations agent sessions move to the `agent_sessions` store.** Without `agent_session_store_provider`,
`InvocationsHostServer` now uses the default `agent_sessions` store, as `ResponsesHostServer` does, and
prefixes its keys with `invocations/`. The pre-RC host used the store `invocation_sessions` with unprefixed
keys. A deployed host that relies on the default therefore starts every session empty after
the upgrade: history, provider state, and pending approvals in the old store are not read. To keep them, pass
`agent_session_store_provider=AgentSessionStoreProvider(store_name="invocation_sessions")`; a supplied provider
keeps unprefixed keys. Do not give one store name to a Responses host and an Invocations host through your own
providers: only the Invocations host's default provider adds the prefix.

Also verify that retained native workflow checkpoints use the same graph identity and checkpoint codecs, and
that application custom providers preserve scoped isolation, session serialization, existing-snapshot reads,
create-only writes, and ETag conditions. Unconditional upserts are not equivalent.
A custom `SessionStore` must raise `AgentSessionConflictError` from `set` when a conditional write loses. The
agent hosts recognize the conflict by this type. A store that raised `RuntimeError` with the default store's
message text was recognized by the Responses host before; it now gets a server error until it raises the new class.
The new `AgentSessionStoreProvider` described here caches hosted storage clients; hosts close their own
default provider. If the new package exposes this behavior and the application supplies its own provider,
call `await provider.aclose()` on its owning event loop when finished. Do not close it per request or expect
the host to own it.

If the application copied the custom Cosmos storage sample, update it as well: its container must use
`/scope_key` and a positive `defaultTtl` (seconds); verify the new sample and package requirements before
applying these settings. This is a sample policy, not a universal requirement that every custom backend use
Cosmos or that specific TTL.

## 9. Update deployment and session-routing configuration where applicable

The RC-era samples replace separate `agent.manifest.yaml` / `agent.yaml` deployment definitions with unified
`azure.yaml`. Compare the old and new deployment templates and current Foundry/azd requirements; this is
not a requirement to rename an unrelated application YAML file or to reprovision an existing project.

- Use the azd version, Foundry extensions, and extension identifiers declared by the new template and
  supported by current deployment documentation; do not copy old version pins or extension identifiers blindly.
- Replace `azd ai agent init -m <agent.manifest.yaml>` with
  the new template's supported initialization command. For a remote template, use a URL pinned to the
  intended new version when reproducibility matters, rather than assuming a moving default branch contains
  the desired template.
- Transfer the application's name, startup command, protocol, environment, connections/tools, resources, and
  packaging settings into the matching new template's structure. Do not replace custom settings
  wholesale with the Basic sample.
- Compare protocol versions independently of the Python package API. Where the old and new protocols
  differ, follow the service's protocol migration as well; do not treat a hosting package upgrade as a
  protocol-version change by itself.
- Compare model deployment selection and environment-variable mappings in the new template. Reuse an
  existing model when supported and appropriate; keep local project/model configuration required by the
  application.
- Review the `ai-project` service before `azd provision`: model deployment declarations can create billable
  resources even with an existing project. Provisioning is not a prerequisite when resources already exist.
  `azd deploy` remains the deployment command.
- Carry over `.azdignore` and the relevant `.dockerignore`/`.agentignore` protections. Never upload local `.env`,
  credentials, or virtual environments. Container samples use ACR remote builds; use `docker.remoteBuild: false`
  if intentionally building locally, and retain the appropriate deployment permissions.

Hosted Responses requires trusted platform user/call IDs and the sandbox identity expected by the new host.
The Invocations API described here also supports the platform-routed `agent_session_id` query when
`FOUNDRY_AGENT_SESSION_ID` is absent, but only if it is explicit, nonempty, unique, and matches request context.
If configured, all IDs must match. Body/header IDs and generated fallback IDs are not substitutes. Existing
deployed clients must preserve the sandbox across turns; an outer response ID is not a sandbox ID.

Local hosting is for a single developer, not production self-hosting: there is no authentication or trusted
caller identity. Bind `server.run(host="127.0.0.1")` on shared networks; the AgentServer SDK default binds all
interfaces. Local JSON state roots remain unchanged. Do not expose local stores as a multi-user persistence boundary.

## 10. Acceptance checklist

Run these checks against the migrated application's actual host/client combinations, not just package examples:

- Imports and host construction contain no removed names/kwargs. Factories receive the right request type;
  workflow factories return fresh graphs with stable identity. Caller-owned cleanup still runs at shutdown.
- Assert the **effective inner options** for omitted and supplied model, temperature, token limit, tools,
  instructions, and provider extensions. Check both foreground and streamed calls. Unexpected caller settings
  must not silently change inference or storage. Test malformed parser values and intentional client errors.
- Exercise accepted and rejected roles/content/references. Include attachment URI schemes used in existing
  Responses requests and typed workflow replies. Confirm a custom parser does not inadvertently restore
  caller-written instructions or tool calls. Check default-parser `extra_fields` behavior separately.
- If the agent has tools that the caller runs, test the full round trip with the parser that accepts tool
  results, and confirm that a tool result for a call that waits for approval is rejected.
- For Invocations, test the migrated `messages` body or deliberate compatibility parser, JSON success/errors,
  fragmented SSE, heartbeat comments, finalization/persistence failures, and absence of `done` on failure.
  Read errors as the object `{"message", "code", "status"}` and decide by `code`. Send two requests for one
  session at the same time and confirm that the client sends the rejected one again after
  `conversation_locked`. If the agent can pause, test the `request_info` frames and the reply.
- For every selected history mode, run a stored two-turn conversation and a `store=false` request. Verify the
  selected history owner, no duplicate replay, correct outer-ID polling/continuation, and no unintended inner
  storage. Exercise custom-provider serialization, conflicting writes, and cleanup.
- Issue fresh approvals, answer a complete mixed approve/reject batch, test invalid/incomplete replies, and check
  for subsequent queued approvals. Verify allowed/disallowed consent origins and trusted Toolbox endpoints.
  If you rely on Toolbox metadata, test missing metadata and failed refresh. Verify tool discovery for each
  caller identity and confirm that the Toolbox rejects reuse of a metadata-derived function by another caller.
  Exercise application side-effect deduplication rather than assuming host-level exactly-once dispatch.
- For native workflows, test start, complete pending replies, exact checkpoint restoration, `store=false`
  restrictions, output encoding, and identity access from tools without injected runtime kwargs. Decide
  `reclaim_superseded_state` from the storage that the application can use, and test a retry of a call ID
  whose output passes `max_stored_output_bytes`.
- For Responses clients, test incomplete/failed terminal status, native search items, citation rendering,
  failed-turn history, and consent continuation rather than treating an ended stream as success.
- If background recovery is enabled, verify saved-token/checkpoint restart behavior with durable storage and the
  actual client. Test cancellation and an interrupted side-effecting tool. A foreground mock is not evidence
  of background-submit/resume support or a live deployment.
- Verify deployment configuration preserves the intended protocol, model/environment mapping, packaging, and
  sandbox routing. Confirm the chosen state/approval cutover and rollback plan before production traffic.

For examples matching the package API in this checkout, see the [package README](README.md),
[Responses input parsing](../../samples/04-hosting/foundry-hosted-agents/responses/input_parsing/),
[Responses workflows](../../samples/04-hosting/foundry-hosted-agents/responses/workflows/),
[Invocations agent and workflow examples](../../samples/04-hosting/foundry-hosted-agents/invocations/basic/),
and [deployment samples](../../samples/04-hosting/foundry-hosted-agents/).
