# Copyright (c) Microsoft. All rights reserved.

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

from scripts.dependencies import upgrade_dev_dependencies
from scripts.dependencies._dependency_bounds_upper_impl import _collect_development_pin_replacements
from scripts.dependencies._development_versions import DevelopmentVersionCatalog
from scripts.dependencies.upgrade_dev_dependencies import (
    _apply_tool_requirement_replacements,
    _collect_tool_requirement_replacements,
)


class _VersionCatalog:
    def __init__(self, versions: dict[str, list[str]]) -> None:
        self._versions = versions

    def get(self, requirement: Requirement | str) -> list[Version]:
        name = requirement.name if isinstance(requirement, Requirement) else requirement
        return [Version(version) for version in self._versions.get(name.lower(), [])]


def test_collect_tool_requirement_replacements_preserves_extras_and_markers(tmp_path: Path) -> None:
    requirements_file = tmp_path / "testing.txt"
    requirements_file.write_text('# Test tools\npytest==9.1.1\npytest-xdist[psutil]==3.8.0; python_version >= "3.11"\n')
    catalog = _VersionCatalog({
        "pytest": ["9.1.1", "9.2.0"],
        "pytest-xdist": ["3.8.0", "3.9.0"],
    })

    replacements = _collect_tool_requirement_replacements(requirements_file, catalog=catalog)

    assert replacements == {
        "pytest==9.1.1": "pytest==9.2.0",
        'pytest-xdist[psutil]==3.8.0; python_version >= "3.11"': (
            'pytest-xdist[psutil]==3.9.0; python_version >= "3.11"'
        ),
    }


def test_collect_development_pins_filters_before_resolving(tmp_path: Path) -> None:
    pyproject_file = tmp_path / "pyproject.toml"
    pyproject_file.write_text(
        """
[project]
name = "test-project"
version = "1.0.0"

[dependency-groups]
dev = [
    "mcp>=1.0",
    "uv==0.12.23",
    "opentelemetry-sdk==1.32.0",
    "azure-monitor-opentelemetry==1.6.0",
    "poethepoet==0.48.0",
]
"""
    )
    catalog = Mock()
    catalog.get.return_value = [Version("0.48.0"), Version("0.49.0")]

    replacements = _collect_development_pin_replacements(pyproject_file, catalog=catalog)

    assert replacements == {"poethepoet==0.48.0": "poethepoet==0.49.0"}
    assert catalog.get.call_args_list == [
        call(Requirement("azure-monitor-opentelemetry==1.6.0")),
        call(Requirement("poethepoet==0.48.0")),
    ]


def test_apply_tool_requirement_replacements_preserves_includes_and_comments(tmp_path: Path) -> None:
    requirements_file = tmp_path / "all.txt"
    requirements_file.write_text("# Shared tools\n-r runtime.txt\nruff==0.16.10\n")

    _apply_tool_requirement_replacements(requirements_file, {"ruff==0.16.10": "ruff==0.17.0"})

    assert requirements_file.read_text() == "# Shared tools\n-r runtime.txt\nruff==0.17.0\n"


def test_catalog_uses_pypi_cutoff(dev_pin_workspace: tuple[Path, str]) -> None:
    workspace, _ = dev_pin_workspace
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("fixture-package==1.0.0")) == [Version("1.5.0")]


@pytest.mark.parametrize("variable", ["UV_DEFAULT_INDEX", "UV_INDEX_URL"])
def test_catalog_keeps_cutoff_when_pypi_is_selected_explicitly(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    workspace, base_url = dev_pin_workspace
    monkeypatch.setenv(variable, f"{base_url}/pypi")
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("fixture-package==1.0.0")) == [Version("1.5.0")]


def test_catalog_works_when_symlinks_are_unavailable(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, _ = dev_pin_workspace
    (workspace / "packages").mkdir()
    symlink = Mock(side_effect=OSError("symlinks are unavailable"))
    monkeypatch.setattr(Path, "symlink_to", symlink)
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("fixture-package==1.0.0")) == [Version("1.5.0")]
    assert symlink.call_count == 1


def test_catalog_does_not_apply_pypi_cutoff_to_proxy(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, base_url = dev_pin_workspace
    monkeypatch.setenv("UV_DEFAULT_INDEX", f"{base_url}/proxy")
    monkeypatch.setenv("DEPENDENCY_RELEASE_CUTOFF", "20 days")
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("fixture-package==1.0.0")) == [Version("2.0.0")]


def test_catalog_honors_global_uv_cutoff_for_proxy(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, base_url = dev_pin_workspace
    monkeypatch.setenv("UV_DEFAULT_INDEX", f"{base_url}/proxy")
    monkeypatch.setenv("UV_EXCLUDE_NEWER", "20 days")
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("fixture-package==1.0.0")) == [Version("1.0.0")]


def test_catalog_respects_explicit_package_source(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, base_url = dev_pin_workspace
    monkeypatch.setenv("DEPENDENCY_RELEASE_CUTOFF", "20 days")
    project = workspace / "pyproject.toml"
    project.write_text(
        project.read_text()
        + f"""
[tool.uv.sources]
fixture-package = {{ index = "private" }}

[[tool.uv.index]]
name = "private"
url = "{base_url}/proxy"
explicit = true
"""
    )
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("fixture-package==1.0.0")) == [Version("2.0.0")]


def test_catalog_preserves_requirement_marker_and_extras(dev_pin_workspace: tuple[Path, str]) -> None:
    workspace, _ = dev_pin_workspace
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement('split-package==1.0.0; python_version >= "3.12"')) == [Version("2.0.0")]
    assert catalog.get(Requirement("fixture-package[special]==1.0.0")) == [Version("1.0.0")]


def test_catalog_requires_an_old_enough_compatible_artifact(dev_pin_workspace: tuple[Path, str]) -> None:
    workspace, _ = dev_pin_workspace
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    requirement = Requirement('artifact-package==0.5.0; sys_platform == "darwin"')
    assert catalog.get(requirement) == [Version("1.0.0")]


def test_catalog_can_validate_a_prerelease_candidate(dev_pin_workspace: tuple[Path, str]) -> None:
    workspace, _ = dev_pin_workspace
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("preview-package==0.5.0")) == [Version("1.0.0b1")]


@pytest.mark.parametrize("variable", ["DEPENDENCY_RELEASE_CUTOFF", "UV_EXCLUDE_NEWER"])
def test_catalog_respects_stricter_cutoff(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    workspace, _ = dev_pin_workspace
    cutoff = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    monkeypatch.setenv(variable, cutoff)
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("fixture-package==1.0.0")) == [Version("1.0.0")]


def test_catalog_keeps_pypi_cutoff_when_override_is_less_restrictive(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, _ = dev_pin_workspace
    monkeypatch.setenv("DEPENDENCY_RELEASE_CUTOFF", "12 hours")
    catalog = DevelopmentVersionCatalog(workspace_root=workspace, lock_versions={}, source="pypi")

    assert catalog.get(Requirement("fixture-package==1.0.0")) == [Version("1.5.0")]


def test_lock_source_only_selects_eligible_locked_versions(dev_pin_workspace: tuple[Path, str]) -> None:
    workspace, _ = dev_pin_workspace
    catalog = DevelopmentVersionCatalog(
        workspace_root=workspace,
        lock_versions={"fixture-package": [Version("1.0.0")]},
        source="lock",
    )
    assert catalog.get(Requirement("fixture-package==0.5.0")) == [Version("1.0.0")]

    too_new = DevelopmentVersionCatalog(
        workspace_root=workspace,
        lock_versions={"fixture-package": [Version("2.0.0")]},
        source="lock",
    )
    with pytest.raises(RuntimeError, match="uv failed"):
        too_new.get(Requirement("fixture-package==1.0.0"))

    mixed = DevelopmentVersionCatalog(
        workspace_root=workspace,
        lock_versions={"fixture-package": [Version("1.0.0"), Version("2.0.0")]},
        source="lock",
    )
    assert mixed.get(Requirement("fixture-package==0.5.0")) == [Version("1.0.0")]


def test_updater_validates_before_writing_files(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, _ = dev_pin_workspace
    project_file = workspace / "pyproject.toml"
    project_file.write_text(
        project_file.read_text().replace(
            'dev = ["fixture-package==1.0.0"]',
            'dev = ["fixture-package==1.0.0", "fixture-package<1.5"]',
        )
    )
    tool_file = workspace / "tooling" / "requirements-quality.txt"
    tool_file.write_text("fixture-package==1.0.0\n")
    original_project = project_file.read_text()
    original_tool = tool_file.read_text()
    monkeypatch.setattr(upgrade_dev_dependencies, "__file__", str(workspace / "scripts/dependencies/upgrade.py"))
    monkeypatch.setattr(upgrade_dev_dependencies, "REQUIREMENTS_ROOT", tool_file.parent)
    monkeypatch.setattr(sys, "argv", ["upgrade-dev-dependencies"])

    with pytest.raises(RuntimeError, match="uv failed"):
        upgrade_dev_dependencies.main()

    assert project_file.read_text() == original_project
    assert tool_file.read_text() == original_tool


def test_updater_writes_eligible_project_and_tool_pins(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, _ = dev_pin_workspace
    project_file = workspace / "pyproject.toml"
    tool_file = workspace / "tooling" / "requirements-quality.txt"
    tool_file.write_text("fixture-package==1.0.0\n")
    monkeypatch.setattr(upgrade_dev_dependencies, "__file__", str(workspace / "scripts/dependencies/upgrade.py"))
    monkeypatch.setattr(upgrade_dev_dependencies, "REQUIREMENTS_ROOT", tool_file.parent)
    monkeypatch.setattr(sys, "argv", ["upgrade-dev-dependencies"])

    upgrade_dev_dependencies.main()

    assert '"fixture-package==1.5.0"' in project_file.read_text()
    assert tool_file.read_text() == "fixture-package==1.5.0\n"


def test_updater_validates_marker_specific_tool_pins(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, _ = dev_pin_workspace
    tool_file = workspace / "tooling" / "requirements-typing.txt"
    tool_file.write_text(
        'split-package==1.0.0; python_version < "3.12"\nsplit-package==1.0.0; python_version >= "3.12"\n'
    )
    monkeypatch.setattr(upgrade_dev_dependencies, "__file__", str(workspace / "scripts/dependencies/upgrade.py"))
    monkeypatch.setattr(upgrade_dev_dependencies, "REQUIREMENTS_ROOT", tool_file.parent)
    monkeypatch.setattr(sys, "argv", ["upgrade-dev-dependencies"])

    upgrade_dev_dependencies.main()

    assert tool_file.read_text() == (
        'split-package==1.0.0; python_version < "3.12"\nsplit-package==2.0.0; python_version >= "3.12"\n'
    )


def test_updater_validates_tool_pins_against_their_configured_source(
    dev_pin_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, base_url = dev_pin_workspace
    project = workspace / "pyproject.toml"
    project.write_text(
        project.read_text()
        + f"""
[tool.uv.sources]
fixture-package = {{ index = "private" }}

[[tool.uv.index]]
name = "private"
url = "{base_url}/proxy"
explicit = true
"""
    )
    tool_file = workspace / "tooling" / "requirements-quality.txt"
    tool_file.write_text("fixture-package==1.0.0\n")
    monkeypatch.setattr(upgrade_dev_dependencies, "__file__", str(workspace / "scripts/dependencies/upgrade.py"))
    monkeypatch.setattr(upgrade_dev_dependencies, "REQUIREMENTS_ROOT", tool_file.parent)
    monkeypatch.setattr(sys, "argv", ["upgrade-dev-dependencies"])

    upgrade_dev_dependencies.main()

    assert '"fixture-package==2.0.0"' in project.read_text()
    assert tool_file.read_text() == "fixture-package==2.0.0\n"
