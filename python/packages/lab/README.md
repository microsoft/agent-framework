# Agent Framework Lab

This is the experimental package for Microsoft Agent Framework, `agent-framework-lab`, which contains
various lab modules built on top of the core framework.
Lab modules are not part of the core framework and may experience breaking changes or be deprecated in the future.

## What are Lab Modules?

Lab modules are extensions to the core Agent Framework that fall into
one of the following categories:

1. Incubation of new features that may get incorporated by the core framework.
2. Research prototypes built on the core framework.
3. Benchmarks and experimentation tools.

## Lab Modules

- [**gaia**](./gaia/): Evaluate your agents using the GAIA benchmark for general assistant tasks
- [**tau2**](./tau2/): Evaluate your agents using the TAU2 benchmark for customer support tasks
- [**lightning**](./lightning/): RL training for agents using Agent Lightning

## Repository Structure

```
agent-framework-lab/
├── pyproject.toml          # Single package configuration for agent-framework-lab
├── environments/           # Independent default, GAIA, Lightning, and Tau2 projects and locks
├── README.md               # This file
├── LICENSE                 # License file
├── namespace/              # Centralized namespace package files
│   └── agent_framework/
│       └── lab/
│           ├── gaia/       # Re-exports from agent_framework_lab_gaia
│           ├── lightning/  # Re-exports from agent_framework_lab_lightning
│           └── tau2/       # Re-exports from agent_framework_lab_tau2
├── gaia/                   # GAIA module implementation
│   └── agent_framework_lab_gaia/
├── lightning/              # Lightning module implementation
│   └── agent_framework_lab_lightning/
└── tau2/                   # TAU2 module implementation
    └── agent_framework_lab_tau2/
```

This structure maintains a single PyPI package `agent-framework-lab` while supporting modular imports through the namespace package mechanism.

## Installation

To install each lab module, use the extras syntax with `pip`:

```bash
pip install "agent-framework-lab[gaia]"
pip install "agent-framework-lab[tau2]"
pip install "agent-framework-lab[lightning]"
```

Lab currently supports Python 3.11–3.14. PyArrow 26 now provides Python 3.15
wheels for the GAIA extra, but the Tau2 dependency chain still includes
DeepDiff with `cachebox` 5.x, whose PyO3 version rejects Python 3.15 builds.

Installing the base package does not install benchmark or training dependencies. Missing feature dependencies produce
an error with the corresponding extra's install command. Tau2 also needs the upstream `tau2-bench` package; the Tau2
development environment below installs its pinned Git revision.

GAIA uses Python's standard-library JSON implementation, not orjson. PyArrow is required only when reading Parquet
datasets, and Hugging Face Hub is required only when downloading datasets. Local JSONL evaluation does not need them.

## Usage

Import and use lab modules from the `agent_framework.lab` namespace.
For example, to use the GAIA module:

```python
# Using GAIA module
from agent_framework.lab.gaia import GAIA
```

## Running Tests Locally

Lab is excluded from the root Python uv workspace so its experimental dependencies do not constrain released
packages. It resolves released Core and provider distributions by default. Each development environment is an independent
consumer of the editable Lab package. The published extras and import paths are unchanged.

Run commands from this directory and select the environment explicitly. The default environment contains only the base
package and development tools; it does not resolve Lightning, LiteLLM, Tau2, PyArrow, or orjson:

```bash
cd python/packages/lab
uv sync --project environments/default --locked
uv run --project environments/default --locked pytest common/tests
uv run --project environments/default --locked poe syntax-check
```

For feature work, select `gaia`, `lightning`, or `tau2` instead. Each environment has its own lockfile and only requests
its feature's extras. Lightning also installs the `math` extra.

```bash
uv sync --project environments/gaia --locked
uv run --project environments/gaia --locked pytest gaia/tests
uv run --project environments/gaia --locked pyright common/agent_framework_lab_common gaia/agent_framework_lab_gaia
```

CI checks each environment separately, including canonical and namespace imports. These isolated jobs do not verify
every possible combination of extras. Optional Lightning dependencies can still include orjson in their own lock;
isolation does not repair third-party vulnerabilities.

Lab release artifacts are built and published separately from the root
`python-release.yml` workflow. From this directory, maintainers can create the
standalone wheel and source distribution in the shared Python release directory:

```bash
uv build --out-dir ../../dist
```

Lightning observability tests intentionally exercise heavier tracing paths and are marked as `resource_intensive`:

```bash
uv run --project environments/lightning --locked pytest lightning/tests/test_lightning.py -m "resource_intensive" -q
```

Lab-only dependency changes update the affected `environments/<feature>/uv.lock`, not the root Python workspace lock.
Do not run `uv lock` or `uv sync` directly against the publishing project: uv resolves all of a root project's extras
together, which would recreate the shared Lab lock. Root development groups remain available for existing custom
workflows, but the supported locked environments are under `environments/`.

Security constraints and overrides are repeated in the environment roots because uv does not
inherit resolver policy from a path dependency. Keep those policies consistent when changing a shared constraint.

### Depending on new framework APIs

Lab cannot consume unreleased APIs directly from the root workspace. For a change that spans Lab and another Agent
Framework package:

1. Merge and release the Core or provider change first.
2. Update the relevant dependency floor in this `pyproject.toml` after that release is available.
3. Refresh each affected environment lock with `uv lock --project environments/<feature> --upgrade-package <distribution-name>`.
4. Implement and validate the Lab change against the published dependency.

For example, release `agent-framework-openai` before using a new OpenAI adapter API from Lab, then update the Lab
dependency and run:

```bash
uv lock --project environments/lightning --upgrade-package agent-framework-openai
uv sync --project environments/lightning --locked
```

Do not add local-path or root-workspace source overrides for Core or provider packages as a shortcut. Those overrides
would make root package metadata changes affect Lab's locks and reintroduce the dependency coupling this boundary avoids.
The editable source for Lab itself in each environment does not bypass this published-Core/provider requirement.

## Should I consume Lab Modules?

If you are looking for stable and production-ready features, you should not use lab modules. Stick to the core framework.

If you are looking for experimentation, research, or want to
benchmark different approaches -- most importantly, if you don't mind breaking changes and potential deprecations --
then lab modules are for you.

## Contributing to Lab Modules

### Microsoft-maintained modules

For Microsoft-maintained modules in this repository, please follow standard contribution guidelines and submit pull requests directly to this repository.

### Community modules

If you want to contribute a community-maintained lab module:

1. Create a new repository on GitHub for your module
2. Tag your repository with `agent-framework-lab` for discoverability
3. Submit a PR to add a link to your repository in the [Lab Modules](#lab-modules) section above
4. Use the PR title format: `[New Lab Module] Your Module Name`

We will review your submission based on the guidelines below.

### Guidelines

1. **Purpose**: Community modules should fit into one of the three categories of lab modules (incubation, research, benchmarks)
2. **Namespace**: Community modules should avoid the `agent_framework.lab` namespace (reserved for modules maintained in this repository)
3. **Dependencies**: Minimize external dependencies, always include `agent-framework` as a base dependency
4. **Documentation**: Include comprehensive README with installation instructions and usage examples
5. **Tests**: Write comprehensive tests with good coverage
6. **Type hints**: Always include type hints and a `py.typed` file
7. **Versioning**: Use semantic versioning, start with `0.1.0` for initial releases
