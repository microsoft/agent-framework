# Foundry Toolbox via MCP

This sample shows how to use a Foundry Toolbox by pointing an `McpClient` at the toolbox's MCP endpoint. The agent discovers the toolbox's tools at runtime and invokes them locally over MCP.

## What this sample demonstrates

- Creating a Foundry toolbox version with tool search enabled (`ToolSearchToolboxTool`) via `AIProjectClient.AgentAdministrationClient.GetAgentToolboxes()`
- Connecting to that exact toolbox version's MCP endpoint via Streamable HTTP transport
- Injecting a fresh Azure AI bearer token (`https://ai.azure.com/.default`) on every MCP request
- Passing the discovered MCP tools (`tool_search` and `call_tool`) to `AIProjectClient.AsAIAgent(...)`

## Prerequisites

- A Microsoft Foundry project (the sample creates a toolbox version for you on startup)
- An authenticated Azure identity with the **Foundry User** role on the project (for example, sign in with `az login`)

Set the following environment variables:

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT="https://your-foundry-service.services.ai.azure.com/api/projects/your-foundry-project"
$env:FOUNDRY_MODEL="gpt-5.4-mini"
```

The sample creates a version of `research_toolbox` on startup, then connects to
`{FOUNDRY_PROJECT_ENDPOINT}/toolboxes/research_toolbox/versions/{version}/mcp?api-version=v1`.
Existing versions are not deleted. Review and remove sample versions in your
Foundry project when you no longer need them.

## Tool search

`ToolSearchToolboxTool` enables the toolbox's `tool_search` and `call_tool`
meta-tools. The agent searches for relevant capabilities before invoking a
discovered tool, rather than receiving all underlying tool definitions initially.
The sample prints the initial MCP tool names; expect those two meta-tools.
Remove `new ToolSearchToolboxTool()` from the creation helper to compare ordinary
toolbox discovery.

To always expose specific tools alongside `tool_search` and `call_tool`, or to
improve search ranking with extra keywords, populate `ToolConfigs` on
`McpToolboxTool` using `Azure.AI.Extensions.OpenAI.ToolConfig`:

```csharp
mcpTool.ToolConfigs["<tool_name>"] = new ToolConfig
{
    Pin = true,
    AdditionalSearchText = "keywords that help match user queries",
};
```

This demonstrates [Foundry toolbox tool search](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/tool-search?pivots=dotnet),
not the separate request-scoped deferred-tool feature of the OpenAI Responses API.
The existing MCP integration handles discovery and invocation without adding a
new Agent Framework tool-search API.

## Run the sample

```powershell
dotnet run
```
