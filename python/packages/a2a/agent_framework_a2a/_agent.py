# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import base64
import json
import uuid
import warnings
from collections.abc import AsyncIterable, Awaitable, Mapping, Sequence
from enum import Enum
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Final, Literal, TypeAlias, TypedDict, cast, overload

import httpx
from a2a.client import Client, ClientConfig, ClientFactory, minimal_agent_card
from a2a.client.auth.interceptor import AuthInterceptor
from a2a.client.interceptors import AfterArgs, BeforeArgs, ClientCallInterceptor
from a2a.types import (
    AgentCard,
    Artifact,
    GetTaskRequest,
    SendMessageRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.types import Message as A2AMessage
from a2a.types import Part as A2APart
from a2a.types import Role as A2ARole
from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    BaseAgent,
    Content,
    ContinuationToken,
    HistoryProvider,
    Message,
    ResponseStream,
    ServiceSessionId,
    SessionContext,
    normalize_messages,
    prepend_agent_framework_to_user_agent,
)
from agent_framework._telemetry import mark_feature_used
from agent_framework._types import (
    AgentRunInputs,
    _copy_operation_state,  # pyright: ignore[reportPrivateUsage]
    _set_operation_state,  # pyright: ignore[reportPrivateUsage]
)
from agent_framework.exceptions import AgentInvalidRequestException
from agent_framework.observability import AgentTelemetryLayer
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct

from ._agent_card_validation import AllowedAgentCardHosts, filter_agent_card_interfaces
from ._feature_usage import FeatureIndex
from ._utils import AGENT_FRAMEWORK_METADATA_KEY, get_uri_data

_A2A_METADATA_KEY: Final = "a2a"
_LEGACY_A2A_METADATA_KEY: Final = "a2a_metadata"


class _Unset(Enum):
    UNSET = "UNSET"


_UNSET: Final = _Unset.UNSET


class _OriginalAgentCardInterceptor(ClientCallInterceptor):
    """Pass the original card to interceptors while the client uses a filtered card."""

    def __init__(self, interceptor: ClientCallInterceptor, agent_card: AgentCard) -> None:
        self._interceptor = interceptor
        self._agent_card = agent_card

    async def before(self, args: BeforeArgs) -> None:
        args.agent_card = self._agent_card
        await self._interceptor.before(args)

    async def after(self, args: AfterArgs) -> None:
        args.agent_card = self._agent_card
        await self._interceptor.after(args)


class A2AServiceSessionId(TypedDict):
    """Durable A2A continuation state stored in ``AgentSession.service_session_id``."""

    context_id: str
    task_id: str | None
    task_state: TaskState | None


def _with_operation_state(
    update: AgentResponseUpdate,
    state: Literal["in_progress", "terminal"],
) -> AgentResponseUpdate:
    """Attach framework-internal resumable-operation state."""
    _set_operation_state(update, state)
    return update


def _a2a_metadata_properties(metadata: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return canonical and compatibility A2A metadata entries."""
    if not metadata:
        return None
    return {
        _A2A_METADATA_KEY: metadata,
        _LEGACY_A2A_METADATA_KEY: metadata,
    }


def _read_a2a_metadata(additional_properties: Mapping[str, Any]) -> Any:
    """Read canonical A2A metadata, warning only for legacy-only input."""
    if _A2A_METADATA_KEY in additional_properties:
        return additional_properties[_A2A_METADATA_KEY]
    if _LEGACY_A2A_METADATA_KEY not in additional_properties:
        return None
    warnings.warn(
        "additional_properties['a2a_metadata'] is deprecated; use additional_properties['a2a'] instead.",
        FutureWarning,
        stacklevel=3,  # Skip this helper and the adapter conversion frame.
    )
    return additional_properties[_LEGACY_A2A_METADATA_KEY]


class A2AAgentSession(AgentSession):
    """Session for A2A-based agents.

    Extends AgentSession with A2A protocol-specific state: context_id for
    conversation tracking, task_id for the most recent task, and task_state
    for detecting input-required continuations vs. task refinements.

    Attributes:
        context_id: The A2A conversation context identifier.
        task_id: The most recent task ID returned by the remote agent.
        task_state: The state of the most recent task (e.g., completed, input-required).
    """

    _CONTEXT_ID_KEY = "a2a_context_id"
    _TASK_ID_KEY = "a2a_task_id"
    _TASK_STATE_KEY = "a2a_task_state"

    def __init__(
        self,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        task_state: TaskState | None = None,
    ) -> None:
        """Initialize the A2A agent session.

        Keyword Args:
            context_id: Optional A2A context ID for conversation tracking.
            task_id: Optional task ID from a previous interaction.
            task_state: Optional state of the most recent task.
        """
        warnings.warn(
            "A2AAgentSession is deprecated and will be removed in a future version. "
            "Use AgentSession with service_session_id=A2AServiceSessionId(...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.context_id: str | None = context_id
        self.task_id: str | None = task_id
        self.task_state: TaskState | None = task_state
        service_session_id: str | ServiceSessionId | None = None
        if context_id is not None:
            service_session_id = A2AServiceSessionId(
                context_id=context_id,
                task_id=task_id,
                task_state=task_state,
            )
        super().__init__(service_session_id=service_session_id)

    def to_dict(self) -> dict[str, Any]:
        """Serialize session to a plain dict for storage/transfer."""
        self._sync_service_session_id()
        data = super().to_dict()
        if self.context_id is not None:
            data[self._CONTEXT_ID_KEY] = self.context_id
        if self.task_id is not None:
            data[self._TASK_ID_KEY] = self.task_id
        if self.task_state is not None:
            data[self._TASK_STATE_KEY] = self.task_state
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> A2AAgentSession:
        """Restore session from a previously serialized dict.

        Args:
            data: Dict from a previous ``to_dict()`` call.

        Returns:
            Restored A2AAgentSession instance.
        """
        data = dict(data)  # defensive copy
        context_id = data.pop(cls._CONTEXT_ID_KEY, None)
        task_id = data.pop(cls._TASK_ID_KEY, None)
        task_state_value = data.pop(cls._TASK_STATE_KEY, None)

        # TaskState is a protobuf enum (int values); store and restore as-is
        task_state: TaskState | None = task_state_value if task_state_value is not None else None

        # Delegate state deserialization to the base class
        base_session = AgentSession.from_dict(data)
        base_service_session = base_session.service_session_id
        if isinstance(base_service_session, Mapping):
            mapped_context_id = base_service_session.get("context_id")
            if isinstance(mapped_context_id, str):
                context_id = context_id or mapped_context_id
            mapped_task_id = base_service_session.get("task_id")
            if isinstance(mapped_task_id, str):
                task_id = task_id or mapped_task_id
            mapped_task_state = base_service_session.get("task_state")
            if isinstance(mapped_task_state, int):
                task_state = task_state if task_state is not None else cast(TaskState, mapped_task_state)
        elif isinstance(base_service_session, str):
            context_id = context_id or base_service_session

        session = cls(
            context_id=context_id,
            task_id=task_id,
            task_state=task_state,
        )
        session._session_id = base_session.session_id
        session.state.update(base_session.state)
        return session

    def _sync_service_session_id(self) -> None:
        """Keep compatibility fields and ``service_session_id`` aligned."""
        if self.context_id is None:
            self.service_session_id = None
            return
        self.service_session_id = A2AServiceSessionId(
            context_id=self.context_id,
            task_id=self.task_id,
            task_state=self.task_state,
        )


class A2AContinuationToken(ContinuationToken):
    """Continuation token for A2A protocol long-running tasks."""

    task_id: str
    """A2A protocol task ID."""
    context_id: str
    """A2A protocol context ID."""


TERMINAL_TASK_STATES = [
    TaskState.TASK_STATE_COMPLETED,
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_CANCELED,
    TaskState.TASK_STATE_REJECTED,
]
IN_PROGRESS_TASK_STATES = [
    TaskState.TASK_STATE_SUBMITTED,
    TaskState.TASK_STATE_WORKING,
    TaskState.TASK_STATE_INPUT_REQUIRED,
    TaskState.TASK_STATE_AUTH_REQUIRED,
]

A2AStreamItem: TypeAlias = StreamResponse


# Largest magnitude at which every integer is exactly representable as the double protobuf Struct uses.
_MAX_EXACT_STRUCT_INT = 2**53


def _parse_exact_int(text: str) -> int:
    value = int(text)
    if abs(value) > _MAX_EXACT_STRUCT_INT:
        raise ValueError(f"integer {text[:20]} is outside the exactly representable range of a protobuf Struct")
    return value


def _reject_non_str_keys(value: Any) -> None:
    """Recursively raise if any mapping key is not a ``str``, since JSON would silently coerce it."""
    if isinstance(value, Mapping):
        for key, item in cast("Mapping[Any, Any]", value).items():
            if not isinstance(key, str):
                raise TypeError(f"mapping keys must be str, got {type(key).__name__}: {key!r}")
            _reject_non_str_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in cast("Sequence[Any]", value):
            _reject_non_str_keys(item)


def _to_struct_safe_json(values: Mapping[str, Any]) -> dict[str, Any]:
    """Return a JSON round-tripped copy of ``values`` that a protobuf ``Struct`` can carry exactly.

    Raises:
        TypeError: If a value is not JSON-compatible or a mapping key is not a ``str``.
        ValueError: If a value is NaN, infinite, an out-of-range integer, or otherwise unrepresentable.
        OverflowError: If a number is too large for a protobuf ``Struct``.
    """
    # json.dumps coerces non-str keys (for example 1 and "1" collide), so reject them before the round trip.
    _reject_non_str_keys(values)
    # allow_nan=False rejects NaN and infinities, and parse_int rejects integers a Struct would round.
    round_tripped = cast(
        "dict[str, Any]", json.loads(json.dumps(dict(values), allow_nan=False), parse_int=_parse_exact_int)
    )
    # Dry run so any remaining Struct conversion failure (for example an unpaired surrogate) surfaces here.
    Struct().update(round_tripped)
    return round_tripped


class A2AAgent(AgentTelemetryLayer, BaseAgent):
    """Agent2Agent (A2A) protocol implementation.

    Wraps an A2A Client to connect the Agent Framework with external A2A-compliant agents
    via HTTP/JSON-RPC. Converts framework Messages to A2A Messages on send, and converts
    A2A responses (Messages/Tasks) back to framework types. Inherits BaseAgent capabilities
    while managing the underlying A2A protocol communication.

    Can be initialized with a URL, AgentCard, or existing A2A Client instance.
    """

    AGENT_PROVIDER_NAME: Final[str] = "A2A"

    def __init__(
        self,
        *,
        name: str | None = None,
        id: str | None = None,
        description: str | None = None,
        agent_card: AgentCard | None = None,
        url: str | None = None,
        client: Client | None = None,
        http_client: httpx.AsyncClient | None = None,
        auth_interceptor: AuthInterceptor | None = None,
        timeout: float | httpx.Timeout | None = None,
        supported_protocol_bindings: list[Literal["JSONRPC", "GRPC", "HTTP+JSON"] | str] | None = None,
        forwarded_kwargs: Sequence[str] | None = None,
        allowed_hosts: Sequence[str] | Literal[_Unset.UNSET] | None = _UNSET,
        allow_insecure_http: bool | Literal[_Unset.UNSET] = _UNSET,
        **kwargs: Any,
    ) -> None:
        """Initialize the A2AAgent.

        Keyword Args:
            name: The name of the agent. Defaults to agent_card.name if agent_card is provided.
            id: The unique identifier for the agent, will be created automatically if not provided.
            description: A brief description of the agent's purpose. Defaults to agent_card.description
                if agent_card is provided.
            agent_card: The agent card for the agent. When the agent builds its own client from the card,
                ``allowed_hosts`` is required and only the card's interface URLs that pass validation are used.
                Treat cards fetched from a remote peer as untrusted: they decide where requests, prompts, and any
                credentials from ``auth_interceptor`` or ``http_client`` are sent. Interface URLs containing user
                information are rejected so card credentials cannot override caller authentication.
            url: The URL for the A2A server. A caller-supplied URL is trusted and is not checked against
                ``allowed_hosts``.
            client: The A2A client for the agent.
            http_client: Optional httpx.AsyncClient to use. Agent-created clients do not persist
                response cookies; supplied clients retain their configured cookie behavior and
                remain caller-owned, including when ``client`` is also supplied. When ``client`` is
                omitted, a supplied HTTP client must have ``follow_redirects=False``. Keep redirects
                disabled for the lifetime of the agent so requests stay on the selected endpoint.
            auth_interceptor: Optional authentication interceptor for secured endpoints.
            timeout: Request timeout configuration. Can be a float (applied to all timeout components),
                httpx.Timeout object (for full control), or None (uses 10.0s connect, 60.0s read,
                10.0s write, 5.0s pool - optimized for A2A operations).
            supported_protocol_bindings: List of protocol bindings to use for transport negotiation.
                Known values: "JSONRPC", "GRPC", "HTTP+JSON". Defaults to ["JSONRPC"].
                The A2A spec treats this as an open-form string, so custom bindings are also accepted.
            forwarded_kwargs: Names of keys to forward to the remote A2A server. Keys are looked up in
                the ``function_invocation_kwargs`` and ``client_kwargs`` passed to :meth:`run` and sent
                in ``SendMessageRequest.metadata`` under ``"agent_framework"``. The default (``None``)
                sends nothing. Values must be JSON-compatible with finite numbers and integers within
                +/-2**53 (protobuf ``Struct`` stores numbers as doubles), otherwise
                ``AgentInvalidRequestException`` is raised. The receiving ``A2AExecutor`` decides
                which keys it accepts.
            allowed_hosts: Hosts that the ``agent_card`` interface URLs may point to. Required when the agent
                creates its client from ``agent_card``; not accepted otherwise. Each entry is a DNS name or IP
                literal with an optional port (bracket IPv6 literals that include a port), for example
                ``"agent.example.com"`` or ``"agent.example.com:8443"``. An entry without a port allows any port
                on that host. ``None`` allows any host; an empty sequence allows none. Interfaces that point
                elsewhere are skipped, and ``ValueError`` is raised if none remain.
            allow_insecure_http: Also accept ``http`` interface URLs from ``agent_card``, for example for local
                development. By default only absolute ``https`` URLs are used. This option is only accepted when
                creating the client from ``agent_card``.
            kwargs: any additional properties, passed to BaseAgent.

        Raises:
            ValueError: If neither ``agent_card`` nor ``url`` is provided, if ``allowed_hosts`` is missing or
                invalid when the client is created from ``agent_card``, if ``allowed_hosts`` or
                ``allow_insecure_http`` is explicitly provided when the client is not created from ``agent_card``,
                or if the card lists no acceptable interface URL. Also raised if ``http_client`` has redirects
                enabled and ``client`` is omitted.
            TypeError: If ``allowed_hosts`` is a single string instead of a sequence of hosts.
        """
        creates_client_from_card = client is None and agent_card is not None
        if client is None and http_client is not None and http_client.follow_redirects:
            raise ValueError("'http_client' must have follow_redirects=False when A2AAgent creates its A2A client.")
        if not creates_client_from_card and (allowed_hosts is not _UNSET or allow_insecure_http is not _UNSET):
            raise ValueError(
                "'allowed_hosts' and 'allow_insecure_http' apply only when A2AAgent creates its client from "
                "'agent_card'."
            )
        validated_hosts: AllowedAgentCardHosts | None = None
        if creates_client_from_card:
            if allowed_hosts is _UNSET:
                raise ValueError(
                    "'allowed_hosts' is required when A2AAgent creates its client from 'agent_card'. List the hosts "
                    "the card's interface URLs may point to, or pass None to allow any host."
                )
            if allowed_hosts is not None:
                validated_hosts = AllowedAgentCardHosts(allowed_hosts)

        # Default name/description from agent_card when not explicitly provided
        if agent_card is not None:
            if name is None:
                name = agent_card.name
            if description is None:
                description = agent_card.description

        super().__init__(id=id, name=name, description=description, **kwargs)
        self._forwarded_kwargs: frozenset[str] = frozenset(forwarded_kwargs or ())
        self._http_client: httpx.AsyncClient | None = http_client
        # Only HTTP clients created by this agent are closed on exit.
        self._close_http_client = False
        self._timeout_config = self._create_timeout_config(timeout)
        bindings = supported_protocol_bindings if supported_protocol_bindings is not None else ["JSONRPC"]
        if client is not None:
            self.client = client
            self._non_streaming_client: Client | None = None
            return
        interceptor_agent_card: AgentCard | None = None
        if agent_card is None:
            if url is None:
                raise ValueError("Either agent_card or url must be provided")
            # Create minimal agent card from URL
            agent_card = minimal_agent_card(url, bindings)
        else:
            interceptor_agent_card = agent_card
            agent_card = filter_agent_card_interfaces(
                agent_card,
                allowed_hosts=validated_hosts,
                allow_insecure_http=allow_insecure_http is True,
            )

        # Create or use provided httpx client
        if http_client is None:
            headers = prepend_agent_framework_to_user_agent()
            http_client = httpx.AsyncClient(
                timeout=self._timeout_config,
                headers=headers,
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
            )
            self._http_client = http_client  # Store for cleanup
            self._close_http_client = True

        interceptors: list[ClientCallInterceptor] | None = [auth_interceptor] if auth_interceptor is not None else None
        if interceptor_agent_card is not None and interceptors is not None:
            interceptors = [
                _OriginalAgentCardInterceptor(interceptor, interceptor_agent_card) for interceptor in interceptors
            ]

        # Create streaming client (SSE transport for stream=True)
        streaming_config = ClientConfig(
            httpx_client=http_client,
            streaming=True,
            supported_protocol_bindings=bindings,
        )
        # Create non-streaming client (single request/response for stream=False)
        non_streaming_config = ClientConfig(
            httpx_client=http_client,
            streaming=False,
            supported_protocol_bindings=bindings,
        )
        streaming_factory = ClientFactory(streaming_config)
        non_streaming_factory = ClientFactory(non_streaming_config)

        # Attempt transport negotiation with the provided agent card
        try:
            self.client = streaming_factory.create(agent_card, interceptors=interceptors)
            self._non_streaming_client = non_streaming_factory.create(
                agent_card,
                interceptors=interceptors,
            )
        except Exception as transport_error:
            # Transport negotiation failed - fall back to minimal agent card with JSONRPC
            fallback_url = agent_card.supported_interfaces[0].url if agent_card.supported_interfaces else url
            if not fallback_url:
                raise ValueError(
                    "A2A transport negotiation failed and no fallback URL is available. "
                    "Provide a 'url' argument or ensure 'agent_card.supported_interfaces' "
                    "contains at least one interface with a URL."
                ) from transport_error
            fallback_card = minimal_agent_card(fallback_url, bindings)
            try:
                self.client = streaming_factory.create(fallback_card, interceptors=interceptors)
                self._non_streaming_client = non_streaming_factory.create(
                    fallback_card,
                    interceptors=interceptors,
                )
            except Exception as fallback_error:
                raise RuntimeError(
                    f"A2A transport negotiation failed. "
                    f"Primary error: {transport_error}. "
                    f"Fallback error: {fallback_error}"
                ) from transport_error

    def _create_timeout_config(self, timeout: float | httpx.Timeout | None) -> httpx.Timeout:
        """Create httpx.Timeout configuration from user input.

        Args:
            timeout: User-provided timeout configuration

        Returns:
            Configured httpx.Timeout object
        """
        if timeout is None:
            # Default timeout configuration (preserving original values)
            return httpx.Timeout(
                connect=10.0,  # 10 seconds to establish connection
                read=60.0,  # 60 seconds to read response (A2A operations can take time)
                write=10.0,  # 10 seconds to send request
                pool=5.0,  # 5 seconds to get connection from pool
            )
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            # Simple timeout (ints are accepted per PEP 484's numeric tower)
            return httpx.Timeout(timeout)
        if isinstance(timeout, httpx.Timeout):
            # Full timeout configuration provided by user
            return timeout
        msg = f"Invalid timeout type: {type(timeout)}. Expected float, httpx.Timeout, or None."
        raise TypeError(msg)

    async def __aenter__(self) -> A2AAgent:
        """Async context manager entry."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """Async context manager exit with httpx client cleanup."""
        # Close our httpx client if we created it
        if self._http_client is not None and self._close_http_client:
            await self._http_client.aclose()

    @staticmethod
    def _build_service_session_id(
        *,
        context_id: str,
        task_id: str | None,
        task_state: TaskState | None,
    ) -> A2AServiceSessionId:
        return A2AServiceSessionId(
            context_id=context_id,
            task_id=task_id,
            task_state=task_state,
        )

    def _extract_a2a_session_state(
        self,
        session: AgentSession | None,
    ) -> tuple[str | None, str | None, TaskState | None]:
        """Extract A2A continuation state from supported session shapes."""
        if session is None:
            return None, None, None
        if isinstance(session, A2AAgentSession):
            return session.context_id, session.task_id, session.task_state
        if (service_session_id := session.service_session_id) is None:
            return None, None, None
        if isinstance(service_session_id, str):
            return service_session_id, None, None
        return (
            service_session_id.get("context_id"),
            service_session_id.get("task_id"),
            service_session_id.get("task_state"),
        )

    def _validate_context(self, session: AgentSession | None, context_id: str | None) -> None:
        """Ensure a context_id returned by the A2A agent matches the session's context_id.

        Args:
            session: The session the run was started with, if any.
            context_id: The context_id returned by the A2A agent, if any.

        Raises:
            RuntimeError: If the session is already bound to a different context_id.
        """
        existing_context_id, _, _ = self._extract_a2a_session_state(session)
        if existing_context_id is not None and context_id and existing_context_id != context_id:
            raise RuntimeError(
                f"The context_id returned from the A2A agent ('{context_id}') "
                f"differs from the session's context_id ('{existing_context_id}')."
            )

    def _get_otel_conversation_id(self, session: AgentSession | None) -> str | None:
        """Return A2A context_id as OpenTelemetry conversation id."""
        context_id, _, _ = self._extract_a2a_session_state(session)
        return context_id

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
        continuation_token: A2AContinuationToken | None = None,
        background: bool = False,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[True],
        session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
        continuation_token: A2AContinuationToken | None = None,
        background: bool = False,
        **kwargs: Any,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
        continuation_token: A2AContinuationToken | None = None,
        background: bool = False,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        """Get a response from the agent.

        Args:
            messages: The message(s) to send to the agent.

        Keyword Args:
            stream: Whether to stream the response. Defaults to False.
            session: The conversation session associated with the message(s).
            function_invocation_kwargs: Keyword arguments for tool invocation. Only the keys named in
                ``forwarded_kwargs`` are sent to the server, nothing otherwise.
            client_kwargs: Keyword arguments for the chat client. Only the keys named in
                ``forwarded_kwargs`` are sent to the server, nothing otherwise.
            kwargs: Additional compatibility keyword arguments.
                A2AAgent does not use these values directly.
            continuation_token: Optional token to resume a long-running task
                instead of starting a new one.
            background: When True, in-progress task updates surface continuation
                tokens so the caller can poll or resubscribe later. When False
                (default), the agent internally waits for the task to complete.

        Returns:
            When stream=False: An Awaitable[AgentResponse].
            When stream=True: A ResponseStream of AgentResponseUpdate items.
        """
        normalized_messages = normalize_messages(messages)

        # Use non-streaming transport for non-streaming calls when available.
        # This sends a single HTTP request/response instead of opening an SSE
        # connection, matching the protocol's intent for synchronous operations.
        active_client = (
            self._non_streaming_client if (not stream and self._non_streaming_client is not None) else self.client
        )

        if continuation_token is not None:
            a2a_stream: AsyncIterable[A2AStreamItem] = self.client.subscribe(
                SubscribeToTaskRequest(id=continuation_token["task_id"])
            )
            input_request_occurrence_id = continuation_token["task_id"]
        else:
            if not normalized_messages:
                context_id, task_id, task_state = self._extract_a2a_session_state(session)
                message = f"A2A agent {self.name!r} requires a real message or an explicit continuation token."
                if context_id is not None or task_id is not None or task_state is not None:
                    task_context = [
                        f"context_id={context_id!r}",
                        f"task_id={task_id!r}",
                        f"task_state={TaskState.Name(task_state) if task_state is not None else None}",
                    ]
                    message = f"{message} Session context: {', '.join(task_context)}."
                raise AgentInvalidRequestException(message)
            a2a_message = self._prepare_message_for_a2a(normalized_messages[-1], session=session)
            input_request_occurrence_id = a2a_message.message_id
            request = SendMessageRequest(message=a2a_message)
            forwarded = self._get_forwarded_kwargs(function_invocation_kwargs, client_kwargs)
            if forwarded:
                request.metadata.update({AGENT_FRAMEWORK_METADATA_KEY: forwarded})
            if background and not stream:
                # return_immediately only applies to non-streaming (message/send)
                request.configuration.return_immediately = True
            a2a_stream = active_client.send_message(request)

        provider_session = session
        if provider_session is None and self.context_providers:
            provider_session = AgentSession()

        session_context = SessionContext(
            session_id=provider_session.session_id if provider_session else None,
            service_session_id=provider_session.service_session_id if provider_session else None,
            input_messages=normalized_messages or [],
            options={},
        )

        response = ResponseStream(
            self._map_a2a_stream(
                a2a_stream,
                background=background,
                emit_intermediate=stream,
                input_request_occurrence_id=input_request_occurrence_id,
                session=provider_session,
                session_context=session_context,
            ),
            finalizer=AgentResponse.from_updates,
        )
        if stream:
            return response
        return response.get_final_response()

    async def _map_a2a_stream(
        self,
        a2a_stream: AsyncIterable[A2AStreamItem],
        *,
        background: bool = False,
        emit_intermediate: bool = False,
        input_request_occurrence_id: str,
        session: AgentSession | None = None,
        session_context: SessionContext | None = None,
    ) -> AsyncIterable[AgentResponseUpdate]:
        """Map raw A2A protocol items to AgentResponseUpdates.

        Args:
            a2a_stream: The raw A2A event stream.

        Keyword Args:
            background: When False, in-progress task updates are silently
                consumed (the stream keeps iterating until a terminal state).
                When True, they are yielded with a continuation token.
            emit_intermediate: When True, in-progress status updates that
                carry message content are yielded to the caller.  Typically
                set for streaming callers so non-streaming consumers only
                receive terminal task outputs.
            input_request_occurrence_id: Stable identity for message-less input requests observed in this run.
            session: The agent session for context providers.
            session_context: The session context for context providers.
        """
        mark_feature_used(FeatureIndex.A2A)

        if session_context is None:
            session_context = SessionContext(input_messages=[], options={})

        # Run before_run providers (forward order)
        for provider in self.context_providers:
            if isinstance(provider, HistoryProvider) and not provider.load_messages:
                continue
            if session is None:
                raise RuntimeError("Provider session must be available when context providers are configured.")
            await provider.before_run(
                agent=self,
                session=session,
                context=session_context,
                state=session.state.setdefault(provider.source_id, {}),
            )

        all_updates: list[AgentResponseUpdate] = []
        seen_user_input_request_ids: set[str] = set()
        emitted_message_ids_by_task: dict[str, set[str]] = {}
        emitted_unscoped_message_ids: set[str] = set()
        streamed_artifact_ids_by_task: dict[str, set[str]] = {}
        artifact_ids_by_task: dict[str, set[str]] = {}
        # Working snapshots intentionally emit no public message ID. Track their
        # content in the current aggregation group separately from durable IDs.
        working_message_ids: set[tuple[str, str]] = set()
        group_message_id: str | None = None
        group_role: str | None = None

        def append_update(update: AgentResponseUpdate, working_id: tuple[str, str] | None = None) -> None:
            nonlocal group_message_id, group_role
            if update.contents or update.role is not None or update.message_id is not None:
                # Match the role/ID grouping used by AgentResponse.from_updates.
                new_group = bool(
                    (update.message_id and group_message_id and update.message_id != group_message_id)
                    or (update.role and group_role and update.role != group_role)
                )
                if new_group:
                    working_message_ids.clear()
                    group_message_id = None
                    group_role = None
                elif update.merge_mode == "replace":
                    for task_id, message_id in working_message_ids:
                        emitted_message_ids_by_task[task_id].discard(message_id)
                    working_message_ids.clear()
                group_message_id = update.message_id or group_message_id
                group_role = update.role or group_role or "assistant"
                if working_id is not None:
                    working_message_ids.add(working_id)
            all_updates.append(update)

        last_task_id: str | None = None
        last_context_id: str | None = None
        last_task_state: TaskState | None = None
        # In non-streaming mode, accumulate intermediate status content so it
        # can be surfaced when the terminal event arrives (mirroring v0.3.x
        # behavior where the full Task history was available at completion).
        pending_updates_by_task: dict[str, list[AgentResponseUpdate]] = {}
        async for item in a2a_stream:
            payload_type = item.WhichOneof("payload")
            if payload_type == "message":
                # Process A2A Message
                msg = item.message
                self._validate_context(session, msg.context_id)
                message_task_id = msg.task_id or last_task_id
                emitted_message_ids = (
                    emitted_message_ids_by_task.setdefault(message_task_id, set())
                    if message_task_id
                    else emitted_unscoped_message_ids
                )
                if msg.context_id:
                    last_context_id = msg.context_id
                metadata = MessageToDict(msg.metadata) if msg.metadata else None
                if msg.message_id and (
                    msg.message_id in emitted_message_ids
                    or (not msg.task_id and msg.message_id in emitted_unscoped_message_ids)
                ):
                    if metadata:
                        update = AgentResponseUpdate(
                            contents=[],
                            additional_properties=_a2a_metadata_properties(metadata),
                            raw_representation=msg,
                        )
                        if all_updates:
                            update.continuation_token = all_updates[-1].continuation_token
                            _copy_operation_state(all_updates[-1], update)
                        append_update(update)
                        yield update
                    continue
                contents = self._parse_contents_from_a2a(msg.parts, merge_mode="replace")
                update = AgentResponseUpdate(
                    contents=contents,
                    role="assistant" if msg.role == A2ARole.ROLE_AGENT else "user",
                    response_id=msg.message_id or str(uuid.uuid4()),
                    message_id=msg.message_id,
                    merge_mode="replace",
                    additional_properties=_a2a_metadata_properties(metadata),
                    raw_representation=msg,
                )
                append_update(update)
                yield update
                if msg.message_id:
                    emitted_message_ids.add(msg.message_id)
            elif payload_type == "task":
                task = item.task
                self._validate_context(session, task.context_id)
                last_task_id = task.id
                if task.context_id:
                    last_context_id = task.context_id
                last_task_state = task.status.state
                known_artifact_ids = artifact_ids_by_task.setdefault(task.id, set())
                if task.status.state in TERMINAL_TASK_STATES:
                    known_artifact_ids.update(artifact.artifact_id for artifact in task.artifacts)
                updates = self._updates_from_task(
                    task,
                    background=background,
                    emit_intermediate=emit_intermediate,
                    input_request_occurrence_id=input_request_occurrence_id,
                    streamed_artifact_ids=streamed_artifact_ids_by_task.get(task.id),
                    known_artifact_ids=known_artifact_ids,
                    emitted_message_ids=(
                        emitted_message_ids_by_task.setdefault(task.id, set()) | emitted_unscoped_message_ids
                    ),
                )
                updates = self._deduplicate_user_input_request_updates(updates, seen_user_input_request_ids)
                working_id = None
                if emit_intermediate and task.status.state in IN_PROGRESS_TASK_STATES:
                    message_id = task.status.message.message_id
                    if message_id and any(update.contents for update in updates):
                        if message_id not in emitted_message_ids_by_task[task.id]:
                            working_id = (task.id, message_id)
                        emitted_message_ids_by_task[task.id].add(message_id)
                if task.status.state in TERMINAL_TASK_STATES:
                    streamed_artifact_ids_by_task.pop(task.id, None)
                    # If the terminal Task has no content, flush accumulated updates
                    if not updates or all(not u.contents for u in updates):
                        pending = pending_updates_by_task.pop(task.id, [])
                        for update in pending:
                            append_update(update)
                            yield update
                    else:
                        pending_updates_by_task.pop(task.id, None)
                for update in updates:
                    append_update(update, working_id)
                    yield update
                if task.status.state in TERMINAL_TASK_STATES:
                    protocol_messages = [task.status.message]
                    if task.history and not task.artifacts:
                        protocol_messages.append(task.history[-1])
                    for message in protocol_messages:
                        if not message.message_id:
                            continue
                        public_id = (
                            f"message:{message.message_id}"
                            if message.message_id in known_artifact_ids
                            else message.message_id
                        )
                        if any(
                            update.contents
                            and update.message_id == public_id
                            and update.message_id not in known_artifact_ids
                            for update in updates
                        ):
                            emitted_message_ids_by_task[task.id].add(message.message_id)
                            working_message_ids.discard((task.id, message.message_id))
            elif payload_type == "status_update":
                status_event = item.status_update
                self._validate_context(session, status_event.context_id)
                last_task_id = status_event.task_id
                if status_event.context_id:
                    last_context_id = status_event.context_id
                last_task_state = status_event.status.state
                updates = self._updates_from_task_update_event(
                    status_event,
                    background=background,
                    input_request_occurrence_id=input_request_occurrence_id,
                    emitted_message_ids=(
                        emitted_message_ids_by_task.setdefault(status_event.task_id, set())
                        | emitted_unscoped_message_ids
                    ),
                    artifact_ids=artifact_ids_by_task.get(status_event.task_id),
                )
                updates = self._deduplicate_user_input_request_updates(updates, seen_user_input_request_ids)
                if (
                    status_event.status.HasField("message")
                    and status_event.status.message.message_id
                    and any(update.contents for update in updates)
                ):
                    emitted_message_ids_by_task.setdefault(status_event.task_id, set()).add(
                        status_event.status.message.message_id
                    )
                is_terminal = status_event.status.state in TERMINAL_TASK_STATES
                is_input_required = status_event.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
                if emit_intermediate:
                    for update in updates:
                        append_update(update)
                        yield update
                elif is_terminal or is_input_required:
                    if updates and any(update.contents for update in updates):
                        # Terminal/input-required event with content — discard accumulated intermediates
                        pending_updates_by_task.pop(status_event.task_id, None)
                        for update in updates:
                            append_update(update)
                            yield update
                    elif is_terminal:
                        # Terminal event with no content — flush accumulated updates before its metadata marker.
                        pending = pending_updates_by_task.pop(status_event.task_id, [])
                        for update in pending:
                            append_update(update)
                            yield update
                        for update in updates:
                            append_update(update)
                            yield update
                else:
                    # Non-streaming intermediate: accumulate for later
                    if updates:
                        pending_updates_by_task.setdefault(status_event.task_id, []).extend(updates)
            elif payload_type == "artifact_update":
                artifact_event = item.artifact_update
                self._validate_context(session, artifact_event.context_id)
                last_task_id = artifact_event.task_id
                if artifact_event.context_id:
                    last_context_id = artifact_event.context_id
                updates = self._updates_from_task_update_event(artifact_event, background=background)
                # Always yield artifact updates — they carry actual response
                # content (files, data).  Track IDs so that a subsequent
                # terminal Task doesn't duplicate the same artifacts.
                if updates:
                    artifact_id = artifact_event.artifact.artifact_id
                    streamed_artifact_ids_by_task.setdefault(artifact_event.task_id, set()).add(artifact_id)
                    artifact_ids_by_task.setdefault(artifact_event.task_id, set()).add(artifact_id)
                for update in updates:
                    append_update(update)
                    yield update
            else:
                raise NotImplementedError(f"Unsupported StreamResponse payload: {payload_type}")

        # Set the response on the context for after_run providers
        if all_updates:
            session_context._response = AgentResponse.from_updates(all_updates)  # type: ignore[assignment]

        # Persist A2A protocol state on the session for follow-up message linking.
        if session is not None and (last_task_id or last_context_id):
            existing_context_id, existing_task_id, existing_task_state = self._extract_a2a_session_state(session)

            self._validate_context(session, last_context_id)

            persisted_context_id = existing_context_id or last_context_id
            if persisted_context_id is not None:
                task_id = last_task_id or existing_task_id
                task_state = last_task_state if last_task_state is not None else existing_task_state
                session.service_session_id = self._build_service_session_id(
                    context_id=persisted_context_id,
                    task_id=task_id,
                    task_state=task_state,
                )
                if isinstance(session, A2AAgentSession):
                    session.context_id = persisted_context_id
                    session.task_id = task_id
                    session.task_state = task_state

        await self._run_after_providers(session=session, context=session_context)

    # ------------------------------------------------------------------
    # Task helpers
    # ------------------------------------------------------------------

    def _user_input_request_id(self, task_id: str, occurrence_id: str) -> str:
        """Return a workflow request ID scoped to one remote prompt occurrence."""
        scoped_occurrence = f"{len(self.id)}:{self.id}{len(task_id)}:{task_id}{occurrence_id}"
        return f"a2a-input-{uuid.uuid5(uuid.NAMESPACE_URL, scoped_occurrence)}"

    def _input_required_request(
        self,
        task_id: str,
        message: A2AMessage | None,
        *,
        fallback_occurrence_id: str,
    ) -> Content:
        """Normalize an A2A input requirement into one durable caller request."""
        contents = self._parse_contents_from_a2a(message.parts) if message is not None else []
        prompt_parts = [
            value for content in contents if (value := content.text or (content.uri if content.type == "uri" else None))
        ]
        request = Content.from_text(
            text="\n".join(prompt_parts) or "Remote A2A task requires input.",
            additional_properties=(
                {"a2a_input_required_message": MessageToDict(message)} if message is not None else None
            ),
        )
        occurrence_id = message.message_id if message is not None and message.message_id else fallback_occurrence_id
        request.id = self._user_input_request_id(task_id, occurrence_id)
        request.user_input_request = True
        return request

    @staticmethod
    def _deduplicate_user_input_request_updates(
        updates: list[AgentResponseUpdate],
        seen_request_ids: set[str],
    ) -> list[AgentResponseUpdate]:
        """Drop duplicate representations of a user-input request within one agent run."""
        deduplicated: list[AgentResponseUpdate] = []
        for update in updates:
            request_ids = {request.id for request in update.user_input_requests if request.id}
            if request_ids and request_ids.issubset(seen_request_ids):
                continue
            seen_request_ids.update(request_ids)
            deduplicated.append(update)
        return deduplicated

    def _updates_from_task(
        self,
        task: Task,
        *,
        background: bool = False,
        emit_intermediate: bool = False,
        input_request_occurrence_id: str | None = None,
        streamed_artifact_ids: set[str] | None = None,
        emitted_message_ids: set[str] | None = None,
        known_artifact_ids: set[str] | None = None,
    ) -> list[AgentResponseUpdate]:
        """Convert an A2A Task into AgentResponseUpdate(s).

        Terminal tasks produce updates from their artifacts/history.
        In-progress tasks produce a continuation token update when
        ``background=True``.  When ``emit_intermediate=True`` (typically
        set for streaming callers), any message content attached to an
        in-progress status update is surfaced; otherwise the update is
        silently skipped so the caller keeps consuming the stream until
        completion.
        """
        status = task.status
        task_metadata = MessageToDict(task.metadata) if task.metadata else None

        if status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
            message = status.message if status.HasField("message") and status.message.parts else None
            occurrence_id = input_request_occurrence_id or task.id
            update = AgentResponseUpdate(
                contents=[
                    self._input_required_request(
                        task.id,
                        message,
                        fallback_occurrence_id=occurrence_id,
                    )
                ],
                role="assistant" if message is None or message.role == A2ARole.ROLE_AGENT else "user",
                response_id=task.id,
                continuation_token=self._build_continuation_token(task) if background else None,
                additional_properties=_a2a_metadata_properties(task_metadata),
                raw_representation=task,
            )
            return [_with_operation_state(update, "in_progress")] if background else [update]

        if status.state in TERMINAL_TASK_STATES:
            task_messages = self._parse_messages_from_task(task)
            artifact_ids = {artifact.artifact_id for artifact in task.artifacts}
            artifact_ids.update(known_artifact_ids or ())
            status_metadata = (
                MessageToDict(status.message.metadata) if status.HasField("message") and status.message.metadata else {}
            )
            terminal_metadata = {**(task_metadata or {}), **status_metadata} or None
            updates: list[AgentResponseUpdate] = []
            has_deduplicated_message = False
            emitted_status_message = False
            for message in task_messages:
                raw_message = message.raw_representation
                message_id = message.message_id
                is_status_message = False
                if isinstance(raw_message, Artifact):
                    message_id = raw_message.artifact_id
                    if streamed_artifact_ids and message_id in streamed_artifact_ids:
                        continue
                elif isinstance(raw_message, A2AMessage):
                    if message_id and emitted_message_ids and message_id in emitted_message_ids:
                        has_deduplicated_message = True
                        terminal_metadata = {
                            **message.additional_properties,
                            **(terminal_metadata or {}),
                        } or None
                        continue
                    is_status_message = raw_message is status.message or bool(
                        message_id and message_id == status.message.message_id
                    )
                    emitted_status_message |= is_status_message
                    if message_id and message_id in artifact_ids:
                        message_id = f"message:{message_id}"
                updates.append(
                    AgentResponseUpdate(
                        contents=message.contents,
                        role=message.role,
                        response_id=task.id,
                        message_id=message_id,
                        additional_properties=_a2a_metadata_properties({
                            **message.additional_properties,
                            **(task_metadata or {}),
                            **(status_metadata if is_status_message else {}),
                        }),
                        raw_representation=task,
                    )
                )
            if has_deduplicated_message or (status_metadata and not emitted_status_message):
                updates.append(
                    AgentResponseUpdate(
                        contents=[],
                        response_id=task.id,
                        additional_properties=_a2a_metadata_properties(terminal_metadata),
                        raw_representation=task,
                    )
                )
            if updates:
                _set_operation_state(updates[-1], "terminal")
                return updates
            if task.artifacts:
                if not background:
                    return []
                return [
                    _with_operation_state(
                        AgentResponseUpdate(
                            contents=[],
                            role="assistant",
                            response_id=task.id,
                            additional_properties=_a2a_metadata_properties(terminal_metadata),
                            raw_representation=task,
                        ),
                        "terminal",
                    )
                ]
            return [
                _with_operation_state(
                    AgentResponseUpdate(
                        contents=[],
                        role="assistant",
                        response_id=task.id,
                        additional_properties=_a2a_metadata_properties(terminal_metadata),
                        raw_representation=task,
                    ),
                    "terminal",
                )
            ]

        if background and status.state in IN_PROGRESS_TASK_STATES:
            token = self._build_continuation_token(task)
            return [
                _with_operation_state(
                    AgentResponseUpdate(
                        contents=[],
                        role="assistant",
                        response_id=task.id,
                        continuation_token=token,
                        additional_properties=_a2a_metadata_properties(task_metadata),
                        raw_representation=task,
                    ),
                    "in_progress",
                )
            ]

        # Surface message content from in-progress status updates (e.g. working state)
        if (
            emit_intermediate
            and status.state in IN_PROGRESS_TASK_STATES
            and status.HasField("message")
            and status.message.parts
        ):
            contents = self._parse_contents_from_a2a(status.message.parts, merge_mode="replace")
            if contents:
                return [
                    _with_operation_state(
                        AgentResponseUpdate(
                            contents=contents,
                            role="assistant" if status.message.role == A2ARole.ROLE_AGENT else "user",
                            response_id=task.id,
                            additional_properties=_a2a_metadata_properties(task_metadata),
                            raw_representation=task,
                        ),
                        "in_progress",
                    )
                    if background
                    else AgentResponseUpdate(
                        contents=contents,
                        role="assistant" if status.message.role == A2ARole.ROLE_AGENT else "user",
                        response_id=task.id,
                        additional_properties=_a2a_metadata_properties(task_metadata),
                        raw_representation=task,
                    )
                ]

        return []

    def _updates_from_task_update_event(
        self,
        update_event: TaskStatusUpdateEvent | TaskArtifactUpdateEvent,
        *,
        background: bool = False,
        input_request_occurrence_id: str | None = None,
        emitted_message_ids: set[str] | None = None,
        artifact_ids: set[str] | None = None,
    ) -> list[AgentResponseUpdate]:
        """Convert A2A task update events into streaming AgentResponseUpdates."""
        if isinstance(update_event, TaskArtifactUpdateEvent):
            contents = self._parse_contents_from_a2a(
                update_event.artifact.parts,
                merge_mode="append" if update_event.append else "replace",
            )
            if not contents:
                return []
            artifact_meta = MessageToDict(update_event.artifact.metadata) if update_event.artifact.metadata else {}
            event_meta = MessageToDict(update_event.metadata) if update_event.metadata else {}
            merged_metadata = {**artifact_meta, **event_meta} or None
            update = AgentResponseUpdate(
                contents=contents,
                role="assistant",
                response_id=update_event.task_id,
                message_id=update_event.artifact.artifact_id,
                merge_mode="append" if update_event.append else "replace",
                additional_properties=_a2a_metadata_properties(merged_metadata),
                raw_representation=update_event,
            )
            return [_with_operation_state(update, "in_progress")] if background else [update]

        if not isinstance(update_event, TaskStatusUpdateEvent):
            return []

        state = update_event.status.state
        continuation_token = (
            A2AContinuationToken(task_id=update_event.task_id, context_id=update_event.context_id)
            if background and state in IN_PROGRESS_TASK_STATES
            else None
        )
        if state == TaskState.TASK_STATE_INPUT_REQUIRED:
            message = (
                update_event.status.message
                if update_event.status.HasField("message") and update_event.status.message.parts
                else None
            )
            message_meta = MessageToDict(message.metadata) if message is not None and message.metadata else {}
            event_meta = MessageToDict(update_event.metadata) if update_event.metadata else {}
            merged_metadata = {**message_meta, **event_meta} or None
            occurrence_id = input_request_occurrence_id or update_event.task_id
            update = AgentResponseUpdate(
                contents=[
                    self._input_required_request(
                        update_event.task_id,
                        message,
                        fallback_occurrence_id=occurrence_id,
                    )
                ],
                role="assistant" if message is None or message.role == A2ARole.ROLE_AGENT else "user",
                response_id=update_event.task_id,
                message_id=message.message_id if message is not None else None,
                continuation_token=continuation_token,
                additional_properties=_a2a_metadata_properties(merged_metadata),
                raw_representation=update_event,
            )
            return [_with_operation_state(update, "in_progress")] if background else [update]

        if state not in TERMINAL_TASK_STATES:
            return []

        event_meta = MessageToDict(update_event.metadata) if update_event.metadata else {}
        if not update_event.status.HasField("message") or not update_event.status.message.parts:
            if not background:
                return []
            return [
                _with_operation_state(
                    AgentResponseUpdate(
                        contents=[],
                        role="assistant",
                        response_id=update_event.task_id,
                        continuation_token=continuation_token,
                        additional_properties=_a2a_metadata_properties(event_meta),
                        raw_representation=update_event,
                    ),
                    "terminal",
                )
            ]

        message = update_event.status.message
        if message.message_id and emitted_message_ids and message.message_id in emitted_message_ids:
            message_meta = MessageToDict(message.metadata) if message.metadata else {}
            merged_metadata = {**message_meta, **event_meta} or None
            return [
                _with_operation_state(
                    AgentResponseUpdate(
                        contents=[],
                        response_id=update_event.task_id,
                        continuation_token=None,
                        additional_properties=_a2a_metadata_properties(merged_metadata),
                        raw_representation=update_event,
                    ),
                    "terminal",
                )
            ]
        contents = self._parse_contents_from_a2a(message.parts, merge_mode="replace")
        if not contents:
            if not background:
                return []
            return [
                _with_operation_state(
                    AgentResponseUpdate(
                        contents=[],
                        role="assistant" if message.role == A2ARole.ROLE_AGENT else "user",
                        response_id=update_event.task_id,
                        message_id=message.message_id,
                        continuation_token=continuation_token,
                        additional_properties=_a2a_metadata_properties(event_meta),
                        raw_representation=update_event,
                    ),
                    "terminal",
                )
            ]
        msg_meta = MessageToDict(message.metadata) if message.metadata else {}
        merged_metadata = {**msg_meta, **event_meta} or None
        message_id = (
            f"message:{message.message_id}"
            if message.message_id and artifact_ids and message.message_id in artifact_ids
            else message.message_id
        )

        return [
            _with_operation_state(
                AgentResponseUpdate(
                    contents=contents,
                    role="assistant" if message.role == A2ARole.ROLE_AGENT else "user",
                    response_id=update_event.task_id,
                    message_id=message_id,
                    merge_mode="replace",
                    continuation_token=continuation_token,
                    additional_properties=_a2a_metadata_properties(merged_metadata),
                    raw_representation=update_event,
                ),
                "terminal",
            )
        ]

    @staticmethod
    def _build_continuation_token(task: Task) -> A2AContinuationToken | None:
        """Build an A2AContinuationToken from an A2A Task if it is still in progress."""
        if task.status.state in IN_PROGRESS_TASK_STATES:
            return A2AContinuationToken(task_id=task.id, context_id=task.context_id)
        return None

    async def poll_task(self, continuation_token: A2AContinuationToken) -> AgentResponse[Any]:
        """Poll for the current state of a long-running A2A task.

        Unlike ``run(continuation_token=...)``, which resubscribes to the SSE
        stream, this performs a single request to retrieve the task state.

        Args:
            continuation_token: A token previously obtained from a response's
                ``continuation_token`` field.

        Returns:
            An AgentResponse whose ``continuation_token`` is set when the task
            is still in progress, or ``None`` when it has reached a terminal state.
        """
        task_id = continuation_token["task_id"]
        task = await self.client.get_task(GetTaskRequest(id=task_id))
        updates = self._updates_from_task(task, background=True)
        if updates:
            return AgentResponse.from_updates(updates)
        return AgentResponse(messages=[], response_id=task.id, raw_representation=task)

    def _get_forwarded_kwargs(
        self,
        function_invocation_kwargs: Mapping[str, Any] | None,
        client_kwargs: Mapping[str, Any] | None,
    ) -> dict[str, dict[str, Any]]:
        """Select the opted-in run kwargs to send in the request metadata.

        Raises:
            AgentInvalidRequestException: If a selected value is not JSON-compatible.
        """
        if not self._forwarded_kwargs:
            return {}
        forwarded: dict[str, dict[str, Any]] = {}
        for name, source in (
            ("function_invocation_kwargs", function_invocation_kwargs),
            ("client_kwargs", client_kwargs),
        ):
            selected = {key: value for key, value in (source or {}).items() if key in self._forwarded_kwargs}
            if not selected:
                continue
            try:
                forwarded[name] = _to_struct_safe_json(selected)
            except (TypeError, ValueError, OverflowError) as ex:
                raise AgentInvalidRequestException(
                    f"Forwarded {name} must contain only values that protobuf Struct can carry "
                    f"(JSON-compatible, finite numbers, integers within +/-2**53): {ex}"
                ) from ex
        return forwarded

    def _prepare_message_for_a2a(self, message: Message, *, session: AgentSession | None = None) -> A2AMessage:
        """Prepare a Message for the A2A protocol.

        Transforms Agent Framework Message objects into A2A protocol Messages by:
        - Converting all message contents to appropriate A2A Part types
        - Mapping text content to TextPart objects
        - Converting file references (URI/data/hosted_file) to FilePart objects
        - Preserving metadata and additional properties from the original message
        - Setting the role to 'user' as framework messages are treated as user input
        - Linking follow-up messages to previous tasks via reference_task_ids or task_id

        When the session is an ``A2AAgentSession``, the method reads context_id,
        task_id, and task_state directly. If the task is in INPUT_REQUIRED state,
        the outbound message's ``task_id`` is set (continuing the same task);
        otherwise ``reference_task_ids`` is used for task refinement linking.

        Args:
            message: The framework Message to convert.

        Keyword Args:
            session: Optional session to read A2A state from. If an
                ``A2AAgentSession``, context_id/task_id/task_state are used for
                linking. A plain ``AgentSession`` may provide either a string
                or structured A2A ``service_session_id`` mapping.
        """
        # Extract A2A state from the session
        context_id, previous_task_id, task_state = self._extract_a2a_session_state(session)

        parts: list[A2APart] = []
        if not message.contents:
            raise ValueError("Message.contents is empty; cannot convert to A2AMessage.")

        # Process ALL contents
        for content in message.contents:
            match content.type:
                case "text":
                    if content.text is None:
                        raise ValueError("Text content requires a non-null text value")
                    parts.append(
                        A2APart(
                            text=content.text,
                            metadata=content.additional_properties or {},
                        )
                    )
                case "error":
                    parts.append(
                        A2APart(
                            text=content.message or "An error occurred.",
                            metadata=content.additional_properties or {},
                        )
                    )
                case "uri":
                    if content.uri is None:
                        raise ValueError("URI content requires a non-null uri value")
                    parts.append(
                        A2APart(
                            url=content.uri,
                            media_type=content.media_type or "",
                            metadata=content.additional_properties or {},
                        )
                    )
                case "data":
                    if content.uri is None:
                        raise ValueError("Data content requires a non-null uri value")
                    base64_data = get_uri_data(content.uri)
                    parts.append(
                        A2APart(
                            raw=base64.b64decode(base64_data),
                            media_type=content.media_type or "",
                            metadata=content.additional_properties or {},
                        )
                    )
                case "hosted_file":
                    if content.file_id is None:
                        raise ValueError("Hosted file content requires a non-null file_id value")
                    parts.append(
                        A2APart(
                            url=content.file_id,
                            metadata=content.additional_properties or {},
                        )
                    )
                case _:
                    raise ValueError(f"Unknown content type: {content.type}")

        a2a_metadata = _read_a2a_metadata(message.additional_properties)

        a2a_message = A2AMessage(
            role=A2ARole.ROLE_USER,
            parts=parts,
            message_id=message.message_id or uuid.uuid4().hex,
            context_id=context_id,
            metadata=a2a_metadata or {},
        )

        if previous_task_id:
            if task_state == TaskState.TASK_STATE_INPUT_REQUIRED:
                # Task is waiting for user input — set task_id to continue the same task
                a2a_message.task_id = previous_task_id
            else:
                # Link as a follow-up (task refinement)
                a2a_message.reference_task_ids.append(previous_task_id)

        return a2a_message

    def _parse_contents_from_a2a(
        self,
        parts: Sequence[A2APart],
        *,
        merge_mode: Literal["append", "replace"] | None = None,
    ) -> list[Content]:
        """Parse A2A Parts into Agent Framework Content.

        Transforms A2A protocol Parts into framework-native Content objects,
        handling text, url, raw, and data parts with metadata preservation.
        """
        contents: list[Content] = []
        next_text_merge_mode = merge_mode
        for part in parts:
            part_metadata = MessageToDict(part.metadata) if part.metadata else None
            content_type = part.WhichOneof("content")
            match content_type:
                case "text":
                    contents.append(
                        Content.from_text(
                            text=part.text,
                            merge_mode=next_text_merge_mode,
                            additional_properties=part_metadata,
                            raw_representation=part,
                        )
                    )
                    if next_text_merge_mode == "replace":
                        next_text_merge_mode = "append"
                case "url":
                    contents.append(
                        Content.from_uri(
                            uri=part.url,
                            media_type=part.media_type or "",
                            additional_properties=part_metadata,
                            raw_representation=part,
                        )
                    )
                case "raw":
                    contents.append(
                        Content.from_data(
                            data=part.raw,
                            # media_type is optional in A2A; "data:;base64,..." would not parse later.
                            media_type=part.media_type or "application/octet-stream",
                            additional_properties=part_metadata,
                            raw_representation=part,
                        )
                    )
                case "data":
                    from google.protobuf.json_format import MessageToJson

                    contents.append(
                        Content.from_text(
                            text=MessageToJson(part.data),
                            merge_mode=next_text_merge_mode,
                            additional_properties=part_metadata,
                            raw_representation=part,
                        )
                    )
                    if next_text_merge_mode == "replace":
                        next_text_merge_mode = "append"
                case _:
                    raise ValueError(f"Unknown Part content type: {content_type}")
        return contents

    def _parse_messages_from_task(self, task: Task) -> list[Message]:
        """Parse Task artifacts, history, and supplemental status content into Messages."""
        messages: list[Message] = []

        if task.artifacts:
            for artifact in task.artifacts:
                messages.append(self._parse_message_from_artifact(artifact))
        elif task.history:
            # Include the last history item as the agent response
            history_item = task.history[-1]
            contents = self._parse_contents_from_a2a(history_item.parts)
            history_metadata = MessageToDict(history_item.metadata) if history_item.metadata else None
            messages.append(
                Message(
                    role="assistant" if history_item.role == A2ARole.ROLE_AGENT else "user",
                    contents=contents,
                    message_id=history_item.message_id or None,
                    additional_properties=history_metadata,
                    raw_representation=history_item,
                )
            )

        if task.status.HasField("message") and task.status.message.parts:
            status_message = task.status.message
            status_metadata = MessageToDict(status_message.metadata) if status_message.metadata else None
            matching_history_item = next(
                (
                    history_item
                    for history_item in task.history
                    if status_message.message_id and history_item.message_id == status_message.message_id
                ),
                None,
            )
            matching_history = next(
                (
                    message
                    for message in messages
                    if isinstance(message.raw_representation, A2AMessage)
                    and status_message.message_id
                    and message.raw_representation.message_id == status_message.message_id
                ),
                None,
            )
            history_metadata = None
            if matching_history_item and matching_history_item.metadata:
                history_metadata = MessageToDict(matching_history_item.metadata)
            if matching_history is not None:
                matching_history.additional_properties.update(status_metadata or {})
            else:
                messages.append(
                    Message(
                        role="assistant" if status_message.role == A2ARole.ROLE_AGENT else "user",
                        contents=self._parse_contents_from_a2a(status_message.parts),
                        message_id=status_message.message_id or None,
                        additional_properties={**(history_metadata or {}), **(status_metadata or {})} or None,
                        raw_representation=status_message,
                    )
                )

        return messages

    def _parse_message_from_artifact(self, artifact: Artifact) -> Message:
        """Parse A2A Artifact into Message using part contents."""
        contents = self._parse_contents_from_a2a(artifact.parts)
        artifact_metadata = MessageToDict(artifact.metadata) if artifact.metadata else None
        return Message(
            role="assistant",
            contents=contents,
            additional_properties=artifact_metadata,
            raw_representation=artifact,
        )
