// Copyright (c) Microsoft. All rights reserved.

// Conventional Commits PR titles: <type>(<language>:<target>)[!]: <description>
// See CONTRIBUTING.md ("Pull request titles") and docs/decisions for the convention.

const fs = require('node:fs');
const path = require('node:path');

const TYPES = Object.freeze([
  'feat', 'fix', 'perf', 'refactor', 'docs', 'test', 'build', 'ci', 'chore', 'revert',
]);
const LANGUAGE_LABELS = Object.freeze({ python: 'python', dotnet: '.NET' });
const NON_SHIPPING_TARGETS = Object.freeze(['samples', 'tests', 'tooling', 'docs']);
const BREAKING_CHANGE_LABEL = 'breaking change';
const TYPE_LABEL_PREFIX = 'type: ';
const DOTNET_PREFIX = 'Microsoft.Agents.AI.';
const DOTNET_TEST_SUFFIX = /\.(UnitTests|IntegrationTests|TestUtilities|TestContainer)$/;

const HEADER = /^(?<type>[A-Za-z]+)(?:\((?<scope>[^()]*)\))?(?<bang>!)?: (?<description>\S.*)$/;
const REVERT = /^Revert "(?<inner>.+)"$/;
const KEBAB = '[a-z0-9]+(?:-[a-z0-9]+)*';
const SCOPE = new RegExp(`^(?<languages>[a-z]+(?:,[a-z]+)*):(?<targets>${KEBAB}(?:,${KEBAB})*)$`);
const LEGACY_BREAKING = /^(?:(?:Python|\.NET):\s*)*\[BREAKING\](?=\s|$)/i;
const BANG = /^[A-Za-z]+(?:\([^()]*\))?!: /;

// Guardrail PA-2: parse the Conventional Commit PR title.
/** Parse a PR title. Returns { ok: true, ... } or { ok: false, error }. */
function parseTitle(title) {
  const trimmed = (title ?? '').trim();
  const revert = trimmed.match(REVERT);
  if (revert) {
    // GitHub's Revert button creates `Revert "<original title>"`.
    const inner = parseTitle(revert.groups.inner.replace(/ \(#\d+\)$/, ''));
    return inner.ok ? { ...inner, type: 'revert', breaking: false, revertOf: inner } : inner;
  }

  const header = trimmed.match(HEADER);
  if (!header) {
    return { ok: false, error: 'The title does not match `<type>(<language>:<target>)[!]: <description>`.' };
  }
  const { type, scope, bang, description } = header.groups;
  if (!TYPES.includes(type)) {
    return { ok: false, error: `Unknown type \`${type}\`. Use one of: ${TYPES.join(', ')}.` };
  }

  let languages = [];
  let targets = [];
  if (scope !== undefined) {
    const parsedScope = scope.match(SCOPE);
    if (!parsedScope) {
      return {
        ok: false,
        error: `Invalid scope \`(${scope})\`. Use \`(<language>:<target>)\`, lowercase, for example `
          + '`(python:core)` or `(dotnet:workflows-declarative)`.',
      };
    }
    languages = parsedScope.groups.languages.split(',');
    targets = parsedScope.groups.targets.split(',');
    const unknown = languages.filter((language) => !Object.hasOwn(LANGUAGE_LABELS, language));
    if (unknown.length > 0) {
      return { ok: false, error: `Unknown language \`${unknown.join(', ')}\`. Use \`python\` or \`dotnet\`.` };
    }
    if (new Set(languages).size !== languages.length || new Set(targets).size !== targets.length) {
      return { ok: false, error: 'The scope lists a language or target more than once.' };
    }
  }

  return { ok: true, type, languages, targets, breaking: Boolean(bang), description };
}

/** True when the title marks a breaking change with `!` or the legacy `[BREAKING]` prefix. */
function isBreakingTitle(title) {
  const trimmed = (title ?? '').trim();
  return BANG.test(trimmed) || LEGACY_BREAKING.test(trimmed);
}

/** Convert a .NET project directory name to its scope name. */
function dotnetPackageName(project) {
  if (project === 'Microsoft.Agents.AI') {
    return 'ai';
  }
  const name = project.startsWith(DOTNET_PREFIX) ? project.slice(DOTNET_PREFIX.length) : project;
  return name.toLowerCase().replace(/\./g, '-');
}

/** Convert a Python package directory name to its scope name. */
function pythonPackageName(directory) {
  return directory.toLowerCase().replace(/_/g, '-');
}

function listDirectories(directory) {
  try {
    return fs.readdirSync(directory, { withFileTypes: true }).filter((entry) => entry.isDirectory())
      .map((entry) => entry.name);
  } catch (error) {
    if (error.code === 'ENOENT') {
      return [];
    }
    throw error;
  }
}

/** Find the known packages in one or more repository checkouts. */
function discoverPackages(roots) {
  const packages = { python: new Set(['meta']), dotnet: new Set() };
  for (const root of roots) {
    const pythonPackages = path.join(root, 'python', 'packages');
    for (const directory of listDirectories(pythonPackages)) {
      if (fs.existsSync(path.join(pythonPackages, directory, 'pyproject.toml'))) {
        packages.python.add(pythonPackageName(directory));
      }
    }
    const dotnetSource = path.join(root, 'dotnet', 'src');
    for (const project of listDirectories(dotnetSource)) {
      if (fs.existsSync(path.join(dotnetSource, project, `${project}.csproj`))) {
        packages.dotnet.add(dotnetPackageName(project));
      }
    }
  }
  return packages;
}

/** Find the package a target names: the longest known package that is the target or a dash-prefix of it. */
function resolveTarget(target, knownPackages) {
  let match = null;
  for (const name of [...knownPackages, ...NON_SHIPPING_TARGETS]) {
    if ((target === name || target.startsWith(`${name}-`)) && (match === null || name.length > match.length)) {
      match = name;
    }
  }
  return match;
}

/**
 * Map a changed file to its language and the targets that cover it.
 * An empty target list means the file counts for the language only.
 */
function classifyFile(file) {
  const parts = file.split('/');
  const [root, area, name] = parts;
  if (root === 'python' && parts.length > 1) {
    if (area === 'packages' && parts.length > 3) {
      return { language: 'python', targets: [pythonPackageName(name)] };
    }
    if (area === 'agent_framework_meta') {
      return { language: 'python', targets: ['meta'] };
    }
    if (area === 'samples' || area === 'tests') {
      return { language: 'python', targets: [area] };
    }
    if (area === 'pyproject.toml' || area === 'uv.lock') {
      return { language: 'python', targets: ['meta', 'tooling'] };
    }
    if (parts.length === 2 && area.endsWith('.md')) {
      return { language: 'python', targets: ['docs'] };
    }
    return { language: 'python', targets: ['tooling'] };
  }
  if (root === 'dotnet' && parts.length > 1) {
    if (area === 'src' && parts.length > 3) {
      if (name === 'Shared' || name === 'LegacySupport') {
        return { language: 'dotnet', targets: [] };
      }
      return { language: 'dotnet', targets: [dotnetPackageName(name)] };
    }
    if (area === 'tests') {
      if (parts.length > 3) {
        let project = name;
        while (DOTNET_TEST_SUFFIX.test(project)) {
          project = project.replace(DOTNET_TEST_SUFFIX, '');
        }
        return { language: 'dotnet', targets: [dotnetPackageName(project), 'tests'] };
      }
      return { language: 'dotnet', targets: ['tests'] };
    }
    if (area === 'samples') {
      return { language: 'dotnet', targets: ['samples'] };
    }
    if (parts.length === 2 && area.endsWith('.md')) {
      return { language: 'dotnet', targets: ['docs'] };
    }
    return { language: 'dotnet', targets: ['tooling'] };
  }
  return null;
}

/** Labels that a title asks for: language labels, `type: <type>`, and `breaking change`. */
function labelsForTitle(title) {
  const parsed = parseTitle(title);
  const labels = [];
  if (parsed.ok) {
    labels.push(...parsed.languages.map((language) => LANGUAGE_LABELS[language]));
    labels.push(`${TYPE_LABEL_PREFIX}${parsed.type}`);
  }
  // Guardrail CE-5: `!` in the title adds the `breaking change` label.
  if (isBreakingTitle(title)) {
    labels.push(BREAKING_CHANGE_LABEL);
  }
  return { parsed, labels };
}

module.exports = {
  BREAKING_CHANGE_LABEL,
  LANGUAGE_LABELS,
  NON_SHIPPING_TARGETS,
  TYPES,
  TYPE_LABEL_PREFIX,
  classifyFile,
  discoverPackages,
  dotnetPackageName,
  isBreakingTitle,
  labelsForTitle,
  parseTitle,
  pythonPackageName,
  resolveTarget,
};
