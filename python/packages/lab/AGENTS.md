# Lab Package (agent-framework-lab)

Experimental packages for cutting-edge features including benchmarking, reinforcement learning, and research initiatives.

## Structure

This package contains experimental sub-packages:

- `gaia/` - GAIA benchmark integration
- `lightning/` - Lightning-based training utilities
- `tau2/` - Tau-bench evaluation framework
- `namespace/` - Experimental namespace utilities

## Note

Lab packages are experimental and may change frequently. They are not included in the standard `agent-framework[all]` installation.

Lab is a standalone uv project, excluded from the root `python` workspace so its experimental dependencies do not
constrain released provider packages. It resolves released Core and provider distributions by default. Run dependency
and validation commands from `python/packages/lab`.

## Cross-Package Changes

Lab code must use APIs available in published Agent Framework distributions. If a Lab change needs an unreleased
Core, OpenAI adapter, or other provider change, merge and release that dependency first. After the release is
available, raise the corresponding Lab dependency floor when needed, refresh the affected environment lockfiles, and then
implement the Lab change.

For example, a Lab feature that depends on a new `agent-framework-openai` API must wait for an
`agent-framework-openai` release containing that API. Do not add a root-workspace or local-path source override to
bypass this sequence; that would restore the dependency coupling this project boundary exists to prevent.

## Installation

```bash
pip install agent-framework-lab
```

## Development

```bash
uv sync --project environments/default --locked
uv run --project environments/default --locked pytest common/tests
uv run --project environments/default --locked poe syntax-check

# Select gaia, lightning, or tau2 for feature work.
uv sync --project environments/gaia --locked
uv run --project environments/gaia --locked pytest gaia/tests
uv run --project environments/gaia --locked pyright common/agent_framework_lab_common gaia/agent_framework_lab_gaia
```

Each project under `environments/` maintains its own `uv.lock`, with Lab as an editable path dependency rather than a
workspace member. Published extras remain defined in the Lab publishing project. Do not generate a shared lock there
or update the root `python/uv.lock` for Lab-only changes. Lightning's environment also covers the math extra.
Resolver security constraints and overrides must be set on the consuming environment roots; uv does not inherit them
from the Lab path dependency. CI validates each feature in isolation, not every combination of extras.
