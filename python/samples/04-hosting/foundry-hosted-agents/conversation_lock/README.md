# One turn at a time: `conversation_locked`

The Foundry hosts run one turn at a time for a conversation in one process. A second turn that
arrives while the first is still running is not queued: the host rejects it at once with HTTP 400
`conversation_locked`, before it runs anything. After the first turn completes, the caller can send
the rejected turn again unchanged.

| Host | Lock key | Rejection body |
| --- | --- | --- |
| `ResponsesHostServer` | The trusted user's named `conversation` | `{"error": {"message": "Another process is currently operating on this conversation. Please retry in a few seconds.", "type": "invalid_request_error", "param": "conversation", "code": "conversation_locked"}}` |
| `InvocationsHostServer` | The trusted user and the sandbox session (`agent_session_id`) | `{"error": {"message": "Another request is currently operating on this session. Please retry in a few seconds.", "code": "conversation_locked", "status": 400}}` |

A Responses request that only names a `previous_response_id` is **not** locked. Two requests that
continue the same earlier response are a legal fork, so `previous_response_id` cannot serve as a lock
key. Use a named `conversation` when turns must be serialized.

## Run the model-free demo

[main.py](main.py) needs no model, credentials or network port. A gated chat client holds the first
turn open while the demo sends a second turn on the same named Responses `conversation`, and then on
the same Invocations sandbox. It then completes the first turn and resends the second. From a fresh
checkout, sync the workspace once and run it:

```bash
cd agent-framework/python
uv sync --all-extras --all-groups
cd samples/04-hosting/foundry-hosted-agents/conversation_lock
uv run --no-sync python main.py
```

```
Responses: two turns on the same named conversation
  overlapping second turn: HTTP 400 conversation_locked
  first turn: HTTP 200 'echo: first'
  resent second turn: HTTP 200 'echo: second'
Invocations: two turns in the same sandbox session
  overlapping second turn: HTTP 400 conversation_locked
  first turn: HTTP 200 'echo: first'
  resent second turn: HTTP 200 'echo: second'
```

The AgentServer SDK still logs its warnings to stderr.

## Try it against the Basic samples

The same rejection happens with a real model. Run the [Responses Basic](../responses/basic/) host and
send two requests on one named conversation from two terminals; start the second while the first is
still running (a long prompt helps):

```bash
curl -X POST http://localhost:8088/responses -H "Content-Type: application/json" \
  -d '{"input": "Write a 500-word story.", "conversation": "conv_demo", "store": true}'
```

For the [Invocations Basic](../invocations/basic/) host, send both requests to the same sandbox:

```bash
curl -X POST "http://localhost:8088/invocations?agent_session_id=demo-session" \
  -H "Content-Type: application/json" -d '{"prompt": "Write a 500-word story."}'
```

## Lock rejection versus storage conflict

An **HTTP 400** `conversation_locked` from this check means the rejected turn **did not run**: the
host answered before it created a response or called the agent, model or tools. It is safe to wait and
send the same turn again.

The lock is process-local. When two turns reach **different** processes, the stores' conditional writes
pick the winner instead:

| Host | What the losing turn gets |
| --- | --- |
| Responses | A response that fails with `conversation_locked` (not an HTTP 400 rejection) |
| Invocations | HTTP 409 `session_conflict` (agent host) or `workflow_conflict` (workflow host) |

With the default `history_source="host_managed"`, that write happens when the turn commits, so the losing
turn may already have run its agent and tools. A blind retry would run them again. Before retrying, read
the conversation's current state and decide whether the turn is still needed, and make tools with side
effects idempotent.

See [One turn at a time](../../../../packages/foundry_hosting/README.md#one-turn-at-a-time),
[Request failures](../../../../packages/foundry_hosting/README.md#request-failures) and
[Forks, the conversation lock and repeated side effects](../../../../packages/foundry_hosting/README.md#forks-the-conversation-lock-and-repeated-side-effects)
in the hosting package README.
