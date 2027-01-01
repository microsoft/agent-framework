// Copyright (c) Microsoft. All rights reserved.

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { it } = require('node:test');

const issueWorkflow = readFileSync(path.join(__dirname, '../workflows/label-issues.yml'), 'utf8');
const prWorkflow = readFileSync(path.join(__dirname, '../workflows/label-pr.yml'), 'utf8');
const prTriggerWorkflow = readFileSync(path.join(__dirname, '../workflows/label-pr-trigger.yml'), 'utf8');
const prTitleLabelWorkflow = readFileSync(path.join(__dirname, '../workflows/label-pr-title.yml'), 'utf8');
const titleWorkflow = readFileSync(path.join(__dirname, '../workflows/pr-title.yml'), 'utf8');
const apiWorkflow = readFileSync(path.join(__dirname, '../workflows/python-api-compatibility.yml'), 'utf8');
const mutationJob = issueWorkflow.slice(issueWorkflow.indexOf('\n  apply_labels:'));
const issueLabels = require('../scripts/issue_labels.js');

function issueStepScript(name) {
  const step = issueWorkflow.split('\n      - ').find((text) => text.startsWith(`name: ${name}\n`));
  assert.ok(step, `Missing step: ${name}`);
  return step.match(/^          script: \|\n((?:^            .*\n|^\n)+)/m)[1].replace(/^            /gm, '');
}

it('uses only job-scoped repository tokens for issue and PR writes', () => {
  for (const workflow of [issueWorkflow, prWorkflow, prTriggerWorkflow, titleWorkflow]) {
    assert.match(workflow, /^permissions: \{\}$/m);
    assert.doesNotMatch(workflow, /github-app-token|GH_ACTIONS_PR_WRITE|GH_APP_|id-token:|actions: write/);
    assert.doesNotMatch(workflow, /continue-on-error:/);
    assert.doesNotMatch(workflow, /pull_request_target|pull_request\.head|head\.sha/);
  }
  assert.doesNotMatch(issueWorkflow, /check_team_membership|check_author_permission|DEVELOPER_TEAM/);
  assert.doesNotMatch(mutationJob, /pull-requests: write/);
  assert.doesNotMatch(prWorkflow, /issues: write/);
  assert.doesNotMatch(titleWorkflow, /: write|pull_request_target/);
  assert.doesNotMatch(issueWorkflow, /title_prefix|set_missing_issue_type|issues\.update/);
});

it('keeps the pull_request trigger read-only and free of outputs', () => {
  assert.match(prTriggerWorkflow, /^name: Label pull request trigger$/m);
  assert.match(prTriggerWorkflow, /^  pull_request:\n    types: \[opened, synchronize, reopened, edited, labeled\]$/m);
  assert.doesNotMatch(prTriggerWorkflow, /permissions:\n\s+\w|: write|uses:|upload-artifact|outputs:|cache/);
});

it('writes PR labels only from a default-branch workflow_run', () => {
  assert.match(prWorkflow, /^  workflow_run:\n    workflows: \["Label pull request trigger"\]\n    types: \[completed\]$/m);
  assert.doesNotMatch(prWorkflow, /^  pull_request:|download-artifact|actions: read|github\.event\.workflow_run\.pull_requests/m);
  assert.match(prWorkflow,
    /if: github\.event\.workflow_run\.event == 'pull_request' && github\.event\.workflow_run\.conclusion == 'success'/);
  assert.equal(
    (prWorkflow.match(/ref: \$\{\{ github\.event\.repository\.default_branch \}\}/g) ?? []).length,
    2,
  );
  assert.match(prWorkflow, /await inspectWorkflowRunPullRequests\(\{ github, context, core \}\)/);
  assert.match(prWorkflow, /pr-number: \$\{\{ matrix\.pr_number \}\}/);
  assert.doesNotMatch(prWorkflow, /syncPullRequestLabels/);
  for (const workflow of [mutationJob, prWorkflow, titleWorkflow]) {
    assert.doesNotMatch(workflow, /createWorkflowDispatch|actions: write/);
  }
});

it('labels PR titles with trusted metadata-only code when workflow files change', () => {
  assert.match(prTitleLabelWorkflow, /^  pull_request_target:\n/m);
  assert.match(prTitleLabelWorkflow, /^    types: \[opened, synchronize, reopened, edited, labeled, unlabeled\]$/m);
  assert.match(prTitleLabelWorkflow, /^permissions: \{\}$/m);
  assert.match(prTitleLabelWorkflow, /contents: read/);
  assert.match(prTitleLabelWorkflow, /pull-requests: write/);
  assert.match(prTitleLabelWorkflow, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
  assert.match(prTitleLabelWorkflow, /persist-credentials: false/);
  assert.match(prTitleLabelWorkflow,
    /await syncPullRequestLabels\(\{ github, context, core, pullNumber: context\.payload\.pull_request\.number \}\)/);
  assert.doesNotMatch(prTitleLabelWorkflow, /actions\/labeler|workflow_run|download-artifact|pull_request\.head/);
});

it('gates PR write jobs on a separate read-only file check', () => {
  const checkJob = prWorkflow
    .slice(prWorkflow.indexOf('\n  check_workflow_changes:') + 1)
    .split(/\n  [a-z_]+:/)[0];
  assert.match(checkJob, /contents: read/);
  assert.match(checkJob, /pull-requests: read/);
  assert.doesNotMatch(checkJob, /: write/);
  assert.match(checkJob, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
  assert.match(checkJob, /persist-credentials: false/);
  assert.match(checkJob, /pull_requests: \$\{\{ steps\.check\.outputs\.pull_requests \}\}/);
  assert.match(checkJob, /await inspectWorkflowRunPullRequests\(\{ github, context, core \}\)/);
  assert.match(checkJob, /core\.setOutput\('pull_requests', JSON\.stringify\(pullRequests\)\)/);
  const writeJob = prWorkflow.slice(prWorkflow.indexOf('\n  add_label:'));
  assert.match(writeJob, /needs: check_workflow_changes/);
  assert.match(writeJob,
    /if: needs\.check_workflow_changes\.outputs\.pull_requests != '' && needs\.check_workflow_changes\.outputs\.pull_requests != '\[\]'/);
  assert.match(writeJob, /fail-fast: false/);
  assert.match(writeJob, /include: \$\{\{ fromJSON\(needs\.check_workflow_changes\.outputs\.pull_requests\) \}\}/);
  assert.match(writeJob, /EXPECTED_HEAD_SHA: \$\{\{ matrix\.head_sha \}\}/);
  assert.match(writeJob, /EXPECTED_BASE_SHA: \$\{\{ matrix\.base_sha \}\}/);
  assert.match(writeJob, /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/);
  assert.match(writeJob, /await assertPRRevisionMatches\(\{/);
  assert.ok(writeJob.indexOf('Verify PR revision is unchanged') < writeJob.indexOf('uses: actions/labeler@'));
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

it('keeps the PR title check job name ignored by the merge gatekeeper', () => {
  const gatekeeper = readFileSync(path.join(__dirname, '../workflows/merge-gatekeeper.yml'), 'utf8');
  const jobName = titleWorkflow.match(/^    name: (.+)$/m)[1];
  const ignored = gatekeeper.match(/IGNORED_NAMES: "([^"]+)"/)[1].split(',');
  assert.ok(ignored.includes(jobName), `${jobName} must be in IGNORED_NAMES`);
  assert.match(titleWorkflow, /^  merge_group:$/m);
  assert.doesNotMatch(titleWorkflow, /^\s+paths:/m);
});

it('runs automation tests when the Dependabot configuration changes', () => {
  const workflow = readFileSync(path.join(__dirname, '../workflows/github-automation-tests.yml'), 'utf8');
  for (const event of ['pull_request', 'push']) {
    const trigger = workflow.match(new RegExp(`^  ${event}:\\n((?:    .*\\n|      .*\\n)+)`, 'm'));
    assert.ok(trigger, `Missing ${event} trigger`);
    assert.match(trigger[1], /^      - "\.github\/dependabot\.yml"$/m);
  }
});

it('runs automation tests when the title-label workflow changes', () => {
  const workflow = readFileSync(path.join(__dirname, '../workflows/github-automation-tests.yml'), 'utf8');
  for (const event of ['pull_request', 'push']) {
    const trigger = workflow.match(new RegExp(`^  ${event}:\\n((?:    .*\\n|      .*\\n)+)`, 'm'));
    assert.ok(trigger, `Missing ${event} trigger`);
    assert.match(trigger[1], /^      - "\.github\/workflows\/label-pr-title\.yml"$/m);
  }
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
    ['feat(python:core)!: drop old API', [], 'true'],
    ['refactor!: rename everything', [], 'true'],
    ['feat(python:core): add API!', [], 'false'],
    ['Python: [breaking] $(malicious)', [], 'true'],
    ['Normal change', [{ name: 'breaking change' }], 'true'],
    ['Normal [BREAKING] text', [], 'false'],
    ['Normal change', [], 'false'],
  ]) {
    let output;
    await new AsyncFunction('context', 'core', script)(
      { payload: { pull_request: { title, labels } } },
      { setOutput: (name, value) => { assert.equal(name, 'acknowledged'); output = value; } },
    );
    assert.equal(output, expected);
  }
});
