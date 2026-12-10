# Copyright (c) Microsoft. All rights reserved.

"""Share request parsing, session storage, and approvals between Foundry agent hosts."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import secrets
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import dataclass
from typing import Any, Generic, Literal, Protocol, TypeAlias, TypeGuard, cast

from agent_framework import (
    AgentRunInputs,
    AgentSession,
    ChatOptions,
    Content,
    Message,
    SessionStore,
    SupportsAgentRun,
    WorkflowAgent,
)
from agent_framework._tools import (
    _bind_approval_response_to_pending_request,  # pyright: ignore[reportPrivateUsage]
    _load_collected_approval_response_ids,  # pyright: ignore[reportPrivateUsage]
    _load_pending_approval_ids,  # pyright: ignore[reportPrivateUsage]
    _load_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
    _load_queued_approval_ids,  # pyright: ignore[reportPrivateUsage]
    _store_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
)
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext
from azure.ai.agentserver.core.storage import (
    FoundryStateStore,
    FoundryStorageConflictError,
    FoundryStoragePreconditionError,
)
from azure.ai.agentserver.responses.models import CreateResponse
from typing_extensions import TypeVar

from . import RESPONSES_ALLOWED_REQUEST_FIELDS
from ._shared import (
    AgentRequestT,
    AgentSessionConflictError,
    FoundryRequestScope,
    InvalidHostedRequest,
    RequestT,
    StoreProvider,
    _call_factory,  # pyright: ignore[reportPrivateUsage]
    _InputParserFailure,  # pyright: ignore[reportPrivateUsage]
    _InvalidContinuationError,  # pyright: ignore[reportPrivateUsage]
    _InvalidTurnError,  # pyright: ignore[reportPrivateUsage]
    _ParserContractError,  # pyright: ignore[reportPrivateUsage]
    _request_call_style,  # pyright: ignore[reportPrivateUsage]
    _store_name,  # pyright: ignore[reportPrivateUsage]
    _store_scope,  # pyright: ignore[reportPrivateUsage]
)

logger = logging.getLogger(__name__)


ExtraFieldsPolicy: TypeAlias = Literal["ignore", "warn", "error"]


OptionsT = TypeVar("OptionsT", bound="ChatOptions[Any]", default="ChatOptions[None]", covariant=True)


@dataclass(frozen=True)
class ParsedHostedAgentRequest(Generic[OptionsT]):
    """One hosted agent turn parsed from a Responses or Invocations request.

    Both agent hosts accept a sync or async ``parse_input(request)`` returning this type. It runs once per
    request, before an agent factory and the agent. ``messages`` and ``options`` map to
    ``agent.run(messages, options=...)``; run options override the agent's ``default_options`` key by key, so
    return only the options callers may set. ``stream`` and ``background`` are host transport controls and are
    never passed as run options. Raise ``InvalidHostedRequest`` for a client-visible error; other parser
    exceptions are reported as internal failures.
    Specify a provider-specific ``ChatOptions`` type to enable option autocomplete.
    Pass an empty dictionary when this turn has no options.

    Args:
        messages: Microsoft Agent Framework message input for this turn, as accepted by ``agent.run``.
        options: Common or provider-specific chat options for this turn, separate from the agent's defaults.
            These are ``TypedDict`` values, not runtime-validated configuration objects. The default parsers
            never populate them; a custom parser owns which request values become run options.
        stream: Whether the caller receives a streamed response. ``None`` uses the protocol default:
            the native request's flag for Responses and ``False`` for Invocations.
        background: Whether the caller requested background execution. ``None`` uses the protocol default:
            the native request's flag for Responses and ``False`` for Invocations.

    Raises:
        TypeError: If the messages, options, or transport controls have invalid types.
    """

    messages: AgentRunInputs
    options: OptionsT
    stream: bool | None = None
    background: bool | None = None

    def __post_init__(self) -> None:
        if not (
            isinstance(self.messages, (str, Content, Message))
            or (
                isinstance(self.messages, Sequence)
                and all(isinstance(message, (str, Content, Message)) for message in self.messages)
            )
        ):
            raise TypeError(
                "ParsedHostedAgentRequest.messages must be a string, Content, Message, or a sequence of them."
            )
        if not isinstance(self.options, Mapping) or any(not isinstance(key, str) for key in self.options):
            raise TypeError("ParsedHostedAgentRequest.options must be a mapping with string keys.")
        if self.stream is not None and not isinstance(self.stream, bool):
            raise TypeError("ParsedHostedAgentRequest.stream must be a boolean or None.")
        if self.background is not None and not isinstance(self.background, bool):
            raise TypeError("ParsedHostedAgentRequest.background must be a boolean or None.")


async def parse_agent_turn(
    parser: Callable[[RequestT], ParsedHostedAgentRequest[OptionsT] | Awaitable[ParsedHostedAgentRequest[OptionsT]]],
    request: RequestT,
) -> ParsedHostedAgentRequest[OptionsT]:
    """Run a sync or async developer parser and validate its result type.

    Raises:
        InvalidHostedRequest: If the parser rejects the caller's input.
        _InputParserFailure: If the developer parser raises another exception.
        _ParserContractError: If the parser returns a value other than ParsedHostedAgentRequest.
    """
    try:
        result = parser(request)
        parsed = await result if inspect.isawaitable(result) else result
    except InvalidHostedRequest:
        raise
    except Exception as exc:
        raise _InputParserFailure("parse_input raised an exception.") from exc
    if not isinstance(parsed, ParsedHostedAgentRequest):
        raise _ParserContractError("parse_input must return ParsedHostedAgentRequest.")
    return parsed


def apply_extra_fields_policy(policy: ExtraFieldsPolicy, fields: Iterable[str], *, protocol: str) -> None:
    """Warn about, silently ignore, or reject request fields that the default parser does not consume."""
    if policy == "ignore":
        return
    names = sorted(set(fields))
    if not names:
        return
    message = f"These {protocol} request fields are not allowed by the default input parser: {', '.join(names)}."
    if policy == "error":
        raise ValueError(f"{message} Supply parse_input to consume them.")
    logger.warning("%s They will be ignored. Supply parse_input to consume them.", message)


def response_extra_fields(request: CreateResponse) -> list[str]:
    """Name caller-supplied Responses fields that the default agent parser does not consume."""
    return sorted(
        name for name, value in request.items() if value is not None and name not in RESPONSES_ALLOWED_REQUEST_FIELDS
    )


def validate_extra_fields_policy(policy: str) -> ExtraFieldsPolicy:
    """Reject misspelled extra-field policies at host construction."""
    policies: dict[str, ExtraFieldsPolicy] = {"ignore": "ignore", "warn": "warn", "error": "error"}
    if policy not in policies:
        raise ValueError("extra_fields must be 'ignore', 'warn', or 'error'.")
    return policies[policy]


class AgentFactory(Protocol[AgentRequestT]):
    """Create a request-owned agent from a request passed by the name ``request``."""

    def __call__(self, *, request: AgentRequestT) -> SupportsAgentRun | Awaitable[SupportsAgentRun]:
        """Create an agent, optionally using the current request."""
        ...


AgentSource: TypeAlias = (
    SupportsAgentRun | AgentFactory[RequestT] | Callable[[RequestT], SupportsAgentRun | Awaitable[SupportsAgentRun]]
)


def is_agent(value: object) -> TypeGuard[SupportsAgentRun]:
    return not inspect.isclass(value) and isinstance(value, SupportsAgentRun)


def validate_agent_source(source: object) -> None:
    if is_agent(source):
        _validate_agent_type(source)
        return
    if not callable(source):
        raise TypeError("agent must be an agent instance or a callable that creates one.")
    _request_call_style(source, "agent")


def _validate_agent_type(agent: SupportsAgentRun) -> None:
    if isinstance(agent, WorkflowAgent):
        raise TypeError(
            "Agent hosts do not support WorkflowAgent. Use ResponsesWorkflowHostServer or "
            "InvocationsWorkflowHostServer with a factory returning a native Workflow."
        )


async def resolve_agent(source: AgentSource[RequestT], request: RequestT) -> SupportsAgentRun:
    """Resolve an agent instance or request-scoped agent factory."""
    if is_agent(source):
        _validate_agent_type(source)
        return source

    factory = cast(Callable[..., Any], source)
    result = _call_factory(factory, request, _request_call_style(factory, "agent"))
    agent = await result if inspect.isawaitable(result) else result
    if not is_agent(agent):
        raise TypeError("The agent factory must return an object implementing SupportsAgentRun.")
    _validate_agent_type(agent)
    return agent


# Matches the AgentServer SDK switch between Foundry storage and the local file backend.
_FOUNDRY_HOSTING_ENVIRONMENT = "FOUNDRY_HOSTING_ENVIRONMENT"


class _FoundryStateStoreCache:
    """Reuse resolved hosted Foundry state-store clients across requests.

    Resolving a hosted store costs a client, a credential, and a store-metadata round trip. Cached
    clients share one credential and one HTTP connection pool owned by this cache. Request
    identity stays per call because the SDK reads platform headers from the active request
    context on every operation. The local file backend and scopes beyond the cache limit are
    opened and closed per operation.
    """

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max_entries
        self._entries: dict[str, asyncio.Task[FoundryStateStore]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._credential: Any = None
        self._session: Any = None
        self._closed = False
        self._active_operations = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def active(self) -> bool:
        """Whether operations should use cached clients instead of opening a store per operation."""
        return not self._closed and bool(os.environ.get(_FOUNDRY_HOSTING_ENVIRONMENT))

    def _bind_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError(
                "Foundry state-store providers must be used on the event loop where their cache was initialized."
            )
        return loop

    @asynccontextmanager
    async def open_store(self, name: str) -> AsyncGenerator[FoundryStateStore]:
        """Yield a cached store under a lease, or an operation-scoped store when the cache is full."""
        loop = self._bind_loop()
        if self._closed:
            raise RuntimeError("The Foundry state-store cache is closed.")
        task = self._entries.get(name)
        if task is None and len(self._entries) >= self._max_entries:
            store = await FoundryStateStore.get_or_create(name, user_isolation=True)
            async with store:
                yield store
            return

        self._active_operations += 1
        self._idle.clear()
        if task is None:
            task = loop.create_task(self._resolve(name))
            task.add_done_callback(lambda done: self._discard_failed(name, done))
            self._entries[name] = task
        try:
            # A cancelled waiter must not cancel resolution shared with other waiters.
            store = await asyncio.shield(task)
            yield store
        finally:
            self._active_operations -= 1
            if self._active_operations == 0:
                self._idle.set()

    def _discard_failed(self, name: str, task: asyncio.Task[FoundryStateStore]) -> None:
        if not task.cancelled() and task.exception() is None:
            return
        if self._entries.get(name) is task:
            del self._entries[name]

    async def _resolve(self, name: str) -> FoundryStateStore:
        from aiohttp import ClientSession, DummyCookieJar
        from azure.core.pipeline.transport import AioHttpTransport
        from azure.identity.aio import DefaultAzureCredential

        if self._credential is None:
            self._credential = DefaultAzureCredential()
        if self._session is None:
            # Match azure-core's default aiohttp session settings.
            self._session = ClientSession(trust_env=True, cookie_jar=DummyCookieJar(), auto_decompress=False)
        # A non-owning transport lets each client close without closing the shared pool.
        return await FoundryStateStore.get_or_create(
            name,
            self._credential,
            user_isolation=True,
            transport=AioHttpTransport(session=self._session, session_owner=False),
        )

    async def aclose(self) -> None:
        """Close cached clients and shared resources after active operations release their leases."""
        if self._closed:
            return
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError(
                "Foundry state-store providers must be closed on the event loop where their cache was initialized."
            )
        self._closed = True
        tasks = list(self._entries.values())
        credential, session = self._credential, self._session
        self._entries.clear()
        self._credential = None
        self._session = None
        for task in tasks:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self._idle.wait()
            for result in results:
                if not isinstance(result, BaseException):
                    await result.aclose()
        finally:
            try:
                if session is not None:
                    await session.close()
            finally:
                if credential is not None:
                    await credential.close()


class FoundryAgentSessionStore(SessionStore):
    """Agent session store backed by the `FoundryStateStore`."""

    DEFAULT_ROOT_SCOPE = "agent_sessions"

    def __init__(
        self,
        platform_context: FoundryAgentRequestContext,
        *,
        store_name: str | None = None,
        scope: FoundryRequestScope | None = None,
    ) -> None:
        """Initialize session storage.

        Args:
            platform_context: The request-scoped platform context.
            store_name: Logical state-store name. Defaults to `agent_sessions`.
            scope: Trusted Foundry request scope for sandbox-specific storage.
        """
        if store_name is not None and (not isinstance(store_name, str) or not store_name.strip()):
            raise ValueError("store_name must be a non-empty string")
        self.platform_context = platform_context
        self._store_name = self.DEFAULT_ROOT_SCOPE if store_name is None else store_name
        self._scope = scope
        self._etags: dict[str, str | None] = {}
        self._store_cache: _FoundryStateStoreCache | None = None

    @asynccontextmanager
    async def _open_store(self) -> AsyncGenerator[FoundryStateStore]:
        name = _store_name(self._store_name, self._scope)
        if self._store_cache is not None and self._store_cache.active:
            async with self._store_cache.open_store(name) as store:
                yield store
            return
        store = await FoundryStateStore.get_or_create(name, user_isolation=True)
        async with store:
            yield store

    async def get(self, session_id: str) -> AgentSession | None:
        async with self._open_store() as store:
            item = await store.get_item(session_id, call_id=self.platform_context.call_id)
        if item is None:
            self._etags[session_id] = None
            return None
        if not item.etag:
            raise RuntimeError("Foundry agent session storage returned a loaded session without an ETag.")
        self._etags[session_id] = item.etag
        return AgentSession.from_dict(item.value)

    async def set(self, session_id: str, session: AgentSession) -> None:
        async with self._open_store() as store:
            try:
                etag = self._etags.get(session_id)
                if etag is not None:
                    result = await store.set_item(
                        session_id, session.to_dict(), if_match=etag, call_id=self.platform_context.call_id
                    )
                elif self._scope is not None or session_id in self._etags:
                    result = await store.create_item(
                        session_id, session.to_dict(), call_id=self.platform_context.call_id
                    )
                else:
                    result = await store.set_item(session_id, session.to_dict(), call_id=self.platform_context.call_id)
            except (FoundryStorageConflictError, FoundryStoragePreconditionError) as exc:
                raise AgentSessionConflictError from exc
        if not result.etag:
            raise RuntimeError("Foundry agent session storage did not return an ETag after saving.")
        self._etags[session_id] = result.etag

    async def delete(self, session_id: str) -> None:
        async with self._open_store() as store:
            await store.delete_item(session_id, call_id=self.platform_context.call_id)
        self._etags.pop(session_id, None)


class AgentSessionStoreProvider(StoreProvider[SessionStore]):
    """Provide agent session store for the active hosting environment.

    This defaults to using the `FoundryAgentSessionStore` in all environments. The provider reuses
    resolved Foundry state-store clients across requests and owns their shared credential and
    connection pool; call `aclose` to release them. Hosts close the default provider they create.
    """

    def __init__(self, *, store_name: str | None = None) -> None:
        """Initialize the provider.

        Args:
            store_name: Logical state-store name. Defaults to `agent_sessions`.
        """
        if store_name is not None and (not isinstance(store_name, str) or not store_name.strip()):
            raise ValueError("store_name must be a non-empty string")
        self._store_name = store_name
        self._store_cache = _FoundryStateStoreCache()

    def get_store_for_scope(
        self, *, scope: FoundryRequestScope | None, platform_context: FoundryAgentRequestContext
    ) -> SessionStore:
        """Create a session store using a host's already validated scope.

        Hosts use this after protocol-specific identity resolution, when the configuration alone cannot
        identify the sandbox. ``get_store`` retains its strict configuration-based scope validation.

        Args:
            scope: Trusted user and sandbox scope resolved by the protocol host, or ``None`` for the
                unscoped local store.
            platform_context: The current request's storage authorization context.
        """
        store = FoundryAgentSessionStore(
            platform_context,
            store_name=self._store_name,
            scope=scope,
        )
        store._store_cache = self._store_cache  # pyright: ignore[reportPrivateUsage]
        return store

    async def aclose(self) -> None:
        """Release cached store clients, their credential, and their connection pool.

        Call this on the event loop where the provider cache was first used. Closing waits for
        active cached operations; later requests open and close stores per operation.
        """
        await self._store_cache.aclose()

    def get_store(self, *, config: AgentConfig, platform_context: FoundryAgentRequestContext) -> SessionStore:
        """Get agent session store for the requested hosting environment."""
        return self.get_store_for_scope(scope=_store_scope(config, platform_context), platform_context=platform_context)


# A caller-facing ID names one issued occurrence, not a later request with the same native ID.
_NATIVE_APPROVAL_OCCURRENCE_KEY = "_foundry_approval_occurrence"


# Private session state: caller-facing approval ID -> issued native request and occurrence.
_NATIVE_APPROVAL_ALIASES_KEY = "_foundry_approval_aliases"


class _ApprovalOutputError(ValueError):
    """The approval requests that an agent emitted do not match its pending state. The message is host-authored."""


def _issued_approval_occurrences(session: AgentSession) -> dict[str, str]:
    """Return the issued, still-unanswered native approvals keyed by request ID with their occurrence IDs."""
    pending_requests = _load_pending_approval_requests(session)
    collected = _load_collected_approval_response_ids(session)
    issued: dict[str, str] = {}
    for request_id in _load_pending_approval_ids(session):
        pending_request = pending_requests.get(request_id)
        occurrence_id = (
            None
            if pending_request is None
            else pending_request.additional_properties.get(_NATIVE_APPROVAL_OCCURRENCE_KEY)
        )
        if request_id not in collected and isinstance(occurrence_id, str) and occurrence_id:
            issued[request_id] = occurrence_id
    return issued


def _approval_aliases(session: AgentSession) -> dict[str, dict[str, str]] | None:
    """Return the issued caller-facing approval IDs whose native approval request is still pending.

    Aliases for an earlier occurrence of a still-pending request are kept so a stale reply is reported as
    stale; aliases are dropped once their request is no longer pending. ``None`` means the session predates
    alias recording, so only the in-handler check can validate replies.
    """
    raw_aliases = session.state.get(_NATIVE_APPROVAL_ALIASES_KEY)
    if not isinstance(raw_aliases, Mapping):
        return None
    pending_ids = _load_pending_approval_ids(session)
    aliases: dict[str, dict[str, str]] = {}
    for wire_id, raw_alias in cast(Mapping[object, object], raw_aliases).items():
        if not isinstance(wire_id, str) or not isinstance(raw_alias, Mapping):
            continue
        alias = cast(Mapping[object, object], raw_alias)
        request_id = alias.get("request_id")
        occurrence_id = alias.get("occurrence_id")
        if isinstance(request_id, str) and isinstance(occurrence_id, str) and request_id in pending_ids:
            aliases[wire_id] = {"request_id": request_id, "occurrence_id": occurrence_id}
    return aliases


def _store_approval_aliases(session: AgentSession, aliases: Mapping[str, Mapping[str, str]]) -> None:
    session.state[_NATIVE_APPROVAL_ALIASES_KEY] = {wire_id: dict(alias) for wire_id, alias in aliases.items()}


def _record_emitted_approvals(session: AgentSession, emitted: Sequence[Content]) -> list[tuple[Content, str]]:
    """Check the approval requests that an agent emitted against its native pending state.

    Every emitted request must equal the pending snapshot that the agent recorded in the session, and the
    agent must emit every pending request that no middleware queued. A request that passes gets an occurrence
    ID on its pending snapshot. Returns the snapshot and the occurrence ID of each emitted request, in order.

    Raises:
        _ApprovalOutputError: If the agent's output does not match its pending state.
    """
    pending = _load_pending_approval_requests(session)
    pending_ids = _load_pending_approval_ids(session)
    eligible_ids = pending_ids - _load_queued_approval_ids(session)
    emitted_ids = [request.id for request in emitted]
    if len(set(emitted_ids)) != len(emitted_ids):
        raise _ApprovalOutputError("The agent emitted duplicate approval requests.")
    recorded_requests: list[tuple[Content, str]] = []
    assigned_occurrence = False
    for request in emitted:
        if request.id in pending_ids and request.id not in eligible_ids:
            raise _ApprovalOutputError("The agent emitted an approval request that is not currently pending.")
        recorded = pending.get(request.id) if request.id in pending_ids else None
        comparable = Content.from_dict(recorded.to_dict()) if recorded is not None else None
        compared = Content.from_dict(request.to_dict())
        if comparable is not None:
            comparable.additional_properties.pop(_NATIVE_APPROVAL_OCCURRENCE_KEY, None)
        compared.additional_properties.pop(_NATIVE_APPROVAL_OCCURRENCE_KEY, None)
        if (
            request.id is None
            or recorded is None
            or recorded.function_call is None
            or comparable is None
            or comparable.to_dict() != compared.to_dict()
        ):
            raise _ApprovalOutputError(
                "The agent emitted an approval request without matching native pending state. "
                "Use native agent/session approval handling before the run completes."
            )
        occurrence_id = recorded.additional_properties.get(_NATIVE_APPROVAL_OCCURRENCE_KEY)
        if not isinstance(occurrence_id, str) or not occurrence_id:
            occurrence_id = secrets.token_hex(16)
            recorded.additional_properties[_NATIVE_APPROVAL_OCCURRENCE_KEY] = occurrence_id
            assigned_occurrence = True
        recorded_requests.append((recorded, occurrence_id))

    if any(
        (recorded := pending.get(request_id)) is None
        or not isinstance(recorded.additional_properties.get(_NATIVE_APPROVAL_OCCURRENCE_KEY), str)
        or not recorded.additional_properties.get(_NATIVE_APPROVAL_OCCURRENCE_KEY)
        for request_id in eligible_ids
    ):
        raise _ApprovalOutputError("The agent must emit every unqueued pending approval request in the batch.")
    if assigned_occurrence:
        _store_pending_approval_requests(session, list(pending.values()))
    return recorded_requests


def issue_approval_requests(session: AgentSession, emitted: Sequence[Content]) -> list[Content]:
    """Give each approval request that the agent emitted a new caller-facing ID, and record it in the session.

    Returns one copy of each request for the caller: its ``id`` is the caller-facing ID, and it carries no
    private host property.

    Raises:
        _ApprovalOutputError: If the agent's output does not match its pending state.
    """
    recorded_requests = _record_emitted_approvals(session, emitted)
    aliases = _approval_aliases(session) or {}
    issued: list[Content] = []
    for recorded, occurrence_id in recorded_requests:
        request_id = f"apr_{secrets.token_hex(16)}"
        aliases[request_id] = {"request_id": cast(str, recorded.id), "occurrence_id": occurrence_id}
        issued.append(_caller_copy(recorded, request_id))
    _store_approval_aliases(session, aliases)
    return issued


def _caller_copy(recorded: Content, request_id: str) -> Content:
    """Copy a pending approval request for the caller, with its caller-facing ID and no private host property."""
    projection = copy(recorded)
    projection.id = request_id
    projection.additional_properties = {
        key: value for key, value in recorded.additional_properties.items() if key != _NATIVE_APPROVAL_OCCURRENCE_KEY
    }
    return projection


def unanswered_approval_requests(session: AgentSession) -> list[Content]:
    """Return a caller copy of each issued approval request that still waits for a decision.

    Each copy carries the caller-facing ID that was issued last for it. A turn that leaves approvals pending,
    and emits no new approval request, sends these again so that the caller sees what the agent waits for.
    """
    aliases = _approval_aliases(session) or {}
    issued = _issued_approval_occurrences(session)
    pending = _load_pending_approval_requests(session)
    request_ids: dict[str, str] = {}
    for request_id, alias in aliases.items():
        if issued.get(alias["request_id"]) == alias["occurrence_id"]:
            # A later entry for the same request replaces an earlier one.
            request_ids[alias["request_id"]] = request_id
    return [
        _caller_copy(request, request_ids[native_id])
        for native_id, request in pending.items()
        if native_id in request_ids
    ]


def bind_approval_replies(session: AgentSession, replies: Sequence[Content]) -> list[Content]:
    """Check a batch of approval replies against the issued requests, and return the decisions for the agent.

    Only the ``id`` and the ``approved`` decision of a reply are read. The function call comes from the pending
    request in the session, so a caller cannot change the call that it approves. The check changes no state.

    Raises:
        InvalidHostedRequest: If a reply names no issued pending request, names an earlier occurrence, has no
            boolean decision, or if the batch is not exactly the batch that was issued.
    """
    aliases = _approval_aliases(session) or {}
    issued = _issued_approval_occurrences(session)
    pending = _load_pending_approval_requests(session)
    decisions: dict[str, Content] = {}
    for reply in replies:
        alias = aliases.get(reply.id) if isinstance(reply.id, str) else None
        request = pending.get(alias["request_id"]) if alias is not None else None
        if alias is None or request is None or issued.get(alias["request_id"]) != alias["occurrence_id"]:
            raise _InvalidContinuationError("An approval reply does not match a pending approval request.")
        if alias["request_id"] in decisions:
            raise _InvalidContinuationError("Duplicate approval replies are not allowed.")
        if type(reply.approved) is not bool:
            raise _InvalidTurnError("An approval reply requires a boolean decision.")
        decision = Content(
            "function_approval_response",
            id=alias["request_id"],
            approved=reply.approved,
            function_call=request.function_call,
        )
        bound = _bind_approval_response_to_pending_request(decision, session, consume=False)
        if bound is None:
            raise _InvalidContinuationError("An approval reply does not match a pending approval request.")
        decision.function_call = bound.function_call
        decisions[alias["request_id"]] = decision
    if set(decisions) != set(issued):
        raise _InvalidContinuationError("Answer exactly the complete pending approval request batch that was issued.")
    return list(decisions.values())


def prune_approval_aliases(session: AgentSession) -> None:
    """Drop the caller-facing IDs of requests that are no longer pending."""
    aliases = _approval_aliases(session)
    if aliases is not None:
        _store_approval_aliases(session, aliases)
