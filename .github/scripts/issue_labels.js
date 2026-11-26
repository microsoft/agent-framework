// Copyright (c) Microsoft. All rights reserved.

const checkAuthorPermission = require('./check_author_permission.js');

// Labels the planning job may ask the apply job to add.
const ALLOWED_LABELS = new Set(['triage', 'python', '.NET', 'enhancement', 'question']);

// Issue forms format fields as: ### Field Name\n\nValue
function getFormFieldValue(body, fieldName) {
  if (!body) return null;
  const regex = new RegExp(`###\\s*${fieldName}\\s*\\n\\n([^\\n#]+)`, 'i');
  const match = body.match(regex);
  return match ? match[1].trim() : null;
}

/** Work out which labels a new or reopened issue needs. Read-only. */
async function planIssueLabels({ github, context, core }) {
  const body = context.payload.issue.body;
  const title = context.payload.issue.title;
  const labels = [];

  // Only add the triage label if the author does not have write access.
  const { hasWriteAccess } = await checkAuthorPermission({
    github,
    context,
    core,
    issueNumber: context.issue.number,
  });
  if (!hasWriteAccess) {
    labels.push('triage');
  }

  // Check for language from the issue form dropdown first.
  const languageField = getFormFieldValue(body, 'Language');
  let languageLabelAdded = false;
  if (languageField === 'Python') {
    labels.push('python');
    languageLabelAdded = true;
  } else if (languageField === '.NET') {
    labels.push('.NET');
    languageLabelAdded = true;
  }

  // Fall back to keywords in the title or body.
  if (!languageLabelAdded) {
    const mentions = (pattern) => (body != null && pattern.test(body)) || (title != null && pattern.test(title));
    if (mentions(/python/i)) {
      labels.push('python');
    }
    if (mentions(/\.net/i) || mentions(/dotnet/i) || mentions(/C#/i) || mentions(/csharp/i)) {
      labels.push('.NET');
    }
  }

  const issueTypeField = getFormFieldValue(body, 'Type of Issue');
  if (issueTypeField === 'Feature Request') {
    labels.push('enhancement');
  } else if (issueTypeField === 'Question') {
    labels.push('question');
  }

  return labels;
}

/** Add planned labels, accepting only known labels. Returns the labels that are new. */
async function addIssueLabels({ github, context, labels }) {
  const parsed = typeof labels === 'string' ? JSON.parse(labels || '[]') : labels;
  if (!Array.isArray(parsed) || parsed.some(label => !ALLOWED_LABELS.has(label))) {
    throw new Error(`Unexpected labels: ${JSON.stringify(parsed)}`);
  }
  if (parsed.length > 0) {
    await github.rest.issues.addLabels({
      ...context.repo,
      issue_number: context.issue.number,
      labels: parsed,
    });
  }
  // Return only labels that were not already on the issue (for example when it is reopened).
  const existing = new Set((context.payload.issue?.labels ?? []).map(label => label.name));
  return parsed.filter(label => !existing.has(label));
}

module.exports = { planIssueLabels, addIssueLabels, ALLOWED_LABELS };
