# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import _AsyncGeneratorContextManager, asynccontextmanager  # pyright: ignore[reportPrivateUsage]
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit

import httpx2 as httpx
from agent_framework import (
    CachingSkillsSource,
    DeduplicatingSkillsSource,
    MCPSkillsSourceOptions,
    MCPStreamableHTTPTool,
    SkillsProvider,
    SkillsSource,
    SkillsSourceContext,
)
from agent_framework._telemetry import mark_feature_used
from agent_framework.exceptions import ToolExecutionException
from azure.ai.agentserver.core import get_request_context
from mcp.types import Tool
from typing_extensions import override

from ._feature_usage import FeatureIndex

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator
    from datetime import timedelta

    from agent_framework import Content, Skill
    from agent_framework._mcp import MCPSpecificApproval
    from agent_framework._skills import _MCPSkillsOperationScope  # pyright: ignore[reportPrivateUsage]
    from azure.core.credentials import AccessToken, TokenCredential
    from azure.core.credentials_async import AsyncTokenCredential
    from mcp.types import Prompt, ReadResourceResult
    from pydantic import AnyUrl

    AzureCredentialTypes = TokenCredential | AsyncTokenCredential

logger = logging.getLogger(__name__)

# Default Microsoft Entra scope for Foundry data-plane access.
DEFAULT_TOOLBOX_SCOPE = "https://ai.azure.com/.default"
# Default timeout (seconds) for toolbox MCP requests.
_DEFAULT_TIMEOUT = 120.0
_DEFAULT_APPROVAL_MODE: Literal["always_require", "never_require"] = "never_require"
# Environment variable used to inject platform-provided toolbox feature flags.
_TOOLSET_FEATURES_ENV_VAR = "FOUNDRY_AGENT_TOOLSET_FEATURES"
# Mandatory preview feature flag for Foundry toolbox requests.
_MANDATORY_TOOLBOX_FEATURE = "Toolboxes=V1Preview"
_strict_toolbox_header_provider: ContextVar[bool] = ContextVar(
    "strict_toolbox_header_provider",
    default=False,
)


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
    return f"{project_endpoint.rstrip('/')}/toolboxes/{toolbox_name}/mcp?api-version=v1"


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

    def __init__(self, credential: AzureCredentialTypes, scope: str) -> None:
        self._credential = credential
        self._scope = scope
        # Feature flags are startup configuration, matching the .NET toolbox service.
        self._features_header = _build_toolbox_features_header(os.environ.get(_TOOLSET_FEATURES_ENV_VAR))

    def _apply_headers(self, request: httpx.Request, token: AccessToken) -> None:
        request.headers["Authorization"] = f"Bearer {token.token}"
        request.headers["Foundry-Features"] = self._features_header

    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        # azure-core credentials cache the token internally and only refresh near
        # expiry, so calling get_token per request is cheap.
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
        token = self._credential.get_token(self._scope)
        if inspect.isawaitable(token):
            token = await token
        self._apply_headers(request, token)
        yield request


def _toolbox_approval_filter_matches(value: Any, tool: Tool, server_label: Any) -> bool:
    """Validate a Foundry MCP approval filter and match its remote identity and annotations."""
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
    is_read_only = tool.annotations is not None and tool.annotations.read_only_hint is True
    return (names is None or bool(candidate_names.intersection(cast(list[str], names)))) and (
        read_only is None or read_only == is_read_only
    )


def _toolbox_approval_mode(item: Tool | Prompt) -> Literal["always_require", "never_require"]:
    """Resolve Foundry approval metadata for a discovered tool.

    This Foundry-only parser trusts the supplied readOnlyHint for read-only filters;
    it does not verify tool behavior. Reuse elsewhere carries no security or
    compatibility guarantees.
    """
    if not isinstance(item, Tool):
        return _DEFAULT_APPROVAL_MODE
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
        policy: _toolbox_approval_filter_matches(value, item, configuration.get("server_label"))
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

    Platform headers are resolved at each operation boundary before work crosses
    into the MCP connection's writer task. The complete effective header set is
    bound to the MCP session; when the caller context changes, the Toolbox
    reconnects that session before sending the operation. Tool, prompt and
    Toolbox skill-resource operations retain their own request headers. Operations
    with identical effective headers may overlap; identity changes wait for active
    operations before reconnecting.

    ``as_skills_provider()`` scopes its discovery cache to that header identity.
    ``skills_source()`` does not cache discovery; applications that add their own
    cache must isolate it by identity and avoid sharing retained skills across callers.
    Extension-listed skills stay bound to the MCP Client that listed them, so they are
    valid only for the header identity they were listed under: after another identity
    reconnects the Toolbox, re-list them. For concurrent hosted requests, construct one
    Toolbox per request so one request's reconnect cannot invalidate another's skills.

    Because the toolbox endpoint is a first-party Foundry service, forwarding the
    opaque caller token to it is safe.

    When ``approval_mode`` is omitted or ``None``, discovered functions honor
    ``_meta.tool_configuration.require_approval``. Supported policies are ``"always"``,
    ``"never"``, and ``always``/``never`` filters with ``tool_names`` and/or ``read_only``.
    Names match the remote name or its name without the Toolbox server-label prefix;
    local ``tool_name_prefix`` values do not affect metadata matching. Filter criteria
    are combined, ``always`` wins overlaps, and unmatched tools require approval.
    Missing configuration preserves the no-approval default. Invalid metadata raises
    :class:`~agent_framework.exceptions.ToolExecutionException` during discovery.
    Refreshes, including reconnects, reapply metadata to retained functions.
    The metadata parser is supplied as an ``approval_mode`` callable. An explicit caller
    policy (including a per-tool dict or callable) replaces the metadata policy.

    This Foundry-specific integration trusts the supplied ``annotations.readOnlyHint``
    when evaluating ``read_only`` filters, including rules that skip approval. It does
    not independently verify the classification or enforce read-only behavior.
    Applications must trust the classifications supplied through their configured Toolbox.
    The private metadata parser provides no security or compatibility guarantees when
    reused outside Foundry Toolbox; it is not a general-purpose MCP approval policy.

    Like any MCP tool, the connection lifecycle is driven by the agent: the hosting
    server enters a factory-created agent for its request and closes its toolbox
    and owned HTTP client afterward. A long-lived Toolbox is also supported: it
    keeps its configuration and HTTP client while rebinding its MCP session to
    changing platform headers. Using it as an ``async with`` context manager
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
                ``_meta.tool_configuration.require_approval`` and uses the no-approval default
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
            kwargs: Additional options forwarded to :class:`~agent_framework.MCPStreamableHTTPTool`.
                A custom ``header_provider`` used with :meth:`as_skills_provider`
                must resolve without runtime kwargs; skill/resource reads do not
                have a function invocation context.
        """
        endpoint = url or _resolve_toolbox_endpoint()
        tool_name = name or os.environ.get("TOOLBOX_NAME") or _toolbox_name_from_endpoint(endpoint)

        http_client = httpx.AsyncClient(
            auth=_ToolboxAuth(credential, token_scope),
            timeout=timeout,
        )
        self._credential = credential
        self._token_scope = token_scope
        self._timeout = timeout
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

    @override
    async def connect(self, *, reset: bool = False) -> None:
        """Connect to the toolbox and mark its first meaningful activation."""
        await super().connect(reset=reset)
        mark_feature_used(FeatureIndex.FOUNDRY_TOOLBOX)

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
            self._httpx_client = httpx.AsyncClient(
                auth=_ToolboxAuth(self._credential, self._token_scope),
                timeout=self._timeout,
            )
        return super().get_mcp_client()

    @override
    async def _close_connection(self) -> None:
        """Close the MCP session before its HTTP client, including after waiter cancellation."""
        async with self._exclusive_header_access():
            try:
                await super()._close_connection()
            finally:
                # The owner may still need HTTP for teardown after its waiter is cancelled.
                await self._lifecycle_idle.wait()
                client = self._httpx_client
                if client is not None:
                    self._httpx_client = None
                    await client.aclose()

    async def _read_resource(self, uri: AnyUrl) -> ReadResourceResult:
        """Read a Toolbox resource under the current platform-header identity."""
        async with self._toolbox_skills_operation():
            return await self._require_connection().read_resource(str(uri))

    @override
    def _skills_operation_scope(self) -> _MCPSkillsOperationScope:
        return self._toolbox_skills_operation

    @asynccontextmanager
    async def _toolbox_skills_operation(self) -> AsyncGenerator[None]:
        headers = self._effective_resource_headers()
        connection = self._connection
        if not headers and connection is not None and not connection.is_framework_owned:
            yield
            return
        with self._http_headers(headers):
            async with self._http_operation():
                yield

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
        max_discovery_items: int | None = 1_000,
        mcp_skill_discovery_timeout: int | None = 10,
        max_skill_resources: int | None = None,
        max_skill_size_bytes: int | None = None,
        archive_resource_extensions: tuple[str, ...] | None = None,
        archive_resource_search_depth: int | None = None,
        archive_max_file_count: int | None = None,
        archive_max_size_bytes: int | None = None,
        archive_max_uncompressed_size_bytes: int | None = None,
    ) -> SkillsProvider:
        """Return a :class:`~agent_framework.SkillsProvider` backed by this toolbox.

        A Foundry toolbox can serve Agent Skills (SEP-2640) over MCP. This discovers
        them via the Skills extension when registered on the Client and advertised
        by the server, or from the legacy ``skill://index.json`` otherwise. Enable
        the extension on a framework-created Client with
        ``extensions=[MCPSkillsExtension()]`` when constructing the Toolbox.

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
        :class:`~agent_framework.MCPSkillsSourceOptions` for their full semantics. Any
        left as ``None`` fall back to the ``MCPSkillsSourceOptions`` defaults.

        Keyword Args:
            source_id: Unique identifier for the provider instance.
            instruction_template: Custom system-prompt template for advertising
                skills; see :class:`~agent_framework.SkillsProvider`.
            disable_caching: When ``True``, re-query the toolbox on every agent run,
                re-querying the server each time. When ``False`` (the
                default), the toolbox's skill discovery is cached while the effective
                platform-header identity is unchanged. Changing the call ID discards
                the previous cache before discovery so skill bodies and archive
                resources loaded for one caller are not reused by another, and so
                extension-listed skills, which stay bound to the listing Client,
                are re-listed for the new identity.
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
            max_discovery_items: Maximum skills published from an extension listing.
                Defaults to 1,000; ``None`` disables the cap. The SDK fetches all
                pages before the cap is applied.
            mcp_skill_discovery_timeout: Maximum whole seconds for fetching the complete
                extension ``skills/list`` catalog. Defaults to 10; ``None`` disables
                the timeout.
            max_skill_resources: Maximum resources per extension-listed skill.
                ``None`` uses the source default.
            max_skill_size_bytes: Maximum combined resource size per extension-listed
                skill. ``None`` uses the source default.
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

        Raises:
            ValueError: If an ``archive_*`` limit is invalid; see
                :class:`~agent_framework.MCPSkillsSourceOptions`.

        Examples:
            .. code-block:: python

                from agent_framework import MCPSkillsExtension


                def create_agent() -> Agent:
                    # Listed skills stay bound to the Client that listed them, so build
                    # one Toolbox per request rather than sharing it across requests.
                    toolbox = FoundryToolbox(credential, load_tools=False, extensions=[MCPSkillsExtension()])
                    return Agent(
                        client=FoundryChatClient(credential=credential),
                        # ``tools=toolbox`` connects the MCP session; ``load_tools=False``
                        # keeps its tools hidden so only its skills are surfaced.
                        tools=toolbox,
                        # ``disable_load_skill_approval`` lets the hosted agent load
                        # skills without an approval round-trip (no AgentSession needed).
                        context_providers=[toolbox.as_skills_provider(disable_load_skill_approval=True)],
                        default_options={"store": False},
                    )


                await ResponsesHostServer(agent=create_agent).run_async()
        """
        source_options: dict[str, Any] = {
            "max_discovery_items": max_discovery_items,
            "mcp_skill_discovery_timeout": mcp_skill_discovery_timeout,
        }
        if max_skill_resources is not None:
            source_options["max_skill_resources"] = max_skill_resources
        if max_skill_size_bytes is not None:
            source_options["max_skill_size_bytes"] = max_skill_size_bytes
        if archive_resource_extensions is not None:
            source_options["archive_resource_extensions"] = archive_resource_extensions
        if archive_resource_search_depth is not None:
            source_options["archive_resource_search_depth"] = archive_resource_search_depth
        if archive_max_file_count is not None:
            source_options["archive_max_file_count"] = archive_max_file_count
        if archive_max_size_bytes is not None:
            source_options["archive_max_size_bytes"] = archive_max_size_bytes
        if archive_max_uncompressed_size_bytes is not None:
            source_options["archive_max_uncompressed_size_bytes"] = archive_max_uncompressed_size_bytes

        # SkillsProvider won't auto-cache a caller source, so compose a bounded
        # single-identity cache here. Replacing (rather than keying) the cache on
        # identity changes avoids retaining one bucket per high-cardinality call ID.
        # The live connection is part of the identity because listed skills stay
        # bound to the Client that listed them, even after a same-header reconnect.
        source: SkillsSource = self.skills_source(MCPSkillsSourceOptions(**source_options))
        if not disable_caching:
            source = DeduplicatingSkillsSource(
                _FoundryToolboxCachingSkillsSource(
                    source,
                    header_identity_provider=lambda: tuple(
                        sorted((name.lower(), value) for name, value in self._effective_resource_headers().items())
                    ),
                    connection_provider=lambda: self._connection,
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


class _FoundryToolboxCachingSkillsSource(SkillsSource):
    """Cache skills only while the Toolbox header identity and live connection are unchanged."""

    def __init__(
        self,
        source: SkillsSource,
        *,
        header_identity_provider: Callable[[], tuple[tuple[str, str], ...]],
        connection_provider: Callable[[], object | None],
        refresh_interval: timedelta | None,
    ) -> None:
        self._source = source
        self._header_identity_provider = header_identity_provider
        self._connection_provider = connection_provider
        self._refresh_interval = refresh_interval
        self._lock = asyncio.Lock()
        self._header_identity: tuple[tuple[str, str], ...] | None = None
        self._connection: object | None = None
        self._cache: CachingSkillsSource | None = None

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        header_identity = self._header_identity_provider()
        async with self._lock:
            connection = self._connection_provider()
            if self._cache is None or header_identity != self._header_identity or connection is not self._connection:
                self._header_identity = header_identity
                self._cache = CachingSkillsSource(self._source, refresh_interval=self._refresh_interval)
            skills = await self._cache.get_skills(context)
            # Record the connection that served the listing; a header-driven reconnect
            # inside the operation scope may have replaced the one observed above.
            self._connection = self._connection_provider()
            return skills
