# Agent Cop quality pilot

This is a non-blocking experiment, not a CI policy. It answers two questions:

1. **Are Agent Cop's built-in C# and Python packages useful on Agent Framework as-is?**
   No. On commit `cf5ea19` they report 8,274 findings. Triage found no correctness
   defects and only three cosmetic issues. Most findings duplicate or contradict
   policies that Ruff, Pyright, and the .NET analyzers already enforce. One package
   crashes, and the Python packages need source rewrites to finish.
2. **Can Cop's rule language express MAF's own conventions?** Mostly yes. The
   [`rules/`](rules) folder contains three Cop programs. One is a C# profile that
   keeps only the built-in checks consistent with MAF policy. The other two encode
   conventions from [`dotnet/AGENTS.md`](../../dotnet/AGENTS.md) and
   [`python/CODING_STANDARD.md`](../../python/CODING_STANDARD.md) that no configured
   analyzer enforces today. Both convention programs pass `cop verify --strict-structure`,
   so they read parsed code facts rather than raw text.

**Recommendation:** keep the existing analyzers and tests as the required gate. Use
the MAF programs as an optional, advisory review aid while the team decides which
conventions are worth enforcing. Revisit required enforcement only after the Cop
defects below are fixed and a CI run has been measured.

## Contents

| Path | Purpose |
| --- | --- |
| [`scan_repository.py`](scan_repository.py) | Exports a commit with `git archive`, applies the Python workarounds, runs every package and MAF program, and writes raw findings, standard error, and `summary.json`. |
| [`rules/csharp-profile/maf-csharp-profile.cop`](rules/csharp-profile/maf-csharp-profile.cop) | Built-in `csharp-checks` minus 15 rules that conflict with `dotnet/.editorconfig` or proved unreliable. |
| [`rules/csharp-rules/maf-csharp-rules.cop`](rules/csharp-rules/maf-csharp-rules.cop) | Four .NET repository conventions. |
| [`rules/python-rules/maf-python-rules.cop`](rules/python-rules/maf-python-rules.cop) | Four Python repository conventions. |

Each program lives in its own folder because Cop treats all `.cop` files in a folder
as one namespace.

## MAF rule programs

All results are for commit `cf5ea1979562efaf993fb3d37958de0c52d612cc`. Times are
single warm local runs on Linux.

### `maf-csharp-profile` (target `dotnet/src`, 21 s)

The profile cuts `csharp-checks` from 3,215 findings to 188, all in production code.
It removes these rules:

| Removed rules | Reason |
| --- | --- |
| `var-declarations` | `.editorconfig` sets every `csharp_style_var_*` option to `none`. |
| `base-exception-catches`, `undisposed-new`, `uri-tostring` | Equivalents of `CA1031`, `CA2000`, and `CA1054`, which MAF disables. Sampled disposal findings were false positives. |
| `public-method-documented`, `public-property-documented`, `public-documented` | They flag internal types. The build already requires XML docs. |
| `uninstantiated-internal` | Semantic rule; unreliable while Cop cannot resolve MAF's references. |
| `single-type-per-file`, `bool-property-naming`, `bool-parameter-naming`, `method-name-casing`, `extension-class-naming`, `namespace-segments`, `max-parameters`, `ctor-parameter-count` | Styles MAF has not adopted. `IDE1006` enforces the naming rules MAF does use. |

The remaining findings are `swallowed-exceptions` (91), `console-calls` (49, mostly
the shared demo and workflow sample helpers under `Shared/`), `no-swallow-cancellation` (17),
`comment-spacing` (16), `sync-over-async-calls` (4), `no-trailing-whitespace` (4),
`try-pattern-returns-bool` (4), and three single findings. The C# triage below still
applies: the exception and sync-over-async findings that were sampled are intentional,
so the team should decide whether `swallowed-exceptions` and `console-calls` belong
in the profile at all.

The profile inherits two text-based rules (`hasTab`, `hasTrailingWhitespace`) from
the built-in package, so only this program fails `--strict-structure`.

### `maf-csharp-rules` (target `dotnet`, 60 s)

| Rule | Convention | Findings | Assessment |
| --- | --- | --- | --- |
| `maf-test-aaa-comments` | "Add Arrange/Act/Assert comments" in tests. `// Arrange` is optional; combined markers such as `// Act & Assert` count for both. | 1,353 of about 7,800 `[Fact]`/`[Theory]` tests | Accurate, but many hits are short tests that delegate to a helper. The team should decide whether such tests are exempt. |
| `maf-string-equality` | "Use `string.Equals` with an explicit `StringComparison` rather than `==`." | 17 production, 52 tests, 18 samples | All sampled hits are real comparisons with a string literal, for example `pollResult.Status == "timeout"`. Comparisons between two string variables need symbol types, so they are not reported. |
| `maf-env-var-name` | Environment variable names use `UPPER_SNAKE_CASE`. | 1 | False positive: `SystemRoot` is the operating system's own variable name. |
| `maf-moq-only` | Tests use Moq for mocking. | 0 | Guards against imports of NSubstitute, FakeItEasy, and similar libraries. |

### `maf-python-rules` (target `python/packages`, 28 s)

| Rule | Convention | Findings | Assessment |
| --- | --- | --- | --- |
| `maf-future-annotations` (info) | "Package source files that are new or materially edited MUST use `from __future__ import annotations`." | 121 production modules | Matches an independent `ast` check exactly. It is informational because the standard covers only new or edited files; Cop's `CHECK` command can limit reports to changed lines. |
| `maf-builtin-parameter` | "Code MUST NOT shadow Python built-ins." | 69 production, 22 tests | Mostly parameters named `input`, several on public APIs. Renaming them is a breaking change, so this needs an API decision before enforcement. |
| `maf-typevar-suffix` | "TypeVar names MUST use a descriptive T suffix." | 7 production, 10 tests | Accurate: names such as `T`, `_T`, `R`, and `U`. |
| `maf-builtin-function` | Functions must not shadow built-ins. | 0 | Guard only. |

Ruff's `A` (flake8-builtins) and `FA` (future annotations) rule sets would cover part of
the last three rows if MAF enabled them. That is a simpler alternative to Cop for Python.

### Not written as Cop rules

| Convention | Why |
| --- | --- |
| Copyright header, `Async` suffix, sealed private classes (.NET) | Already enforced by `IDE0073`, `VSTHRD200`, and `CA1852`. |
| Copyright header, docstrings, wildcard imports, exception chaining (Python) | Already enforced by Ruff `CPY`, `D`, `F403`, and `B904`. |
| `__all__` contents, variables shadowing built-ins (Python) | Cop's Python model does not expose assignment targets. Writing these would require text matching, which strict structure forbids. |
| String `==` between two non-literal strings, environment variable names held in constants (.NET) | Needs semantic types or constant values that Cop cannot resolve for MAF today. |

## Built-in package results

`scan_repository.py` ran Agent Cop
`2026.11.9.2+af7a85fd9af0cd079d0b49bc2e4f129e078b10ce` on Windows and again on
Linux. Both runs produced identical counts per package, rule, and area, and listed
the same unscanned files.

| Package | Target | Outcome | Findings (production / tests / samples) |
| --- | --- | --- | --- |
| `csharp-checks` | `dotnet/src` | Completed in 20 to 25 s, but reported 9,996 source-analysis errors (mostly `CS0246`, `CS0103`, and `CS0234`) because it cannot evaluate MAF's MSBuild imports or restore references. | 3,215 / 0 / 0 |
| `csharp-library-checks` | `dotnet/src` | Crashed (exit code 2) in Cop's own package: `isConstructorWithOptions` expects `Constructor`, got `CSharpMethod`. | none |
| `python-checks` | `python/packages` | Completed in 34 to 36 s only after the workarounds below. | 865 / 3,278 / 222 |
| `python-library-checks` | `python/packages` | Completed in 25 to 31 s with the same workarounds. | 92 / 602 / 0 |

Python scans initially failed on the first file containing `# type: ignore`
(`AttributeError: 'TypeIgnore' object has no attribute 'col_offset'`). The marker had
to be rewritten in 266 source and stub files. Cop then failed on lone UTF-16
surrogate literals (`Cannot read incomplete UTF-16 JSON text`), so four files,
including production `core/agent_framework/_skills.py`, are left unscanned.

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

Of 4,365 `python-checks` findings, 3,278 are in tests and 222 in samples or example
scripts. The 865 production findings break down as follows:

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
findings, 75 ask client constructors or async methods to accept `**kwargs`, which
contradicts `python/CODING_STANDARD.md`: "`**kwargs` is an escape route, not the
default shape for known data."

## Cop defects and limitations found

- `csharp-library-checks` crashes on MAF (`isConstructorWithOptions` type mismatch).
- `# type: ignore` comments and lone UTF-16 surrogate literals crash the Python worker.
- C# semantic analysis cannot evaluate MAF's MSBuild imports, which produces 9,996
  unresolved-symbol errors and makes semantic rules unreliable. The two MAF convention
  programs avoid semantic facts and report no analysis errors.
- The built-in `csharp-checks` package fails Cop's own `--strict-structure` check.
- Cop exits 1 for findings and 2 for errors. `scan_repository.py` records each exit
  code in `summary.json` and prints a warning when a package errors, but it still
  exits 0, so always check `summary.json` and the `.stderr.txt` files.
- First use restores packages through the unauthenticated GitHub API, which allows
  60 requests per hour. A rate-limited restore makes packages exit 2. Set
  `GITHUB_TOKEN` to avoid this.

## Reproduce

Install the matching [Agent Cop release](https://github.com/KrzysztofCwalina/cop/releases/tag/v2026.11.9.2)
and Python 3.12. Release ZIP SHA-256 values:

- Windows x64: `372cf2f7bd3976566e9f65e4c1349e84dafc030aa45a962209bd4f5149b04446`
- Linux x64: `ecfb40a6f36c75f576cbb693f14c5a3c7883b33f7a871a11e89e69c52e8857c2`

The Windows run used Python 3.12.10 and .NET SDK 8.0.428. The Linux run used
Python 3.12.16 and .NET SDK 10.0.404, the version pinned by the baseline
`global.json`. The binary checksums do not cover the packages Cop restores into
its user package cache on first use.

Pass an output directory outside the checkout. Rules are read from the current
checkout, so the scanned commit does not need to contain them. Use `--package` to run
a subset:

```powershell
$env:COP_EXE = 'C:\path\to\cop.exe'
python .\experiments\agent-cop\scan_repository.py <output-dir> --commit cf5ea1979562efaf993fb3d37958de0c52d612cc
```

```bash
COP_EXE=/path/to/cop python experiments/agent-cop/scan_repository.py <output-dir> \
  --commit cf5ea1979562efaf993fb3d37958de0c52d612cc \
  --package maf-csharp-rules --package maf-python-rules
```

To run a program directly against a checkout, or to verify it:

```bash
cop run experiments/agent-cop/rules/csharp-rules/maf-csharp-rules.cop -t dotnet
cop verify experiments/agent-cop/rules/python-rules --strict-structure
```

Running the Python programs directly on an unmodified checkout hits the
`# type: ignore` crash described above; `scan_repository.py` applies the workaround.
