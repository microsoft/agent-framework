// Copyright (c) Microsoft. All rights reserved.

async function checkPRWorkflowChanges({ github, context, core }) {
  core.setOutput('allowed', 'false');
  core.setOutput('head_sha', '');
  core.setOutput('base_sha', '');
  const params = { ...context.repo, pull_number: context.issue.number };
  const { data: initial } = await github.rest.pulls.get(params);
  if (!Number.isSafeInteger(initial.changed_files) || initial.changed_files < 0
      || initial.changed_files > 3000
      || typeof initial.head?.sha !== 'string' || initial.head.sha.length === 0
      || typeof initial.base?.sha !== 'string' || initial.base.sha.length === 0) {
    throw new Error('Cannot inspect the complete PR revision and file list (GitHub returns at most 3000 files).');
  }

  const files = await github.paginate(github.rest.pulls.listFiles, {
    ...params, per_page: 100,
  });
  const { data: current } = await github.rest.pulls.get(params);
  if (files.length !== initial.changed_files
      || current.changed_files !== initial.changed_files
      || current.head.sha !== initial.head.sha
      || current.base.sha !== initial.base.sha) {
    throw new Error('The PR changed during inspection or GitHub returned an incomplete file list. Rerun the workflow.');
  }

  const changesWorkflows = files.some(({ filename, previous_filename }) =>
    filename.startsWith('.github/workflows/')
      || previous_filename?.startsWith('.github/workflows/'));
  if (changesWorkflows) {
    core.notice('Skipping privileged PR automation because this PR changes .github/workflows/.');
    return false;
  }

  core.setOutput('head_sha', initial.head.sha);
  core.setOutput('base_sha', initial.base.sha);
  core.setOutput('allowed', 'true');
  return true;
}

async function assertPRRevisionMatches({ github, context, expectedHeadSha, expectedBaseSha }) {
  if (typeof expectedHeadSha !== 'string' || expectedHeadSha.length === 0
      || typeof expectedBaseSha !== 'string' || expectedBaseSha.length === 0) {
    throw new Error('Missing inspected PR head or base SHA; refusing to mutate the PR.');
  }

  const { data: current } = await github.rest.pulls.get({
    ...context.repo, pull_number: context.issue.number,
  });
  if (current.head?.sha !== expectedHeadSha || current.base?.sha !== expectedBaseSha) {
    throw new Error('PR head or base changed after workflow inspection; refusing to mutate the PR.');
  }
}

module.exports = { assertPRRevisionMatches, checkPRWorkflowChanges };
