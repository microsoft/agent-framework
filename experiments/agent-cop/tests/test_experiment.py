# Copyright (c) Microsoft. All rights reserved.

"""Exercise the advisory Cop rules against representative project fixtures."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COP = os.environ.get("COP_EXE", "cop")


def run_check(arguments: list[str], *fixture: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="agent-cop-fixtures-", dir=ROOT) as temporary:
        fixtures = Path(temporary) / "fixtures"
        shutil.copytree(ROOT / "fixtures", fixtures, ignore=shutil.ignore_patterns(".github"))
        target = fixtures.joinpath(*fixture)
        return subprocess.run(
            [COP, *arguments, "-t", str(target), "-f", "json", "--scope", "full"],
            capture_output=True,
            check=False,
            text=True,
            timeout=120,
        )


def run_rule(rule: str, *fixture: str) -> subprocess.CompletedProcess[str]:
    return run_check([str(ROOT / "checks" / rule)], *fixture)


class ExperimentTests(unittest.TestCase):
    def assert_clean(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), [])

    def assert_findings(self, result: subprocess.CompletedProcess[str], message: str, count: int) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        findings = json.loads(result.stdout)
        self.assertEqual(len(findings), count, result.stdout)
        for finding in findings:
            self.assertIn(message, finding["message"])

    def test_direct_project_and_framework_package_references_are_reported(self) -> None:
        result = run_rule("dotnet-abstractions.cop", "dotnet", "forbidden")
        self.assert_findings(result, "Abstractions must not add project or Agent Framework package references", 4)

    def test_non_including_project_reference_operations_are_allowed(self) -> None:
        self.assert_clean(run_rule("dotnet-abstractions.cop", "dotnet", "allowed"))

    def test_inherited_project_reference_is_currently_missed(self) -> None:
        result = run_rule("dotnet-abstractions.cop", "dotnet", "inherited", "project")
        self.assert_clean(result)

    def test_property_expanded_framework_package_is_currently_missed(self) -> None:
        self.assert_clean(run_rule("dotnet-abstractions.cop", "dotnet", "property"))

    def test_malformed_project_is_not_reported_clean(self) -> None:
        result = run_rule("dotnet-abstractions.cop", "dotnet", "malformed")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Cannot parse XML file", result.stderr)

    def test_required_framework_dependency_is_reported(self) -> None:
        result = run_rule("python-core-dependencies.cop", "python", "required")
        self.assert_findings(result, "Core should not require another Agent Framework distribution", 1)

    def test_normalized_distribution_names_are_reported(self) -> None:
        result = run_rule("python-core-dependencies.cop", "python", "normalized")
        self.assert_findings(result, "Core should not require another Agent Framework distribution", 1)

    def test_unrelated_dependency_is_allowed(self) -> None:
        self.assert_clean(run_rule("python-core-dependencies.cop", "python", "clean"))

    def test_optional_framework_dependency_is_currently_a_false_positive(self) -> None:
        result = run_rule("python-core-dependencies.cop", "python", "optional")
        self.assert_findings(result, "Core should not require another Agent Framework distribution", 1)

    def test_sample_with_readme_is_allowed(self) -> None:
        self.assert_clean(run_rule("dotnet-sample-readmes.cop", "samples", "with-readme"))

    def test_sample_without_readme_is_reported(self) -> None:
        result = run_rule("dotnet-sample-readmes.cop", "samples", "without-readme")
        self.assert_findings(result, "Sample project folder has no README.md", 1)
        self.assertIn("Example.csproj(1):", json.loads(result.stdout)[0]["message"])

    def test_shared_sample_readme_is_currently_a_false_positive(self) -> None:
        result = run_rule("dotnet-sample-readmes.cop", "samples", "shared-readme")
        self.assert_findings(result, "Sample project folder has no README.md", 1)

    def test_python_type_ignore_currently_breaks_source_analysis(self) -> None:
        result = run_check(["run", "python-checks", "-c", "bare-except-clauses"], "python", "type-ignore")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("TypeIgnore", result.stderr)
        self.assertIn("col_offset", result.stderr)

    def test_builtin_bare_except_reports_seeded_violation(self) -> None:
        result = run_check(["run", "python-checks", "-c", "bare-except-clauses"], "python", "bare-except")
        self.assert_findings(result, "Do not use bare except", 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
