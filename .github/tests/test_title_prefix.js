// Copyright (c) Microsoft. All rights reserved.

const assert = require('node:assert/strict');
const { it } = require('node:test');
const {
  hasBracketPrefix,
  syncBreakingChangeLabelFromTitle,
  syncTitleFromLabels,
  updateTitleForAddedLabels,
} = require('../scripts/title_prefix.js');

for (const title of [
  'Python: .NET: [BREAKING] API change',
  '.NET: Python: [BREAKING] API change',
]) {
  it(`recognizes a breaking-change title with chained language prefixes: ${title}`, async () => {
    assert.equal(hasBracketPrefix(title, '[BREAKING]'), true);

    const labels = [];
    const result = await syncBreakingChangeLabelFromTitle({
      github: { rest: { issues: { addLabels: async ({ labels: added }) => labels.push(...added) } } },
      context: {
        repo: { owner: 'microsoft', repo: 'agent-framework' },
        issue: { number: 123 },
        payload: { pull_request: { title, labels: [] } },
      },
      core: { info() {} },
    });
    assert.deepEqual(result, { added: true });
    assert.deepEqual(labels, ['breaking change']);
  });
}

for (const eventName of ['issues', 'pull_request_target']) {
  it(`updates ${eventName} titles from live labels without duplicate prefixes`, async () => {
    const item = {
      title: '$(touch /tmp/untrusted); ${process.env.GITHUB_TOKEN}',
      labels: [{ name: 'python' }, { name: '.NET' }, { name: 'breaking change' }],
    };
    const originalTitle = item.title;
    const calls = [];
    const api = {
      get: async (params) => {
        assert.equal(params.owner, 'microsoft');
        assert.equal(params.repo, 'agent-framework');
        assert.equal(params.issue_number ?? params.pull_number, 123);
        return { data: item };
      },
      update: async ({ title }) => { item.title = title; calls.push(title); },
    };
    const opts = {
      github: { rest: { issues: api, pulls: api } },
      context: {
        eventName, repo: { owner: 'microsoft', repo: 'agent-framework' },
        issue: { number: 123 }, payload: { issue: { title: 'stale' }, pull_request: { title: 'stale' } },
      },
      core: { info() {} },
    };
    assert.equal((await syncTitleFromLabels(opts)).updated, true);
    assert.equal(item.title, `.NET: [BREAKING] Python: ${originalTitle}`);
    assert.equal((await syncTitleFromLabels(opts)).updated, false);
    assert.equal(calls.length, 1);
  });
}

it('does not turn unknown labels into title prefixes', async () => {
  const title = 'Original title';
  const result = await syncTitleFromLabels({
    github: { rest: { issues: {
      get: async () => ({ data: { title, labels: [{ name: '$(malicious)' }] } }),
      update: async () => { assert.fail('Unexpected title update'); },
    } } },
    context: { eventName: 'issues', repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 } },
    core: { info() {} },
  });
  assert.deepEqual(result, { updated: false, newTitle: title });
});

it('reports metadata read failures instead of updating a stale event title', async () => {
  await assert.rejects(syncTitleFromLabels({
    github: { rest: { issues: { get: async () => { throw new Error('API unavailable'); } } } },
    context: { eventName: 'issues', repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 } },
    core: { info() {} },
  }), /API unavailable/);
});

it('propagates title write failures', async () => {
  await assert.rejects(syncTitleFromLabels({
    github: { rest: { issues: {
      get: async () => ({ data: { title: 'Original', labels: ['python'] } }),
      update: async () => { throw new Error('Write forbidden'); },
    } } },
    context: { eventName: 'issues', repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 } },
    core: { info() {} },
  }), /Write forbidden/);
});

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
