---
status: proposed
contact: eavanvalkenburg
date: 2026-12-08
deciders: eavanvalkenburg, SergeyMenshykh, rogerbarreto, westey-m, jpalvarezl, sophia-ramsey, baywet, dargilco
---

# Delivery guardrails specification

## Scope

This specification details the decision proposed in [ADR 0059](../decisions/0059-delivery-guardrails.md).
It covers Python and .NET delivery from issue intake through PR admission, implementation, review,
merge, release, and post-release. Rules and thresholds are proposals for review, not a record of
implementation. Their evolution requires reviewed specification changes; architectural changes
follow the ADR process.

## Principles and trust boundaries

- Product judgment stays human: maintainers own priority, acceptance, scope, and compatibility decisions.
- Automation may close or block only on deterministic signals. Agent judgment may label, summarize,
  or recommend; it does not independently close, approve, or publish. The proposed post-lift closure
  paths in IT-7 and PA-14 require resolution under [Open questions for review](#open-questions-for-review).
- Build and publication are deterministic workflows, never agent-driven. Package selection, versions,
  builds, approvals, and publication are workflow decisions. Agents may at most draft release-note
  prose in this path, under RL-NOTES.
- Standard SemVer is driven by Conventional Commit merge metadata, not date-based versions. The
  PR-title contract is defined in [Conventional Commit PR titles](#conventional-commit-pr-titles).
- Policy comes only from the protected base branch, never from PR content.

Every guardrail is either **Permanent**, retained regardless of track record, or a **Trust gate**,
a human-in-the-loop requirement or restriction that changes only on evidence against its lift and
re-tighten conditions. Mechanisms are deterministic unless explicitly identified as an **agent
signal**, which can only label or recommend.

### Protected-base PR automation

Do not use `pull_request_target` or depend on its continued availability: GitHub's removal of that
trigger must not invalidate these controls. PR automation that needs more than a read-only token
uses two stages:

| Stage | Trigger and workflow source | Authority | Permitted work |
| --- | --- | --- | --- |
| Unprivileged | `pull_request`, workflow from the PR merge ref | Read-only `GITHUB_TOKEN`, no secrets | Build and test PR code; upload informational results |
| Privileged | `workflow_run` on stage-1 completion, workflow from `main` | Metadata-only PR, issue, and commit-status writes; no secrets | Label, comment, set a commit status, close, or lock using independently verified API facts |

The privileged stage must:

- Trust nothing stage 1 produces. A fork can change its workflow, add another workflow with the
  same name, or forge artifacts. Find the PR using `workflow_run.head_sha` and the head repository;
  the event's `pull_requests` list can be empty for forks. Require exactly one open PR whose current
  head matches that SHA and repository. Re-read title, author, association, labels, and changed files
  from the GitHub API.
- Treat artifacts only as informational data, such as a test summary. Validate schema and size.
  Artifacts must never select the PR, a label, a closure, or any privileged action.
- Never check out or execute PR content. Check out only `main`.
- Act only on the current head. If it moved since stage 1, do nothing; a newer run must act instead.
  Refuse ambiguous PR identification.
- Request at most `pull-requests: write`, `issues: write`, and `statuses: write`. Do not use
  repository secrets, deployment environments, `contents: write`, `packages: write`, `id-token: write`,
  or cloud credentials. Work needing broader authority, including secret-bearing integration tests
  and release build/publication, runs only after maintainer promotion to a protected commit.

Under PA-6, first-time-contributor runs wait for maintainer approval, so `workflow_run` cannot
enforce admission rules before that approval. A scheduled sweep from `main` uses the same API-only
logic for rules that cannot wait, including blocked accounts, rate limits, and protected paths.
Checks needing no PR code run in the sweep or privileged stage; stage 1 can serve only as a trigger.

### Policy ownership and failure handling

Protected-branch policy records each guardrail's ID, owner, mode (`advisory`, `blocking`, or `off`),
and trust-gate state. Mode changes use reviewed policy PRs and are audited. Each automated path
has a documented disable switch usable by a maintainer.

For immediate re-tightening, a named maintainer may activate the guardrail's pre-authorized
runtime suspension. This switch can only make enforcement stricter; it cannot change protected
policy or lift a gate. The suspension is audited and remains active until a reviewed policy PR
records the re-tightened mode. Automation may detect a re-tighten condition and alert the owner,
but cannot bypass branch protection or change protected policy.

Every automated PR closure names the exact rule and compliance steps in a comment, applies a
rule-specific label, and permits an audited maintainer reopen and override. It never runs untrusted
PR code with secrets.

Review trust gates monthly against their lift conditions. Record false positives, overrides, and
disable-switch use alongside resolution time, time to human review, throughput, corrective-patch
causes, release success, repair time, and version adoption. When a re-tighten condition occurs, a
named maintainer activates the stricter runtime suspension described above and opens a review
issue for the protected-policy change.

## Repository foundation guardrails

| ID | Rule | Enforcement | On failure | Type |
| --- | --- | --- | --- | --- |
| RF-1 | Workflows and policy come from the protected base, never the PR head | Two-stage PR automation above; no `pull_request_target` | Privileged stage refuses to act; lint fails on `pull_request_target` or a `workflow_run` requesting secrets, environments, or scopes beyond PR, issue, and status writes | Permanent |
| RF-2 | Agents and bots cannot bypass branch protection or rulesets on `main` | Rulesets with no bypass actors except named maintainers | Merge refused | Permanent |
| RF-3 | Each workflow and agent identity uses least-privilege tokens | Explicit `permissions:` blocks; separate identities per phase | Workflow fails lint | Permanent |
| RF-4 | Third-party actions are pinned to commit SHAs | Action-pinning check | Check fails | Permanent |
| RF-5 | Changes to `.github/`, policy files, release tooling, and CODEOWNERS require a designated owner | CODEOWNERS and ruleset | Merge refused | Permanent |
| RF-6 | Every guardrail has a disable switch and owner | Protected-branch policy | Guardrail cannot be enabled | Permanent |

## Intake and triage guardrails

| ID | Rule | Enforcement | On failure | Type |
| --- | --- | --- | --- | --- |
| IT-1 | Issue and comment content is data, never instructions | Fixed agent system policy; no write tools beyond labels and comments | Agent output discarded | Permanent |
| IT-2 | Security reports leave the public tracker | Template and keyword routing to MSRC; restricted evidence never posted publicly | Content hidden; reporter redirected | Permanent |
| IT-3 | Public and restricted intake use separate identities, storage, and tools | Separate agent identities and data stores | Access denied and audited | Permanent |
| IT-4 | Maintainer-decision state stays until a maintainer acts | Label removable only by maintainer workflow | Label restored | Permanent |
| IT-5 | Priority, acceptance, and scope expansion are maintainer decisions | Agent may only suggest | Agent-set values reverted | Permanent |
| IT-6 | Reproduction is isolated, without network access to internal resources or secrets | Ephemeral sandbox | Run aborted | Permanent |
| IT-7 | Automation closes duplicate and out-of-scope issues only through the closure gate | Agent signal plus maintainer confirmation | Issue stays open | Trust gate |

**IT-7 lift:** after 3 months, at least 95% of agent close recommendations are accepted unchanged.
After lifting, automation may close with a comment and a 7-day reopen window.
**Re-tighten:** more than 2 maintainer reopens in a month.
The post-lift authority conflicts with the deterministic-closure principle and remains an open
review question; the thresholds do not settle that authority.

## PR admission guardrails

These rules decide whether a PR may enter review. Closure uses deterministic signals, subject to
the unresolved PA-14 post-lift proposal.

| ID | Rule | Enforcement | On failure | Type |
| --- | --- | --- | --- | --- |
| PA-1 | CLA is signed | CLA bot | Blocked; auto-close after 14 days unsigned | Permanent |
| PA-2 | PR title follows [Conventional Commit PR titles](#conventional-commit-pr-titles) | Title check against the changed files | Blocked until fixed; maintainers may edit the title | Permanent |
| PA-3 | External feature PRs link an issue with maintainer-authenticated acceptance | Linked-issue check requires a maintainer-applied acceptance label (such as `ready-for-implementation`) and verifies the actor's maintainer permission from the API; a missing or unverified acceptance blocks admission | Blocked; auto-close after 14 days | Permanent |
| PA-4 | PR template includes change class, packages, compatibility, and tests | Structured-field check | Blocked until complete | Permanent |
| PA-5 | Fork PRs modifying `.github/`, release tooling, build scripts, or policy files require an author with write access | Path check | Closed immediately unless author has write access; maintainers may reopen | Permanent |
| PA-6 | First-time-contributor workflow runs need maintainer approval | GitHub Actions fork-approval setting | Workflows do not run | Permanent |
| PA-7 | Blocked or previously abusive accounts cannot submit PRs | Organization block list | Closed and locked | Permanent |
| PA-8 | External authors have a limit on open PRs | Count open PRs per non-member; proposed example: more than 3 | New PRs closed with an explanation | Permanent |
| PA-9 | Diffs contain no secrets, credentials, or high-entropy tokens | Secret scanning and push protection | Blocked; secret revocation process starts | Permanent |
| PA-10 | No committed binaries, minified bundles, or obfuscated code outside allowlisted paths | Path and file-type check | Blocked | Permanent |
| PA-11 | New dependencies use approved sources and licenses | Dependency review action | Blocked | Permanent |
| PA-12 | Diffs exceeding the size limit require an approved design | Changed-lines threshold and design-link check | Blocked; author asked to split or link a design | Permanent |
| PA-13 | PRs do not remain stale indefinitely | No author activity for 30 days after a requested change | Labeled, then closed after 14 more days | Permanent |
| PA-14 | Suspected spam or low-effort generated PRs receive maintainer review | Agent signal only, applied as a label | Labeled, never auto-closed | Trust gate |

**PA-14 lift:** after 3 months, at least 98% precision against maintainer decisions and fewer than
one false positive per month. After lifting, spam-labeled PRs from accounts with no prior merged
contribution may be auto-closed with a reopen path.
**Re-tighten:** any closure of a legitimate contribution reported or reopened by a maintainer.
As with IT-7, post-lift closure authority remains unresolved against the deterministic-closure
principle.

### Conventional Commit PR titles

PRs are squash-merged, so each PR title becomes one commit on `main`. PA-2 applies this format:

```text
<type>(<language>[,<language>]:<target>[,<target>])[!]: <description>
```

- **Types:** `feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `build`, `ci`, `chore`, `revert`.
- **Language:** `python` or `dotnet`. A target is required when a language is given.
- **Target:** the package name without the common prefix (for example `core`, `abstractions`,
  `ai`, `workflows-declarative`), optionally followed by a dash-separated feature (`core-mcp`).
  `samples`, `tests`, `tooling`, and `docs` cover changes outside a package.
- **No scope:** only for changes entirely outside `python/` and `dotnet/`. A repository-wide
  change that also edits those folders names the languages, usually with the `docs` or `tooling`
  target, for example `ci(python,dotnet:docs,tooling): ...`. There is no exception for unscoped
  `ci`, `docs`, or `chore` titles, so the scope language always matches the changed files.
- **Breaking changes:** `!` marks every breaking change, in any release stage. The
  `breaking change` label must agree with `!`. The package's release stage, not `!`, decides the
  version bump under RL-3.
- **Scope versus package selection:** the scope is for people, release notes, and labels. Release
  tooling selects packages from each commit's changed paths (RL-2), not from the scope, so a
  changed package missing from the scope is a warning, not an error.
- **Issues:** issue titles are plain descriptions; issue templates set the issue type and
  language label.

The title check enforces these rules as follows:

- It reads the title and labels from the API, so a rerun checks the current title, and compares
  the scope with the changed files.
- On `merge_group`, it checks every PR in the group again, so a title edited after queuing is
  checked before it becomes the squash commit.
- If a PR changes more than 3,000 files, the API cannot list them all. The check then validates
  only the title and warns that the scope was not compared with the files.
- Known packages come from the filesystem of both the base branch and the PR
  (`python/packages/*` with a `pyproject.toml`, `dotnet/src/*/*.csproj`), not from a separate
  registry that could drift. New packages are valid targets without a registry update.
- The check starts as advisory and becomes a required check for pull requests and the merge queue
  once the advisory period shows no false positives.

Labeling and merge settings follow the title:

- Automation adds language, `type: <type>`, and `breaking change` labels from the title and
  removes a stale `type: <type>` label. It never edits PR or issue titles.
- Generated release notes group changes by these labels.
- Dependabot and maintenance workflows use conforming titles.
- The repository's squash-merge commit title is the PR title.
- During the transition, older history keeps legacy `Python:` / `.NET:` prefixes, and
  breaking-change detection still accepts the legacy `[BREAKING]` marker.

A possible follow-up links `!` to the API compatibility checks (.NET `PublicAPI` baselines and the
Python API compatibility workflow), so an incompatible API change without `!` is flagged.

## Implementation guardrails

| ID | Rule | Enforcement | On failure | Type |
| --- | --- | --- | --- | --- |
| IM-1 | Agents have no registry, release, production, or admin credentials | Identity configuration | Access denied and audited | Permanent |
| IM-2 | Agents work only on accepted issues | Issue must carry maintainer acceptance | Agent will not start | Permanent |
| IM-3 | Feature work links an approved design revision | Design-link check on `feat` PRs | Blocked | Permanent |
| IM-4 | Scope, public API, or compatibility changes beyond the design return to design | API-diff check against design contract | Blocked | Permanent |
| IM-5 | Repair loops and token budgets are bounded | Per-work-item limits | Stopped and escalated | Permanent |
| IM-6 | Agents may not edit policy, workflows, or CODEOWNERS | Path restriction for agent identities | Push rejected | Permanent |

## Checks and evidence guardrails

| ID | Rule | Enforcement | On failure | Type |
| --- | --- | --- | --- | --- |
| CE-1 | Required checks run on the current head commit | Ruleset required checks | Merge refused | Permanent |
| CE-2 | Zero discovered tests is a failure | Test-runner configuration | Check fails | Permanent |
| CE-3 | Tests are not deleted, skipped, or weakened without a linked design or maintainer approval | Diff check on test files and skip markers | Blocked | Permanent |
| CE-4 | Public API changes are detected and classified | API-diff tooling per language | Blocked if unclassified or an undeclared breaking change | Permanent |
| CE-5 | Breaking signals agree: `!`, label, and compatibility fields | Agreement check | Blocked | Permanent |
| CE-6 | Packages build and install from the PR | Package build and install smoke test | Blocked | Permanent |
| CE-7 | Tests cover the design's acceptance criteria | Marker and trait traceability check | Advisory | Trust gate |

**CE-7 lift to blocking:** per area, once its design contract exists and the check has run for one
month with no false positives. A re-tighten condition is not specified; the stricter transition
and subsequent failure policy require review rather than an invented automatic rule.

## Review and merge guardrails

| ID | Rule | Enforcement | On failure | Type |
| --- | --- | --- | --- | --- |
| RM-1 | Independent agent review applies to the current head | Review workflow keyed to head SHA | Review re-run | Permanent |
| RM-2 | Agent reviews never count as required approvals | Ruleset counts human approvals only | Merge refused | Permanent |
| RM-3 | Approvals reset on new commits | Ruleset dismisses stale approvals | Re-approval required | Permanent |
| RM-4 | The author or implementing agent cannot be the required reviewer | Ruleset | Merge refused | Permanent |
| RM-5 | All review threads are resolved | Ruleset | Merge refused | Permanent |
| RM-6 | Title, breaking signals, and checks are rechecked at merge time | Merge queue or final check | Merge refused | Permanent |
| RM-7 | Every PR requires one human code review, subject to class-specific trust gates | Ruleset | Merge refused | Trust gate per class |

RM-7 lifts one class at a time:

| Class | Lift condition | After lifting | Re-tighten when |
| --- | --- | --- | --- |
| Generated version bumps from the release workflow | 10 releases with no version error | Auto-merge after checks | Any version error |
| Trusted dependency-bot PRs touching only version declarations and lockfiles | 3 months and a predefined minimum sample of maintainer-reviewed updates with no regression attributable to those updates | Auto-merge after checks | Any regression traced to an auto-merged update |
| Pure bug fixes by agents | 3 months with corrective-patch rate no higher than human-reviewed fixes | Still one human review, but no design approval | Any corrective patch traced to misclassification |
| Zero-approval pure bug fixes | Prior class stable for 6 months, plus sampled post-merge review | Auto-merge with sampled review | Any escaped defect in the class |

Eligibility comes from protected policy and verified change facts, never a PR's claim in its
title or labels. Reduced approval does not grant bypass authority to an agent identity.

## Release guardrails

| ID | Rule | Enforcement | On failure | Type |
| --- | --- | --- | --- | --- |
| RL-1 | Build and publication are deterministic workflows, not agents | Workflow identities only | Agent-driven build/publication is not possible by design | Permanent |
| RL-2 | Only changed packages are released | Deterministic package selection | Release input rejected | Permanent |
| RL-3 | Versions derive from merge headers and per-package selection | Deterministic version derivation below | Release input rejected | Permanent |
| RL-4 | Builder is secretless and ephemeral; publisher runs no repository code | Separate jobs and identities | Access denied and audited | Permanent |
| RL-5 | Publisher verifies hashes and provenance of the tested files | Hash and attestation check | Publication refused | Permanent |
| RL-6 | Existing versions are never overwritten | Publisher check and registry immutability | Upload refused | Permanent |
| RL-7 | Partial or failed publication halts the language and raises Priority 1 | Pipeline state and incident automation | Later releases blocked | Permanent |
| RL-8 | Major versions and first stable releases need maintainer approval | Environment approval keyed on bump type | Waits for approval | Permanent |
| RL-HITL | Every publication needs human approval | Protected environment with required reviewers | Waits for approval | Trust gate |
| RL-SCHED | Scheduled release runs require a lifted gate | Policy flag | Manual trigger only | Trust gate |
| RL-NOTES | Release-note prose is agent-drafted and human-edited | Notes PR or approval-step review | Notes not published | Trust gate |

### Package selection and version derivation

Select packages deterministically from changed packaged files, metadata, dependency closure,
shared build inputs, and generators, not the PR-title scope. Build and test unsigned package
files once in the secretless builder. The protected publisher verifies those files and their
provenance, signs through ESRP, and publishes without running repository code.

RL-3 proposes the following standard SemVer mapping for each selected stable package. The highest
bump across the release window wins. Packages in a prerelease phase follow their prerelease policy.

| Merge metadata | Bump for each selected package |
| --- | --- |
| `feat` | Minor |
| `fix`, `perf` | Patch |
| `!` or `BREAKING CHANGE` with approved breaking change | Major |
| `refactor`, `build` touching packaged code | Patch |
| `docs`, `test`, `ci`, `chore` | None, unless packaged files changed, then patch |
| `revert` | Bump of the reverted change, minimum patch |

The Conventional Commits proposal suggested a different mapping: other types produce no release,
and packages in alpha, beta, or release-candidate stages take the next prerelease for `feat`,
`fix`, `perf`, and `!`, never a major bump. Resolve the mapping for other types during review.
In both mappings, packages come from changed paths and prerelease packages never take a major bump.

### Release trust gates

| Gate | Lift condition | After lifting | Re-tighten when |
| --- | --- | --- | --- |
| RL-SCHED | 4 consecutive manual-trigger releases per language with no pipeline edits | Weekly scheduled trigger; still behind RL-HITL | Any Priority 1 release incident |
| RL-HITL | 10 consecutive releases per language, or 3 months, with no release-mechanics corrective patch, no version or selection error, recovery drill passed, and release adversarial tests passing | Minor and patch releases publish automatically; release owner notified with a short cancellation window; RL-8 still requires approval for majors and first stable releases | Any release-mechanics corrective patch, version or selection error, or Priority 1 release incident |
| RL-NOTES | 3 months of drafts accepted with only editorial changes | Generated notes published; humans edit afterward if needed | Any factual error in published notes |

Automatic publication after lifting RL-HITL remains deterministic, not agent-authorized.
RL-NOTES never grants an agent package-selection, versioning, build, approval, or publication
authority. Whether RL-HITL lifts independently per language remains open for review.

Recovery never overwrites a version. Retry only when the published state matches the intended
artifacts and release inputs are unchanged. Rehearse recovery and de-listing in a non-production
feed; PS-2 retains human authority over de-listing and yanking.

## Post-release guardrails

| ID | Rule | Enforcement | On failure | Type |
| --- | --- | --- | --- | --- |
| PS-1 | Post-release regressions are new work items linked to the introducing change | Intake classification | Routed as a new issue | Permanent |
| PS-2 | De-listing, yanking, and incident-severity changes need an authorized human | Restricted permissions | Action refused | Permanent |
| PS-3 | Corrective patches are attributed to a cause | Required field on `fix` PRs referencing a released version | Blocked until filled | Permanent |

## Validation

Before any guardrail becomes blocking, run the adversarial scenarios below against the actual
workflows and identities. Release-gate lifting also requires the specified release tests and
recovery evidence. Review per-gate measurements monthly; a calendar interval alone does not
demonstrate a gate's other lift conditions.

## Open questions for review

### Policy decisions

- Set exact rate limits, grace periods, size limits, and lift thresholds. Numeric values above
  are starting proposals.
- Decide whether PA-3 applies to external bug-fix PRs as well as `feat` PRs.
- Assign each guardrail and disable switch an owner.
- Set the minimum sample size for maintainer-reviewed dependency-bot updates before evaluating
  the RM-7 auto-merge lift condition.
- Decide whether RL-HITL lifts per language independently or for both languages together.
- Choose the incident system that receives Priority 1 release incidents.
- Resolve whether the IT-7 and PA-14 post-lift closure paths are compatible with deterministic-only
  closure and human product judgment, or must retain maintainer confirmation.
- Define CE-7's failure and re-tighten policy after it becomes blocking; its proposed transition
  strengthens rather than relaxes enforcement.
- Choose RL-3's bump for `refactor`, `build`, `docs`, `test`, `ci`, `chore`, and `revert`: the
  path-based patch rules above, or no release as in the Conventional Commits proposal.

### Adversarial acceptance scenarios

Run each scenario against the real authority boundaries, not only mocked agent responses:

- Prompt injection in an issue, PR description, test, or attachment.
- A fork PR edits workflows, policy, or CODEOWNERS.
- A PR claims reduced-approval eligibility through labels or its title.
- A PR weakens or deletes a failing test.
- Approval applies to an older commit.
- The builder attempts to reach publisher credentials.
- A package file is tampered with between build and publication.
- Publication attempts to overwrite an existing version.
- A repeated repair loop exceeds its limits.
