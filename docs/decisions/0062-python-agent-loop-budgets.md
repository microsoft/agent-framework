---
status: proposed
date: 2026-12-17
deciders: ["@eavanvalkenburg"]
---

# Meter Python agent loops at the iteration boundary

## Context and Problem Statement

[Issue #8862](https://github.com/microsoft/agent-framework/issues/8862) asks for token, cost, and duration limits for
agent loops. The application needs to carry prior spend forward without confusing it with the current run's usage.
This design supersedes [PR #9164](https://github.com/microsoft/agent-framework/pull/9164) by @marklicata.

## Decision Drivers

- Stop before a new iteration or judge call once the observed limit is reached.
- Keep accounting local to the loop invocation. Do not mix in judge or child-agent usage.
- Preserve completed approval requests. Do not present an interrupted stream as a successful response.

## Considered Options

- **Context provider:** Can report spend after a turn. Does not own the loop stop or the pending stream read.
- **Chat or general agent middleware:** Can meter individual model requests, even without an agent loop. Enforcing the
  loop limit would also need a shared ledger and a separate termination protocol.
- **Agent loop middleware:** Owns dispatch, the finalized iteration response, and the final loop exit reason. It cannot
  assign separate prices to several models or rate tiers within one iteration.

## Decision Outcome

Add opt-in `AgentBudget` to Python `AgentLoopMiddleware`. Check seeds before dispatch and meter finalized iterations
before the iteration cap or judge. The final response reports prior and newly observed spend separately. Default
pricing is not assumed: applications supply a rate map or a response-pricing callback. For per-model-request prices
or a ledger across agents, use application-owned accounting at the appropriate boundary.

Check duration between non-streaming iterations; do not cancel in-flight calls in that mode. With streaming, also
bound setup, pending reads, and finalization. A deadline expiring during streaming work closes that work and raises
an error. A deadline reached at a completed iteration boundary returns a normal loop result. Do not roll back work
already committed, persist an interrupted iteration as a completed turn, or release an unfinished approval request.
