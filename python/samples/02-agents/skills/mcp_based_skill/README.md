# MCP-Based Agent Skills Sample

This sample demonstrates how to discover **Agent Skills served over MCP** with an `Agent`.

## What it demonstrates

- Connecting to a remote MCP server (over streamable HTTP) that supports the
  MCP Skills extension (SEP-2640), with the SDK `SkillsClientExtension()` extension registered
  on the `mcp.Client`.
- Building a `SkillsProvider` from an `MCPSkillsSource`, which calls
  `skills/list` and constructs one skill per listed entry.
- The progressive disclosure pattern across MCP: advertise → load → read
  resources, exactly as for filesystem-backed skills.

> Each skill's `SKILL.md` body and sibling resources are fetched on demand via
> `resources/read`. The deprecated `skill://index.json` resource and `archive`
> skills are not supported. If the server does not advertise the Skills
> extension, `MCPSkillsSource` logs a warning and returns no skills.

## Running the Sample

### Prerequisites

- Python 3.11–3.15
- A [Microsoft Foundry](https://ai.azure.com/) project with a deployed model
- Azure CLI authentication (`az login`)
- A running MCP server that advertises the MCP Skills extension (see "Providing
  an MCP server" below)
- An MCP SDK build containing the Skills extension (`mcp.extensions.skills.client`)

### Setup

Set the following environment variables (in a `.env` file or your shell):

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT="https://your-endpoint.services.ai.azure.com/api/projects/your-project"
$env:FOUNDRY_MODEL="gpt-4o-mini"
$env:MCP_SKILLS_SERVER_URL="https://your-mcp-server.example.com/mcp"
```

### Run

```powershell
python mcp_based_skill.py
```

## Providing an MCP server

This sample is a **consumer**: it does not host an MCP server itself. To try
it end-to-end you need an MCP server that advertises the SEP-2640 Skills
extension, answers `skills/list`, and serves each skill's `SKILL.md` and
supporting files as `skill://` resources.

- See [`samples/02-agents/mcp/agent_as_mcp_server.py`](../../mcp/agent_as_mcp_server.py)
  for an example of hosting an MCP server via the Agent Framework.
- The Model Context Protocol working group maintains reference MCP-skills
  servers at
  [`modelcontextprotocol/experimental-ext-skills`](https://github.com/modelcontextprotocol/experimental-ext-skills).

## Security Considerations

Discovering skills over MCP means an *external* MCP server controls what skill content
(including instructions and, for script-capable skills, the scripts the agent may run)
reaches the agent. A compromised or untrustworthy server could return adversarial content
designed to manipulate the agent (indirect prompt injection) or to exfiltrate data through
skill instructions/scripts. This source is never enabled by default — connecting
`MCPSkillsSource` to a server is an explicit opt-in. Only connect to MCP servers you have
vetted and trust, and treat their responses as untrusted input.
