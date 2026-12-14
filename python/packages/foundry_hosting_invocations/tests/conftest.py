# Copyright (c) Microsoft. All rights reserved.

"""Fixtures for Foundry Hosting Invocations tests."""

import sys
from pathlib import Path

# Cross-protocol hosting fixtures and helpers live with the shared Foundry Hosting package tests.
_SHARED_TEST_HELPERS = str(Path(__file__).resolve().parents[2] / "foundry_hosting" / "tests" / "foundry_hosting")
if _SHARED_TEST_HELPERS not in sys.path:
    sys.path.insert(0, _SHARED_TEST_HELPERS)

from hosting_test_fixtures import *  # noqa: E402, F403  # pyright: ignore[reportMissingImports, reportWildcardImportFromLibrary]
