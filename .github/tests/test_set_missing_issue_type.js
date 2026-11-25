// Copyright (c) Microsoft. All rights reserved.

const { it } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const setMissingIssueType = require('../scripts/set_missing_issue_type.js');

function createMocks(issue) {
  const updates = [];
  const context = {
    repo: { owner: 'microsoft', repo: 'agent-framework' },
    issue: { number: 123 },
    // An opened event can be stale by the time the workflow runs.
    payload: { issue: { title: 'Python: [Bug]: original title', type: null } },
  };
  const github = { rest: { issues: {
    get: async (params) => {
      assert.deepEqual(params, { ...context.repo, issue_number: 123 });
      return { data: issue };
    },
    update: async (params) => { updates.push(params); },
  } } };
  return { github, context, core: { info() {} }, updates };
}

for (const [title, type] of [
  ['Python: [Bug]: broken', 'Bug'],
  ['.NET: [Bug]: broken', 'Bug'],
  ['[Bug]: broken', 'Bug'],
  ['[Feature]: new capability', 'Feature'],
  ['Python: [Feature]: new capability', 'Feature'],
  ['.NET: [Feature]: new capability', 'Feature'],
  [' python: [bug]: broken', 'Bug'],
]) {
  it(`sets ${type} for ${title}`, async () => {
    const mocks = createMocks({ title, type: null });
    await setMissingIssueType(mocks);
    assert.deepEqual(mocks.updates, [{ ...mocks.context.repo, issue_number: 123, type }]);
  });
}

for (const type of [{ name: 'Bug' }, { name: 'Feature' }, { name: 'Task' }]) {
  it(`preserves an existing ${type.name} despite a stale blank event`, async () => {
    const mocks = createMocks({ title: 'Python: [Bug]: broken', type });
    await setMissingIssueType(mocks);
    assert.deepEqual(mocks.updates, []);
  });
}

for (const title of ['Python: [Question]: help', 'Discuss [Bug]: title format', 'Bug report', '', null]) {
  it(`leaves an unrecognized current title unchanged: ${title}`, async () => {
    const mocks = createMocks({ title, type: null });
    await setMissingIssueType(mocks);
    assert.deepEqual(mocks.updates, []);
  });
}

it('propagates API failures so the workflow reports the failure', async () => {
  const mocks = createMocks({ title: '[Bug]: broken', type: null });
  mocks.github.rest.issues.update = async () => { throw new Error('API unavailable'); };
  await assert.rejects(setMissingIssueType(mocks), /API unavailable/);
});

it('returns the type it set, or null when nothing changed', async () => {
  assert.equal(await setMissingIssueType(createMocks({ title: '[Bug]: broken', type: null })), 'Bug');
  assert.equal(await setMissingIssueType(createMocks({ title: '[Bug]: broken', type: { name: 'Task' } })), null);
  assert.equal(await setMissingIssueType(createMocks({ title: 'Bug report', type: null })), null);
});

function workflowStep(name) {
  const workflow = readFileSync(path.join(__dirname, '../workflows/label-issues.yml'), 'utf8');
  const step = workflow.split('\n      - ').find((text) => text.startsWith(`name: ${name}\n`));
  assert.ok(step, `Missing step: ${name}`);
  return step;
}

function stepScript(name) {
  return workflowStep(name).match(/^          script: \|\n((?:^            .*\n|^\n)+)/m)[1]
    .replace(/^            /gm, '');
}

for (const failingMethod of ['get', 'update']) {
  it(`finishes workflow label assignment before a fallback ${failingMethod} failure`, async () => {
    // Execute the actual github-script steps of the apply job in order, with API mocks.
    const scripts = ['Add labels', 'Set missing issue type'].map(stepScript);
    const mocks = createMocks({ title: 'Python: [Bug]: broken', type: null });
    const calls = [];
    mocks.github.rest.issues.addLabels = async ({ labels }) => {
      await new Promise((resolve) => setImmediate(resolve));
      assert.deepEqual(labels, ['triage', 'python']);
      calls.push('labels completed');
    };
    mocks.github.rest.issues[failingMethod] = async () => {
      calls.push('fallback failed');
      throw new Error('API unavailable');
    };
    const requireScript = (name) => name.endsWith('issue_labels.js')
      ? require('../scripts/issue_labels.js')
      : setMissingIssueType;
    const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
    const runSteps = async () => {
      for (const script of scripts) {
        await new AsyncFunction('github', 'context', 'core', 'require', 'process', script)(
          mocks.github, mocks.context, { ...mocks.core, setOutput() {} }, requireScript,
          { env: { LABELS: '["triage","python"]' } },
        );
      }
    };
    await assert.rejects(runSteps(), /API unavailable/);
    assert.deepEqual(calls, ['labels completed', 'fallback failed']);
  });
}

it('starts issue routing only after setting a type', async () => {
  const step = workflowStep('Start issue routing');
  assert.match(step, /if: \$\{\{ steps\.issue_type\.outputs\.type != '' \}\}/);
  const dispatches = [];
  const github = { rest: { actions: { createWorkflowDispatch: async (params) => { dispatches.push(params); } } } };
  const context = {
    repo: { owner: 'microsoft', repo: 'agent-framework' },
    issue: { number: 123 },
    payload: { repository: { default_branch: 'main' } },
  };
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  await new AsyncFunction('github', 'context', stepScript('Start issue routing'))(github, context);
  assert.deepEqual(dispatches, [{
    owner: 'microsoft',
    repo: 'agent-framework',
    workflow_id: 'issue-routing.lock.yml',
    ref: 'main',
    inputs: { issue_number: '123', preview: 'false', automatic: 'true' },
  }]);
});

it('sets the type before title prefixes for issues labeled with both languages', async () => {
  // Execute the actual github-script steps of the apply job in workflow order, with API mocks.
  const workflow = readFileSync(path.join(__dirname, '../workflows/label-issues.yml'), 'utf8');
  const names = ['Add labels', 'Set missing issue type', 'Add title prefixes']
    .sort((a, b) => workflow.indexOf(`- name: ${a}\n`) - workflow.indexOf(`- name: ${b}\n`));
  const issue = { title: '[Bug]: broken', type: null };
  const mocks = createMocks(issue);
  mocks.context.eventName = 'issues';
  mocks.github.rest.issues.addLabels = async () => {};
  mocks.github.rest.issues.update = async (params) => {
    mocks.updates.push(params);
    if (params.title) issue.title = params.title;
  };
  const requireScript = (name) => {
    if (name.endsWith('issue_labels.js')) return require('../scripts/issue_labels.js');
    if (name.endsWith('title_prefix.js')) return require('../scripts/title_prefix.js');
    return setMissingIssueType;
  };
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  for (const name of names) {
    await new AsyncFunction('github', 'context', 'core', 'require', 'process', stepScript(name))(
      mocks.github, mocks.context, { ...mocks.core, setOutput() {} }, requireScript,
      { env: { LABELS: '["python",".NET"]', ADDED_LABELS: '["python",".NET"]' } },
    );
  }
  assert.ok(mocks.updates.some((update) => update.type === 'Bug'), 'issue type was not set');
  assert.match(issue.title, /^(?:Python|\.NET): (?:Python|\.NET): \[Bug\]: broken$/);
});
