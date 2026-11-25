# Copyright (c) Microsoft. All rights reserved.

"""Warn and close stale external-authored pull requests.

After a repository or organization member's latest conversation comment, warn
and apply 'requested-info' after the warning threshold, then close after the
closing threshold without activity. Member-authored and 'dont-close'-labeled
pull requests are exempt. Membership uses GitHub's exact MEMBER association.

STALE_PR_MODE selects how changes are made:
- "run" (default): decide and apply changes in one pass.
- "plan": decide changes with a read-only token and write them as JSON to the
  "actions" step output. Nothing is changed.
- "apply": read planned changes from STALE_PR_ACTIONS and apply each one only if
  the pull request is still open and has not changed since it was planned.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone

from github import Auth, Github, GithubException
from github.IssueComment import IssueComment
from github.PullRequest import PullRequest


MEMBER_ASSOCIATION = "MEMBER"
REQUESTED_INFO_LABEL = "requested-info"
DONT_CLOSE_LABEL = "dont-close"
WARNING_MARKER = "<!-- stale-pr-warning -->"
# Only warnings posted by the workflow itself count; anyone can paste the marker.
# "[bot]" logins can't be taken by user accounts. The previous automation App is kept so its
# outstanding warnings still count; remove it once no open pull request relies on them.
WARNING_AUTHORS = frozenset({"github-actions[bot]", "agent-framework-automation[bot]"})
WARNING_THRESHOLD_DAYS = 4
CLOSING_THRESHOLD_DAYS = 4
WARNING_COMMENT = (
    "@{author}, this pull request is waiting on your response. "
    "If there is no further activity within {closing_days} days, "
    "it will be closed automatically. (This is an automated message.)"
    f"\n\n{WARNING_MARKER}"
)
CLOSING_COMMENT = (
    "Closing this pull request because there was no further activity "
    "after the automated warning. (This is an automated message.)"
)


def get_latest_comment(pull_request: PullRequest) -> IssueComment | None:
    """Fetch only the newest page of regular PR conversation comments."""
    return next(iter(pull_request.get_issue_comments().reversed), None)


def get_latest_comment_with_retry(
    pull_request: PullRequest,
) -> tuple[bool, IssueComment | None]:
    """Fetch the latest comment, retrying transient GitHub API failures."""
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            return True, get_latest_comment(pull_request)
        except GithubException as exc:
            if attempt < max_retries:
                wait = 2 ** attempt  # 2s, 4s
                print(
                    f"  WARN: Latest-comment lookup attempt "
                    f"{attempt}/{max_retries} failed for "
                    f"PR #{pull_request.number}: {exc}. "
                    f"Retrying in {wait}s..."
                )
                time.sleep(wait)
            else:
                print(
                    f"  ERROR: Failed to fetch the latest comment for "
                    f"PR #{pull_request.number} after {max_retries} "
                    f"attempts: {exc}"
                )
                return False, None


def has_warning_marker(comment: IssueComment | None) -> bool:
    """Return whether a comment is the automated warning posted by the workflow."""
    return bool(
        comment
        and comment.user is not None
        and comment.user.login in WARNING_AUTHORS
        and WARNING_MARKER in (comment.body or "")
    )


def is_exempt(pull_request: PullRequest) -> bool:
    """Return whether a pull request is exempt from the lifecycle."""
    return (
        pull_request.author_association == MEMBER_ASSOCIATION
        or any(label.name == DONT_CLOSE_LABEL for label in pull_request.labels)
    )


def should_warn(
    pull_request: PullRequest,
    latest_comment: IssueComment | None,
    now: datetime,
    warning_threshold_days: int,
) -> bool:
    """Return whether an external pull request is ready for its warning."""
    if is_exempt(pull_request):
        return False
    if any(label.name == REQUESTED_INFO_LABEL for label in pull_request.labels):
        return False
    days_inactive = (
        now - pull_request.updated_at.astimezone(timezone.utc)
    ).days
    if days_inactive < warning_threshold_days:
        return False

    return bool(
        latest_comment
        and latest_comment.author_association == MEMBER_ASSOCIATION
    )


def should_close(
    pull_request: PullRequest,
    latest_comment: IssueComment | None,
    now: datetime,
    closing_threshold_days: int,
) -> bool:
    """Return whether a warned external pull request is ready to close."""
    if is_exempt(pull_request):
        return False
    if not any(
        label.name == REQUESTED_INFO_LABEL
        for label in pull_request.labels
    ):
        return False
    if not has_warning_marker(latest_comment):
        return False

    days_inactive = (
        now - pull_request.updated_at.astimezone(timezone.utc)
    ).days
    return days_inactive >= closing_threshold_days


def clear_requested_info(pull_request: PullRequest, dry_run: bool) -> bool:
    """Remove stale lifecycle state after newer conversation activity."""
    if dry_run:
        print(
            f"  [DRY RUN] Would remove '{REQUESTED_INFO_LABEL}' "
            f"from PR #{pull_request.number}"
        )
        return True

    try:
        pull_request.remove_from_labels(REQUESTED_INFO_LABEL)
    except Exception as exc:
        print(
            f"  ERROR: Failed to remove '{REQUESTED_INFO_LABEL}' "
            f"from PR #{pull_request.number}: {exc}"
        )
        return False

    print(
        f"  Removed '{REQUESTED_INFO_LABEL}' from PR #{pull_request.number} "
        "after newer conversation activity"
    )
    return True


def restore_requested_info(pull_request: PullRequest, dry_run: bool) -> bool:
    """Restore lifecycle state when the warning comment already exists."""
    if dry_run:
        print(
            f"  [DRY RUN] Would restore '{REQUESTED_INFO_LABEL}' "
            f"on PR #{pull_request.number}"
        )
        return True

    try:
        pull_request.add_to_labels(REQUESTED_INFO_LABEL)
    except Exception as exc:
        print(
            f"  ERROR: Failed to restore '{REQUESTED_INFO_LABEL}' "
            f"on PR #{pull_request.number}: {exc}"
        )
        return False

    print(
        f"  Restored '{REQUESTED_INFO_LABEL}' on PR #{pull_request.number} "
        "from the warning marker"
    )
    return True


def warn(
    pull_request: PullRequest,
    dry_run: bool,
    closing_threshold_days: int,
) -> bool:
    """Post the warning and add 'requested-info'. Returns True on success."""
    author = pull_request.user.login

    if dry_run:
        print(
            f"  [DRY RUN] Would warn PR #{pull_request.number} (@{author}) "
            f"and add '{REQUESTED_INFO_LABEL}'"
        )
        return True

    max_retries = 3
    commented = False
    labeled = False
    for attempt in range(1, max_retries + 1):
        try:
            if not commented:
                pull_request.create_issue_comment(
                    WARNING_COMMENT.format(
                        author=author,
                        closing_days=closing_threshold_days,
                    )
                )
                commented = True
            if not labeled:
                pull_request.add_to_labels(REQUESTED_INFO_LABEL)
                labeled = True
            print(f"  Warned PR #{pull_request.number} (@{author})")
            return True
        except Exception as exc:
            if attempt < max_retries:
                wait = 2 ** attempt  # 2s, 4s
                print(
                    f"  WARN: Warning attempt {attempt}/{max_retries} failed "
                    f"for PR #{pull_request.number}: {exc}. "
                    f"Retrying in {wait}s..."
                )
                time.sleep(wait)
            else:
                print(
                    f"  ERROR: Failed to warn PR #{pull_request.number} after "
                    f"{max_retries} attempts: {exc}"
                )
                return False


def close(pull_request: PullRequest, dry_run: bool) -> bool:
    """Post the closing message and close the PR. Returns True on success."""
    author = pull_request.user.login

    if dry_run:
        print(
            f"  [DRY RUN] Would comment on and close "
            f"PR #{pull_request.number} (@{author})"
        )
        return True

    max_retries = 3
    commented = False
    for attempt in range(1, max_retries + 1):
        try:
            if not commented:
                pull_request.create_issue_comment(CLOSING_COMMENT)
                commented = True
            pull_request.edit(state="closed")
            print(f"  Closed PR #{pull_request.number} (@{author})")
            return True
        except Exception as exc:
            if attempt < max_retries:
                wait = 2 ** attempt  # 2s, 4s
                print(
                    f"  WARN: Closing attempt {attempt}/{max_retries} failed "
                    f"for PR #{pull_request.number}: {exc}. "
                    f"Retrying in {wait}s..."
                )
                time.sleep(wait)
            else:
                print(
                    f"  ERROR: Failed to close PR #{pull_request.number} after "
                    f"{max_retries} attempts: {exc}"
                )
                return False


def get_runtime_thresholds() -> tuple[int, int]:
    """Return warning and closing thresholds, applying DAYS_THRESHOLD to both."""
    override = os.environ.get("DAYS_THRESHOLD")
    if override is None:
        return WARNING_THRESHOLD_DAYS, CLOSING_THRESHOLD_DAYS

    try:
        threshold = int(override)
    except ValueError:
        print(
            "ERROR: DAYS_THRESHOLD must be a non-negative integer, "
            f"got '{override}'"
        )
        sys.exit(1)

    if threshold < 0:
        print(
            "ERROR: DAYS_THRESHOLD must be a non-negative integer, "
            f"got '{override}'"
        )
        sys.exit(1)

    return threshold, threshold


ACTION_CLEAR = "clear-requested-info"
ACTION_RESTORE = "restore-requested-info"
ACTION_CLOSE = "close"
ACTION_WARN = "warn"
ACTIONS = (ACTION_CLEAR, ACTION_RESTORE, ACTION_CLOSE, ACTION_WARN)
MODES = ("run", "plan", "apply")


def decide_action(
    pull_request: PullRequest,
    latest_comment: IssueComment | None,
    now: datetime,
    warning_threshold_days: int,
    closing_threshold_days: int,
) -> str | None:
    """Return the lifecycle action a pull request needs, if any."""
    has_requested_info = any(
        label.name == REQUESTED_INFO_LABEL
        for label in pull_request.labels
    )
    has_marker = has_warning_marker(latest_comment)

    if has_requested_info and not has_marker:
        return ACTION_CLEAR
    if has_marker and not has_requested_info:
        return ACTION_RESTORE
    if should_close(pull_request, latest_comment, now, closing_threshold_days):
        return ACTION_CLOSE
    if should_warn(pull_request, latest_comment, now, warning_threshold_days):
        return ACTION_WARN
    return None


def perform_action(
    action: str,
    pull_request: PullRequest,
    dry_run: bool,
    closing_threshold_days: int,
) -> bool:
    """Apply one lifecycle action. Returns True on success."""
    if action == ACTION_CLEAR:
        return clear_requested_info(pull_request, dry_run)
    if action == ACTION_RESTORE:
        return restore_requested_info(pull_request, dry_run)
    if action == ACTION_CLOSE:
        return close(pull_request, dry_run)
    if action == ACTION_WARN:
        return warn(pull_request, dry_run, closing_threshold_days)
    raise ValueError(f"Unknown action: {action}")


def write_step_output(name: str, value: str) -> None:
    """Write a single-line step output when running in GitHub Actions."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def load_planned_actions() -> list[dict]:
    """Read and validate planned actions from STALE_PR_ACTIONS."""
    raw = os.environ.get("STALE_PR_ACTIONS", "").strip() or "[]"
    try:
        planned = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"ERROR: STALE_PR_ACTIONS is not valid JSON: {exc}")
        sys.exit(1)

    def is_valid(entry: object) -> bool:
        return (
            isinstance(entry, dict)
            and entry.get("action") in ACTIONS
            and isinstance(entry.get("number"), int)
            and not isinstance(entry.get("number"), bool)
            and isinstance(entry.get("updated_at"), str)
        )

    if not isinstance(planned, list) or not all(is_valid(entry) for entry in planned):
        print("ERROR: STALE_PR_ACTIONS must be a list of planned actions")
        sys.exit(1)
    return planned


def record_result(
    action: str,
    number: int,
    succeeded: bool,
    warned: list[int],
    closed: list[int],
    failed: list[int],
) -> None:
    if not succeeded:
        failed.append(number)
    elif action == ACTION_WARN:
        warned.append(number)
    elif action == ACTION_CLOSE:
        closed.append(number)


def apply_planned_actions(
    repo,
    dry_run: bool,
    closing_threshold_days: int,
) -> tuple[int, list[int], list[int], list[int]]:
    """Apply planned actions to pull requests that have not changed since planning."""
    warned: list[int] = []
    closed: list[int] = []
    failed: list[int] = []
    planned = load_planned_actions()
    for entry in planned:
        number = entry["number"]
        try:
            pull_request = repo.get_pull(number)
        except GithubException as exc:
            print(f"  ERROR: Failed to read PR #{number}: {exc}")
            failed.append(number)
            continue

        updated_at = pull_request.updated_at.astimezone(timezone.utc).isoformat()
        if pull_request.state != "open" or updated_at != entry["updated_at"]:
            print(f"  Skipping PR #{number}: it changed after the plan was made")
            continue

        record_result(
            entry["action"],
            number,
            perform_action(entry["action"], pull_request, dry_run, closing_threshold_days),
            warned,
            closed,
            failed,
        )
    return len(planned), warned, closed, failed


def main() -> None:
    mode = os.environ.get("STALE_PR_MODE", "run").lower()
    if mode not in MODES:
        print(f"ERROR: STALE_PR_MODE must be one of {', '.join(MODES)}, got '{mode}'")
        sys.exit(1)

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        print("ERROR: GITHUB_TOKEN environment variable is required")
        sys.exit(1)

    repository = os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        print("ERROR: GITHUB_REPOSITORY environment variable is required")
        sys.exit(1)

    warning_threshold_days, closing_threshold_days = get_runtime_thresholds()
    dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"

    if dry_run:
        print("Running in DRY RUN mode — no comments, labels, or closures will be applied.\n")

    g = Github(auth=Auth.Token(token))
    repo = g.get_repo(repository)

    if mode == "apply":
        planned_count, warned, closed, failed = apply_planned_actions(
            repo,
            dry_run,
            closing_threshold_days,
        )
        print_summary(f"Applied {planned_count} planned actions", warned, closed, failed)
        return

    now = datetime.now(timezone.utc)
    warned: list[int] = []
    closed: list[int] = []
    failed: list[int] = []
    planned: list[dict] = []
    scanned = 0

    print(
        "Scanning open pull requests "
        f"(warning: {warning_threshold_days} days, "
        f"closing: {closing_threshold_days} days)...\n"
    )

    pull_requests = list(repo.get_pulls(state="open"))

    for pull_request in pull_requests:
        scanned += 1

        if is_exempt(pull_request):
            continue

        lookup_succeeded, latest_comment = get_latest_comment_with_retry(
            pull_request
        )
        if not lookup_succeeded:
            failed.append(pull_request.number)
            continue

        action = decide_action(
            pull_request,
            latest_comment,
            now,
            warning_threshold_days,
            closing_threshold_days,
        )
        if action is None:
            continue

        if mode == "plan":
            print(f"  Planned '{action}' for PR #{pull_request.number}")
            planned.append({
                "number": pull_request.number,
                "action": action,
                "updated_at": pull_request.updated_at.astimezone(timezone.utc).isoformat(),
            })
            continue

        record_result(
            action,
            pull_request.number,
            perform_action(action, pull_request, dry_run, closing_threshold_days),
            warned,
            closed,
            failed,
        )

    if mode == "plan":
        write_step_output("actions", json.dumps(planned, separators=(",", ":")))
        print_summary(
            f"Scanned {scanned} PRs, planned {len(planned)} actions",
            warned,
            closed,
            failed,
        )
        return

    print_summary(f"Scanned {scanned} PRs", warned, closed, failed)


def print_summary(
    prefix: str,
    warned: list[int],
    closed: list[int],
    failed: list[int],
) -> None:
    """Print results and exit with an error when any pull request failed."""
    print(
        f"\nDone. {prefix}, warned {len(warned)}, "
        f"closed {len(closed)}, failed {len(failed)}."
    )
    if warned:
        print(f"Warned: {', '.join(f'#{n}' for n in warned)}")
    if closed:
        print(f"Closed: {', '.join(f'#{n}' for n in closed)}")
    if failed:
        print(f"Failed: {', '.join(f'#{n}' for n in failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
