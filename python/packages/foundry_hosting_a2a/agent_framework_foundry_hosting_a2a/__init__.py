# Copyright (c) Microsoft. All rights reserved.

"""Host Agent Framework agents and native workflows with the A2A protocol on Foundry Hosted Agents.

Experimental: this package is in the alpha stage and may change or be removed.
"""

from __future__ import annotations

import importlib
import importlib.metadata
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from ._a2a_agent import (
        A2AHostServer,
    )
    from ._a2a_workflow import (
        A2AWorkflowHostServer,
    )

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"

_LAZY_EXPORTS: Final[dict[str, str]] = {
    "A2AHostServer": "._a2a_agent",
    "A2AWorkflowHostServer": "._a2a_workflow",
}

__all__ = [
    "A2AHostServer",
    "A2AWorkflowHostServer",
]


def __getattr__(name: str) -> Any:
    """Lazily resolve public Foundry A2A hosting exports."""
    if module_name := _LAZY_EXPORTS.get(name):
        value = getattr(importlib.import_module(module_name, __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Return public names for interactive discovery."""
    return sorted(set(globals()) | set(__all__))
