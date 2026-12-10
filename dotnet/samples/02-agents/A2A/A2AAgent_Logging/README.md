# A2A Agent Logging

This sample enables console logging for an existing A2A agent. It sends a message and prints the
response alongside logs showing when the agent run starts and completes.

## How logging is configured

The sample creates a console logger factory with a minimum level of `Debug` and uses it in two places:

| Configuration | Purpose |
| --- | --- |
| `GetAIAgentAsync([new Uri(a2aAgentHost).Host], agentOptions, loggerFactory: loggerFactory)` | Enables A2A protocol diagnostics, such as the warning when streaming continuation falls back to fetching the task. `agentOptions` allows plain `http` only when `A2A_AGENT_HOST` uses it, for example with the local echo agent. |
| `AsBuilder().UseLogging(loggerFactory).Build()` | Wraps the agent in `LoggingAgent`, which logs agent runs. This also applies to streaming runs. |

Normal runs produce `RunAsync invoked.` and `RunAsync completed.` at `Debug`.
A fallback warning appears only when a streaming subscription fails with `UnsupportedOperation`.

`Trace` is disabled by the sample. Enabling it logs message and response contents, as well as
agent identifiers, task IDs, and exception messages for fallback diagnostics. These can contain
private data; do not enable `Trace` in production.
`LoggingAgent` also logs propagated exceptions at `Error`, including the exception object,
so disabling `Trace` does not remove sensitive details from exception logs.

## Prerequisites

- .NET 10.0 SDK or later
- A running A2A agent server that exposes an agent card and an HTTP+JSON or JSON-RPC interface

If you do not have an A2A server, you can run the
[local echo agent](https://github.com/a2aproject/a2a-dotnet/blob/main/samples/AgentServer/README.md).
For this server, set `A2A_AGENT_HOST` to `http://localhost:5048`.

## Run the sample

From the repository root:

```powershell
cd dotnet\samples\02-agents\A2A\A2AAgent_Logging
$env:A2A_AGENT_HOST="https://your-a2a-agent-host" # Replace with your A2A agent host endpoint
dotnet run
```

The sample prints the remote agent's response to "Tell me a joke about a pirate."
The echo agent repeats the prompt instead of generating a joke.

For other A2A scenarios, see the [A2A samples](../README.md).
