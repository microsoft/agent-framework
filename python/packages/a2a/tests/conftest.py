# Copyright (c) Microsoft. All rights reserved.

import sys
from pathlib import Path

# Pytest's importlib mode does not add the test directory to the import path.
_TEST_HELPER_PATH = str(Path(__file__).resolve().parent)
if _TEST_HELPER_PATH not in sys.path:
    sys.path.insert(0, _TEST_HELPER_PATH)
