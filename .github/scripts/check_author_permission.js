// Copyright (c) Microsoft. All rights reserved.

// Repository roles that count as maintainers. GitHub reports `maintain` and
// custom write-based roles as `write` in the legacy `permission` field.
const TRUSTED_PERMISSIONS = new Set(['admin', 'write']);

/**
 * Resolve the issue or pull request author and check whether they have write
 * access (or higher) to the repository. Works with the built-in GITHUB_TOKEN.
 *
 * @param {object} opts
 * @param {object} opts.github - Octokit REST client from actions/github-script
 * @param {object} opts.context - GitHub Actions context
 * @param {object} opts.core - GitHub Actions core toolkit
 * @param {string|number} opts.issueNumber - Issue or pull request number to resolve author for
 * @param {string} [opts.username] - Explicit user to check instead of the issue or pull request author
 * @returns {Promise<{author: string|null, hasWriteAccess: boolean}>}
 */
async function checkAuthorPermission({ github, context, core, issueNumber, username = '' }) {
  let author = username.trim() || (
    context.payload.issue?.user?.login ??
    context.payload.pull_request?.user?.login
  );

  if (!author) {
    const number = Number(issueNumber);
    if (context.payload.pull_request) {
      const { data: pr } = await github.rest.pulls.get({
        owner: context.repo.owner,
        repo: context.repo.repo,
        pull_number: number,
      });
      author = pr.user?.login;
    } else {
      const { data: issue } = await github.rest.issues.get({
        owner: context.repo.owner,
        repo: context.repo.repo,
        issue_number: number,
      });
      author = issue.user?.login;
    }
  }

  if (!author) {
    core.setFailed('Could not determine issue author (user may be deleted).');
    return { author: null, hasWriteAccess: false };
  }

  let hasWriteAccess = false;
  try {
    const { data } = await github.rest.repos.getCollaboratorPermissionLevel({
      owner: context.repo.owner,
      repo: context.repo.repo,
      username: author,
    });
    hasWriteAccess = TRUSTED_PERMISSIONS.has(data.permission);
  } catch (error) {
    if (error.status === 404) {
      hasWriteAccess = false;
    } else {
      core.setFailed(`Repository permission lookup failed for ${author}: ${error.message}`);
      throw error;
    }
  }

  if (!hasWriteAccess) {
    core.info(`Author ${author} does not have write access to the repository.`);
  }
  return { author, hasWriteAccess };
}

module.exports = checkAuthorPermission;
