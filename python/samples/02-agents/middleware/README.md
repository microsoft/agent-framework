# Middleware samples

This folder contains focused middleware samples for `Agent`, chat clients, tools, sessions, and runtime context behavior.

## Files

| File | Description |
|------|-------------|
| [`per_tool_rate_limiting.py`](./per_tool_rate_limiting.py) | In-process per-tool token-bucket middleware; offline tests in `test_per_tool_rate_limiting.py`. |
| [`agent_and_run_level_middleware.py`](./agent_and_run_level_middleware.py) | Demonstrates combining agent-level and run-level middleware. |
| [`agent_loop_middleware_budget.py`](./agent_loop_middleware_budget.py) | Limits a parent agent loop, prices each pass with a `cost_for_usage` callback, and measures child-agent spend separately in a custom tool. |
| [`agent_loop_middleware_refinement.py`](./agent_loop_middleware_refinement.py) | Demonstrates `AgentLoopMiddleware` with a `should_continue` predicate: a completion-marker refinement loop with feedback tracking and `fresh_context`. |
| [`agent_loop_middleware_todos.py`](./agent_loop_middleware_todos.py) | Demonstrates `AgentLoopMiddleware` with a `should_continue` predicate built from a `TodoProvider` via `todos_remaining`, so the agent keeps working while open todos remain. |
| [`agent_loop_middleware_judge.py`](./agent_loop_middleware_judge.py) | Demonstrates `AgentLoopMiddleware.with_judge`: a ChatClient judge re-runs the agent until it decides the original request was answered, with `criteria` shared between the agent and the judge. |
| [`agent_loop_middleware_report.py`](./agent_loop_middleware_report.py) | Demonstrates composing two `AgentLoopMiddleware` on one agent: an inner `todos_remaining` loop that drafts a report todo-by-todo, wrapped by an outer report-style `with_judge` loop that re-runs it until an editor chat client judges the report publication-ready. |
| [`atr_validation_middleware.py`](./atr_validation_middleware.py) | Demonstrates deterministic validation at the tool-execution boundary: a `FunctionMiddleware` that raises `MiddlewareTermination` before the tool runs when the arguments match a high- or critical-severity Agent Threat Rules rule, and logs lower-severity matches as warnings. It is not a dangerous-command filter, so use tool approval in production. Runs the open, MIT-licensed ruleset locally (`pip install pyatr`). |
| [`chat_middleware.py`](./chat_middleware.py) | Shows class-based and function-based chat middleware that can observe, modify, and override model calls. |
| [`class_based_middleware.py`](./class_based_middleware.py) | Shows class-based agent and function middleware. |
| [`decorator_middleware.py`](./decorator_middleware.py) | Demonstrates middleware registration with decorators. |
| [`exception_handling_with_middleware.py`](./exception_handling_with_middleware.py) | Shows how middleware can handle failures and recover cleanly. |
| [`function_based_middleware.py`](./function_based_middleware.py) | Shows function-based agent and function middleware. |
| [`middleware_termination.py`](./middleware_termination.py) | Demonstrates stopping a middleware pipeline early. |
| [`message_injection_middleware.py`](./message_injection_middleware.py) | Demonstrates `MessageInjectionMiddleware` with a real Foundry chat client: enqueueing a follow-up message into the active session while a long-running async tool is awaiting. |
| [`override_result_with_middleware.py`](./override_result_with_middleware.py) | Shows how middleware registers result transforms and buffered re-derivation on its context before execution, then post-processes regular and streaming responses. |
| [`runtime_context_delegation.py`](./runtime_context_delegation.py) | Demonstrates delegating arguments with runtime context data. |
| [`session_behavior_middleware.py`](./session_behavior_middleware.py) | Shows how middleware interacts with session-backed runs. |
| [`shared_state_middleware.py`](./shared_state_middleware.py) | Demonstrates sharing mutable state across middleware invocations. |
| [`task_scoped_authority_middleware.py`](./task_scoped_authority_middleware.py) | Demonstrates giving a delegated sub-agent only the authority its task needs: a coordinator hands a billing agent a grant for one invoice and a refund ceiling, and a `FunctionMiddleware` checks each tool call's arguments against it, setting `context.result` to the denial without calling `call_next()` when a call falls outside. Grants are signed tokens that can only narrow on delegation, checked in-process with the open, Apache-2.0 Tenuo library (`pip install tenuo`). |
| [`usage_tracking_middleware.py`](./usage_tracking_middleware.py) | Demonstrates one chat middleware function that registers stream transforms on `ChatContext` before execution to track per-call usage in non-streaming and streaming tool-loop runs. |

## Loop budgets

Pass `AgentBudget` to `AgentLoopMiddleware` or `AgentLoopMiddleware.with_judge`. Token and cost caps apply to reported
usage at the end of each iteration. A single iteration can exceed a cap. A completed approval request takes
precedence over a budget stop. The duration limit does not cancel an in-flight non-streaming call. With streaming, a
deadline that interrupts work raises `AgentLoopBudgetTimeoutError`; do not consume its partial output as a successful
response. Cancellation is cooperative, cleanup can delay the error, and work that already ran is not undone.

Read `result.additional_properties["loop_budget"]` for `current_tokens` and `current_cost` (the seeds) and
`run_tokens` and `run_cost` (the new spend, `None` when incomplete or unknown). If some spend is known when a total is
incomplete, `known_run_tokens` and `known_run_cost` can report the observed subtotals. The caller can add known deltas
to its own ledger and supply the next seeds. Use one run-level loop for variable seeds: run-level middleware appends
to existing middleware and does not replace an agent-level loop. Judge and child-agent usage are not part of this meter.

Supply your own rates or a `cost_for_usage` callback when you want cost estimates. A callback can use the
provider-reported `response.model`, if present. Providers may report a versioned name, such as
`gpt-6-astra-2026-09-03`, so match rates by prefix, as the budget sample does. One iteration can contain several model requests, and aggregated
usage may omit some rounds without indicating this. Use per-request chat middleware for distinct rates within one
iteration. An enabled token or cost cap raises an error if it cannot be evaluated, except when returning a completed
approval. Estimates use the caller's currency, can differ from provider invoices, and are subject to float rounding.

Set `inject_status_message=True` on `AgentBudget` to add one user message with cumulative spend and configured
limits to the next outer iteration. The message uses the same meter as enforcement; no separate provider is
needed. By default, the budget does not change the conversation. The option does not add status to tool results
within an iteration. A `next_message` callback that requests verbatim reuse still receives no status injection.

## Running the usage tracking sample

The new usage tracking sample uses `OpenAIChatClient`, so set the usual OpenAI responses environment variables first:

```bash
export OPENAI_API_KEY="your-openai-api-key"
export OPENAI_CHAT_MODEL="gpt-4.1-mini"
```

Then run:

```bash
uv run samples/02-agents/middleware/usage_tracking_middleware.py
```

The sample forces a tool call so you can see middleware output for each inner model call in both non-streaming and streaming modes.

## Security Considerations

`AgentLoopMiddleware.with_judge` (used by `agent_loop_middleware_judge.py` and
`agent_loop_middleware_report.py`) is an explicit opt-in to sending the original request and the
agent's latest response to a second, external judge chat client on every iteration. A compromised
or malicious judge endpoint could exfiltrate that data, or return a manipulated verdict/gap
analysis that gets fed back into the loop as feedback — a form of indirect prompt injection. Only
configure a judge client that points at a service you trust as much as the primary model.

## Per-tool rate limiting

Run `python per_tool_rate_limiting.py` to see two admitted calls and one rejected call. Quotas are per middleware instance and tool name, in-process only. Rejections are tool-visible results before execution, not `MiddlewareTermination`; no retries or distributed guarantees. Thread-safe accounting is shared across event loops.
## Per-tool rate limiting

Run `python per_tool_rate_limiting.py` for a self-contained example. The implementation uses the existing `FunctionMiddleware` extension point and one token bucket per configured tool name. Unconfigured tools are admitted. All buckets belong to **one middleware instance**: sharing an instance across agents shares its quotas; separate processes/instances do not coordinate. Accounting uses a monotonic clock and a short `threading.Lock`, held only for token calculations and never while awaiting a tool.

An exhausted bucket short-circuits before downstream middleware and the tool execute. It sets `context.result` to a tool-visible error string rather than raising `MiddlewareTermination` (which can end the tool loop). A rejected tool call is not retried automatically. The agent may choose to request the tool again, so configure appropriate policies and prompts. Tokens are charged **on admission**, including for subsequently cancelled or failed executions; there is no refund. No waiting queue is used, so cancellation while awaiting quota admission does not arise. The sample does **not** implement distributed limits, remote-operation rollback, or idempotency.

For agent integration, pass a shared instance in `Agent(..., middleware=[PerToolRateLimitMiddleware({"lookup": RatePolicy(2, 1.0)})])` alongside your actual client and tools. See `test_per_tool_rate_limiting.py` for an offline integration test using the framework's real `FunctionInvocationContext` and `FunctionMiddlewarePipeline`.
