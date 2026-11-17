# Agent Cop quality pilot

This is a non-blocking experiment, not a CI policy. Agent Cop was run over the
whole Agent Framework .NET and Python source trees with its built-in C# and
Python packages, and three repository-specific rules were written and tested.
Cop is **not ready for required enforcement** here: of 8,274 findings on the
repository, triage found no correctness defects and only three cosmetic issues.
Most findings duplicate or contradict policies that MAF already enforces
with Ruff, Pyright, and .NET analyzers. One package crashed, and the Python
packages needed source rewrites to finish. Keep the existing analyzers and
tests; revisit Cop after the defects below are fixed and a CI run is measured.

## Results on Agent Framework

`scan_repository.py` exported commit `cf5ea1979562efaf993fb3d37958de0c52d612cc`
to an isolated snapshot and ran Agent Cop
`2026.11.9.2+af7a85fd9af0cd079d0b49bc2e4f129e078b10ce` on Windows. Times are
single warm local runs, not CI cost.

| Package | Target | Outcome | Findings (production / tests / samples) |
| --- | --- | --- | --- |
| `csharp-checks` | `dotnet/src` | Completed in 25 s, but reported 9,996 source-analysis errors because it cannot evaluate MAF's MSBuild imports or restore references. | 3,215 / 0 / 0 |
| `csharp-library-checks` | `dotnet/src` | Crashed in Cop's own package: `isConstructorWithOptions` expects `Constructor`, got `CSharpMethod`. | none |
| `python-checks` | `python/packages` | Completed in 36 s only after the workarounds below. | 865 / 3,278 / 222 |
| `python-library-checks` | `python/packages` | Completed in 31 s with the same workarounds. | 92 / 602 / 0 |

Python scans initially failed on the first file containing `# type: ignore`
(`AttributeError: 'TypeIgnore' object has no attribute 'col_offset'`). The
marker had to be rewritten in 266 source and stub files. Cop then failed on
lone UTF-16 surrogate literals (`Cannot read incomplete UTF-16 JSON text`), so
four files, including production `core/agent_framework/_skills.py`, were left
unscanned.

### C# triage

| Rules | Count | Assessment |
| --- | --- | --- |
| `var-declarations` | 1,767 | Conflicts with MAF policy: `.editorconfig` sets every `csharp_style_var_*` option to `none`. |
| `base-exception-catches`, `undisposed-new` | 124 | Overlap rules MAF disables (`CA1031`, `CA2000`). Sampled disposal findings were false positives: sources wrapped in `using var` or stored and disposed later. |
| `public-method-documented`, `public-property-documented`, `public-documented` | 295 | False positives: all 24 sampled findings were internal types. The build already requires XML docs (`GenerateDocumentationFile` with warnings as errors). |
| `uninstantiated-internal` and other semantic rules | 167+ | Unreliable with 9,996 unresolved symbols. Samples include JSON-deserialized models and attributes. |
| `no-swallow-cancellation` | 17 | Sampled catches are filtered with `when` or intentionally fall through to shutdown handling. |
| `sync-over-async-calls` | 4 | One is already suppressed with `VSTHRD002` in `PurviewWrapper.Dispose`. Three block inside Aspire's synchronous `ApplicationStopping` callback; valid but apparently intentional. |
| `file-header-required`, `no-trailing-whitespace` | 5 | **Three real cosmetic issues**: a blank line before the header in `ParseValueExecutor.cs`, and trailing spaces on two lines of the shared sample `WorkflowRunner.cs`. The other two trailing spaces sit inside LLM prompt literals, so removing them changes prompt text. |
| Naming, parameter-count, and single-type-per-file rules | 600+ | Style policies MAF has not adopted; not triaged individually. |

### Python triage

Of 4,365 `python-checks` findings, 3,278 are in tests and 222 in samples or
example scripts. The 865 production findings break down as follows:

| Rules | Count | Assessment |
| --- | --- | --- |
| `silenced-exceptions` | 316 | Noisy: about three quarters of the handlers log or re-raise. MAF's Ruff configuration already selects Bugbear and Bandit checks. |
| `missing-function-docstring`, `missing-class-docstring` | 180 | Ruff pydocstyle (`D`, Google convention) already enforces docstrings. Cop reports at class level without naming the method and includes private classes. |
| `type-comparison` | 126 | 115 are intentional exact-type checks such as `type(value) is bool`, which Ruff `E721` allows. 11 are false positives on function names containing `type`, for example `_get_event_type(event) == ...`. |
| `print-calls` | 31 | 15 are already suppressed for Ruff `T201`. 16 are in the AG-UI example server and GAIA lab command-line output. |
| `global-statement` | 18 | 15 are intentional module-level settings singletons such as `OBSERVABILITY_SETTINGS`. 3 are false positives on docstring text. |
| `no-eval` | 17 | 16 are PowerFx `engine.eval` method calls. The one built-in `eval` is already suppressed for Ruff `S307` and Bandit `B307`. |
| `old-style-format`, `too-many-params`, `empty-except-body`, `range-len-pattern` | 176 | Style preferences that MAF's Ruff configuration does not select; not triaged individually. |

`python-library-checks` applies Azure SDK client conventions. Of 92 production
findings, 75 ask client constructors or async methods to accept `**kwargs`,
which contradicts `python/CODING_STANDARD.md`: "`**kwargs` is an escape route,
not the default shape for known data."

## Repository-specific rules

Three custom rules in `checks/` express MAF policies that the built-in packages
do not. Each ran with `--scope full` against an isolated copy of its real MAF
target, and the fixtures in `fixtures/` probe the edge cases that real
repository code can contain. These rules also found no confirmed actionable
violations.

| Rule | Result on MAF | Fixture cases and limitations |
| --- | --- | --- |
| .NET abstractions dependency boundary | No warnings for `Microsoft.Agents.AI.Abstractions.csproj`. | Four direct project/package references were reported. An inherited `ProjectReference` and a property-expanded `PackageReference` were missed; MSBuild evaluates both. Malformed XML terminated Cop with an unhandled exception and a nonzero exit code. |
| Python core dependency boundary | One warning on the core `pyproject.toml`, a false positive: the `all` extra intentionally includes other framework distributions. | Required and normalized-name dependencies were detected, but Cop combines required and optional dependencies in `Project.References`, so the rule cannot distinguish them. |
| .NET sample README presence | 92 warnings for project files without a README in the same directory. | At least 11 projects are linked from their parent `02-agents/Agents/README.md` and are therefore false positives for this policy. The other 81 warnings were not individually triaged. A README in a target's root and a missing root README are both covered by fixtures. |

The built-in Python `bare-except-clauses` check exited 2 on valid
`# type: ignore` syntax with `AttributeError: 'TypeIgnore' object has no
attribute 'col_offset'`. This reproduced on
`python/packages/core/agent_framework/_agent_hooks.py` and a minimal fixture.
Ruff's `E722` check completed on that source without findings; both tools
detected a seeded bare `except`.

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

To rerun the full-repository scan, set the executable path and pass an output
directory outside the checkout. The script writes each package's raw JSON
findings, its standard error, and `summary.json` with per-rule counts by area:

```powershell
$env:COP_EXE = 'C:\path\to\cop.exe'
python .\experiments\agent-cop\scan_repository.py <output-dir> --commit cf5ea1979562efaf993fb3d37958de0c52d612cc
```

To verify the custom rules and fixtures, run from the repository root:

```powershell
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
