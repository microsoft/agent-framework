# Monty Package (agent-framework-monty)

Monty-backed CodeAct integrations for the Microsoft Agent Framework.

> [!NOTE]
> **Beta package.** Included in `agent-framework[all]` and available through
> the lazy-loading namespace `agent_framework.monty`.

## Core Classes

- **`MontyCodeActProvider`** — `ContextProvider` that injects a run-scoped
  `execute_code` tool plus dynamic CodeAct instructions. Mirrors the
  `HyperlightCodeActProvider` API for the parts that apply to a non-sandboxed
  Python interpreter.
- **`MontyExecuteCodeTool`** — `FunctionTool` that wraps the Monty interpreter.
  Use directly for mixed-tool agents or manual static wiring. Mirrors
  `HyperlightExecuteCodeTool`.

## Public API

```python
from agent_framework.monty import (
    FileMount,
    FileMountInput,
    MontyCodeActProvider,
    MontyExecuteCodeTool,
    MountMode,
)
```

`MontyCodeActProvider` and `MontyExecuteCodeTool` both accept:
- `tools` — host tool callables / `FunctionTool`s
- `additional_properties` — metadata copied onto the outer `execute_code`
  FunctionTool and each run snapshot. It can define one coarse FIDES policy
  for the complete CodeAct result; it does not enforce nested host-tool calls
  or intermediate values.
- `approval_mode` — `"never_require"` (default) or `"always_require"`
- `workspace_root` — host directory auto-mounted at `/input`
  (mirrors `HyperlightCodeActProvider.workspace_root`)
- `file_mounts` — sequence of `FileMountInput` (str shorthand,
  `(host_path, mount_path)` tuple, or `FileMount`)
- `resource_limits` — Monty 1.x `ResourceLimits` keys; legacy `max_duration_secs`
  maps to `max_feed_duration_secs`, and supplying both is an error. When neither
  key is set, a 30-second `max_feed_duration_secs` applies at run time (it is not
  part of the `resource_limits` property or serializable state); `None` removes it.
- `include_detailed_errors` — keyword-only Boolean, default `False`. Host failures become generic
  `RuntimeError`s and execution errors omit raw details. Trusted opt-in preserves original diagnostics.
  The flag is not a code input, is independent of outer-client error/logging settings, and is copied
  into run snapshots and serializable state.
- `tool_description_format` — keyword-only
  `Literal["compact", "json"] | Mapping[str, Literal["compact", "json"]] = "compact"`.
  Selects parameter documentation in both the description and instructions.
  Compact includes scalar types, required/optional status, descriptions, enums,
  and defaults; schemas that cannot be represented faithfully fall back to full
  JSON Schema with an explanatory note. `"json"` always includes the full schema.
  Mappings use exact, case-sensitive tool names, with compact for missing names;
  mappings are copied on construction and per-run snapshots, retaining inactive
  names for dynamic registration. Unsupported choices raise `ValueError`; invalid
  input types (including `None`), non-string keys, and non-string choices raise
  `TypeError`. Serializable state stores the configured string or mapping as
  `tool_description_format`. This affects documentation only, not type checking
  or invocation.

Tool-management methods on both classes: `add_tools`, `get_tools`,
`remove_tool`, `clear_tools`. Mount-management methods: `add_file_mounts`,
`get_file_mounts`, `remove_file_mount`, `clear_file_mounts`.

`MontyExecuteCodeTool` additionally exposes:
- `build_instructions(*, tools_visible_to_model: bool) -> str`
- `create_run_tool() -> MontyExecuteCodeTool`
- `build_serializable_state() -> dict[str, Any]`
- `workspace_root`, `resource_limits` properties

## Architecture

- **`_types.py`** — `FileMount`, `FileMountInput`, `MountMode` (public).
- **`_provider.py`** — `MontyCodeActProvider` (thin wrapper around the tool).
- **`_execute_code_tool.py`** — `MontyExecuteCodeTool` plus tool / mount
  normalization, approval helpers, dynamic `description`/`instructions`
  builders, and the post-execution file-capture flow that surfaces files
  written to `read-write` mounts as `Content.from_data` items. Captured files
  are attributed by comparing the mount before and after a run, so calls on a
  tool with a `read-write` mount take turns through a `MountGate`. The tool
  hands its gate to every run-scoped copy from `create_run_tool()`, so all runs
  of one provider share it. Tools and mounts are read once a call has its turn.
  Synchronous host tools run in worker threads that cancellation cannot stop, so
  their callbacks run on their own event loop in a helper thread and keep the
  call's turn (`MountGate.keep_turn_while`) until that thread finishes, even if
  the caller's loop shuts down. Capture opens each file relative to the mount-root
  descriptor without following links where `os.open` supports `dir_fd`, and
  skips files with more than one hard link.
- **`_mount_gate.py`** — `MountGate`, a first-in-first-out turn gate that works
  across event loops and threads (a lock bound to one event loop would not). A
  call that a host tool starts while its own call has the turn is part of that
  turn and does not wait (tracked with a context variable, so it needs no
  explicit hand-off). A counter on the turn tracks its running calls, and the
  gate passes the turn on only when the last one has ended, even if a host tool
  left a call running in the background. A waiting call fails with
  `MountGateTimeoutError` after `WAIT_TIMEOUT_SECS`, which `_run_code` turns into
  an error `Content` whose message always shows. The gate does not cap how long
  a call holds its turn. A copy of a tool shares the gate, and a pickled tool
  gets a fresh one.
- **`_monty_bridge.py`** — `InlineCodeBridge` and `generate_type_stubs`,
  adapted from the reference Monty CodeAct repo. Runs guest code through the
  async pool (`AsyncMonty`) so it never blocks the event loop, and awaits every
  `feed_start` / `resume` / `resume_auto`. Pauses on `AsyncFunctionSnapshot`
  to dispatch host calls, then resumes; supports direct typed tool calls
  (keyword arguments only; the generated stubs are keyword-only, omit parameters
  guest code cannot supply such as an injected context, `self`, `*args` and
  `**kwargs`, and the bridge rejects positional arguments), the `call_tool`
  fallback, `asyncio.gather` fan-out, and forwards
  ``limits`` / type-check options via `pool.checkout(...)`, and ``mount`` /
  ``print_callback`` via `session.feed_start(...)`. A per-call
  `_GuestValueBudget` charges host-tool arguments and the final result without
  copying them (shared references count every time) and raises
  `GuestValueTooLargeError` past `MAX_GUEST_VALUE_ITEMS` / `MAX_GUEST_VALUE_CHARS`;
  argument rejections reach the guest as `ValueError` and the tool does not run.
- **`_instructions.py`** — dynamic instruction / tool-description builders
  (include filesystem capability summaries when mounts are configured).

## Not implemented (yet)

| Capability | Monty primitive | Status |
|------------|-----------------|--------|
| Custom virtual filesystem | `OSAccess` subclass passed to `session.feed_start(..., os=...)` | Not exposed. Strictly more general than file mounts; useful when you want a fully synthetic FS. |
| Outbound URL allow-list | No Monty primitive — expose `fetch_url` as a host tool with the allow-list check in your tool function. | Not exposed in this package; users add it as a regular tool. |

## Out of scope (for now)

- **Durable execution** — the reference Monty CodeAct repo also offers a
  Durable-Functions-backed mode (`DurableCodeBridge`, `register_durable_codeact`,
  `wait_for_external_event`, per-tool approval via external events). That is
  intentionally not in this package yet.
