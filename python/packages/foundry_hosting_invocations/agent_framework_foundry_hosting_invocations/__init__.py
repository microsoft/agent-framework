# Copyright (c) Microsoft. All rights reserved.

"""Host Agent Framework agents and native workflows with the Foundry Invocations protocol."""

from __future__ import annotations

import importlib
import importlib.metadata
from typing import TYPE_CHECKING, Any, Final

INVOCATIONS_ALLOWED_REQUEST_FIELDS: Final[frozenset[str]] = frozenset({
    "background",
    "messages",
    "responses",
    "stream",
})
"""JSON body fields that the default ``InvocationsHostServer`` parser accepts without applying ``extra_fields``.

Other top-level fields are reported by the ``extra_fields`` policy. The default parser still validates values:
exactly one of ``messages`` and ``responses`` is required, ``responses`` maps pending request IDs to approval
decisions, ``stream`` and ``background`` must be booleans, and ``background=true`` is rejected.
This set does not apply when ``parse_input`` is supplied or to workflow hosts.
"""

if TYPE_CHECKING:
    from ._invocations_agent import (
        InvocationsHostServer,
    )
    from ._invocations_workflow import (
        InvocationsWorkflowHostServer,
    )

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"

_LAZY_EXPORTS: Final[dict[str, str]] = {
    "InvocationsHostServer": "._invocations_agent",
    "InvocationsWorkflowHostServer": "._invocations_workflow",
}

__all__ = [
    "INVOCATIONS_ALLOWED_REQUEST_FIELDS",
    "InvocationsHostServer",
    "InvocationsWorkflowHostServer",
]


def __getattr__(name: str) -> Any:
    """Lazily resolve public Foundry Invocations hosting exports."""
    if module_name := _LAZY_EXPORTS.get(name):
        value = getattr(importlib.import_module(module_name, __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Return public names for interactive discovery."""
    return sorted(set(globals()) | set(__all__))
