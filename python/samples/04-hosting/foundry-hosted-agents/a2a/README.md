# Experimental A2A hosting samples

These samples host Agent Framework agents and workflows with the
[Agent2Agent (A2A) protocol](https://a2a-protocol.org/) v1.0 on the Foundry AgentServer, using the alpha
`agent-framework-foundry-hosting-a2a` package. Hosts serve JSON-RPC at `POST /a2a` and the agent card at
`GET /a2a/.well-known/agent-card.json`.

> [!WARNING]
> The A2A host is experimental. Its API and wire behavior may change in any release.

Run a sample from the repository's Python workspace (see the [parent guide](../README.md#running-the-agent-host-locally)):

```bash
uv run --no-sync python samples/04-hosting/foundry-hosted-agents/a2a/workflow/main.py
```

Every JSON-RPC request must select protocol version 1.0 with the `A2A-Version: 1.0` header.

## Basic agent

[`basic/main.py`](basic/main.py) needs `FOUNDRY_PROJECT_ENDPOINT` and `FOUNDRY_MODEL`. Send a message:

```bash
curl -s http://localhost:8088/a2a -H "Content-Type: application/json" -H "A2A-Version: 1.0" -d '{
  "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
  "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "Weather in Paris?"}]}}
}'
```

The reply is a task. Reuse its `contextId` in later messages to continue the same conversation; the host keeps one
MAF `AgentSession` per caller and context.

Ask the agent to book a table. The `book_table` tool requires approval, so the task ends in
`TASK_STATE_INPUT_REQUIRED` with a data part for each pending call:

```json
{"data": {"type": "function_approval_request", "request_id": "call_1", "function_call": {"name": "book_table", "arguments": {"restaurant": "Chez Paul", "people": 2}}}}
```

For guidance on designing safe agents, see [Agent Safety](https://learn.microsoft.com/agent-framework/concepts/agents/safety).

Answer on the **same task** with one data part that maps each request ID to a decision:

```bash
curl -s http://localhost:8088/a2a -H "Content-Type: application/json" -H "A2A-Version: 1.0" -d '{
  "jsonrpc": "2.0", "id": 2, "method": "SendMessage",
  "params": {"message": {"messageId": "m2", "role": "ROLE_USER", "taskId": "<task id>", "contextId": "<context id>",
    "parts": [{"data": {"responses": {"call_1": {"approved": true}}}}]}}
}'
```

## Workflow

[`workflow/main.py`](workflow/main.py) needs no model or credentials. Each task builds a fresh workflow and runs it
once with the message's single text part. The workflow outputs become one text artifact:

```bash
curl -s http://localhost:8088/a2a -H "Content-Type: application/json" -H "A2A-Version: 1.0" -d '{
  "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
  "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "hello"}]}}
}'
```

The task completes with an artifact containing `HELLO!`. Workflow tasks cannot be continued; send a new message
for another run.

See the [package README](../../../../packages/foundry_hosting_a2a/README.md) for the full host contract.
