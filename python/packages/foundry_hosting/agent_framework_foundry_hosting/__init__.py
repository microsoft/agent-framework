# Copyright (c) Microsoft. All rights reserved.

"""Expose Foundry agent hosts, native workflow hosts, and scoped storage integrations."""

from __future__ import annotations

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
    from ._agents_shared import (
        AgentSessionStoreProvider,
        FoundryAgentSessionStore,
        ParsedHostedAgentRequest,
    )
    from ._invocations_agent import InvocationsHostServer
    from ._invocations_workflow import InvocationsWorkflowHostServer
    from ._responses_agent import ResponsesHostServer
    from ._responses_workflow import ResponsesWorkflowHostServer
    from ._shared import (
        DEFAULT_ALLOWED_URI_SCHEMES,
        AgentSessionConflictError,
        ContextScopedStoreProvider,
        FoundryRequestScope,
        InvalidHostedRequest,
        ResponsesRequest,
        StoreProvider,
    )
    from ._toolbox import DEFAULT_OAUTH_CONSENT_ORIGINS, FoundryToolbox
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
    "DEFAULT_ALLOWED_URI_SCHEMES": "._shared",
    "DEFAULT_OAUTH_CONSENT_ORIGINS": "._toolbox",
    "AgentSessionConflictError": "._shared",
    "AgentSessionStoreProvider": "._agents_shared",
    "CheckpointStoreProvider": "._workflows_shared",
    "ContextScopedStoreProvider": "._shared",
    "FoundryAgentSessionStore": "._agents_shared",
    "FoundryCheckpointStore": "._workflows_shared",
    "FoundryRequestScope": "._shared",
    "FoundryToolbox": "._toolbox",
    "InvocationsHostServer": "._invocations_agent",
    "InvocationsWorkflowHostServer": "._invocations_workflow",
    "InvalidHostedRequest": "._shared",
    "ParsedHostedAgentRequest": "._agents_shared",
    "ResponsesHostServer": "._responses_agent",
    "ResponsesRequest": "._shared",
    "ResponsesWorkflowHostServer": "._responses_workflow",
    "StoreProvider": "._shared",
    "WorkflowSource": "._workflows_shared",
    "WorkflowTurn": "._workflows_shared",
}

__all__ = [
    "DEFAULT_ALLOWED_URI_SCHEMES",
    "DEFAULT_OAUTH_CONSENT_ORIGINS",
    "INVOCATIONS_ALLOWED_REQUEST_FIELDS",
    "RESPONSES_ALLOWED_REQUEST_FIELDS",
    "AgentSessionConflictError",
    "AgentSessionStoreProvider",
    "CheckpointStoreProvider",
    "ContextScopedStoreProvider",
    "FoundryAgentSessionStore",
    "FoundryCheckpointStore",
    "FoundryRequestScope",
    "FoundryToolbox",
    "InvalidHostedRequest",
    "InvocationsHostServer",
    "InvocationsWorkflowHostServer",
    "ParsedHostedAgentRequest",
    "ResponsesHostServer",
    "ResponsesRequest",
    "ResponsesWorkflowHostServer",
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
