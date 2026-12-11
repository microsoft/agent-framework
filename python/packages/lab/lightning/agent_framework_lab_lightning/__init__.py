# Copyright (c) Microsoft. All rights reserved.

"""RL Module for Microsoft Agent Framework."""

from __future__ import annotations

import importlib.metadata

from agent_framework._telemetry import mark_feature_used
from agent_framework.observability import enable_instrumentation
from agent_framework_lab_common._feature_usage import FeatureIndex

try:
    from agentlightning.tracer import AgentOpsTracer
except ModuleNotFoundError as exc:
    if exc.name != "agentlightning":
        raise
    raise ImportError(
        "Lightning requires the optional dependency 'agentlightning'. Install it with: "
        "uv pip install 'agent-framework-lab[lightning]'"
    ) from exc

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"  # Fallback for development mode


class AgentFrameworkTracer(AgentOpsTracer):
    """Tracer for Agent-framework.

    Tracer that enables OpenTelemetry observability for the Agent-framework,
    so that the traces are visible to Agent-lightning.
    """

    def init(self) -> None:
        """Initialize the agent-framework-lab-lightning for training."""
        mark_feature_used(FeatureIndex.LAB)
        enable_instrumentation()
        super().init()

    def teardown(self) -> None:
        """Teardown the agent-framework-lab-lightning for training."""
        super().teardown()


__all__: list[str] = ["AgentFrameworkTracer"]
