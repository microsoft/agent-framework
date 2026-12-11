# Copyright (c) Microsoft. All rights reserved.

"""Feature imports must explain missing extras without masking broken installations."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("namespace", ["agent_framework_lab_", "agent_framework.lab."])
@pytest.mark.parametrize(
    ("feature", "dependency"),
    [("gaia", "tqdm"), ("lightning", "agentlightning"), ("tau2", "numpy")],
)
def test_missing_extra_has_install_command(namespace: str, feature: str, dependency: str) -> None:
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("import_probe.py")), namespace + feature, dependency, dependency],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert f"uv pip install 'agent-framework-lab[{feature}]'" in result.stderr
    assert dependency in result.stderr


@pytest.mark.parametrize("namespace", ["agent_framework_lab_", "agent_framework.lab."])
def test_missing_tau2_explains_pinned_source_install(namespace: str) -> None:
    # Stub only the other direct Tau2 dependencies so the base environment reaches the tau2 import.
    code = (
        "import sys, types; "
        "sys.modules['numpy'] = types.ModuleType('numpy'); "
        "loguru = types.ModuleType('loguru'); loguru.logger = None; sys.modules['loguru'] = loguru; "
        f"import {namespace}tau2"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "uv sync --project python/packages/lab/environments/tau2" in result.stderr


def test_broken_transitive_dependency_is_not_reported_as_missing_extra() -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("import_probe.py")),
            "agent_framework_lab_lightning",
            "agentlightning",
            "broken_transitive_dependency",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "ModuleNotFoundError: No module named 'broken_transitive_dependency'" in result.stderr
    assert "uv pip install" not in result.stderr
