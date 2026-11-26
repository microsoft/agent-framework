// Copyright (c) Microsoft. All rights reserved.

const { it } = require('node:test');
const assert = require('node:assert/strict');
const { updateTitleForAddedLabels } = require('../scripts/title_prefix.js');

function createMocks(title, eventName) {
  const updates = [];
  const update = async (params) => { updates.push(params); };
  return {
    updates,
    github: { rest: { issues: { get: async () => ({ data: { title } }), update }, pulls: { update } } },
    context: {
      eventName,
      repo: { owner: 'microsoft', repo: 'agent-framework' },
      issue: { number: 5 },
      // Stale payload title: the helper must use the current title.
      payload: { issue: { title: 'stale' }, pull_request: { title: 'stale' } },
    },
    core: { info() {} },
  };
}

it('adds prefixes for several new labels in one pull request title update', async () => {
  const mocks = createMocks('[BREAKING] fix', 'pull_request_target');
  await updateTitleForAddedLabels({ ...mocks, labels: ['python', 'documentation', 'breaking change'] });
  assert.deepEqual(mocks.updates, [{ owner: 'microsoft', repo: 'agent-framework', pull_number: 5, title: 'Python: [BREAKING] fix' }]);
});

it('updates an issue title from its current title', async () => {
  const mocks = createMocks('crash on start', 'issues');
  await updateTitleForAddedLabels({ ...mocks, labels: ['.NET', 'triage'] });
  assert.deepEqual(mocks.updates, [{ owner: 'microsoft', repo: 'agent-framework', issue_number: 5, title: '.NET: crash on start' }]);
});

it('leaves the title alone when no prefix is needed', async () => {
  for (const labels of [[], [''], ['triage'], ['python']]) {
    const mocks = createMocks('Python: crash', 'issues');
    await updateTitleForAddedLabels({ ...mocks, labels });
    assert.deepEqual(mocks.updates, []);
  }
});
