---
status: proposed
contact: jpalvarezl
date: 2026-12-09
deciders: jpalvarezl, eavanvalkenburg
---

# Load Agent Skills from MCP servers in Python

## Context and Problem Statement

An MCP server can publish [Agent Skills](https://agentskills.io/specification): folders of instructions
(`SKILL.md`) and supporting files. The [MCP Skills extension](https://skills.extensions.modelcontextprotocol.io/)
([SEP-2640](https://modelcontextprotocol.io/seps/2640-skills-extension)) defines how. It builds on
[MCP resources](https://modelcontextprotocol.io/specification) and adds `skills/list` and `skills/get`.

Python agents need to load these skills safely, with the same tools and connections they already use for MCP.
.NET added this feature in [PR #10275](https://github.com/microsoft/agent-framework/pull/10275) without an ADR.
This ADR records the Python behaviour and where it differs from .NET.

## Decision Drivers

- Follow the MCP Skills extension and use the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk).
- Treat server content as untrusted.
- Reuse existing MCP tools, connections, and security settings.
- Stay close to .NET unless Python has a good reason to differ.

## Considered Options

- Use `skills/list` only, like .NET.
- Use `skills/list`, and fall back to the older `skill://index.json` resource for servers that don't support it.

## Decision Outcome

Use `skills/list` only, like .NET. Python does not read `skill://index.json` and does not support `archive` skills.
We first planned to keep the index as a deprecated fallback and remove it in
[#9452](https://github.com/microsoft/agent-framework/issues/9452). We removed it now instead, because the Foundry
Toolbox, the last user of the index, now discovers skills through the Skills extension.

### How it works

- **Discovery.** `MCPSkillsSource` calls `skills/list` only when both are true: the client registered the SDK
  `SkillsClientExtension()` extension, and the server advertises the Skills extension. The server advertising it is not enough,
  because the Python SDK can send `skills/list` only through a registered extension. Errors from that call are
  raised. If either condition is missing, the source logs a warning that names the cause and returns no skills.
- **Reading files.** Skills load their files only when needed. A skill with a file list (manifest) can read only
  those files, and each file's size and hash are checked. A `dynamic` skill can read any safe path inside its
  folder. Directory listing works only when the server sets `directoryRead: true`. The front matter in `SKILL.md`
  must match what the server listed.
- **Safety.** `MCPSkillsSourceOptions` sets limits so a large or misbehaving server can't flood the agent:
  a time limit on listing skills or a directory (`mcp_skill_discovery_timeout`), the number of skills published
  (`max_discovery_items`), and the number and total size of files per skill (`max_skill_resources`,
  `max_skill_size_bytes`). Directory listings returned to the model are also capped at 64 KiB.
  The framework requests one page at a time through the MCP SDK. Listing skills follows the same budgets as MCP
  tool and prompt discovery while it pages: at most 100 pages, and at most `max_discovery_items` received entries
  (repeated URIs included). The page budget is checked before each further request, and exceeding either budget
  fails discovery without publishing a partial catalog. Reading a directory follows every page, because the SDK's
  own `read_directory()` stops after 100 pages; its entry and size limits apply after the fetch completes. Both are
  also bounded by `mcp_skill_discovery_timeout` for the whole call and the client's request timeout for each page.
  None of these limits bound the size of one server response.
  A server's `allowed-tools` value never grants permissions.
- **Caching.** Reads use the SDK response cache, which follows the server's `ttlMs` and `cacheScope`. Each client
  has its own cache, and a reconnect starts a new one. If cached content fails a check, the file is read again once,
  bypassing the cache. If it still fails, the read fails. The skill list itself is not cached: `SkillsProvider` never
  wraps a source you pass in, so each run lists skills again with the current user's headers. Don't wrap a
  tool-backed source in `CachingSkillsSource` unless the cache is keyed per user and refreshed, because cached
  skills can be shown to other users and stay tied to a closed client after a reconnect.
- **Connections.** Each listed skill stays tied to the client that listed it. The Skills extension is opt-in.
  Framework-created clients register it only when the tool is created with `extensions=["skills"]`.
  Without it, `skills_source()` raises an error right away, so the mistake shows up early. Clients created by the
  caller must register the SDK `SkillsClientExtension()` extension themselves. A caller-supplied `ClientSession` is rejected with a
  `TypeError`, because it can't use extensions (see [ADR 0050](0050-python-mcp-v2-client-lifecycle.md)).
- **From an MCP tool.** `MCPTool.skills_source()` and `SecureMCPToolProxy.skills_source()` create a source that
  uses the tool's connection. On HTTP tools, each skill request uses the same request headers and connection
  checks as other tool calls. Its `header_provider` gets the current agent run's `function_invocation_kwargs`, for
  both skill discovery and the skill tools, so a shared tool lists and reads skills as the current caller. The
  security proxy adds its labels to skill content.

### Differences from .NET

| Python | .NET | Why |
|---|---|---|
| Uses the SDK response cache, plus one fresh re-read on a failed check. The skill list is not cached. | Own TTL cache, with optional per-user partitions | The Python SDK already caches by `ttlMs` and `cacheScope`, so a second cache would duplicate it. |
| The client must register the Skills extension | Checks only the server's capabilities | The Python SDK sends `skills/*` requests only through a registered extension. |
| `skills_source()` on MCP tools | Source built from an `McpClient` | Python agents usually hold an MCP tool, not a client, so the tool shares its connection, headers, and security labels. |

### Consequences

- Good: Python matches .NET, and there is only one way to discover skills.
- Good: Skill requests follow the same connection, header, and security rules as other MCP calls.
- Bad: Servers that publish only `skill://index.json`, or serve `archive` skills, no longer work. Callers that pass a
  `ClientSession` must switch to `mcp.Client`.
- Bad: Without a skill-list cache, each run lists skills again, which costs one extra request.
