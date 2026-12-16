# MCP Hosting Helpers (`agent-framework-hosting-mcp`)

Side-effect-free adapters and conversion helpers for hosting Agent Framework
agents and workflows through the native MCP SDK.

## Public API

- `AgentMCPTool(target, ...)` generates one native MCP `Tool` from an agent,
  converts and executes calls, and optionally persists sessions through an
  existing `AgentState`.
- `WorkflowMCPTool(target, ...)` derives one native MCP `Tool` from a workflow's
  single start-executor input type and converts completed workflow outputs.
- `mcp_to_run(arguments, *, argument_name="task",
  chat_option_arguments=())` converts MCP tool arguments to `AgentRunArgs` and
  copies only explicitly selected arguments into chat options.
- `mcp_from_run(result)` converts an Agent Framework response or message to MCP
  `ContentBlock` values.

## Boundary

This package does not provide a server, routes, transport lifecycle,
authentication, authorization, session-key policy, concurrency policy, or
outbound delivery. Applications compose the adapter and conversion helpers
with native MCP SDK constructs.

`AgentMCPTool` generates and validates the schema for its single agent tool.
`call_tool(...)` rejects schema-invalid arguments before conversion, agent
execution, or session-store access. It does not register that schema with a
server. Applications call `await adapter.list_tools()` and
`await adapter.call_tool(...)` from native MCP handlers. Direct
`mcp_to_run(...)` conversion does not perform schema validation.

Parameter schemas are trusted application configuration. Validation is
synchronous and has no execution timeout; applications must choose regex
patterns with predictable matching time for caller-controlled values and
property names. Schema enforcement does not provide execution isolation.

`WorkflowMCPTool` owns only the schema derived from the start executor. It
requires exactly one input type. Workflow factories and continuation policy
remain application-owned. Pending external-input requests return an
`is_error` result because the adapter does not own a human-in-the-loop
continuation contract.

Both `call_tool(...)` methods return `CallToolResult(is_error=True)` with the
fixed text `Error executing tool <name>` when target resolution, input
conversion, the session store, or the run fails, and log the
exception under the sensitive-data policy. Do not send exception text to MCP
clients. `MCPError` raised by the run propagates. Validation errors report JSON
paths and failed schema keywords or Pydantic error types, never input values.

When configured with `AgentState`, the adapter performs session get/run/set.
Applications still derive and authorize the session identifier and serialize
concurrent calls for the same session. `AgentMCPTool.call_tool(...,
session_owner=...)` scopes the session id with
`agent_framework_hosting.scoped_session_key` for both read and write. Do not
mix scoped and raw keys in one store.

MCP tool arguments are JSON-only and have no native multimodal content-block
union. Do not add a package-owned JSON convention for image or audio input.

`mcp_from_run(...)` intentionally returns a flat content block list. It
preserves content-level metadata, while applications own MCP result-level
metadata and structured content.

The helper targets `CallToolResult.content`. Do not add sampling-only
`ToolUseContent` to its output; MCP sampling has a separate response content
union.

Content marked with `user_input_request` makes `mcp_from_run(...)` raise
`ValueError` before conversion, including mixed text/control output.
`AgentMCPTool.call_tool(...)` translates that failure into an `is_error` result.
Conversion expects current-run output, not replayed history. Applications own
continuation and protocol error translation; the adapter still persists
configured sessions before conversion.

`CallToolResult` is a single final result. Streamable HTTP transports MCP
messages rather than partial result content; progress notifications and
experimental tasks remain application-owned protocol concerns.
