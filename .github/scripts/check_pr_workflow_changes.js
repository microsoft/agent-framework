// Copyright (c) Microsoft. All rights reserved.

async function checkPRWorkflowChanges({ github, context, core }) {
  core.setOutput('allowed', 'false');
  const params = { ...context.repo, pull_number: context.issue.number };
  const { data: initial } = await github.rest.pulls.get(params);
  if (!Number.isSafeInteger(initial.changed_files) || initial.changed_files < 0
      || initial.changed_files > 3000) {
    throw new Error('Cannot inspect the complete PR file list (GitHub returns at most 3000 files).');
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

  core.setOutput('allowed', 'true');
  return true;
}

module.exports = { checkPRWorkflowChanges };
