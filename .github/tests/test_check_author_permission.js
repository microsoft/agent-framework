// Copyright (c) Microsoft. All rights reserved.

/**
 * Tests for check_author_permission.js.
 *
 * Run with: node --test .github/tests/test_check_author_permission.js
 */

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');

const checkAuthorPermission = require('../scripts/check_author_permission.js');


// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function createMocks({
  payloadIssue = undefined,
  payloadPullRequest = undefined,
  apiUser = 'api-user',
  permission = 'write',
} = {}) {
  const core = {
    _infoMessages: [],
    _failedMessages: [],
    info(msg) { this._infoMessages.push(msg); },
    setFailed(msg) { this._failedMessages.push(msg); },
  };

  const payload = {};
  if (payloadIssue !== undefined) {
    payload.issue = payloadIssue;
  }
  if (payloadPullRequest !== undefined) {
    payload.pull_request = payloadPullRequest;
  }

  const context = {
    payload,
    repo: { owner: 'test-org', repo: 'test-repo' },
  };

  const github = {
    rest: {
      issues: {
        get: async () => ({
          data: { user: apiUser ? { login: apiUser } : null },
        }),
      },
      pulls: {
        get: async () => ({
          data: { user: apiUser ? { login: apiUser } : null },
        }),
      },
      repos: {
        getCollaboratorPermissionLevel: async () => ({
          data: { permission },
        }),
      },
    },
  };

  return { core, context, github };
}

const BASE_OPTS = { issueNumber: '123' };


// ---------------------------------------------------------------------------
// Author resolution
// ---------------------------------------------------------------------------

describe('author resolution', () => {
  it('uses an explicit username instead of the issue author', async () => {
    const { github, context, core } = createMocks({
      payloadIssue: { user: { login: 'issue-author' } },
    });
    let issuesGetCalled = false;
    github.rest.issues.get = async () => {
      issuesGetCalled = true;
      return { data: { user: { login: 'api-user' } } };
    };

    const result = await checkAuthorPermission({
      github,
      context,
      core,
      ...BASE_OPTS,
      username: 'comment-author',
    });

    assert.equal(result.author, 'comment-author');
    assert.equal(issuesGetCalled, false);
  });

  it('resolves author from event payload', async () => {
    const { github, context, core } = createMocks({
      payloadIssue: { user: { login: 'payload-user' } },
    });
    const result = await checkAuthorPermission({ github, context, core, ...BASE_OPTS });
    assert.equal(result.author, 'payload-user');
  });

  it('resolves author from pull_request event payload', async () => {
    const { github, context, core } = createMocks({
      payloadPullRequest: { user: { login: 'pr-author' } },
    });
    let issuesGetCalled = false;
    github.rest.issues.get = async () => {
      issuesGetCalled = true;
      return { data: { user: { login: 'api-user' } } };
    };

    const result = await checkAuthorPermission({ github, context, core, ...BASE_OPTS });
    assert.equal(result.author, 'pr-author');
    assert.equal(issuesGetCalled, false);
  });

  it('resolves author via pulls API when pull_request payload user is null', async () => {
    const { github, context, core } = createMocks({
      payloadPullRequest: { user: null },
      apiUser: 'fetched-pr-author',
    });
    let pullsGetCalled = false;
    github.rest.pulls.get = async () => {
      pullsGetCalled = true;
      return { data: { user: { login: 'fetched-pr-author' } } };
    };

    const result = await checkAuthorPermission({ github, context, core, ...BASE_OPTS });
    assert.equal(result.author, 'fetched-pr-author');
    assert.equal(pullsGetCalled, true);
  });

  it('resolves author via API when payload issue is absent', async () => {
    const { github, context, core } = createMocks({ apiUser: 'api-user' });
    const result = await checkAuthorPermission({ github, context, core, ...BASE_OPTS });
    assert.equal(result.author, 'api-user');
  });

  it('resolves author via API when payload issue user is null (deleted account)', async () => {
    const { github, context, core } = createMocks({
      payloadIssue: { user: null },
      apiUser: 'fetched-user',
    });
    const result = await checkAuthorPermission({ github, context, core, ...BASE_OPTS });
    assert.equal(result.author, 'fetched-user');
  });

  it('handles deleted account when API also returns null user', async () => {
    const { github, context, core } = createMocks({ apiUser: null });
    const result = await checkAuthorPermission({ github, context, core, ...BASE_OPTS });
    assert.equal(result.author, null);
    assert.equal(result.hasWriteAccess, false);
    assert.ok(core._failedMessages.some(m => m.includes('deleted')));
  });
});


// ---------------------------------------------------------------------------
// Repository permission
// ---------------------------------------------------------------------------

describe('repository permission', () => {
  for (const [permission, expected] of [['admin', true], ['write', true], ['read', false], ['none', false]]) {
    it(`returns ${expected} for ${permission} permission`, async () => {
      const { github, context, core } = createMocks({
        payloadIssue: { user: { login: 'user1' } },
        permission,
      });
      const result = await checkAuthorPermission({ github, context, core, ...BASE_OPTS });
      assert.equal(result.hasWriteAccess, expected);
    });
  }

  it('treats a 404 response as no write access without failing', async () => {
    const { github, context, core } = createMocks({
      payloadIssue: { user: { login: 'outsider' } },
    });
    const notFoundError = new Error('Not Found');
    notFoundError.status = 404;
    github.rest.repos.getCollaboratorPermissionLevel = async () => { throw notFoundError; };

    const result = await checkAuthorPermission({ github, context, core, ...BASE_OPTS });
    assert.equal(result.hasWriteAccess, false);
    assert.equal(core._failedMessages.length, 0);
    assert.ok(core._infoMessages.some(m => m.includes('does not have write access')));
  });

  it('fails the job on other lookup errors', async () => {
    const { github, context, core } = createMocks({
      payloadIssue: { user: { login: 'user1' } },
    });
    const serverError = new Error('Internal Server Error');
    serverError.status = 500;
    github.rest.repos.getCollaboratorPermissionLevel = async () => { throw serverError; };

    await assert.rejects(
      () => checkAuthorPermission({ github, context, core, ...BASE_OPTS }),
      (err) => err === serverError,
    );
    assert.ok(core._failedMessages.some(m => m.includes('permission lookup failed')));
  });
});
