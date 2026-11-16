# Agent Cop quality pilot

This is a non-blocking experiment, not a CI policy. Agent Cop can express useful
repository-specific checks, but this version is **not ready for required
enforcement** in Agent Framework. The pilot found missed dependency violations,
false positives, and a Python parser failure. Keep the existing analyzers and
tests; revisit Cop after these gaps are addressed and a CI run is measured.

## Findings

The pilot used Agent Framework commit `cf5ea1979562efaf993fb3d37958de0c52d612cc`
and Agent Cop `2026.11.9.2+af7a85fd9af0cd079d0b49bc2e4f129e078b10ce`.
The reported baseline scans used `--scope full` on isolated copies.
The results establish no confirmed actionable repository violations.

| Candidate | Observed result | Seeded cases and limitations |
| --- | --- | --- |
| .NET abstractions dependency boundary | No warnings for `Microsoft.Agents.AI.Abstractions.csproj`. | Four direct project/package references were reported. An inherited `ProjectReference` and a property-expanded `PackageReference` were missed; MSBuild evaluates both. Malformed XML terminated Cop with an unhandled exception and a nonzero exit code. |
| Python core dependency boundary | One warning on the core `pyproject.toml`, a false positive: the `all` extra intentionally includes other framework distributions. | Required and normalized-name dependencies were detected, but Cop combines required and optional dependencies in `Project.References`, so the rule cannot distinguish them. |
| .NET sample README presence | 92 warnings for project files without a README in the same directory. | At least 11 projects are linked from their parent `02-agents/Agents/README.md` and are therefore false positives for this policy. The other 81 warnings were not individually triaged. A README in a target's root and a missing root README are both covered by fixtures. |

The built-in Python `bare-except-clauses` check exited 2 on valid
`# type: ignore` syntax with `AttributeError: 'TypeIgnore' object has no
attribute 'col_offset'`. This reproduced on
`python/packages/core/agent_framework/_agent_hooks.py` and a minimal fixture.
Ruff's `E722` check completed on that source without findings; both tools
detected a seeded bare `except`. The failed Cop scan is not a comparable
successful full-source scan.

Three warm, local Windows runs took 0.36-0.38 seconds for the .NET boundary,
0.82-0.84 seconds for Python metadata, and 0.41-0.42 seconds for the sample
README rule. These are elapsed process times for different target scopes, not
comparative benchmarks or CI cost. No hosted CI run or CI cost was measured.

## Existing checks

Ruff already checks bare `except` via `E722`, as compared above, and Pyright
checks Python source types. .NET builds enable .NET analyzers and use additional
analyzer packages; MSBuild's evaluated item lists expose the inherited and
property-expanded references that the XML rule missed. Python and .NET tests
remain necessary for behavioral correctness. Pyright, .NET analyzers, and the
existing behavioral suites were not run against these seeded policy fixtures,
so this pilot does not establish whether they enforce the proposed boundaries.

## Reproduce

Install the matching [Agent Cop release](https://github.com/KrzysztofCwalina/cop/releases/tag/v2026.11.9.2)
and Python 3.12. The Windows x64 release ZIP used here had SHA-256
`372cf2f7bd3976566e9f65e4c1349e84dafc030aa45a962209bd4f5149b04446`.
The machine also had .NET SDK 8.0.428 and Ruff 0.17.4.
Cop restores matching-release packages into its user package cache on first use.
The binary checksum above does not independently verify restored packages.

From the repository root in PowerShell, set the executable path and run:

```powershell
$env:COP_EXE = 'C:\path\to\cop.exe'
& $env:COP_EXE verify .\experiments\agent-cop\checks --strict-structure
python .\experiments\agent-cop\tests\test_experiment.py
```

The fixture suite copies the fixtures into a temporary directory under this
experiment and removes it afterward. Tests for known defects intentionally
assert the observed incorrect behavior; update them when retesting a fixed Cop
release. Cop writes imported package instructions into the target's
`.github/instructions` directory, even for an ordinary check, so do not point
these commands at a live checkout. In this release, temporary targets under
Windows `%LOCALAPPDATA%` can also cause package-feed discovery to exceed its
directory limit; the fixture runner uses a repository-local temporary directory.

To reproduce the baseline observations, prepare three new isolated target
directories under the repository:

1. Copy the abstractions project's `.csproj` into one directory.
2. Copy `python/packages/core/pyproject.toml` into another.
3. Copy only `*.csproj` and `README.md` files from `dotnet/samples` into the
   third directory, preserving relative paths.

Run the corresponding check against each copy:

```powershell
& $env:COP_EXE .\experiments\agent-cop\checks\dotnet-abstractions.cop -t <abstractions-copy> -f json --scope full
& $env:COP_EXE .\experiments\agent-cop\checks\python-core-dependencies.cop -t <python-metadata-copy> -f json --scope full
& $env:COP_EXE .\experiments\agent-cop\checks\dotnet-sample-readmes.cop -t <sample-copy> -f json --scope full
```

Replace the placeholders with actual paths. Exit code 1 means warnings were
reported; a parsing failure is not a clean result. Remove the isolated copies
afterward, including the instructions generated inside them.
