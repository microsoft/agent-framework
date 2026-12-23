# Native Responses workflows

This sample hosts built Agent Framework workflows directly with
`ResponsesWorkflowHostServer(workflow=..., parse_input=...)`; it does not wrap them
with `.as_agent()`.

- [`main.py`](main.py) parses a typed `SloganRequest`, builds fresh agents,
  clients, credentials, executors, and a graph for every hosted request, and
  keeps stable workflow/executor IDs so a later turn can restore its exact
  checkpoint.
- [`approval.py`](approval.py) pauses on an approval request and resumes only
  after the caller answers the complete pending reply batch. Its "publish"
  operation is deliberately simulated and makes no external change.

The Foundry sandbox (`agent_session_id`) is the trusted user-isolation boundary.
Responses `response.id`/`previous_response_id` select caller-visible turns
inside that sandbox. The MAF checkpoint ID is private workflow state and is
bound to the exact outer response; none of these IDs is a downstream model
`service_session_id`.

The workflow host requires a request-aware factory, even for one-shot execution.
A built `Workflow` instance is rejected at construction, not cloned. Every factory invocation
must create fresh mutable resources, while workflow names and executor IDs
remain stable. `store=False` is one-shot and cannot expose a resumable pause.

## Run locally

Both entry points listen on `http://localhost:8088`; run one at a time. They use
the current workspace packages, so sync the workspace once from a fresh checkout
(see [Running the Agent Host Locally](../../README.md#running-the-agent-host-locally)):

```bash
cd agent-framework/python
uv sync --all-extras --all-groups
cd samples/04-hosting/foundry-hosted-agents/responses/workflows
```

Locally there is no platform-assigned sandbox. Set a stable
`FOUNDRY_AGENT_SESSION_ID` so that a later turn resolves the same scoped
checkpoint; without it every request gets a new generated sandbox ID and a
continuation fails with `invalid_prompt`.

### `main.py`: typed slogan request

`main.py` calls a Foundry model. Set `FOUNDRY_PROJECT_ENDPOINT` and
`FOUNDRY_MODEL` (for example in a `.env` file) and sign in with `az login`.

```bash
FOUNDRY_AGENT_SESSION_ID=local-dev uv run --no-sync python main.py
```

The input text is a JSON `SloganRequest` with `topic` and an optional `style`:

```bash
curl -X POST http://localhost:8088/responses \
  -H "Content-Type: application/json" \
  -d '{"input":"{\"topic\":\"an affordable electric SUV\",\"style\":\"retro\"}","store":true}'
```

### `approval.py`: stored approval pause and resume

`approval.py` needs no model or Azure credentials; its "publish" step is simulated.

```bash
FOUNDRY_AGENT_SESSION_ID=local-dev uv run --no-sync python approval.py
```

1. Start the workflow with a JSON `PublicationRequest` containing `summary`.
   Use `store: true`; `store: false` is one-shot and cannot expose a resumable
   pause.

   ```bash
   curl -X POST http://localhost:8088/responses \
     -H "Content-Type: application/json" \
     -d '{"input":"{\"summary\":\"Q3 results\"}","store":true}'
   ```

   The response completes with a pending approval request (abridged):

   ```json
   {
     "id": "caresp_...F15p",
     "status": "completed",
     "output": [
       {
         "type": "mcp_approval_request",
         "id": "mcpr_...gD8IQ8PD",
         "server_label": "agent_framework",
         "name": "publish_summary",
         "arguments": "{\"summary\": \"Q3 results\"}"
       }
     ]
   }
   ```

2. Resume with an `mcp_approval_response` whose `approval_request_id` is the
   returned `mcpr_...` item ID. Set the outer `previous_response_id` to the
   paused response's `id` and keep `store: true`:

   ```bash
   curl -X POST http://localhost:8088/responses \
     -H "Content-Type: application/json" \
     -d '{
       "input": [{"type": "mcp_approval_response", "approval_request_id": "mcpr_...gD8IQ8PD", "approve": true}],
       "previous_response_id": "caresp_...F15p",
       "store": true
     }'
   ```

   The workflow restores the exact checkpoint for that response and yields its
   typed result (abridged):

   ```json
   {
     "previous_response_id": "caresp_...F15p",
     "status": "completed",
     "output": [{"type": "structured_outputs", "output": {"summary": "Q3 results", "approved": true}}]
   }
   ```

   Send `"approve": false` to get `"approved": false` instead.

The caller must answer the complete pending reply batch. Reusing an old, forged,
duplicate, partial, cross-user, or cross-sandbox reply is rejected.

### Invalid typed input

Both parsers translate a pydantic `ValidationError` to `InvalidHostedRequest`,
so malformed input fails the response with the caller-visible `invalid_prompt`
code and the parser's message instead of `server_error`:

```bash
curl -X POST http://localhost:8088/responses \
  -H "Content-Type: application/json" \
  -d '{"input":"not json","store":true}'
```

```json
{"status": "failed", "error": {"code": "invalid_prompt", "message": "Input must be JSON text such as {\"summary\": \"Q3 results\"}."}}
```

For Foundry deployment instructions, see the
[parent README](../../README.md#deploying-the-agent-to-foundry).
