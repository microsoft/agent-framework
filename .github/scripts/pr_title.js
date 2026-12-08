// Copyright (c) Microsoft. All rights reserved.

// Validate a pull request title against the Conventional Commits convention in CONTRIBUTING.md.
// Runs on pull_request and merge_group with a read-only token. It never writes to the PR.

const {
  BREAKING_CHANGE_LABEL, LANGUAGE_LABELS, classifyFile, discoverPackages, parseTitle, resolveTarget,
} = require('./conventional_title.js');

const FORMAT = '<type>(<language>:<target>)[!]: <description>';
const GUIDE = 'https://github.com/microsoft/agent-framework/blob/main/CONTRIBUTING.md#pull-request-titles';

// Guardrail PA-2: validate the PR title against the convention.
/**
 * Check a title against labels and changed files. Returns { errors, warnings, parsed }.
 * Pass `files: null` when the changed-file list is incomplete; the file-based checks are then skipped.
 */
function validatePullRequest({ title, labels = [], files = [], packages }) {
  const errors = [];
  const warnings = [];
  const parsed = parseTitle(title);
  if (!parsed.ok) {
    return { errors: [parsed.error], warnings, parsed };
  }

  if (/\[BREAKING\]/i.test(title)) {
    errors.push('Mark breaking changes with `!` before the colon, not `[BREAKING]`, e.g. `feat(python:core)!: …`.');
  }
  // Guardrail CE-5: the `breaking change` label requires `!` in the title.
  const hasBreakingLabel = labels.some((label) => label.toLowerCase() === BREAKING_CHANGE_LABEL);
  if (hasBreakingLabel && !parsed.breaking) {
    errors.push(`The PR has the \`${BREAKING_CHANGE_LABEL}\` label but the title has no \`!\`. `
      + 'Add `!` before the colon, or remove the label if the change is not breaking.');
  }

  // Resolve each target for every listed language it exists in.
  const resolved = [];
  for (const target of parsed.targets) {
    const matches = parsed.languages
      .map((language) => ({ language, target, name: resolveTarget(target, packages[language]) }))
      .filter((match) => match.name !== null);
    if (matches.length === 0) {
      errors.push(`Unknown target \`${target}\` for ${parsed.languages.join(', ')}. A target starts with a package `
        + 'name (for example `core`, `abstractions`, `workflows-declarative`) or is one of samples, tests, tooling, docs.');
    }
    resolved.push(...matches);
  }
  for (const language of parsed.languages) {
    if (parsed.targets.length > 0 && !resolved.some((match) => match.language === language)) {
      errors.push(`None of the targets belongs to \`${language}\`.`);
    }
  }
  if (parsed.languages.length > 1) {
    warnings.push('This PR spans more than one language. Consider splitting it into one PR per language.');
  }

  if (files === null) {
    warnings.push('The changed-file list is incomplete (the API returns at most 3,000 files), '
      + 'so the scope was not checked against the changed files. Reviewers should check it by hand.');
    return { errors, warnings, parsed };
  }

  const changes = files.map(classifyFile).filter(Boolean);
  const changedLanguages = new Set(changes.map((change) => change.language));
  for (const language of changedLanguages) {
    if (!parsed.languages.includes(language)) {
      errors.push(`The PR changes \`${language}/\` files, so the scope must include \`${language}:\`.`);
    }
  }
  for (const language of parsed.languages) {
    if (!changedLanguages.has(language)) {
      errors.push(`The scope names \`${language}\`, but the PR changes no \`${language}/\` files.`);
    }
  }

  const listed = (language, name) => resolved.some((match) => match.language === language && match.name === name);
  // Guardrail RL-2: packages are selected by changed paths; a missing scope is only a warning.
  const uncovered = new Set();
  for (const change of changes) {
    if (parsed.languages.includes(change.language) && change.targets.length > 0
      && !change.targets.some((name) => listed(change.language, name))) {
      uncovered.add(`${change.language}:${change.targets[0]}`);
    }
  }
  if (uncovered.size > 0) {
    warnings.push(`Changed packages not in the scope: ${[...uncovered].join(', ')}.`);
  }
  for (const match of resolved) {
    const touched = changes.some((change) => change.language === match.language && change.targets.includes(match.name));
    if (!touched) {
      warnings.push(`The scope lists \`${match.language}:${match.target}\`, but the PR changes no files for it.`);
    }
  }

  return { errors, warnings, parsed };
}

/** Return the changed files, or null when the API list is incomplete (it stops at 3,000 files). */
async function listChangedFiles(github, context, pullRequest) {
  const files = await github.paginate(github.rest.pulls.listFiles, {
    ...context.repo, pull_number: pullRequest.number, per_page: 100,
  });
  if (typeof pullRequest.changed_files === 'number' && files.length < pullRequest.changed_files) {
    return null;
  }
  return files.flatMap((file) => [file.filename, file.previous_filename].filter(Boolean));
}

// Guardrail RM-6: recheck every queued PR's title at merge time.
/**
 * Find every PR in a merge group. The head ref names the last queued PR. Earlier PRs in the same
 * group are found from the `(#N)` suffix of the squash commits between the group's base and head.
 */
async function mergeGroupPullNumbers(github, context) {
  const group = context.payload.merge_group ?? {};
  const headRef = group.head_ref ?? '';
  const match = headRef.match(/\/pr-(\d+)-[0-9a-f]+$/);
  if (!match) {
    throw new Error(`Cannot find the pull request number in merge group ref \`${headRef}\`.`);
  }
  const numbers = new Set([Number(match[1])]);
  if (group.base_sha && group.head_sha) {
    const { data } = await github.rest.repos.compareCommitsWithBasehead({
      ...context.repo, basehead: `${group.base_sha}...${group.head_sha}`,
    });
    for (const commit of data.commits ?? []) {
      const subject = (commit.commit?.message ?? '').split('\n')[0];
      const squash = subject.match(/\(#(\d+)\)$/);
      if (squash) {
        numbers.add(Number(squash[1]));
      }
    }
  }
  return [...numbers];
}

/** Read the PRs to check from the API, so reruns and queued PRs use the current title and labels. */
async function pullRequestsToCheck(github, context) {
  let numbers;
  if (context.eventName === 'merge_group') {
    numbers = await mergeGroupPullNumbers(github, context);
  } else if (context.payload.pull_request) {
    numbers = [context.payload.pull_request.number];
  } else {
    throw new Error('This script must be run from a pull_request or merge_group event.');
  }
  const pullRequests = [];
  for (const number of numbers) {
    const { data } = await github.rest.pulls.get({ ...context.repo, pull_number: number });
    pullRequests.push(data);
  }
  return pullRequests;
}

/** Entry point for pr-title.yml. */
async function checkPullRequestTitle({ github, context, core, roots }) {
  const packages = discoverPackages(roots);
  const pullRequests = await pullRequestsToCheck(github, context);
  const results = [];
  const summary = ['## PR title', ''];
  const failures = [];

  for (const pullRequest of pullRequests) {
    const result = validatePullRequest({
      title: pullRequest.title,
      labels: (pullRequest.labels ?? []).map((label) => label.name),
      files: await listChangedFiles(github, context, pullRequest),
      packages,
    });
    results.push(result);
    const prefix = pullRequests.length > 1 ? `#${pullRequest.number}: ` : '';
    for (const warning of result.warnings) {
      core.warning(`${prefix}${warning}`, { title: 'PR title' });
    }
    failures.push(...result.errors.map((error) => `${prefix}${error}`));
    summary.push(
      `\`${pullRequest.title}\`${pullRequests.length > 1 ? ` (#${pullRequest.number})` : ''}`,
      '',
      ...result.errors.map((error) => `- ❌ ${error}`),
      ...result.warnings.map((warning) => `- ⚠️ ${warning}`),
      ...(result.errors.length + result.warnings.length === 0 ? ['✅ The title follows the convention.'] : []),
      '',
    );
  }
  summary.push(
    `Expected format: \`${FORMAT}\`. Languages: ${Object.keys(LANGUAGE_LABELS).join(', ')}. See [PR titles](${GUIDE}).`,
  );
  await core.summary.addRaw(summary.join('\n')).write();

  if (failures.length > 0) {
    core.setFailed(`${failures.join('\n')}\n\nExpected format: ${FORMAT}\nSee ${GUIDE}`);
  }
  return results;
}

module.exports = { checkPullRequestTitle, validatePullRequest };
