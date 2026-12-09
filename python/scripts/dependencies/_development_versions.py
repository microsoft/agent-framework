# Copyright (c) Microsoft. All rights reserved.
# ruff: file-ignore[suspicious-subprocess-import, subprocess-without-shell-equals-true]

"""Resolve development pins with the workspace's uv index settings."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from scripts._toml import tomllib

logger = logging.getLogger(__name__)


class _MissingArtifacts(RuntimeError):
    def __init__(self, package_name: str, version: Version) -> None:
        self.package_name = package_name
        self.version = version
        super().__init__(f"No eligible compatible artifacts for {package_name}=={version}.")


class VersionSource(Protocol):
    """Provide candidate versions for a dependency."""

    def get(self, requirement: Requirement) -> list[Version]:
        """Return available versions for a requirement."""
        ...


def select_latest_dev_version(versions: list[Version]) -> Version | None:
    """Prefer the latest stable version, falling back to prereleases."""
    stable_versions = [version for version in versions if not version.is_prerelease]
    return max(stable_versions or versions, default=None)


def exact_pin_version(requirement: Requirement) -> Version | None:
    """Return the version from an exact requirement."""
    for specifier in requirement.specifier:
        if specifier.operator not in {"==", "==="} or "*" in specifier.version:
            continue
        try:
            return Version(specifier.version)
        except InvalidVersion:
            return None
    return None


def _minimum_python_version(workspace_root: Path) -> str:
    with (workspace_root / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)["project"]
    specifiers = SpecifierSet(project["requires-python"])
    lower_bounds = [Version(specifier.version) for specifier in specifiers if specifier.operator == ">="]
    if not lower_bounds:
        raise ValueError("The workspace requires-python must have a minimum version.")
    minimum = max(lower_bounds)
    if len(minimum.release) < 2:
        raise ValueError("The workspace minimum Python version must include a minor version.")
    return f"{minimum.release[0]}.{minimum.release[1]}"


def _set_pypi_cutoff(project_file: Path, cutoff: str) -> None:
    text = project_file.read_text()
    pattern = re.compile(r"(?ms)^\[\[tool\.uv\.index\]\][^\n]*\n.*?(?=^\[|\Z)")
    matches = [
        match
        for match in pattern.finditer(text)
        if tomllib.loads(match.group())["tool"]["uv"]["index"][0].get("name") == "pypi"
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected one named PyPI index in {project_file}.")
    match = matches[0]
    block = match.group()
    replacement = f"exclude-newer = {json.dumps(cutoff)}"
    if re.search(r"(?m)^[ \t]*exclude-newer[ \t]*=", block):
        block = re.sub(r"(?m)^[ \t]*exclude-newer[ \t]*=[^\n]*", lambda _: replacement, block, count=1)
    else:
        block = f"{block.rstrip()}\n{replacement}\n\n"
    project_file.write_text(text[: match.start()] + block + text[match.end() :])


def _run_uv(command: list[str], *, cwd: Path) -> str:
    env = os.environ.copy()
    with (cwd / "pyproject.toml").open("rb") as file:
        indexes = tomllib.load(file).get("tool", {}).get("uv", {}).get("index", [])
    pypi_url = next((index.get("url") for index in indexes if index.get("name") == "pypi"), None)
    default_index = env.get("UV_DEFAULT_INDEX") or env.get("UV_INDEX_URL")
    if pypi_url and default_index and default_index.rstrip("/") == pypi_url.rstrip("/"):
        env["UV_DEFAULT_INDEX"] = "pypi"
        env.pop("UV_INDEX_URL", None)
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=False, env=env)
    if result.returncode:
        raise RuntimeError(f"uv failed in {cwd}:\n{result.stderr.strip()}")
    return result.stdout


def _compile_versions(
    workspace_root: Path,
    *,
    group: str,
) -> dict[str, set[Version]]:
    """Resolve requirements with uv and return its universal package versions."""
    command = [
        "uv",
        "pip",
        "compile",
        "--project",
        str(workspace_root),
        "--python-version",
        _minimum_python_version(workspace_root),
        "--universal",
        "--fork-strategy",
        "fewest",
        "--quiet",
        "--format",
        "pylock.toml",
        "--group",
        group,
    ]
    lock_data = tomllib.loads(_run_uv(command, cwd=workspace_root))
    versions: dict[str, set[Version]] = {}
    for package in lock_data.get("packages", []):
        if "version" in package:
            name = str(canonicalize_name(package["name"]))
            version = Version(package["version"])
            if not any(package.get(key) for key in ("wheels", "sdist", "archive", "directory", "git", "vcs")):
                raise _MissingArtifacts(name, version)
            versions.setdefault(name, set()).add(version)
    return versions


def compile_group_versions(
    workspace_root: Path,
    requirements: Sequence[str],
    *,
    cutoff: str | None = None,
) -> dict[str, set[Version]]:
    """Resolve requirements as a project group so uv applies package sources."""
    project_file = workspace_root / "pyproject.toml"
    original = project_file.read_text()
    group = "agent-framework-dev-pin-probe"
    project_data = tomllib.loads(original)
    if group in project_data.get("dependency-groups", {}):
        raise ValueError(f"Reserved dependency group {group!r} already exists.")
    entry = f"{group} = {json.dumps(list(requirements))}\n"
    if "[dependency-groups]" in original:
        updated = original.replace("[dependency-groups]\n", f"[dependency-groups]\n{entry}", 1)
    else:
        updated = original + f"\n[dependency-groups]\n{entry}"
    if updated == original:
        raise ValueError(f"Could not add a temporary dependency group to {project_file}.")
    try:
        project_file.write_text(updated)
        if cutoff:
            _set_pypi_cutoff(project_file, cutoff)
        return _compile_versions(workspace_root, group=group)
    finally:
        project_file.write_text(original)


def validate_workspace(workspace_root: Path, *, cutoff: str | None = None) -> None:
    """Check that the proposed workspace pins can be locked before publishing them."""
    project_file = workspace_root / "pyproject.toml"
    original = project_file.read_text()
    try:
        if cutoff:
            _set_pypi_cutoff(project_file, cutoff)
        _run_uv(["uv", "lock", "--upgrade", "--dry-run"], cwd=workspace_root)
    finally:
        if cutoff:
            project_file.write_text(original)


class DevelopmentVersionCatalog:
    """Resolve and cache development pin candidates using uv."""

    def __init__(self, *, workspace_root: Path, lock_versions: dict[str, list[Version]], source: str) -> None:
        self._workspace_root = workspace_root
        self._lock_versions = lock_versions
        self._source = source
        self._cutoff = os.environ.get("DEPENDENCY_RELEASE_CUTOFF") or os.environ.get("UV_EXCLUDE_NEWER")
        self._cache: dict[str, list[Version]] = {}
        self._lock = threading.Lock()

    @property
    def cutoff(self) -> str | None:
        """Return the optional explicit release cutoff."""
        return self._cutoff

    def get(self, requirement: Requirement | str) -> list[Version]:
        """Return a single uv-eligible version, or none if the result needs multiple pins."""
        parsed_requirement = Requirement(requirement) if isinstance(requirement, str) else requirement
        key = str(parsed_requirement)
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        logger.debug("Selecting an eligible development pin for %s.", parsed_requirement)
        versions = self._fetch(parsed_requirement)
        with self._lock:
            self._cache[key] = versions
        return versions

    @contextmanager
    def _probe_project(self) -> Generator[Path, None, None]:
        with tempfile.TemporaryDirectory(prefix="dev-pin-index-") as directory:
            project_root = Path(directory)
            (project_root / "pyproject.toml").write_text((self._workspace_root / "pyproject.toml").read_text())
            packages = self._workspace_root / "packages"
            if packages.is_dir():
                try:
                    (project_root / "packages").symlink_to(packages, target_is_directory=True)
                except OSError:
                    logger.info("Copying workspace packages because a temporary symlink could not be created.")
                    shutil.copytree(
                        packages,
                        project_root / "packages",
                        ignore=shutil.ignore_patterns(
                            ".git",
                            ".venv",
                            "__pycache__",
                            ".pytest_cache",
                            ".mypy_cache",
                            ".ruff_cache",
                            "node_modules",
                            "dist",
                        ),
                    )
            else:
                (project_root / "packages").mkdir()
            yield project_root

    def _compile(
        self,
        requirement: Requirement,
        project_root: Path,
        *,
        version: Version | None = None,
        before: Version | None = None,
        cutoff: str | None = None,
    ) -> set[Version]:
        package_name = str(canonicalize_name(requirement.name))
        extras = f"[{','.join(sorted(requirement.extras))}]" if requirement.extras else ""
        specifier = f"=={version}" if version is not None else f"<{before}" if before is not None else ""
        marker = f"; {requirement.marker}" if requirement.marker else ""
        probe_requirement = f"{requirement.name}{extras}{specifier}{marker}"
        versions = compile_group_versions(
            project_root,
            [probe_requirement],
            cutoff=cutoff,
        )
        resolved = versions.get(package_name, set())
        if not resolved or (version is not None and resolved != {version}):
            raise RuntimeError(f"uv did not resolve the requested development pin {probe_requirement}.")
        return resolved

    def _eligible_versions(
        self, requirement: Requirement, project_root: Path, *, cutoff: str | None = None
    ) -> set[Version]:
        package_name = str(canonicalize_name(requirement.name))
        before: Version | None = None
        while True:
            try:
                return self._compile(requirement, project_root, before=before, cutoff=cutoff)
            except _MissingArtifacts as exc:
                if exc.package_name != package_name or (before is not None and exc.version >= before):
                    raise
                logger.warning("Skipping %s==%s: no eligible compatible artifact.", package_name, exc.version)
                before = exc.version

    def _locked_candidate(self, requirement: Requirement, project_root: Path) -> Version | None:
        package_name = str(canonicalize_name(requirement.name))
        versions = self._lock_versions.get(package_name, [])
        current = exact_pin_version(requirement)
        upgrades = [version for version in versions if current is None or version > current]
        stable = sorted((version for version in upgrades if not version.is_prerelease), reverse=True)
        candidates = (
            stable if any(not version.is_prerelease for version in versions) else sorted(upgrades, reverse=True)
        )
        last_error: RuntimeError | None = None
        for candidate in candidates:
            try:
                self._compile(requirement, project_root, version=candidate)
                if self._cutoff:
                    self._compile(requirement, project_root, version=candidate, cutoff=self._cutoff)
            except RuntimeError as exc:
                last_error = exc
                continue
            return candidate
        if last_error and current not in versions:
            raise last_error
        if last_error:
            logger.warning("No eligible locked upgrade was found for %s; keeping its current pin.", package_name)
        return None

    def _fetch(self, requirement: Requirement) -> list[Version]:
        package_name = str(canonicalize_name(requirement.name))
        current = exact_pin_version(requirement)
        if self._source == "lock" and not any(
            current is None or version > current for version in self._lock_versions.get(package_name, [])
        ):
            return []

        with self._probe_project() as project_root:
            if self._source == "lock":
                candidate = self._locked_candidate(requirement, project_root)
                return [candidate] if candidate is not None else []

            try:
                versions = self._eligible_versions(requirement, project_root)
            except RuntimeError as exc:
                if not self._lock_versions.get(package_name):
                    raise
                logger.warning(
                    "Could not select a version for %s; validating its lockfile version: %s", package_name, exc
                )
                candidate = self._locked_candidate(requirement, project_root)
                return [candidate] if candidate is not None else []

            if self._cutoff:
                override_versions = self._eligible_versions(requirement, project_root, cutoff=self._cutoff)
                if len(versions) == 1 and len(override_versions) == 1:
                    candidate = min(next(iter(versions)), next(iter(override_versions)))
                    if versions != override_versions and (current is None or candidate > current):
                        self._compile(requirement, project_root, version=candidate)
                        self._compile(requirement, project_root, version=candidate, cutoff=self._cutoff)
                    return [candidate]
                versions.update(override_versions)
            if len(versions) != 1:
                logger.warning(
                    "Skipping %s: uv selected different versions across supported environments.", package_name
                )
                return []
            return list(versions)
