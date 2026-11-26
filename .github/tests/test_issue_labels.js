// Copyright (c) Microsoft. All rights reserved.

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const { planIssueLabels, addIssueLabels } = require('../scripts/issue_labels.js');

function createMocks({ title = '', body = '', permission = 'read', author = 'reporter' } = {}) {
  const added = [];
  const context = {
    repo: { owner: 'microsoft', repo: 'agent-framework' },
    issue: { number: 7 },
    payload: { issue: { title, body, user: { login: author } } },
  };
  const github = { rest: {
    repos: { getCollaboratorPermissionLevel: async () => ({ data: { permission } }) },
    issues: {
      get: async () => ({ data: { user: { login: author } } }),
      addLabels: async (params) => { added.push(params); },
    },
  } };
  const core = { info() {}, warning() {}, setFailed() {} };
  return { github, context, core, added };
}

describe('planIssueLabels', () => {
  it('adds triage only for authors without write access', async () => {
    assert.deepEqual(await planIssueLabels(createMocks({ permission: 'read' })), ['triage']);
    assert.deepEqual(await planIssueLabels(createMocks({ permission: 'write' })), []);
    assert.deepEqual(await planIssueLabels(createMocks({ permission: 'admin' })), []);
  });

  it('uses the issue form language and type fields', async () => {
    const body = '### Language\n\n.NET\n\n### Type of Issue\n\nFeature Request\n\nmentions python';
    assert.deepEqual(await planIssueLabels(createMocks({ body, permission: 'write' })), ['.NET', 'enhancement']);
    const question = '### Language\n\nPython\n\n### Type of Issue\n\nQuestion';
    assert.deepEqual(await planIssueLabels(createMocks({ body: question, permission: 'write' })), ['python', 'question']);
  });

  it('falls back to title and body keywords', async () => {
    const mocks = createMocks({ title: 'Python: crash', body: 'Also seen in C#', permission: 'write' });
    assert.deepEqual(await planIssueLabels(mocks), ['python', '.NET']);
    const none = createMocks({ body: '### Language\n\nNone / Not Applicable\n\nuses dotnet', permission: 'write' });
    assert.deepEqual(await planIssueLabels(none), ['.NET']);
  });
});

describe('addIssueLabels', () => {
  it('adds planned labels', async () => {
    const mocks = createMocks();
    await addIssueLabels({ ...mocks, labels: '["triage","python"]' });
    assert.deepEqual(mocks.added, [{ owner: 'microsoft', repo: 'agent-framework', issue_number: 7, labels: ['triage', 'python'] }]);
  });

  it('returns only labels that were not already on the issue', async () => {
    const mocks = createMocks();
    mocks.context.payload.issue.labels = [{ name: 'python' }];
    assert.deepEqual(await addIssueLabels({ ...mocks, labels: '["triage","python"]' }), ['triage']);
  });

  it('skips the API call when there are no labels', async () => {
    const mocks = createMocks();
    await addIssueLabels({ ...mocks, labels: '[]' });
    await addIssueLabels({ ...mocks, labels: '' });
    assert.deepEqual(mocks.added, []);
  });

  it('rejects unexpected labels', async () => {
    const mocks = createMocks();
    await assert.rejects(addIssueLabels({ ...mocks, labels: '["triage","security"]' }), /Unexpected labels/);
    await assert.rejects(addIssueLabels({ ...mocks, labels: '{"a":1}' }), /Unexpected labels/);
    assert.deepEqual(mocks.added, []);
  });
});
