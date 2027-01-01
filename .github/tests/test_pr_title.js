// Copyright (c) Microsoft. All rights reserved.

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { describe, it } = require('node:test');
const {
  classifyFile, discoverPackages, dotnetPackageName, isBreakingTitle, labelsForTitle, parseTitle, resolveTarget,
} = require('../scripts/conventional_title.js');
const { checkPullRequestTitle, validatePullRequest } = require('../scripts/pr_title.js');

const root = path.join(__dirname, '../..');
const packages = discoverPackages([root]);

function validate(title, files, labels = []) {
  return validatePullRequest({ title, files, labels, packages });
}

describe('parseTitle', () => {
  it('parses language, targets, type and breaking marker', () => {
    assert.deepEqual(parseTitle('feat(python,dotnet:core,abstractions)!: add thing'), {
      ok: true, type: 'feat', languages: ['python', 'dotnet'], targets: ['core', 'abstractions'],
      breaking: true, description: 'add thing',
    });
    assert.deepEqual(parseTitle('ci: tidy workflows'), {
      ok: true, type: 'ci', languages: [], targets: [], breaking: false, description: 'tidy workflows',
    });
  });

  for (const title of [
    'Python: fix thing', 'feature(python:core): x', 'feat(python): missing target', 'feat(Python:core): x',
    'feat(python:Core): x', 'feat(java:core): x', 'feat(python:core):x', 'feat(python:core): ', 'Fix: x',
    'fix(constructor:core): handle input',
  ]) {
    it(`rejects ${JSON.stringify(title)}`, () => assert.equal(parseTitle(title).ok, false));
  }

  it('accepts GitHub revert titles with the reverted scope', () => {
    const parsed = parseTitle('Revert "feat(python:core)!: add thing (#123)"');
    assert.equal(parsed.ok, true);
    assert.equal(parsed.type, 'revert');
    assert.deepEqual([parsed.languages, parsed.targets, parsed.breaking], [['python'], ['core'], false]);
  });

  it('detects breaking titles, including legacy prefixes', () => {
    assert.equal(isBreakingTitle('fix(dotnet:ai)!: x'), true);
    assert.equal(isBreakingTitle('Python: [BREAKING] x'), true);
    assert.equal(isBreakingTitle('fix: mention [BREAKING] later'), false);
  });

  it('derives labels from the title', () => {
    assert.deepEqual(labelsForTitle('perf(dotnet:workflows)!: x').labels, ['.NET', 'type: perf', 'breaking change']);
    assert.deepEqual(labelsForTitle('docs: x').labels, ['type: docs']);
    assert.deepEqual(labelsForTitle('fix(constructor:core): handle input').labels, []);
  });
});

describe('packages', () => {
  it('discovers packages from the repository tree', () => {
    for (const name of ['core', 'meta', 'foundry-hosting', 'hosting-a2a', 'declarative', 'lab']) {
      assert.ok(packages.python.has(name), name);
    }
    for (const name of ['ai', 'abstractions', 'workflows-declarative', 'foundry-hosting-a2a', 'hosting-a2a']) {
      assert.ok(packages.dotnet.has(name), name);
    }
    assert.equal(dotnetPackageName('Microsoft.Agents.AI.Workflows.Declarative'), 'workflows-declarative');
  });

  it('resolves targets per language on dash boundaries', () => {
    assert.equal(resolveTarget('declarative-workflows', packages.python), 'declarative');
    assert.equal(resolveTarget('workflows-declarative', packages.dotnet), 'workflows-declarative');
    assert.equal(resolveTarget('foundry-hosting-a2a', packages.python), 'foundry-hosting-a2a');
    assert.equal(resolveTarget('foundry-hosting-a2a', packages.dotnet), 'foundry-hosting-a2a');
    assert.equal(resolveTarget('core-mcp', packages.python), 'core');
    assert.equal(resolveTarget('samples', packages.python), 'samples');
    assert.equal(resolveTarget('corex', packages.python), null);
  });

  it('classifies changed files', () => {
    assert.deepEqual(classifyFile('python/packages/core/agent_framework/_agents.py'), { language: 'python', targets: ['core'] });
    assert.deepEqual(classifyFile('python/packages/foundry_hosting/x.py').targets, ['foundry-hosting']);
    assert.deepEqual(classifyFile('python/uv.lock').targets, ['meta', 'tooling']);
    assert.deepEqual(classifyFile('dotnet/src/Microsoft.Agents.AI.Workflows.Declarative/X.cs').targets, ['workflows-declarative']);
    assert.deepEqual(classifyFile('dotnet/tests/Microsoft.Agents.AI.Abstractions.UnitTests/X.cs').targets, ['abstractions', 'tests']);
    assert.equal(classifyFile('.github/workflows/x.yml'), null);
  });
});

describe('validatePullRequest', () => {
  it('accepts a matching scope', () => {
    const result = validate('feat(python:core-mcp): add option', ['python/packages/core/agent_framework/_mcp.py']);
    assert.deepEqual([result.errors, result.warnings], [[], []]);
  });

  it('accepts the proposal examples', () => {
    for (const [title, files] of [
      ['fix(python:declarative-workflows): handle empty input', ['python/packages/declarative/x.py']],
      ['feat(dotnet:workflows-declarative): add action', ['dotnet/src/Microsoft.Agents.AI.Workflows.Declarative/X.cs']],
      ['feat(python,dotnet:core,abstractions): add thing', ['python/packages/core/x.py', 'dotnet/src/Microsoft.Agents.AI.Abstractions/X.cs']],
      ['docs(python:samples): fix link', ['python/samples/README.md']],
      ['ci: update actions', ['.github/workflows/x.yml']],
    ]) {
      assert.deepEqual(validate(title, files).errors, [], title);
    }
  });

  it('requires every changed language in the scope', () => {
    assert.match(validate('fix: x', ['python/packages/core/x.py']).errors.join(), /python:/);
    assert.match(validate('fix(dotnet:ai): x', ['python/packages/core/x.py']).errors.join(), /python:/);
  });

  it('rejects unknown targets and the old breaking marker', () => {
    assert.match(validate('fix(python:nope): x', ['python/packages/core/x.py']).errors.join(), /Unknown target/);
    assert.match(validate('fix(python:core): [BREAKING] x', ['python/packages/core/x.py']).errors.join(), /`!`/);
  });

  it('allows literal [BREAKING] mentions after the description starts', () => {
    const files = ['python/packages/core/x.py'];
    assert.deepEqual(validate('fix(python:core): escape [BREAKING] in release notes', files).errors, []);
    assert.deepEqual(validate('fix(python:core)!: mention [BREAKING] in release notes', files).errors, []);
  });

  it('requires ! when the breaking change label is present', () => {
    const errors = validate('fix(python:core): x', ['python/packages/core/x.py'], ['breaking change']).errors;
    assert.match(errors.join(), /remove the label/);
    assert.deepEqual(validate('fix(python:core)!: x', ['python/packages/core/x.py'], ['breaking change']).errors, []);
  });

  it('requires a breaking revert to have its own ! marker', () => {
    const files = ['python/packages/core/x.py'];
    const generated = 'Revert "feat(python:core)!: add API (#123)"';
    assert.deepEqual(validate(generated, files).errors, []);
    assert.match(validate(generated, files, ['breaking change']).errors.join(), /remove the label/);
    assert.match(validate('revert(python:core): remove API', files, ['breaking change']).errors.join(), /remove the label/);
    assert.deepEqual(validate('revert(python:core)!: remove API', files, ['breaking change']).errors, []);
  });

  it('warns about uncovered packages and multiple languages', () => {
    const result = validate('fix(python,dotnet:core,ai): x', ['python/packages/core/x.py', 'python/packages/lab/x.py', 'dotnet/src/Microsoft.Agents.AI/X.cs']);
    assert.deepEqual(result.errors, []);
    assert.equal(result.warnings.length, 2);
  });
});

describe('automation titles', () => {
  const titles = [
    'chore(python:meta): update dependencies',
    'chore(dotnet:tooling): promote shipped APIs for main',
    'chore(python:meta): bump package versions for 1.0.0',
  ];
  for (const title of titles) {
    it(`parses ${title}`, () => assert.equal(parseTitle(title).ok, true));
  }

  it('uses valid dependabot prefixes', () => {
    const config = readFileSync(path.join(root, '.github/dependabot.yml'), 'utf8');
    const prefixes = [...config.matchAll(/prefix: "([^"]+)"/g)].map((match) => match[1]);
    assert.ok(prefixes.length >= 6);
    for (const prefix of prefixes) {
      assert.equal(parseTitle(`${prefix}: bump x from 1 to 2`).ok, true, prefix);
    }
  });
});

describe('checkPullRequestTitle', () => {
  const summary = { addRaw() { return this; }, async write() {} };
  const context = (eventName, payload) => ({ eventName, repo: { owner: 'o', repo: 'r' }, payload });
  const pullRequestEvent = (title) => context('pull_request', { pull_request: { number: 1, title, labels: [] } });
  const mergeGroupEvent = context('merge_group', {
    merge_group: { head_ref: 'refs/heads/gh-readonly-queue/main/pr-2-abc123', base_sha: 'base', head_sha: 'head' },
  });

  function setup({ titles, files = ['python/packages/core/x.py'], changedFiles, commits = [] }) {
    const failures = [];
    const warnings = [];
    const core = { info() {}, warning: (message) => warnings.push(message), setFailed: (m) => failures.push(m), summary };
    const github = {
      paginate: async () => files.map((filename) => ({ filename })),
      rest: {
        pulls: {
          listFiles() {},
          get: async ({ pull_number }) => ({
            data: { number: pull_number, title: titles[pull_number], labels: [], changed_files: changedFiles ?? files.length },
          }),
        },
        repos: {
          compareCommitsWithBasehead: async () => ({
            data: { commits: commits.map((message) => ({ commit: { message } })) },
          }),
        },
      },
    };
    return { core, github, failures, warnings };
  }

  it('fails with guidance and reads the live title on reruns', async () => {
    const { core, github, failures } = setup({ titles: { 1: 'Python: fix' } });
    await checkPullRequestTitle({ github, context: pullRequestEvent('fix(python:core): stale payload'), core, roots: [root] });
    assert.equal(failures.length, 1);
    assert.match(failures[0], /Expected format/);
  });

  it('rechecks the queued title and every PR in the merge group', async () => {
    const titles = { 1: 'fix(python:core): earlier', 2: 'fix(python:core): last' };
    const commits = ['fix(python:core): earlier (#1)\n\nbody', 'fix(python:core): last (#2)'];
    const { core, github, failures } = setup({ titles, commits });
    await checkPullRequestTitle({ github, context: mergeGroupEvent, core, roots: [root] });
    assert.equal(failures.length, 0);
    titles[1] = 'Python: edited after queueing';
    await checkPullRequestTitle({ github, context: mergeGroupEvent, core, roots: [root] });
    assert.equal(failures.length, 1);
    assert.match(failures[0], /#1: /);
  });

  it('skips file-based checks with a warning when the file list is incomplete', async () => {
    const { core, github, failures, warnings } = setup({
      titles: { 1: 'fix(dotnet:abstractions): x' }, changedFiles: 3500,
    });
    await checkPullRequestTitle({ github, context: pullRequestEvent(''), core, roots: [root] });
    assert.equal(failures.length, 0);
    assert.match(warnings.join('\n'), /incomplete/);
  });
});
