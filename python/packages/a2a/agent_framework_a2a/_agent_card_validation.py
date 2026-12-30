# Copyright (c) Microsoft. All rights reserved.

"""Validation of the interface URLs that a remote ``AgentCard`` advertises."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from typing import Final

import httpx
from a2a.types import AgentCard, AgentInterface

_DEFAULT_PORTS: Final[dict[str, int]] = {"https": 443, "http": 80}
_BRACKETED_HOST_PATTERN: Final = re.compile(r"\[(?P<host>[^\[\]]+)\](?::(?P<port>[0-9]+))?")
_DNS_LABEL: Final = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_HOST_PATTERN: Final = re.compile(rf"(?=.{{1,253}}$){_DNS_LABEL}(?:\.{_DNS_LABEL})*")
_INVALID_ENTRY_MESSAGE: Final = (
    "Each allowed host must be a DNS name or IP literal with an optional port from 1 to 65535, without schemes, "
    "paths, or wildcards. IPv6 literals with a port must be bracketed."
)


def _normalize_ip(host: str) -> str | None:
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        return None


def _normalize_dns_host(host: str) -> str | None:
    try:
        raw_host = httpx.URL(f"https://{host}/").raw_host.decode("ascii")
    except (httpx.InvalidURL, UnicodeError):
        return None
    normalized = raw_host.lower().rstrip(".")
    return normalized if _DNS_HOST_PATTERN.fullmatch(normalized) else None


def _parse_port(port: str) -> int:
    if not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError(_INVALID_ENTRY_MESSAGE)
    return int(port)


def _parse_allowed_host(entry: str) -> tuple[str, int | None]:
    """Parse one allow-list entry into a normalized host and an optional port."""
    if not entry or entry != entry.strip():
        raise ValueError(_INVALID_ENTRY_MESSAGE)
    if any(character in entry for character in "/\\?#@*%") or any(character.isspace() for character in entry):
        raise ValueError(_INVALID_ENTRY_MESSAGE)

    port: int | None = None
    if entry.startswith("["):
        match = _BRACKETED_HOST_PATTERN.fullmatch(entry)
        if match is None:
            raise ValueError(_INVALID_ENTRY_MESSAGE)
        host = match["host"]
        if match["port"] is not None:
            port = _parse_port(match["port"])
        normalized_host = _normalize_ip(host) if ":" in host else None
    elif entry.count(":") == 1:
        host, port_text = entry.split(":")
        port = _parse_port(port_text)
        normalized_host = _normalize_ip(host) or _normalize_dns_host(host)
    else:
        # More than one colon is an unbracketed IPv6 literal, which cannot carry a port.
        normalized_host = _normalize_ip(entry) or (None if ":" in entry else _normalize_dns_host(entry))

    if normalized_host is None:
        raise ValueError(_INVALID_ENTRY_MESSAGE)
    return normalized_host, port


class AllowedAgentCardHosts:
    """Hosts, each with an optional port, that agent card interface URLs may point to.

    An entry without a port allows any port on that host. An entry with a port allows only that port.
    """

    def __init__(self, allowed_hosts: Sequence[str]) -> None:
        if isinstance(allowed_hosts, str):
            raise TypeError("allowed_hosts must be a sequence of host strings, not a single string.")
        self._any_port_hosts: set[str] = set()
        self._destinations: set[tuple[str, int]] = set()
        for entry in allowed_hosts:
            host, port = _parse_allowed_host(entry)
            if port is None:
                self._any_port_hosts.add(host)
            else:
                self._destinations.add((host, port))

    def contains(self, host: str, port: int) -> bool:
        """Return whether a normalized host and effective port are allowed."""
        return host in self._any_port_hosts or (host, port) in self._destinations


def _interface_destination(url: str, allowed_schemes: frozenset[str]) -> tuple[str, int] | None:
    """Return the normalized host and effective port of an acceptable absolute URL without credentials."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return None
    if not parsed.is_absolute_url or parsed.scheme not in allowed_schemes or not parsed.raw_host or parsed.userinfo:
        return None
    # httpx returns the IDNA-encoded (ASCII) host, matching how allow-list entries are normalized.
    raw_host = parsed.raw_host.decode("ascii")
    host = _normalize_ip(raw_host) or raw_host.lower().rstrip(".")
    port = parsed.port
    if port is None:
        port = _DEFAULT_PORTS[parsed.scheme]
    elif not 1 <= port <= 65535:
        return None
    return host, port


def filter_agent_card_interfaces(
    agent_card: AgentCard,
    *,
    allowed_hosts: AllowedAgentCardHosts | None,
    allow_insecure_http: bool,
) -> AgentCard:
    """Return a copy of ``agent_card`` with acceptable interfaces and no stale signatures.

    Interfaces are kept only when their URL is absolute, uses ``https`` (or ``http`` when
    ``allow_insecure_http`` is true), and points to an allowed host. Signatures are removed because filtering
    interfaces changes the signed payload. The caller's card is not modified.

    Raises:
        ValueError: If no interface remains.
    """
    allowed_schemes = frozenset({"https", "http"}) if allow_insecure_http else frozenset({"https"})
    allowed_interfaces: list[AgentInterface] = []
    for interface in agent_card.supported_interfaces:
        destination = _interface_destination(interface.url, allowed_schemes)
        if destination is not None and (allowed_hosts is None or allowed_hosts.contains(*destination)):
            allowed_interfaces.append(interface)

    if not allowed_interfaces:
        required_scheme = "http or https" if allow_insecure_http else "https"
        raise ValueError(
            "The agent card does not list any interface URL that A2AAgent may use. Interface URLs must be absolute "
            f"{required_scheme} URLs without user information whose host is listed in 'allowed_hosts'."
        )

    filtered_card = AgentCard()
    filtered_card.CopyFrom(agent_card)
    del filtered_card.supported_interfaces[:]
    filtered_card.supported_interfaces.extend(allowed_interfaces)
    del filtered_card.signatures[:]
    return filtered_card
