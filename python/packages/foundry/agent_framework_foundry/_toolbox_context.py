# Copyright (c) Microsoft. All rights reserved.

"""Resolve the optional Foundry hosting integrations used by ``FoundryToolbox``."""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Protocol, cast

from agent_framework._oauth_consent import is_allowed_oauth_consent_link

logger = logging.getLogger(__name__)

_AGENTSERVER_MODULES = frozenset({"azure.ai.agentserver", "azure.ai.agentserver.core"})
_HOSTING_MODULES = frozenset({"agent_framework_foundry_hosting", "agent_framework_foundry_hosting._consent"})


@dataclass(frozen=True, slots=True)
class ConsentRequirement:
    name: str
    consent_url: str


class _ConsentIntegration(Protocol):
    def consent_url_from_error(self, exc: BaseException) -> list[object] | None: ...


class _StandaloneRequestContext:
    """Empty request context used when the toolbox runs outside an AgentServer host."""

    def __init__(
        self,
        *,
        call_id: str | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self.call_id = call_id
        self.user_id = user_id
        self.session_id = session_id

    def platform_headers(self) -> dict[str, str]:
        """Return no platform headers because no trusted platform request is active."""
        return {}


_EMPTY_STANDALONE_CONTEXT = _StandaloneRequestContext()
_standalone_context: ContextVar[_StandaloneRequestContext | None] = ContextVar(
    "foundry_toolbox_standalone_request_context",
    default=None,
)


def _standalone_get_request_context() -> _StandaloneRequestContext:
    return _standalone_context.get() or _EMPTY_STANDALONE_CONTEXT


def _standalone_set_request_context(context: _StandaloneRequestContext) -> Token[_StandaloneRequestContext | None]:
    return _standalone_context.set(context)


def _standalone_reset_request_context(token: Token[_StandaloneRequestContext | None]) -> None:
    _standalone_context.reset(token)


def _import_optional(name: str, missing_modules: frozenset[str]) -> ModuleType | None:
    """Import an optional integration, surfacing failures from an installed package."""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name in missing_modules:
            return None
        raise


_agentserver_core = _import_optional("azure.ai.agentserver.core", _AGENTSERVER_MODULES)
if _agentserver_core is None:
    FoundryAgentRequestContext: Any = _StandaloneRequestContext
    get_request_context: Callable[[], Any] = _standalone_get_request_context
    set_request_context: Callable[[Any], Any] = _standalone_set_request_context
    reset_request_context: Callable[[Any], None] = _standalone_reset_request_context
else:
    FoundryAgentRequestContext = _agentserver_core.FoundryAgentRequestContext
    get_request_context = _agentserver_core.get_request_context
    set_request_context = _agentserver_core.set_request_context
    reset_request_context = _agentserver_core.reset_request_context


def consent_requirements_from_error(
    exc: BaseException, allowed_origins: frozenset[str] | None = None
) -> list[ConsentRequirement] | None:
    """Parse a Foundry consent error with the hosting contract when Foundry hosting is installed."""
    consent = _import_optional("agent_framework_foundry_hosting._consent", _HOSTING_MODULES)
    if consent is None:
        return None
    consent_integration = cast(_ConsentIntegration, consent)
    requirements = consent_integration.consent_url_from_error(exc)
    if not isinstance(requirements, list) or not requirements:
        return None
    parsed_requirements: list[ConsentRequirement] = []
    for requirement in requirements:
        name = getattr(requirement, "name", None)
        consent_url = getattr(requirement, "consent_url", None)
        if not isinstance(name, str) or not is_allowed_oauth_consent_link(consent_url, allowed_origins):
            logger.warning(
                "Not converting Toolbox OAuth consent error without an allowed HTTPS consent link. "
                "Check allowed_oauth_consent_origins for this toolbox."
            )
            return None
        parsed_requirements.append(ConsentRequirement(name=name, consent_url=consent_url))
    return parsed_requirements
