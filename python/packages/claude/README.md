# Get Started with Microsoft Agent Framework Claude

Please install this package via pip:

```bash
pip install agent-framework-claude --pre
```

Requires Claude Agent SDK 0.2.158 or later.

## Claude Agent

The Claude agent enables integration with Claude Agent SDK, allowing you to interact with Claude's agentic capabilities through the Agent Framework.

The agent sends prompt text verbatim. Claude Code does not expand file mentions or run slash commands in that text.
Claude Code may defer attaching project context until after the first tool call.
Install an SDK wheel with the bundled Claude Code CLI, or configure `cli_path` to use Claude Code 2.1.248 or later.
If you supply `client=`, pass a disconnected `ClaudeSDKClient` configured with `verbatim_prompts=True`.
Ensure that client uses a compatible CLI or a custom transport that forwards verbatim prompts to a compatible backend.
