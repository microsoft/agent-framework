# Function tools that the caller runs

Some tools can run only on the caller's side, for example because they read the caller's device. The
agent declares such a tool without an implementation; the caller runs it and returns the result.

| File | Role |
| --- | --- |
| [main.py](main.py) | The host. It declares `get_device_battery` as a declaration-only `FunctionTool` and supplies a narrow `parse_input` that accepts user text and tool results. |
| [client.py](client.py) | The caller. It runs a matching local `get_device_battery` for each `function_call` item and continues the turn with `function_call_output`. |

## The round trip

1. The caller sends a question:

   ```json
   {"input": "How charged is my phone?", "store": true}
   ```

2. The model calls the tool. The host cannot run it, so the response ends with a `function_call` item:

   ```json
   {"id": "resp_1", "status": "completed", "output": [
     {"type": "function_call", "call_id": "call_abc", "name": "get_device_battery", "arguments": "{\"device\":\"phone\"}"}
   ]}
   ```

3. The caller runs its own function and continues from that response:

   ```json
   {
     "previous_response_id": "resp_1",
     "store": true,
     "input": [{"type": "function_call_output", "call_id": "call_abc", "output": "{\"device\": \"phone\", \"battery_percent\": 87, \"charging\": false}"}]
   }
   ```

4. The model answers with the result, for example "Your phone is at 87% and is not charging."

The caller stops with an error if a response is not completed; it never runs function calls included
in a failed or cancelled response.

## Why `parse_input` is required

The default input policy rejects `function_call_output` with HTTP 400 `invalid_value`. This host opts
in narrowly: `request.get_input_messages(allowed_roles={"user", "tool"}, allowed_content_types={"text", "function_result"})`.
Other input, such as a `system` message, fails the response with `invalid_prompt`. Without `parse_input`,
the host fails the turn with `server_error` as soon as the model calls a declaration-only tool, because
the caller could not send the result back.

The host does not check that a tool result answers a call it handed to the caller. A caller could also
supply the result of a call that the host runs itself and that an earlier turn left open. This sample is
safe because the agent has no host-run tools. Read
[Tools that the caller runs need `parse_input`](../../../../../packages/foundry_hosting/README.md#tools-that-the-caller-runs-need-parse_input)
before you combine caller-run and host-run tools.

## Run locally

From a fresh checkout, sync the workspace once, set `FOUNDRY_PROJECT_ENDPOINT` and `FOUNDRY_MODEL` (for
example in a `.env` file), sign in with `az login`, and start the host:

```bash
cd agent-framework/python
uv sync --all-extras --all-groups
cd samples/04-hosting/foundry-hosted-agents/responses/caller_run_tools
uv run --no-sync python main.py
```

In a second terminal, run the caller from the same directory:

```bash
cd agent-framework/python/samples/04-hosting/foundry-hosted-agents/responses/caller_run_tools
uv run --no-sync python client.py
```

```
Caller ran get_device_battery({"device":"phone"}) -> {'device': 'phone', 'battery_percent': 87, 'charging': False}
Agent: Your phone is at 87% and is not charging.
```

`client.py` uses the OpenAI client against `http://localhost:8088`; set `AGENT_BASE_URL` for another
address. For a deployed agent, create the client with `project.get_openai_client(agent_name=...)` as in
[the Basic client](../basic/client.py); the loop stays the same.
