# Copyright (c) Microsoft. All rights reserved.

"""Host Agent Framework agents and native workflows with the Foundry Responses protocol."""

from __future__ import annotations

import importlib
import importlib.metadata
from typing import TYPE_CHECKING, Any, Final

RESPONSES_ALLOWED_REQUEST_FIELDS: Final[frozenset[str]] = frozenset({
    "agent_reference",
    "agent_session_id",
    "background",
    "conversation",
    "input",
    "metadata",
    "model",
    "previous_response_id",
    "store",
    "stream",
})
"""Responses request fields that the default ``ResponsesHostServer`` parser accepts without applying ``extra_fields``.

Top-level fields outside this set, including a literal ``extra_body``, are reported by the ``extra_fields`` policy.
Fields with a ``None`` value are not reported. The Responses SDK still validates the request schema and field values.
This set does not apply when ``parse_input`` is supplied or to workflow hosts.
"""

if TYPE_CHECKING:
    from ._request import (
        ResponsesRequest,
    )
    from ._responses_agent import (
        ResponsesHostServer,
    )
    from ._responses_workflow import (
        ResponsesWorkflowHostServer,
    )

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"

_LAZY_EXPORTS: Final[dict[str, str]] = {
    "ResponsesHostServer": "._responses_agent",
    "ResponsesRequest": "._request",
    "ResponsesWorkflowHostServer": "._responses_workflow",
}

__all__ = [
    "RESPONSES_ALLOWED_REQUEST_FIELDS",
    "ResponsesHostServer",
    "ResponsesRequest",
    "ResponsesWorkflowHostServer",
]


def __getattr__(name: str) -> Any:
    """Lazily resolve public Foundry Responses hosting exports."""
    if module_name := _LAZY_EXPORTS.get(name):
        try:
            value = getattr(importlib.import_module(module_name, __name__), name)
        except AttributeError as exc:
            raise ImportError(f"Failed to resolve public export {name!r} from {__name__!r}.") from exc
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Return public names for interactive discovery."""
    return sorted(set(globals()) | set(__all__))
