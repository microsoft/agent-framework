// Copyright (c) Microsoft. All rights reserved.

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { it } = require('node:test');

const issueWorkflow = readFileSync(path.join(__dirname, '../workflows/label-issues.yml'), 'utf8');
const prWorkflow = readFileSync(path.join(__dirname, '../workflows/label-pr.yml'), 'utf8');
const titleWorkflow = readFileSync(path.join(__dirname, '../workflows/label-title-prefix.yml'), 'utf8');
const apiWorkflow = readFileSync(path.join(__dirname, '../workflows/python-api-compatibility.yml'), 'utf8');
const mutationJob = issueWorkflow.slice(issueWorkflow.indexOf('\n  apply_labels:'));
const issueLabels = require('../scripts/issue_labels.js');

function issueStepScript(name) {
  const step = issueWorkflow.split('\n      - ').find((text) => text.startsWith(`name: ${name}\n`));
  assert.ok(step, `Missing step: ${name}`);
  return step.match(/^          script: \|\n((?:^            .*\n|^\n)+)/m)[1].replace(/^            /gm, '');
}

it('uses only job-scoped repository tokens for issue and PR writes', () => {
  for (const workflow of [issueWorkflow, prWorkflow, titleWorkflow]) {
    assert.match(workflow, /^permissions: \{\}$/m);
    assert.doesNotMatch(workflow, /github-app-token|GH_ACTIONS_PR_WRITE|GH_APP_|id-token:|actions: write/);
    assert.doesNotMatch(workflow, /continue-on-error:/);
    assert.doesNotMatch(workflow, /pull_request\.head|head\.sha/);
  }
  assert.doesNotMatch(issueWorkflow, /check_team_membership|check_author_permission|DEVELOPER_TEAM/);
  assert.doesNotMatch(mutationJob, /pull-requests: write/);
  assert.doesNotMatch(prWorkflow, /issues: write/);
  assert.equal(
    (prWorkflow.match(/ref: \$\{\{ github\.event\.repository\.default_branch \}\}/g) ?? []).length,
    2,
  );
  assert.doesNotMatch(prWorkflow, /ref: \$\{\{ github\.event\.pull_request\.base\.sha \}\}/);
});

it('calls title updates directly without granting workflow-dispatch authority', () => {
  for (const workflow of [mutationJob, prWorkflow]) {
    assert.match(workflow, /await syncTitleFromLabels\(\{ github, context, core \}\)/);
    assert.doesNotMatch(workflow, /createWorkflowDispatch|actions: write/);
  }
  const issueTitleJob = titleWorkflow.slice(
    titleWorkflow.indexOf('\n  issue_title_prefix:'),
    titleWorkflow.indexOf('\n  pr_title_prefix:'),
  );
  const prTitleJob = titleWorkflow.slice(titleWorkflow.indexOf('\n  pr_title_prefix:'));
  for (const job of [issueTitleJob, prTitleJob]) {
    assert.match(job, /await syncTitleFromLabels\(\{ github, context, core \}\)/);
  }
  assert.match(issueTitleJob, /if: github\.event_name == 'issues'/);
  assert.doesNotMatch(issueTitleJob, /pull-requests: write/);
  assert.match(prTitleJob, /if: github\.event_name == 'pull_request_target'/);
  assert.doesNotMatch(prTitleJob, /issues: write/);
});

it('gates PR write jobs on a separate read-only file check', () => {
  for (const [workflow, writeJob] of [
    [prWorkflow, 'add_label'],
    [titleWorkflow, 'pr_title_prefix'],
  ]) {
    const checkJob = workflow
      .slice(workflow.indexOf('\n  check_workflow_changes:') + 1)
      .split(/\n  [a-z_]+:/)[0];
    assert.match(checkJob, /contents: read/);
    assert.match(checkJob, /pull-requests: read/);
    assert.doesNotMatch(checkJob, /: write/);
    assert.match(checkJob, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
    assert.match(checkJob, /persist-credentials: false/);
    assert.match(checkJob, /allowed: \$\{\{ steps\.check\.outputs\.allowed \}\}/);
    assert.match(checkJob, /head_sha: \$\{\{ steps\.check\.outputs\.head_sha \}\}/);
    assert.match(checkJob, /base_sha: \$\{\{ steps\.check\.outputs\.base_sha \}\}/);
    assert.match(checkJob, /await checkPRWorkflowChanges\(\{ github, context, core \}\)/);
    const mutationJob = workflow.slice(workflow.indexOf(`\n  ${writeJob}:`));
    assert.match(mutationJob, /needs: check_workflow_changes/);
    assert.match(mutationJob, /if: .*needs\.check_workflow_changes\.outputs\.allowed == 'true'/);
    assert.match(mutationJob, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
    assert.match(mutationJob, /await assertPRRevisionMatches\(\{/);
    const firstMutation = writeJob === 'add_label'
      ? mutationJob.indexOf('uses: actions/labeler@')
      : mutationJob.indexOf('name: "PR: update title"');
    assert.ok(mutationJob.indexOf('Verify PR revision is unchanged') < firstMutation);
  }
  const issueJob = titleWorkflow.slice(
    titleWorkflow.indexOf('\n  issue_title_prefix:'),
    titleWorkflow.indexOf('\n  pr_title_prefix:'),
  );
  assert.doesNotMatch(issueJob, /needs:/);
});

for (const action of ['opened', 'reopened']) {
  for (const association of ['MEMBER', 'CONTRIBUTOR']) {
    it(`adds triage for ${action} issues from ${association} authors`, async () => {
      const labelCalls = [];
      const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
      const context = {
        repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 },
        payload: { action, issue: { body: 'Python $(malicious)', title: 'Original',
          author_association: association } },
      };
      let planned;
      await new AsyncFunction('context', 'core', 'require', issueStepScript('Plan labels'))(
        context, { setOutput: (_name, value) => { planned = value; } }, () => issueLabels,
      );
      await new AsyncFunction('github', 'context', 'process', 'require', issueStepScript('Add labels'))(
        { rest: { issues: { addLabels: async (params) => { labelCalls.push(params.labels); } } } },
        context, { env: { LABELS: planned } }, () => issueLabels,
      );
      assert.deepEqual(labelCalls, [['triage'], ['python']]);
    });
  }
}

it('keeps triage when adding an optional label fails', async () => {
  const applied = [];
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  await assert.rejects(new AsyncFunction('github', 'context', 'process', 'require', issueStepScript('Add labels'))(
    { rest: { issues: { addLabels: async ({ labels }) => {
      if (labels.includes('enhancement')) throw new Error('Label unavailable');
      applied.push(...labels);
    } } } },
    { repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 },
      payload: { issue: { body: '### Type of Issue\n\nFeature Request', title: 'Original' } } },
    { env: { LABELS: '["triage","enhancement"]' } }, () => issueLabels,
  ), /Label unavailable/);
  assert.deepEqual(applied, ['triage']);
});

it('checks breaking-change titles without waiting for a label event', async () => {
  assert.match(apiWorkflow, /types: \[opened, synchronize, reopened, edited, labeled, unlabeled\]/);
  const step = apiWorkflow.slice(
    apiWorkflow.indexOf('- name: Determine breaking-change acknowledgement'),
    apiWorkflow.indexOf('- name: Set up uv'),
  );
  const script = step.match(/script: \|\n((?:            .*\n)+)/)[1].replace(/^            /gm, '');
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  for (const [title, labels, expected] of [
    ['[BREAKING] change', [], 'true'],
    ['Python: [breaking] $(malicious)', [], 'true'],
    ['Normal change', [{ name: 'breaking change' }], 'true'],
    ['Normal [BREAKING] text', [], 'false'],
    ['Normal change', [], 'false'],
  ]) {
    let output;
    await new AsyncFunction('context', 'core', 'require', script)(
      { payload: { pull_request: { title, labels } } },
      { setOutput: (name, value) => { assert.equal(name, 'acknowledged'); output = value; } },
      () => require('../scripts/title_prefix.js'),
    );
    assert.equal(output, expected);
  }
});
