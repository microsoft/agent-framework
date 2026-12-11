# Copyright (c) Microsoft. All rights reserved.

"""Tau2 Benchmark for Agent Framework."""

from __future__ import annotations

import importlib.metadata

try:
    from ._tau2_utils import patch_env_set_state, unpatch_env_set_state
    from .runner import ASSISTANT_AGENT_ID, ORCHESTRATOR_ID, USER_SIMULATOR_ID, TaskRunner
except ModuleNotFoundError as exc:
    if exc.name in {"tau2", "tau2.data_model"}:
        raise ImportError(
            "Tau2 requires the optional tau2-bench package as well as agent-framework-lab[tau2]. "
            "From the repository root, install the pinned development environment with: "
            "uv sync --project python/packages/lab/environments/tau2. "
            "For other installations, see "
            "https://github.com/microsoft/agent-framework/tree/main/python/packages/lab/tau2#installation."
        ) from exc
    if exc.name not in {"numpy", "loguru", "tiktoken"}:
        raise
    raise ImportError(
        f"Tau2 requires the optional dependency '{exc.name}'. Install it with: "
        "uv pip install 'agent-framework-lab[tau2]'"
    ) from exc

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"  # Fallback for development mode

__all__ = [
    "ASSISTANT_AGENT_ID",
    "ORCHESTRATOR_ID",
    "USER_SIMULATOR_ID",
    "TaskRunner",
    "patch_env_set_state",
    "unpatch_env_set_state",
]
