// Copyright (c) Microsoft. All rights reserved.

const BREAKING_CHANGE_LABEL = 'breaking change';
const BREAKING_PREFIX = '[BREAKING]';

const DEFAULT_PREFIX_LABELS = Object.freeze({
  python: 'Python',
  '.NET': '.NET',
});

const DEFAULT_BRACKET_PREFIX_LABELS = Object.freeze({
  [BREAKING_CHANGE_LABEL]: BREAKING_PREFIX,
});

function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function getMatchingValueByKey(valuesByKey, keyToFind) {
  const matchingKey = Object.keys(valuesByKey).find((key) => key.toLowerCase() === keyToFind.toLowerCase());
  return matchingKey === undefined ? null : valuesByKey[matchingKey];
}

function getPrefixPattern(prefixes) {
  return prefixes.map(escapeRegExp).join('|');
}

function canonicalizePrefix(prefix, prefixes) {
  return prefixes.find((knownPrefix) => knownPrefix.toLowerCase() === prefix.toLowerCase()) ?? prefix;
}

function normalizeLeadingBracketPrefix(title, bracketPrefixes) {
  const bracketPattern = getPrefixPattern(bracketPrefixes);
  if (!bracketPattern) {
    return title;
  }

  const leadingBracketPrefix = new RegExp(`^(${bracketPattern})(?=\\s|$)`, 'i');
  return title.replace(
    leadingBracketPrefix,
    (bracketPrefix) => canonicalizePrefix(bracketPrefix, bracketPrefixes),
  );
}

function parseLeadingTitlePrefix(title, titlePrefixes) {
  const titlePrefixPattern = getPrefixPattern(titlePrefixes);
  if (!titlePrefixPattern) {
    return null;
  }

  const match = title.match(new RegExp(`^(${titlePrefixPattern}):\\s*`, 'i'));
  if (!match) {
    return null;
  }

  return {
    prefix: canonicalizePrefix(match[1], titlePrefixes),
    rest: title.slice(match[0].length).trimStart(),
  };
}

function removeBracketPrefixToken(title, bracketPrefix) {
  const bracketPrefixPattern = escapeRegExp(bracketPrefix);
  return title
    .replace(new RegExp(`(^|\\s+)${bracketPrefixPattern}(?=\\s|$)`, 'ig'), '$1')
    .replace(/\s{2,}/g, ' ')
    .trim();
}

function hasTitlePrefix(title, prefix, bracketPrefixes) {
  const titlePrefixes = Object.values(DEFAULT_PREFIX_LABELS);
  while (title) {
    const bracketPrefix = bracketPrefixes.find((value) =>
      new RegExp(`^${escapeRegExp(value)}(?=\\s|$)`, 'i').test(title));
    if (bracketPrefix) {
      title = title.slice(bracketPrefix.length).trimStart();
      continue;
    }
    const parsed = parseLeadingTitlePrefix(title, titlePrefixes);
    if (!parsed) {
      return false;
    }
    if (parsed.prefix.toLowerCase() === prefix.toLowerCase()) {
      return true;
    }
    title = parsed.rest;
  }
  return false;
}

function addTitlePrefix(title, prefix, bracketPrefixes = Object.values(DEFAULT_BRACKET_PREFIX_LABELS)) {
  const bracketPattern = getPrefixPattern(bracketPrefixes);
  const prefixPattern = escapeRegExp(prefix);

  if (bracketPattern) {
    const bracketThenTitlePrefix = new RegExp(`^(${bracketPattern})(\\s+)(${prefixPattern})(?=:)`, 'i');
    if (bracketThenTitlePrefix.test(title)) {
      return title.replace(
        bracketThenTitlePrefix,
        (match, bracketPrefix, spacing) => `${canonicalizePrefix(bracketPrefix, bracketPrefixes)}${spacing}${prefix}`,
      );
    }

    title = normalizeLeadingBracketPrefix(title, bracketPrefixes);
  }

  if (hasTitlePrefix(title, prefix, bracketPrefixes) && !new RegExp(`^${prefixPattern}:`, 'i').test(title)) {
    return title;
  }

  if (!title.startsWith(`${prefix}: `)) {
    const existingTitlePrefix = new RegExp(`^${prefixPattern}:\\s*`, 'i');
    if (existingTitlePrefix.test(title)) {
      return title.replace(existingTitlePrefix, `${prefix}: `);
    }

    return `${prefix}: ${title}`;
  }

  return title;
}

function hasBracketPrefix(title, bracketPrefix, titlePrefixes = Object.values(DEFAULT_PREFIX_LABELS)) {
  const bracketPrefixPattern = escapeRegExp(bracketPrefix);
  const leadingBracketPrefix = new RegExp(`^${bracketPrefixPattern}(?=\\s|$)`, 'i');
  while (title) {
    if (leadingBracketPrefix.test(title)) {
      return true;
    }
    const leadingTitlePrefix = parseLeadingTitlePrefix(title, titlePrefixes);
    if (!leadingTitlePrefix) {
      return false;
    }
    title = leadingTitlePrefix.rest;
  }
  return false;
}

function addBracketPrefix(title, bracketPrefix, titlePrefixes = Object.values(DEFAULT_PREFIX_LABELS)) {
  const bracketPrefixPattern = escapeRegExp(bracketPrefix);
  const leadingBracketPrefix = new RegExp(`^${bracketPrefixPattern}(?=\\s|$)`, 'i');
  if (leadingBracketPrefix.test(title)) {
    return title.replace(leadingBracketPrefix, bracketPrefix);
  }

  const leadingTitlePrefix = parseLeadingTitlePrefix(title, titlePrefixes);
  if (leadingTitlePrefix) {
    if (leadingBracketPrefix.test(leadingTitlePrefix.rest)) {
      const normalizedRest = leadingTitlePrefix.rest.replace(leadingBracketPrefix, bracketPrefix);
      return `${leadingTitlePrefix.prefix}: ${normalizedRest}`;
    }

    const titleWithoutBracketPrefix = removeBracketPrefixToken(leadingTitlePrefix.rest, bracketPrefix);
    return `${leadingTitlePrefix.prefix}: ${bracketPrefix}`
      + (titleWithoutBracketPrefix ? ` ${titleWithoutBracketPrefix}` : '');
  }

  const titleWithoutBracketPrefix = removeBracketPrefixToken(title, bracketPrefix);
  return `${bracketPrefix}${titleWithoutBracketPrefix ? ` ${titleWithoutBracketPrefix}` : ''}`;
}

function hasLabel(labels, labelName) {
  return labels.some((label) => label.toLowerCase() === labelName.toLowerCase());
}

function getCurrentTitle(context) {
  switch (context.eventName) {
    case 'issues':
      return context.payload.issue.title;
    case 'pull_request_target':
      return context.payload.pull_request.title;
    default:
      throw new Error(`Unrecognized eventName: ${context.eventName}`);
  }
}

function getTitleForAddedLabel(currentTitle, labelAdded, prefixLabels, bracketPrefixLabels) {
  let newTitle = null;

  const titlePrefix = getMatchingValueByKey(prefixLabels, labelAdded);
  if (titlePrefix !== null) {
    newTitle = addTitlePrefix(currentTitle, titlePrefix, Object.values(bracketPrefixLabels));
  }

  const bracketPrefix = getMatchingValueByKey(bracketPrefixLabels, labelAdded);
  if (bracketPrefix !== null) {
    newTitle = addBracketPrefix(currentTitle, bracketPrefix, Object.values(prefixLabels));
  }

  return newTitle;
}

async function setTitle(github, context, title) {
  switch (context.eventName) {
    case 'issues':
      await github.rest.issues.update({
        issue_number: context.issue.number,
        owner: context.repo.owner,
        repo: context.repo.repo,
        title,
      });
      break;

    case 'pull_request_target':
      await github.rest.pulls.update({
        pull_number: context.issue.number,
        owner: context.repo.owner,
        repo: context.repo.repo,
        title,
      });
      break;

    default:
      throw new Error(`Unrecognized eventName: ${context.eventName}`);
  }
}

async function updateTitleForAddedLabel({
  github,
  context,
  core,
  prefixLabels = DEFAULT_PREFIX_LABELS,
  bracketPrefixLabels = DEFAULT_BRACKET_PREFIX_LABELS,
}) {
  const labelAdded = context.payload.label?.name;
  if (!labelAdded) {
    throw new Error('This script must be run from a labeled event.');
  }

  const currentTitle = getCurrentTitle(context);
  const newTitle = getTitleForAddedLabel(currentTitle, labelAdded, prefixLabels, bracketPrefixLabels);

  if (newTitle === null) {
    core.info(`No title prefix configured for label "${labelAdded}".`);
    return { updated: false, newTitle: currentTitle };
  }

  if (newTitle === currentTitle) {
    core.info(`Title already includes the prefix for label "${labelAdded}".`);
    return { updated: false, newTitle };
  }

  await setTitle(github, context, newTitle);
  return { updated: true, newTitle };
}

/** Add title prefixes for specified labels, reading the current title. */
async function updateTitleForAddedLabels({
  github,
  context,
  core,
  labels,
  prefixLabels = DEFAULT_PREFIX_LABELS,
  bracketPrefixLabels = DEFAULT_BRACKET_PREFIX_LABELS,
}) {
  const added = labels.filter(Boolean);
  if (added.length === 0) {
    return { updated: false };
  }

  // Read the current title: the event payload can be stale.
  const { data: item } = await github.rest.issues.get({ ...context.repo, issue_number: context.issue.number });
  const currentTitle = item.title ?? '';
  let newTitle = currentTitle;
  for (const label of added) {
    newTitle = getTitleForAddedLabel(newTitle, label, prefixLabels, bracketPrefixLabels) ?? newTitle;
  }

  if (newTitle === currentTitle) {
    core.info('Title already includes the prefixes for the added labels.');
    return { updated: false, newTitle };
  }

  await setTitle(github, context, newTitle);
  core.info(`Updated title to "${newTitle}".`);
  return { updated: true, newTitle };
}

async function updateTitle({ github, context, currentTitle, newTitle }) {
  if (newTitle === currentTitle) {
    return { updated: false, newTitle };
  }
  await setTitle(github, context, newTitle);
  return { updated: true, newTitle };
}

async function syncTitleFromLabels({ github, context, core }) {
  let item;
  switch (context.eventName) {
    case 'issues':
      ({ data: item } = await github.rest.issues.get({
        ...context.repo, issue_number: context.issue.number,
      }));
      break;
    case 'pull_request_target':
      ({ data: item } = await github.rest.pulls.get({
        ...context.repo, pull_number: context.issue.number,
      }));
      break;
    default:
      throw new Error(`Unrecognized eventName: ${context.eventName}`);
  }

  const labels = item.labels.map((label) => typeof label === 'string' ? label : label.name);
  let newTitle = item.title;
  for (const [label, prefix] of Object.entries(DEFAULT_PREFIX_LABELS)) {
    if (hasLabel(labels, label)) {
      newTitle = addTitlePrefix(newTitle, prefix);
    }
  }
  for (const [label, prefix] of Object.entries(DEFAULT_BRACKET_PREFIX_LABELS)) {
    if (hasLabel(labels, label)) {
      newTitle = addBracketPrefix(newTitle, prefix);
    }
  }
  const result = await updateTitle({ github, context, currentTitle: item.title, newTitle });
  core.info(result.updated ? 'Updated title from current labels.' : 'Title already matches current labels.');
  return result;
}

async function syncBreakingChangeLabelFromTitle({
  github,
  context,
  core,
  labelName = BREAKING_CHANGE_LABEL,
  bracketPrefix = BREAKING_PREFIX,
  titlePrefixes = Object.values(DEFAULT_PREFIX_LABELS),
}) {
  const pullRequest = context.payload.pull_request;
  if (!pullRequest) {
    throw new Error('This script must be run from a pull_request_target event.');
  }

  const title = pullRequest.title || '';
  if (!hasBracketPrefix(title, bracketPrefix, titlePrefixes)) {
    core.info(`Title does not include ${bracketPrefix} in the title prefix.`);
    return { added: false };
  }

  const labels = pullRequest.labels?.map((label) => label.name).filter(Boolean) ?? [];
  if (hasLabel(labels, labelName)) {
    core.info(`PR already has the "${labelName}" label.`);
    return { added: false };
  }

  await github.rest.issues.addLabels({
    issue_number: context.issue.number,
    owner: context.repo.owner,
    repo: context.repo.repo,
    labels: [labelName],
  });

  return { added: true };
}

module.exports = {
  addBracketPrefix,
  addTitlePrefix,
  hasBracketPrefix,
  syncBreakingChangeLabelFromTitle,
  syncTitleFromLabels,
  updateTitleForAddedLabel,
  updateTitleForAddedLabels,
};
