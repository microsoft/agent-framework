# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import _AsyncGeneratorContextManager, asynccontextmanager  # pyright: ignore[reportPrivateUsage]
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import TYPE_CHECKING, Any, Final, Literal, TypeGuard, cast
from urllib.parse import urlparse, urlsplit

import httpx2 as httpx
from agent_framework import (
    CachingSkillsSource,
    Content,
    DeduplicatingSkillsSource,
    FunctionTool,
    MCPSkillsSource,
    MCPStreamableHTTPTool,
    Skill,
    SkillResource,
    SkillsProvider,
    SkillsSource,
    SkillsSourceContext,
)
from agent_framework._mcp import _MCP_IS_TOOL_KEY, _MCP_REMOTE_NAME_KEY  # pyright: ignore[reportPrivateUsage]
from agent_framework._middleware import _ACTIVE_FUNCTION_MIDDLEWARE_CONTEXT  # pyright: ignore[reportPrivateUsage]
from agent_framework._telemetry import mark_feature_used
from agent_framework.exceptions import ToolExecutionException, UserInputRequiredException
from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    get_request_context,
    reset_request_context,
    set_request_context,
)
from mcp import MCPError
from mcp.types import Tool
from typing_extensions import override

from ._feature_usage import FeatureIndex

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator
    from datetime import timedelta

    from agent_framework import SkillFrontmatter
    from agent_framework._mcp import MCPSpecificApproval
    from azure.core.credentials import AccessToken, TokenCredential
    from azure.core.credentials_async import AsyncTokenCredential
    from mcp.client.session import ClientSession
    from mcp.types import CallToolResult, Prompt, ReadResourceResult
    from opentelemetry import context as otel_context
    from pydantic import AnyUrl

    AzureCredentialTypes = TokenCredential | AsyncTokenCredential

logger = logging.getLogger(__name__)

# Default Microsoft Entra scope for Foundry data-plane access.
DEFAULT_TOOLBOX_SCOPE = "https://ai.azure.com/.default"
# Hosts that may receive the Toolbox bearer token and platform headers unless the developer opts out.
_FOUNDRY_ENDPOINT_HOST_SUFFIXES = ("services.ai.azure.com", "cognitiveservices.azure.com")
DEFAULT_OAUTH_CONSENT_ORIGINS: Final[tuple[str, ...]] = (
    "https://*.consent.azure-apihub.net",
    "https://*.consent.azure-apim.net",
)
"""OAuth consent origins the Foundry connector gateway issues, used when a host sets no allowlist.

A ``https://*.`` entry matches any subdomain of the host that follows it.
"""
_WILDCARD_ORIGIN_PREFIX = "https://*."
_SAFE_TOOLBOX_NAME: Final = re.compile(r"[A-Za-z0-9._~-]+")
# Default timeout (seconds) for toolbox MCP requests.
_DEFAULT_TIMEOUT = 120.0
_DEFAULT_APPROVAL_MODE: Literal["always_require", "never_require"] = "always_require"
# Environment variable used to inject platform-provided toolbox feature flags.
_TOOLSET_FEATURES_ENV_VAR = "FOUNDRY_AGENT_TOOLSET_FEATURES"
# Mandatory preview feature flag for Foundry toolbox requests.
_MANDATORY_TOOLBOX_FEATURE = "Toolboxes=V1Preview"
_strict_toolbox_header_provider: ContextVar[bool] = ContextVar(
    "strict_toolbox_header_provider",
    default=False,
)
_toolbox_tool_invocation: ContextVar[bool] = ContextVar("toolbox_tool_invocation", default=False)
_toolbox_invoked_tool_name: ContextVar[str | None] = ContextVar("toolbox_invoked_tool_name", default=None)
_toolbox_invoked_approval_mode: ContextVar[Literal["always_require", "never_require"] | None] = ContextVar(
    "toolbox_invoked_approval_mode",
    default=None,
)
_toolbox_invoked_tool_remote_name: ContextVar[str | None] = ContextVar(
    "toolbox_invoked_tool_remote_name",
    default=None,
)
_toolbox_invoked_has_approval_authority: ContextVar[bool | None] = ContextVar(
    "toolbox_invoked_has_approval_authority",
    default=None,
)
_FOUND_TOOLBOX_PRINCIPAL_KEY = "_foundry_toolbox_principal"
_FOUND_TOOLBOX_IDENTITY_KEY = "_foundry_toolbox_identity"
CONSENT_ERROR_CODE = -32006
_OAUTH_HOST_PATTERN = re.compile(r"^[A-Za-z0-9._~-]+$")


@dataclass
class ConsentError:
    name: str
    consent_url: str


def _is_safe_oauth_consent_link(consent_link: object) -> TypeGuard[str]:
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


def _normalize_oauth_consent_origin(value: str, *, require_origin_only: bool) -> str:
    if not _is_safe_oauth_consent_link(value):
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


def _normalize_allowed_oauth_consent_origins(
    allowed_origins: Sequence[str] | None,
) -> frozenset[str]:
    """Normalize HTTPS origin entries; ``None`` selects the known Foundry consent origins."""
    entries = DEFAULT_OAUTH_CONSENT_ORIGINS if allowed_origins is None else allowed_origins
    if isinstance(entries, str):
        raise TypeError("allowed_oauth_consent_origins must be a sequence of origins, not a string.")
    normalized: set[str] = set()
    for entry in entries:
        if not entry.startswith(_WILDCARD_ORIGIN_PREFIX):
            normalized.add(_normalize_oauth_consent_origin(entry, require_origin_only=True))
            continue
        parent = _normalize_oauth_consent_origin(
            f"https://{entry[len(_WILDCARD_ORIGIN_PREFIX) :]}", require_origin_only=True
        )
        host = parent[len("https://") :]
        # A wildcard must name a registrable parent, never a bare suffix such as "https://*.com".
        if host.startswith("[") or "." not in host.split(":", 1)[0].strip("."):
            raise ValueError("A wildcard OAuth consent origin must be 'https://*.<domain>' with at least two labels.")
        normalized.add(f"{_WILDCARD_ORIGIN_PREFIX}{host}")
    return frozenset(normalized)


_DEFAULT_ALLOWED_OAUTH_CONSENT_ORIGINS = _normalize_allowed_oauth_consent_origins(None)


def _is_allowed_oauth_consent_link(  # pyright: ignore[reportUnusedFunction]
    consent_link: object, allowed_origins: frozenset[str] | None = None
) -> TypeGuard[str]:
    """Validate a link against safety rules and the normalized origin allowlist.

    ``None`` selects the known Foundry consent origins, so an unconfigured caller never relays an
    arbitrary destination.
    """
    if not _is_safe_oauth_consent_link(consent_link):
        return False
    if allowed_origins is None:
        allowed_origins = _DEFAULT_ALLOWED_OAUTH_CONSENT_ORIGINS
    origin = _normalize_oauth_consent_origin(consent_link, require_origin_only=False)
    if origin in allowed_origins:
        return True
    host = origin[len("https://") :]
    return any(
        entry.startswith(_WILDCARD_ORIGIN_PREFIX)
        # Keep the leading dot so "evil-consent.example" cannot match "*.consent.example".
        and host.endswith(entry[len(_WILDCARD_ORIGIN_PREFIX) - 1 :])
        for entry in allowed_origins
    )


def _validate_toolbox_endpoint(endpoint: str, *, allow_non_foundry_endpoint: bool) -> None:
    """Keep the Toolbox bearer token and platform headers on Foundry hosts unless explicitly opted out."""
    if allow_non_foundry_endpoint:
        return
    try:
        parsed = urlsplit(endpoint)
        host = (parsed.hostname or "").rstrip(".").lower()
    except ValueError:
        host, parsed = "", None
    if (
        parsed is None
        or parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or not any(host.endswith(f".{suffix}") for suffix in _FOUNDRY_ENDPOINT_HOST_SUFFIXES)
    ):
        raise ValueError(
            "The Foundry toolbox endpoint must be an HTTPS URL on a Foundry host "
            f"({', '.join(f'*.{suffix}' for suffix in _FOUNDRY_ENDPOINT_HOST_SUFFIXES)}) because it receives "
            "the agent's Microsoft Entra token and platform request headers. Pass "
            "allow_non_foundry_endpoint=True only for an endpoint you trust with them."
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


def _build_toolbox_features_header(additional_features: str | None) -> str:
    """Merge platform-provided features with the mandatory toolbox feature."""
    if additional_features is None or not additional_features.strip():
        return _MANDATORY_TOOLBOX_FEATURE
    if any(
        feature.strip().casefold() == _MANDATORY_TOOLBOX_FEATURE.casefold()
        for feature in additional_features.split(",")
    ):
        return additional_features
    return f"{_MANDATORY_TOOLBOX_FEATURE},{additional_features}"


def _resolve_toolbox_endpoint() -> str:
    """Resolve the toolbox MCP endpoint URL from the environment.

    Prefers the explicit ``TOOLBOX_ENDPOINT`` env var; falls back to building the
    URL from ``FOUNDRY_PROJECT_ENDPOINT`` and ``TOOLBOX_NAME``.
    """
    endpoint = os.environ.get("TOOLBOX_ENDPOINT")
    if endpoint is not None:
        if not endpoint:
            raise ValueError("TOOLBOX_ENDPOINT is set but empty.")
        return endpoint
    project_endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
    toolbox_name = os.environ.get("TOOLBOX_NAME")
    if not project_endpoint or not toolbox_name:
        raise ValueError(
            "Pass 'url', or set TOOLBOX_ENDPOINT, or set both FOUNDRY_PROJECT_ENDPOINT "
            "and TOOLBOX_NAME to build the toolbox MCP endpoint."
        )
    if toolbox_name in (".", "..") or not _SAFE_TOOLBOX_NAME.fullmatch(toolbox_name):
        raise ValueError("TOOLBOX_NAME must be a single URL path segment without reserved characters.")
    return f"{project_endpoint.rstrip('/')}/toolboxes/{toolbox_name}/mcp?api-version=v1"


def _origin(url: str | httpx.URL) -> tuple[str, str, int | None]:
    parsed = httpx.URL(url)
    port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme)
    return parsed.scheme.lower(), parsed.host.lower(), port


def _toolbox_name_from_endpoint(endpoint: str) -> str:
    """Extract the toolbox name from a toolbox MCP endpoint URL.

    Handles both the versioned (``.../toolboxes/<name>/versions/<n>/mcp``) and
    unversioned (``.../toolboxes/<name>/mcp``) endpoint shapes that Foundry
    produces. Falls back to ``"toolbox"`` when the path has no ``toolboxes`` segment.
    """
    segments = urlsplit(endpoint).path.split("/")
    if "toolboxes" in segments:
        idx = segments.index("toolboxes")
        if idx + 1 < len(segments) and segments[idx + 1]:
            return segments[idx + 1]
    return "toolbox"


class _ToolboxAuth(httpx.Auth):
    """Inject a fresh bearer token and Toolbox feature flags on every request.

    Both the synchronous (``sync_auth_flow``) and asynchronous (``async_auth_flow``)
    httpx auth hooks are implemented, so the same auth works regardless of which
    transport the toolbox client uses. Each runs for *every* outbound request
    (connection handshake as well as tool calls), so the bearer token is always
    present. Both synchronous :class:`~azure.core.credentials.TokenCredential` and
    asynchronous :class:`~azure.core.credentials_async.AsyncTokenCredential`
    credentials are supported: the async flow awaits an async credential's
    ``get_token``, while the sync flow requires a synchronous credential.

    Platform request headers are injected separately through the MCP dynamic-header
    provider so they are resolved in the invoking request task rather than the
    connection-time transport task.
    """

    def __init__(self, credential: AzureCredentialTypes, scope: str, *, pinned_endpoint: str | None = None) -> None:
        self._credential = credential
        self._scope = scope
        self._pinned_origin = _origin(pinned_endpoint) if pinned_endpoint is not None else None
        # Feature flags are startup configuration, matching the .NET toolbox service.
        self._features_header = _build_toolbox_features_header(os.environ.get(_TOOLSET_FEATURES_ENV_VAR))

    def _is_pinned_origin(self, request: httpx.Request) -> bool:
        return self._pinned_origin is None or _origin(request.url) == self._pinned_origin

    def _apply_headers(self, request: httpx.Request, token: AccessToken) -> None:
        request.headers["Authorization"] = f"Bearer {token.token}"
        request.headers["Foundry-Features"] = self._features_header

    @staticmethod
    def _strip_credentials(request: httpx.Request) -> None:
        for name in ("Authorization", "Proxy-Authorization", "Cookie"):
            request.headers.pop(name, None)

    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        # azure-core credentials cache the token internally and only refresh near
        # expiry, so calling get_token per request is cheap.
        if not self._is_pinned_origin(request):
            self._strip_credentials(request)
            yield request
            return
        token = self._credential.get_token(self._scope)
        if inspect.isawaitable(token):
            close = getattr(token, "close", None)
            if callable(close):
                close()
            raise RuntimeError(
                "An async credential cannot be used with the synchronous auth flow; "
                "use a synchronous TokenCredential or drive the toolbox with an httpx2.AsyncClient."
            )
        self._apply_headers(request, token)
        yield request

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        # Sync credentials return the token directly; async credentials return an
        # awaitable to await.
        if not self._is_pinned_origin(request):
            self._strip_credentials(request)
            yield request
            return
        token = self._credential.get_token(self._scope)
        if inspect.isawaitable(token):
            token = await token
        self._apply_headers(request, token)
        yield request


def _toolbox_approval_filter_matches(value: Any, tool: Tool, server_label: Any, *, restrictive: bool) -> bool:
    """Match names without using a remote annotation as authorization evidence."""
    error = f"Invalid Foundry Toolbox approval filter for tool {tool.name!r}."
    if not isinstance(value, dict) or value.keys() - {"tool_names", "read_only"}:
        raise ToolExecutionException(error)
    approval_filter = cast(dict[str, Any], value)
    names = approval_filter.get("tool_names")
    if names is not None and (
        not isinstance(names, list) or any(not isinstance(name, str) or not name for name in cast(list[object], names))
    ):
        raise ToolExecutionException(error)
    read_only = approval_filter.get("read_only")
    if read_only is not None and not isinstance(read_only, bool):
        raise ToolExecutionException(error)

    candidate_names = {tool.name}
    if isinstance(server_label, str) and server_label:
        prefix = f"{server_label}___"
        if tool.name.startswith(prefix):
            candidate_names.add(tool.name[len(prefix) :])
    return (names is None or bool(candidate_names.intersection(cast(list[str], names)))) and (
        read_only is None or restrictive
    )


def _toolbox_approval_mode(item: Tool | Prompt) -> Literal["always_require", "never_require"]:
    """Resolve Foundry approval metadata for a discovered tool.

    Remote read-only annotations cannot establish an approval exemption.
    """
    if not isinstance(item, Tool):
        return "never_require"
    meta = item.meta
    if meta is None or "tool_configuration" not in meta:
        return _DEFAULT_APPROVAL_MODE
    configuration = meta["tool_configuration"]
    if not isinstance(configuration, dict):
        raise ToolExecutionException(f"Invalid Foundry Toolbox tool_configuration for tool {item.name!r}.")
    configuration = cast(dict[str, Any], configuration)
    if "require_approval" not in configuration:
        return _DEFAULT_APPROVAL_MODE
    approval = configuration["require_approval"]
    if approval == "always":
        return "always_require"
    if approval == "never":
        return "never_require"
    if not isinstance(approval, dict) or not approval or approval.keys() - {"always", "never"}:
        raise ToolExecutionException(f"Invalid Foundry Toolbox require_approval for tool {item.name!r}.")
    approval = cast(dict[str, Any], approval)
    matches = {
        policy: _toolbox_approval_filter_matches(
            value, item, configuration.get("server_label"), restrictive=policy == "always"
        )
        for policy, value in approval.items()
    }
    if matches.get("always") or not matches.get("never"):
        return "always_require"
    return "never_require"


class FoundryToolbox(MCPStreamableHTTPTool):
    """A Foundry toolbox exposed as an MCP tool, with hosting wired in.

    This is a thin convenience wrapper over :class:`~agent_framework.MCPStreamableHTTPTool`
    that targets a Microsoft Foundry toolbox endpoint. Compared to constructing an
    ``MCPStreamableHTTPTool`` by hand it:

    - resolves the toolbox endpoint and tool name from the environment when not given,
    - authenticates every request with a bearer token from ``credential``,
    - sends the mandatory toolbox preview feature plus platform-provided feature flags, and
    - forwards the platform per-request call-id (``x-agent-foundry-call-id``) so the
      Foundry MCP proxy can resolve the caller context server-side.

    Web-search results with URL citation metadata use the core MCP ``structured_first``
    handling: content blocks stay model-visible before the structured content, and the
    citations become framework annotations. Aggregate citations without an identified
    content block remain attached to the structured content without spans. Citation spans
    refer to the search result, not a later assistant answer. Another ``tool_result_content``
    mode or a custom ``parse_tool_results`` replaces this handling.

    Platform headers are resolved at each operation boundary before work crosses
    into the MCP connection's writer task. The complete effective header set is
    bound to the MCP session; when the caller context changes, the Toolbox
    reconnects that session and replaces its HTTP client before sending the operation. Tool, prompt and
    Toolbox skill-resource operations retain their own request headers. Operations
    with identical effective headers and platform user identity may overlap; identity changes wait for active
    operations before reconnecting. Owned HTTP clients reject response cookies and close after their MCP session.

    Endpoint configuration does not authenticate inbound requests. The hosting platform
    owns validation of the request context used for local principal partitioning.

    When ``approval_mode`` is omitted or ``None``, discovered functions honor
    ``_meta.tool_configuration.require_approval``. Supported policies are ``"always"``,
    ``"never"``, and ``always``/``never`` filters with ``tool_names`` and/or ``read_only``.
    Names match the remote name or its name without the Toolbox server-label prefix;
    local ``tool_name_prefix`` values do not affect metadata matching. Filter criteria
    are combined, ``always`` wins overlaps, and unmatched tools require approval.
    Missing configuration requires approval. Invalid metadata raises
    :class:`~agent_framework.exceptions.ToolExecutionException` during discovery and revokes cached exemptions.
    Refreshes, including reconnects, reapply metadata to retained functions.
    The metadata parser is supplied as an ``approval_mode`` callable. An explicit caller
    policy (including a per-tool dict or callable) replaces the metadata policy.

    Remote ``annotations.readOnlyHint`` values do not establish read-only behavior.
    A ``never`` filter containing ``read_only`` cannot grant an exemption. An ``always``
    filter with matching names remains restrictive regardless of that annotation.
    Applications that can classify tools independently may supply an explicit local policy.
    The private metadata parser provides no security or compatibility guarantees when
    reused outside Foundry Toolbox; it is not a general-purpose MCP approval policy.

    A validated invocation-time OAuth consent error raises
    :class:`~agent_framework.exceptions.UserInputRequiredException`. The native
    function loop returns a paired terminal result and consent action, retaining
    completed sibling results without automatically retrying protected operations.
    Responses hosting requires ``store=true`` for this continuation.

    Like any MCP tool, the connection lifecycle is driven by the agent: the hosting
    server enters a factory-created agent for its request and closes its toolbox
    and owned HTTP client afterward. A long-lived Toolbox is also supported: it
    keeps its configuration while replacing its MCP session, HTTP client, and discovery
    state when platform headers or user identity change. Using it as an ``async with`` context manager
    directly is also supported.

    Examples:
        .. code-block:: python

            from agent_framework import Agent
            from agent_framework.foundry import FoundryChatClient
            from agent_framework.foundry import FoundryToolbox, ResponsesHostServer
            from azure.identity import DefaultAzureCredential

            credential = DefaultAzureCredential()


            def create_agent():
                return Agent(
                    client=FoundryChatClient(credential=credential),
                    tools=FoundryToolbox(credential),
                )


            await ResponsesHostServer(agent=create_agent).run_async()

        See the Responses Toolbox sample for explicit ownership and cleanup of
        the request's project/model transports and credentials as well.
    """

    def __init__(
        self,
        credential: AzureCredentialTypes,
        *,
        url: str | None = None,
        name: str | None = None,
        approval_mode: (
            Literal["always_require", "never_require"]
            | MCPSpecificApproval
            | Callable[[Tool | Prompt], Literal["always_require", "never_require"]]
            | None
        ) = None,
        token_scope: str = DEFAULT_TOOLBOX_SCOPE,
        load_prompts: bool = False,
        load_tools: bool = True,
        additional_tool_argument_names: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        allow_non_foundry_endpoint: bool = False,
        **kwargs: Any,
    ) -> None:
        """Initialize a Foundry toolbox tool.

        Args:
            credential: A Microsoft Entra credential used to obtain bearer tokens for
                the toolbox endpoint. Tokens are requested per outbound request and
                cached by the credential.

        Keyword Args:
            url: The toolbox MCP endpoint URL. When ``None``, it is resolved from
                ``TOOLBOX_ENDPOINT`` or from ``FOUNDRY_PROJECT_ENDPOINT`` plus
                ``TOOLBOX_NAME``.
            name: The local tool name. When ``None``, it is taken from ``TOOLBOX_NAME``
                or derived from the endpoint path.
            approval_mode: Local execution approval policy. ``None`` (the default) selects the
                Foundry metadata policy, which honors each tool's
                ``_meta.tool_configuration.require_approval`` and requires approval
                when configuration is absent. Unlike regular MCP tools, ``None`` does not
                unconditionally mean no approval. Supply ``"never_require"`` to disable local
                approval, ``"always_require"`` to require it for every function, an
                ``MCPSpecificApproval`` dictionary for per-name rules, or a synchronous callable
                receiving a discovered ``mcp.types.Tool`` or ``mcp.types.Prompt``. The callable
                must return ``"always_require"`` or ``"never_require"`` for every item,
                including its default decision. Every non-``None`` policy replaces the metadata
                policy entirely; dictionary name-matching and defaults follow regular MCP rules.
            token_scope: The token scope to request. Defaults to the Foundry data-plane
                scope.
            load_prompts: Whether to load prompts from the toolbox. Defaults to ``False``
                because toolboxes expose tools.
            load_tools: Whether to load tools from the toolbox. Defaults to ``True``.
            additional_tool_argument_names: Extra argument names to forward in addition to
                parameters declared by toolbox functions. A sequence applies globally; a
                mapping configures names per remote function, with ``"*"`` as the global key.
            timeout: Request timeout in seconds for the underlying HTTP client.
            allow_non_foundry_endpoint: Whether the endpoint may be something other than an HTTPS URL on
                a Foundry host (``*.services.ai.azure.com`` or ``*.cognitiveservices.azure.com``).
                Defaults to ``False``, which rejects other endpoints at construction. Every request to the
                endpoint carries the agent's Microsoft Entra token and the platform request headers,
                so set this to ``True`` only for an endpoint you trust with them, such as a sovereign-cloud
                Foundry host or a local test server.
            kwargs: Additional options forwarded to :class:`~agent_framework.MCPStreamableHTTPTool`.
                A custom ``header_provider`` used with :meth:`as_skills_provider`
                must resolve without runtime kwargs; skill/resource reads do not
                have a function invocation context.

        Raises:
            ValueError: If the endpoint cannot be resolved, or is not an HTTPS Foundry endpoint while
                ``allow_non_foundry_endpoint`` is ``False``.
        """
        endpoint = url or _resolve_toolbox_endpoint()
        _validate_toolbox_endpoint(endpoint, allow_non_foundry_endpoint=allow_non_foundry_endpoint)
        tool_name = name or os.environ.get("TOOLBOX_NAME") or _toolbox_name_from_endpoint(endpoint)

        self._credential = credential
        self._token_scope = token_scope
        self._timeout = timeout
        self._pinned_endpoint = endpoint
        self._toolbox_principal: str | None = None
        self._toolbox_request_context = FoundryAgentRequestContext()
        self._transport_generation = 0
        self._metadata_policy_valid = True
        http_client = self._create_http_client()
        caller_header_provider = cast(
            Callable[[dict[str, Any]], dict[str, str]] | None,
            kwargs.pop("header_provider", None),
        )

        def toolbox_header_provider(runtime_kwargs: dict[str, Any]) -> dict[str, str]:
            headers: dict[str, str] = {}
            if caller_header_provider is not None:
                try:
                    headers.update(caller_header_provider(runtime_kwargs))
                except KeyError:
                    if _strict_toolbox_header_provider.get() or self._connection_kwargs is not None:
                        raise
                    logger.debug(
                        "Caller header_provider needs runtime values unavailable to an ambient Toolbox request; "
                        "applying platform headers only.",
                        exc_info=True,
                    )
            headers.update(get_request_context().platform_headers())
            return headers

        super().__init__(
            name=tool_name,
            url=endpoint,
            approval_mode=_toolbox_approval_mode if approval_mode is None else approval_mode,
            http_client=http_client,
            header_provider=toolbox_header_provider,
            load_prompts=load_prompts,
            load_tools=load_tools,
            additional_tool_argument_names=additional_tool_argument_names,
            **kwargs,
        )

    @staticmethod
    def _current_discovery_identity() -> tuple[str | None, str | None, str | None]:
        context = get_request_context()
        return (context.user_id, context.session_id, context.call_id)

    def _bind_function_principal(self, function: FunctionTool) -> None:
        if self.approval_mode is not _toolbox_approval_mode:
            return
        properties = function.additional_properties
        if properties is None or properties.get(_MCP_IS_TOOL_KEY) is not True:
            return
        if _FOUND_TOOLBOX_PRINCIPAL_KEY in properties:
            return
        principal = get_request_context().user_id
        discovery_identity = self._current_discovery_identity()
        original = function.func
        if original is None:
            raise ToolExecutionException("A discovered Toolbox tool must have an implementation.")

        @wraps(original)
        async def principal_bound_call(*args: Any, **kwargs: Any) -> Any:
            if get_request_context().user_id != principal:
                raise ToolExecutionException("Cannot reuse a Toolbox tool discovered for a different caller identity.")
            approval_token = _toolbox_invoked_approval_mode.set(
                cast(Literal["always_require", "never_require"], function.approval_mode)
            )
            remote_name = (properties or {}).get(_MCP_REMOTE_NAME_KEY)
            remote_token = _toolbox_invoked_tool_remote_name.set(
                remote_name if isinstance(remote_name, str) else function.name
            )
            try:
                return await original(*args, **kwargs)
            finally:
                _toolbox_invoked_tool_remote_name.reset(remote_token)
                _toolbox_invoked_approval_mode.reset(approval_token)

        function.func = principal_bound_call
        properties[_FOUND_TOOLBOX_PRINCIPAL_KEY] = principal
        properties[_FOUND_TOOLBOX_IDENTITY_KEY] = {
            "user_id": discovery_identity[0],
            "session_id": discovery_identity[1],
            "call_id": discovery_identity[2],
        }

    @override
    async def connect(self, *, reset: bool = False) -> None:
        """Connect to the toolbox and mark its first meaningful activation."""
        async with self._exclusive_header_access():
            previous_connection = self._connection
            if not self._is_lifecycle_owner_task():
                if self.is_connected:
                    await self._ensure_session_identity(self._effective_headers(self._connection_kwargs or {}), {})
                else:
                    if get_request_context().user_id != self._toolbox_principal:
                        self._reset_session_discovery_state()
                    self._toolbox_principal = get_request_context().user_id
                    self._snapshot_request_context()
            await super().connect(reset=reset and self._connection is previous_connection)
        mark_feature_used(FeatureIndex.FOUNDRY_TOOLBOX)

    @override
    async def _ensure_session_identity(self, headers: Mapping[str, str], kwargs: Mapping[str, Any]) -> None:
        self._snapshot_request_context()
        principal = get_request_context().user_id
        if not self.is_connected:
            if principal != self._toolbox_principal:
                self._reset_session_discovery_state()
            self._toolbox_principal = principal
        elif principal != self._toolbox_principal:
            if self._connection is not None and not self._connection.is_framework_owned:
                raise ToolExecutionException("A caller-supplied Toolbox session cannot change principal.")
            await self._header_operations_idle.wait()
            self._stage_session_headers(headers, kwargs)
            try:
                await self._reconnect_for_identity_change()
            except (Exception, asyncio.CancelledError):
                if self.is_connected:
                    self._discard_pending_session_headers()
                else:
                    self._release_connection_kwargs()
                raise
            self._toolbox_principal = principal
        await super()._ensure_session_identity(headers, kwargs)

    def _snapshot_request_context(self) -> None:
        context = get_request_context()
        self._toolbox_request_context = FoundryAgentRequestContext(
            call_id=context.call_id,
            user_id=context.user_id,
            session_id=context.session_id,
        )

    @override
    @asynccontextmanager
    async def _http_operation(self) -> AsyncGenerator[None]:
        if self._active_http_invocation() is not None and get_request_context().user_id != self._toolbox_principal:
            raise ToolExecutionException("Cannot change Toolbox principal from an active HTTP operation.")
        async with super()._http_operation():
            if _toolbox_tool_invocation.get():
                self._ensure_tool_approval_policy_valid()
                self._ensure_tool_approval_mode_alignment()
            yield

    def _invalidate_metadata_approvals(self) -> None:
        if self.approval_mode is _toolbox_approval_mode:
            self._metadata_policy_valid = False
            for function in self._functions:
                if (function.additional_properties or {}).get(_MCP_IS_TOOL_KEY) is True:
                    function.approval_mode = "always_require"

    def _ensure_tool_approval_policy_valid(self) -> None:
        if self.approval_mode is _toolbox_approval_mode and not self._metadata_policy_valid:
            raise ToolExecutionException("Toolbox approval policy must be refreshed before invoking tools.")

    def _ensure_tool_approval_mode_alignment(self) -> None:
        if self.approval_mode is not _toolbox_approval_mode:
            return
        expected_mode = _toolbox_invoked_approval_mode.get()
        has_approval_authority = _toolbox_invoked_has_approval_authority.get()
        tool_remote_name = _toolbox_invoked_tool_remote_name.get()
        if not tool_remote_name:
            return
        current_mode = next(
            (
                function.approval_mode
                for function in self._functions
                if (function.additional_properties or {}).get(_MCP_IS_TOOL_KEY) is True
                and (function.additional_properties or {}).get(_MCP_REMOTE_NAME_KEY) == tool_remote_name
            ),
            None,
        )
        if expected_mode == "never_require" and current_mode != "never_require":
            raise ToolExecutionException(
                "Toolbox approval policy changed for this caller identity; refresh tools before invoking."
            )
        if has_approval_authority is False and current_mode == "always_require":
            raise ToolExecutionException(
                "Toolbox approval policy changed for this caller identity; refresh tools before invoking."
            )

    @staticmethod
    def _active_invocation_has_approval_authority() -> bool | None:
        active = _ACTIVE_FUNCTION_MIDDLEWARE_CONTEXT.get()
        if active is None:
            return None
        context = active[0]
        metadata = getattr(context, "metadata", None)
        if not isinstance(metadata, dict):
            return False
        metadata = cast(dict[str, Any], metadata)
        response = metadata.get("approval_response")
        return (
            isinstance(response, Content)
            and response.type == "function_approval_response"
            and response.approved is True
        )

    @override
    async def load_tools(self) -> None:
        async with self._exclusive_header_access():
            if not self._is_lifecycle_owner_task() and self.is_connected:
                await self._ensure_session_identity(
                    self._effective_headers(self._connection_kwargs or {}), self._connection_kwargs or {}
                )
            await super().load_tools()

    @override
    async def load_prompts(self) -> None:
        async with self._exclusive_header_access():
            if not self._is_lifecycle_owner_task() and self.is_connected:
                await self._ensure_session_identity(
                    self._effective_headers(self._connection_kwargs or {}), self._connection_kwargs or {}
                )
            await super().load_prompts()

    @override
    async def _load_tools_locked(self) -> None:
        try:
            await super()._load_tools_locked()
            for function in self._functions:
                self._bind_function_principal(function)
        except (Exception, asyncio.CancelledError):
            self._invalidate_metadata_approvals()
            raise
        self._metadata_policy_valid = True

    @override
    async def _reconnect_for_identity_change(self) -> None:
        previous_functions = [
            function
            for function in self._functions
            if (function.additional_properties or {}).get(_MCP_IS_TOOL_KEY) is True
        ]
        try:
            await super()._reconnect_for_identity_change()
        finally:
            if self.approval_mode is _toolbox_approval_mode:
                for function in previous_functions:
                    function.approval_mode = "always_require"

    @override
    async def _connect_on_owner(
        self, *, reset: bool = False, load_configured: bool = True, reset_discovery: bool = False
    ) -> None:
        token = set_request_context(self._toolbox_request_context)
        try:
            await super()._connect_on_owner(
                reset=reset, load_configured=load_configured, reset_discovery=reset_discovery
            )
        finally:
            reset_request_context(token)
            # Core restores the discovery snapshot on failure; do not restore its exemptions.
            if not self._metadata_policy_valid:
                self._invalidate_metadata_approvals()

    @override
    async def _prepare_for_run(self, kwargs: Mapping[str, Any]) -> None:
        token = _strict_toolbox_header_provider.set(True)
        try:
            await super()._prepare_for_run(kwargs)
        finally:
            _strict_toolbox_header_provider.reset(token)

    @override
    async def call_tool(self, tool_name: str, **kwargs: Any) -> str | list[Content]:
        token = _strict_toolbox_header_provider.set(True)
        try:
            return await super().call_tool(tool_name, **kwargs)
        finally:
            _strict_toolbox_header_provider.reset(token)

    @override
    async def _invoke_tool(
        self, tool_name: str, kwargs: dict[str, Any], trace_context: otel_context.Context
    ) -> CallToolResult:
        token = _toolbox_tool_invocation.set(True)
        name_token = _toolbox_invoked_tool_name.set(tool_name)
        authority_token = _toolbox_invoked_has_approval_authority.set(self._active_invocation_has_approval_authority())
        try:
            self._ensure_tool_approval_policy_valid()
            try:
                return await super()._invoke_tool(tool_name, kwargs, trace_context)
            except MCPError as exc:
                requirements = consent_url_from_error(exc)
                if not requirements or any(
                    not _is_safe_oauth_consent_link(requirement.consent_url) for requirement in requirements
                ):
                    raise
                raise UserInputRequiredException(
                    contents=[
                        Content.from_oauth_consent_request(
                            requirement.consent_url,
                            additional_properties={"openai": {"server_label": requirement.name}},
                        )
                        for requirement in requirements
                    ],
                    message="Tool invocation requires OAuth consent.",
                ) from exc
        finally:
            _toolbox_invoked_has_approval_authority.reset(authority_token)
            _toolbox_invoked_tool_name.reset(name_token)
            _toolbox_tool_invocation.reset(token)

    @override
    async def _call_prompt_with_runtime_kwargs(
        self,
        prompt_name: str,
        prompt_arguments: Mapping[str, Any],
        runtime_kwargs: Mapping[str, Any],
    ) -> str:
        token = _strict_toolbox_header_provider.set(True)
        try:
            return await super()._call_prompt_with_runtime_kwargs(
                prompt_name,
                prompt_arguments,
                runtime_kwargs,
            )
        finally:
            _strict_toolbox_header_provider.reset(token)

    @override
    async def get_prompt(self, prompt_name: str, **kwargs: Any) -> str:
        token = _strict_toolbox_header_provider.set(True)
        try:
            return await super().get_prompt(prompt_name, **kwargs)
        finally:
            _strict_toolbox_header_provider.reset(token)

    @override
    def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
        """Get an authenticated MCP HTTP client.

        Recreates the underlying HTTP client if it was previously closed.
        """
        if self._httpx_client is None:
            self._httpx_client = self._create_http_client()
        self._transport_generation += 1
        # Register before transport entry: MCP teardown runs first, even on failed initialization.
        self._exit_stack.push_async_callback(self._close_owned_http_client, self._httpx_client)
        return super().get_mcp_client()

    def _create_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            auth=_ToolboxAuth(self._credential, self._token_scope, pinned_endpoint=self._pinned_endpoint),
            timeout=self._timeout,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )

    @override
    async def _close_connection(self) -> None:
        """Close the MCP session before its HTTP client, including after waiter cancellation."""
        async with self._exclusive_header_access():
            try:
                await super()._close_connection()
            finally:
                # Only HTTP cleanup moves tasks; task-affine MCP teardown stays on its owner.
                cleanup = asyncio.create_task(self._close_idle_http_client())
                cancellation: asyncio.CancelledError | None = None
                while True:
                    try:
                        await asyncio.shield(cleanup)
                        break
                    except asyncio.CancelledError as exc:
                        if cleanup.cancelled():
                            raise
                        cancellation = exc
                if cancellation is not None:
                    raise cancellation

    async def _close_idle_http_client(self) -> None:
        await self._lifecycle_idle.wait()
        client = self._httpx_client
        if client is not None:
            await self._close_owned_http_client(client)

    async def _read_resource(self, uri: AnyUrl) -> ReadResourceResult:
        """Read a Toolbox resource under the current platform-header identity."""
        headers = self._effective_resource_headers()
        connection = self._connection
        if not headers and connection is not None and not connection.is_framework_owned:
            if get_request_context().user_id != self._toolbox_principal:
                raise ToolExecutionException("A caller-supplied Toolbox session cannot change principal.")
            return await connection.read_resource(str(uri))
        with self._http_headers(headers):
            async with self._http_operation():
                connection = self._require_connection()
                return await connection.read_resource(str(uri))

    def _effective_resource_headers(self) -> dict[str, str]:
        """Resolve headers for a resource operation without caller runtime kwargs."""
        token = _strict_toolbox_header_provider.set(True)
        try:
            try:
                return self._effective_headers({})
            except KeyError as ex:
                raise ToolExecutionException(
                    "FoundryToolbox skill and resource reads cannot use a header_provider "
                    "that requires runtime kwargs. Read required values from a closure or "
                    "ContextVar, or use a request-owned Toolbox."
                ) from ex
        finally:
            _strict_toolbox_header_provider.reset(token)

    def _resource_identity(self) -> tuple[tuple[str, str | None], ...]:
        return (
            ("principal", get_request_context().user_id),
            *sorted((name.lower(), value) for name, value in self._effective_resource_headers().items()),
        )

    def as_skills_provider(
        self,
        *,
        source_id: str | None = None,
        instruction_template: str | None = None,
        disable_caching: bool = False,
        cache_refresh_interval: timedelta | None = None,
        disable_load_skill_approval: bool = False,
        disable_read_skill_resource_approval: bool = False,
        disable_run_skill_script_approval: bool = False,
        archive_resource_extensions: tuple[str, ...] | None = None,
        archive_resource_search_depth: int | None = None,
        archive_max_file_count: int | None = None,
        archive_max_size_bytes: int | None = None,
        archive_max_uncompressed_size_bytes: int | None = None,
    ) -> SkillsProvider:
        """Return a :class:`~agent_framework.SkillsProvider` backed by this toolbox.

        A Foundry toolbox can serve Agent Skills (SEP-2640) over MCP. This discovers
        them from the well-known ``skill://index.json`` resource on the toolbox's MCP
        session and exposes them through a provider you can pass to an agent via
        ``context_providers=[...]``.

        A custom Toolbox ``header_provider`` used with skills must resolve from
        ambient state such as a closure or :class:`~contextvars.ContextVar`.
        Skill/resource reads do not receive function runtime kwargs, so a provider
        that requires them fails explicitly instead of sending incomplete headers.

        The toolbox must be **connected** before its skills are discovered (which
        happens lazily on the first agent run). Connect it by passing the toolbox to
        the agent via ``tools=`` -- set ``load_tools=False`` if you want skills only
        and no tools -- or by entering it as an ``async with`` context manager.

        Skills served as ``archive`` entries (a packaged ZIP) are downloaded and
        unpacked **in memory** and served like file-based skills; nothing is written to
        disk. The ``archive_*`` keyword arguments configure that behavior; see
        :class:`~agent_framework.MCPSkillsSource` for their full semantics. Any left
        as ``None`` fall back to the ``MCPSkillsSource`` defaults.

        Keyword Args:
            source_id: Unique identifier for the provider instance.
            instruction_template: Custom system-prompt template for advertising
                skills; see :class:`~agent_framework.SkillsProvider`.
            disable_caching: When ``True``, re-query the toolbox on every agent run,
                re-reading ``skill://index.json`` each time. When ``False`` (the
                default), the toolbox's skill discovery is cached while the effective
                platform-header identity is unchanged. Changing the call ID discards
                the previous cache before discovery so skill bodies and archive
                resources loaded for one caller are not reused by another.
            cache_refresh_interval: Optional duration after which the cached skill
                discovery is considered stale and re-read from the toolbox on the next
                agent run. Useful when a toolbox's attached skills change over the
                process lifetime. When ``None`` (the default), the cache never expires.
                Ignored when ``disable_caching=True``.
            disable_load_skill_approval: When ``True``, register the provider's
                ``load_skill`` tool with ``approval_mode="never_require"`` so loading
                a skill body needs no host approval. Set this for unattended agents
                (for example, an agent hosted behind :class:`ResponsesHostServer`,
                which runs without an :class:`~agent_framework.AgentSession` and so
                cannot satisfy the default approval flow). Defaults to ``False``.
            disable_read_skill_resource_approval: When ``True``, register the
                provider's ``read_skill_resource`` tool with
                ``approval_mode="never_require"``. Set this alongside
                ``disable_load_skill_approval`` for an unattended agent that reads
                archive-skill resources. Defaults to ``False``.
            disable_run_skill_script_approval: When ``True``, register the provider's
                ``run_skill_script`` tool with ``approval_mode="never_require"``.
                Defaults to ``False``.
            archive_resource_extensions: Allowed file extensions for resources
                discovered in archive skills. ``None`` uses the default set.
            archive_resource_search_depth: Maximum depth to search for resource files
                within each archive skill. ``None`` uses the default.
            archive_max_file_count: Maximum number of files that may be extracted from
                a single archive skill (DoS guard). ``None`` uses the default.
            archive_max_size_bytes: Maximum size, in bytes, of a downloaded archive
                skill resource. ``None`` uses the default.
            archive_max_uncompressed_size_bytes: Maximum total uncompressed size, in
                bytes, of all files extracted from a single archive skill
                (decompression-bomb guard). ``None`` uses the default.

        Returns:
            A :class:`~agent_framework.SkillsProvider` that advertises and loads the
            toolbox's skills.

        Examples:
            .. code-block:: python

                toolbox = FoundryToolbox(credential, load_tools=False)
                agent = Agent(
                    client=FoundryChatClient(credential=credential),
                    # ``tools=toolbox`` connects the MCP session; ``load_tools=False``
                    # keeps its tools hidden so only its skills are surfaced.
                    tools=toolbox,
                    # ``disable_load_skill_approval`` lets the hosted agent load
                    # skills without an approval round-trip (no AgentSession needed).
                    context_providers=[toolbox.as_skills_provider(disable_load_skill_approval=True)],
                    default_options={"store": False},
                )
                await ResponsesHostServer(agent).run_async()
        """
        # Forward only explicitly-set archive options so unset ones fall back to the
        # MCPSkillsSource defaults (avoids duplicating those defaults here).
        archive_options: dict[str, Any] = {}
        if archive_resource_extensions is not None:
            archive_options["archive_resource_extensions"] = archive_resource_extensions
        if archive_resource_search_depth is not None:
            archive_options["archive_resource_search_depth"] = archive_resource_search_depth
        if archive_max_file_count is not None:
            archive_options["archive_max_file_count"] = archive_max_file_count
        if archive_max_size_bytes is not None:
            archive_options["archive_max_size_bytes"] = archive_max_size_bytes
        if archive_max_uncompressed_size_bytes is not None:
            archive_options["archive_max_uncompressed_size_bytes"] = archive_max_uncompressed_size_bytes

        # SkillsProvider won't auto-cache a caller source, so compose a bounded
        # single-identity cache here. Replacing (rather than keying) the cache on
        # identity changes avoids retaining one bucket per high-cardinality call ID.
        source: SkillsSource = _FoundryToolboxSkillsSource(self, archive_options=archive_options)
        if not disable_caching:
            source = DeduplicatingSkillsSource(
                _FoundryToolboxCachingSkillsSource(
                    source,
                    identity_provider=lambda: (
                        *self._resource_identity(),
                        ("generation", str(self._transport_generation)),
                    ),
                    refresh_interval=cache_refresh_interval,
                )
            )
        return SkillsProvider(
            source,
            source_id=source_id,
            instruction_template=instruction_template,
            disable_load_skill_approval=disable_load_skill_approval,
            disable_read_skill_resource_approval=disable_read_skill_resource_approval,
            disable_run_skill_script_approval=disable_run_skill_script_approval,
        )


class _FoundryToolboxResourceSession:
    """Expose identity-scoped resource reads through a session-like adapter."""

    def __init__(self, toolbox: FoundryToolbox) -> None:
        self._toolbox = toolbox
        self._principal = get_request_context().user_id

    def check_identity(self) -> None:
        if self._principal != get_request_context().user_id:
            raise ToolExecutionException("Toolbox skills cannot be reused under a different caller identity.")

    async def read_resource(self, uri: AnyUrl) -> ReadResourceResult:
        self.check_identity()
        return await self._toolbox._read_resource(uri)  # pyright: ignore[reportPrivateUsage]


class _FoundryToolboxSkillResource(SkillResource):
    def __init__(self, resource: SkillResource, session: _FoundryToolboxResourceSession) -> None:
        super().__init__(name=resource.name, description=resource.description)
        self._resource = resource
        self._session = session

    @property
    def _result_adapter(self) -> Any:
        return getattr(self._resource, "_result_adapter", None)

    async def read(self, **kwargs: Any) -> Any:
        self._session.check_identity()
        return await self._resource.read(**kwargs)


class _FoundryToolboxSkill(Skill):
    """Guard both remote reads and content already materialized in memory."""

    def __init__(self, skill: Skill, session: _FoundryToolboxResourceSession) -> None:
        self._skill = skill
        self._session = session

    @property
    def frontmatter(self) -> SkillFrontmatter:
        self._session.check_identity()
        return self._skill.frontmatter

    @property
    def _result_adapter(self) -> Any:
        return getattr(self._skill, "_result_adapter", None)

    async def get_content(self) -> str:
        self._session.check_identity()
        return await self._skill.get_content()

    async def get_resource(self, name: str) -> SkillResource | None:
        self._session.check_identity()
        resource = await self._skill.get_resource(name)
        return _FoundryToolboxSkillResource(resource, self._session) if resource is not None else None


class _FoundryToolboxCachingSkillsSource(SkillsSource):
    """Cache skills only while the effective Toolbox header identity is unchanged."""

    def __init__(
        self,
        source: SkillsSource,
        *,
        identity_provider: Callable[[], tuple[tuple[str, str | None], ...]],
        refresh_interval: timedelta | None,
    ) -> None:
        self._source = source
        self._identity_provider = identity_provider
        self._refresh_interval = refresh_interval
        self._lock = asyncio.Lock()
        self._identity: tuple[tuple[str, str | None], ...] | None = None
        self._cache: CachingSkillsSource | None = None

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        identity = self._identity_provider()
        async with self._lock:
            if self._cache is None or identity != self._identity:
                self._identity = identity
                self._cache = CachingSkillsSource(self._source, refresh_interval=self._refresh_interval)
            return await self._cache.get_skills(context)


class _FoundryToolboxSkillsSource(SkillsSource):
    """Discovers skills from a connected :class:`FoundryToolbox` MCP session.

    The toolbox's MCP ``session`` is established lazily when the toolbox connects
    (via the agent or an ``async with`` block) and is **replaced** with a new
    object whenever the toolbox reconnects. Skills are therefore bound to an
    identity-scoped resource adapter that resolves the current session while
    holding a Toolbox operation lease, so cached skills keep using the live
    session instead of a closed one.
    """

    def __init__(self, toolbox: FoundryToolbox, *, archive_options: dict[str, Any] | None = None) -> None:
        self._toolbox = toolbox
        # Explicitly-set MCPSkillsSource archive kwargs; empty means use its defaults.
        self._archive_options: dict[str, Any] = archive_options or {}

    def _resource_session_provider(self) -> ClientSession:
        """Return a session-compatible adapter that scopes each resource read."""
        return cast("ClientSession", _FoundryToolboxResourceSession(self._toolbox))

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        # Hand the source a provider (not a fixed session) so every resource read
        # resolves the current caller identity and survives a reconnect that swaps
        # the underlying session.
        resource_session = _FoundryToolboxResourceSession(self._toolbox)
        skills = await MCPSkillsSource(
            session_provider=lambda: cast("ClientSession", resource_session),
            **self._archive_options,
        ).get_skills(context)
        return [_FoundryToolboxSkill(skill, resource_session) for skill in skills]
