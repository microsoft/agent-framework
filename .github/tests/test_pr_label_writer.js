// Copyright (c) Microsoft. All rights reserved.

const assert = require('node:assert/strict');
const { it } = require('node:test');
const {
  resolveWorkflowRunPullRequests, inspectWorkflowRunPullRequests, syncPullRequestTitle,
} = require('../scripts/pr_label_writer.js');

// Mirrors @actions/github's Context, where repo is a getter that object spread does not copy.
class Context {
  constructor(payload = {}) {
    this.payload = payload;
  }

  get repo() {
    return { owner: 'microsoft', repo: 'agent-framework' };
  }
}

const core = { info() {}, notice() {} };

function workflowRun(overrides = {}) {
  return {
    event: 'pull_request',
    head_sha: 'abc',
    head_branch: 'feature',
    head_repository: { full_name: 'contributor/agent-framework', owner: { login: 'contributor' } },
    // Untrusted data from the triggering run must not be used.
    pull_requests: [{ number: 999 }],
    ...overrides,
  };
}

function pr(number, sha, headRepo = 'contributor/agent-framework') {
  return { number, head: { sha, repo: headRepo === null ? null : { full_name: headRepo } } };
}

function githubWithPulls(pulls) {
  const calls = [];
  return {
    calls,
    rest: { pulls: { list: 'list' } },
    paginate: async (method, params) => {
      assert.equal(method, 'list');
      calls.push(params);
      return pulls;
    },
  };
}

it('resolves the fork PR whose head matches the triggering run', async () => {
  const github = githubWithPulls([pr(1, 'old'), pr(2, 'abc', 'other/agent-framework'), pr(3, 'abc')]);
  const result = await resolveWorkflowRunPullRequests({
    github, context: new Context({ workflow_run: workflowRun() }), core,
  });
  assert.deepEqual(result.map(({ number }) => number), [3]);
  assert.deepEqual(github.calls, [{
    owner: 'microsoft', repo: 'agent-framework', state: 'open', head: 'contributor:feature', per_page: 100,
  }]);
});

it('skips when no PR matches the head', async () => {
  const result = await resolveWorkflowRunPullRequests({
    github: githubWithPulls([pr(1, 'newer')]), context: new Context({ workflow_run: workflowRun() }), core,
  });
  assert.deepEqual(result, []);
});

it('resolves every matching PR targeting different bases', async () => {
  const pulls = [
    { ...pr(1, 'abc'), base: { ref: 'main' } },
    { ...pr(2, 'abc'), base: { ref: 'release' } },
    pr(3, 'newer'),
  ];
  const result = await resolveWorkflowRunPullRequests({
    github: githubWithPulls(pulls), context: new Context({ workflow_run: workflowRun() }), core,
  });
  assert.deepEqual(result, pulls.slice(0, 2));
});

it('checks each PR separately and returns only allowed revisions for the writer matrix', async () => {
  const pulls = [1, 2, 3].map((number) => ({
    ...pr(number, 'abc'), base: { sha: `base-${number}` }, changed_files: 1,
  }));
  const inspected = [];
  const github = githubWithPulls(pulls);
  github.rest.pulls.get = async ({ pull_number }) => ({ data: pulls[pull_number - 1] });
  github.rest.pulls.listFiles = 'listFiles';
  const listPulls = github.paginate;
  github.paginate = async (method, params) => {
    if (method !== 'listFiles') return listPulls(method, params);
    inspected.push(params.pull_number);
    return [{ filename: params.pull_number === 2 ? '.github/workflows/test.yml' : 'README.md' }];
  };
  const result = await inspectWorkflowRunPullRequests({
    github, context: new Context({ workflow_run: workflowRun() }), core,
  });
  assert.deepEqual(inspected, [1, 2, 3]);
  assert.deepEqual(result, [
    { pr_number: 1, head_sha: 'abc', base_sha: 'base-1' },
    { pr_number: 3, head_sha: 'abc', base_sha: 'base-3' },
  ]);
});

it('skips a PR whose head changed between resolution and inspection', async () => {
  const github = githubWithPulls([pr(1, 'abc')]);
  github.rest.pulls.get = async () => ({
    data: { ...pr(1, 'newer'), base: { sha: 'base-1' }, changed_files: 1 },
  });
  github.rest.pulls.listFiles = 'listFiles';
  const listPulls = github.paginate;
  github.paginate = async (method, params) =>
    (method === 'listFiles' ? [{ filename: 'README.md' }] : listPulls(method, params));
  const result = await inspectWorkflowRunPullRequests({
    github, context: new Context({ workflow_run: workflowRun() }), core,
  });
  assert.deepEqual(result, []);
});

it('fails closed when inspection of a matching PR fails', async () => {
  const github = githubWithPulls([pr(1, 'abc'), pr(2, 'abc')]);
  github.rest.pulls.get = async () => { throw new Error('Inspection unavailable'); };
  await assert.rejects(inspectWorkflowRunPullRequests({
    github, context: new Context({ workflow_run: workflowRun() }), core,
  }), /Inspection unavailable/);
});

it('rejects workflow runs that did not come from pull_request', async () => {
  await assert.rejects(resolveWorkflowRunPullRequests({
    github: githubWithPulls([]), context: new Context({ workflow_run: workflowRun({ event: 'push' }) }), core,
  }), /pull_request run/);
});

it('syncs the breaking change label and title for one PR', async () => {
  const added = [];
  const titles = [];
  const github = {
    rest: {
      pulls: {
        get: async ({ owner, repo, pull_number }) => {
          assert.deepEqual([owner, repo, pull_number], ['microsoft', 'agent-framework', 7]);
          return { data: { number: 7, title: '[BREAKING] change', labels: [{ name: 'python' }] } };
        },
        update: async ({ pull_number, title }) => { titles.push([pull_number, title]); },
      },
      issues: { addLabels: async ({ issue_number, labels }) => { added.push([issue_number, ...labels]); } },
    },
  };
  await syncPullRequestTitle({ github, context: new Context(), core, pullNumber: 7 });
  assert.deepEqual(added, [[7, 'breaking change']]);
  assert.deepEqual(titles, [[7, 'Python: [BREAKING] change']]);
});
