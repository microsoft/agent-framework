# Copyright (c) Microsoft. All rights reserved.

"""Optional features must not enter another environment's lock through Lab metadata."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("environment", "excluded"),
    [
        ("default", {"agentlightning", "litellm", "orjson", "pyarrow", "tau2"}),
        ("gaia", {"agentlightning", "litellm", "orjson", "tau2"}),
        ("lightning", {"pyarrow", "tau2"}),
        ("tau2", {"agentlightning", "orjson", "pyarrow"}),
    ],
)
def test_feature_locks_are_independent(environment: str, excluded: set[str]) -> None:
    lock = Path(__file__).parents[3] / "environments" / environment / "uv.lock"
    with lock.open("rb") as stream:
        packages = {package["name"] for package in tomllib.load(stream)["package"]}
    assert "agent-framework-lab" in packages
    assert not packages & excluded
