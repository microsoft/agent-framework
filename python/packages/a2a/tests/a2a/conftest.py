# Copyright (c) Microsoft. All rights reserved.

"""Shared test setup for A2A package tests."""

import sys
from pathlib import Path


def pytest_configure() -> None:
    """Ensure this test directory is on sys.path so helper modules can be imported by name."""
    test_dir = str(Path(__file__).resolve().parent)
    if test_dir not in sys.path:
        sys.path.insert(0, test_dir)
