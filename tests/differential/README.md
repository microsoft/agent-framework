# Agent abstractions differential tests

This experiment compares the checked-out Python `agent-framework-core` and .NET
`Microsoft.Agents.AI.Abstractions` packages. It doesn't call models or require
credentials. The existing per-language tests remain the source of truth for
language-specific behavior.

From the repository root, with `uv` and the SDK specified in
[`dotnet/global.json`](../../dotnet/global.json):

```shell
uv run --directory tests/differential --locked --with-editable ../../python/packages/core pytest -q --hypothesis-profile=differential
```

The suite builds the .NET adapter once and compares both packages' public
response aggregation APIs on the same JSON inputs. It compares response and
agent IDs and ordered message IDs, roles, and text. It intentionally doesn't
compare top-level response text: .NET inserts a newline between messages and
Python doesn't. No message text is normalized. This first experiment covers
text-only updates with explicit message IDs, not all behavior of either package.
The lockfile pins the test tooling; the editable overlay takes core and its
dependency requirements from the checkout, so a core release doesn't require
regenerating this lockfile.

Every run replays `seeds.jsonl` and generates 200 scenarios with Hypothesis.
Hypothesis shrinks failures and saves them under `.hypothesis/examples`. A
mismatch isn't proof either language is wrong: inspect the minimized input,
check both language contracts, and add confirmed regression cases to
`seeds.jsonl` for permanent replay. Document deliberate differences before
excluding them from the comparison.

The GitHub workflow runs nightly and on demand, not on pushes or pull requests.
It restores the example database from a prior run and saves it when the suite
finds a failure.
