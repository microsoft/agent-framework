// Copyright (c) Microsoft. All rights reserved.

const assert = require('node:assert/strict');
const { it } = require('node:test');
const { checkPRWorkflowChanges } = require('../scripts/check_pr_workflow_changes.js');

for (const [name, files, allowed] of [
  ['ordinary code changes', [{ filename: 'python/package.py' }], true],
  ['mixed code and workflow changes', [
    { filename: 'python/package.py' }, { filename: '.github/workflows/ci.yml' },
  ], false],
  ['deleted workflows', [{ filename: '.github/workflows/ci.yml', status: 'removed' }], false],
  ['workflows moved out of the directory', [{
    filename: 'docs/ci.yml', previous_filename: '.github/workflows/ci.yml', status: 'renamed',
  }], false],
  ['files moved into the directory', [{
    filename: '.github/workflows/ci.yml', previous_filename: 'docs/ci.yml', status: 'renamed',
  }], false],
  ['workflow source files', [{ filename: '.github/workflows/issue-routing.md' }], false],
  ['similar directory names', [{ filename: '.github/workflows-example/ci.yml' }], true],
  ['a workflow after the first page', [
    ...Array.from({ length: 100 }, (_, i) => ({ filename: `python/file${i}.py` })),
    { filename: '.github/workflows/ci.yml' },
  ], false],
]) {
  it(`${allowed ? 'allows' : 'blocks'} ${name}`, async () => {
    const outputs = [];
    const notices = [];
    const metadata = { changed_files: files.length, head: { sha: 'head' }, base: { sha: 'base' } };
    const listFiles = async () => {};
    const result = await checkPRWorkflowChanges({
      github: {
        rest: { pulls: { get: async () => ({ data: metadata }), listFiles } },
        paginate: async (method, params) => {
          assert.equal(method, listFiles);
          assert.deepEqual(params, { owner: 'microsoft', repo: 'agent-framework', pull_number: 123, per_page: 100 });
          return files;
        },
      },
      context: { repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 } },
      core: {
        setOutput: (key, value) => { outputs.push([key, value]); },
        notice: (message) => { notices.push(message); },
      },
    });
    assert.equal(result, allowed);
    assert.deepEqual(outputs, allowed
      ? [['allowed', 'false'], ['head_sha', ''], ['base_sha', ''], ['head_sha', 'head'],
        ['base_sha', 'base'], ['allowed', 'true']]
      : [['allowed', 'false'], ['head_sha', ''], ['base_sha', '']]);
    assert.equal(notices.length, allowed ? 0 : 1);
  });
}

for (const failure of ['metadata API', 'file-list API', 'over limit', 'incomplete list', 'head changed', 'base changed', 'count changed']) {
  it(`fails closed when ${failure}`, async () => {
    const outputs = [];
    let reads = 0;
    await assert.rejects(checkPRWorkflowChanges({
      github: {
        rest: { pulls: {
          get: async () => {
            if (failure === 'metadata API') throw new Error('Metadata unavailable');
            reads++;
            return { data: {
              changed_files: failure === 'over limit' ? 3001 : failure === 'count changed' && reads === 2 ? 2 : 1,
              head: { sha: failure === 'head changed' && reads === 2 ? 'new-head' : 'head' },
              base: { sha: failure === 'base changed' && reads === 2 ? 'new-base' : 'base' },
            } };
          },
          listFiles: async () => {},
        } },
        paginate: async () => {
          if (failure === 'file-list API') throw new Error('File list unavailable');
          return failure === 'incomplete list' ? [] : [{ filename: 'python/package.py' }];
        },
      },
      context: { repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 } },
      core: { setOutput: (key, value) => { outputs.push([key, value]); }, notice() {} },
    }), /unavailable|Cannot inspect|changed during inspection/);
    assert.deepEqual(outputs, [['allowed', 'false'], ['head_sha', ''], ['base_sha', '']]);
  });
}

for (const changedRevision of ['head', 'base']) {
  it(`refuses mutations when the PR ${changedRevision} changed after inspection`, async () => {
    const { assertPRRevisionMatches } = require('../scripts/check_pr_workflow_changes.js');
    await assert.rejects(assertPRRevisionMatches({
      github: { rest: { pulls: { get: async () => ({ data: {
        head: { sha: changedRevision === 'head' ? 'new-head' : 'head' },
        base: { sha: changedRevision === 'base' ? 'new-base' : 'base' },
      } }) } } },
      context: { repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 } },
      expectedHeadSha: 'head',
      expectedBaseSha: 'base',
    }), /changed after workflow inspection/);
  });
}

it('allows mutations when inspected PR revisions still match', async () => {
  const { assertPRRevisionMatches } = require('../scripts/check_pr_workflow_changes.js');
  await assertPRRevisionMatches({
    github: { rest: { pulls: { get: async () => ({ data: {
      head: { sha: 'head' },
      base: { sha: 'base' },
    } }) } } },
    context: { repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 } },
    expectedHeadSha: 'head',
    expectedBaseSha: 'base',
  });
});

it('refuses mutations when inspected PR revisions are missing', async () => {
  const { assertPRRevisionMatches } = require('../scripts/check_pr_workflow_changes.js');
  await assert.rejects(assertPRRevisionMatches({
    github: { rest: { pulls: { get: async () => { assert.fail('Unexpected metadata read'); } } } },
    context: { repo: { owner: 'microsoft', repo: 'agent-framework' }, issue: { number: 123 } },
    expectedHeadSha: '',
    expectedBaseSha: 'base',
  }), /Missing inspected PR head or base SHA/);
});
