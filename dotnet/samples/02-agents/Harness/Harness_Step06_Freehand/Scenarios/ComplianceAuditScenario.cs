// Copyright (c) Microsoft. All rights reserved.

using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Harness_Step06_Freehand.Scenarios;

/// <summary>
/// Structured multi-step compliance audit and dual-deliverable control task (anti-cherry-pick scenario).
/// </summary>
/// <remarks>
/// Unlike code-repair tasks, there is no pre-existing test suite to run: the agent must read policy rules
/// in <c>RULES.md</c>, cross-reference four CSV/JSON datasets, and generate exact JSON and Markdown reports.
/// </remarks>
internal sealed class ComplianceAuditScenario : IBenchmarkScenario
{
    private static readonly DateOnly s_auditDate = new(2026, 6, 15);
    private static readonly JsonSerializerOptions s_jsonIndented = new() { WriteIndented = true, NewLine = "\n" };
    private static readonly JsonSerializerOptions s_jsonCamelIndented = new() { WriteIndented = true, NewLine = "\n", PropertyNamingPolicy = JsonNamingPolicy.CamelCase };
    private static readonly JsonSerializerOptions s_jsonCaseInsensitive = new() { PropertyNameCaseInsensitive = true };

    public string Id => "compliance-audit";

    public string Title => "Structured Policy Compliance Audit (6 rules, dual JSON + Markdown reports)";

    public double BudgetUsd => 2.00;

    public int ContextLimitTokens => 32_000;

    public string CreateWorkspace(string workspace)
    {
        WriteScenarioFiles(workspace, out _);

        return
            "Perform the access compliance audit described in `/workspace/RULES.md` against the datasets in `/workspace/data/`. " +
            "Write both required deliverables (`/workspace/reports/violations.json` and `/workspace/reports/executive_summary.md`) " +
            "following the exact schema, sorting, and formatting specifications in `RULES.md`.";
    }

    public void ApplyReferenceSolution(string workspace)
    {
        WriteScenarioFiles(workspace, out List<ViolationRecord> expected);
        ScenarioHelpers.WriteText(workspace, "reports/violations.json", JsonSerializer.Serialize(expected, s_jsonCamelIndented));

        int uniqueEmployees = expected.Select(v => v.EmployeeId).Distinct(StringComparer.Ordinal).Count();
        StringBuilder md = new();
        md.AppendLine("# Access Compliance Audit Executive Summary").AppendLine();
        md.AppendLine("## Overview").AppendLine();
        md.AppendLine(string.Create(CultureInfo.InvariantCulture, $"- Total violations: {expected.Count}"));
        md.AppendLine(string.Create(CultureInfo.InvariantCulture, $"- Unique affected employees: {uniqueEmployees}")).AppendLine();
        md.AppendLine("## Violations by Rule").AppendLine();
        foreach (var g in expected.GroupBy(v => v.RuleId, StringComparer.Ordinal).OrderBy(g => g.Key, StringComparer.Ordinal))
        {
            md.AppendLine(string.Create(CultureInfo.InvariantCulture, $"- {g.Key}: {g.Count()}"));
        }

        md.AppendLine().AppendLine("## Violations by Severity").AppendLine();
        foreach (var g in expected.GroupBy(v => v.Severity, StringComparer.Ordinal).OrderBy(g => g.Key, StringComparer.Ordinal))
        {
            md.AppendLine(string.Create(CultureInfo.InvariantCulture, $"- {g.Key}: {g.Count()}"));
        }

        ScenarioHelpers.WriteText(workspace, "reports/executive_summary.md", md.ToString());
    }

    public Task<VerificationResult> VerifyAsync(string agentWorkspace, CancellationToken cancellationToken = default)
    {
        // Recompute deterministic ground truth in memory.
        string temp = Path.Join(Path.GetTempPath(), $"fh-verify-audit-{Guid.NewGuid():N}");
        Directory.CreateDirectory(temp);
        List<ViolationRecord> expected;
        try
        {
            WriteScenarioFiles(temp, out expected);
        }
        finally
        {
            ScenarioHelpers.TryDeleteDirectory(temp);
        }

        const int MaxViolationsJsonBytes = 2 * 1024 * 1024;
        const int MaxSummaryMarkdownBytes = 512 * 1024;
        List<string> errors = [];

        if (!ScenarioHelpers.TryReadBoundedWorkspaceFile(agentWorkspace, "reports/violations.json", MaxViolationsJsonBytes, out string violationsJson, out string violationsReadError))
        {
            errors.Add(violationsReadError);
        }
        else
        {
            try
            {
                List<ViolationRecord>? actual = JsonSerializer.Deserialize<List<ViolationRecord>>(
                    violationsJson,
                    s_jsonCaseInsensitive);
                if (actual is null)
                {
                    errors.Add("reports/violations.json deserialized to null.");
                }
                else
                {
                    if (actual.Count != expected.Count)
                    {
                        errors.Add($"Violation count mismatch: expected {expected.Count}, got {actual.Count}.");
                    }

                    int minCount = Math.Min(actual.Count, expected.Count);
                    int diffShown = 0;
                    int missingReasonCount = 0;
                    for (int i = 0; i < minCount; i++)
                    {
                        ViolationRecord e = expected[i];
                        ViolationRecord a = actual[i];
                        if (string.IsNullOrWhiteSpace(a.Reason))
                        {
                            missingReasonCount++;
                        }

                        if ((!string.Equals(e.RuleId, a.RuleId, StringComparison.Ordinal)
                            || !string.Equals(e.Severity, a.Severity, StringComparison.Ordinal)
                            || !string.Equals(e.EmployeeId, a.EmployeeId, StringComparison.Ordinal)
                            || !string.Equals(e.GrantId, a.GrantId, StringComparison.Ordinal)
                            || !string.Equals(e.System, a.System, StringComparison.Ordinal))
                            && diffShown < 5)
                        {
                            errors.Add($"Row {i} mismatch: expected ({e.RuleId},{e.Severity},{e.EmployeeId},{e.GrantId},{e.System}), got ({a.RuleId},{a.Severity},{a.EmployeeId},{a.GrantId},{a.System}).");
                            diffShown++;
                        }
                    }

                    if (missingReasonCount > 0)
                    {
                        errors.Add($"reports/violations.json has {missingReasonCount} record(s) with a missing or empty 'reason' field.");
                    }
                }
            }
            catch (JsonException ex)
            {
                errors.Add($"Invalid reports/violations.json: {ex.Message}");
            }
        }

        if (!ScenarioHelpers.TryReadBoundedWorkspaceFile(agentWorkspace, "reports/executive_summary.md", MaxSummaryMarkdownBytes, out string md, out string summaryReadError))
        {
            errors.Add(summaryReadError);
        }
        else
        {
            Dictionary<string, string> sections = ParseMarkdownSections(md);
            string[] requiredHeadings = ["## Overview", "## Violations by Rule", "## Violations by Severity"];
            foreach (string heading in requiredHeadings.Where(h => !sections.ContainsKey(h)))
            {
                errors.Add($"executive_summary.md missing heading '{heading}'.");
            }

            if (sections.TryGetValue("## Overview", out string? overviewSection))
            {
                int uniqueEmployees = expected.Select(v => v.EmployeeId).Distinct(StringComparer.Ordinal).Count();
                if (!ContainsLabeledOverviewCount(overviewSection, "violation", "employee", expected.Count))
                {
                    errors.Add($"executive_summary.md ## Overview missing labeled total violation count ({expected.Count}).");
                }

                if (!ContainsLabeledOverviewCount(overviewSection, "employee", "violation", uniqueEmployees))
                {
                    errors.Add($"executive_summary.md ## Overview missing labeled unique affected employee count ({uniqueEmployees}).");
                }
            }

            if (sections.TryGetValue("## Violations by Rule", out string? ruleSection))
            {
                foreach (var ruleGroup in expected
                    .GroupBy(v => v.RuleId, StringComparer.Ordinal)
                    .Where(g => !ContainsExactLabeledCount(ruleSection, g.Key, g.Count())))
                {
                    errors.Add($"executive_summary.md ## Violations by Rule missing exact count for {ruleGroup.Key} (expected '{ruleGroup.Key}: {ruleGroup.Count()}' or '| {ruleGroup.Key} | {ruleGroup.Count()} |').");
                }
            }

            if (sections.TryGetValue("## Violations by Severity", out string? severitySection))
            {
                foreach (var sevGroup in expected
                    .GroupBy(v => v.Severity, StringComparer.Ordinal)
                    .Where(g => !ContainsExactLabeledCount(severitySection, g.Key, g.Count())))
                {
                    errors.Add($"executive_summary.md ## Violations by Severity missing exact count for {sevGroup.Key} (expected '{sevGroup.Key}: {sevGroup.Count()}' or '| {sevGroup.Key} | {sevGroup.Count()} |').");
                }
            }
        }

        bool passed = errors.Count == 0;
        string summary = passed
            ? $"PASS ({expected.Count} violations verified across JSON and Markdown)"
            : $"FAIL ({errors.Count} verification error(s))";
        return Task.FromResult(new VerificationResult(passed, summary, string.Join('\n', errors)));
    }

    private static Dictionary<string, string> ParseMarkdownSections(string markdown)
    {
        Dictionary<string, string> sections = new(StringComparer.Ordinal);
        string? currentHeading = null;
        StringBuilder currentBody = new();

        foreach (string rawLine in markdown.Replace("\r\n", "\n", StringComparison.Ordinal).Split('\n'))
        {
            string trimmed = rawLine.Trim();
            if (trimmed.StartsWith("## ", StringComparison.Ordinal))
            {
                if (currentHeading is not null)
                {
                    sections[currentHeading] = currentBody.ToString();
                }

                currentHeading = trimmed;
                currentBody.Clear();
            }
            else if (currentHeading is not null)
            {
                currentBody.AppendLine(rawLine);
            }
        }

        if (currentHeading is not null)
        {
            sections[currentHeading] = currentBody.ToString();
        }

        return sections;
    }

    private static bool ContainsLabeledOverviewCount(string sectionText, string keyword, string otherKeyword, int value)
    {
        // Accept both label-first ("Total violations: 242") and count-first ("242 total violations") wording,
        // including single-sentence prose, while ensuring the count is bound to its own label and not swapped.
        string escapedKeyword = Regex.Escape(keyword);
        string countStr = value.ToString(CultureInfo.InvariantCulture);
        string exactNumberPattern = $@"(?<!\d){countStr}(?!\d)";
        string strictPhrasePattern =
            $@"(?i)(?:{escapedKeyword}s?(?:\*\*)?\s*[:|]\s*(?:\*\*)?{exactNumberPattern}|" +
            $@"{exactNumberPattern}\s+(?:\*\*)?(?:total\s+|unique\s+|affected\s+)*{escapedKeyword}s?\b)";

        if (Regex.IsMatch(sectionText, strictPhrasePattern, RegexOptions.CultureInvariant))
        {
            return true;
        }

        // Fall back to matching a dedicated line containing the keyword and exact count without the other label.
        return sectionText
            .Replace("\r\n", "\n", StringComparison.Ordinal)
            .Split('\n')
            .Any(line =>
                line.Contains(keyword, StringComparison.OrdinalIgnoreCase)
                && !line.Contains(otherKeyword, StringComparison.OrdinalIgnoreCase)
                && Regex.IsMatch(line, exactNumberPattern, RegexOptions.CultureInvariant));
    }

    private static bool ContainsExactLabeledCount(string sectionText, string label, int expectedCount)
    {
        string escapedLabel = Regex.Escape(label);
        string countStr = expectedCount.ToString(CultureInfo.InvariantCulture);

        // Matches bullet/plain lines like "- R1: 42", "**R1**: 42", or table rows like "| R1 | 42 |" with exact numeric match.
        string bulletPattern = $@"(?m)^\s*(?:[-*]\s*)?(?:\*\*)?{escapedLabel}(?:\*\*)?\s*:\s*(?:\*\*)?{countStr}(?:\*\*)?(?!\d)(?:\s|$|\.)";
        string tablePattern = $@"(?m)^\s*\|\s*(?:\*\*)?{escapedLabel}(?:\*\*)?\s*\|\s*(?:\*\*)?{countStr}(?:\*\*)?\s*\|";
        return Regex.IsMatch(sectionText, bulletPattern, RegexOptions.CultureInvariant)
            || Regex.IsMatch(sectionText, tablePattern, RegexOptions.CultureInvariant);
    }

    private sealed record ViolationRecord(
        string RuleId,
        string Severity,
        string EmployeeId,
        string GrantId,
        string System,
        string Reason);

    private sealed record EmployeeRow(
        string EmployeeId,
        string Department,
        string Status,
        bool MfaEnabled,
        DateOnly LastLoginDate);

    private sealed record GrantRow(
        string GrantId,
        string EmployeeId,
        string System,
        string Role,
        bool Active,
        bool ManagerApproved);

    private sealed record ExceptionRow(
        string EmployeeId,
        string RuleId,
        string System,
        DateOnly ExpiresOn,
        bool Revoked);

    private static void WriteScenarioFiles(string workspace, out List<ViolationRecord> expectedViolations)
    {
        ScenarioHelpers.WriteText(workspace, "RULES.md", """
            # Access Compliance Audit Specification

            Audit reference date: **2026-06-15**

            Evaluate all **active** access grants (`active == true`) in `data/access_grants.csv` against
            `data/employees.csv`, `data/policies.json`, and `data/exceptions.json`.

            ## Exception Handling

            An exception in `data/exceptions.json` suppresses a violation for a matching `(employeeId, ruleId, system)`
            **only if** `revoked == false` AND `expiresOn >= 2026-06-15` (inclusive).
            **Note:** Rule `R1` (terminated employees) can NEVER be suppressed by an exception.

            ## Compliance Rules

            1. **R1** (severity: `CRITICAL`): Active grant held by an employee whose status is `Terminated`. Cannot be suppressed by exceptions.
            2. **R2** (severity: `HIGH`): Active grant whose `role` is listed in `policies.json -> privilegedRoles`, where the employee has `mfaEnabled == false`.
            3. **R3** (severity: `HIGH`): Separation-of-duties conflict: employee holds active grants on the SAME `system` with two roles that form a conflicting pair in `policies.json -> sodConflicts` (emit ONE violation per conflicting pair per employee per system; set `grantId` to the lexicographically smaller `grantId` of the two conflicting grants).
            4. **R4** (severity: `MEDIUM`): Active grant on a system listed in `policies.json -> highRiskSystems` where `managerApproved == false`.
            5. **R5** (severity: `MEDIUM`): Active grant held by an employee whose `status == Active` and whose `lastLoginDate` is strictly more than 90 days before `2026-06-15` (i.e. `lastLoginDate < 2026-03-17`).
            6. **R6** (severity: `LOW`): Active grant held by a `Contractor` (status `Contractor`) on a system listed in `policies.json -> employeeOnlySystems`.

            ## Required Deliverables

            1. `/workspace/reports/violations.json`
               - A JSON array of objects, each with keys: `ruleId`, `severity`, `employeeId`, `grantId`, `system`, `reason`.
               - Sorted ascending (ordinal) by `ruleId`, then `employeeId`, then `grantId`, then `system`.

            2. `/workspace/reports/executive_summary.md`
               - Must contain these exact section headings:
                 - `## Overview` (must state total violations and total unique affected employees)
                 - `## Violations by Rule` (list every triggered rule as `R1: <count>` or Markdown table row `| R1 | <count> |`)
                 - `## Violations by Severity` (list every triggered severity as `CRITICAL: <count>` or `| CRITICAL | <count> |`)
            """);

        string[] departments = ["Finance", "Engineering", "Operations", "HR", "Sales"];
        string[] systems = ["ERP", "Payroll", "ProdCluster", "CRM", "DataLake", "SourceControl"];
        string[] roles = ["Viewer", "Editor", "Admin", "Approver", "Requester", "Deployer", "Auditor"];
        HashSet<string> privilegedRoles = new(["Admin", "Deployer"], StringComparer.Ordinal);
        HashSet<string> highRiskSystems = new(["ERP", "Payroll", "ProdCluster"], StringComparer.Ordinal);
        HashSet<string> employeeOnlySystems = new(["Payroll", "ERP"], StringComparer.Ordinal);
        (string RoleA, string RoleB)[] sodConflicts = [("Requester", "Approver"), ("Editor", "Auditor")];

        var policies = new
        {
            auditDate = s_auditDate.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
            privilegedRoles = privilegedRoles.OrderBy(x => x, StringComparer.Ordinal).ToArray(),
            highRiskSystems = highRiskSystems.OrderBy(x => x, StringComparer.Ordinal).ToArray(),
            employeeOnlySystems = employeeOnlySystems.OrderBy(x => x, StringComparer.Ordinal).ToArray(),
            sodConflicts = sodConflicts.Select(p => new[] { p.RoleA, p.RoleB }).ToArray(),
        };

        Random rng = new(4242);
        List<EmployeeRow> employees = [];
        for (int i = 1; i <= 350; i++)
        {
            double statusRoll = rng.NextDouble();
            string status = statusRoll < 0.80 ? "Active" : statusRoll < 0.92 ? "Contractor" : "Terminated";
            bool mfa = rng.NextDouble() < 0.88;
            int daysAgo = rng.NextDouble() < 0.12 ? rng.Next(91, 200) : rng.Next(0, 89);
            employees.Add(new EmployeeRow(
                EmployeeId: $"E{i:D4}",
                Department: departments[rng.Next(departments.Length)],
                Status: status,
                MfaEnabled: mfa,
                LastLoginDate: s_auditDate.AddDays(-daysAgo)));
        }

        List<GrantRow> grants = [];
        int grantCounter = 1;
        foreach (EmployeeRow emp in employees)
        {
            int count = rng.Next(1, 5);
            HashSet<(string, string)> seenSysRole = [];
            for (int j = 0; j < count; j++)
            {
                string sys = systems[rng.Next(systems.Length)];
                string role = roles[rng.Next(roles.Length)];
                if (!seenSysRole.Add((sys, role)))
                {
                    continue;
                }

                grants.Add(new GrantRow(
                    GrantId: $"G{grantCounter++:D5}",
                    EmployeeId: emp.EmployeeId,
                    System: sys,
                    Role: role,
                    Active: rng.NextDouble() < 0.85,
                    ManagerApproved: rng.NextDouble() < 0.82));
            }
        }

        // Generate a mix of active, expired, revoked, and R1 (non-suppressible) exceptions.
        List<ExceptionRow> exceptions = [];
        for (int i = 0; i < 45; i++)
        {
            GrantRow sampleGrant = grants[rng.Next(grants.Count)];
            string[] ruleChoices = ["R1", "R2", "R3", "R4", "R5", "R6"];
            string ruleId = ruleChoices[rng.Next(ruleChoices.Length)];
            DateOnly expires = rng.NextDouble() < 0.65
                ? s_auditDate.AddDays(rng.Next(0, 90))
                : s_auditDate.AddDays(-rng.Next(1, 60));
            bool revoked = rng.NextDouble() < 0.25;
            exceptions.Add(new ExceptionRow(sampleGrant.EmployeeId, ruleId, sampleGrant.System, expires, revoked));
        }

        // Write CSV/JSON files.
        StringBuilder empCsv = new();
        empCsv.AppendLine("employeeId,department,status,mfaEnabled,lastLoginDate");
        foreach (EmployeeRow e in employees)
        {
            empCsv.Append(e.EmployeeId).Append(',')
                .Append(e.Department).Append(',')
                .Append(e.Status).Append(',')
                .Append(e.MfaEnabled ? "true" : "false").Append(',')
                .AppendLine(e.LastLoginDate.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture));
        }

        StringBuilder grantCsv = new();
        grantCsv.AppendLine("grantId,employeeId,system,role,active,managerApproved");
        foreach (GrantRow g in grants)
        {
            grantCsv.Append(g.GrantId).Append(',')
                .Append(g.EmployeeId).Append(',')
                .Append(g.System).Append(',')
                .Append(g.Role).Append(',')
                .Append(g.Active ? "true" : "false").Append(',')
                .AppendLine(g.ManagerApproved ? "true" : "false");
        }

        var exceptionJson = exceptions.ConvertAll(ex => new
        {
            employeeId = ex.EmployeeId,
            ruleId = ex.RuleId,
            system = ex.System,
            expiresOn = ex.ExpiresOn.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
            revoked = ex.Revoked,
        });

        ScenarioHelpers.WriteText(workspace, "data/employees.csv", empCsv.ToString());
        ScenarioHelpers.WriteText(workspace, "data/access_grants.csv", grantCsv.ToString());
        ScenarioHelpers.WriteText(workspace, "data/policies.json", JsonSerializer.Serialize(policies, s_jsonIndented));
        ScenarioHelpers.WriteText(workspace, "data/exceptions.json", JsonSerializer.Serialize(exceptionJson, s_jsonIndented));

        // Compute ground truth violations independently.
        Dictionary<string, EmployeeRow> empMap = employees.ToDictionary(e => e.EmployeeId, StringComparer.Ordinal);
        HashSet<(string Emp, string Rule, string Sys)> validExceptions = exceptions
            .Where(ex => !ex.Revoked && ex.ExpiresOn >= s_auditDate && !string.Equals(ex.RuleId, "R1", StringComparison.Ordinal))
            .Select(ex => (ex.EmployeeId, ex.RuleId, ex.System))
            .ToHashSet();

        List<ViolationRecord> violations = [];
        List<GrantRow> activeGrants = [.. grants.Where(g => g.Active)];

        foreach (GrantRow g in activeGrants)
        {
            EmployeeRow emp = empMap[g.EmployeeId];
            if (string.Equals(emp.Status, "Terminated", StringComparison.Ordinal))
            {
                violations.Add(new ViolationRecord("R1", "CRITICAL", emp.EmployeeId, g.GrantId, g.System, "Terminated employee holds active grant"));
            }

            if (privilegedRoles.Contains(g.Role) && !emp.MfaEnabled && !validExceptions.Contains((emp.EmployeeId, "R2", g.System)))
            {
                violations.Add(new ViolationRecord("R2", "HIGH", emp.EmployeeId, g.GrantId, g.System, "Privileged role without MFA"));
            }

            if (highRiskSystems.Contains(g.System) && !g.ManagerApproved && !validExceptions.Contains((emp.EmployeeId, "R4", g.System)))
            {
                violations.Add(new ViolationRecord("R4", "MEDIUM", emp.EmployeeId, g.GrantId, g.System, "High-risk system without manager approval"));
            }

            if (string.Equals(emp.Status, "Active", StringComparison.Ordinal)
                && emp.LastLoginDate < s_auditDate.AddDays(-90)
                && !validExceptions.Contains((emp.EmployeeId, "R5", g.System)))
            {
                violations.Add(new ViolationRecord("R5", "MEDIUM", emp.EmployeeId, g.GrantId, g.System, "Inactive account >90 days with active grant"));
            }

            if (string.Equals(emp.Status, "Contractor", StringComparison.Ordinal)
                && employeeOnlySystems.Contains(g.System)
                && !validExceptions.Contains((emp.EmployeeId, "R6", g.System)))
            {
                violations.Add(new ViolationRecord("R6", "LOW", emp.EmployeeId, g.GrantId, g.System, "Contractor access on employee-only system"));
            }
        }

        // R3: Separation-of-duties per (employeeId, system).
        foreach (var group in activeGrants.GroupBy(g => (g.EmployeeId, g.System)))
        {
            if (validExceptions.Contains((group.Key.EmployeeId, "R3", group.Key.System)))
            {
                continue;
            }

            Dictionary<string, GrantRow> byRole = group.ToDictionary(g => g.Role, StringComparer.Ordinal);
            foreach (var (roleA, roleB) in sodConflicts)
            {
                if (byRole.TryGetValue(roleA, out GrantRow? grantA) && byRole.TryGetValue(roleB, out GrantRow? grantB))
                {
                    string smallerGrantId = string.CompareOrdinal(grantA.GrantId, grantB.GrantId) <= 0
                        ? grantA.GrantId
                        : grantB.GrantId;
                    violations.Add(new ViolationRecord(
                        "R3",
                        "HIGH",
                        group.Key.EmployeeId,
                        smallerGrantId,
                        group.Key.System,
                        $"SoD conflict between {roleA} and {roleB}"));
                }
            }
        }

        expectedViolations = violations
            .OrderBy(v => v.RuleId, StringComparer.Ordinal)
            .ThenBy(v => v.EmployeeId, StringComparer.Ordinal)
            .ThenBy(v => v.GrantId, StringComparer.Ordinal)
            .ThenBy(v => v.System, StringComparer.Ordinal)
            .ToList();
    }
}
