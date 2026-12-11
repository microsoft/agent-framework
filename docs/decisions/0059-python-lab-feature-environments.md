---
status: proposed
date: 2026-12-11
---

# Resolve Lab feature environments independently

## Context and Problem Statement

Lab is already outside the main Python workspace, but its single uv lock resolves every optional extra and development
group together. Experimental training and benchmark dependencies therefore constrain each other even when a developer
only needs one feature. Declaring more dependencies as extras does not change uv's universal lock resolution.

## Decision Drivers

- Keep the default Lab development environment free of optional training and benchmark dependencies.
- Preserve the published `agent-framework-lab` package, extras, and import paths.
- Keep each supported feature reproducible and exercised in CI.

## Considered Options

- Retain the shared lock and install selected extras: lighter installations, but no resolution isolation.
- Split Lab into separately published distributions: independent resolution, but unnecessary packaging and API churn.
- Use separate, non-published consumer environments for the existing extras.

## Decision Outcome

Chosen option: "Use separate, non-published consumer environments for the existing extras", because it isolates
development dependency resolution without changing public installation contracts.

The default, GAIA, Lightning, and Tau2 environments each have their own uv root and lock. Each depends on the local Lab
package as an editable path dependency, not as a workspace member. Only the requested extras enter that environment's
resolution. Lightning also covers the math extra. Tau2 retains its pinned Git dependency.

CI installs and tests each environment independently, including mandatory feature import checks. Resolver security
policies belong to each consuming root; uv does not inherit them from the Lab path dependency. This adds lockfile and
tool-pin maintenance, but avoids introducing another shared tooling package. Combined-extra installations remain
available to consumers but are not claimed to be validated by the isolated feature jobs.
