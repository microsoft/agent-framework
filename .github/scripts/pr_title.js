// Copyright (c) Microsoft. All rights reserved.

// Validate a pull request title against the Conventional Commits convention in CONTRIBUTING.md.
// Runs on pull_request and merge_group with a read-only token. It never writes to the PR.

const {
  BREAKING_CHANGE_LABEL, LANGUAGE_LABELS, classifyFile, discoverPackages, parseTitle, resolveTarget,
} = require('./conventional_title.js');

const FORMAT = '<type>(<language>:<target>)[!]: <description>';
const GUIDE = 'https://github.com/microsoft/agent-framework/blob/main/CONTRIBUTING.md#pull-request-titles';

/** Check a title against labels and changed files. Returns { errors, warnings, parsed }. */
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
  const hasBreakingLabel = labels.some((label) => label.toLowerCase() === BREAKING_CHANGE_LABEL);
  if (hasBreakingLabel && !parsed.breaking && parsed.type !== 'revert') {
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

async function listChangedFiles(github, context, pullNumber) {
  const files = await github.paginate(github.rest.pulls.listFiles, {
    ...context.repo, pull_number: pullNumber, per_page: 100,
  });
  return files.flatMap((file) => [file.filename, file.previous_filename].filter(Boolean));
}

/** Read the queued PR again, because its title can change after it was checked on pull_request. */
async function mergeGroupPullRequest(github, context) {
  const headRef = context.payload.merge_group?.head_ref ?? '';
  const match = headRef.match(/\/pr-(\d+)-[0-9a-f]+$/);
  if (!match) {
    throw new Error(`Cannot find the pull request number in merge group ref \`${headRef}\`.`);
  }
  const { data } = await github.rest.pulls.get({ ...context.repo, pull_number: Number(match[1]) });
  return data;
}

/** Entry point for pr-title.yml. */
async function checkPullRequestTitle({ github, context, core, roots }) {
  const pullRequest = context.eventName === 'merge_group'
    ? await mergeGroupPullRequest(github, context)
    : context.payload.pull_request;
  if (!pullRequest) {
    throw new Error('This script must be run from a pull_request or merge_group event.');
  }

  const result = validatePullRequest({
    title: pullRequest.title,
    labels: (pullRequest.labels ?? []).map((label) => label.name),
    files: await listChangedFiles(github, context, pullRequest.number),
    packages: discoverPackages(roots),
  });

  for (const warning of result.warnings) {
    core.warning(warning, { title: 'PR title' });
  }
  const summary = [
    '## PR title',
    '',
    `\`${pullRequest.title}\``,
    '',
    ...result.errors.map((error) => `- ❌ ${error}`),
    ...result.warnings.map((warning) => `- ⚠️ ${warning}`),
    ...(result.errors.length + result.warnings.length === 0 ? ['✅ The title follows the convention.'] : []),
    '',
    `Expected format: \`${FORMAT}\`. Languages: ${Object.keys(LANGUAGE_LABELS).join(', ')}. See [PR titles](${GUIDE}).`,
  ];
  await core.summary.addRaw(summary.join('\n')).write();

  if (result.errors.length > 0) {
    core.setFailed(`${result.errors.join('\n')}\n\nExpected format: ${FORMAT}\nSee ${GUIDE}`);
  }
  return result;
}

module.exports = { checkPullRequestTitle, validatePullRequest };
