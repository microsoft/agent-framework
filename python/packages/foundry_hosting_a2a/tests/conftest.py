# Copyright (c) Microsoft. All rights reserved.

"""Fixtures for Foundry Hosting A2A tests."""

import sys
from pathlib import Path

# Cross-protocol hosting fixtures and helpers live with the shared Foundry Hosting package tests.
_SHARED_TEST_HELPERS = str(Path(__file__).resolve().parents[2] / "foundry_hosting" / "tests" / "foundry_hosting")
for _test_helper_path in (_SHARED_TEST_HELPERS, str(Path(__file__).resolve().parent)):
    if _test_helper_path not in sys.path:
        sys.path.insert(0, _test_helper_path)

from hosting_test_fixtures import *  # noqa  # pyright: ignore  # pyrefly: ignore  # ty: ignore[import-not-found]
