# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import sys
from pathlib import Path

# Test helpers shared by A2A-specific test modules live beside their test files.
_a2a_test_dir = Path(__file__).parent / "a2a"
if str(_a2a_test_dir) not in sys.path:
    sys.path.insert(0, str(_a2a_test_dir))
