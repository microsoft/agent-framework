---
status: proposed
contact: eavanvalkenburg
date: 2026-09-15
deciders: eavanvalkenburg
---

# Execute usable function calls unless the provider invalidates the response

## Context and Problem Statement

Chat providers do not use terminal response reasons uniformly. A response can stop because of an output limit while
still containing complete local function arguments that are valid for execution and accepted by the service on
continuation. Other provider protocols explicitly invalidate partial response output when a tool block is truncated, a
refusal replaces partial output, a stream fails, or required terminal events are absent.

The function-calling loop needs a default that preserves usable calls without executing calls that a provider has
explicitly cancelled.

## Decision Drivers

- Preserve provider-neutral execution for complete, schema-usable local calls.
- Prevent local approvals and side effects for calls a provider protocol invalidates.
- Keep streaming deltas visible without buffering every provider response.
- Avoid coupling unrelated providers through a shared finish-reason interpretation layer.
- Keep local call invalidation distinct from caller cancellation.

## Considered Options

### Require one generic finish reason before execution

- Good: provides one simple rule in the core loop.
- Bad: rejects complete calls from providers whose terminal reason describes the enclosing response rather than the
  usability of its function arguments.
- Bad: makes custom clients depend on a provider-neutral meaning that their protocols may not have.

### Execute every parseable function call

- Good: preserves the current provider-neutral behavior.
- Bad: can execute partial output that a provider explicitly invalidated, even when accumulated JSON happens to parse.

### Execute usable calls by default and let providers signal invalidation

- Good: preserves the core loop's argument-driven policy.
- Good: lets an adapter enforce authoritative provider-specific terminal rules.
- Good: needs no cross-provider resolver or broad streaming buffer.
- Bad: each provider with invalidation semantics must implement and test its own protocol state.

## Decision Outcome

Chosen option: "Execute usable calls by default and let providers signal invalidation", because function argument
usability is the portable default while invalidation is provider-specific protocol knowledge.

`FunctionInvocationLayer` remains independent of `finish_reason`: a newly completed actionable call proceeds when
argument preparation and schema validation succeed. A provider that knows partial response output was invalidated
raises `ResponseInvalidatedException`; any local function calls from that response must not execute. The layer
abandons that current iteration, clears request budget state, restores the last valid continuation, avoids successful
response persistence and local function side effects, and re-raises the same exception.

Anthropic applies the signal only to local actionable `tool_use` blocks. A valid stream has closed local blocks, a
terminal `stop_reason` of `tool_use`, and `message_stop`. Non-tool terminal reasons, an open block at `message_stop`,
EOF without `message_stop`, or a non-cancellation stream error after a local call starts invalidate those calls.
Hosted/server-only calls and `pause_turn` retain their existing behavior. Streaming call deltas may already have been
yielded; direct consumers must discard them when invalidation is raised.

Other adapters raise the same signal only after they exposed a local actionable call and only for reasons that their
provider defines as failed, flagged, or malformed output:

- OpenAI Responses: a terminal response status of `failed` or `cancelled`, `incomplete_details.reason` of
  `content_filter`, any Azure `content_filters` entry whose `blocked` value is exactly `true`, a function call item
  whose own status is `in_progress` or `incomplete`, or a stream that ends without a terminal response event. A
  missing item status counts as complete. Shell call status reports execution, not completeness, so it is not checked.
- OpenAI Chat Completions: a `content_filter` finish reason on the choice that carries the call.
- Bedrock: the `guardrail_intervened`, `content_filtered`, `malformed_tool_use`, and `malformed_model_output` stop
  reasons.
- Gemini: the `SAFETY`, `RECITATION`, `BLOCKLIST`, `PROHIBITED_CONTENT`, `SPII`, `MALFORMED_FUNCTION_CALL`, and
  `MALFORMED_RESPONSE` finish reasons.
- Mistral: the `error` finish reason.

The protocols do not always say which earlier output a content filter or guardrail allowed. Treating such a stop as
invalidation is a framework safety policy: a filtered response is not trusted to start local side effects. Length-type
reasons and reasons that are unknown to the adapter keep the default, so complete calls still execute.

### Consequences

- Complete calls may execute under an enclosing `length` finish reason.
- Anthropic local calls cannot execute after protocol evidence invalidates or fails to finalize them.
- Direct streaming consumers receive an explicit discard signal without added buffering latency.
- OpenAI Responses, OpenAI Chat Completions, Bedrock, Gemini, and Mistral local calls cannot execute after the listed
  failure, filter, or malformed-output reasons, including an explicit Azure blocked content-filter entry.
- Other provider adapters remain unchanged unless their own protocol defines equivalent invalidation semantics.
