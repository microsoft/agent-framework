# Copyright (c) Microsoft. All rights reserved.
# ruff: file-ignore[implicit-namespace-package] - standalone experiment script, not an importable package.

r"""Run Cop's built-in packages and the MAF rule programs against a clean Agent Framework snapshot.

The MAF programs under ``rules/`` are read from this checkout, so they can be evaluated
against any exported commit. The snapshot is exported with ``git archive`` into a
temporary directory under this experiment, so Cop never writes into the working
checkout. Two Cop defects are worked around so the Python packages can complete:

* ``# type: ignore`` comments crash Cop's Python worker, so the marker is rewritten to
  ``# type- ignore`` in the copy. Line numbers are preserved.
* Source containing lone UTF-16 surrogate escapes (for example ``"\ud800"``) crashes
  Cop's JSON bridge, so those files are removed from the copy and listed as unscanned.
"""

import argparse
import collections
import json
import os
import re
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs git and the Cop executable chosen by the caller
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPOSITORY = ROOT.parent.parent
RULES = ROOT / "rules"
# Name -> (built-in package name or .cop program path, target inside the snapshot).
PACKAGES: dict[str, tuple[str | Path, str]] = {
    "csharp-checks": ("csharp-checks", "dotnet/src"),
    "csharp-library-checks": ("csharp-library-checks", "dotnet/src"),
    "python-checks": ("python-checks", "python/packages"),
    "python-library-checks": ("python-library-checks", "python/packages"),
    "maf-csharp-profile": (RULES / "csharp-profile" / "maf-csharp-profile.cop", "dotnet/src"),
    "maf-csharp-rules": (RULES / "csharp-rules" / "maf-csharp-rules.cop", "dotnet"),
    "maf-python-rules": (RULES / "python-rules" / "maf-python-rules.cop", "python/packages"),
}
FINDING = re.compile(r"^(?P<path>.+?)\((?P<line>\d+)\): \w+: (?P<text>.*?)(?: \[(?P<rule>[^\]]+)\])?$")
TYPE_IGNORE = re.compile(r"#(\s*)type:(\s*)ignore")
LONE_SURROGATE = re.compile(r"(?<!\\)\\u[dD][89a-fA-F][0-9a-fA-F]{2}")


def _export_snapshot(commit: str, destination: Path) -> None:
    archive = destination.with_suffix(".zip")
    subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed git arguments
        ["git", "-C", str(REPOSITORY), "archive", "--format=zip", "-o", str(archive), commit],  # ruff: ignore[start-process-with-partial-path]
        check=True,
    )
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(destination)
    archive.unlink()


def _prepare_python(snapshot: Path) -> list[str]:
    unscanned = []
    for source in sorted((snapshot / "python/packages").rglob("*.py*")):
        if source.suffix not in {".py", ".pyi"}:
            continue
        text = source.read_text(encoding="utf-8")
        if LONE_SURROGATE.search(text):
            unscanned.append(source.relative_to(snapshot).as_posix())
            source.unlink()
            continue
        rewritten = TYPE_IGNORE.sub(r"#\1type-\2ignore", text)
        if rewritten != text:
            source.write_text(rewritten, encoding="utf-8", newline="")
    return unscanned


def _area(path: str) -> str:
    if re.search(r"(^|/)tests?/|(^|/)test_", path):
        return "tests"
    if re.search(r"(^|/)(samples|getting_started)/", path):
        return "samples"
    return "production"


def _analysis_errors(stderr: str) -> int:
    match = re.search(r"(\d+) source analysis error", stderr)
    return int(match[1]) if match else 0


def _summarize(findings: list[dict[str, str]]) -> dict[str, dict[str, int]]:
    rules: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for finding in findings:
        match = FINDING.match(finding["message"])
        if not match:
            rules["(unparsed)"]["production"] += 1
            continue
        rule = match["rule"] or "(unlabeled)"
        rules[rule][_area(match["path"].replace("\\", "/"))] += 1
    return {rule: dict(counts) for rule, counts in sorted(rules.items(), key=lambda item: -item[1].total())}


def main() -> None:
    """Export the snapshot, run each Cop package, and write raw findings plus a rule summary."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output", type=Path, help="directory that receives JSON findings and summary.json")
    parser.add_argument("--commit", default="HEAD", help="commit to export (default: HEAD)")
    parser.add_argument("--cop", default=os.environ.get("COP_EXE", "cop"), help="Cop executable")
    parser.add_argument(
        "--package",
        action="append",
        choices=list(PACKAGES),
        help="package or MAF program to run; repeat to select several (default: all)",
    )
    arguments = parser.parse_args()
    selected = arguments.package or list(PACKAGES)
    arguments.output.mkdir(parents=True, exist_ok=True)

    packages: dict[str, dict[str, object]] = {}
    summary: dict[str, object] = {"commit": arguments.commit, "packages": packages}
    with tempfile.TemporaryDirectory(prefix="agent-cop-scan-", dir=ROOT) as temporary:
        snapshot = Path(temporary) / "snapshot"
        _export_snapshot(arguments.commit, snapshot)
        summary["python_unscanned"] = _prepare_python(snapshot)
        for package in selected:
            program, target = PACKAGES[package]
            started = time.perf_counter()
            result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - arguments are fixed package names and caller paths
                [arguments.cop, "run", str(program), "-t", str(snapshot / target), "-f", "json"],
                capture_output=True,
                check=False,
                text=True,
                encoding="utf-8",
                timeout=1800,
            )
            elapsed = round(time.perf_counter() - started, 1)
            (arguments.output / f"{package}.json").write_text(result.stdout, encoding="utf-8")
            (arguments.output / f"{package}.stderr.txt").write_text(result.stderr, encoding="utf-8")
            findings = json.loads(result.stdout) if result.returncode in {0, 1} and result.stdout.strip() else []
            packages[package] = {
                "target": target,
                "exit_code": result.returncode,
                "seconds": elapsed,
                "findings": len(findings),
                "source_analysis_errors": _analysis_errors(result.stderr),
                "rules": _summarize(findings),
            }
            print(f"{package}: exit {result.returncode}, {len(findings)} findings, {elapsed}s")  # ruff: ignore[print]
    (arguments.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    failed = [name for name, result in packages.items() if result["exit_code"] not in {0, 1}]
    if failed:
        # Cop exits 1 for findings and 2 for errors; report errors instead of hiding them in summary.json.
        print(f"WARNING: Cop errored for {', '.join(failed)}; see the matching .stderr.txt files.")  # ruff: ignore[print]


if __name__ == "__main__":
    main()
