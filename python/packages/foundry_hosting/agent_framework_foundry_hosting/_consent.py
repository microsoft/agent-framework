# Copyright (c) Microsoft. All rights reserved.

"""Parse Foundry OAuth consent errors and validate consent links relayed to callers."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, TypeGuard, cast
from urllib.parse import urlparse

from mcp import MCPError

logger = logging.getLogger(__name__)

DEFAULT_OAUTH_CONSENT_ORIGINS: Final[tuple[str, ...]] = (
    "https://*.consent.azure-apihub.net",
    "https://*.consent.azure-apim.net",
)
"""OAuth consent origins the Foundry connector gateway issues, used when a host sets no allowlist.

A ``https://*.`` entry matches any subdomain of the host that follows it.
"""
_WILDCARD_ORIGIN_PREFIX = "https://*."
CONSENT_ERROR_CODE = -32006
_OAUTH_HOST_PATTERN = re.compile(r"^[A-Za-z0-9._~-]+$")


@dataclass
class ConsentError:
    name: str
    consent_url: str


def is_safe_oauth_consent_link(consent_link: object) -> TypeGuard[str]:
    """Return whether a consent link is an absolute HTTPS URL safe to expose as an action."""
    if not isinstance(consent_link, str) or not consent_link:
        return False
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in consent_link):
        return False

    try:
        parsed = urlparse(consent_link)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False

    if parsed.scheme.lower() != "https" or not hostname or parsed.username is not None or parsed.password is not None:
        return False

    if "%" in hostname:
        return False
    authority = parsed.netloc
    if authority.startswith("["):
        closing_bracket = authority.find("]")
        if closing_bracket == -1:
            return False
        ipv6_literal = authority[1:closing_bracket]
        suffix = authority[closing_bracket + 1 :]
        if suffix and (not suffix.startswith(":") or not suffix[1:].isdigit()):
            return False
        try:
            ipaddress.IPv6Address(ipv6_literal)
        except ValueError:
            return False
        return True
    if "[" in authority or "]" in authority or ":" in hostname:
        return False
    return _OAUTH_HOST_PATTERN.fullmatch(hostname) is not None


def normalize_oauth_consent_origin(value: str, *, require_origin_only: bool) -> str:
    if not is_safe_oauth_consent_link(value):
        raise ValueError("OAuth consent origins must be absolute HTTPS URLs without user information.")

    parsed = urlparse(value)
    if require_origin_only and (parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment):
        raise ValueError("OAuth consent origin entries must not include a path, query, parameters, or fragment.")

    hostname = parsed.hostname
    if hostname is None:  # pragma: no cover - validated above.
        raise ValueError("OAuth consent origin must include a hostname.")
    normalized_host = f"[{hostname.lower()}]" if ":" in hostname else hostname.lower()
    port = parsed.port
    return f"https://{normalized_host}" if port in (None, 443) else f"https://{normalized_host}:{port}"


def normalize_allowed_oauth_consent_origins(
    allowed_origins: Sequence[str] | None,
) -> frozenset[str]:
    """Normalize HTTPS origin entries; ``None`` selects the known Foundry consent origins."""
    entries = DEFAULT_OAUTH_CONSENT_ORIGINS if allowed_origins is None else allowed_origins
    if isinstance(entries, str):
        raise TypeError("allowed_oauth_consent_origins must be a sequence of origins, not a string.")
    normalized: set[str] = set()
    for entry in entries:
        if not entry.startswith(_WILDCARD_ORIGIN_PREFIX):
            normalized.add(normalize_oauth_consent_origin(entry, require_origin_only=True))
            continue
        parent = normalize_oauth_consent_origin(
            f"https://{entry[len(_WILDCARD_ORIGIN_PREFIX) :]}", require_origin_only=True
        )
        host = parent[len("https://") :]
        # A wildcard must name a registrable parent, never a bare suffix such as "https://*.com".
        if host.startswith("[") or "." not in host.split(":", 1)[0].strip("."):
            raise ValueError("A wildcard OAuth consent origin must be 'https://*.<domain>' with at least two labels.")
        normalized.add(f"{_WILDCARD_ORIGIN_PREFIX}{host}")
    return frozenset(normalized)


_DEFAULT_ALLOWED_OAUTH_CONSENT_ORIGINS = normalize_allowed_oauth_consent_origins(None)


def is_allowed_oauth_consent_link(
    consent_link: object, allowed_origins: frozenset[str] | None = None
) -> TypeGuard[str]:
    """Validate a link against safety rules and the normalized origin allowlist.

    ``None`` selects the known Foundry consent origins, so an unconfigured caller never relays an
    arbitrary destination.
    """
    if not is_safe_oauth_consent_link(consent_link):
        return False
    if allowed_origins is None:
        allowed_origins = _DEFAULT_ALLOWED_OAUTH_CONSENT_ORIGINS
    origin = normalize_oauth_consent_origin(consent_link, require_origin_only=False)
    if origin in allowed_origins:
        return True
    host = origin[len("https://") :]
    return any(
        entry.startswith(_WILDCARD_ORIGIN_PREFIX)
        # Keep the leading dot so "evil-consent.example" cannot match "*.consent.example".
        and host.endswith(entry[len(_WILDCARD_ORIGIN_PREFIX) - 1 :])
        for entry in allowed_origins
    )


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
