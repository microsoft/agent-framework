---
status: proposed
contact: eavanvalkenburg
date: 2026-12-07
deciders: eavanvalkenburg
---

# Conventional Commits for pull request titles

## Context and Problem Statement

Pull requests are squash-merged, so each PR title becomes one commit on `main`. Titles used
free-form `Python:` / `.NET:` prefixes and a `[BREAKING]` marker, which workflows added and kept
in sync with labels by editing titles. Release notes need the language, package, kind of change,
and breaking status of every PR, and we want future release automation to read them from the
commit history. How do we make PR titles structured enough for that?

## Decision Drivers

- Release notes and future release tooling must derive language, package, change type, and
  breaking status from `main` alone.
- Python and .NET release separately, from one repository with many packages.
- Breaking changes in alpha, beta, and release-candidate packages must stay visible, but must
  not cause a major version bump.
- Contributors should not be surprised by workflows that rewrite their titles.

## Considered Options

- Keep the current prefixes and title automation.
- Conventional Commits with a free-form scope.
- Conventional Commits with a `<language>:<target>` scope, validated in CI.

## Decision Outcome

Chosen option: "Conventional Commits with a `<language>:<target>` scope, validated in CI",
because it is a widely used standard that tooling understands, and the structured scope makes
the language and package visible in history, release notes, and labels.

Format: `<type>(<language>[,<language>]:<target>[,<target>])[!]: <description>`.

- Types: `feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `build`, `ci`, `chore`, `revert`.
- Language: `python` or `dotnet`. A target is required when a language is given.
- Target: the package name without the common prefix (`core`, `abstractions`, `ai`,
  `workflows-declarative`), optionally followed by a dash-separated feature (`core-mcp`).
  `samples`, `tests`, `tooling`, and `docs` cover changes outside a package.
- No scope only for changes outside `python/` and `dotnet/`. A repository-wide change that also
  edits files under `python/` or `dotnet/` names those languages, usually with the `docs` or
  `tooling` target, for example `ci(python,dotnet:docs,tooling): ...`. There is no exception for
  unscoped `ci`, `docs`, or `chore` titles, so the language in the scope always matches the
  changed files.
- The scope is for people, release notes, and labels. Release tooling selects the packages to
  release from the changed paths of each commit, not from the scope. A changed package that is
  missing from the scope is therefore a warning, not an error.
- `!` marks every breaking change. The package's release stage, not `!`, decides the version
  bump: alpha, beta, and RC packages never take a major bump.
- Issue titles are plain descriptions; issue templates set the issue type and language label.

Implementation:

- The `Conventional PR title` check (`.github/workflows/pr-title.yml`) validates the title
  against the changed files. It reads the title and labels from the API, so reruns check the
  current title. On `merge_group`, it checks every PR in the group again, so a title edited after
  the PR was queued is still checked before it becomes the squash commit. If a PR changes more
  than 3,000 files, the API cannot list them all; the check then validates only the title and
  warns that the scope was not compared with the files. Known packages come from the filesystem (`python/packages/*` with a
  `pyproject.toml`, `dotnet/src/*/*.csproj`) of both the base branch and the PR, rather than a
  separate registry file that could drift.
- `label-pr.yml` adds the language, `type: <type>`, and `breaking change` labels from the title,
  and removes a stale `type: <type>` label. It never edits titles. The workflows that edited PR
  and issue titles are removed.
- `.github/release.yml` groups generated release notes by these labels.
- Dependabot and maintenance workflows use conforming titles.
- The repository's squash-merge commit title is set to the PR title.
- The `type: <type>` labels are created in the repository up front, because the labeling job
  cannot create labels. Until they exist, the job logs a warning and still adds the other labels.

### Consequences

- Good, because release notes and future release automation can rely on structured titles.
- Good, because titles are never rewritten by automation.
- Good, because new packages are valid targets without a registry update.
- Bad, because contributors must learn the format; the check explains failures and links to
  `CONTRIBUTING.md`.
- Neutral, because older history keeps the legacy prefixes; the breaking-change detection in the
  API compatibility workflow still accepts `[BREAKING]` during the transition.

## More Information

The title check is advisory at first and is listed in Merge Gatekeeper's ignored checks, because
Merge Gatekeeper does not rerun when a title is edited. It becomes a separate required check in
the branch ruleset (for pull requests and the merge queue) once the advisory period shows no
false positives.

Release automation is out of scope for this decision but is the main consumer it is designed
for. Follow-up work:

- Release tooling maps types to version bumps per package, using the packages from changed
  paths:

  | Title | Stable package | Alpha, beta, or RC package |
  | --- | --- | --- |
  | `feat` | minor | next prerelease |
  | `fix`, `perf` | patch | next prerelease |
  | `!` (any type) | major | next prerelease, never a major bump |
  | other types | no release | no release |

- The breaking-change check only compares the `breaking change` label with `!`. It could also
  link `!` to the API compatibility checks (the .NET `PublicAPI` baselines and the Python API
  compatibility workflow), so an incompatible API change without `!` is flagged.

Build and publish stay deterministic workflows; this decision does not change them.
