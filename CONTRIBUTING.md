# Contributing to Agent Framework

> [!IMPORTANT]
> Opening pull requests is temporarily disabled in this repository for
> contributors without write access. Issues are open, and you can still
> contribute by filing issues and sharing proposed changes from a personal
> fork. See [Contributing While Pull Requests Are Disabled](#contributing-while-pull-requests-are-disabled)
> for the current workflow, and the
> [Microsoft Agent Framework repository update](https://devblogs.microsoft.com/agent-framework/microsoft-agent-framework-repository-update/)
> for background. Reopening direct pull request submissions is currently TBD.

You can contribute to Agent Framework through issues, design proposals, and code
changes. Filing clear issues for bugs or missing capabilities is one of the most
valuable ways to contribute, and code contributions are greatly appreciated. While
direct pull request submissions are disabled, follow the
[fork-and-issue workflow](#contributing-while-pull-requests-are-disabled) below.

This repository is dedicated to the canonical .NET and Python implementations of
Microsoft Agent Framework. Microsoft contributors outside the product team should
engage with the maintainers before submitting pull requests that add new language
implementations or before starting a new Microsoft-owned repository for another
language.

Contributors outside Microsoft are welcome to start their own repositories to
implement Microsoft Agent Framework in other languages, as long as they make it
clear that the effort is not owned or maintained directly by Microsoft.

## Contributing While Pull Requests Are Disabled

Direct pull request (PR) submissions are currently restricted to repository
maintainers, and the timeline for reopening PR submissions is TBD. You can still
contribute bug reports, feature proposals, and code changes through GitHub
issues and your own fork.

### Finding Where to Contribute

1. **Check existing capabilities first.** Review the
   [Microsoft Learn documentation](https://learn.microsoft.com/en-us/agent-framework/),
   the repository [samples](./README.md#more-examples--samples), and existing
   issues to confirm whether a capability or pattern is already supported.
2. **Browse open issues.** Look through the
   [open issues](https://github.com/microsoft/agent-framework/issues) for bugs
   or enhancements you can help reproduce, investigate, or fix.
3. **Propose missing SDK capabilities.** If you identify a real bug or a gap
   that applies to the Agent Framework SDK, open an issue describing the
   problem, real-world scenario, and expected behavior (with a minimal
   reproduction for bugs).

### Submitting a Code Change via a Fork

You are welcome to work on an existing open issue or propose a fix for a newly
filed issue:

1. **Start on the issue first.** Comment on an existing issue to let maintainers
   know you plan to work on it, or open a new issue using the appropriate
   template. For non-trivial changes, wait for the `ready-for-implementation`
   label or an explicit maintainer comment agreeing with the direction before
   investing in implementation (see
   [Before Opening a Pull Request](#before-opening-a-pull-request)).
2. **Fork and develop on a branch.** Create a personal fork of this repository
   and create a descriptive branch off `main` (for example, `fix-issue-123`).
3. **Implement, test, and verify locally.** Follow the language coding
   standards, add tests covering your change, and run the build, test, and
   formatting checks listed in [Development Setup](#development-setup). Review
   the [AI-Assisted Contributions Policy](./AI_CONTRIBUTIONS.md) if you used AI
   tools to prepare your change.
4. **Share your solution on the issue.** Post a comment on the GitHub issue
   with:
   - A link to your fork branch or compare view (for example,
     `https://github.com/<your-handle>/agent-framework/compare/main...<your-branch>`).
   - A concise summary of what changed and why.
   - Confirmation of the local build, test, and formatting checks you ran.
   - Your AI assistance disclosure, if applicable.
5. **Maintainer review and co-author credit.** Maintainers will review the
   proposed solution in the issue. If accepted, a maintainer will incorporate
   the change in a pull request and credit you as a co-author
   (`Co-authored-by`) on the commit.

> [!NOTE]
> Sharing a branch from a fork does not guarantee acceptance or immediate
> review. Maintainers prioritize review capacity across open issues and
> contributions, and may request adjustments before incorporating a change.

### Questions and Community Channels

If you have questions about how Agent Framework works, want feedback on a
scenario, or need guidance on getting started, please use our public channels so
maintainers and the wider community can help:

- [GitHub Discussions](https://github.com/microsoft/agent-framework/discussions)
  for usage questions, architecture topics, and ideas.
- [Discord](https://discord.gg/b5zjErwbQM) for community chat.
- [Public Community Office Hours](./COMMUNITY.md#public-community-office-hours)
  for live Q&A with the team.

## Reporting Issues

We always welcome bug reports, API proposals and overall feedback. Here are a few
tips on how you can make reporting your issue as effective as possible.

### Where to Report

New issues can be reported in our [list of issues](https://github.com/microsoft/agent-framework/issues).

Before filing a new issue, please search the list of issues to make sure it does
not already exist.

If you do find an existing issue for what you wanted to report, please include
your own feedback in the discussion. Do consider upvoting (👍 reaction) the original
post, as this helps us prioritize popular issues in our backlog.

### Writing a Good Bug Report

Good bug reports make it easier for maintainers to verify and root cause the
underlying problem.
The better a bug report, the faster the problem will be resolved. Ideally, a bug
report should contain the following information:

- A high-level description of the problem.
- A _minimal reproduction_, i.e. the smallest size of code/configuration required
  to reproduce the wrong behavior.
- A description of the _expected behavior_, contrasted with the _actual behavior_ observed.
- Information on the environment: OS/distribution, CPU architecture, SDK version, etc.
- Additional information, e.g. Is it a regression from previous versions? Are there
  any known workarounds?

## Contributing Changes

Project maintainers will merge accepted code changes from contributors.

We welcome contributions, but maintainers must prioritize their limited review time
across issues and pull requests, so we may not be able to get to reviewing every
contribution immediately.

AI tooling has also made it easier for more people to submit contributions,
which has increased the overall volume we receive. AI-assisted contributions
are permitted, but contributors remain responsible for understanding, verifying,
and supporting everything they submit. Review the
[AI-Assisted Contributions Policy](./AI_CONTRIBUTIONS.md) before submitting
materially AI-assisted work. Contributors should expect longer wait times for
reviews.

### Before Opening a Pull Request

Changes to GitHub Actions workflows under `.github/workflows/` are reserved for
the repository's maintainer team. Pull requests from external contributors that
add, modify, delete, or move files in this directory will be closed, even when
they also include other changes. If you want to suggest a workflow improvement,
open an issue instead.

Except for trivial changes, create or reuse an issue before starting
implementation. A trivial change is an obvious correction whose desired result
is not reasonably in dispute, such as fixing a typo or broken documentation
link. A small code diff is not automatically trivial.

Repository-maintained scheduled automation may open recurring maintenance pull
requests without an issue when the pull request identifies the generating
workflow.

For non-trivial changes:

1. Search for an existing issue before creating a new one.
2. Describe the problem, supporting evidence or reproduction, desired outcome,
   and relevant scope or alternatives.
3. Wait for a maintainer to add the `ready-for-implementation` label or
   explicitly comment that the proposed direction is ready for implementation.

Automated triage, issue assignment, reactions, and silence do not indicate
approval. Maintainer agreement means that a contribution is welcome for review;
it does not promise that a future pull request will be merged.

Pull requests for non-trivial changes may be closed without detailed review when
they are neither linked to an agreed issue nor generated by
repository-maintained scheduled automation, or when they duplicate existing
work. For a trivial change without an issue, explain why it qualifies as trivial
in the pull request's **Related Issue** section.

Note that your pull request may receive automated review comments from a bot; addressing or
at least replying to those comments will help fast track the eventual human review.

### Pull Request Titles

Pull request titles follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/).
Pull requests are squash-merged, so the title becomes the commit message on `main`. Release
notes and future release tooling read it from there.

```text
<type>(<language>:<target>)[!]: <description>
```

- **type**: one of `feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `build`, `ci`, `chore`,
  or `revert`.
- **language**: `python` or `dotnet`.
- **target**: the package, optionally followed by a feature with dashes. Use the package
  name without the common prefix: `core` for `agent-framework-core`, `abstractions` for
  `Microsoft.Agents.AI.Abstractions`, and `ai` for `Microsoft.Agents.AI`. For example,
  `python:core-mcp`, `python:declarative-workflows`, or `dotnet:workflows-declarative`.
  Use `samples`, `tests`, `tooling`, or `docs` for changes outside a package.
- **`!`**: marks a breaking change, see [Breaking Changes](#breaking-changes).
- **description**: a short, imperative summary in lowercase, without a trailing period.

Examples:

```text
feat(python:core-mcp): add tool filtering
fix(dotnet:workflows-declarative): handle empty input
feat(python:core)!: remove deprecated chat options
docs(python:samples): fix broken links
ci: update pinned actions
```

Prefer one language per pull request. If a change must touch both, list both sides with
commas: `feat(python,dotnet:core,abstractions): add agent metadata`. Several targets in one
language use the same form: `fix(python:core,openai): ...`. Leave out the scope only for
changes outside `python/` and `dotnet/`, such as `ci: ...` or `docs: ...`. A repository-wide
change that also edits files under `python/` or `dotnet/` names those languages, for example
`ci(python,dotnet:docs,tooling): ...`.

The **Conventional PR title** check validates the title against the changed files. A
workflow adds the language label, a `type: <type>` label, and the `breaking change` label
from the title. It never edits the title.

For a breaking revert, use a title such as `revert(python:core)!: remove added API`.
GitHub's generated `Revert "..."` title does not mark the revert itself as breaking.

Issue titles are plain descriptions without prefixes. The issue template sets the issue
type and language label.

### DOs and DON'Ts

DO's:

- **DO** follow the standard coding conventions

  - [.NET](https://learn.microsoft.com/dotnet/csharp/fundamentals/coding-style/coding-conventions)
  - [Python](./python/CODING_STANDARD.md)

- **DO** follow the repository's language-specific standards when local file style
  diverges. Do not copy non-conforming legacy patterns.
- **DO** follow the [Python code-quality guidance](./python/.github/skills/python-code-quality/SKILL.md)
  for formatting, linting, and repository hooks.
- **DO** include tests when adding new features. When fixing bugs, start with
  adding a test that highlights how the current behavior is broken.
- **DO** keep the discussions focused. When a new or related topic comes up
  it's often better to create new issue than to side track the discussion.
- **DO** clearly state on an issue that you are going to take on implementing it.
- **DO** wait for explicit maintainer agreement before implementing a non-trivial
  change.
- **DO** blog and tweet (or whatever) about your contributions, frequently!

DON'Ts:

- **DON'T** surprise us with non-trivial pull requests. File an issue and agree
  on the problem and direction before investing in implementation.
- **DON'T** submit code or content whose origin, behavior, or licensing you cannot
  verify. If you find third-party code that may fit Agent Framework, file an
  issue and start a discussion before proceeding.
- **DON'T** submit PRs that alter licensing related files or headers. If you believe
  there's a problem with them, file an issue and we'll be happy to discuss it.
- **DON'T** make new APIs without filing an issue and discussing with us first.

### Breaking Changes

Contributions must maintain API signature and behavioral compatibility. Contributions
that include breaking changes require explicit maintainer approval and documentation.
Please file an issue and agree on the direction before implementing a breaking change.
Mark a breaking change with `!` before the colon in the pull request title, for example
`feat(python:core)!: remove deprecated chat options`. A workflow then adds the `breaking change`
label. Use `!` for every breaking change, including in alpha, beta, and release-candidate
packages: release tooling decides the version bump from the package stage, not from `!`.
The `!` declares intent; it does not grant design approval.

#### Python Public API Compatibility

Python pull requests run a non-blocking [Griffe](https://mkdocstrings.github.io/griffe/)
check that compares the pull request's public API with its base commit. The workflow only
runs when Python files change, and reports potential breaking changes as annotations and
in the job summary. The experimental `agent-framework-lab` package is excluded. The
workflow checks out only trusted base-branch code, fetches GitHub's synthetic merge commit
without checking it out, and statically parses its Python source from a temporary directory
without importing it. This supports fork pull requests while keeping the comparison current
when a pull request branch is behind `main`. If GitHub has not produced a current synthetic
merge ref—typically while the pull request has merge conflicts—the advisory comparison is
skipped and reruns when the pull request is updated.

Only APIs from packages marked `released` in `python/PACKAGE_STATUS.md` are checked.
Prerelease packages and APIs marked with `@experimental` or `@release_candidate`—including
members of a staged class—are excluded. Package state and feature-stage markers are read
from the base commit, so changing either in the same pull request cannot suppress a
compatibility finding. The Griffe version is pinned in
`python/tooling/requirements-api-compatibility.txt`; the workflow reads that pin from the
trusted base commit. Instance-attribute initializer values are excluded because Griffe derives them from
constructor control flow and can report implementation-only assignment changes; other
Griffe-detected attribute value changes remain checked.

If a breaking change is intentional, add `!` to the pull request title (see
[Pull Request Titles](#pull-request-titles)); a workflow adds the `breaking change` label.
The label declares that the detected break is intentional; normal repository
review and merge policies determine whether the change is approved. The compatibility
workflow still reports acknowledged changes but succeeds. Without the label, the comparison
step fails; the job is configured as non-blocking so it cannot prevent a merge while the
workflow is being evaluated.

#### Automated API Compatibility Validation

The .NET projects use [Package Validation](https://learn.microsoft.com/dotnet/fundamentals/package-validation/overview)
to automatically detect API breaking changes. This validation runs during `dotnet build`
(Release configuration) and `dotnet pack`, comparing the current API surface against the
latest published NuGet baseline version.

**What gets validated:** By default, packable RC packages (`IsReleaseCandidate=true`) and
GA packages (`IsGenerallyAvailable=true`) that have a published NuGet baseline and do not
override validation settings are automatically validated. The shared baseline version and
default validation settings are defined in `dotnet/nuget/nuget-package.props`, but
individual projects may opt out (for example by setting `EnablePackageValidation=false`).

**If the build fails with CP errors (e.g., CP0001, CP0002):**

1. **Unintentional breaking change** — Refactor your code to maintain backward compatibility.
2. **Intentional breaking change** (approved by maintainers) — Generate a suppression file:
   ```bash
   dotnet build <project>.csproj -c Release /p:ApiCompatGenerateSuppressionFile=true
   ```
   This creates or updates a `CompatibilitySuppressions.xml` in the project directory.
   Include this file in your PR with justification for the breaking change.

**After each release:**

1. Delete all `CompatibilitySuppressions.xml` files from validated projects.
2. Update `PackageValidationBaselineVersion` in `dotnet/nuget/nuget-package.props` to the
   newly published version.

For more details, see the [Package Validation diagnostic IDs](https://learn.microsoft.com/dotnet/fundamentals/package-validation/diagnostic-ids).

#### Public API Baselines

Released .NET packages also use `Microsoft.CodeAnalysis.PublicApiAnalyzers` to make source-level public API changes visible during builds. The `PublicAPI.*.txt` files use `#nullable enable` so nullability annotations are tracked as part of the public API surface. When adding, changing, or removing public APIs in a released package, update the package's `PublicAPI.Unshipped.txt` file with the analyzer-provided entries and include that change in your PR. The build will fail if public API changes are not reflected in the baseline files.

If local or CI builds report Public API Analyzer warnings or errors, handle each diagnostic separately:

- `RS0016` reports a newly exposed public API that is missing from the baseline. The preferred fix is to use the analyzer code fix on the affected code symbol to add the missing API entry automatically. Alternatively, run `dotnet format` for `RS0016` from the repository root:

  ```powershell
  dotnet format .\dotnet\agent-framework-dotnet.slnx analyzers --diagnostics RS0016
  ```

- `RS0017` reports that a declared public API was deleted. Restore the API if the deletion was accidental; otherwise, record the removed signature in the package's `PublicAPI.Unshipped.txt` file with the `*REMOVED*` prefix by using the corresponding code fix, or the following dotnet format script:

  ```powershell
  dotnet format .\dotnet\agent-framework-dotnet.slnx analyzers --diagnostics RS0017
  ```

After a release, the `Promote Shipped APIs` workflow moves entries from `PublicAPI.Unshipped.txt` to `PublicAPI.Shipped.txt` and opens or updates a promotion PR. Publish builds fail if released packages still contain unshipped public API entries.

### Suggested Workflow

We use and recommend the following workflow:

1. Complete the [issue-first process](#before-opening-a-pull-request).
   - Skip the issue only for a trivial change as defined above.
   - Reuse an existing issue on the topic when possible.
   - Clearly state that you are going to take on implementing it, if that's the case.
     You can request that the issue be assigned to you. Note: The issue filer and
     the implementer don't have to be the same person.
2. Create a personal fork of the repository on GitHub (if you don't already have one).
3. In your fork, create a branch off of main (`git checkout -b mybranch`).
   - Name the branch so that it clearly communicates your intentions, such as
     "issue-123" or "githubhandle-issue".
4. Make and commit your changes to your branch.
5. Add new tests corresponding to your change, if applicable.
6. Run the relevant scripts in [the section below](#development-setup) to ensure that your build is clean and all tests are passing.
7. Submit your changes:
   - **While pull requests are disabled** for contributors without write access,
     post a link to your fork branch or compare view on the GitHub issue as
     described in
     [Submitting a Code Change via a Fork](#submitting-a-code-change-via-a-fork).
   - **When opening a PR directly** against the repository's **main** branch:
     - Give it a [Conventional Commits title](#pull-request-titles).
     - Link the agreed issue with a closing keyword, or explain why the change
       is a trivial exception.
     - Complete the AI assistance disclosure in the pull request template.
     - Verify that all the Continuous Integration checks are passing.
8. Address feedback from the code maintainers. Reply to every review comment with
   the outcome and resolve each completed review conversation yourself before
   requesting another review.
9. When area owners have signed off, and all checks are green, your PR will be merged.

### Resolving PR Review Comments

PR authors are responsible for closing out all review conversations on their pull
requests, including conversations opened by reviewers. Do not wait for the reviewer
or a maintainer to resolve completed conversations for you.

For every review comment:

- If the feedback was addressed, reply with a brief explanation and, preferably,
  the commit containing the change.
- If the feedback was not addressed, reply with the reason why.

After replying and completing any necessary discussion, **resolve the conversation
yourself**. Leave a conversation open only while it has an unanswered question or
active discussion. Reviewers may reopen a conversation if further changes or
discussion are needed.

### Development Setup

Each language has its own dev setup guide, coding standards, and build scripts:

- **Python**: [Dev Setup](./python/DEV_SETUP.md) · [Coding Standard](./python/CODING_STANDARD.md) · [README](./python/README.md)
  - From the `./python` directory:
    - Build: `uv run poe build`
    - Unit tests: `uv run poe test -A -m "not integration"`
    - Integration tests: `uv run poe test -A -m integration` (requires API keys/endpoints)
    - Format + lint: `uv run poe syntax`
    - All checks: `uv run poe check`
- **.NET**: [README](./dotnet/README.md) · [Agent Instructions](./dotnet/AGENTS.md)
  - From the `./dotnet` directory:
    - Build: `dotnet build`
    - Unit tests: `dotnet test --filter-query "/*UnitTests*/*/*/*"`
    - Integration tests: `dotnet test --filter-query "/*IntegrationTests*/*/*/*"` (requires API keys/endpoints)
    - Linting (auto-fix): `dotnet format`

#### Microsoft Internal Feed Proxy for GitHub Copilot SDK (.NET)

Microsoft contributors can route GitHub Copilot SDK npm downloads through the internal proxy without passing extra `dotnet` arguments:

1. Create `dotnet/Directory.Build.rsp` with:

   ```text
   -p:CopilotNpmRegistryUrl=https://packagefeedproxy.microsoft.io/npm/
   ```

When running `dotnet build` (or other `dotnet` commands) from the `./dotnet` directory, this property is applied automatically.

### PR - CI Process

The continuous integration (CI) system will automatically perform the required
builds and run tests (including the ones you are expected to run) for PRs. Builds
and test runs must be clean.

If the CI build fails for any reason, the PR issue will be updated with a link
that can be used to determine the cause of the failure.
