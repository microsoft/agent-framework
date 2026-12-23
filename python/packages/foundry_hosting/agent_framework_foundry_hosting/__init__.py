# Copyright (c) Microsoft. All rights reserved.

"""Share Foundry hosting state, identity, consent, and request contracts across protocol hosts."""

from __future__ import annotations

import importlib
import importlib.metadata
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from ._agents_shared import (
        AgentSessionStoreProvider,
        FoundryAgentSessionStore,
        ParsedHostedAgentRequest,
    )
    from ._consent import (
        DEFAULT_OAUTH_CONSENT_ORIGINS,
    )
    from ._shared import (
        DEFAULT_ALLOWED_URI_SCHEMES,
        AgentSessionConflictError,
        ContextScopedStoreProvider,
        FoundryRequestScope,
        InvalidHostedRequest,
        StoreProvider,
    )
    from ._workflows_shared import (
        CheckpointStoreProvider,
        FoundryCheckpointStore,
        WorkflowSource,
        WorkflowTurn,
    )

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"

_LAZY_EXPORTS: Final[dict[str, str]] = {
    "AgentSessionConflictError": "._shared",
    "AgentSessionStoreProvider": "._agents_shared",
    "CheckpointStoreProvider": "._workflows_shared",
    "ContextScopedStoreProvider": "._shared",
    "DEFAULT_ALLOWED_URI_SCHEMES": "._shared",
    "DEFAULT_OAUTH_CONSENT_ORIGINS": "._consent",
    "FoundryAgentSessionStore": "._agents_shared",
    "FoundryCheckpointStore": "._workflows_shared",
    "FoundryRequestScope": "._shared",
    "InvalidHostedRequest": "._shared",
    "ParsedHostedAgentRequest": "._agents_shared",
    "StoreProvider": "._shared",
    "WorkflowSource": "._workflows_shared",
    "WorkflowTurn": "._workflows_shared",
}

__all__ = [
    "DEFAULT_ALLOWED_URI_SCHEMES",
    "DEFAULT_OAUTH_CONSENT_ORIGINS",
    "AgentSessionConflictError",
    "AgentSessionStoreProvider",
    "CheckpointStoreProvider",
    "ContextScopedStoreProvider",
    "FoundryAgentSessionStore",
    "FoundryCheckpointStore",
    "FoundryRequestScope",
    "InvalidHostedRequest",
    "ParsedHostedAgentRequest",
    "StoreProvider",
    "WorkflowSource",
    "WorkflowTurn",
]


def __getattr__(name: str) -> Any:
    """Lazily resolve public Foundry Hosting exports."""
    if module_name := _LAZY_EXPORTS.get(name):
        value = getattr(importlib.import_module(module_name, __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Return public names for interactive discovery."""
    return sorted(set(globals()) | set(__all__))
