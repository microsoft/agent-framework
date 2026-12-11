# Copyright (c) Microsoft. All rights reserved.

"""GAIA benchmark module for Agent Framework."""

from __future__ import annotations

import importlib.metadata

from ._types import Evaluation, Evaluator, Prediction, Task, TaskResult, TaskRunner

try:
    from .gaia import GAIA, GAIATelemetryConfig, gaia_scorer, viewer_main
except ModuleNotFoundError as exc:
    if exc.name != "tqdm":
        raise
    raise ImportError(
        "GAIA requires the optional dependency 'tqdm'. Install it with: uv pip install 'agent-framework-lab[gaia]'"
    ) from exc

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"  # Fallback for development mode

__all__ = [
    "GAIA",
    "Evaluation",
    "Evaluator",
    "GAIATelemetryConfig",
    "Prediction",
    "Task",
    "TaskResult",
    "TaskRunner",
    "gaia_scorer",
    "viewer_main",
]
