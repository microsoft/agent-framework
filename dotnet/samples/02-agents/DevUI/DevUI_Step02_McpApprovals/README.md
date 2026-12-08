# DevUI Step 02 - Hosted MCP Tools and Tool Approvals

This sample demonstrates hosted Model Context Protocol (MCP) tools and human-in-the-loop tool approvals in DevUI using the Azure OpenAI Responses API.

## What this sample demonstrates

- Configuring `OpenAIClient.GetResponsesClient().AsIChatClient(...)` so agents can use `HostedMcpServerTool`.
- Registering an `AgentSessionStore` with `WithInMemorySessionStore(...)` so DevUI can preserve pending approval requests and continue execution across separate HTTP requests.
- Running hosted MCP tools against the public Microsoft Learn MCP server (`https://learn.microsoft.com/api/mcp`) in both approval-required (`AlwaysRequire`) and auto-approved (`NeverRequire`) modes.
- Comparing hosted MCP approvals with local `ApprovalRequiredAIFunction` approvals in the same DevUI instance.

## Configuration

Set the following environment variables:

- `AZURE_OPENAI_ENDPOINT` - Your Azure OpenAI endpoint URL (required)
- `AZURE_OPENAI_DEPLOYMENT_NAME` - Your deployment name (defaults to `gpt-5.4-mini`)

## Running the Sample

1. Sign in with Azure CLI (`az login`) and set `AZURE_OPENAI_ENDPOINT`.
2. Run the application:
   ```bash
   dotnet run
   ```
3. Open your browser to https://localhost:50526/devui.
4. Select one of the agents from the dropdown and start chatting.

## Sample Agents

- **`mcp-docs-approval`**: Uses `HostedMcpServerTool` (`microsoft_learn` / `microsoft_docs_search`) with `ApprovalMode = AlwaysRequire` and an in-memory session store. Try asking: *"Summarize Microsoft Agent Framework MCP tool documentation."* DevUI displays an approval prompt before the server executes the MCP tool, and records the `mcp_approval_request` and `mcp_call` items in the Responses output and Debug Events panel.
- **`mcp-docs-auto`**: Uses the same `HostedMcpServerTool` with `ApprovalMode = NeverRequire` so the Responses service executes the MCP tool automatically and streams the resulting `mcp_call` item.
- **`local-function-approval`**: Wraps a local `get_weather` tool in `ApprovalRequiredAIFunction` with an in-memory session store. Try asking: *"What is the weather in Seattle?"*

## Session storage and isolation note

Tool approvals arrive in a separate HTTP request after the initial response completes, so any agent using `ApprovalRequiredAIFunction` or `HostedMcpServerTool` with approval requires an `AgentSessionStore`.

This single-user local sample configures `WithInMemorySessionStore(configureIsolation: o => o.AllowMissingIsolationKey = true)` because no `IsolationKeyProvider` is registered. For multi-user or production hosts, configure an authenticated `IsolationKeyProvider`, use a persistent `AgentSessionStore` via `WithSessionStore(...)`, and do not set `AllowMissingIsolationKey`.
