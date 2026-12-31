# Copyright (c) Microsoft. All rights reserved.

"""Internal validation for OAuth consent links relayed by integrations."""

import ipaddress
import re
from collections.abc import Sequence
from typing import Final, TypeGuard
from urllib.parse import urlparse

DEFAULT_OAUTH_CONSENT_ORIGINS: Final[tuple[str, ...]] = (
    "https://*.consent.azure-apihub.net",
    "https://*.consent.azure-apim.net",
)
"""OAuth consent origins issued by the Foundry connector gateway."""

_WILDCARD_ORIGIN_PREFIX = "https://*."
_DNS_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _is_dns_hostname(hostname: str) -> bool:
    labels = hostname[:-1].split(".") if hostname.endswith(".") else hostname.split(".")
    return all(_DNS_LABEL_PATTERN.fullmatch(label) for label in labels)


def is_strict_https_url(url: object) -> TypeGuard[str]:
    """Return whether a URL is absolute HTTPS with an unambiguous DNS or IPv6 host and no user information.

    Rejects shapes that URL parsers resolve differently: backslashes, whitespace, control or non-ASCII
    characters, percent-encoding in the authority, and empty or non-LDH hostname labels.
    """
    if not isinstance(url, str) or not url or not url.isascii() or "\\" in url:
        return False
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        return False

    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False

    if parsed.scheme.lower() != "https" or not hostname or parsed.username is not None or parsed.password is not None:
        return False

    authority = parsed.netloc
    if "%" in authority:
        return False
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
    return _is_dns_hostname(hostname)


def is_safe_oauth_consent_link(consent_link: object) -> TypeGuard[str]:
    """Return whether a consent link is an absolute HTTPS URL safe to expose as an action."""
    return is_strict_https_url(consent_link)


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


def normalize_allowed_oauth_consent_origins(allowed_origins: Sequence[str] | None) -> frozenset[str]:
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
    """Validate a link against safety rules and the normalized origin allowlist."""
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
        # Keep the leading dot so a different domain with the same suffix cannot match.
        and host.endswith(entry[len(_WILDCARD_ORIGIN_PREFIX) - 1 :])
        for entry in allowed_origins
    )
