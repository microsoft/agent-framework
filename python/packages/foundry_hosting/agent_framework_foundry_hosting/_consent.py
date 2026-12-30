# Copyright (c) Microsoft. All rights reserved.

"""Parse Foundry OAuth consent errors and validate consent links relayed to callers."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import cast

from agent_framework._oauth_consent import DEFAULT_OAUTH_CONSENT_ORIGINS as DEFAULT_OAUTH_CONSENT_ORIGINS
from agent_framework._oauth_consent import is_allowed_oauth_consent_link as is_allowed_oauth_consent_link
from agent_framework._oauth_consent import is_safe_oauth_consent_link as is_safe_oauth_consent_link
from agent_framework._oauth_consent import (
    normalize_allowed_oauth_consent_origins as normalize_allowed_oauth_consent_origins,
)
from agent_framework._oauth_consent import normalize_oauth_consent_origin as normalize_oauth_consent_origin
from mcp import MCPError

logger = logging.getLogger(__name__)

CONSENT_ERROR_CODE = -32006


@dataclass
class ConsentError:
    name: str
    consent_url: str


def consent_url_from_error(exc: BaseException) -> list[ConsentError] | None:
    """Extract requirements only from a consent-only Foundry MCP gateway error or its wrapper."""
    inner = exc if isinstance(exc, MCPError) else next((arg for arg in exc.args if isinstance(arg, MCPError)), None)
    if inner is None or inner.code != CONSENT_ERROR_CODE:
        return None
    start = inner.error.message.find("{")
    if start == -1:
        logger.warning("Foundry consent error does not contain a structured payload.")
        return None
    try:
        payload: object = json.loads(inner.error.message[start:])
    except json.JSONDecodeError:
        logger.warning("Foundry consent error contains invalid JSON.")
        return None
    if not isinstance(payload, dict):
        logger.warning("Foundry consent error payload must be an object.")
        return None
    errors = cast(dict[str, object], payload).get("errors")
    if not isinstance(errors, list):
        logger.warning("Foundry consent error payload must contain an errors list.")
        return None

    requirements: list[ConsentError] = []
    for raw_error in cast(list[object], errors):
        if not isinstance(raw_error, dict):
            return None
        error = cast(dict[str, object], raw_error)
        if error.get("type") not in ("mcp", "a2a_preview"):
            return None
        raw_details = error.get("error")
        if not isinstance(raw_details, dict):
            return None
        details = cast(dict[str, object], raw_details)
        if details.get("code") != "CONSENT_REQUIRED":
            return None
        name = error.get("name", "Unknown")
        link = details.get("message")
        if not isinstance(name, str) or not name or not isinstance(link, str):
            return None
        requirements.append(ConsentError(name=name, consent_url=link))
    return requirements or None
