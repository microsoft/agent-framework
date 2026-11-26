// Copyright (c) Microsoft. All rights reserved.

const checkAuthorPermission = require('./check_author_permission.js');
const { stopReason } = require('./issue-routing-publish.js');
const { automaticSkipReason } = require('./issue-routing-history.js');

// `github` reads issues and the author's repository permission. `actionsGithub`
// reads this repository's earlier workflow runs. Both can use the workflow token.
// `automatic` marks a dispatched run started by automation (label-issues) that must
// pass the same checks as an issue event.
async function prepareIssueRouting({ github, actionsGithub, context, core, issueNumber = '', automatic = false }) {
  // Keep the agent disabled unless every required check below passes.
  core.setOutput('should_route', 'false');

  // Dispatched runs take an explicit issue number; other automatic runs come from
  // issue events or a reporter's reply comment. Dispatched runs marked automatic
  // keep every automatic check.
  const dispatched = context.eventName === 'workflow_dispatch';
  const manual = dispatched && !automatic;
  const reply = context.eventName === 'issue_comment';
  if (!dispatched && !reply && context.eventName !== 'issues') {
    throw new Error('Issue routing requires an issue event, a reply comment, or manual dispatch.');
  }

  // Validate the number before making API calls or passing it to later jobs.
  const input = String(dispatched ? issueNumber : context.payload.issue?.number ?? '');
  if (!/^[1-9][0-9]*$/.test(input) || !Number.isSafeInteger(Number(input))) {
    throw new Error('Issue number must be a positive, safe integer.');
  }

  // Fetch current details rather than relying on a possibly outdated event payload.
  // GitHub's issues API also returns pull requests, which must not enter routing.
  const { data: issue } = await github.rest.issues.get({
    ...context.repo,
    issue_number: Number(input),
  });
  if (issue.pull_request || issue.number !== Number(input)) {
    throw new Error('The selected number must identify an issue, not a pull request.');
  }

  // Export validated metadata. Only automatic runs are limited to Bugs and Features.
  core.setOutput('issue_number', input);
  const issueType = issue.type?.name ?? '';
  core.setOutput('issue_type', issueType);
  if (!manual && !['Bug', 'Feature'].includes(issueType)) {
    core.info('Skipping automatic routing: the issue is not a Bug or Feature.');
    return;
  }

  // Respect maintainer stop labels even for manual runs. An allow label can release
  // a review hold, but cannot override a spam or suspected-spam label.
  const reason = stopReason(issue);
  if (reason) {
    core.info(`Skipping routing: ${reason}`);
    return;
  }

  // Skip maintainer authors (write access or higher) on automatic runs, checking the
  // fetched author rather than the event actor. Manual runs bypass this check; lookup
  // errors stop the run.
  if (!manual) {
    if (!issue.user?.login) {
      throw new Error('The current issue author is required for automatic routing.');
    }
    const { hasWriteAccess } = await checkAuthorPermission({
      github,
      context,
      core,
      issueNumber: input,
      username: issue.user.login,
    });
    if (hasWriteAccess) {
      core.info('Skipping automatic routing: the issue author has write access to the repository.');
      return;
    }

    // Reply re-runs need a reply from the original reporter while details were
    // requested. Recheck the fetched issue rather than trusting the event payload.
    if (reply) {
      const labels = (issue.labels ?? []).map(label => typeof label === 'string' ? label : label?.name);
      if (context.payload.comment?.user?.login !== issue.user.login || !labels.includes('requested-info')) {
        core.info('Skipping automatic routing: the comment is not a reporter reply to a request for details.');
        return;
      }
    }

    // Avoid routing the same issue twice.
    if (!actionsGithub) {
      throw new Error('A workflow-run reader is required for automatic routing.');
    }
    const skip = await automaticSkipReason({ github: actionsGithub, context, issue });
    if (skip) {
      core.info(`Skipping automatic routing: ${skip}`);
      return;
    }
  }

  // Let the agent run only after input, label, and applicable author checks succeed.
  core.setOutput('should_route', 'true');
}

module.exports = prepareIssueRouting;
