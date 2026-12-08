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
- Derive release notes and versions for separately released Python and .NET packages from the
  squash-merged history on `main` alone.

## Considered Options

- Rely on agent instructions and individual reviewer judgment: flexible, but not enforceable.
- Fix every guardrail in an ADR: explicit, but couples policy tuning to architectural decisions.
- Record durable principles here and maintain a separate guardrail specification.

For PR titles, which become the squash commits on `main`:

- Keep the free-form `Python:` / `.NET:` prefixes and title-editing automation.
- Conventional Commits with a free-form scope.
- Conventional Commits with a `<language>:<target>` scope, validated in CI.

## Decision Outcome

Choose the separate-specification option. The [delivery guardrails specification](../specs/delivery-guardrails.md)
defines the rules, enforcement, failure actions, and trust-gate conditions for maintainer review.
Changes to those details require reviewed specification changes; changes to these architectural
principles follow the ADR process.

Product judgment stays human. Enforcement uses deterministic signals; agent output is evidence,
not authority. Build and publication are deterministic and never agent-driven; agents may at most
draft release-note prose in the release path.

PR titles follow Conventional Commits with a `<language>:<target>` scope, validated in CI against
the changed files. It is a widely used standard, and the structured scope makes language and
package visible in history, release notes, and labels. Automation reads titles and derives
labels from them; it never rewrites titles. `!` marks every breaking change. Standard SemVer
derives from this history, but release tooling selects packages from changed paths, not from
the scope, and a package's release stage decides its bump: alpha, beta, and release-candidate
packages never take a major bump. The specification defines the title format and checks.

Policy comes from the protected base branch. PR automation uses an unprivileged `pull_request`
stage followed by a metadata-only `workflow_run` from `main` that re-reads API facts and never
trusts PR code or stage-1 artifacts as authority. It must not depend on `pull_request_target`.
Least-privilege identities separate implementation, review, build, and publication.

Permanent controls retain their safety boundaries. Trust gates may change only against reviewed
evidence, explicit lift and re-tighten conditions, and an owned disable switch.

### Consequences / follow-ups

The split makes safety boundaries explicit while allowing reviewed policy tuning in the specification.
It adds ownership and evidence-review obligations. Contributors must learn the PR-title format;
the check explains failures, and older history keeps the legacy prefixes. Implementation will
follow in separate PRs per guardrail group; this proposal changes no automation or repository
settings.
