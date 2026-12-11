# Copyright (c) Microsoft. All rights reserved.

"""Run Lab import probes in a fresh interpreter, without reusing imported modules."""

from __future__ import annotations

import importlib
import importlib.abc
import sys
from importlib.machinery import ModuleSpec
from types import ModuleType


class MissingDependencyFinder(importlib.abc.MetaPathFinder):
    """Simulate an unavailable optional dependency or a broken transitive import."""

    def __init__(self, module: str, missing: str) -> None:
        self.module = module
        self.missing = missing

    def find_spec(self, fullname: str, path: object = None, target: ModuleType | None = None) -> ModuleSpec | None:
        if fullname == self.module or fullname.startswith(f"{self.module}."):
            raise ModuleNotFoundError(f"No module named '{self.missing}'", name=self.missing)
        return None


if __name__ == "__main__":
    sys.meta_path.insert(0, MissingDependencyFinder(sys.argv[2], sys.argv[3]))
    importlib.import_module(sys.argv[1])
