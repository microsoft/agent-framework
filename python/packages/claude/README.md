# Get Started with Microsoft Agent Framework Claude

Please install this package via pip:

```bash
pip install agent-framework-claude --pre
```

Requires Claude Agent SDK 0.2.158 or later.

## Claude Agent

The Claude agent enables integration with Claude Agent SDK, allowing you to interact with Claude's agentic capabilities through the Agent Framework.

By default, the agent sends prompt text verbatim: Claude Code does not expand `@path` file mentions or run slash
commands in that text. This requires Claude Code 2.1.248 or later, which the SDK bundles. Set
`verbatim_prompts=False` in `default_options` only when every prompt comes from a trusted source; the agent logs a
warning when you do. If you pass your own `client=`, configure it with `verbatim_prompts=True` for the same protection.
