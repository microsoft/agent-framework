# AGENTS.md

Instructions for AI coding agents working in the Python codebase.

**Key Documentation:**
- [DEV_SETUP.md](DEV_SETUP.md) - Development environment setup and available poe tasks
- [CODING_STANDARD.md](CODING_STANDARD.md) - Canonical Python engineering and API-design standards
- [samples/SAMPLE_GUIDELINES.md](samples/SAMPLE_GUIDELINES.md) - Sample structure and guidelines
- [Python function-calling loop specification](../docs/specs/004-python-function-calling-loop.md) - Required
  behavior, scenario-to-test mapping, coverage gaps, and extra validation for function-loop changes

**Agent Skills** (`.github/skills/`) — detailed, task-specific instructions loaded on demand:
- `python-development` — Python development workflow and routing to the canonical standards and task-specific skills
- `python-testing` — test structure, fixtures, async mode, running tests
- `python-code-quality` — linting, formatting, type checking, prek hooks, CI workflow
- `python-feature-lifecycle` — package-stage meaning plus staged API decorators, enums, and feature promotion
- `python-package-management` — package creation and promotion, meta-package membership, lazy loading, and versioning
- `pull-requests` — writing PR descriptions (template) and handling/resolving PR review comments
- [`agent-framework-py-release`](.github/skills/agent-framework-py-release/SKILL.md) — Python release PR workflow,
  CHANGELOG-driven package bumps, lifecycle version rules, dependency-floor validation, and the GitHub release handoff

## Maintaining Documentation

This section concerns contributor guidance, not public consumer skills.

When making changes to a package, check if the following need updates:
- The package's `AGENTS.md` file (adding/removing/renaming public APIs, architecture changes, import path changes)
- The agent skills in `.github/skills/` if conventions, commands, or workflows change

At the end of every run, re-read `AGENTS.md` and the relevant skill files and
update any guidance that the conversation revealed to be out of date,
incomplete, or misleading (renamed files, changed commands, new conventions
the user confirmed, etc.). **Before adding a new principle or rule, ask the
user whether they want it captured as a durable principle** — do not invent
team norms from a single conversation without explicit confirmation.

## Public Consumer Skills

The installable skills under `/skills/` guide high-level application-development choices. They are not documentation
or a checklist of framework behavior. Follow the
[consumer skill maintenance contract](../skills/README.md#repository-maintenance-contract). Do not update them merely
because a public API, package, sample, or implementation changed.

This restriction concerns public consumer skills, not repository task skills under `.github/skills/`.

## Terminology

- **Avoid "GA" for Agent Framework code.** Reserve *GA* for hosted services
  (e.g. "the Foundry service is GA"). For Agent Framework packages, features,
  and APIs use **"released"** or **"stable"** depending on context — these
  match the feature-lifecycle stages documented in the
  `python-feature-lifecycle` skill.

## Changelog Ownership

- Individual feature, fix, documentation, and dependency PRs must not update
  `python/CHANGELOG.md`.
- CHANGELOG entries and release sections are assembled centrally during the
  Python release-preparation workflow.

## Pull Request Description Guidance

When preparing a PR:
- Use a Conventional Commits title such as `fix(python:core-mcp): handle empty tool list`; see `CONTRIBUTING.md#pull-request-titles`.
- Follow the repository PR template at `.github/pull_request_template.md` and keep its structure/headings.
- Describe the net change relative to `main` (this is implied; do not call it out explicitly as "vs main").
- Do not add ad-hoc validation sections (for example, "Validation" or "Tests run"); CI/CD and the template checklist cover validation status.

## Quick Reference

Run `uv run poe` from the `python/` directory to see available commands. See [DEV_SETUP.md](DEV_SETUP.md) for detailed usage.

## Function-Calling Loop Changes

Changes to the Python function-calling loop, approval resume behavior, function-call history, provider
serialization, or transport result handling must be reviewed against
[the function-calling loop specification](../docs/specs/004-python-function-calling-loop.md). Reading and validating
against the specification is required; editing it is not the default. It is a stable contract, not a per-PR changelog.
Update only the smallest affected sections when normative behavior, the scenario inventory, an acknowledged coverage
gap, or the authoritative scenario-to-test mapping intentionally changes. Do not update it for implementation details
or tests that preserve existing documented behavior. This area requires extra validation because small changes can
duplicate side effects, orphan call/result pairs, replay stale approval authority, or make streaming and non-streaming
behavior diverge.
External contributors must check with the Agent Framework core team before picking up issues in this area.

## Project Structure

```
python/
├── packages/
│   ├── core/                 # agent-framework-core (main package)
│   │   ├── agent_framework/  # Public API exports
│   │   └── tests/
│   ├── foundry/              # agent-framework-foundry
│   ├── lab/                  # Standalone experimental Lab project
│   ├── anthropic/            # agent-framework-anthropic
│   ├── ollama/               # agent-framework-ollama
│   └── ...                   # Other provider packages
├── samples/                  # Sample code and examples
├── .github/skills/           # Agent skills for Copilot
└── tests/                    # Integration tests
```

### Package Relationships

- `agent-framework-core` contains core abstractions and OpenAI/Azure OpenAI built-in
- Provider packages (`foundry`, `anthropic`, etc.) extend core with specific integrations
- The root `agent_framework` public API is lazy-loaded from `packages/core/agent_framework/__init__.py` and
  described for type checkers in `packages/core/agent_framework/__init__.pyi`; keep both plus `__all__` in sync.
- Core uses lazy loading via `__getattr__` in provider folders (e.g., `agent_framework/azure/`)

## Package Documentation

### Core
- [core](packages/core/AGENTS.md) - Core abstractions, types, and built-in OpenAI/Azure OpenAI support

### LLM Providers
- [anthropic](packages/anthropic/AGENTS.md) - Anthropic Claude API
- [bedrock](packages/bedrock/AGENTS.md) - AWS Bedrock
- [claude](packages/claude/AGENTS.md) - Claude Agent SDK
- [foundry_local](packages/foundry_local/AGENTS.md) - Microsoft Foundry Local
- [ollama](packages/ollama/AGENTS.md) - Local Ollama inference

### Azure Integrations
- [foundry](packages/foundry/README.md) - Microsoft Foundry chat, agent, memory, embedding, and Toolbox integrations
- [foundry_hosting](packages/foundry_hosting/README.md) - Shared core for hosting on Foundry Hosted Agents
- [foundry_hosting_responses](packages/foundry_hosting_responses/README.md) - Foundry Responses protocol hosts
- [foundry_hosting_invocations](packages/foundry_hosting_invocations/README.md) - Foundry Invocations protocol hosts
- [foundry_hosting_a2a](packages/foundry_hosting_a2a/README.md) - Experimental Foundry A2A protocol hosts
- [azure-contentunderstanding](packages/azure-contentunderstanding/AGENTS.md) - Azure Content Understanding context provider
- [azure-ai-search](packages/azure-ai-search/AGENTS.md) - Azure AI Search RAG
- [azure-cosmos](packages/azure-cosmos/AGENTS.md) - Azure Cosmos DB for NoSQL vector, history, and checkpoint integrations

Durable Task and Azure Functions integrations are maintained in the [Durable Agent Framework extension](https://github.com/microsoft/agent-framework-durable-extension).

### Protocols & UI
- [a2a](packages/a2a/AGENTS.md) - Agent-to-Agent protocol
- [hosting-a2a](packages/hosting-a2a/AGENTS.md) - A2A hosting conversion helpers
- [hosting-mcp](packages/hosting-mcp/AGENTS.md) - MCP hosting conversion helpers
- [ag-ui](packages/ag-ui/AGENTS.md) - AG-UI protocol
- [chatkit](packages/chatkit/AGENTS.md) - OpenAI ChatKit integration
- [devui](packages/devui/AGENTS.md) - Developer UI for testing

### Storage & Memory
- [mem0](packages/mem0/AGENTS.md) - Mem0 memory integration
- [redis](packages/redis/AGENTS.md) - Redis storage

### Infrastructure
- [copilotstudio](packages/copilotstudio/AGENTS.md) - Microsoft Copilot Studio
- [declarative](packages/declarative/AGENTS.md) - YAML/JSON agent definitions
- [github_copilot](packages/github_copilot/AGENTS.md) - GitHub Copilot extensions
- [purview](packages/purview/AGENTS.md) - Data governance

### Experimental
- [lab](packages/lab/AGENTS.md) - Experimental features; standalone uv project with its own lockfile
- [monty](packages/monty/AGENTS.md) - Monty-backed CodeAct integrations (alpha)
