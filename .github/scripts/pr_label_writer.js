// Copyright (c) Microsoft. All rights reserved.

// Helpers for label-pr.yml, which runs from workflow_run on the default branch. It must never
// trust data produced by the triggering run, so it resolves the PR through the GitHub API.

const { syncBreakingChangeLabelFromTitle, syncTitleFromLabels } = require('./title_prefix.js');
const { checkPRWorkflowChanges } = require('./check_pr_workflow_changes.js');

/** Build a context for one PR. Context.repo is a getter that object spread does not copy. */
function createPullRequestContext(context, pullRequest) {
  const repo = context.repo;
  return {
    eventName: 'pull_request',
    repo,
    issue: { ...repo, number: pullRequest.number },
    payload: { pull_request: pullRequest },
  };
}

/** Find all open PRs whose head matches the triggering workflow run. */
async function resolveWorkflowRunPullRequests({ github, context, core }) {
  const run = context.payload.workflow_run;
  const headOwner = run?.head_repository?.owner?.login;
  const headRepo = run?.head_repository?.full_name;
  if (run?.event !== 'pull_request' || !run.head_sha || !run.head_branch || !headOwner || !headRepo) {
    throw new Error('This script must be run from a workflow_run event for a pull_request run.');
  }

  const candidates = await github.paginate(github.rest.pulls.list, {
    ...context.repo, state: 'open', head: `${headOwner}:${run.head_branch}`, per_page: 100,
  });
  const matches = candidates.filter((pullRequest) =>
    pullRequest.head?.sha === run.head_sha
      && pullRequest.head?.repo?.full_name?.toLowerCase() === headRepo.toLowerCase());
  if (matches.length === 0) {
    // A newer push starts another trigger run, so a stale run can be skipped.
    core.notice(`Found ${matches.length} open PRs for head ${run.head_sha}; skipping.`);
  }
  return matches;
}

/** Inspect each matching PR independently before granting a writer job its revision. */
async function inspectWorkflowRunPullRequests({ github, context, core }) {
  const pullRequests = await resolveWorkflowRunPullRequests({ github, context, core });
  const revisions = [];
  for (const pullRequest of pullRequests) {
    const outputs = {};
    const allowed = await checkPRWorkflowChanges({
      github,
      context: createPullRequestContext(context, pullRequest),
      core: { ...core, setOutput: (name, value) => { outputs[name] = value; } },
    });
    if (allowed && outputs.head_sha !== pullRequest.head.sha) {
      // A push after resolution starts its own trigger run, so leave that revision to it.
      core.notice(`PR #${pullRequest.number} head changed during inspection; skipping.`);
    } else if (allowed) {
      revisions.push({
        pr_number: pullRequest.number,
        head_sha: outputs.head_sha,
        base_sha: outputs.base_sha,
      });
    }
  }
  return revisions;
}

/** Add the breaking change label from the title, then sync title prefixes from labels. */
async function syncPullRequestTitle({ github, context, core, pullNumber }) {
  const { data: pullRequest } = await github.rest.pulls.get({ ...context.repo, pull_number: pullNumber });
  const prContext = createPullRequestContext(context, pullRequest);
  await syncBreakingChangeLabelFromTitle({ github, context: prContext, core });
  await syncTitleFromLabels({ github, context: prContext, core });
}

module.exports = {
  createPullRequestContext, resolveWorkflowRunPullRequests, inspectWorkflowRunPullRequests, syncPullRequestTitle,
};
