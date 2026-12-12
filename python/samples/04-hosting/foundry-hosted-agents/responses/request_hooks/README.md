# Responses request hooks

This sample shows how to run code for each request and around each run of a `ResponsesHostServer`
agent. It leaves out the Dockerfile, `azure.yaml` and other deployment files; see the
[basic sample](../basic/) and the [parent hosting guide](../../README.md) for those.

The host has no separate hook around the response event stream. Use two existing extension points:

- **A request-aware factory.** The host calls it once for each request with a `ResponsesRequest`.
  Read `client_headers` (the forwarded `x-client-*` headers, lowercase and caller-supplied) and
  `is_recovery` (true when a background response restarts after a crash) to set up the run.
- **Agent middleware.** Normal runs return a `ResponseStream` after `call_next()`, regardless of the
  outer Responses `stream` setting. Register `with_update_transform` for each update,
  `with_result_transform` for the final `AgentResponse`, or `with_cleanup_hook` for work that must run
  however the stream ends. With `background_source="inference_service"`, provider-background submission
  and polls instead return an `AgentResponse` per run. Stream hooks are unavailable, and a result can
  represent an intermediate poll rather than the completed outer response.

An exception raised by the middleware or a hook fails the run, and the host returns `response.failed`.

## Run

This sample uses the current workspace packages and has no `requirements.txt`. From a fresh checkout,
sync the workspace once, set `FOUNDRY_PROJECT_ENDPOINT` and `FOUNDRY_MODEL` in `.env`, sign in with
`az login`, and run the host:

```bash
cd agent-framework/python
uv sync --all-extras --all-groups
cd samples/04-hosting/foundry-hosted-agents/responses/request_hooks
uv run --no-sync python main.py
```

The host listens on `http://localhost:8088`:

```bash
curl -X POST http://localhost:8088/responses \
  -H "Content-Type: application/json" \
  -H "x-client-tenant: contoso" \
  -d '{"input": "Say hello."}'
```

The host logs each agent result with the tenant, the number of streaming updates and the usage. Provider-background
runs can log more than once for an outer response.
