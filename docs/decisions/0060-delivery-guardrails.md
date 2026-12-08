---
status: proposed
contact: eavanvalkenburg
date: 2026-12-08
deciders: eavanvalkenburg, SergeyMenshykh, rogerbarreto, westey-m, jpalvarezl, sophia-ramsey, baywet, dargilco
---

# Delivery guardrails

## Context and Problem Statement

Agent-assisted delivery needs explicit authority and evidence boundaries from issue intake through
post-release recovery. The architectural principles should remain stable while individual checks,
thresholds, and approval gates evolve through review.

## Decision Drivers

- Keep product judgment with maintainers and untrusted content outside privileged execution.
- Make delivery decisions reproducible, auditable, and reversible.
- Reduce approval requirements only on measured evidence, with a path back to stricter controls.

## Considered Options

- Rely on agent instructions and individual reviewer judgment: flexible, but not enforceable.
- Fix every guardrail in an ADR: explicit, but couples policy tuning to architectural decisions.
- Record durable principles here and maintain a separate guardrail specification.

## Decision Outcome

Choose the separate-specification option. The [delivery guardrails specification](../specs/delivery-guardrails.md)
defines the rules, enforcement, failure actions, and trust-gate conditions for maintainer review.
Changes to those details require reviewed specification changes; changes to these architectural
principles follow the ADR process.

Product judgment stays human. Enforcement uses deterministic signals; agent output is evidence,
not authority. Build and publication are deterministic and never agent-driven; agents may at most
draft release-note prose in the release path. Standard SemVer derives from Conventional Commits,
with PR-title policy defined by [ADR 0059](0059-conventional-commit-pr-titles.md).

Policy comes from the protected base branch. PR automation uses an unprivileged `pull_request`
stage followed by a metadata-only `workflow_run` from `main` that re-reads API facts and never
trusts PR code or stage-1 artifacts as authority. It must not depend on `pull_request_target`.
Least-privilege identities separate implementation, review, build, and publication.

Permanent controls retain their safety boundaries. Trust gates may change only against reviewed
evidence, explicit lift and re-tighten conditions, and an owned disable switch.

### Consequences / follow-ups

The split makes safety boundaries explicit while allowing reviewed policy tuning in the specification.
It adds ownership and evidence-review obligations. Implementation will follow in separate PRs per
guardrail group; this proposal changes no automation or repository settings.
