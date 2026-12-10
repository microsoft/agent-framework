# Copyright (c) Microsoft. All rights reserved.

"""Share request contracts, options, factories, and native-state handling across Foundry hosts."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import secrets
import weakref
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from types import MappingProxyType
from typing import Any, Generic, Literal, Protocol, TypeAlias, TypeGuard, cast

from agent_framework import (
    Agent,
    AgentContext,
    AgentExecutor,
    AgentMiddleware,
    AgentResponse,
    AgentResponseUpdate,
    AgentRunInputs,
    AgentSession,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    CheckpointID,
    CheckpointStorage,
    Content,
    HistoryProvider,
    InMemoryHistoryProvider,
    Message,
    RawAgent,
    SessionStore,
    SupportsAgentRun,
    Workflow,
    WorkflowAgent,
    WorkflowCheckpoint,
    WorkflowCheckpointException,
    WorkflowEvent,
    WorkflowExecutor,
    WorkflowInvocationKwargs,
    WorkflowRunState,
)
from agent_framework._tools import (
    _bind_approval_response_to_pending_request,  # pyright: ignore[reportPrivateUsage]
    _load_collected_approval_response_ids,  # pyright: ignore[reportPrivateUsage]
    _load_pending_approval_ids,  # pyright: ignore[reportPrivateUsage]
    _load_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
    _load_queued_approval_ids,  # pyright: ignore[reportPrivateUsage]
    _store_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
)
from agent_framework._types import _get_operation_state  # pyright: ignore[reportPrivateUsage]
from agent_framework._workflows._agent_executor import (
    _validate_computer_tool_result,  # pyright: ignore[reportPrivateUsage]
)
from agent_framework._workflows._checkpoint_encoding import encode_checkpoint_value
from agent_framework._workflows._const import (
    RESOLVED_WORKFLOW_RUN_KWARGS_KEY,
    ROUTED_WORKFLOW_RUN_KWARGS_KEY,
    WORKFLOW_RUN_KWARGS_KEY,
)
from agent_framework._workflows._typing_utils import is_instance_of
from agent_framework._workflows._workflow import (
    _coerce_request_info_response,  # pyright: ignore[reportPrivateUsage]
)
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext
from azure.ai.agentserver.core.storage import (
    FoundryStateStore,
    FoundryStorageConflictError,
    FoundryStoragePreconditionError,
)
from azure.ai.agentserver.responses import ResponseContext, ResponsesServerOptions
from azure.ai.agentserver.responses.models import CreateResponse, Item
from typing_extensions import TypeVar

from ._request_fields import RESPONSES_ALLOWED_REQUEST_FIELDS

logger = logging.getLogger(__name__)

RequestT = TypeVar("RequestT")
AgentRequestT = TypeVar("AgentRequestT", contravariant=True)

ExtraFieldsPolicy: TypeAlias = Literal["ignore", "warn", "error"]


@dataclass(frozen=True)
class FoundryRequestScope:
    """Separate the platform sandbox and user from caller-facing continuation IDs."""

    session_id: str
    user_id: str | None
    call_id: str | None
    is_hosted: bool

    @classmethod
    def from_context(
        cls,
        config: AgentConfig,
        context: FoundryAgentRequestContext,
        *,
        local_session_id: str | None = None,
    ) -> FoundryRequestScope:
        """Resolve hosted identity from platform configuration, not caller-controlled session IDs.

        Args:
            config: AgentServer's configuration for this host.
            context: Request context with platform user/call IDs and a potentially caller-supplied session ID.
            local_session_id: Fallback session ID for local, non-hosted requests only.

        Raises:
            RuntimeError: If a required platform identity is missing.
        """
        if config.is_hosted:
            if not config.session_id.strip():
                raise RuntimeError("Foundry hosted requests require a platform FOUNDRY_AGENT_SESSION_ID.")
            if context.session_id and context.session_id != config.session_id:
                raise RuntimeError("The request agent_session_id does not match the platform session ID.")
            if not context.user_id or not context.call_id:
                raise RuntimeError("Foundry hosted requests require a trusted user ID and call ID.")
            session_id = config.session_id
        else:
            session_id = context.session_id or local_session_id
            if not session_id:
                raise RuntimeError("A Foundry agent session ID is required to handle the request.")
        return cls(
            session_id=session_id,
            user_id=context.user_id,
            call_id=context.call_id,
            is_hosted=config.is_hosted,
        )

    @property
    def storage_key(self) -> str:
        """Hash the framed platform identity so store names reveal neither ID."""
        identity = json.dumps([self.user_id, self.session_id], ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def encode_wire_date(value: date | datetime) -> str:
    """Encode a date or datetime in workflow output as ISO 8601 text, the same on every protocol."""
    return value.isoformat()


def validate_sse_keep_alive_interval(value: int | None) -> None:
    """Validate an explicit heartbeat interval without replacing SDK environment resolution."""
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("sse_keep_alive_interval_seconds must be an integer or None.")
        if value <= 0:
            raise ValueError("sse_keep_alive_interval_seconds must be positive when supplied.")


DEFAULT_MAX_STORED_OUTPUT_BYTES = 4 * 1024 * 1024
# Marks a stored workflow output snapshot from which the host left out output that passed the size limit.
OUTPUT_OMITTED_KEY = "output_omitted"


def validate_max_stored_output_bytes(value: int) -> int:
    """Validate the workflow hosts' limit on the output that one turn stores for replay or recovery."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_stored_output_bytes must be an integer.")
    if value <= 0:
        raise ValueError("max_stored_output_bytes must be positive.")
    return value


def validate_reclaim_superseded_state(value: bool) -> bool:
    """Validate the workflow hosts' reclaim setting; a truthy non-boolean would delete state by accident."""
    if not isinstance(value, bool):
        raise TypeError("reclaim_superseded_state must be a boolean.")
    return value


def invocations_shutdown_kwargs(
    shutdown_grace_period_seconds: int | None,
    on_shutdown: Callable[[], Awaitable[None] | None] | None,
) -> dict[str, Any]:
    """Validate the Invocations shutdown settings and map the wait to its AgentServer SDK keyword.

    ``None`` supplies no keyword, so the SDK keeps its own default or environment value.

    Raises:
        TypeError: If the wait is not an integer or the hook is not callable.
        ValueError: If the wait is not positive.
    """
    if on_shutdown is not None and not callable(on_shutdown):
        raise TypeError("on_shutdown must be a callable.")
    if shutdown_grace_period_seconds is None:
        return {}
    if isinstance(shutdown_grace_period_seconds, bool) or not isinstance(shutdown_grace_period_seconds, int):
        raise TypeError("shutdown_grace_period_seconds must be an integer or None.")
    if shutdown_grace_period_seconds <= 0:
        raise ValueError("shutdown_grace_period_seconds must be positive when supplied.")
    return {"graceful_shutdown_timeout": shutdown_grace_period_seconds}


def _build_response_server_options(  # pyright: ignore[reportUnusedFunction]
    *,
    max_history_items: int | None = None,
    sse_keep_alive_interval_seconds: int | None = None,
    shutdown_grace_period_seconds: int = 10,
    background_recovery: bool = False,
) -> ResponsesServerOptions:
    """Build supported SDK settings, leaving an omitted history limit at its SDK default."""
    validate_sse_keep_alive_interval(sse_keep_alive_interval_seconds)
    if isinstance(shutdown_grace_period_seconds, bool) or not isinstance(shutdown_grace_period_seconds, int):
        raise TypeError("shutdown_grace_period_seconds must be an integer.")
    if shutdown_grace_period_seconds <= 0:
        raise ValueError("shutdown_grace_period_seconds must be positive.")
    if not isinstance(background_recovery, bool):
        raise TypeError("background_recovery must be a boolean.")
    history_options: dict[str, Any] = {}
    if max_history_items is not None:
        if isinstance(max_history_items, bool) or not isinstance(max_history_items, int):
            raise TypeError("max_history_items must be an integer or None.")
        if max_history_items <= 0:
            raise ValueError("max_history_items must be positive when supplied.")
        history_options["default_fetch_history_count"] = max_history_items
    return ResponsesServerOptions(
        sse_keep_alive_interval_seconds=sse_keep_alive_interval_seconds,
        shutdown_grace_period_seconds=shutdown_grace_period_seconds,
        resilient_background=background_recovery,
        steerable_conversations=False,
        **history_options,
    )


class _ShutdownChain:  # pyright: ignore[reportUnusedClass]
    """Run the SDK drain, developer shutdown handlers, then host cleanup.

    The AgentServer SDK keeps a single shutdown function, so registering a handler
    would otherwise replace the SDK's in-flight response drain and hosting cleanup.
    """

    def __init__(
        self,
        *,
        sdk_handler: Callable[[], Awaitable[None]] | None,
        on_shutdown: Callable[[], Awaitable[None] | None] | None,
        cleanup: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._sdk_handler = sdk_handler
        self._handlers: list[Callable[[], Awaitable[None] | None]] = [] if on_shutdown is None else [on_shutdown]
        self._cleanup = cleanup

    def add(self, handler: Callable[[], Awaitable[None] | None]) -> None:
        self._handlers.append(handler)

    async def run(self) -> None:
        try:
            for handler in (self._sdk_handler, *self._handlers):
                await self._call(handler)
        finally:
            # Host cleanup also runs when a shutdown timeout cancels the earlier handlers.
            await self._call(self._cleanup)

    @staticmethod
    async def _call(handler: Callable[[], Awaitable[None] | None] | None) -> None:
        if handler is None:
            return
        try:
            result = handler()
            if inspect.isawaitable(result):
                await result
        except Exception:
            # One failed handler must not prevent later handlers or host cleanup.
            logger.exception("A shutdown handler failed.")


InputT = TypeVar("InputT", default=Any)
OptionsT = TypeVar("OptionsT", bound="ChatOptions[Any]", default="ChatOptions[None]", covariant=True)


@dataclass(frozen=True)
class WorkflowTurn(Generic[InputT]):
    """A typed workflow start input or a complete batch of pending replies.

    Args:
        input: Application input accepted by the start executor. ``None`` is not a start input.
        responses: Replies keyed by the exact pending workflow request IDs. The host validates
            the batch against its scoped checkpoint before consuming any reply authority.
        client_kwargs: Existing workflow kwargs forwarded to agent clients, not raw workflow run arguments.
        function_invocation_kwargs: Existing workflow kwargs forwarded to tools. Hosting adds no
            platform identity to them; tools read the trusted user and call IDs from the AgentServer
            request context (``get_request_context()``).
        stream: Application streaming intent for protocols with a custom request parser.
            Responses continues to use its native request's ``stream`` flag.
    """

    input: InputT | None = None
    responses: Mapping[str, Any] | None = None
    client_kwargs: WorkflowInvocationKwargs | Mapping[str, Any] | None = None
    function_invocation_kwargs: WorkflowInvocationKwargs | Mapping[str, Any] | None = None
    stream: bool = False

    def __post_init__(self) -> None:
        if (self.input is None and self.responses is None) or (self.input is not None and self.responses is not None):
            raise ValueError("WorkflowTurn requires exactly one of input or non-empty responses.")
        if self.responses is not None:
            if (
                not isinstance(self.responses, Mapping)
                or not self.responses
                or any(not isinstance(key, str) or not key for key in self.responses)
            ):
                raise ValueError("WorkflowTurn.responses must be a non-empty mapping of request IDs to replies.")
            object.__setattr__(self, "responses", MappingProxyType(dict(self.responses)))
        for name in ("client_kwargs", "function_invocation_kwargs"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, (Mapping, WorkflowInvocationKwargs)):
                raise TypeError(f"WorkflowTurn.{name} must be a mapping or WorkflowInvocationKwargs.")
        if not isinstance(self.stream, bool):
            raise TypeError("WorkflowTurn.stream must be a boolean.")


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


class InvalidHostedRequest(ValueError):
    """A client input error deliberately reported by a hosted agent parser.

    The message is returned to the caller. Do not include secrets or internal details.
    """


class _TurnSlot:
    """One running turn in ``_RunningTurns``. Leaving the context, or ``release``, frees its key.

    ``release`` is safe to call more than once, and from a finalizer.
    """

    def __init__(self, keys: set[Hashable], key: Hashable) -> None:
        self._keys = keys
        self._key = key
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._keys.discard(self._key)

    async def __aenter__(self) -> _TurnSlot:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.release()


class _RunningTurns:  # pyright: ignore[reportUnusedClass]
    """The sessions or conversations that have a turn running in this process.

    A host rejects a second request for a busy key at once, as the OpenAI service does for a busy
    conversation. It does not make the request wait: a waiting turn would run on state that it read before
    the first turn ended. The registry covers one process. The stores' conditional writes cover the others.
    """

    def __init__(self) -> None:
        self._keys: set[Hashable] = set()

    def __len__(self) -> int:
        return len(self._keys)

    def is_busy(self, key: Hashable) -> bool:
        return key in self._keys

    def start(self, key: Hashable) -> _TurnSlot | None:
        """Mark ``key`` busy and return its slot, or ``None`` when a turn already runs for it."""
        if key in self._keys:
            return None
        self._keys.add(key)
        return _TurnSlot(self._keys, key)


class _InvalidTurnError(InvalidHostedRequest):
    """The turn has a type or an option that this host cannot run. The caller must change the request."""


class _InvalidContinuationError(InvalidHostedRequest):
    """The turn does not fit the stored state. The caller can reload that state and send a fitting turn."""


class _InputParserFailure(Exception):
    """A developer parser failed before returning a hosted request."""


class _ParserContractError(TypeError):
    """A developer parser broke the host contract. The message is host-authored and safe to return."""


class _FactoryFailure(Exception):  # pyright: ignore[reportUnusedClass]
    """A developer factory raised an exception other than InvalidHostedRequest.

    The wrapper keeps the exception's type from selecting a caller-visible code; the host logs the cause.
    """


class _WorkflowScopeError(PermissionError):
    """Stored workflow state belongs to another trusted scope. An operating-system error is never this type."""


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


async def parse_workflow_turn(
    parser: Callable[[RequestT], WorkflowTurn[Any] | Awaitable[WorkflowTurn[Any]]],
    request: RequestT,
) -> WorkflowTurn[Any]:
    """Run a sync or async developer workflow parser and validate its result type.

    Raises:
        InvalidHostedRequest: If the parser rejects the caller's input.
        _InputParserFailure: If the developer parser raises another exception.
        _ParserContractError: If the parser returns a value other than WorkflowTurn.
    """
    try:
        result = parser(request)
        turn = await result if inspect.isawaitable(result) else result
    except InvalidHostedRequest:
        raise
    except Exception as exc:
        raise _InputParserFailure("parse_input raised an exception.") from exc
    if not isinstance(turn, WorkflowTurn):
        raise _ParserContractError("parse_input must return WorkflowTurn.")
    return turn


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


def _responses_chat_options(request: CreateResponse) -> ChatOptions:
    """Translate common option names and preserve unconsumed caller settings."""
    host_fields = (RESPONSES_ALLOWED_REQUEST_FIELDS - {"model", "metadata"}) | {"messages", "stream_options"}
    options: dict[str, Any] = {
        key: value for key, value in request.items() if key not in host_fields and value is not None
    }
    for source, target in (
        ("max_output_tokens", "max_tokens"),
        ("parallel_tool_calls", "allow_multiple_tool_calls"),
    ):
        if source in options:
            if target in options and options[target] != options[source]:
                raise InvalidHostedRequest(f"{source} conflicts with {target}.")
            options[target] = options.pop(source)
    if (choice := request.get("tool_choice")) is not None:
        if isinstance(choice, str):
            options["tool_choice"] = choice
        elif choice["type"] == "function":
            options["tool_choice"] = {"mode": "required", "required_function_name": choice["name"]}
        elif choice["type"] == "allowed_tools":
            names: list[str] = []
            for selection in choice["tools"]:
                name = selection.get("name")
                if selection.get("type") != "function" or not isinstance(name, str):
                    raise InvalidHostedRequest(
                        "This tool_choice cannot be represented by ChatOptions; parse raw_request explicitly."
                    )
                names.append(name)
            options["tool_choice"] = {"mode": choice["mode"], "allowed_tools": names}
        else:
            raise InvalidHostedRequest(
                "This tool_choice cannot be represented by ChatOptions; parse raw_request explicitly."
            )
    if (text := request.get("text")) is not None and (response_format := text.get("format")) is not None:
        remaining_text = {key: value for key, value in text.items() if key != "format"}
        if remaining_text:
            options["text"] = remaining_text
        else:
            options.pop("text")
        if response_format["type"] == "json_schema":
            normalized_format: dict[str, Any] = {
                "type": "json_schema",
                "json_schema": {key: value for key, value in response_format.items() if key != "type"},
            }
        else:
            normalized_format = dict(response_format)
        if "response_format" in options and options["response_format"] != normalized_format:
            raise InvalidHostedRequest("text.format conflicts with response_format.")
        options["response_format"] = normalized_format
    return cast(ChatOptions, options)


class ResponsesRequest:
    """Expose generic inference options, the raw payload, trusted scope, and prepared input.

    Responses hosts pass this to ``parse_input`` and request-aware factories. ``client_headers`` holds the
    forwarded ``x-client-*`` headers and ``is_recovery`` reports a crash-recovered background response. The
    native workflow host skips ``parse_input`` on recovery, but its factory still receives the request.
    """

    def __init__(
        self,
        request: CreateResponse,
        context: ResponseContext,
        scope: FoundryRequestScope,
        *,
        input_items: Sequence[Item],
    ) -> None:
        self.raw_request: Mapping[str, Any] = MappingProxyType(deepcopy(dict(request)))
        self.scope = scope
        self.response_id = context.response_id
        self.conversation_id = context.conversation_id
        self.client_headers: Mapping[str, str] = MappingProxyType(dict(context.client_headers))
        self.is_recovery = context.is_recovery
        self._input_items = deepcopy(list(input_items))
        self._workflow_responses: Callable[[], dict[str, Any]] | None = None
        self._options: ChatOptions | None = None
        self._options_error: InvalidHostedRequest | None = None
        try:
            self._options = _responses_chat_options(cast(CreateResponse, deepcopy(dict(request))))
        except InvalidHostedRequest as exc:
            # Parsers that ignore options must still accept the request.
            self._options_error = exc

    @classmethod
    async def from_context(
        cls, request: CreateResponse, context: ResponseContext, scope: FoundryRequestScope
    ) -> ResponsesRequest:
        """Resolve this turn's item references before invoking a developer callback."""
        return cls(request, context, scope, input_items=await context.get_input_items())

    @property
    def options(self) -> ChatOptions:
        """Caller inference settings, normalized to ``ChatOptions`` and never applied automatically.

        Only host input, transport, storage, and continuation fields are excluded.
        Other caller settings, including model, instructions, tools, metadata, and
        provider-specific fields, are retained. Common option names are translated
        to ``ChatOptions`` names; provider-specific fields keep their original names.

        Do not blindly pass this dictionary to ``ParsedHostedAgentRequest.options``:
        callers could replace your model, instructions, tools, or provider settings.
        Explicitly select or validate the options your application permits.

        ``tool_choice`` is converted when it is ``"auto"``, ``"none"``, or
        ``"required"``, a named function choice, or an ``allowed_tools`` choice
        listing only named functions. Other forms cannot be represented by
        ``ChatOptions`` and accessing ``options`` raises ``InvalidHostedRequest``.
        If your agent's client supports one of those forms, read it from
        ``raw_request`` and pass it through using that client's API; otherwise,
        reject it with your parser's validation error. The raw request preserves
        the original value, so you do not need to reconstruct it.
        Options are prepared when the request is created. A normalization error is
        raised only on access, so parsers that ignore options still accept the request.
        Each access returns a new copy.
        """
        if self._options_error is not None:
            raise self._options_error
        return cast(ChatOptions, deepcopy(self._options))

    def get_input_items(self) -> list[Item]:
        """Read only this turn's input items, not earlier conversation history."""
        return list(self._input_items)

    def get_input_text(self) -> str:
        """Join this turn's input text, returning an empty string when it has none.

        Use ``get_input_messages`` when the parser needs richer input content.
        """
        texts: list[str] = []
        for item in self._input_items:
            if item["type"] == "message":
                content = item["content"]
                if isinstance(content, str):
                    texts.append(content)
                else:
                    texts.extend(part["text"] for part in content if part["type"] == "input_text")
        return "\n".join(texts)

    @staticmethod
    def _validate_filter(values: Collection[str] | None, name: str) -> frozenset[str] | None:
        if values is None:
            return None
        if isinstance(values, str) or not isinstance(values, Collection):
            raise TypeError(f"{name} must be a collection of strings or None.")
        if any(not isinstance(value, str) for value in values):
            raise TypeError(f"{name} must contain only strings.")
        return frozenset(values)

    def get_input_messages(
        self,
        *,
        allowed_roles: Collection[str] | None = None,
        allowed_content_types: Collection[str] | None = None,
        on_disallowed: Literal["raise", "warn"] = "raise",
    ) -> list[Message]:
        """Convert current input to messages, excluding native approval controls.

        Agent hosts validate and restore approval controls independently. Native
        workflow parsers should use ``get_workflow_responses`` for pending replies.

        ``allowed_roles`` and ``allowed_content_types`` filter converted messages and
        their content. Disallowed input raises ``InvalidHostedRequest`` by default.
        With ``on_disallowed="warn"``, it is removed and a warning reports only counts.
        """
        if on_disallowed not in ("raise", "warn"):
            raise ValueError("on_disallowed must be 'raise' or 'warn'.")

        role_filter = self._validate_filter(allowed_roles, "allowed_roles")
        content_filter = self._validate_filter(allowed_content_types, "allowed_content_types")
        from ._responses_shared import _items_to_messages  # pyright: ignore[reportPrivateUsage]

        items = self.get_input_items()
        messages = _items_to_messages([
            item for item in items if item["type"] not in ("mcp_approval_request", "mcp_approval_response")
        ])
        if role_filter is None and content_filter is None:
            return messages

        filtered_messages: list[Message] = []
        removed_messages = 0
        removed_content_items = 0
        for message in messages:
            if role_filter is not None and message.role not in role_filter:
                if on_disallowed == "raise":
                    raise InvalidHostedRequest("Input contains a message role that is not accepted.")
                removed_messages += 1
                continue

            if content_filter is not None:
                allowed_contents = [content for content in message.contents if content.type in content_filter]
                removed_count = len(message.contents) - len(allowed_contents)
                if removed_count:
                    if on_disallowed == "raise":
                        raise InvalidHostedRequest("Input contains content that is not accepted.")
                    removed_content_items += removed_count
                    if not allowed_contents:
                        continue
                    message = Message(
                        role=message.role,
                        contents=allowed_contents,
                        author_name=message.author_name,
                        message_id=message.message_id,
                        additional_properties=message.additional_properties,
                        raw_representation=message.raw_representation,
                    )
            filtered_messages.append(message)

        if removed_messages or removed_content_items:
            logger.warning(
                "Responses input filtering removed messages=%d, content_items=%d.",
                removed_messages,
                removed_content_items,
            )
        return filtered_messages

    def get_workflow_responses(self) -> dict[str, Any]:
        """Decode replies against this turn's exact scoped workflow checkpoint.

        Use this explicitly in ``parse_input`` to resume a native workflow.
        Unknown, duplicate, stale, and incomplete reply batches are rejected before
        the host claims the workflow or executes any response handler.
        """
        if self._workflow_responses is None:
            raise RuntimeError("Workflow replies require a native workflow host and a pending stored checkpoint.")
        return self._workflow_responses()

    def _set_workflow_responses(self, loader: Callable[[], dict[str, Any]]) -> None:
        self._workflow_responses = loader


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

_RequestCallStyle: TypeAlias = Literal["keyword", "positional"]


def _request_call_style(factory: Callable[..., object], kind: str) -> _RequestCallStyle:
    """Decide how a host passes the request to an agent or workflow factory.

    A parameter named ``request`` that accepts a keyword receives the request by keyword. Otherwise the
    first positional parameter without a default, or ``*args``, receives it by position. The factory must
    have no other required parameter, so the host never guesses which optional parameter means the request.

    Raises:
        TypeError: If the factory cannot receive the request in one of these two ways.
    """
    message = (
        f"{kind} factory must accept the request as a parameter named 'request' or as its first positional "
        "parameter, with no other required arguments."
    )
    try:
        signature = inspect.signature(factory)
    except (TypeError, ValueError) as exc:
        raise TypeError(message) from exc
    named = signature.parameters.get("request")
    if named is not None and named.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    ):
        try:
            signature.bind(request=object())
        except TypeError:
            pass
        else:
            return "keyword"
    first = next(iter(signature.parameters.values()), None)
    if first is not None and (
        first.kind is inspect.Parameter.VAR_POSITIONAL
        or (
            first.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            and first.default is inspect.Parameter.empty
        )
    ):
        try:
            signature.bind(object())
        except TypeError:
            pass
        else:
            return "positional"
    raise TypeError(message)


def _call_factory(factory: Callable[..., Any], request: object, style: _RequestCallStyle) -> Any:
    """Call a validated factory once; a factory exception is never retried with the other call form."""
    return factory(request=request) if style == "keyword" else factory(request)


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


class WorkflowFactory(Protocol[AgentRequestT]):
    """Create a freshly built workflow from a request passed by the name ``request``."""

    def __call__(self, *, request: AgentRequestT) -> Workflow | Awaitable[Workflow]:
        """Build a workflow, optionally using the current request."""
        ...


WorkflowSource: TypeAlias = Callable[[RequestT], Workflow | Awaitable[Workflow]] | WorkflowFactory[RequestT]


_MAX_STRONG_RESOURCE_IDENTITIES = 1024


_CLIENT_CONTROLS = frozenset({
    "additional_function_arguments",
    "background",
    "call_id",
    "checkpoint_id",
    "checkpoint_storage",
    "continuation_token",
    "conversation",
    "conversation_id",
    "input",
    "messages",
    "previous_response_id",
    "response_id",
    "responses",
    "service_session_id",
    "session",
    "session_id",
    "agent_session_id",
    "store",
    "stream",
    "user_id",
})


class _NativeAgentOptions(AgentMiddleware):
    """Apply native workflow options at the existing agent boundary, not as client **kwargs."""

    def __init__(self, scope: FoundryRequestScope) -> None:
        self.scope = scope

    async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
        options = context.client_kwargs.pop("options", {})
        if not isinstance(options, Mapping):
            raise TypeError("Native workflow model options must be a mapping.")
        options = cast(Mapping[str, Any], options)
        if (_CLIENT_CONTROLS - {"store"}).intersection(options):
            raise ValueError("Native workflow model options cannot override hosting or transport controls.")
        if context.session is not None and context.session.service_session_id is not None:
            raise RuntimeError("Native workflow checkpoints cannot resume a private downstream service session.")
        effective = {**(context.options or {}), **options}
        client = getattr(context.agent, "client", None)
        if getattr(client, "STORES_BY_DEFAULT", None) is True:
            effective["store"] = False
        else:
            if effective.pop("store", None) is True:
                raise RuntimeError("The native workflow client cannot safely override a storing runtime option.")
        context.options = effective

        def check_result(result: AgentResponse[Any]) -> None:
            if context.session is not None and context.session.service_session_id is not None:
                raise RuntimeError("The native workflow client stored a service session despite store=False.")
            if result.continuation_token is not None:
                raise RuntimeError("Native workflows cannot checkpoint an unfinished provider background response.")

        if context.stream:
            context.stream_result_hooks.append(check_result)
        await call_next()
        if not context.stream and isinstance(context.result, AgentResponse):
            check_result(context.result)


def prepare_workflow_kwargs(
    workflow: Workflow,
    turn: WorkflowTurn[Any],
    scope: FoundryRequestScope,
    *,
    stored: bool = True,
    fresh_factory: bool = False,
) -> tuple[WorkflowInvocationKwargs, WorkflowInvocationKwargs]:
    """Separate model options, explicit tool kwargs, and trusted current-call context.

    Agent executors use Microsoft Agent Framework checkpoint history, not downstream service storage.
    Applications keep tool context in ``function_invocation_kwargs``; generation
    options cannot become workflow, agent lifecycle, or storage controls.
    ``Agent`` uses its existing middleware boundary without changing defaults.
    Bare ``RawAgent`` requires ``fresh_factory`` from a validated resolver,
    explicit non-storing defaults, and pre-materialized matching model overrides.
    No nested options keyword is forwarded to a bare client's ``**kwargs``.
    """
    client, _ = workflow._resolve_invocation_kwargs(  # pyright: ignore[reportPrivateUsage]
        turn.client_kwargs or {}, "client_kwargs"
    )
    functions, _ = workflow._resolve_invocation_kwargs(  # pyright: ignore[reportPrivateUsage]
        turn.function_invocation_kwargs or {}, "function_invocation_kwargs"
    )

    def validate_values(value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in cast(Mapping[object, Any], value)):
            raise TypeError("Workflow kwargs must have string-keyed mappings for global and executor values.")
        return dict(cast(Mapping[str, Any], value))

    global_client = validate_values(client.get("global_kwargs", {}))
    specific_client = {
        key: validate_values(value) for key, value in cast(dict[str, Any], client.get("executor_kwargs", {})).items()
    }
    for values in (global_client, *specific_client.values()):
        if _CLIENT_CONTROLS.intersection(values):
            raise _InvalidTurnError("Workflow client kwargs cannot override hosting, agent, or transport controls.")
        if "options" in values:
            values["options"] = validate_values(values["options"])
            if _CLIENT_CONTROLS.intersection(values["options"]):
                raise _InvalidTurnError("Workflow model options cannot override hosting, agent, or transport controls.")

    # Platform identity is never passed as tool runtime kwargs: MCP tools forward any runtime kwarg whose
    # name their server declares. Tools read it from the AgentServer request context instead.
    global_model_options = global_client.pop("options", {})
    agents = list(workflow_agent_targets(workflow))
    for executor_id, agent_value in agents:
        if not isinstance(agent_value, RawAgent):
            raise TypeError(
                "Native workflow custom agents must expose a verifiable client/storage contract. "
                "Use Agent or a validated fresh RawAgent factory."
            )
        agent = cast(RawAgent[Any], agent_value)
        if any(
            agent.default_options.get(name) is not None
            for name in _CLIENT_CONTROLS - {"store", "instructions", "tools"}
        ):
            raise ValueError("Native workflow agents cannot have downstream continuation or hosting identity defaults.")
        stores = getattr(agent.client, "STORES_BY_DEFAULT", None)
        if not isinstance(stores, bool) or (not stores and agent.default_options.get("store") is True):
            raise TypeError(
                "Native workflow clients must declare storage support so hosting can disable inner storage."
            )
        if not stored and any(
            isinstance(provider, HistoryProvider)
            and not isinstance(provider, InMemoryHistoryProvider)
            and (provider.store_inputs or provider.store_outputs or provider.store_context_messages)
            for provider in agent.context_providers
        ):
            raise _InvalidTurnError("store=false cannot disable an external workflow HistoryProvider.")
        values = specific_client.setdefault(executor_id, {})
        effective = {**global_model_options, **values.get("options", {})}
        if isinstance(agent_value, Agent):
            if stores:
                effective["store"] = False
            values["options"] = effective
            policies = [
                middleware for middleware in agent_value.middleware or () if isinstance(middleware, _NativeAgentOptions)
            ]
            if policies:
                if len(policies) != 1 or policies[0].scope != scope:
                    raise RuntimeError("Native workflow option policy cannot be shared across request scopes.")
            else:
                agent_value.middleware = [*(agent_value.middleware or ()), _NativeAgentOptions(scope)]
        else:
            if not fresh_factory:
                raise TypeError("Native RawAgent workflows require a validated request-aware fresh factory.")
            if stores and agent.default_options.get("store") is not False:
                raise ValueError("A storing native RawAgent client requires explicit factory default store=False.")
            if any(agent.default_options.get(key) != value for key, value in effective.items()):
                raise ValueError(
                    "RawAgent workflow generation overrides must be materialized in the fresh factory defaults."
                )
            values.pop("options", None)
    global_functions = validate_values(functions.get("global_kwargs", {}))
    specific_functions = {
        key: validate_values(value) for key, value in cast(dict[str, Any], functions.get("executor_kwargs", {})).items()
    }
    return (
        WorkflowInvocationKwargs(global_client, specific_client),
        WorkflowInvocationKwargs(global_functions, specific_functions),
    )


def workflow_executors(workflow: Workflow) -> Iterator[AgentExecutor]:
    """Walk agent executors, including those in built subworkflows."""
    for executor in workflow.get_executors_list():
        if isinstance(executor, AgentExecutor):
            yield executor
        elif isinstance(executor, WorkflowExecutor):
            yield from workflow_executors(executor.workflow)


def workflow_agent_targets(workflow: Workflow) -> Iterator[tuple[str, SupportsAgentRun]]:
    """Walk core and registry-backed executor agents with their run-kwargs routing IDs."""
    seen: set[tuple[str, int]] = set()
    for graph in _workflow_graphs(workflow):
        for executor in graph.get_executors_list():
            values: list[object] = []
            if isinstance(executor, AgentExecutor):
                values.append(executor.agent)
            registry = getattr(executor, "_agents", None)
            if isinstance(registry, Mapping):
                values.extend(cast(Mapping[object, object], registry).values())
            for value in values:
                agent = value.agent if isinstance(value, AgentExecutor) else value
                if not isinstance(agent, SupportsAgentRun):
                    raise TypeError("A workflow agent registry contains an unsupported agent value.")
                key = (executor.id, id(agent))
                if key in seen:
                    continue
                seen.add(key)
                yield executor.id, agent


def workflow_agents(workflow: Workflow) -> Iterator[SupportsAgentRun]:
    """Walk every unique agent owned by core or registry-backed executors."""
    seen: set[int] = set()
    for _, agent in workflow_agent_targets(workflow):
        if id(agent) in seen:
            continue
        seen.add(id(agent))
        yield agent


def _workflow_graphs(workflow: Workflow) -> Iterator[Workflow]:
    yield workflow
    for executor in workflow.get_executors_list():
        if isinstance(executor, WorkflowExecutor):
            yield from _workflow_graphs(executor.workflow)


def validate_workflow_provider_state(workflow: Workflow, checkpoint: WorkflowCheckpoint | None = None) -> None:
    """Refuse unexpected private service continuation before pairing or publishing native output."""
    if checkpoint is None:
        for executor in workflow_executors(workflow):
            if executor._session.service_session_id is not None:  # pyright: ignore[reportPrivateUsage]
                raise RuntimeError("The native workflow client stored a service session despite store=False.")
        return
    states = checkpoint.state.get("_executor_state", {})
    if not isinstance(states, Mapping):
        raise ValueError("Invalid native workflow executor checkpoint state.")
    states = cast(Mapping[str, Any], states)
    for executor in workflow.get_executors_list():
        state = states.get(executor.id, {})
        if not isinstance(state, Mapping):
            raise ValueError("Invalid native workflow executor checkpoint state.")
        state = cast(Mapping[str, Any], state)
        if isinstance(executor, AgentExecutor):
            session = state.get("agent_session", {})
            if not isinstance(session, Mapping):
                raise ValueError("Invalid native workflow agent checkpoint state.")
            session = cast(Mapping[str, Any], session)
            if session.get("service_session_id") is not None:
                raise RuntimeError("The native workflow checkpoint contains unexpected private service continuation.")
        elif isinstance(executor, WorkflowExecutor):
            child = state.get("sub_workflow_checkpoint")
            if child is not None:
                if not isinstance(child, WorkflowCheckpoint):
                    raise ValueError("Invalid native subworkflow checkpoint state.")
                validate_workflow_provider_state(executor.workflow, child)


def validate_workflow_source(source: object) -> None:
    """Require a factory accepting the protocol's request object."""
    if isinstance(source, (Workflow, SupportsAgentRun)) or not callable(source) or inspect.isclass(source):
        raise TypeError("workflow must be a request-aware factory returning a freshly built Workflow.")
    _request_call_style(source, "workflow")


class WorkflowResolver(Generic[RequestT]):
    """Reject reuse of mutable graphs and known request-bound resources.

    This is an ownership guard, not a clone operation or a proof that arbitrary
    application globals are stateless. Factories must allocate their resources
    without performing workflow or tool side effects.
    """

    def __init__(self, source: WorkflowSource[RequestT]) -> None:
        validate_workflow_source(source)
        self.source = source
        self._call_style: _RequestCallStyle = _request_call_style(source, "workflow")
        self._owned: dict[int, weakref.ReferenceType[Any]] = {}
        self._strong_owned: OrderedDict[int, object] = OrderedDict()

    async def resolve(self, request: RequestT) -> Workflow:
        """Resolve one fresh built graph without sharing executors, agents, clients, or providers."""
        result = _call_factory(self.source, request, self._call_style)
        workflow = await result if inspect.isawaitable(result) else result
        if not isinstance(workflow, Workflow):
            raise TypeError(
                "The workflow factory must return a built Workflow, not an agent, WorkflowAgent, or WorkflowBuilder."
            )
        resources: list[object] = []

        def collect(graph: Workflow) -> None:
            if (
                graph.status != WorkflowRunState.IDLE
                or graph.get_last_checkpoint_id() is not None
                or graph._runner.state.export_state()  # pyright: ignore[reportPrivateUsage]
                or graph._is_run_active()  # pyright: ignore[reportPrivateUsage]
            ):
                raise RuntimeError("Native hosting requires a freshly built, unrun workflow.")
            if graph._runner_context.has_checkpointing():  # pyright: ignore[reportPrivateUsage]
                raise RuntimeError("Native hosting owns checkpoint storage; build the workflow without a store.")
            resources.extend((graph, graph._runner_context))  # pyright: ignore[reportPrivateUsage]
            for executor in graph.get_executors_list():
                resources.append(executor)
                if isinstance(executor, WorkflowExecutor):
                    collect(executor.workflow)

        collect(workflow)
        for agent_value in workflow_agents(workflow):
            resources.append(agent_value)
            if isinstance(agent_value, RawAgent):
                agent = cast(RawAgent[Any], agent_value)
                resources.append(agent.client)
                resources.extend(agent.context_providers)
                resources.extend(agent.mcp_tools)
                tools = agent.default_options.get("tools", ())
                if isinstance(tools, Sequence):
                    resources.extend(tool for tool in cast(Sequence[object], tools) if not isinstance(tool, Mapping))
        unique_resources = {id(resource): resource for resource in resources}
        for identifier, resource in unique_resources.items():
            previous = self._owned.get(id(resource))
            if (previous is not None and previous() is resource) or self._strong_owned.get(identifier) is resource:
                raise RuntimeError(
                    "Native workflow requests cannot share workflows, executors, agents, clients, or providers. "
                    "Use a request-aware factory that creates fresh instances."
                )
        for identifier, resource in unique_resources.items():
            try:
                self._owned[identifier] = weakref.ref(resource, lambda ref, key=identifier: self._forget(key, ref))
            except TypeError:
                # Some valid slotted protocol implementations omit __weakref__.
                # Keep a bounded exact-identity fallback rather than rejecting them
                # or retaining unbounded request resources for the host lifetime.
                self._strong_owned[identifier] = resource
                self._strong_owned.move_to_end(identifier)
                while len(self._strong_owned) > _MAX_STRONG_RESOURCE_IDENTITIES:
                    self._strong_owned.popitem(last=False)
        return workflow

    def _forget(self, key: int, reference: weakref.ReferenceType[Any]) -> None:
        if self._owned.get(key) is reference:
            del self._owned[key]


StoreT = TypeVar("StoreT")


def _encoded_checkpoint_hash(value: Any) -> str:
    """Hash the exact JSON-compatible representation acknowledged by storage."""
    payload = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _parse_checkpoint_timestamp(timestamp: str) -> datetime:
    """Treat naive checkpoint timestamps as UTC when comparing checkpoints."""
    parsed = datetime.fromisoformat(timestamp)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _select_latest_checkpoint(checkpoints: list[WorkflowCheckpoint]) -> WorkflowCheckpoint:
    """Return the latest checkpoint, resolving timestamp ties through the lineage chain.

    Mirrors the tie-breaker used by the core checkpoint storages. Checkpoints taken at the
    same superstep boundary can share a timestamp. Among the checkpoints with the newest
    timestamp, one that another of them names as its ``previous_checkpoint_id`` is
    superseded, so the result does not depend on the order the store lists keys in.
    If several unsuperseded candidates remain, the one with the greatest ``checkpoint_id``
    is returned, so the choice among them is stable too.
    """
    newest_timestamp = max(_parse_checkpoint_timestamp(cp.timestamp) for cp in checkpoints)
    candidates = [cp for cp in checkpoints if _parse_checkpoint_timestamp(cp.timestamp) == newest_timestamp]
    superseded_ids = {cp.previous_checkpoint_id for cp in candidates}
    leaves = [cp for cp in candidates if cp.checkpoint_id not in superseded_ids]
    return max(leaves or candidates, key=lambda cp: cp.checkpoint_id)


def _store_scope(config: AgentConfig, platform_context: FoundryAgentRequestContext) -> FoundryRequestScope | None:
    if not config.is_hosted:
        return None
    return FoundryRequestScope.from_context(config, platform_context)


def _store_name(root: str, scope: FoundryRequestScope | None, context_id: str | None = None) -> str:
    if scope is None:
        return f"{root}/{context_id}" if context_id is not None else root
    name = f"{root}/v2/{scope.storage_key}"
    if context_id is not None:
        name += f"/{hashlib.sha256(context_id.encode('utf-8')).hexdigest()[:24]}"
    return name


class StoreProvider(ABC, Generic[StoreT]):
    """Provide store for a hosting environment."""

    @abstractmethod
    def get_store(self, *, config: AgentConfig, platform_context: FoundryAgentRequestContext) -> StoreT:
        """Get store for a hosting environment.

        Args:
            config: The resolved agent server configuration.
            platform_context: The request-scoped platform context for the current request.

        Returns:
            The store instance for the given hosting environment.
        """


class ContextScopedStoreProvider(ABC, Generic[StoreT]):
    """Provide a context-scoped store for a hosting environment.

    Use this when state must be queried or managed as a collection belonging to
    one context, rather than accessed only by an individual item ID. The context
    can be a conversation ID or another identifier that groups related state.
    """

    @abstractmethod
    def get_store(
        self,
        *,
        config: AgentConfig,
        context_id: str,
        platform_context: FoundryAgentRequestContext,
    ) -> StoreT:
        """Get a context-scoped store for a hosting environment.

        Args:
            config: The resolved agent server configuration.
            context_id: A string that uniquely identifies the context for which the store is scoped.
            platform_context: The request-scoped platform context for the current request.

        Returns:
            The store instance for the given hosting environment and context ID.
        """


# region Checkpoint persistence


class FoundryCheckpointStore:
    """Checkpoint store backed by the `FoundryStateStore`."""

    DEFAULT_ROOT_SCOPE = "checkpoints"

    def __init__(
        self,
        context_id: str,
        platform_context: FoundryAgentRequestContext,
        *,
        allowed_checkpoint_types: list[str] | None = None,
        scope: FoundryRequestScope | None = None,
    ) -> None:
        """Initialize a Foundry-scoped checkpoint store for the given context ID.

        Args:
            context_id: A string that uniquely identifies the context for which the checkpoint store is scoped.
                        This can be used to isolate checkpoints for different workflow runs.
            platform_context: The request-scoped platform context for the current request.
            allowed_checkpoint_types: Additional types (beyond the built-in safe set
                and framework types) that are permitted during checkpoint
                deserialization.  Each entry should be a ``"module:qualname"``
                string (e.g., ``"my_app.models:MyState"``).
            scope: Trusted request scope for hosted sandbox isolation.
        """
        if not context_id:
            raise ValueError("context_id must be provided to initialize a FoundryCheckpointStore.")

        self.context_id = context_id
        self.platform_context = platform_context
        self._allowed_types: frozenset[str] = frozenset(allowed_checkpoint_types or [])
        self._scope = scope

    async def _get_store(self) -> FoundryStateStore:
        return await FoundryStateStore.get_or_create(
            _store_name(self.DEFAULT_ROOT_SCOPE, self._scope, self.context_id),
            user_isolation=True,
        )

    async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:
        """Save a workflow checkpoint to the store.

        Args:
            checkpoint: The workflow checkpoint to save.

        The checkpoint will be serialized to a dictionary and then encoded before being stored.

        Returns:
            The ID of the saved checkpoint.
        """
        from agent_framework._workflows._checkpoint_encoding import encode_checkpoint_value

        encoded_checkpoint = encode_checkpoint_value(checkpoint.to_dict())

        store = await self._get_store()
        async with store:
            await store.set_item(checkpoint.checkpoint_id, encoded_checkpoint, call_id=self.platform_context.call_id)
            return checkpoint.checkpoint_id

    async def _load_encoded(self, checkpoint_id: CheckpointID) -> Any:
        store = await self._get_store()
        async with store:
            item = await store.get_item(checkpoint_id, call_id=self.platform_context.call_id)
        if item is None:
            raise WorkflowCheckpointException(f"No checkpoint found with ID {checkpoint_id}")
        return item.value

    async def load(self, checkpoint_id: CheckpointID) -> WorkflowCheckpoint:
        """Load a workflow checkpoint from the store.

        Args:
            checkpoint_id: The ID of the checkpoint to load.

        Returns:
            The loaded workflow checkpoint.

        Raises:
            WorkflowCheckpointException: If no checkpoint is found with the given ID.
        """
        from agent_framework._workflows._checkpoint_encoding import decode_checkpoint_value

        encoded = await self._load_encoded(checkpoint_id)
        return WorkflowCheckpoint.from_dict(decode_checkpoint_value(encoded, allowed_types=self._allowed_types))

    async def load_with_hash(self, checkpoint_id: CheckpointID) -> tuple[WorkflowCheckpoint, str]:
        """Load a checkpoint and hash its exact persisted encoding.

        Pickle is not a canonical serialization across Python versions or repeated
        encodes. Hashing the acknowledged storage value preserves exact tamper
        detection without rejecting an unchanged checkpoint after deserialization.
        """
        from agent_framework._workflows._checkpoint_encoding import decode_checkpoint_value

        encoded = await self._load_encoded(checkpoint_id)
        checkpoint = WorkflowCheckpoint.from_dict(decode_checkpoint_value(encoded, allowed_types=self._allowed_types))
        return checkpoint, _encoded_checkpoint_hash(encoded)

    async def list_checkpoints(self, *, workflow_name: str) -> list[WorkflowCheckpoint]:
        """List all workflow checkpoints for a given workflow name."""
        from agent_framework._workflows._checkpoint_encoding import decode_checkpoint_value

        store = await self._get_store()
        checkpoints: list[WorkflowCheckpoint] = []
        after: str | None = None
        async with store:
            while True:
                page = await store.list_keys(after=after, call_id=self.platform_context.call_id)
                for item_key in page.keys:
                    item = await store.get_item(item_key.key, call_id=self.platform_context.call_id)
                    if item is None:
                        continue
                    checkpoint = WorkflowCheckpoint.from_dict(
                        decode_checkpoint_value(item.value, allowed_types=self._allowed_types)
                    )
                    if checkpoint.workflow_name == workflow_name:
                        checkpoints.append(checkpoint)
                if not page.has_more or page.last_id is None:
                    break
                after = page.last_id
        return checkpoints

    async def delete(self, checkpoint_id: CheckpointID) -> bool:
        store = await self._get_store()
        async with store:
            deleted_item = await store.delete_item(checkpoint_id, call_id=self.platform_context.call_id)
        return deleted_item.id is not None

    async def get_latest(self, *, workflow_name: str) -> WorkflowCheckpoint | None:
        """Get the latest checkpoint, treating naive timestamps as UTC for comparison."""
        checkpoints = await self.list_checkpoints(workflow_name=workflow_name)
        if not checkpoints:
            return None
        return _select_latest_checkpoint(checkpoints)

    async def list_checkpoint_ids(self, *, workflow_name: str) -> list[CheckpointID]:
        checkpoints = await self.list_checkpoints(workflow_name=workflow_name)
        return [checkpoint.checkpoint_id for checkpoint in checkpoints]


class CheckpointStoreProvider(ContextScopedStoreProvider[CheckpointStorage]):
    """Provide workflow checkpoint store scoped to a context.

    A workflow context can contain multiple checkpoints. Scoping establishes the
    collection boundary used to list checkpoints, restore the latest checkpoint,
    and clean up older checkpoints without affecting another workflow context.

    This defaults to using the `FoundryCheckpointStore` in all environments.
    """

    def __init__(self, *, allowed_checkpoint_types: list[str] | None = None) -> None:
        """Initialize the provider.

        Args:
            allowed_checkpoint_types: Additional types (beyond the built-in safe set
                and framework types) that are permitted during checkpoint
                deserialization, forwarded to every store this provider creates.
                Each entry should be a ``"module:qualname"`` string
                (e.g., ``"my_app.models:MyState"``).
        """
        self._allowed_checkpoint_types = allowed_checkpoint_types

    def validate_checkpoint_value(self, value: object) -> None:
        """Verify a value can round-trip through this provider's restricted decoder.

        Native hosts use this before claiming a stored typed workflow turn so an
        omitted application allowlist fails before executors or tools run.
        """
        from agent_framework._workflows._checkpoint_encoding import (
            decode_checkpoint_value,
            encode_checkpoint_value,
        )

        decode_checkpoint_value(
            encode_checkpoint_value(value),
            allowed_types=frozenset(self._allowed_checkpoint_types or ()),
        )

    def get_store(
        self,
        *,
        config: AgentConfig,
        context_id: str,
        platform_context: FoundryAgentRequestContext,
    ) -> CheckpointStorage:
        """Get checkpoint store for the requested hosting environment."""
        if not context_id:
            raise ValueError("context_id must be provided to get a checkpoint store.")

        return self.get_store_for_scope(
            context_id=context_id,
            platform_context=platform_context,
            scope=_store_scope(config, platform_context),
        )

    def get_store_for_scope(
        self,
        *,
        scope: FoundryRequestScope | None,
        context_id: str,
        platform_context: FoundryAgentRequestContext,
    ) -> CheckpointStorage:
        """Create a checkpoint store using a host's already validated scope.

        Native hosts use this after protocol-specific identity resolution.
        ``get_store`` retains its strict configuration-based scope validation.

        Args:
            scope: Trusted user and sandbox scope resolved by the protocol host.
            context_id: Native workflow lineage's checkpoint collection.
            platform_context: The current request's storage authorization context.
        """
        return FoundryCheckpointStore(
            context_id,
            platform_context,
            allowed_checkpoint_types=self._allowed_checkpoint_types,
            scope=scope,
        )


def validate_turn_checkpoint_types(
    provider: ContextScopedStoreProvider[CheckpointStorage], turn: WorkflowTurn[Any], *, stored: bool
) -> None:
    """Fail a stored turn whose input or reply the default checkpoint decoder would not restore.

    Native hosts call this before ``claim()``, so an omitted application allowlist fails before the host
    consumes a reply batch or runs an executor. A custom provider owns its own type policy.

    Raises:
        _InvalidTurnError: If the input or a reply uses a type that is not checkpoint-allowlisted.
    """
    if not stored or not isinstance(provider, CheckpointStoreProvider):
        return
    values: list[tuple[str, object]] = []
    if turn.input is not None:
        values.append(("input", turn.input))
    if turn.responses is not None:
        values.extend(("reply", reply) for reply in turn.responses.values())
    for kind, value in values:
        try:
            provider.validate_checkpoint_value(value)
        except WorkflowCheckpointException as exc:
            raise _InvalidTurnError(
                f"Stored native workflow {kind} uses an application type that is not checkpoint-allowlisted. "
                'Configure CheckpointStoreProvider(allowed_checkpoint_types=["module:qualname"]).'
            ) from exc


# endregion Checkpoint persistence

# region Agent session persistence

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


_SESSION_CONFLICT_MESSAGE = "Another request advanced this agent session; reload before writing."


class AgentSessionConflictError(RuntimeError):
    """Another request advanced an agent session before this conditional write.

    The default session store raises this when a write loses to a newer one. A custom ``SessionStore``
    raises it from ``set`` to report the same condition. Both agent hosts then answer with their conflict
    result instead of a server error. The hosts send their own text to the caller, not this message.
    """

    def __init__(self, message: str = _SESSION_CONFLICT_MESSAGE) -> None:
        super().__init__(message)


def is_agent_session_conflict(exc: BaseException) -> bool:
    """Report whether a failed session write, or an exception that wraps one, lost a conditional write.

    A store built directly on ``FoundryStateStore`` can let the storage conflict propagate, so that is
    accepted beside ``AgentSessionConflictError``.
    """
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, (AgentSessionConflictError, FoundryStorageConflictError, FoundryStoragePreconditionError)):
            return True
        cause = cause.__cause__
    return False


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


# endregion Agent session persistence

# region Native agent approval state

# The agent records pending approvals in its session. A caller-facing ID names one issued occurrence
# and cannot bind to a later request that reuses the same native ID.
# Private property of a pending approval request: the occurrence that a host issued to the caller.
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


# endregion Native agent approval state


# region Native workflow state

_CONFLICT = "Another request advanced this workflow. Reload its current response or start a fresh lineage."
_NO_PREVIOUS_CHECKPOINT = "The previous response has no completed workflow checkpoint in this trusted scope."
_BLOCKED = "This workflow turn was interrupted or failed; start a fresh workflow lineage to avoid replaying effects."


class WorkflowConflictError(RuntimeError):
    """A scoped workflow head, graph, or reply authority no longer permits this turn."""


class WorkflowBlockedError(WorkflowConflictError):
    """A failed or cancelled turn blocks its lineage to prevent uncertain effect replay."""


class _WorkflowContinuationError(WorkflowConflictError):
    """This continuation cannot proceed from its response or graph. The caller must change the request."""


def _key(kind: str, identifier: str) -> str:
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("A non-empty workflow state identifier is required.")
    return f"{kind}-{hashlib.sha256(identifier.encode('utf-8')).hexdigest()}"


def _json_object(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate snapshots without arbitrary encoders or success-shaped string fallbacks."""
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise TypeError("A workflow output snapshot must be a JSON object.")
    return cast(dict[str, Any], json.loads(json.dumps(dict(value), allow_nan=False)))


def _checkpoint_hash(checkpoint: WorkflowCheckpoint) -> str:
    encoded = encode_checkpoint_value(checkpoint.to_dict())
    return hashlib.sha256(json.dumps(encoded, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class WorkflowBinding:
    """The exact checkpoint for one outer response, not a sandbox or provider session."""

    response_id: str
    checkpoint_id: str | None
    lineage_id: str
    workflow_name: str
    graph_hash: str
    scope_key: str
    checkpoint_hash: str | None = None
    conversation_id: str | None = None
    previous_response_id: str | None = None

    @classmethod
    def from_value(cls, value: Any, scope: FoundryRequestScope) -> WorkflowBinding:
        if not isinstance(value, dict):
            raise ValueError("Invalid persisted workflow binding.")
        value = cast(dict[str, Any], value)
        if set(value) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid persisted workflow binding.")
        for name in ("response_id", "lineage_id", "workflow_name", "graph_hash", "scope_key"):
            if not isinstance(value[name], str) or not value[name]:
                raise ValueError("Invalid persisted workflow binding.")
        for name in ("checkpoint_id", "checkpoint_hash", "conversation_id", "previous_response_id"):
            if value[name] is not None and (not isinstance(value[name], str) or not value[name]):
                raise ValueError("Invalid persisted workflow binding.")
        if (value["checkpoint_id"] is None) != (value["checkpoint_hash"] is None):
            raise ValueError("Invalid persisted workflow checkpoint identity.")
        binding = cls(**value)
        if binding.scope_key != scope.storage_key:
            raise _WorkflowScopeError("The workflow state is not available in this trusted scope.")
        return binding


@dataclass(frozen=True)
class WorkflowRecord:
    """A per-response checkpoint/output pair retained independently of a later head."""

    binding: WorkflowBinding
    owner: str
    status: Literal["active", "completed", "blocked"]
    snapshot: dict[str, Any] | None = None
    approvals: dict[str, str] | None = None

    @classmethod
    def from_value(cls, value: Any, scope: FoundryRequestScope) -> WorkflowRecord:
        if not isinstance(value, dict):
            raise ValueError("Invalid persisted workflow response pair.")
        value = cast(dict[str, Any], value)
        if set(value) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid persisted workflow response pair.")
        binding = WorkflowBinding.from_value(value["binding"], scope)
        if (
            not isinstance(value["owner"], str)
            or not value["owner"]
            or value["status"]
            not in (
                "active",
                "completed",
                "blocked",
            )
        ):
            raise ValueError("Invalid persisted workflow response pair.")
        snapshot = value["snapshot"]
        if snapshot is not None:
            snapshot = _json_object(snapshot)
        raw_approvals = value["approvals"]
        approvals: dict[str, str] | None = None
        if raw_approvals is not None:
            if not isinstance(raw_approvals, dict):
                raise ValueError("Invalid persisted workflow reply authority.")
            approvals = {}
            for wire_id, request_id in cast(dict[object, object], raw_approvals).items():
                if not isinstance(wire_id, str) or not wire_id or not isinstance(request_id, str) or not request_id:
                    raise ValueError("Invalid persisted workflow reply authority.")
                approvals[wire_id] = request_id
        if value["status"] == "completed" and (binding.checkpoint_id is None or snapshot is None):
            raise ValueError("A completed workflow response requires an exact checkpoint/output pair.")
        return cls(binding, value["owner"], value["status"], snapshot, approvals)


@dataclass(frozen=True)
class WorkflowHead:
    """One CAS authority for a lineage, including its optional named conversation."""

    lineage_id: str
    conversation_id: str | None
    binding: WorkflowBinding | None = None
    response_id: str | None = None
    owner: str | None = None
    blocked: bool = False

    @classmethod
    def from_value(cls, value: Any, scope: FoundryRequestScope) -> WorkflowHead:
        if not isinstance(value, dict):
            raise ValueError("Invalid persisted workflow head.")
        value = cast(dict[str, Any], value)
        if set(value) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid persisted workflow head.")
        if not isinstance(value["lineage_id"], str) or not value["lineage_id"] or type(value["blocked"]) is not bool:
            raise ValueError("Invalid persisted workflow head.")
        for name in ("conversation_id", "response_id", "owner"):
            if value[name] is not None and (not isinstance(value[name], str) or not value[name]):
                raise ValueError("Invalid persisted workflow head.")
        if (value["owner"] is None) != (value["response_id"] is None):
            raise ValueError("Invalid persisted workflow claim.")
        binding = WorkflowBinding.from_value(value["binding"], scope) if value["binding"] is not None else None
        if binding is not None and (
            binding.lineage_id != value["lineage_id"] or binding.conversation_id != value["conversation_id"]
        ):
            raise ValueError("Invalid persisted workflow head binding.")
        return cls(
            value["lineage_id"],
            value["conversation_id"],
            binding,
            value["response_id"],
            value["owner"],
            value["blocked"],
        )


class FoundryWorkflowBindingStore:
    """Persist scoped per-response pairs and fenced linear workflow claims."""

    def __init__(self, scope: FoundryRequestScope) -> None:
        self.scope = scope

    async def _get_store(self) -> FoundryStateStore:
        return await FoundryStateStore.get_or_create(
            f"workflow_bindings/v2/{self.scope.storage_key}", user_isolation=True
        )

    async def get_response(self, response_id: str) -> tuple[WorkflowRecord | None, str | None]:
        store = await self._get_store()
        async with store:
            item = await store.get_item(_key("response", response_id), call_id=self.scope.call_id)
        if item is None:
            return None, None
        record = WorkflowRecord.from_value(item.value, self.scope)
        if record.binding.response_id != response_id or not item.etag:
            raise ValueError("Invalid persisted workflow response identity or ETag.")
        return record, item.etag

    async def get_head(self, lineage_id: str, conversation_id: str | None) -> tuple[WorkflowHead | None, str | None]:
        store = await self._get_store()
        key = _key("conversation", conversation_id) if conversation_id is not None else _key("lineage", lineage_id)
        async with store:
            item = await store.get_item(key, call_id=self.scope.call_id)
        if item is None:
            return None, None
        head = WorkflowHead.from_value(item.value, self.scope)
        if (
            head.conversation_id != conversation_id
            or (conversation_id is None and head.lineage_id != lineage_id)
            or not item.etag
        ):
            raise ValueError("Invalid persisted workflow head identity or ETag.")
        return head, item.etag

    async def save_response(self, record: WorkflowRecord, *, expected_etag: str | None) -> str:
        if record.binding.scope_key != self.scope.storage_key:
            raise _WorkflowScopeError("Cannot write workflow state outside its trusted scope.")
        return await self._write(_key("response", record.binding.response_id), asdict(record), expected_etag)

    async def save_head(self, head: WorkflowHead, *, expected_etag: str | None) -> str:
        if head.binding is not None and head.binding.scope_key != self.scope.storage_key:
            raise _WorkflowScopeError("Cannot write workflow state outside its trusted scope.")
        key = (
            _key("conversation", head.conversation_id)
            if head.conversation_id is not None
            else _key("lineage", head.lineage_id)
        )
        return await self._write(key, asdict(head), expected_etag)

    async def delete_response(self, response_id: str, *, expected_etag: str) -> bool:
        """Conditionally delete a superseded response record."""
        store = await self._get_store()
        async with store:
            try:
                deleted = await store.delete_item(
                    _key("response", response_id),
                    if_match=expected_etag,
                    call_id=self.scope.call_id,
                )
            except (FoundryStorageConflictError, FoundryStoragePreconditionError) as exc:
                raise WorkflowConflictError(_CONFLICT) from exc
        return deleted.id is not None

    async def _write(self, key: str, value: dict[str, Any], expected_etag: str | None) -> str:
        store = await self._get_store()
        async with store:
            try:
                if expected_etag is None:
                    result = await store.create_item(key, value, call_id=self.scope.call_id)
                else:
                    result = await store.set_item(key, value, if_match=expected_etag, call_id=self.scope.call_id)
            except (FoundryStorageConflictError, FoundryStoragePreconditionError) as exc:
                raise WorkflowConflictError(_CONFLICT) from exc
        if not result.etag:
            raise RuntimeError("Workflow storage did not acknowledge a conditional write with an ETag.")
        return result.etag


class _CheckpointWrites:
    """Track acknowledged core saves, never selecting an unrelated latest checkpoint."""

    def __init__(self, storage: CheckpointStorage, run: HostedWorkflowRun) -> None:
        self.storage = storage
        self.run = run
        self.last_checkpoint: WorkflowCheckpoint | None = None
        self.acknowledged_ids: set[str] = set()

    async def save(self, checkpoint: WorkflowCheckpoint) -> str:
        await self.run.assert_claim()
        validate_workflow_provider_state(self.run.workflow, checkpoint)
        identifier = await self.storage.save(checkpoint)
        if identifier != checkpoint.checkpoint_id:
            raise RuntimeError("Workflow checkpoint storage acknowledged a different checkpoint.")
        self.last_checkpoint = checkpoint
        self.acknowledged_ids.add(identifier)
        return identifier

    async def load(self, checkpoint_id: str) -> WorkflowCheckpoint:
        checkpoint = await self.storage.load(checkpoint_id)
        # Core checkpoint restoration follows run-kwargs setup. Retain fresh request
        # kwargs rather than restoring the previous request's private call context.
        fresh = self.run.workflow._runner.state.export_state()  # pyright: ignore[reportPrivateUsage]
        state = dict(checkpoint.state)
        for key in (WORKFLOW_RUN_KWARGS_KEY, RESOLVED_WORKFLOW_RUN_KWARGS_KEY, ROUTED_WORKFLOW_RUN_KWARGS_KEY):
            state[key] = fresh.get(key, {})
        return replace(checkpoint, state=state)

    async def load_persisted(self, checkpoint_id: str) -> tuple[WorkflowCheckpoint, str]:
        """Load a checkpoint with a process-stable integrity hash when supported."""
        load_with_hash = getattr(cast(Any, self.storage), "load_with_hash", None)
        if callable(load_with_hash):
            loader = cast(
                Callable[[str], Awaitable[tuple[WorkflowCheckpoint, str]]],
                load_with_hash,
            )
            checkpoint, checkpoint_hash = await loader(checkpoint_id)
            if not isinstance(checkpoint, WorkflowCheckpoint) or not isinstance(checkpoint_hash, str):
                raise TypeError("Checkpoint storage returned an invalid checkpoint integrity pair.")
            return checkpoint, checkpoint_hash
        checkpoint = await self.storage.load(checkpoint_id)
        return checkpoint, _checkpoint_hash(checkpoint)

    async def list_checkpoints(self, *, workflow_name: str) -> list[WorkflowCheckpoint]:
        return await self.storage.list_checkpoints(workflow_name=workflow_name)

    async def list_checkpoint_ids(self, *, workflow_name: str) -> list[str]:
        return await self.storage.list_checkpoint_ids(workflow_name=workflow_name)

    async def get_latest(self, *, workflow_name: str) -> WorkflowCheckpoint | None:
        return await self.storage.get_latest(workflow_name=workflow_name)

    async def delete(self, checkpoint_id: str) -> bool:
        return await self.storage.delete(checkpoint_id)


class HostedWorkflowRun:
    """A native turn with explicit validation, claim, pairing, commit, and abort boundaries.

    Protocol hosts own output encoding and lifecycle signals. Closing ``events``
    never commits a turn. A failed or cancelled claim is blocked rather than
    releasing potentially consumed approvals or replaying external side effects.
    """

    def __init__(
        self,
        workflow: Workflow,
        scope: FoundryRequestScope,
        *,
        stored: bool,
        recovery: bool,
        fresh_factory: bool,
        reclaim_superseded: bool,
    ) -> None:
        self.workflow = workflow
        self.scope = scope
        self.stored = stored
        self.recovery = recovery
        self.fresh_factory = fresh_factory
        self.reclaim_superseded = reclaim_superseded
        self.store = FoundryWorkflowBindingStore(scope)
        self.binding: WorkflowBinding
        self._head: WorkflowHead | None = None
        self._head_etag: str | None = None
        self._record: WorkflowRecord | None = None
        self._record_etag: str | None = None
        self._previous_snapshot: dict[str, Any] | None = None
        self._storage: _CheckpointWrites | None = None
        self._checkpoint: WorkflowCheckpoint | None = None
        self._reply_approvals: dict[str, str] = {}
        self._turn: WorkflowTurn[Any] | None = None
        self._client_kwargs = WorkflowInvocationKwargs()
        self._function_kwargs = WorkflowInvocationKwargs()
        self._claimed = False
        self._finalized = False
        self.already_completed = False

    @classmethod
    async def prepare(
        cls,
        workflow: Workflow,
        *,
        scope: FoundryRequestScope,
        response_id: str,
        config: AgentConfig,
        platform_context: FoundryAgentRequestContext,
        checkpoint_store_provider: ContextScopedStoreProvider[CheckpointStorage],
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        lineage_id: str | None = None,
        stored: bool = True,
        recovery: bool = False,
        replay_completed: bool = False,
        fresh_factory: bool = False,
        reclaim_superseded: bool = False,
    ) -> HostedWorkflowRun:
        """Read exact continuation state without claiming, consuming replies, or executing."""
        if not workflow.name or not workflow.graph_signature_hash:
            raise ValueError("Native workflows require a stable, non-empty workflow name and graph identity.")
        if previous_response_id is not None and conversation_id is not None:
            raise _InvalidContinuationError("A workflow turn cannot combine previous_response_id and conversation.")
        if not stored and (recovery or previous_response_id is not None or conversation_id is not None):
            raise _InvalidContinuationError(
                "store=false workflow requests cannot continue stored state; start a one-shot turn."
            )
        run = cls(
            workflow,
            scope,
            stored=stored,
            recovery=recovery,
            fresh_factory=fresh_factory,
            reclaim_superseded=reclaim_superseded,
        )
        run.binding = WorkflowBinding(
            response_id=response_id,
            checkpoint_id=None,
            lineage_id=lineage_id or response_id,
            workflow_name=workflow.name,
            graph_hash=workflow.graph_signature_hash,
            scope_key=scope.storage_key,
            conversation_id=conversation_id,
            previous_response_id=previous_response_id,
        )
        if not stored:
            return run

        own, own_etag = await run.store.get_response(response_id)
        if not recovery and replay_completed and own is not None and own.status == "completed":
            recovery = True
            run.recovery = True
        if recovery and own is not None:
            run._record, run._record_etag = own, own_etag
            run.binding = own.binding
            run._reply_approvals = own.approvals or {}
        elif own is not None:
            raise _WorkflowContinuationError(
                "This workflow response already exists; retrieve it instead of executing it again."
            )

        previous: WorkflowBinding | None = None
        if previous_response_id is not None and (not recovery or own is None):
            record, _ = await run.store.get_response(previous_response_id)
            if record is None or record.status != "completed":
                raise _InvalidContinuationError(_NO_PREVIOUS_CHECKPOINT)
            previous = record.binding
            if not recovery:
                run._reply_approvals = record.approvals or {}
            if previous.conversation_id is not None:
                raise _InvalidContinuationError(
                    "A named workflow conversation cannot be forked through previous_response_id."
                )
            run.binding = replace(run.binding, lineage_id=previous.lineage_id)

        head, etag = await run.store.get_head(run.binding.lineage_id, run.binding.conversation_id)
        run._head, run._head_etag = head, etag
        if recovery:
            if head is None:
                raise RuntimeError("The workflow recovery authority is unavailable; start a fresh lineage.")
            if own is None:
                if head.response_id != response_id or head.owner is None or head.blocked:
                    raise WorkflowConflictError(_CONFLICT)
                run.binding = replace(run.binding, lineage_id=head.lineage_id)
                blocked_record = WorkflowRecord(run.binding, head.owner, "blocked")
                await run.store.save_response(blocked_record, expected_etag=None)
                await run.store.save_head(replace(head, blocked=True), expected_etag=etag)
                raise WorkflowBlockedError(_BLOCKED)
            if own.status == "blocked":
                if head.response_id == response_id and head.owner == own.owner and not head.blocked:
                    await run.store.save_head(replace(head, blocked=True), expected_etag=etag)
                raise WorkflowBlockedError(_BLOCKED)
            if own.binding.checkpoint_id is None or own.snapshot is None:
                if head.response_id != response_id or head.owner != own.owner or head.blocked:
                    raise WorkflowConflictError(_CONFLICT)
                blocked_record = replace(own, status="blocked")
                await run.store.save_response(blocked_record, expected_etag=own_etag)
                await run.store.save_head(replace(head, blocked=True), expected_etag=etag)
                raise WorkflowBlockedError(_BLOCKED)
            if own.status == "completed":
                current = head.binding
                visited: set[str] = set()
                while current is not None and current != own.binding:
                    if current.response_id in visited or current.previous_response_id is None:
                        current = None
                        break
                    visited.add(current.response_id)
                    parent, _ = await run.store.get_response(current.previous_response_id)
                    current = parent.binding if parent is not None and parent.status == "completed" else None
                if current is not None:
                    run.already_completed = True
                elif head.response_id != response_id or head.blocked:
                    raise WorkflowConflictError(_CONFLICT)
                else:
                    run._finalized = True
            elif head.response_id != response_id or head.owner != own.owner or head.blocked:
                raise WorkflowConflictError(_CONFLICT)
            previous = run.binding
        elif head is not None:
            if head.blocked:
                raise WorkflowBlockedError(_BLOCKED)
            if head.response_id is not None:
                active_record, _ = await run.store.get_response(head.response_id)
                if active_record is None and head.owner is not None:
                    interrupted_binding = WorkflowBinding(
                        response_id=head.response_id,
                        checkpoint_id=None,
                        lineage_id=head.lineage_id,
                        workflow_name=workflow.name,
                        graph_hash=workflow.graph_signature_hash,
                        scope_key=scope.storage_key,
                        conversation_id=head.conversation_id,
                        previous_response_id=head.binding.response_id if head.binding is not None else None,
                    )
                    await run.store.save_response(
                        WorkflowRecord(interrupted_binding, head.owner, "blocked"),
                        expected_etag=None,
                    )
                    await run.store.save_head(replace(head, blocked=True), expected_etag=etag)
                    raise WorkflowBlockedError(_BLOCKED)
                raise WorkflowConflictError(
                    "This workflow has an in-flight turn. Wait for it or start a fresh lineage."
                )
            if previous is not None and head.binding != previous:
                raise _WorkflowContinuationError(
                    "This workflow continuation is stale or forked; use its current response."
                )
            previous = head.binding
            if previous is not None:
                record, _ = await run.store.get_response(previous.response_id)
                if record is None or record.status != "completed" or record.binding != previous:
                    raise ValueError("The workflow head has no exact completed response binding.")
                run._reply_approvals = record.approvals or {}
                run._previous_snapshot = record.snapshot
            run.binding = replace(
                run.binding,
                lineage_id=head.lineage_id,
                previous_response_id=previous.response_id if previous is not None else None,
            )
        elif previous is not None:
            raise _InvalidContinuationError("The workflow lineage authority is unavailable in this trusted scope.")

        context_id = _key("native", f"{scope.storage_key}:{run.binding.lineage_id}")
        storage = (
            checkpoint_store_provider.get_store_for_scope(
                scope=scope, context_id=context_id, platform_context=platform_context
            )
            if isinstance(checkpoint_store_provider, CheckpointStoreProvider)
            else checkpoint_store_provider.get_store(
                config=config, context_id=context_id, platform_context=platform_context
            )
        )
        run._storage = _CheckpointWrites(storage, run)
        if previous is not None:
            if previous.workflow_name != workflow.name or previous.graph_hash != workflow.graph_signature_hash:
                raise _WorkflowContinuationError(
                    "The stored workflow graph is incompatible. Rebuild its original graph or start a fresh lineage."
                )
            if previous.checkpoint_id is None:
                raise ValueError("The workflow response has no acknowledged checkpoint.")
            checkpoint, checkpoint_hash = await run._storage.load_persisted(previous.checkpoint_id)
            if (
                checkpoint.checkpoint_id != previous.checkpoint_id
                or checkpoint.workflow_name != workflow.name
                or checkpoint.graph_signature_hash != workflow.graph_signature_hash
                or checkpoint_hash != previous.checkpoint_hash
            ):
                raise ValueError("The exact workflow checkpoint does not match its response binding.")
            run._checkpoint = checkpoint
            validate_workflow_provider_state(workflow, checkpoint)
        return run

    @property
    def snapshot(self) -> dict[str, Any] | None:
        """The exact same-response recovery snapshot, independent of the current lineage head."""
        return self._record.snapshot if self._record is not None else None

    @property
    def previous_snapshot(self) -> Mapping[str, Any] | None:
        """The exact completed predecessor snapshot selected by scoped continuation validation."""
        return self._previous_snapshot

    @property
    def approvals(self) -> Mapping[str, str]:
        """Caller-facing approval aliases bound to the loaded response's exact checkpoint."""
        return self._reply_approvals

    @property
    def has_completed_output(self) -> bool:
        """Whether recovery can deliver already finalized output without rerunning executors."""
        return self._record is not None and self._record.status == "completed"

    @property
    def pending_requests(self) -> Mapping[str, WorkflowEvent[Any]]:
        """Pending request authority from the exact acknowledged checkpoint."""
        checkpoint = self.current_checkpoint
        return checkpoint.pending_request_info_events if checkpoint is not None else {}

    @property
    def current_checkpoint(self) -> WorkflowCheckpoint | None:
        """The last acknowledged checkpoint from this run, or its exact restoration checkpoint."""
        if self._storage is not None and self._storage.last_checkpoint is not None:
            return self._storage.last_checkpoint
        return self._checkpoint

    @property
    def checkpoint_id(self) -> str | None:
        """The exact acknowledged checkpoint ID, never a latest-checkpoint query."""
        checkpoint = self.current_checkpoint
        return checkpoint.checkpoint_id if checkpoint is not None else None

    def recovery_turn(self) -> WorkflowTurn[Any]:
        """Restore application kwargs without re-parsing already consumed approval input.

        The checkpoint, rather than a new start input or replayed reply, is the
        recovery action. Storage controls are replaced by ``prepare_workflow_kwargs`` for the
        current trusted request, and identity kwargs saved by earlier versions are dropped.
        """
        if not self.recovery or self._checkpoint is None:
            raise RuntimeError("A recovery turn requires an exact restored checkpoint.")
        resolved = self._checkpoint.state.get(RESOLVED_WORKFLOW_RUN_KWARGS_KEY, {})
        if not isinstance(resolved, Mapping):
            raise ValueError("Invalid persisted workflow invocation kwargs.")
        resolved = cast(Mapping[str, Any], resolved)

        def invocation_kwargs(name: str) -> WorkflowInvocationKwargs:
            values = resolved.get(name, {})
            if not isinstance(values, Mapping):
                raise ValueError("Invalid persisted workflow invocation kwargs.")
            values = cast(Mapping[str, Any], values)
            global_kwargs = dict(values.get("global_kwargs", {}))
            executor_kwargs = {key: dict(value) for key, value in values.get("executor_kwargs", {}).items()}
            if name == "client_kwargs":
                for kwargs in (global_kwargs, *executor_kwargs.values()):
                    kwargs.pop("additional_function_arguments", None)
                    if "options" in kwargs:
                        kwargs["options"] = dict(kwargs["options"])
                        kwargs["options"].pop("store", None)
            return WorkflowInvocationKwargs(global_kwargs, executor_kwargs)

        return WorkflowTurn(
            input=self._checkpoint,
            client_kwargs=invocation_kwargs("client_kwargs"),
            function_invocation_kwargs=invocation_kwargs("function_invocation_kwargs"),
        )

    def validate_turn(self, turn: WorkflowTurn[Any]) -> WorkflowTurn[Any]:
        """Validate all input/replies and existing workflow kwargs before claiming authority."""
        if not isinstance(turn, WorkflowTurn):
            raise TypeError("The workflow parser must return WorkflowTurn.")
        self._client_kwargs, self._function_kwargs = prepare_workflow_kwargs(
            self.workflow,
            turn,
            self.scope,
            stored=self.stored,
            fresh_factory=self.fresh_factory,
        )
        if self.recovery:
            self._turn = turn
            return turn
        pending = self.pending_requests
        if turn.responses is not None:
            if not self.stored or self._checkpoint is None:
                raise _InvalidContinuationError("Workflow replies require a pending stored checkpoint.")
            if set(turn.responses) != set(pending) or not pending:
                raise _InvalidContinuationError(
                    "Workflow replies must answer exactly the complete pending request batch."
                )
            replies: dict[str, Any] = {}
            reply_ids: set[tuple[str, str]] = set()
            for request_id, reply in turn.responses.items():
                event = pending[request_id]
                try:
                    reply = _coerce_request_info_response(reply, event.response_type, request_id)
                except (TypeError, ValueError) as exc:
                    raise _InvalidTurnError("A workflow reply does not match its pending request type.") from exc
                if isinstance(event.data, Content):
                    request = event.data
                    if isinstance(reply, Content):
                        identifier = reply.id if reply.type == "function_approval_response" else reply.call_id
                        if identifier is not None:
                            key = (reply.type, identifier)
                            if key in reply_ids:
                                raise _InvalidContinuationError("Duplicate workflow reply authority is not allowed.")
                            reply_ids.add(key)
                    if request.type == "function_approval_request" and (
                        not isinstance(reply, Content)
                        or reply.type != "function_approval_response"
                        or reply.id != request.id
                        or type(reply.approved) is not bool
                        or reply.function_call is None
                        or request.function_call is None
                        or reply.function_call.to_dict() != request.function_call.to_dict()
                    ):
                        raise _InvalidContinuationError(
                            "The approval decision does not match its exact pending function call."
                        )
                    if request.type == "function_call" and (
                        not isinstance(reply, Content)
                        or reply.type != "function_result"
                        or reply.call_id != request.call_id
                    ):
                        raise _InvalidContinuationError("The function result does not match its pending call.")
                    if request.type == "computer_tool_call":
                        if not isinstance(reply, Content):
                            raise _InvalidTurnError("A computer reply must be typed Content.")
                        try:
                            _validate_computer_tool_result(request, reply)
                        except (TypeError, ValueError) as exc:
                            # Core's text describes its own checks; the caller gets the host's text.
                            raise _InvalidTurnError(
                                "The computer reply does not match its pending computer call."
                            ) from exc
                replies[request_id] = reply
            turn = replace(turn, responses=replies)
        else:
            if pending:
                raise _InvalidContinuationError(
                    "This workflow is awaiting replies; do not replace them with new input."
                )
            if self._checkpoint is not None and any(self._checkpoint.messages.values()):
                raise _InvalidContinuationError(
                    "The workflow is still in flight; new input cannot replace its checkpoint."
                )
            if not any(is_instance_of(turn.input, input_type) for input_type in self.workflow.input_types):
                raise _InvalidTurnError("The workflow parser's input does not match the start executor's type.")
        self._turn = turn
        return turn

    async def claim(self) -> None:
        """Fence the exact validated turn before any executor or response handler runs."""
        if self._turn is None:
            raise RuntimeError("Validate the workflow turn before claiming it.")
        if self._claimed or self.already_completed:
            return
        if not self.stored:
            self._claimed = True
            return
        owner = secrets.token_hex(16)
        head = replace(
            self._head or WorkflowHead(self.binding.lineage_id, self.binding.conversation_id),
            response_id=self.binding.response_id,
            owner=owner,
        )
        self._head_etag = await self.store.save_head(head, expected_etag=self._head_etag)
        self._head = head
        self._claimed = True
        record = (
            replace(self._record, owner=owner)
            if self.recovery and self._record is not None
            else WorkflowRecord(self.binding, owner, "active")
        )
        self._record_etag = await self.store.save_response(record, expected_etag=self._record_etag)
        self._record = record
        await self._reclaim_completed_ancestors()

    async def assert_claim(self) -> None:
        if not self._claimed:
            raise RuntimeError("The workflow turn has not been claimed.")
        if not self.stored:
            return
        head, etag = await self.store.get_head(self.binding.lineage_id, self.binding.conversation_id)
        if head != self._head or etag != self._head_etag or head is None or head.blocked:
            raise WorkflowConflictError(_CONFLICT)

    async def events(
        self,
        turn: WorkflowTurn[Any],
        *,
        client_kwargs: WorkflowInvocationKwargs | Mapping[str, Any] | None = None,
        function_invocation_kwargs: WorkflowInvocationKwargs | Mapping[str, Any] | None = None,
    ) -> AsyncGenerator[WorkflowEvent[Any]]:
        """Execute core events, with explicit caller-owned commit and cancellation boundaries."""
        if self.already_completed or self.has_completed_output:
            return
        await self.assert_claim()
        if self._turn is None:
            raise RuntimeError("The workflow turn has not been validated.")
        turn = self._turn
        if self._checkpoint is not None and not self.recovery:
            await self.workflow._runner.restore_checkpoint(self._checkpoint)  # pyright: ignore[reportPrivateUsage]
        stream = self.workflow.run(
            None if self.recovery else turn.input,
            responses=None if self.recovery else turn.responses,
            checkpoint_id=self._checkpoint.checkpoint_id if self.recovery and self._checkpoint is not None else None,
            checkpoint_storage=self._storage,
            stream=True,
            client_kwargs=client_kwargs if client_kwargs is not None else self._client_kwargs,
            function_invocation_kwargs=(
                function_invocation_kwargs if function_invocation_kwargs is not None else self._function_kwargs
            ),
        )
        unfinished_executors: set[tuple[str | None, str | None]] = set()
        active_response_ids: dict[str | None, str | None] = {}
        nested_executors = {
            executor_id
            for executor_id, executor in self.workflow.executors.items()
            if isinstance(executor, WorkflowExecutor)
        }

        def continuation_key(executor_id: str | None, response_id: str | None) -> tuple[str | None, str | None]:
            if executor_id in nested_executors:
                return executor_id, response_id

            if response_id is None:
                if executor_id not in active_response_ids:
                    active_response_ids[executor_id] = None
                return executor_id, active_response_ids[executor_id]

            if executor_id in active_response_ids and active_response_ids[executor_id] is None:
                idless_key = (executor_id, None)
                unfinished_for_executor = [key for key in unfinished_executors if key[0] == executor_id]
                if idless_key in unfinished_executors and len(unfinished_for_executor) == 1:
                    unfinished_executors.remove(idless_key)
                    unfinished_executors.add((executor_id, response_id))

            active_response_ids[executor_id] = response_id
            return executor_id, response_id

        def clear_continuation(executor_id: str | None, response_id: str | None) -> None:
            key = continuation_key(executor_id, response_id)
            unfinished_executors.discard(key)
            if executor_id not in nested_executors and active_response_ids.get(executor_id) == key[1]:
                active_response_ids.pop(executor_id, None)

        try:
            async for event in stream:
                data = event.data
                if isinstance(data, (AgentResponseUpdate, ChatResponseUpdate)):
                    # Foreground providers also emit resumable progress; only the final state is authoritative.
                    operation_state = _get_operation_state(data)
                    key = continuation_key(event.executor_id, data.response_id)
                    if operation_state == "terminal" or (operation_state is None and data.continuation_token is None):
                        # Nested workflows flatten child IDs, so require a response ID to clear their state.
                        if event.executor_id not in nested_executors or data.response_id is not None:
                            clear_continuation(event.executor_id, data.response_id)
                    elif data.continuation_token is not None:
                        if operation_state is None:
                            raise RuntimeError(
                                "Native workflows cannot checkpoint unfinished provider background output."
                            )
                        unfinished_executors.add(key)
                elif isinstance(data, (AgentResponse, ChatResponse)):
                    if data.continuation_token is not None:
                        raise RuntimeError("Native workflows cannot checkpoint unfinished provider background output.")
                    if event.executor_id not in nested_executors or data.response_id is not None:
                        clear_continuation(event.executor_id, data.response_id)
                if (
                    event.type == "executor_completed"
                    and any(executor_id == event.executor_id for executor_id, _ in unfinished_executors)
                ) or (event.type == "superstep_completed" and unfinished_executors):
                    raise RuntimeError("Native workflows cannot checkpoint unfinished provider background output.")
                if event.type == "superstep_completed":
                    validate_workflow_provider_state(self.workflow)
                if event.type == "request_info" and not self.stored:
                    raise _InvalidTurnError("Approval and user-input continuation requires store=true.")
                if (
                    event.type == "intermediate"
                    and isinstance(data, (AgentResponseUpdate, ChatResponseUpdate))
                    and not data.contents
                    and _get_operation_state(data) == "terminal"
                ):
                    continue
                yield event
            if unfinished_executors:
                raise RuntimeError("Native workflows cannot checkpoint unfinished provider background output.")
            result = await stream.get_final_response()
            if result.get_final_state() not in (WorkflowRunState.IDLE, WorkflowRunState.IDLE_WITH_PENDING_REQUESTS):
                raise RuntimeError("The workflow did not finalize successfully.")
            validate_workflow_provider_state(self.workflow)
            self._finalized = True
        finally:
            await stream.close()

    async def stage(
        self,
        snapshot: Mapping[str, Any],
        *,
        approvals: Mapping[str, str] | None = None,
        checkpoint_id: str | None = None,
    ) -> None:
        """CAS-pair output with an acknowledged core checkpoint before publishing its events."""
        if not self.stored:
            return
        snapshot_value = _json_object(snapshot)
        checkpoint, checkpoint_hash = await self._get_checkpoint_with_hash(checkpoint_id or self.checkpoint_id)
        if checkpoint is None:
            raise RuntimeError("Output cannot be paired before a core checkpoint is acknowledged.")
        if approvals is not None and any(
            request_id not in checkpoint.pending_request_info_events for request_id in approvals.values()
        ):
            raise ValueError("Approval authority must belong to this exact pending checkpoint.")
        await self.assert_claim()
        if self._record is None:
            raise RuntimeError("The workflow response pair has not been claimed.")
        binding = replace(self.binding, checkpoint_id=checkpoint.checkpoint_id, checkpoint_hash=checkpoint_hash)
        pending_approvals = {
            wire_id: request_id
            for wire_id, request_id in (approvals if approvals is not None else self._record.approvals or {}).items()
            if request_id in checkpoint.pending_request_info_events
        }
        record = replace(
            self._record,
            binding=binding,
            snapshot=snapshot_value,
            approvals=pending_approvals,
        )
        self._record_etag = await self.store.save_response(record, expected_etag=self._record_etag)
        self.binding, self._record = binding, record
        await self.assert_claim()

    async def get_checkpoint(self, checkpoint_id: str | None) -> WorkflowCheckpoint | None:
        """Read a checkpoint acknowledged in this run, including a producer-stamped stream boundary."""
        checkpoint, _ = await self._get_checkpoint_with_hash(checkpoint_id)
        return checkpoint

    async def _get_checkpoint_with_hash(
        self, checkpoint_id: str | None
    ) -> tuple[WorkflowCheckpoint | None, str | None]:
        if checkpoint_id is None:
            return None, None
        if self._storage is None or (
            checkpoint_id not in self._storage.acknowledged_ids
            and (self._checkpoint is None or checkpoint_id != self._checkpoint.checkpoint_id)
        ):
            raise ValueError("Output pairing requires a checkpoint acknowledged by this exact workflow turn.")
        checkpoint, checkpoint_hash = await self._storage.load_persisted(checkpoint_id)
        if (
            checkpoint.checkpoint_id != checkpoint_id
            or checkpoint.workflow_name != self.workflow.name
            or checkpoint.graph_signature_hash != self.workflow.graph_signature_hash
        ):
            raise ValueError("The acknowledged workflow checkpoint identity changed.")
        validate_workflow_provider_state(self.workflow, checkpoint)
        return checkpoint, checkpoint_hash

    async def commit(self, snapshot: Mapping[str, Any] | None = None) -> None:
        """Commit only fully finalized, encoded output, before protocol success or done."""
        if self.already_completed:
            return
        if not self._finalized:
            raise RuntimeError("A workflow cannot commit before successful core finalization.")
        if not self.stored:
            return
        if snapshot is not None:
            await self.stage(snapshot)
        await self.assert_claim()
        if self._record is None or self._record.snapshot is None or self.binding.checkpoint_id != self.checkpoint_id:
            raise RuntimeError("The final workflow output has not been paired with its exact checkpoint.")
        record = replace(self._record, status="completed")
        self._record_etag = await self.store.save_response(record, expected_etag=self._record_etag)
        self._record = record
        head = WorkflowHead(self.binding.lineage_id, self.binding.conversation_id, self.binding)
        self._head_etag = await self.store.save_head(head, expected_etag=self._head_etag)
        self._head = head
        self._claimed = False

    async def _reclaim_completed_ancestors(self) -> None:
        """Best-effort reclaim of superseded state after this turn's claim is durably saved.

        Reclaim lags one turn: the record and the checkpoint of the turn that this turn continues from
        stay until the next claim. A request that read the head before this claim then still finds that
        turn and loses with a conflict, not with a storage error. Cleanup is oldest-first. If a deletion
        fails, newer records retain the chain needed for a later claim to retry cleanup.
        """
        if not self.reclaim_superseded or self._storage is None:
            return
        records: list[tuple[WorkflowRecord, str]] = []
        visited: set[str] = set()
        try:
            retained = {self.binding.checkpoint_id}
            if self._checkpoint is not None:
                retained.add(self._checkpoint.checkpoint_id)
            response_id = self.binding.previous_response_id
            if response_id is not None:
                continued, _ = await self.store.get_response(response_id)
                if continued is None:
                    response_id = None
                else:
                    retained.add(continued.binding.checkpoint_id)
                    response_id = continued.binding.previous_response_id
            checkpoint_ids = await self._storage.storage.list_checkpoint_ids(workflow_name=self.binding.workflow_name)
            for checkpoint_id in checkpoint_ids:
                if checkpoint_id not in retained:
                    await self._storage.storage.delete(checkpoint_id)
            while response_id is not None:
                if response_id in visited:
                    raise ValueError("Invalid cycle in superseded workflow response lineage.")
                visited.add(response_id)
                record, etag = await self.store.get_response(response_id)
                if record is None or etag is None:
                    break
                if (
                    record.status != "completed"
                    or record.binding.scope_key != self.scope.storage_key
                    or record.binding.lineage_id != self.binding.lineage_id
                    or record.binding.conversation_id != self.binding.conversation_id
                ):
                    break
                records.append((record, etag))
                response_id = record.binding.previous_response_id
            for record, etag in reversed(records):
                await self.store.delete_response(record.binding.response_id, expected_etag=etag)
        except Exception:
            logger.exception("Failed to reclaim superseded native workflow state; a later claim can retry cleanup")

    async def abort(self) -> None:
        """Block interrupted/failed authority instead of permitting unsafe reply or effect replay."""
        if not self.stored or not self._claimed or self.already_completed:
            return
        await self.assert_claim()
        if self._record is not None:
            record = replace(self._record, status="blocked")
            self._record_etag = await self.store.save_response(record, expected_etag=self._record_etag)
            self._record = record
        if self._head is not None:
            head = replace(self._head, blocked=True)
            self._head_etag = await self.store.save_head(head, expected_etag=self._head_etag)
            self._head = head
        self._claimed = False


# endregion Native workflow state
