# Agent Framework differential tests

This experiment compares the checked-out Python and .NET agent abstractions
and declarative workflow packages. It doesn't call models or require credentials.
The existing per-language tests remain the source of truth for language-specific
behavior.

From the repository root, with `uv` and the SDK specified in
[`dotnet/global.json`](../../dotnet/global.json):

```shell
uv run --directory tests/differential --locked --with-editable ../../python/packages/core --with-editable ../../python/packages/declarative python -X utf8 -m pytest -q --hypothesis-profile=differential
```

The suite builds the .NET adapter once. The lockfile pins the test tooling;
editable overlays use the checked-out Python packages and their dependency
requirements.

## Agent response assembly

Python `agent-framework-core` and .NET `Microsoft.Agents.AI.Abstractions`
assemble the same text-only stream. The comparison covers response and agent
IDs and ordered message IDs, roles, and exact text. It excludes top-level
response text because .NET inserts a newline between messages and Python doesn't.
Every run replays `seeds.jsonl` and generates 200 scenarios.

## Declarative workflow execution

Python `agent-framework-declarative` (`WorkflowFactory`) and .NET
`Microsoft.Agents.AI.Workflows.Declarative` (`DeclarativeWorkflowBuilder`) load
YAML and execute it through their public workflow APIs. The fixtures adapt
Microsoft Learn's examples for
[`ConditionGroup` routing](https://learn.microsoft.com/agent-framework/workflows/declarative#conditiongroup),
[`Foreach` and loop control](https://learn.microsoft.com/agent-framework/workflows/declarative#foreach),
and [`SendActivity`](https://learn.microsoft.com/agent-framework/workflows/declarative#sendactivity).
The seeds check that the first matching branch wins even when another also
matches, that the fallback branch assigns a value, and that loop actions skip
or stop at the right index. Hypothesis generates 100 more loop scenarios.

The two `Foreach` executors both expose a zero-based index but take different
YAML bindings: Python uses `source`/`itemName`/`indexName`, while .NET uses
`items`/`value`/`index`. The harness supplies only those native bindings; the
loop body is shared. Python emits activity text as workflow output and .NET
emits a dedicated activity event alongside response events. The test compares
only the ordered activity texts, with no output normalization.

### Known differences

The `SendActivity` replay gives both SDKs the same quoted YAML `activity: "  hello  "`.
Python emits `["  hello  "]` because its
[executor](../../python/packages/declarative/agent_framework_declarative/_workflows/_executors_basic.py)
yields the formatted string as is. .NET emits `["hello"]` because its
[executor](../../dotnet/src/Microsoft.Agents.AI.Workflows.Declarative/ObjectModel/SendActivityExecutor.cs)
calls `Trim()` before raising the activity event. The unpadded control agrees.

Following the `KNOWN` list in [std-uritemplate/std-uritemplate#573](https://github.com/std-uritemplate/std-uritemplate/pull/573),
the suite records this divergence, but still runs both SDKs and reports an
expected failure only for the exact input and output pair. Different outputs
fail normally; if the SDKs converge, the test fails until the stale entry is
removed. This records current behavior without endorsing either result. To
see the raw parity failure, append `--runxfail -k outer-whitespace` to the
test command above.

## Triage

Hypothesis shrinks output mismatches and saves them under `.hypothesis/examples`.
Inspect the minimized input and both language contracts before treating a
mismatch as a defect. Add confirmed regression cases to the relevant
`seeds.jsonl` for permanent replay, and document deliberate differences before
excluding them from the comparison.

The GitHub workflow runs nightly and on demand, not on pushes or pull requests.
It runs the agent abstractions and declarative workflows pairs as independent
matrix jobs. Each job has its own report and Hypothesis cache, and a failure in
one doesn't cancel the other.
