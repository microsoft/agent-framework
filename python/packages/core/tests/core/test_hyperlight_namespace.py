# Copyright (c) Microsoft. All rights reserved.

import importlib
import sys
from types import ModuleType
from typing import Any

import pytest

import agent_framework.hyperlight as hyperlight

_EXPECTED_EXPORTS = (
    "AllowedDomain",
    "AllowedDomainInput",
    "FileMount",
    "FileMountInput",
    "HyperlightCodeActProvider",
    "HyperlightExecuteCodeTool",
)


def test_hyperlight_namespace_dir_lists_lazy_exports() -> None:
    names = dir(hyperlight)
    for expected in _EXPECTED_EXPORTS:
        assert expected in names
    assert set(hyperlight.__all__) == set(_EXPECTED_EXPORTS)


def test_hyperlight_namespace_plain_import_stays_lazy(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_framework

    monkeypatch.delitem(sys.modules, "agent_framework.hyperlight", raising=False)
    monkeypatch.delattr(agent_framework, "hyperlight", raising=False)
    monkeypatch.setitem(sys.modules, "agent_framework_hyperlight", None)

    reimported = importlib.import_module("agent_framework.hyperlight")

    assert set(reimported.__all__) == set(_EXPECTED_EXPORTS)


def test_hyperlight_namespace_wildcard_import_binds_all_exports(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_module = ModuleType("agent_framework_hyperlight")
    sentinels = {name: object() for name in _EXPECTED_EXPORTS}
    for name, sentinel in sentinels.items():
        setattr(fake_module, name, sentinel)
    monkeypatch.setitem(sys.modules, "agent_framework_hyperlight", fake_module)

    namespace: dict[str, Any] = {}
    exec("from agent_framework.hyperlight import *", namespace)

    exported = {key: value for key, value in namespace.items() if key != "__builtins__"}
    assert exported == sentinels


def test_hyperlight_namespace_lazy_loads_known_attribute(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = object()
    fake_module = ModuleType("agent_framework_hyperlight")
    fake_module.HyperlightCodeActProvider = sentinel  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    monkeypatch.setitem(sys.modules, "agent_framework_hyperlight", fake_module)

    assert hyperlight.HyperlightCodeActProvider is sentinel


def test_hyperlight_namespace_unknown_attribute_raises_attribute_error() -> None:
    with pytest.raises(AttributeError, match="Module `hyperlight` has no attribute DoesNotExist."):
        _ = hyperlight.DoesNotExist  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


def test_hyperlight_namespace_missing_package_raises_helpful_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "agent_framework_hyperlight", None)

    with pytest.raises(ModuleNotFoundError, match="agent-framework-hyperlight"):
        _ = hyperlight.HyperlightCodeActProvider
