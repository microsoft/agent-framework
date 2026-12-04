# Responses request hooks

This sample shows how to run code for each request and around each run of a `ResponsesHostServer`
agent. It leaves out the Dockerfile, `azure.yaml` and other deployment files; see the
[basic sample](../basic/) and the [parent hosting guide](../../README.md) for those.

The host has no separate hook around the response event stream. Use two existing extension points:

- **A request-aware factory.** The host calls it once for each request with a `ResponsesRequest`.
  Read `client_headers` (the forwarded `x-client-*` headers, lowercase and caller-supplied) and
  `is_recovery` (true when a background response restarts after a crash) to set up the run.
- **Agent middleware.** After `call_next()`, `context.result` is a `ResponseStream`, because the host
  always runs the agent with streaming. Register `with_update_transform` for each update,
  `with_result_transform` for the final `AgentResponse`, or `with_cleanup_hook` for work that must run
  however the stream ends.

An exception raised by the middleware or a hook fails the run, and the host returns `response.failed`.

## Run

Set `FOUNDRY_PROJECT_ENDPOINT` and `FOUNDRY_MODEL` in `.env`, then run `python main.py`. The host
listens on `http://localhost:8088`:

```bash
curl -X POST http://localhost:8088/responses \
  -H "Content-Type: application/json" \
  -H "x-client-tenant: contoso" \
  -d '{"input": "Say hello."}'
```

The host logs one audit line per response with the tenant, the number of updates and the usage.
