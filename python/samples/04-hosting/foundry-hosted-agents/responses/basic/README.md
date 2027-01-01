# Responses agents: history, storage, and options

The **outer** Responses request decides whether the hosted response is stored. The developer separately selects
who supplies the agent's model history:

| Entry point | `history_source` | Model history |
| --- | --- | --- |
| [main.py](main.py) | `"host_managed"` | The outer Responses transcript; the inner client runs with `store=False`. |
| [service_history.py](service_history.py) | `"inference_service"` | Only new input goes to the model; its private `service_session_id` persists for later turns. |
| [agent_history.py](agent_history.py) | `"agent_managed"` | This agent opts into `InMemoryHistoryProvider` with `default_options={"store": False}`; another `"agent_managed"` configuration with `store=True` can use service history instead. |
| [options.py](options.py) | `"host_managed"` | The hook removes the caller's token limit so the agent default is used. |
| [provider_background.py](provider_background.py) | `"inference_service"` | `background_source="inference_service"` opts into provider background; `background_recovery=True` permits recovery after a saved token. |

For the same two stored requests—first **"My name is Ada"**, then **"What is my name?"** with the first
response's `previous_response_id`—the modes differ at the *model* boundary. `main.py` replays both
the first user message and the first assistant output before the follow-up. `service_history.py`
sends only the follow-up and privately resumes the service thread returned by the first call.
`agent_history.py` sends the follow-up plus earlier messages loaded from `InMemoryHistoryProvider`
inside the persisted MAF session. With `history_source="agent_managed"`, the agent's storage default determines
whether it uses that provider or downstream service storage; the host does not force either one on
stored requests. In none of these cases is the caller's `response.id` the
downstream service ID.

Run one entry point at a time. `azure.yaml` targets `main.py`; select another script to deploy a different
mode. Set `FOUNDRY_PROJECT_ENDPOINT` and `FOUNDRY_MODEL` in `.env` and sign in with `az login`.
`requirements.txt` needs a published hosting release with this API (`>=1.0.0a260630`); until then, run
against the workspace from a fresh checkout:

```bash
cd agent-framework/python
uv sync --all-extras --all-groups
cd samples/04-hosting/foundry-hosted-agents/responses/basic
uv run --no-sync python main.py
```

Follow the [parent hosting guide](../../README.md#running-the-agent-host-locally) for the other local
options and deployed setup.

## Outer response storage and background

`store=True` makes a response retrievable at `GET /responses/{response.id}` and available for continuation using
`previous_response_id` or a `conversation`. For a local two-turn example, capture the `"id"` returned by the
first request and use it in the second; keep the same Foundry sandbox when deployed:

```bash
curl -X POST http://localhost:8088/responses -H "Content-Type: application/json" \
  -d '{"input": "My name is Ada", "store": true}'
curl -X POST http://localhost:8088/responses -H "Content-Type: application/json" \
  -d '{"input": "What is my name?", "store": true, "previous_response_id": "REPLACE_WITH_FIRST_RESPONSE_ID"}'
```

The *same* outer request works with any of the three host entry points above; only the source of
inner model history changes. `store=True` does **not** choose inner history. With `store=False`, the response
is one-shot: the host writes no MAF session, approval, or conversation state, and it does not request inner service
storage. Application-owned tools and other external services can still have their own side effects. If a custom
agent or external history provider cannot guarantee that boundary, the host rejects the unstored request.

`background=True` requires `store=True` and returns the **outer** `response.id` as the polling handle. Normal agent
background runs inside AgentServer even if the chat client cannot run in the background. Without durable inner
continuation, a process crash can leave such a response unfinished. The optional
[provider_background.py](provider_background.py) opts a storing Responses client into its *separate* background
mode. The host persists the provider's token privately while polling. `background_recovery=True` permits recovery
after a host restart only once that token has been saved; with the default `False`, the host does not resume the
provider continuation after a restart. This is a reliability option, not an access-control feature. Recovery can
replay work after the last saved token, so local tools with side effects must be
idempotent. It is incompatible with steering. Polls keep the original model
options and `background=True`, including when a tool loop submits
its next leg. Each new private token is saved with the completed tool transcript and usage; recovery replays only
output that was not checkpointed. Saved final output can finish an interrupted outer response without another
provider call, even if that response already committed the conversation head. A crash between a local tool side
effect and saving the next private token can still replay that tool; use idempotent tools or avoid this mode for
side-effecting local tools. The deployed identity
needs Foundry User permission on the project for private provider polling.

[client.py](client.py) shows stored conversation turns, an unstored request, and background polling. It also needs
`FOUNDRY_AGENT_NAME` and Azure CLI authentication. For a local host, a simple multi-turn request is:

```bash
curl -X POST http://localhost:8088/responses -H "Content-Type: application/json" \
  -d '{"input": "Hello", "store": true, "conversation": "my-conversation"}'
```

Send another request with the same `conversation` to continue. When deployed, keep the same Foundry sandbox:
`agent_session_id` is a **platform** session, not the outer `response.id` or the private
`AgentSession.service_session_id`. A `conversation` binds that sandbox; with a bare `previous_response_id`, also
forward the earlier response's `agent_session_id`. Older unscoped hosted MAF state is not migrated; start a new
conversation after upgrading (see the [package state guide](../../../../../packages/foundry_hosting/README.md#state-store)).
For `"inference_service"` and `"agent_managed"` history, a stored named turn claims the conversation before inner dispatch: concurrent
turns fail rather than mutating the same service thread. An invalid input does not consume a
`previous_response_id` parent. If a named turn fails or is cancelled after dispatch, start a new conversation;
the existing thread may have changed even if its outer response did not complete.

## Options and compatibility

By default, the host does not forward CreateResponse generation fields such as `temperature`,
`max_output_tokens`, or `extra_body` values to the agent; the agent's own `default_options` apply. Unconsumed fields
are logged and ignored (`extra_fields="warn"`, the default); use `extra_fields="ignore"` to silence the warning or
`"error"` to fail the response. To accept caller settings, supply `parse_input(request)` returning an
`ParsedHostedAgentRequest(messages, options)`. In [options.py](options.py), the parser forwards only `temperature`,
so a caller's `max_output_tokens=300` is ignored and the model receives the agent's `max_tokens=256` default.
The parser owns its options and should allowlist caller-controlled settings. The host does not filter option keys
or inspect `extra_body`; developer-provided transport overrides can affect storage and history. A custom parser
also replaces the host's default input validation, so [options.py](options.py) calls
`request.get_input_messages(allowed_roles={"user"})` to keep rejecting caller-supplied system, developer,
assistant, and tool items.

`history_source="host_managed"` and `history_source="agent_managed"` retain their existing meaning without a
deprecation warning. For **stored** requests, `"agent_managed"` passes only new input to the agent, whose
developer-owned defaults may choose either a HistoryProvider **or downstream service storage**.
`history_source="inference_service"` explicitly requires service-managed history and overrides the agent's
`store` default on stored requests. The constructor accepts `response_store=` for the outer storage
*backend*, not `store=`. The removed alias does not affect the caller's per-request `store` flag.
