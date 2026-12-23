# Copyright (c) Microsoft. All rights reserved.

"""Refresh development dependency and on-demand tool pins."""

from __future__ import annotations

import argparse
import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from rich import print

from scripts._toml import tomllib
from scripts.dependencies._dependency_bounds_upper_impl import (
    _apply_package_replacements,
    _collect_development_pin_replacements,
    _load_lock_versions,
)
from scripts.dependencies._development_versions import (
    DevelopmentVersionCatalog,
    VersionSource,
    compile_group_versions,
    exact_pin_version,
    select_latest_dev_version,
    validate_workspace,
)
from scripts.task_runner import discover_projects
from scripts.tool_requirements import REQUIREMENTS_ROOT, load_requirement_file

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkspaceProject:
    """Workspace project metadata used for development dependency pin refresh."""

    name: str
    project_path: str
    pyproject_path: str
    pyproject_file: Path


def _collect_tool_requirement_replacements(
    requirements_file: Path,
    *,
    catalog: VersionSource,
) -> dict[str, str]:
    """Return exact tool-pin updates for one requirements file."""
    requirements = [
        line
        for raw_line in requirements_file.read_text().splitlines()
        if (line := raw_line.strip()) and not line.startswith(("#", "-r ", "--requirement "))
    ]
    return _collect_requirement_replacements(requirements, catalog=catalog)


def _collect_requirement_replacements(
    requirements: list[str],
    *,
    catalog: VersionSource,
) -> dict[str, str]:
    """Return latest-version replacements for exact requirements."""
    replacements: dict[str, str] = {}
    for requirement in requirements:
        try:
            parsed_requirement = Requirement(requirement)
        except InvalidRequirement:
            continue
        if parsed_requirement.url is not None:
            continue

        current_version = exact_pin_version(parsed_requirement)
        if current_version is None:
            continue
        latest_version = select_latest_dev_version(catalog.get(parsed_requirement))
        if latest_version is None or latest_version <= current_version:
            continue

        extras = f"[{','.join(sorted(parsed_requirement.extras))}]" if parsed_requirement.extras else ""
        marker = f"; {parsed_requirement.marker}" if parsed_requirement.marker else ""
        replacements[requirement] = f"{parsed_requirement.name}{extras}=={latest_version}{marker}"
    return replacements


def _apply_tool_requirement_replacements(requirements_file: Path, replacements: dict[str, str]) -> None:
    """Apply exact requirement replacements while preserving file layout."""
    lines = requirements_file.read_text().splitlines(keepends=True)
    updated_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        replacement = replacements.get(stripped)
        if replacement is None:
            updated_lines.append(line)
            continue
        newline = "\n" if line.endswith("\n") else ""
        updated_lines.append(f"{replacement}{newline}")
    requirements_file.write_text("".join(updated_lines))


def _read_project_name(pyproject_file: Path) -> str:
    """Return the normalized project name declared in a pyproject file."""
    with pyproject_file.open("rb") as f:
        data = tomllib.load(f)

    project = data.get("project", {}) or {}
    project_name = str(project.get("name", "")).strip()
    return project_name or pyproject_file.parent.name


def _discover_workspace_projects(workspace_root: Path) -> list[WorkspaceProject]:
    """Return the root project plus all package projects in the workspace."""
    workspace_pyproject = workspace_root / "pyproject.toml"
    projects = [
        WorkspaceProject(
            name=_read_project_name(workspace_pyproject),
            project_path=".",
            pyproject_path="pyproject.toml",
            pyproject_file=workspace_pyproject,
        )
    ]

    # The root project carries the repo-wide dev toolchain pins, while package pyprojects may
    # carry package-specific development groups. Refresh both surfaces in one pass so the
    # workspace stays internally consistent after a tooling bump.
    # Reuse the shared workspace discovery logic so this script stays aligned with the rest
    # of the repo-level task runners when packages are added or moved.
    for project in sorted(discover_projects(workspace_pyproject), key=lambda value: str(value)):
        pyproject_file = workspace_root / project / "pyproject.toml"
        if not pyproject_file.exists():
            continue

        projects.append(
            WorkspaceProject(
                name=_read_project_name(pyproject_file),
                project_path=str(project),
                pyproject_path=str(project / "pyproject.toml"),
                pyproject_file=pyproject_file,
            )
        )

    return projects


def _normalize_filter(value: str) -> str:
    """Normalize a package filter for matching project names and paths."""
    normalized = value.strip().strip("/").lower()
    return normalized or "."


def _select_projects(projects: list[WorkspaceProject], package_filters: list[str] | None) -> list[WorkspaceProject]:
    """Filter workspace projects by package name or workspace path if requested."""
    if not package_filters:
        return projects

    normalized_filters = {_normalize_filter(value) for value in package_filters if value.strip()}
    selected: list[WorkspaceProject] = []
    for project in projects:
        normalized_path = _normalize_filter(project.project_path)
        candidates = {project.name.lower(), normalized_path}
        if normalized_path != ".":
            candidates.add(f"./{normalized_path}")

        if candidates & normalized_filters:
            selected.append(project)

    return selected


def _validate_updates(
    workspace_root: Path,
    project_updates: list[tuple[WorkspaceProject, dict[str, str]]],
    tool_updates: list[tuple[Path, dict[str, str]]],
    *,
    cutoff: str | None,
) -> None:
    with tempfile.TemporaryDirectory(prefix="dev-pin-validation-") as directory:
        temp_workspace = Path(directory) / workspace_root.name
        shutil.copytree(
            workspace_root,
            temp_workspace,
            ignore=shutil.ignore_patterns(
                ".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", "dist"
            ),
        )
        for project, replacements in project_updates:
            _apply_package_replacements(temp_workspace / project.pyproject_path, replacements)
        for path, replacements in tool_updates:
            _apply_tool_requirement_replacements(temp_workspace / path.relative_to(workspace_root), replacements)

        validate_workspace(temp_workspace)
        if cutoff:
            validate_workspace(temp_workspace, cutoff=cutoff)

        if tool_updates:
            for active_cutoff in (None, cutoff) if cutoff else (None,):
                for path in sorted((temp_workspace / "tooling").glob("requirements-*.txt")):
                    requirements = load_requirement_file(path)
                    versions = compile_group_versions(temp_workspace, requirements, cutoff=active_cutoff)
                    for original_path, replacements in tool_updates:
                        if path.name != original_path.name:
                            continue
                        for replacement in replacements.values():
                            requirement = Requirement(replacement)
                            expected = exact_pin_version(requirement)
                            name = str(canonicalize_name(requirement.name))
                            if expected is None or expected not in versions.get(name, set()):
                                raise RuntimeError(f"uv did not resolve the proposed tool pin {replacement}.")


def main() -> None:
    """Refresh exact development and tool dependency pins."""
    parser = argparse.ArgumentParser(
        description=(
            "Refresh development dependency pins and on-demand tool requirement files. "
            "By default, resolves versions from the configured uv indexes and validates any lockfile fallback."
        )
    )
    parser.add_argument(
        "--packages",
        nargs="*",
        default=None,
        help="Optional project filters by workspace path (for example packages/core) or package name.",
    )
    parser.add_argument(
        "--version-source",
        choices=["pypi", "lock"],
        default="pypi",
        help="Use configured uv indexes or select versions from uv.lock.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned replacements without updating files.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show debug logging.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")

    workspace_root = Path(__file__).resolve().parents[2]
    lock_versions = _load_lock_versions(workspace_root)
    catalog = DevelopmentVersionCatalog(
        workspace_root=workspace_root,
        lock_versions=lock_versions,
        source=args.version_source,
    )

    selected_projects = _select_projects(
        _discover_workspace_projects(workspace_root),
        package_filters=args.packages,
    )
    logger.debug(
        "Selected projects for development dependency refresh: %s",
        [project.pyproject_path for project in selected_projects],
    )
    if not selected_projects:
        filters = ", ".join(args.packages or [])
        raise SystemExit(f"No matching workspace projects found for: {filters}")

    project_updates: list[tuple[WorkspaceProject, dict[str, str]]] = []
    for project in selected_projects:
        replacements = _collect_development_pin_replacements(project.pyproject_file, catalog=catalog)
        if replacements:
            project_updates.append((project, replacements))

    tool_updates: list[tuple[Path, dict[str, str]]] = []
    for requirements_file in sorted(REQUIREMENTS_ROOT.glob("requirements-*.txt")):
        replacements = _collect_tool_requirement_replacements(requirements_file, catalog=catalog)
        if replacements:
            tool_updates.append((requirements_file, replacements))

    if not project_updates and not tool_updates:
        print("[green]No development dependency or tool pin updates were needed.[/green]")
        return

    _validate_updates(workspace_root, project_updates, tool_updates, cutoff=catalog.cutoff)
    for project, replacements in project_updates:
        if args.dry_run:
            print(f"[yellow]Planned updates for {project.pyproject_path}[/yellow]")
            for original, replacement in replacements.items():
                print(f"  - {original} -> {replacement}")
        else:
            _apply_package_replacements(project.pyproject_file, replacements)
            print(
                f"[green]Updated {project.pyproject_path}[/green] "
                f"({project.name}) with {len(replacements)} development dependency pin refresh(es)."
            )
    for requirements_file, replacements in tool_updates:
        relative_path = requirements_file.relative_to(workspace_root)
        if args.dry_run:
            print(f"[yellow]Planned updates for {relative_path}[/yellow]")
            for original, replacement in replacements.items():
                print(f"  - {original} -> {replacement}")
        else:
            _apply_tool_requirement_replacements(requirements_file, replacements)
            print(f"[green]Updated {relative_path}[/green] with {len(replacements)} on-demand tool pin refresh(es).")

    updated_sources = len(project_updates) + len(tool_updates)
    updated_requirements = sum(len(replacements) for _, replacements in [*project_updates, *tool_updates])
    action = "Would update" if args.dry_run else "Updated"
    print(
        f"[green]{action} {updated_requirements} development dependency and tool pin(s) "
        f"across {updated_sources} source file(s).[/green]"
    )


if __name__ == "__main__":
    main()
