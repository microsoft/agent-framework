# Copyright (c) Microsoft. All rights reserved.

"""Unified context management types for the agent framework.

This module provides the core types for the context provider pipeline:
- SessionContext: Per-invocation state passed through providers
- ContextProvider: Base class for context providers
- HistoryProvider: Base class for history storage providers
- AgentSession: Lightweight session state container
- SessionStore: In-memory session snapshot storage
- FileSessionStore: msgspec JSON file-backed session snapshot storage
- InMemoryHistoryProvider: Built-in in-memory history provider
- FileHistoryProvider: Built-in JSON Lines file history provider
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import os
import tempfile
import threading
import time
import uuid
import warnings
import weakref
from abc import abstractmethod
from collections import defaultdict, deque
from collections.abc import AsyncIterable, Awaitable, Callable, Generator, Iterable, Mapping, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypeAlias, TypeVar, cast

import msgspec
from typing_extensions import TypedDict

from ._feature_stage import ExperimentalFeature, experimental
from ._filesystem import (
    _is_literal_storage_key_segment_safe,  # pyright: ignore[reportPrivateUsage]
    _storage_key_segment,  # pyright: ignore[reportPrivateUsage]
)
from ._middleware import ChatContext, ChatMiddleware
from ._telemetry import FeatureIndex, mark_feature_used
from ._types import (
    AgentResponse,
    AgentRunInputs,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    ResponseStream,
    _append_instructions,  # pyright: ignore[reportPrivateUsage]
    _build_agent_response_from_chat_response,  # pyright: ignore[reportPrivateUsage]
    normalize_messages,
)
from .exceptions import ChatClientInvalidRequestException, ChatClientInvalidResponseException

if TYPE_CHECKING:
    from ._agents import SupportsAgentRun
    from ._middleware import MiddlewareTypes


logger = logging.getLogger("agent_framework")

MESSAGE_INJECTION_PENDING_MESSAGES_STATE_KEY: str = "message_injection.pending_messages"
_MESSAGE_INJECTION_LOCK = threading.Lock()
_WORKFLOW_DEFER_COMPUTER_FUNCTION_RESULTS_KEY = "workflow.defer_computer_function_results"
_SERVICE_CONTINUATION_CONTEXT_KEY = "_agent_framework_service_continuation"
_INITIAL_SERVICE_CONTINUATION_CONTEXT_KEY = "_agent_framework_initial_service_continuation"
_LOADED_HISTORY_MESSAGES_CONTEXT_KEY = "_agent_framework_loaded_history_messages"
_SERVICE_HISTORY_VERIFIED_SOURCES_CONTEXT_KEY = "_agent_framework_service_history_verified_sources"
_SERVICE_HISTORY_COVERAGE_STATE_KEY = "_agent_framework_service_history_coverage"
_APPROVAL_CONTROL_TYPES = frozenset({"function_approval_request", "function_approval_response"})

JsonDumps: TypeAlias = Callable[[Any], str | bytes]
JsonLoads: TypeAlias = Callable[[str | bytes], Any]
ServiceSessionId: TypeAlias = Mapping[str, Any]
MessageIdentity: TypeAlias = tuple[str, ...]
_ServiceContinuation: TypeAlias = tuple[bool, str | None]
StateT = TypeVar("StateT")
StateEncoder: TypeAlias = Callable[[Any], Mapping[str, Any]]
StateDecoder: TypeAlias = Callable[[Mapping[str, Any]], Any]
_STATE_SCALAR_TYPES = (str, int, float, bool, type(None))


_DEFAULT_JSON_ENCODER = msgspec.json.Encoder()
_DEFAULT_JSON_DECODER = msgspec.json.Decoder()
_DEFAULT_MSGPACK_ENCODER = msgspec.msgpack.Encoder()
_DEFAULT_MSGPACK_DECODER = msgspec.msgpack.Decoder()
_JSON_FILE_EXTENSION = ".json"
_JSON_LINES_FILE_EXTENSION = ".jsonl"
_MSGPACK_FILE_EXTENSION = ".msgpack"
_SESSION_SNAPSHOT_VERSION = "1.0"


def _default_json_dumps(value: Any) -> bytes:
    if _contains_non_finite_float(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _DEFAULT_JSON_ENCODER.encode(value)


def _default_json_loads(value: str | bytes) -> Any:
    try:
        return _DEFAULT_JSON_DECODER.decode(value)
    except msgspec.DecodeError:
        return json.loads(value)


def _contains_non_finite_float(value: Any) -> bool:
    """Return whether legacy JSON encoding is needed for NaN or infinity.

    msgspec normalizes non-finite floats to ``null``, while the previous
    FileHistoryProvider JSON encoder emitted Python's ``NaN`` and ``Infinity``
    tokens. Detecting them keeps existing history files byte-compatible.
    """
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, Mapping):
        return any(_contains_non_finite_float(item) for item in cast(Mapping[Any, Any], value).values())
    if isinstance(value, (list, tuple)):
        return any(_contains_non_finite_float(item) for item in cast(Sequence[Any], value))
    return False


def _is_literal_session_file_stem_safe(session_id: str) -> bool:
    """Return whether an opaque session ID is a portable filename stem.

    FileSessionStore and FileHistoryProvider accept opaque IDs, including IDs
    with separators and platform-reserved names such as ``CON``. Unsafe values
    are encoded by :func:`_session_file_stem` rather than rejected.
    """
    return _is_literal_storage_key_segment_safe(session_id)


def _session_file_stem(session_id: str, *, encoded_prefix: str) -> str:
    """Return a safe filename stem for an opaque session ID.

    Delegates to the shared :func:`~agent_framework._filesystem._storage_key_segment`
    derivation so every component that maps an identifier onto storage produces
    the same injective result.
    """
    return _storage_key_segment(session_id, encoded_prefix=encoded_prefix)


def _deduplicate_origin_session_ids(origin_session_ids: Iterable[str]) -> list[str]:
    """Return origin session IDs in first-seen order without duplicates."""
    unique_origin_session_ids: list[str] = []
    seen_origin_session_ids: set[str] = set()
    for origin_session_id in origin_session_ids:
        if origin_session_id not in seen_origin_session_ids:
            seen_origin_session_ids.add(origin_session_id)
            unique_origin_session_ids.append(origin_session_id)
    return unique_origin_session_ids


def get_message_identity(message: Message) -> MessageIdentity:
    """Return a stable identity for a message for deduplication.

    Uses the message's ID if available, otherwise falls back to a hash of
    its role and serialized contents to prevent duplicate persistence.
    """
    msg_id = getattr(message, "message_id", None)
    if msg_id is None:
        msg_id = getattr(message, "id", None)
    if msg_id is not None:
        return ("id", str(msg_id))

    try:
        contents_data = [c.to_dict() for c in message.contents] if message.contents else []
        serialized = json.dumps(contents_data, sort_keys=True, ensure_ascii=False)
        return ("content", str(message.role), serialized)
    except Exception:
        return ("content", str(message.role), str(message.contents))


def _get_message_hash(message: Message) -> MessageIdentity:
    """Stable hash for sequence matching."""
    return get_message_identity(message)


def filter_new_messages(existing: Sequence[Message], incoming: Sequence[Message]) -> list[Message]:
    """Return messages after the ordered overlap with persisted history.

    Handles both 'append-only' and 'full transcript replay' scenarios.
    Prevents superlinear growth and preserves legitimate duplicate turns.
    """
    existing_count = len(existing)
    max_overlap = min(existing_count, len(incoming))
    if not max_overlap:
        return list(incoming)

    # An incoming batch of m messages can overlap at most the last m stored messages.
    # Bound the scan before computing identities: each message without an ID requires serialization.
    existing_hashes = [_get_message_hash(existing[i]) for i in range(existing_count - max_overlap, existing_count)]
    incoming_hashes = [_get_message_hash(m) for m in incoming]

    # Use the original history length here. A full replay must fit, but it can follow a prefix of new context.
    for i in range(len(incoming_hashes) - existing_count + 1):
        if incoming_hashes[i : i + existing_count] == existing_hashes:
            if i == 0 and existing_count == 1 and existing[-1].role == "user" and existing_hashes[-1][0] != "id":
                break  # A repeated input without an ID is more important to retain than a possible replay.
            return list(incoming[i + existing_count :])

    for overlap in range(max_overlap, 0, -1):
        if existing_hashes[-overlap:] != incoming_hashes[:overlap]:
            continue
        if overlap == 1 and existing[-1].role == "user" and existing_hashes[-1][0] != "id":
            continue
        return list(incoming[overlap:])

    return list(incoming)


@dataclass(frozen=True, slots=True)
class _StateTypeRegistration:
    cls: type[Any]
    type_id: str
    encoder: StateEncoder
    decoder: StateDecoder


_STATE_TYPE_REGISTRY: dict[str, _StateTypeRegistration] = {}
_STATE_CLASS_REGISTRY: dict[type[Any], _StateTypeRegistration] = {}


def _resolve_state_type_id(cls: type[Any], type_id: str | None) -> str:
    """Resolve the stable, process-wide ID for a registered state type."""
    if type_id is not None:
        resolved = type_id
    elif callable(identifier := getattr(cls, "_get_type_identifier", None)):
        resolved = identifier()
    elif isinstance(identifier := getattr(cls, "TYPE", None), str):
        resolved = identifier
    else:
        resolved = cls.__name__.lower()
    if not isinstance(resolved, str) or not resolved:
        raise ValueError("State type identifier must be a non-empty string.")
    return resolved


def _default_state_encoder(cls: type[Any]) -> StateEncoder:
    """Create the default encoder for one explicitly registered state type."""
    if callable(getattr(cls, "to_dict", None)):

        def encode_to_dict(value: Any) -> Mapping[str, Any]:
            payload = value.to_dict()
            if not isinstance(payload, Mapping):
                raise TypeError(f"{cls.__name__}.to_dict() must return a mapping.")
            return cast(Mapping[str, Any], payload)

        return encode_to_dict

    from pydantic import BaseModel

    if issubclass(cls, BaseModel):

        def encode_pydantic(value: Any) -> Mapping[str, Any]:
            return cast(Mapping[str, Any], value.model_dump())

        return encode_pydantic

    raise ValueError(
        f"State type {cls.__name__!r} must define to_dict()/from_dict(), be a Pydantic model, "
        "or provide encoder and decoder callbacks."
    )


def _default_state_decoder(cls: type[Any]) -> StateDecoder:
    """Create the default decoder for one explicitly registered state type."""
    if callable(getattr(cls, "from_dict", None)):

        def decode_from_dict(payload: Mapping[str, Any]) -> Any:
            return cls.from_dict(dict(payload))

        return decode_from_dict

    from pydantic import BaseModel

    if issubclass(cls, BaseModel):

        def decode_pydantic(payload: Mapping[str, Any]) -> Any:
            return cls.model_validate({key: value for key, value in payload.items() if key != "type"})

        return decode_pydantic

    raise ValueError(
        f"State type {cls.__name__!r} must define to_dict()/from_dict(), be a Pydantic model, "
        "or provide encoder and decoder callbacks."
    )


def register_state_type(
    cls: type[StateT],
    *,
    type_id: str | None = None,
    encoder: Callable[[StateT], Mapping[str, Any]] | None = None,
    decoder: Callable[[Mapping[str, Any]], StateT] | None = None,
) -> None:
    """Register a type for automatic deserialization in session state.

    Registration is explicit so persisted sessions can be restored after a
    process restart. Type identifiers share one process-wide registry and must
    therefore be globally unique; provider packages should pass a stable,
    package-qualified ``type_id``. For compatibility with existing framework
    types, the identifier otherwise falls back to ``_get_type_identifier()``,
    then ``TYPE``, and finally the lowercased class name. Conflicting
    registrations fail immediately rather than silently selecting one type.
    Classes implementing ``to_dict`` / ``from_dict`` and Pydantic models receive
    default codecs; other classes must provide both callbacks.

    Call this at module level immediately after defining the custom state class.
    Importing that module then registers the type before any persisted session
    is loaded, without requiring the related context provider to be instantiated
    first.

    Args:
        cls: The type to register.

    Keyword Args:
        type_id: Stable identifier stored in the serialized ``type`` field.
        encoder: Optional callback that converts an instance to a mapping.
        decoder: Optional callback that reconstructs an instance from a mapping.

    Raises:
        ValueError: If the registration is incomplete or conflicts with an existing type.
    """
    resolved_type_id = _resolve_state_type_id(cls, type_id)
    existing_for_class = _STATE_CLASS_REGISTRY.get(cls)
    if existing_for_class is not None:
        if existing_for_class.type_id != resolved_type_id:
            raise ValueError(
                f"State type {cls.__name__!r} is already registered as {existing_for_class.type_id!r}, "
                f"not {resolved_type_id!r}."
            )
        if encoder is not None and existing_for_class.encoder is not encoder:
            raise ValueError(f"State type {cls.__name__!r} is already registered with a different encoder.")
        if decoder is not None and existing_for_class.decoder is not decoder:
            raise ValueError(f"State type {cls.__name__!r} is already registered with a different decoder.")
        return

    existing_for_id = _STATE_TYPE_REGISTRY.get(resolved_type_id)
    if existing_for_id is not None:
        raise ValueError(
            f"State type identifier {resolved_type_id!r} is already registered for {existing_for_id.cls.__name__!r}."
        )

    if (encoder is None) != (decoder is None):
        raise ValueError("State type encoder and decoder must be provided together.")
    resolved_encoder = cast(StateEncoder, encoder) if encoder is not None else _default_state_encoder(cls)
    resolved_decoder = cast(StateDecoder, decoder) if decoder is not None else _default_state_decoder(cls)
    registration = _StateTypeRegistration(
        cls=cls,
        type_id=resolved_type_id,
        encoder=resolved_encoder,
        decoder=resolved_decoder,
    )
    _STATE_TYPE_REGISTRY[resolved_type_id] = registration
    _STATE_CLASS_REGISTRY[cls] = registration


def _warn_implicit_pydantic_registration(value_type: type[Any]) -> None:
    """Warn that an unregistered Pydantic state type uses legacy registration."""
    warnings.warn(
        f"Implicit registration of Pydantic AgentSession state type {value_type.__name__!r} is deprecated and will "
        "be removed in a future version. Call register_state_type() at module import time. Cold-start deserialization "
        "is not guaranteed without explicit registration.",
        DeprecationWarning,
        stacklevel=4,
    )


def _serialize_value(value: Any, *, path: str) -> Any:
    """Serialize one session-state value through the shared compatibility path."""
    value_type = cast(type[Any], type(value))
    registration = _STATE_CLASS_REGISTRY.get(value_type)
    if registration is not None:
        payload = registration.encoder(value)
        payload_type = payload.get("type")
        if payload_type is not None and payload_type != registration.type_id:
            raise ValueError(
                f"State encoder for {registration.cls.__name__!r} returned type {payload_type!r}; "
                f"expected {registration.type_id!r}."
            )
        serialized = {
            str(key): _serialize_value(item, path=f"{path}.{key}") for key, item in payload.items() if key != "type"
        }
        serialized["type"] = registration.type_id
        return serialized
    if callable(getattr(value, "to_dict", None)):
        payload = value.to_dict()
        if not isinstance(payload, Mapping):
            raise TypeError(f"{value_type.__name__}.to_dict() must return a mapping.")
        return {
            str(key): _serialize_value(item, path=f"{path}.{key}")
            for key, item in cast(Mapping[Any, Any], payload).items()
        }
    if value_type in _STATE_SCALAR_TYPES:
        return value
    if isinstance(value, list):
        return [_serialize_value(item, path=f"{path}[{index}]") for index, item in enumerate(cast(list[Any], value))]
    if isinstance(value, tuple):
        return [
            _serialize_value(item, path=f"{path}[{index}]") for index, item in enumerate(cast(tuple[Any, ...], value))
        ]
    if isinstance(value, Mapping):
        return {
            str(key): _serialize_value(item, path=f"{path}.{key}")
            for key, item in cast(Mapping[Any, Any], value).items()
        }

    from pydantic import BaseModel

    if isinstance(value, BaseModel):
        # Temporary compatibility fallback for unregistered Pydantic models;
        # remove this branch together with implicit auto-registration.
        _warn_implicit_pydantic_registration(value_type)
        type_id = _resolve_state_type_id(value_type, None)
        register_state_type(value_type, type_id=type_id)
        return _serialize_value(value, path=path)
    warnings.warn(
        f"AgentSession state value at {path} has unsupported type {value_type.__name__!r}; "
        "AgentSession.to_dict() is leaving it unchanged for compatibility, but durable session stores will reject it. "
        "Call register_state_type() with a restorable codec.",
        RuntimeWarning,
        stacklevel=4,
    )
    return value


def _deserialize_value(value: Any, *, path: str) -> Any:
    """Deserialize a single value, restoring registered types."""
    if isinstance(value, list):
        return [_deserialize_value(item, path=f"{path}[{index}]") for index, item in enumerate(cast(list[Any], value))]
    if isinstance(value, Mapping):
        raw_mapping = {str(key): item for key, item in cast(Mapping[Any, Any], value).items()}
        if "type" in raw_mapping:
            registration = _STATE_TYPE_REGISTRY.get(str(raw_mapping["type"]))
            if registration is not None:
                try:
                    return registration.decoder(raw_mapping)
                except Exception as exc:
                    # Registered decoders are application extension points. Any
                    # ordinary failure means this payload cannot be restored by
                    # the active registration and should enter store recovery.
                    raise ValueError(
                        f"Failed to deserialize registered state type {registration.type_id!r} at {path}."
                    ) from exc
        return {key: _deserialize_value(item, path=f"{path}.{key}") for key, item in raw_mapping.items()}
    return value


def _serialize_state(state: dict[str, Any]) -> dict[str, Any]:
    """Deep-serialize a state dict using the established AgentSession contract."""
    return {key: _serialize_value(value, path=f"state.{key}") for key, value in state.items()}


def _validate_durable_state_value(value: Any, *, path: str) -> None:
    """Validate that serialized state can round-trip through the durable codecs."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Session state value at {path} must be a finite float.")
    if type(value) in _STATE_SCALAR_TYPES:
        return
    if isinstance(value, list):
        for index, item in enumerate(cast(list[Any], value)):
            _validate_durable_state_value(item, path=f"{path}[{index}]")
        return
    if isinstance(value, Mapping):
        for key, item in cast(Mapping[Any, Any], value).items():
            _validate_durable_state_value(item, path=f"{path}.{key}")
        return
    raise TypeError(
        f"Session state value at {path} has unsupported serialized type {type(value).__name__!r}; "
        "call register_state_type() with a codec that returns JSON-compatible values."
    )


def _deserialize_state(state: dict[str, Any]) -> dict[str, Any]:
    """Deep-deserialize a state dict, restoring SerializationProtocol objects."""
    return {key: _deserialize_value(value, path=f"state.{key}") for key, value in state.items()}


class _SessionStatePayload:
    """Wrapper that routes the complete dynamic state mapping through msgspec hooks."""

    __slots__ = ("value",)

    def __init__(self, value: dict[str, Any]) -> None:
        self.value = value

    def serialize(self) -> dict[str, Any]:
        """Serialize and validate the wrapped state for durable storage."""
        serialized = _serialize_state(self.value)
        _validate_durable_state_value(serialized, path="state")
        return serialized


class _SessionSnapshot(msgspec.Struct):
    """Typed on-disk representation of one AgentSession."""

    type: Literal["session"]
    session_id: str
    service_session_id: str | dict[str, Any] | None
    state: object
    version: str = _SESSION_SNAPSHOT_VERSION


def _session_snapshot_enc_hook(value: Any) -> Any:
    """Encode the complete dynamic state payload for msgspec."""
    if isinstance(value, _SessionStatePayload):
        return value.serialize()
    raise NotImplementedError(f"Objects of type {type(value).__name__!r} are not supported.")


_SESSION_SNAPSHOT_ENCODER = msgspec.json.Encoder(enc_hook=_session_snapshot_enc_hook)
_SESSION_SNAPSHOT_DECODER = msgspec.json.Decoder(_SessionSnapshot)
_SESSION_SNAPSHOT_MSGPACK_ENCODER = msgspec.msgpack.Encoder(enc_hook=_session_snapshot_enc_hook)
_SESSION_SNAPSHOT_MSGPACK_DECODER = msgspec.msgpack.Decoder(_SessionSnapshot)


# Register known types
register_state_type(Message)


class SessionContext:
    """Per-invocation state passed through the context provider pipeline.

    Created fresh for each agent.run() call. Providers read from and write to
    the mutable fields to add context before invocation and process responses after.

    Attributes:
        session_id: The ID of the current session.
        service_session_id: Service-managed session identifier
            (if present, the service stores history).
        input_messages: The new messages being sent to the agent (set by caller).
        context_messages: Dict mapping source_id -> messages added by that provider.
            Maintains insertion order (provider execution order).
        instructions: Additional instructions added by providers.
        tools: Additional tools added by providers.
        middleware: Dict mapping source_id -> chat/function middleware added by that provider.
            Maintains insertion order (provider execution order).
        response: After invocation, contains the full AgentResponse, should not be changed.
        options: Options passed to agent.run() - read-only, for reflection only.
        metadata: Shared metadata dictionary for cross-provider communication.
    """

    def __init__(
        self,
        *,
        session_id: str | None = None,
        service_session_id: str | ServiceSessionId | None = None,
        input_messages: list[Message],
        context_messages: dict[str, list[Message]] | None = None,
        instructions: list[str] | None = None,
        tools: list[Any] | None = None,
        middleware: dict[str, list[MiddlewareTypes]] | None = None,
        options: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ):
        """Initialize the session context.

        Args:
            session_id: The ID of the current session.
            service_session_id: Service-managed session identifier.
            input_messages: The new messages being sent to the agent.
            context_messages: Pre-populated context messages by source.
            instructions: Pre-populated instructions.
            tools: Pre-populated tools.
            middleware: Pre-populated chat/function middleware by source.
            options: Options from agent.run() - read-only for providers.
            metadata: Shared metadata for cross-provider communication.
        """
        self.session_id = session_id
        self.service_session_id = service_session_id
        self.input_messages = input_messages
        self.context_messages: dict[str, list[Message]] = context_messages or {}
        self.instructions: list[str] = instructions or []
        self.tools: list[Any] = tools or []
        self.middleware: dict[str, list[MiddlewareTypes]] = {}
        if middleware:
            for source_id, provider_middleware in middleware.items():
                self.extend_middleware(source_id, provider_middleware)
        self._response: AgentResponse | None = None
        self.options: dict[str, Any] = options or {}
        self.metadata: dict[str, Any] = metadata or {}
        self._compaction_inputs: dict[int, tuple[Message, tuple[tuple[str, Message], ...] | None]] = {}
        self._compacted_message_order: tuple[tuple[str, Message], ...] = ()
        self._history_roots: dict[str, list[tuple[Message, Message]]] = {}
        self._history_replacements: dict[str, Callable[[Sequence[Message], Sequence[Message]], Sequence[Message]]] = {}

    @property
    def response(self) -> AgentResponse | None:
        """The agent's response. Set by the framework after invocation, read-only for providers."""
        return self._response

    def extend_messages(
        self,
        source: str | object,
        messages: Sequence[Message],
        *,
        origin_session_ids: Sequence[str] | None = None,
    ) -> None:
        """Add context messages from a specific source.

        Messages are copied before attribution is added, so the caller's
        original message objects are never mutated. The copies are stored
        keyed by source_id, maintaining insertion order based on provider
        execution order. Each message gets an ``attribution`` marker in
        ``additional_properties`` for downstream filtering.

        Args:
            source: Either a plain ``source_id`` string, or an object with a
                ``source_id`` attribute (e.g. a context provider). When an
                object is passed, its class name is recorded as
                ``source_type`` in the attribution.
            messages: The messages to add.

        Keyword Args:
            origin_session_ids: Optional session IDs that originally produced
                these messages, when different from the current session. Set
                by providers that inject content stored under other sessions
                (cross-session memory). The IDs describe the contributing
                sessions for every message supplied in this call; they are not
                positionally paired with messages, and a composed message can
                have multiple origins. The values are exposed under
                ``additional_properties["_attribution"]["origin_session_ids"]``
                so downstream context observers can detect cross-session
                content for governance, audit, or behavioral-analysis
                purposes. Omit (default) when content originates in the
                current session; absence of the field means that no origin
                information was supplied.
        """
        if isinstance(source, str):
            source_id = source
            attribution: dict[str, Any] = {"source_id": source_id}
        else:
            source_id = source.source_id  # type: ignore[attr-defined]
            attribution = {"source_id": source_id, "source_type": type(source).__name__}
        if origin_session_ids:
            attribution["origin_session_ids"] = _deduplicate_origin_session_ids(origin_session_ids)

        copied: list[Message] = []
        for message in messages:
            msg_copy = copy.copy(message)
            msg_copy.additional_properties = dict(message.additional_properties)
            # Give each copy its own marker and list of supplied origins so edits cannot affect sibling messages.
            # Only messages with prior attribution need a merge to preserve the original source.
            message_attribution = attribution.copy()
            if "origin_session_ids" in message_attribution:
                message_attribution["origin_session_ids"] = list(message_attribution["origin_session_ids"])
            if "_attribution" not in msg_copy.additional_properties:
                msg_copy.additional_properties["_attribution"] = message_attribution
            elif isinstance(existing_attribution := msg_copy.additional_properties["_attribution"], Mapping):
                merged_attribution = dict(cast(Mapping[str, Any], existing_attribution))
                for key, value in message_attribution.items():
                    if key == "origin_session_ids":
                        existing_origins = merged_attribution.get(key)
                        if isinstance(existing_origins, Sequence) and not isinstance(existing_origins, str):
                            existing_origin_values = cast(Sequence[Any], existing_origins)
                            value = _deduplicate_origin_session_ids(
                                [origin for origin in existing_origin_values if isinstance(origin, str)]
                                + cast(list[str], value)
                            )
                        merged_attribution[key] = value
                    else:
                        merged_attribution.setdefault(key, value)
                msg_copy.additional_properties["_attribution"] = merged_attribution
            copied.append(msg_copy)
        if source_id not in self.context_messages:
            self.context_messages[source_id] = []
        self.context_messages[source_id].extend(copied)

    def extend_instructions(self, source_id: str, instructions: str | Sequence[str]) -> None:
        """Add instructions to be prepended to the conversation.

        Args:
            source_id: The provider source_id adding these instructions.
            instructions: A single instruction string or sequence of strings.
        """
        if isinstance(instructions, str):
            instructions = [instructions]
        self.instructions.extend(instructions)

    def extend_tools(self, source_id: str, tools: Sequence[Any]) -> None:
        """Add tools to be available for this invocation.

        Tools are added with source attribution in their metadata.

        Args:
            source_id: The provider source_id adding these tools.
            tools: The tools to add.
        """
        for tool in tools:
            if hasattr(tool, "additional_properties"):
                additional_properties_obj = tool.additional_properties
                if isinstance(additional_properties_obj, dict):
                    additional_properties = cast(dict[str, Any], additional_properties_obj)
                    additional_properties["context_source"] = source_id
        self.tools.extend(tools)

    def extend_middleware(
        self,
        source_id: str,
        middleware: MiddlewareTypes | Sequence[MiddlewareTypes],
    ) -> None:
        """Add middleware to be applied for this invocation.

        Args:
            source_id: The provider source_id adding this middleware.
            middleware: A single chat/function middleware object/callable or sequence of middleware.
        """
        from ._middleware import _as_middleware_list, categorize_middleware  # pyright: ignore[reportPrivateUsage]
        from .exceptions import MiddlewareException

        middleware_items = _as_middleware_list(middleware)
        middleware_list = categorize_middleware(middleware_items)
        if middleware_list["agent"]:
            raise MiddlewareException("Context providers may only add chat or function middleware.")
        if source_id not in self.middleware:
            self.middleware[source_id] = []
        self.middleware[source_id].extend(middleware_items)

    def get_middleware(self) -> list[MiddlewareTypes]:
        """Get provider-added chat/function middleware in provider execution order."""
        result: list[MiddlewareTypes] = []
        for middleware_items in self.middleware.values():
            result.extend(middleware_items)
        return result

    def get_messages(
        self,
        *,
        sources: set[str] | None = None,
        exclude_sources: set[str] | None = None,
        include_input: bool = False,
        include_response: bool = False,
    ) -> list[Message]:
        """Get context messages, optionally filtered and including input/response.

        Returns messages in provider execution order unless compaction defines
        an interleaved order. Later additions follow the compacted messages.
        Input and response are appended if requested.

        Args:
            sources: If provided, only include context messages from these sources.
            exclude_sources: If provided, exclude context messages from these sources.
            include_input: If True, append input_messages after context.
            include_response: If True, append response.messages at the end.

        Returns:
            Flattened list of messages in conversation order.
        """
        selected = {
            source_id: messages
            for source_id, messages in self.context_messages.items()
            if (sources is None or source_id in sources)
            and (exclude_sources is None or source_id not in exclude_sources)
        }
        if self._compacted_message_order:
            positions: dict[tuple[str, int], deque[int]] = defaultdict(deque)
            for index, (source_id, message) in enumerate(self._compacted_message_order):
                positions[source_id, id(message)].append(index)
            tail = len(self._compacted_message_order)
            ranked: list[tuple[int, Message]] = []
            for source_id, messages in selected.items():
                for message in messages:
                    ranks = positions.get((source_id, id(message)))
                    ranked.append((ranks.popleft() if ranks else tail, message))
            ranked.sort(key=lambda entry: entry[0])
            result = [message for _, message in ranked]
        else:
            result = [message for messages in selected.values() for message in messages]
        if include_input and self.input_messages:
            result.extend(self.input_messages)
        if include_response and self.response and self.response.messages:
            result.extend(self.response.messages)
        return result


class ContextProvider:
    """Base class for context providers.

    Context providers participate in the context engineering pipeline,
    adding context before model invocation and processing responses after.

    Provider-scoped ``state`` is stored inside :attr:`AgentSession.state` and
    may be persisted by a session store. Standard JSON-native Python values
    (``None``, booleans, integers, finite floats, strings, lists, tuples, and
    mappings) require no registration. If a provider stores an instance of a
    custom class or Pydantic model, the provider module must call
    :func:`register_state_type` for that class at module level, immediately
    after its definition. Importing the provider then registers the type before
    a persisted session is loaded, without requiring the application to know
    which internal state types the provider uses. Framework-owned state types
    such as :class:`Message` are registered by Agent Framework.

    Attributes:
        source_id: Unique identifier for this provider instance (required).
            Used for message/tool attribution so other providers can filter.
        after_run_once_per_turn: When True, ``after_run`` is scoped to the user
            turn instead of the individual agent run: inside an
            ``AgentLoopMiddleware`` loop it is deferred until the loop ends.
            Providers that mutate persisted history (e.g. compaction) opt in,
            since firing mid-task would rewrite history the task still needs.
    """

    after_run_once_per_turn: bool = False

    def __init__(self, source_id: str):
        """Initialize the provider.

        Args:
            source_id: Unique identifier for this provider instance.
        """
        self.source_id = source_id

    async def before_run(
        self,
        *,
        agent: SupportsAgentRun,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        """Called before model invocation.

        Override to add context (messages, instructions, tools) to the
        SessionContext before the model is invoked.

        Args:
            agent: The agent running this invocation.
            session: The current session.
            context: The invocation context - add messages/instructions/tools/chat/function middleware here.
            state: The provider-scoped mutable state dict for this provider.
                Full cross-provider state remains available at ``session.state``.
        """

    async def after_run(
        self,
        *,
        agent: SupportsAgentRun,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        """Called after model invocation.

        Override to process the response (store messages, extract info, etc.).
        The context.response will be populated at this point.

        Args:
            agent: The agent that ran this invocation.
            session: The current session.
            context: The invocation context with response populated.
            state: The provider-scoped mutable state dict for this provider.
                Full cross-provider state remains available at ``session.state``.
        """


def _approval_controls_to_keep(messages: Sequence[Message]) -> set[int]:
    unresolved_requests_by_id: dict[str, Content] = {}
    local_request_ids_by_call_id: dict[str, deque[str]] = {}
    local_request_ids_by_occurrence: dict[str, str] = {}
    local_requests_by_id: dict[str, Content] = {}
    closed_request_occurrences: set[int] = set()
    unresolved_local_responses_by_id: dict[str, Content] = {}
    local_responses_by_call_id: dict[str, deque[tuple[str, Content | None]]] = {}

    for message in messages:
        for content in message.contents:
            if content.type == "function_approval_request":
                function_call = content.function_call
                if content.id is not None and function_call is not None and function_call.call_id is not None:
                    if content.id not in unresolved_requests_by_id:
                        unresolved_requests_by_id[content.id] = content
                        local_requests_by_id[content.id] = content
                        local_request_ids_by_call_id.setdefault(function_call.call_id, deque()).append(content.id)
                        if function_call.id is not None:
                            local_request_ids_by_occurrence[function_call.id] = content.id
                    # A replacement request supersedes the decision that triggered
                    # reapproval; that old decision is no longer executable authority.
                    unresolved_local_responses_by_id.pop(content.id, None)
                    if (
                        content.additional_properties.get("_replacement_approval_request") is True
                        and function_call.id is not None
                    ):
                        unresolved_local_responses_by_id.pop(function_call.id, None)
                continue
            if content.type == "function_approval_response":
                function_call = content.function_call
                request_id = (
                    local_request_ids_by_occurrence.get(content.id, content.id) if content.id is not None else None
                )
                request = local_requests_by_id.get(request_id) if request_id is not None else None
                if request_id is not None:
                    unresolved_requests_by_id.pop(request_id, None)
                if request is not None and id(request) in closed_request_occurrences:
                    continue
                if (
                    content.id is not None
                    and function_call is not None
                    and function_call.call_id is not None
                    # server_name is descriptive; only hosted controls execution ownership.
                    and not function_call.hosted
                    and content.id not in unresolved_local_responses_by_id
                ):
                    unresolved_local_responses_by_id[content.id] = content
                    local_responses_by_call_id.setdefault(function_call.call_id, deque()).append((
                        content.id,
                        request,
                    ))
                continue
            if content.call_id is None:
                continue
            is_terminal_result = content.type == "function_result"
            is_follow_up_request = content.user_input_request and content.type not in _APPROVAL_CONTROL_TYPES
            if not (is_terminal_result or is_follow_up_request):
                continue
            resolved_response = False
            if responses := local_responses_by_call_id.get(content.call_id):
                while responses and responses[0][0] not in unresolved_local_responses_by_id:
                    responses.popleft()
                if responses:
                    response_id, request = responses.popleft()
                    unresolved_local_responses_by_id.pop(response_id, None)
                    if request is not None:
                        closed_request_occurrences.add(id(request))
                        if request.id is not None:
                            unresolved_requests_by_id.pop(request.id, None)
                    resolved_response = True
            if not resolved_response and (request_ids := local_request_ids_by_call_id.get(content.call_id)):
                while request_ids and request_ids[0] not in unresolved_requests_by_id:
                    request_ids.popleft()
                if request_ids:
                    request = unresolved_requests_by_id.pop(request_ids.popleft(), None)
                    if request is not None:
                        closed_request_occurrences.add(id(request))

    return {
        id(content) for content in (*unresolved_requests_by_id.values(), *unresolved_local_responses_by_id.values())
    }


def _filter_approval_control_messages(
    messages: Sequence[Message], *, retained_indices: list[int] | None = None
) -> list[Message]:
    """Remove resolved approval controls while preserving pending occurrences."""
    controls_to_keep: set[int] | None = None
    filtered_messages: list[Message] = []
    for index, message in enumerate(messages):
        if not message.contents:
            continue
        # Look for controls while building the output. Ordinary messages need neither
        # a separate detection pass over the history nor a new contents list.
        for content in message.contents:
            if content.type in _APPROVAL_CONTROL_TYPES:
                break
        else:
            filtered_messages.append(message)
            if retained_indices is not None:
                retained_indices.append(index)
            continue

        # A later result can settle an earlier request, so resolve the full history on the first control.
        # An empty set means no controls survive; only None means we have not scanned yet.
        if controls_to_keep is None:
            controls_to_keep = _approval_controls_to_keep(messages)
        filtered_contents = [
            content
            for content in message.contents
            if content.type not in _APPROVAL_CONTROL_TYPES or id(content) in controls_to_keep
        ]
        if not filtered_contents:
            continue
        if retained_indices is not None:
            retained_indices.append(index)
        if len(filtered_contents) == len(message.contents):
            filtered_messages.append(message)
            continue
        filtered_message = copy.copy(message)
        filtered_message.contents = filtered_contents
        filtered_messages.append(filtered_message)
    return filtered_messages


def _paired_local_function_results(contents: Sequence[Content]) -> dict[int, Content]:
    """Match completed local results to their function-call occurrences."""
    results_by_call_id: dict[str, deque[Content]] = {}
    for content in contents:
        if content.type == "function_result" and content.call_id:
            results_by_call_id.setdefault(content.call_id, deque()).append(content)
    pairs: dict[int, Content] = {}
    for content in contents:
        if (
            content.type == "function_call"
            and not content.informational_only
            and content.id
            and content.call_id
            and (results := results_by_call_id.get(content.call_id))
        ):
            pairs[id(content)] = results.popleft()
    return pairs


def _without_deferred_workflow_function_results(messages: Sequence[Message]) -> list[Message]:
    """Persist mixed computer turns without results staged for workflow resume."""
    start = next(
        (
            index
            for index, message in enumerate(messages)
            if any(content.type == "computer_tool_call" and content.user_input_request for content in message.contents)
        ),
        None,
    )
    if start is None:
        return list(messages)
    contents = [content for message in messages[start:] for content in message.contents]
    deferred_ids = {id(result) for result in _paired_local_function_results(contents).values()}
    if not deferred_ids:
        return list(messages)
    stored = list(messages[:start])
    for message in messages[start:]:
        kept = [content for content in message.contents if id(content) not in deferred_ids]
        if len(kept) == len(message.contents):
            stored.append(message)
        elif kept:
            copied = copy.copy(message)
            copied.contents = kept
            stored.append(copied)
    return stored


class HistoryProvider(ContextProvider):
    """Base class for conversation history storage providers.

    A single class configurable for different use cases:
    - Primary memory storage (loads + stores messages)
    - Audit/logging storage (stores only, doesn't load)
    - Evaluation storage (stores only for later analysis)

    Subclasses only need to implement ``get_messages()`` and ``save_messages()``.
    The default ``before_run``/``after_run`` handle loading and storing based on
    configuration flags. Override them for custom behavior. Providers can opt in
    to persisting in-run compaction of loaded history with per-service-call
    persistence by implementing ``replace_messages()``. Without that operation,
    the provider keeps the append path and cannot persist exclusions of loaded
    records. Write-only and load-only providers do not need the operation.

    Normal :class:`Message` history requires no custom registration because
    Agent Framework registers ``Message`` for session persistence. If a history
    provider stores any other custom class or Pydantic model in its
    provider-scoped ``state`` or elsewhere in :attr:`AgentSession.state`, the
    provider module must call :func:`register_state_type` at module level
    immediately after defining that class. This ensures importing the provider
    module registers its state types before session restoration and before the
    provider itself is instantiated, without requiring consumer registration.
    Prefer JSON-native Python values when a custom runtime type is not needed
    after restoration.

    Attributes:
        load_messages: Whether to load messages before invocation (default True).
            When False, the agent skips calling ``before_run`` entirely.
        store_inputs: Whether to store input messages (default True).
        store_context_messages: Whether to store context from other providers (default False).
        store_context_from: If set, only store context from these source_ids.
        store_outputs: Whether to store response messages (default True).
    """

    def __init__(
        self,
        source_id: str,
        *,
        load_messages: bool = True,
        store_inputs: bool = True,
        store_context_messages: bool = False,
        store_context_from: set[str] | None = None,
        store_outputs: bool = True,
    ):
        """Initialize the history provider.

        Args:
            source_id: Unique identifier for this provider instance.
            load_messages: Whether to load messages before invocation.
            store_inputs: Whether to store input messages.
            store_context_messages: Whether to store context from other providers.
            store_context_from: If set, only store context from these source_ids.
            store_outputs: Whether to store response messages.
        """
        super().__init__(source_id)
        self.load_messages = load_messages
        self.store_inputs = store_inputs
        self.store_context_messages = store_context_messages
        self.store_context_from = store_context_from
        self.store_outputs = store_outputs

    @abstractmethod
    async def get_messages(
        self, session_id: str | None, *, state: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[Message]:
        """Retrieve stored messages for this session.

        Args:
            session_id: The session ID to retrieve messages for.
            state: Optional session state for providers that persist in session state.
                Not used by all providers.
            **kwargs: Additional subclass-specific extensibility arguments.

        Returns:
            List of stored messages.
        """
        ...

    @abstractmethod
    async def save_messages(
        self,
        session_id: str | None,
        messages: Sequence[Message],
        *,
        state: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Persist messages for this session.

        Args:
            session_id: The session ID to store messages for.
            messages: The messages to persist.
            state: Optional session state for providers that persist in session state.
                Not used by all providers.
            **kwargs: Additional subclass-specific extensibility arguments.
        """
        ...

    async def replace_messages(
        self,
        session_id: str | None,
        transform: Callable[[Sequence[Message]], Sequence[Message]],
        *,
        state: dict[str, Any] | None = None,
    ) -> None:
        """Atomically transform the full stored history for one session.

        Unlike :meth:`get_messages`, the input to ``transform`` includes records
        hidden by load filters. The callback must not mutate its input and must
        return the complete replacement in storage order. Implementations must
        serialize the read, transform, and write against other local writes.

        Args:
            session_id: Session whose history to replace.
            transform: Synchronous callback returning the replacement history.

        Keyword Args:
            state: Provider-scoped session state, if used by this provider.

        Raises:
            NotImplementedError: If the provider does not support atomic replacement.
        """
        raise NotImplementedError(f"{type(self).__name__} does not support atomic history replacement.")

    def _get_context_messages_to_store(self, context: SessionContext) -> list[Message]:
        """Get context messages that should be stored based on configuration."""
        if not self.store_context_messages:
            return []
        if self.store_context_from is not None:
            return context.get_messages(sources=self.store_context_from)
        return context.get_messages(exclude_sources={self.source_id})

    async def before_run(
        self,
        *,
        agent: SupportsAgentRun,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        """Load history into context. Skipped by the agent when load_messages=False."""
        history = _filter_approval_control_messages(await self.get_messages(context.session_id, state=state))
        loaded_history = context.metadata.get(_LOADED_HISTORY_MESSAGES_CONTEXT_KEY)
        if not isinstance(loaded_history, dict):
            loaded_history = {}
            context.metadata[_LOADED_HISTORY_MESSAGES_CONTEXT_KEY] = loaded_history
        cast(dict[str, list[Message]], loaded_history)[self.source_id] = list(history)
        start = len(context.context_messages.get(self.source_id, ()))
        context.extend_messages(self, history)
        copies = context.context_messages.get(self.source_id, [])[start:]
        context._history_roots[self.source_id] = list(zip(history, copies, strict=True))  # pyright: ignore[reportPrivateUsage]
        # Reconciliation must not modify an in-memory record before persistence is allowed.
        for message in copies:
            _detach_compaction_annotation(message)

    async def after_run(
        self,
        *,
        agent: SupportsAgentRun,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        """Store messages based on configuration."""
        initial_continuation_present, _ = _get_initial_service_continuation(context)
        raw_verified_sources = context.metadata.get(_SERVICE_HISTORY_VERIFIED_SOURCES_CONTEXT_KEY)
        verified_sources: set[str] = (
            cast(set[str], raw_verified_sources)
            if isinstance(raw_verified_sources, set)
            and all(isinstance(source_id, str) for source_id in cast(set[Any], raw_verified_sources))
            else set[str]()
        )
        may_certify_history = not initial_continuation_present or self.source_id in verified_sources
        state.pop(_SERVICE_HISTORY_COVERAGE_STATE_KEY, None)
        messages_to_store: list[Message] = []
        messages_to_store.extend(self._get_context_messages_to_store(context))
        if self.store_inputs:
            messages_to_store.extend(context.input_messages)
        if self.store_outputs and context.response and context.response.messages:
            output_messages = context.response.messages
            if (
                self.load_messages
                and self.store_inputs
                and session.state.get(_WORKFLOW_DEFER_COMPUTER_FUNCTION_RESULTS_KEY)
            ):
                output_messages = _without_deferred_workflow_function_results(output_messages)
            messages_to_store.extend(output_messages)
        replacement = context._history_replacements.get(self.source_id)  # pyright: ignore[reportPrivateUsage]
        if replacement is not None:
            await self.replace_messages(
                context.session_id, lambda stored: replacement(stored, messages_to_store), state=state
            )
        elif messages_to_store:
            await self.save_messages(context.session_id, messages_to_store, state=state)
        continuation_present, continuation_identity = _get_service_continuation(context)
        loaded = _loaded_history_messages(context, self.source_id)
        stores_complete_history = self.load_messages and self.store_inputs and self.store_outputs
        if not may_certify_history or not continuation_present or continuation_identity is None:
            return
        if loaded is None or not stores_complete_history:
            return
        expected_history = _filter_approval_control_messages([*loaded, *messages_to_store])
        if (fingerprint := _history_messages_fingerprint(expected_history)) is not None:
            state[_SERVICE_HISTORY_COVERAGE_STATE_KEY] = {
                "identity": continuation_identity,
                "fingerprint": fingerprint,
            }


# Run-scoped gate for durable persistence side effects. Egress-enforcement middleware
# (agent-hooks) activates a ``_RunPersistenceGate`` around the guarded section of a run;
# the persistence call sites below consult it via ``_defer_run_persistence`` so that
# history only becomes durable after the run's egress verdict permits the content. When
# no gate is active (the default), persistence runs inline exactly as before.
_DEFERRED_RUN_PERSISTENCE: ContextVar[_RunPersistenceGate | None] = ContextVar(
    "agent_framework_deferred_run_persistence", default=None
)

# Identity of the agent run whose dynamic extent the current code executes in.
# ``RawAgent.run`` stamps a fresh identity over each run (nested runs re-stamp within
# their own extent); agents with fully custom run loops may never stamp one, in which
# case the identity is ``None``. The active gate compares this identity against its
# owner so that only the gated run's own persistence defers (see ``_RunPersistenceGate``).
_CURRENT_RUN_IDENTITY: ContextVar[object | None] = ContextVar("agent_framework_current_run_identity", default=None)

# One-shot claim handshake between the middleware layer's final handler and the run it
# starts: ``(gate_or_None, agent)``. The final handler offers the gate carried by its
# AgentContext (or ``None``, which also clears any stale ticket at every pipeline
# boundary); the first ``RawAgent.run`` on the *same agent instance* adopts it and
# binds the gate's owner to its fresh run identity. Keying the ticket to the agent
# instance means middleware-initiated sibling runs and nested runs can never claim a
# gate that belongs to another run.
_PENDING_GATE_CLAIM: ContextVar[tuple[_RunPersistenceGate | None, object] | None] = ContextVar(
    "agent_framework_pending_run_persistence_gate_claim", default=None
)


def _current_run_identity() -> object | None:  # pyright: ignore[reportUnusedFunction]
    """Return the identity of the agent run currently executing, if any."""
    return _CURRENT_RUN_IDENTITY.get()


@contextlib.contextmanager
def _run_identity_scope(identity: object) -> Generator[None]:
    """Stamp ``identity`` as the current run identity for the enclosed extent."""
    token = _CURRENT_RUN_IDENTITY.set(identity)
    try:
        yield
    finally:
        _CURRENT_RUN_IDENTITY.reset(token)


def _offer_run_persistence_gate_claim(  # pyright: ignore[reportUnusedFunction]
    gate: _RunPersistenceGate | None, agent: object
) -> None:
    """Offer ``gate`` for adoption by the run that ``agent`` is about to start.

    Called by the middleware layer's final handler for every pipeline execution (with
    ``gate=None`` when the run carries no gate, which clears any stale ticket left by
    an agent whose custom run loop never adopts).
    """
    _PENDING_GATE_CLAIM.set((gate, agent))


def _adopt_run_persistence_gate_claim(agent: object, identity: object) -> None:  # pyright: ignore[reportUnusedFunction]
    """Adopt a pending gate claim targeted at ``agent``, binding the gate to ``identity``.

    Called from ``RawAgent.run``. Tickets targeted at a different agent instance are
    left untouched: a nested or sibling run must never claim a gate that covers another
    run's verdict.
    """
    ticket = _PENDING_GATE_CLAIM.get()
    if ticket is None:
        return
    gate, target = ticket
    if target is not agent:
        return
    _PENDING_GATE_CLAIM.set(None)
    if gate is not None:
        gate.bind_owner(identity)


def _defer_run_persistence(persist: Callable[[], Awaitable[None]]) -> bool:
    """Queue a persistence side effect behind the active run-persistence gate, if any.

    Returns True when ``persist`` was deferred to the gate owner (which drains it via
    :meth:`_RunPersistenceGate.flush` only after the gate scope has been exited, so
    re-entrant calls run inline), and False when the caller must persist inline —
    either because no gate is active, or because the persist belongs to a different
    run than the one the gate covers (see :meth:`_RunPersistenceGate.accepts`).
    """
    gate = _DEFERRED_RUN_PERSISTENCE.get()
    if gate is None:
        return False
    if not gate.accepts(_CURRENT_RUN_IDENTITY.get()):
        return False
    gate.collect(persist)
    return True


class _RunPersistenceGate:
    """Owner handle for one guarded run section's deferred persistence.

    The handle is a context manager: while entered, durable persistence side effects
    routed through :func:`_defer_run_persistence` are collected instead of executed.
    After the scope has been exited, the owner either releases them with :meth:`flush`
    (the covering verdict permitted the content) or discards them with :meth:`drop`
    (the content was denied and must never become durable).

    Ownership: the gate covers one pipeline execution's verdict, so it only collects
    persistence issued by the run(s) that pipeline's final handler started (see
    :meth:`accepts`). The agent-seam gate is created before its run starts and is
    bound lazily through the :func:`_offer_run_persistence_gate_claim` /
    :func:`_adopt_run_persistence_gate_claim` handshake; the chat-seam gate is created
    inside its run and bound immediately. A retrying or fallback middleware may invoke
    ``call_next()`` several times, re-offering the same gate: **every** identity
    adopted through the gate's own ticket becomes an accepted owner, so each attempt's
    persistence stays deferred behind the final verdict (a first-bind-wins rule would
    let later attempts persist inline ahead of the verdict — fail-open). While unbound
    (an agent whose custom run loop never adopts the claim), the gate falls back
    fail-closed: persists carrying no run identity defer, while persists from
    identity-stamped (nested or sibling) runs execute inline at their own run
    boundaries.

    Reset-before-drain is enforced by construction: :meth:`flush` refuses to run while
    the gate scope is still entered, and executes the collected callables with the
    gate context suspended, so a re-entrant persistence call made by a flushed
    callable always runs inline (each deferred persist is covered by exactly one
    verdict — it is never re-deferred into an enclosing gate).

    Usage (the gate owner is egress-enforcement middleware such as agent-hooks)::

        gate = _RunPersistenceGate()
        with gate:
            ...  # the guarded section: persists issued here are collected
        # verdict is issued here, outside the gate scope
        await gate.flush()  # permitted: run the collected persists inline
        # or gate.drop()    # denied: the content never becomes durable

    Gates nest naturally through the context variable: an inner gate (for example a
    hooked sub-agent run inside a hooked outer run) collects only its own section's
    persists and restores the outer gate on exit.
    """

    __slots__ = ("_owner_identities", "_pending", "_token")

    def __init__(self) -> None:
        self._pending: list[Callable[[], Awaitable[None]]] = []
        self._token: Token[_RunPersistenceGate | None] | None = None
        self._owner_identities: list[object | None] = []

    def bind_owner(self, owner: object | None) -> None:
        """Add ``owner`` to the run identities whose persistence this gate defers.

        Every bind accumulates (it never replaces). Both bind sites sit inside the
        covered pipeline, so every added identity is a run whose persistence the
        gate's one covering verdict must gate: the agent seam binds through the
        gate's instance-keyed claim ticket (each run the pipeline's final handler
        starts — e.g. successive attempts made by a retrying middleware), and the
        chat seam binds directly at gate creation to the identity of the run it is
        executing in. All of those runs' persists must stay deferred behind the
        final verdict; dropping earlier identities (rebind) or ignoring later ones
        (first-bind-wins) would let some attempt's persistence run inline ahead of
        the verdict, which is fail-open.
        """
        if not any(existing is owner for existing in self._owner_identities):
            self._owner_identities.append(owner)

    def collect(self, persist: Callable[[], Awaitable[None]]) -> None:
        """Collect one deferred persistence callable (see :func:`_defer_run_persistence`)."""
        self._pending.append(persist)

    def accepts(self, identity: object | None) -> bool:
        """Whether a persist issued under ``identity`` belongs to this gate's run.

        A bound gate accepts every identity adopted through its claim ticket (each
        ``call_next()`` attempt of the covered pipeline — see :meth:`bind_owner`). An
        unbound gate (its run never adopted the claim — a custom run loop) accepts
        only identity-less persists: the covered run's own persists carry no identity
        there (fail-closed, matching the pre-ownership behavior), while
        identity-stamped persists come from other runs that own their content's
        verdicts themselves.
        """
        if self._owner_identities:
            return any(owner is identity for owner in self._owner_identities)
        return identity is None

    def __enter__(self) -> _RunPersistenceGate:
        if self._token is not None:
            raise RuntimeError("This run-persistence gate is already active; gates are not re-entrant.")
        self._token = _DEFERRED_RUN_PERSISTENCE.set(self)
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: Any) -> None:
        token = self._token
        self._token = None
        if token is not None:
            _DEFERRED_RUN_PERSISTENCE.reset(token)

    async def flush(self) -> None:
        """Execute the deferred persistence in order (the covering verdict permitted it)."""
        if self._token is not None:
            raise RuntimeError(
                "Cannot flush a run-persistence gate while its scope is still active: "
                "re-entrant persistence would be re-deferred instead of running inline. "
                "Exit the gate's context manager first."
            )
        # Suspend the gate context while draining: a flushed callable that re-checks
        # the gate (e.g. _run_after_providers) must run inline, never re-defer into an
        # enclosing gate — its own covering verdict already permitted it.
        with _suspend_run_persistence_gate():
            while self._pending:
                await self._pending.pop(0)()

    def drop(self) -> None:
        """Discard the deferred persistence (the covering verdict denied the content)."""
        self._pending.clear()


@contextlib.contextmanager
def _suspend_run_persistence_gate() -> Generator[None]:
    """Run a nested section with no active run-persistence gate.

    A run-persistence gate defers only the gated run's *own* persistence; nested agent
    runs own their content's verdicts themselves (or are unguarded), so their
    persistence must run inline: deferring it into the outer run's gate would silently
    drop fully-permitted inner history on an outer deny, and a second nested read in
    the same outer run would see stale history. Run-identity ownership (see
    :meth:`_RunPersistenceGate.accepts`) enforces this for every identity-stamped run;
    the function-invocation layer additionally wraps each tool invocation in this
    suspension so that nested agents with fully custom run loops (which never stamp an
    identity and would otherwise inherit the outer run's) also persist inline on the
    tool path.
    """
    token = _DEFERRED_RUN_PERSISTENCE.set(None)
    try:
        yield
    finally:
        _DEFERRED_RUN_PERSISTENCE.reset(token)


LOCAL_HISTORY_CONVERSATION_ID = "agent_framework_local_history_persistence"


def is_local_history_conversation_id(conversation_id: str | None) -> bool:
    """Return whether a conversation id is the local history-persistence sentinel."""
    return conversation_id == LOCAL_HISTORY_CONVERSATION_ID


def _strict_service_continuation_value(value: Any, *, active_container_ids: set[int] | None = None) -> Any:
    """Return a canonical JSON value for a service continuation carrier."""
    if active_container_ids is None:
        active_container_ids = set()
    if type(value) in (str, int, bool, type(None)):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("Service continuation values must be finite.")
        return value
    if isinstance(value, Mapping):
        container_id = id(cast(object, value))
        if container_id in active_container_ids:
            raise ValueError("Service continuation values must not contain cycles.")
        active_container_ids.add(container_id)
        try:
            normalized: dict[str, Any] = {}
            for key, item in cast(Mapping[Any, Any], value).items():
                if not isinstance(key, str):
                    raise TypeError("Service continuation mapping keys must be strings.")
                normalized[key] = _strict_service_continuation_value(
                    item,
                    active_container_ids=active_container_ids,
                )
            return normalized
        finally:
            active_container_ids.remove(container_id)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        container_id = id(cast(object, value))
        if container_id in active_container_ids:
            raise ValueError("Service continuation values must not contain cycles.")
        active_container_ids.add(container_id)
        try:
            return [
                _strict_service_continuation_value(item, active_container_ids=active_container_ids)
                for item in cast(Sequence[Any], value)
            ]
        finally:
            active_container_ids.remove(container_id)
    raise TypeError(f"Unsupported service continuation value type: {type(value).__name__}.")


def _normalize_service_continuation(
    option_names: Sequence[str],
    options: Mapping[str, Any],
) -> _ServiceContinuation:
    """Detect declared continuation carriers and return their canonical identity."""
    entries: list[list[Any]] = []
    seen_names: set[str] = set()
    continuation_present = False
    normalization_failed = False
    for option_name in option_names:
        if not isinstance(option_name, str) or option_name in seen_names:
            continue
        seen_names.add(option_name)
        value = options.get(option_name)
        if value is None or (isinstance(value, str) and value == ""):
            continue
        if option_name == "conversation_id" and isinstance(value, str) and is_local_history_conversation_id(value):
            continue
        continuation_present = True
        try:
            entries.append([option_name, _strict_service_continuation_value(value)])
        except (RecursionError, TypeError, ValueError):
            normalization_failed = True
    if not continuation_present:
        return False, None
    if normalization_failed:
        return True, None
    return (
        True,
        json.dumps(entries, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=True),
    )


def _set_service_continuation(context: SessionContext, continuation: _ServiceContinuation) -> None:
    """Attach current and initial service continuation identities to one provider context."""
    context.metadata.setdefault(_INITIAL_SERVICE_CONTINUATION_CONTEXT_KEY, continuation)
    context.metadata[_SERVICE_CONTINUATION_CONTEXT_KEY] = continuation


def _get_service_continuation(context: SessionContext) -> _ServiceContinuation:
    """Return the current effective service continuation attached by agent preparation."""
    return _service_continuation_from_metadata(context.metadata.get(_SERVICE_CONTINUATION_CONTEXT_KEY))


def _get_initial_service_continuation(context: SessionContext) -> _ServiceContinuation:
    """Return the service continuation active when this run began."""
    return _service_continuation_from_metadata(context.metadata.get(_INITIAL_SERVICE_CONTINUATION_CONTEXT_KEY))


def _service_continuation_from_metadata(value: Any) -> _ServiceContinuation:
    """Validate one run-local continuation metadata value."""
    if not isinstance(value, tuple):
        return False, None
    items = cast(tuple[Any, ...], value)
    if len(items) == 2 and isinstance(items[0], bool) and (items[1] is None or isinstance(items[1], str)):
        return cast(_ServiceContinuation, items)
    return False, None


def _history_messages_fingerprint(messages: Sequence[Message]) -> str | None:
    """Return a stable fingerprint for an exact loaded history snapshot."""
    try:
        payload = json.dumps(
            [message.to_dict() for message in messages],
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (RecursionError, TypeError, ValueError):
        return None
    return sha256(payload).hexdigest()


def _loaded_history_messages(context: SessionContext, source_id: str) -> list[Message] | None:
    """Return the exact filtered snapshot loaded for one history source."""
    loaded_history = context.metadata.get(_LOADED_HISTORY_MESSAGES_CONTEXT_KEY)
    if not isinstance(loaded_history, Mapping):
        return None
    messages = cast(Mapping[str, Any], loaded_history).get(source_id)
    if not isinstance(messages, list):
        return None
    message_items = cast(list[Any], messages)
    if any(not isinstance(message, Message) for message in message_items):
        return None
    return cast(list[Message], message_items)


def _history_provider_covers_service_continuation(  # pyright: ignore[reportUnusedFunction]
    provider: HistoryProvider,
    *,
    context: SessionContext,
    state: Mapping[str, Any],
    continuation_identity: str,
) -> bool:
    """Return whether one loaded provider snapshot exactly covers a continuation."""
    coverage = state.get(_SERVICE_HISTORY_COVERAGE_STATE_KEY)
    if not isinstance(coverage, Mapping):
        return False
    coverage_mapping = cast(Mapping[str, Any], coverage)
    if coverage_mapping.get("identity") != continuation_identity:
        return False
    loaded = _loaded_history_messages(context, provider.source_id)
    if loaded is None:
        return False
    fingerprint = _history_messages_fingerprint(loaded)
    return fingerprint is not None and fingerprint == coverage_mapping.get("fingerprint")


def _response_contains_follow_up_request(response: ChatResponse) -> bool:
    """Return whether a response requires another model call in the current run."""
    return any(
        item.type == "function_approval_request" or (item.type == "function_call" and not item.informational_only)
        for message in response.messages
        for item in message.contents
    )


def _carry_over_stream_control_state(response: ChatResponse, inner_response: ChatResponse) -> None:
    """Copy control-flow state from an inner final response onto a rebuilt outer response.

    A response rebuilt from streamed updates can only see state that was emitted on an update.
    Middleware that runs closer to the leaf client (for example
    :class:`PerServiceCallHistoryPersistingMiddleware`) applies its continuation state through a
    result hook, i.e. on the inner final response *after* the stream has been consumed, so that
    state has to be carried over explicitly. Dropping it makes the function-invocation loop treat
    the turn as if no history were managed and resend the whole turn, duplicating the transcript.

    Args:
        response: The outer response rebuilt from the streamed updates.
        inner_response: The final response of the innermost stream that produced those updates.
    """
    response.conversation_id = inner_response.conversation_id
    if inner_response.has_internal_conversation_id():
        response.mark_internal_conversation_id()
    else:
        response.clear_internal_conversation_id()


def _split_service_call_messages(messages: Sequence[Message]) -> tuple[list[Message], dict[str, list[Message]]]:
    """Split service-call messages into input messages and attributed context messages."""
    input_messages: list[Message] = []
    context_messages: dict[str, list[Message]] = {}
    for message in messages:
        attribution = message.additional_properties.get("_attribution")
        if isinstance(attribution, Mapping):
            attribution_mapping = cast(Mapping[str, Any], attribution)
            source_id = attribution_mapping.get("source_id")
            if isinstance(source_id, str):
                context_messages.setdefault(source_id, []).append(message)
                continue
        input_messages.append(message)
    return input_messages, context_messages


def _detach_compaction_annotation(message: Message) -> None:
    """Keep mutable compaction metadata independent of the persisted record."""
    from ._compaction import GROUP_ANNOTATION_KEY

    annotation = message.additional_properties.get(GROUP_ANNOTATION_KEY)
    if isinstance(annotation, dict):
        message.additional_properties[GROUP_ANNOTATION_KEY] = annotation.copy()


def _compaction_state(message: Message) -> tuple[Any, Any, Any]:
    from ._compaction import EXCLUDE_REASON_KEY, EXCLUDED_KEY, GROUP_ANNOTATION_KEY, SUMMARIZED_BY_SUMMARY_ID_KEY

    properties = message.additional_properties
    annotation = properties.get(GROUP_ANNOTATION_KEY)
    return (
        properties.get(EXCLUDED_KEY),
        properties.get(EXCLUDE_REASON_KEY),
        cast(dict[str, Any], annotation).get(SUMMARIZED_BY_SUMMARY_ID_KEY) if isinstance(annotation, dict) else None,
    )


def _with_compaction_state(stored: Message, compacted: Message) -> Message:
    """Transfer compaction metadata without persisting attribution or content rewrites."""
    from ._compaction import EXCLUDE_REASON_KEY, EXCLUDED_KEY, GROUP_ANNOTATION_KEY

    updated = copy.copy(stored)
    updated.message_id = compacted.message_id
    updated.additional_properties = stored.additional_properties.copy()
    for key in (EXCLUDED_KEY, EXCLUDE_REASON_KEY, GROUP_ANNOTATION_KEY):
        if key in compacted.additional_properties:
            updated.additional_properties[key] = compacted.additional_properties[key]
        else:
            updated.additional_properties.pop(key, None)
    _detach_compaction_annotation(updated)
    return updated


def _replace_compacted_records(
    stored: Sequence[Message],
    appended: Sequence[Message],
    *,
    loaded: Sequence[Message],
    updates: Mapping[int, Message],
    insertions: Mapping[int, Sequence[Message]],
    inserted_identities: set[int],
) -> list[Message]:
    """Map the loaded snapshot back into full storage without dropping hidden records."""
    retained_indices: list[int] = []
    visible = _filter_approval_control_messages(stored, retained_indices=retained_indices)
    expected = [message.to_dict() for message in loaded]
    positions: list[int] = []
    for index, message in zip(retained_indices, visible, strict=True):
        if len(positions) < len(expected) and message.to_dict() == expected[len(positions)]:
            positions.append(index)
    if len(positions) != len(expected):
        raise RuntimeError("Stored history changed before compaction could be persisted.")

    replacement: list[Message] = []
    visible_indices = {index: offset for offset, index in enumerate(positions)}
    for index, message in enumerate(stored):
        offset = visible_indices.get(index)
        if offset is not None:
            replacement.extend(insertions.get(offset, ()))
            if offset in updates:
                message = _with_compaction_state(message, updates[offset])
        replacement.append(message)
    new_messages = [message for message in appended if id(message) not in inserted_identities]
    replacement.extend(filter_new_messages(replacement, new_messages))
    return replacement


def enqueue_messages(session: AgentSession, messages: AgentRunInputs) -> None:
    """Enqueue messages for the next model call in the given session.

    Args:
        session: The session whose pending message queue should receive the messages.
        messages: The messages to enqueue. Accepts the same flexible shapes as ``Agent.run`` input:
            a string, ``Content``, ``Message``, or a sequence of those.
    """
    pending_messages = normalize_messages(messages)
    if not pending_messages:
        return
    with _MESSAGE_INJECTION_LOCK:
        queue = cast(
            list[Message],
            session.state.setdefault(MESSAGE_INJECTION_PENDING_MESSAGES_STATE_KEY, []),
        )
        queue.extend(pending_messages)


class MessageInjectionMiddleware(ChatMiddleware):
    """Chat middleware that injects queued session messages into the model call loop.

    Messages can be enqueued for an :class:`AgentSession` before a run starts or while a run is in progress,
    including from tool code that receives a :class:`FunctionInvocationContext`. Pending messages are stored in
    ``session.state`` and drained into the next model call for that session. After a model call completes, the
    middleware loops internally only when there are newly queued messages and the response does not contain function
    calls that the function invocation layer must handle.
    """

    def __init__(self) -> None:
        """Initialize the middleware."""

    def enqueue_messages(self, session: AgentSession, messages: AgentRunInputs) -> None:
        """Enqueue messages for the next model call in the given session.

        Args:
            session: The session whose pending message queue should receive the messages.
            messages: The messages to enqueue. Accepts the same flexible shapes as ``Agent.run`` input:
                a string, ``Content``, ``Message``, or a sequence of those.
        """
        enqueue_messages(session, messages)

    def get_pending_messages(self, session: AgentSession) -> list[Message]:
        """Return a snapshot of messages queued for the given session.

        Args:
            session: The session whose pending messages should be returned.

        Returns:
            A point-in-time copy of the queued messages. The returned list is not updated if the queue is later
            drained or extended.
        """
        with _MESSAGE_INJECTION_LOCK:
            return list(cast(list[Message], session.state.get(MESSAGE_INJECTION_PENDING_MESSAGES_STATE_KEY, [])))

    def _drain_pending_messages(self, session: AgentSession, messages: Sequence[Message]) -> list[Message]:
        with _MESSAGE_INJECTION_LOCK:
            queue = cast(
                list[Message],
                session.state.setdefault(MESSAGE_INJECTION_PENDING_MESSAGES_STATE_KEY, []),
            )
            if not queue:
                return list(messages)
            next_messages = [*messages, *queue]
            queue.clear()
            return next_messages

    def _has_pending_messages(self, session: AgentSession) -> bool:
        with _MESSAGE_INJECTION_LOCK:
            return bool(session.state.get(MESSAGE_INJECTION_PENDING_MESSAGES_STATE_KEY, []))

    @staticmethod
    def _update_context_conversation_id(context: ChatContext, conversation_id: str | None) -> None:
        if conversation_id is None:
            return
        context.kwargs["conversation_id"] = conversation_id
        if context.options is None:
            context.options = {"conversation_id": conversation_id}
            return
        context.options = {**context.options, "conversation_id": conversation_id}

    async def _process_non_streaming(
        self,
        context: ChatContext,
        call_next: Callable[[], Awaitable[None]],
        session: AgentSession,
    ) -> None:
        while True:
            context.messages = self._drain_pending_messages(session, context.messages)
            context.result = None
            await call_next()
            if context.result is None:
                return
            if isinstance(context.result, ResponseStream):
                raise ValueError("Non-streaming message injection middleware requires a ChatResponse result.")
            response = cast(ChatResponse, context.result)
            if _response_contains_follow_up_request(response) or not self._has_pending_messages(session):
                return
            self._update_context_conversation_id(context, response.conversation_id)
            empty_messages: list[Message] = []
            context.messages = empty_messages

    async def _stream_injected_messages(
        self,
        context: ChatContext,
        call_next: Callable[[], Awaitable[None]],
        session: AgentSession,
        inner_responses: list[ChatResponse],
    ) -> AsyncIterable[ChatResponseUpdate]:
        while True:
            context.messages = self._drain_pending_messages(session, context.messages)
            context.result = None
            await call_next()
            if context.result is None:
                return
            if not isinstance(context.result, ResponseStream):
                raise ValueError("Streaming message injection middleware requires a ResponseStream result.")
            stream = cast(ResponseStream[ChatResponseUpdate, ChatResponse], context.result)
            async for update in stream:
                yield update
            response = await stream.get_final_response()
            inner_responses.append(response)
            if _response_contains_follow_up_request(response) or not self._has_pending_messages(session):
                return
            self._update_context_conversation_id(context, response.conversation_id)
            empty_messages: list[Message] = []
            context.messages = empty_messages

    @staticmethod
    def _finalize_injected_stream(
        updates: Sequence[ChatResponseUpdate],
        inner_responses: Sequence[ChatResponse],
        response_format: Any | None,
    ) -> ChatResponse:
        """Rebuild the outer response from the streamed updates, keeping inner continuation state."""
        response = ChatResponse.from_updates(updates, output_format_type=response_format)
        if inner_responses:
            # The last inner response is the one the non-streaming path would return, so it also
            # owns the continuation state for the next function-loop iteration.
            _carry_over_stream_control_state(response, inner_responses[-1])
        return response

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        """Inject pending session messages into chat model calls.

        Args:
            context: The chat invocation context for the current model call.
            call_next: The next middleware or leaf chat client.

        Raises:
            ChatClientInvalidRequestException: If the middleware is used without an active ``AgentSession``.
            ValueError: If downstream middleware returns a non-streaming result for streaming mode, or vice versa.
        """
        session = context.session
        if session is None:
            raise ChatClientInvalidRequestException(
                "MessageInjectionMiddleware requires an AgentSession. Pass session=... when running the agent."
            )

        if not context.stream:
            await self._process_non_streaming(context, call_next, session)
            return

        response_format = context.options.get("response_format") if context.options is not None else None
        inner_responses: list[ChatResponse] = []
        context.result = ResponseStream(
            self._stream_injected_messages(context, call_next, session, inner_responses),
            finalizer=lambda updates: self._finalize_injected_stream(updates, inner_responses, response_format),
        )


class PerServiceCallHistoryPersistingMiddleware(ChatMiddleware):
    """Persist local chat history after each service call when history is framework-managed.

    This middleware runs around each model call when
    ``require_per_service_call_history_persistence`` is enabled. It loads history providers
    before the model call, carries their messages, tools, and instructions into
    the function loop, persists them after the model call, and uses a local sentinel
    conversation id so the function loop follows the existing service-managed
    branch without forwarding that sentinel to the leaf client.
    """

    def __init__(
        self,
        *,
        agent: SupportsAgentRun,
        session: AgentSession,
        providers: Sequence[HistoryProvider],
        run_context: SessionContext,
        service_stores_history: bool = False,
        prepared_context: SessionContext | None = None,
        service_continuation_option_names: Sequence[str] = ("conversation_id",),
    ) -> None:
        """Initialize the middleware.

        Args:
            agent: The agent that owns the history providers.
            session: The active session for the current run.
            providers: The history providers participating in per-service-call persistence.
            run_context: The owning run's SessionContext.
            service_stores_history: When True, the chat client stores history server-side. The
                middleware then skips loading providers and leaves the real conversation id
                untouched, persisting each service call without driving the function loop with a
                local sentinel. When False, the middleware loads providers and uses a local
                sentinel conversation id so the function loop runs without service-side storage.
            prepared_context: Optional history snapshot already prepared for the first service call.
            service_continuation_option_names: Client-declared options that identify service continuation.
        """
        self._agent = agent
        self._session = session
        self._providers = list(providers)
        self._run_context = run_context
        self._service_stores_history = service_stores_history
        self._prepared_context = prepared_context
        self._service_continuation_option_names = tuple(service_continuation_option_names)
        self._merged_provider_tool_names: set[str] = set()
        self._merged_provider_instructions: set[str] = set()
        if prepared_context is not None:
            from ._tools import _get_tool_name  # pyright: ignore[reportPrivateUsage]

            self._merged_provider_tool_names.update(
                name for tool in prepared_context.tools if (name := _get_tool_name(tool)) is not None
            )
            self._merged_provider_instructions.update(prepared_context.instructions)

    async def _prepare_service_call_context(self, context: ChatContext) -> tuple[SessionContext, bool]:
        """Create a per-call SessionContext and load history providers into it."""
        if self._prepared_context is not None:
            prepared_context = self._prepared_context
            self._prepared_context = None
            return prepared_context, True

        input_messages, context_messages = _split_service_call_messages(context.messages)
        options = dict(context.options or {})
        service_call_context = SessionContext(
            session_id=self._session.session_id,
            service_session_id=self._session.service_session_id,
            input_messages=list(input_messages),
            options=options,
            metadata=self._run_context.metadata,
        )
        _set_service_continuation(
            service_call_context,
            _normalize_service_continuation(self._service_continuation_option_names, options),
        )
        for source_id, source_messages in context_messages.items():
            service_call_context.extend_messages(source_id, source_messages)
        # When the service stores history, it owns loading; the providers are write-only sinks.
        if self._service_stores_history:
            return service_call_context, False
        for provider in self._providers:
            if not provider.load_messages:
                continue
            await provider.before_run(
                agent=self._agent,
                session=self._session,
                context=service_call_context,
                state=self._session.state.setdefault(provider.source_id, {}),
            )
        return service_call_context, False

    @staticmethod
    def _capture_finalized_messages(service_call_context: SessionContext, messages: Sequence[Message]) -> None:
        """Replace the persistence snapshot with the request finalized by downstream middleware."""
        input_messages, context_messages = _split_service_call_messages(messages)
        service_call_context.input_messages = input_messages
        service_call_context.context_messages = context_messages
        service_call_context._compacted_message_order = ()  # pyright: ignore[reportPrivateUsage]

    def _capture_compacted_history(
        self,
        service_call_context: SessionContext,
        chat_context: ChatContext,
        baseline: Sequence[Message],
        before: Mapping[int, tuple[Any, Any, Any]],
    ) -> None:
        """Reconcile against the loaded copies before saving the finalized call."""
        from ._compaction import _reconcile_compaction_summaries  # pyright: ignore[reportPrivateUsage]

        working = chat_context.messages
        if not any(_compaction_state(message) != before.get(id(message), (None, None, None)) for message in working):
            return
        baseline_ids = {id(message) for message in baseline}
        baseline_by_attribution = {
            id(attribution): message
            for message in baseline
            if (attribution := message.additional_properties.get("_attribution")) is not None
        }
        for provider in self._providers:
            if type(provider).replace_messages is HistoryProvider.replace_messages or not (
                provider.store_inputs or provider.store_outputs or provider.store_context_messages
            ):
                continue
            pairs = service_call_context._history_roots.get(provider.source_id, ())  # pyright: ignore[reportPrivateUsage]
            loaded = [original for original, _ in pairs]
            offsets = {
                id(current): index
                for index, (_, attributed) in enumerate(pairs)
                if (current := baseline_by_attribution.get(id(attributed.additional_properties.get("_attribution"))))
                is not None
            }
            if not offsets:
                continue
            roots = [
                message
                for message in baseline
                if id(message) in offsets
                or (provider.store_inputs and "_attribution" not in message.additional_properties)
            ]
            root_ids = {id(message) for message in roots}
            # Existing summaries from other providers are not candidates for this provider.
            candidates = [
                message for message in working if id(message) not in baseline_ids and id(message) not in root_ids
            ]
            _reconcile_compaction_summaries(
                roots,
                candidates,
                root_ids,
                message_replacements=chat_context._message_replacements,  # pyright: ignore[reportPrivateUsage]
            )
            updates: dict[int, Message] = {}
            insertions: dict[int, list[Message]] = {}
            pending: list[Message] = []
            inserted_identities: set[int] = set()
            for message in roots:
                if id(message) not in root_ids:
                    pending.append(message)
                    continue
                offset = offsets.get(id(message))
                if offset is not None:
                    if pending:
                        insertions[offset] = [copy.deepcopy(summary) for summary in pending]
                        inserted_identities.update(map(id, pending))
                    if _compaction_state(message) != _compaction_state(loaded[offset]):
                        updates[offset] = _with_compaction_state(loaded[offset], message)
                pending.clear()
            if updates or insertions:
                service_call_context._history_replacements[provider.source_id] = partial(  # pyright: ignore[reportPrivateUsage]
                    _replace_compacted_records,
                    loaded=loaded,
                    updates=updates,
                    insertions=insertions,
                    inserted_identities=inserted_identities,
                )

    async def _persist_service_call_response(
        self,
        *,
        service_call_context: SessionContext,
        response: ChatResponse,
    ) -> None:
        """Persist a single model-call response through the configured history providers."""
        if not self._service_stores_history:
            from ._tools import (
                _ensure_function_call_identity,  # pyright: ignore[reportPrivateUsage]
                _is_actionable_function_call,  # pyright: ignore[reportPrivateUsage]
            )

            # A serializing provider cannot see IDs assigned later by the function loop.
            for message in response.messages:
                for content in message.contents:
                    if _is_actionable_function_call(content):
                        _ensure_function_call_identity(content)
        service_call_context._response = _build_agent_response_from_chat_response(  # type: ignore[assignment]
            response,
            suppress_response_id=True,
        )
        for provider in reversed(self._providers):
            await provider.after_run(
                agent=self._agent,
                session=self._session,
                context=service_call_context,
                state=self._session.state.setdefault(provider.source_id, {}),
            )
            if provider.store_inputs:
                from ._tools import (
                    _commit_pending_function_settlement,  # pyright: ignore[reportPrivateUsage]
                    _pending_function_settlement_results_are_present,  # pyright: ignore[reportPrivateUsage]
                )

                if _pending_function_settlement_results_are_present(
                    self._session,
                    service_call_context.get_messages(include_input=True, include_response=True),
                ):
                    _commit_pending_function_settlement(self._session)

    def _strip_local_conversation_id(self, context: ChatContext) -> None:
        """Remove the local sentinel before the leaf chat client is invoked."""
        if is_local_history_conversation_id(cast(str | None, context.kwargs.get("conversation_id"))):
            context.kwargs.pop("conversation_id", None)

        if context.options is None:
            return

        mutable_options = context.options if isinstance(context.options, dict) else dict(context.options)
        if is_local_history_conversation_id(cast(str | None, mutable_options.get("conversation_id"))):
            mutable_options.pop("conversation_id", None)
        context.options = mutable_options

    def _merge_provider_context(self, context: ChatContext, service_call_context: SessionContext) -> None:
        """Merge per-call provider tools and instructions into the function-loop options."""
        if not service_call_context.tools and not service_call_context.instructions:
            return
        if context.options is None:
            mutable_options: dict[str, Any] = {}
            context.options = mutable_options
        elif isinstance(context.options, dict):
            mutable_options = context.options
        else:
            mutable_options = dict(context.options)
            context.options = mutable_options

        if service_call_context.tools:
            from ._tools import _get_tool_name, normalize_tools  # pyright: ignore[reportPrivateUsage]

            existing_value = mutable_options.get("tools")
            if existing_value is None:
                tools: list[Any] = []
            elif isinstance(existing_value, Sequence) and not isinstance(existing_value, (str, bytes, bytearray)):
                tools = list(cast(Sequence[Any], existing_value))
            else:
                tools = [existing_value]
            previously_merged_names = set(self._merged_provider_tool_names)
            newly_merged_names: set[str] = set()
            for tool in normalize_tools(service_call_context.tools):
                tool_name = _get_tool_name(tool)
                if isinstance(tool_name, str) and tool_name in previously_merged_names:
                    continue
                tools.append(tool)
                if isinstance(tool_name, str):
                    newly_merged_names.add(tool_name)
            self._merged_provider_tool_names.update(newly_merged_names)
            mutable_options["tools"] = tools

        new_instructions = [
            instruction
            for instruction in service_call_context.instructions
            if instruction not in self._merged_provider_instructions
        ]
        if new_instructions:
            addition = "\n".join(new_instructions)
            mutable_options["instructions"] = _append_instructions(mutable_options.get("instructions"), addition)
            self._merged_provider_instructions.update(new_instructions)

    async def _finalize_response(
        self,
        *,
        service_call_context: SessionContext,
        chat_context: ChatContext,
        response: ChatResponse,
        baseline: Sequence[Message],
        before_compaction: Mapping[int, tuple[Any, Any, Any]],
    ) -> ChatResponse:
        """Persist a model response and apply the local follow-up sentinel when needed."""
        if (
            not self._service_stores_history
            and response.conversation_id is not None
            and not is_local_history_conversation_id(response.conversation_id)
        ):
            raise ChatClientInvalidResponseException(
                "require_per_service_call_history_persistence cannot be used "
                "when the chat client returns a real conversation_id."
            )

        # In storing mode the service is expected to echo a conversation id that the next run
        # resumes from. If it comes back empty, the provider still captures this turn but there is
        # no service id to load from next time, so cross-turn history can be lost silently. Warn
        # every time so this uncommon, easy-to-miss failure mode cannot fail quietly.
        if self._service_stores_history and response.conversation_id is None:
            logger.warning(
                "require_per_service_call_history_persistence is enabled with a chat client that "
                "stores history server-side, but the client returned no conversation_id; cross-turn "
                "history may not resume. Set store=False to load and resume from the HistoryProvider "
                "instead."
            )

        if not self._service_stores_history:
            self._capture_compacted_history(service_call_context, chat_context, baseline, before_compaction)
        self._capture_finalized_messages(service_call_context, chat_context.messages)
        effective_options = dict(chat_context.options or {})
        if response.conversation_id is not None and not is_local_history_conversation_id(response.conversation_id):
            for option_name in self._service_continuation_option_names:
                if option_name != "conversation_id":
                    effective_options.pop(option_name, None)
            effective_options["conversation_id"] = response.conversation_id
            service_call_context.service_session_id = response.conversation_id
        service_call_context.options = effective_options
        continuation = _normalize_service_continuation(
            self._service_continuation_option_names,
            effective_options,
        )
        _set_service_continuation(service_call_context, continuation)
        self._run_context.metadata[_SERVICE_CONTINUATION_CONTEXT_KEY] = continuation

        # Durability is gated: when an egress-enforcement gate is active for this run,
        # the persist is deferred until the model-call verdict permits the content
        # (the sentinel/validation logic above stays inline — it drives control flow).
        persist = partial(
            self._persist_service_call_response,
            service_call_context=service_call_context,
            response=response,
        )
        if not _defer_run_persistence(persist):
            await persist()
        # The local sentinel only applies when the service does not store history; when it does,
        # the real conversation id already drives function-loop continuation.
        if not self._service_stores_history and _response_contains_follow_up_request(response):
            response.mark_internal_conversation_id()
            response.conversation_id = LOCAL_HISTORY_CONVERSATION_ID
        return response

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        """Load and persist history providers around a single model call.

        Args:
            context: The chat invocation context for the current model call.
            call_next: The next middleware or the leaf chat client.

        Raises:
            ChatClientInvalidResponseException: If the leaf client returns a real
                service-managed conversation id while local per-service-call persistence is enabled.
            ValueError: If the downstream middleware contract returns the wrong
                result type for streaming or non-streaming execution.
        """
        service_call_context, reused_prepared_context = await self._prepare_service_call_context(context)
        # When the service stores history, leave the outgoing messages and the real conversation
        # id untouched (pass-through); the middleware only persists. Otherwise reconstruct the
        # outgoing messages from the loaded local history and strip the local sentinel.
        if not self._service_stores_history:
            if not reused_prepared_context:
                context.messages = service_call_context.get_messages(include_input=True)
                self._merge_provider_context(context, service_call_context)
            self._strip_local_conversation_id(context)

        baseline = list(context.messages)
        if not self._service_stores_history and (
            context.kwargs.get("compaction_strategy") is not None
            or getattr(context.client, "compaction_strategy", None) is not None
        ):
            # Positional fallback IDs from the compactor can collide with records
            # hidden by load filters. Give this call's visible records durable IDs.
            for message in baseline:
                if not message.message_id:
                    message.message_id = uuid.uuid4().hex
        before_compaction = (
            {id(message): _compaction_state(message) for message in baseline}
            if not self._service_stores_history
            else {}
        )
        await call_next()

        if context.result is None:
            return

        if context.stream:
            if not isinstance(context.result, ResponseStream):
                raise ValueError("Streaming chat middleware requires a ResponseStream result.")
            context.result = context.result.with_result_hook(
                lambda response: self._finalize_response(
                    service_call_context=service_call_context,
                    chat_context=context,
                    response=response,
                    baseline=baseline,
                    before_compaction=before_compaction,
                )
            )
            return

        if isinstance(context.result, ResponseStream):
            raise ValueError("Non-streaming chat middleware requires a ChatResponse result.")
        context.result = await self._finalize_response(
            service_call_context=service_call_context,
            chat_context=context,
            response=context.result,
            baseline=baseline,
            before_compaction=before_compaction,
        )


class _AgentSessionDictRequired(TypedDict):
    """Required fields for a serialized :class:`AgentSession`."""

    session_id: str


class AgentSessionDict(_AgentSessionDictRequired, total=False):
    """Serialized :class:`AgentSession` payload shape produced by :meth:`AgentSession.to_dict`.

    ``AgentSession.to_dict`` returns a plain ``dict[str, Any]`` that conforms to this
    schema. Callers that need a TypedDict view can ``cast`` the result.

    Built as a required base plus ``total=False`` optional fields so postponed
    annotations do not turn optional keys into required runtime metadata.

    ``service_session_id`` may be a plain string or a structured
    :data:`ServiceSessionId` mapping, matching :attr:`AgentSession.service_session_id`.
    ``state`` holds session-local data and may be incomplete when the session uses
    service-side storage.
    """

    type: str
    service_session_id: str | ServiceSessionId | None
    state: dict[str, Any]


class AgentSession:
    """A conversation session with an agent.

    Lightweight state container. Provider instances are owned by the agent,
    not the session. The session only holds session IDs and a mutable state dict.

    ``service_session_id`` can contain a provider-issued service session
    identifier, such as a service conversation ID or response ID. Treat this
    value as trusted application state: it is scoped by the backing API key,
    service account, or project, but it is not an end-user authorization
    boundary by itself.

    Attributes:
        session_id: Unique identifier for this session.
        service_session_id: Service-managed session identifier
            (if using service-side storage).
        state: Mutable state dict shared with all providers.
    """

    def __init__(
        self,
        *,
        session_id: str | None = None,
        service_session_id: str | ServiceSessionId | None = None,
    ):
        """Initialize the session.

        Args:
            session_id: Optional session ID (generated if not provided).
            service_session_id: Optional service-managed session identifier.
        """
        self._session_id = session_id or str(uuid.uuid4())
        self.service_session_id = service_session_id
        self.state: dict[str, Any] = {}

    @property
    def session_id(self) -> str:
        """The unique identifier for this session."""
        return self._session_id

    def to_dict(self) -> dict[str, Any]:
        """Serialize session to a plain dict for storage/transfer.

        The returned mapping matches :class:`AgentSessionDict`. The annotated
        return type stays ``dict[str, Any]`` so subclasses and callers that
        extend or pass the payload as a mutable ``dict`` remain type-correct
        (TypedDict is not assignable to ``dict`` under pyright).

        Registered custom values use their configured codecs. Unregistered
        values defining ``to_dict`` retain the established dictionary behavior.
        Unregistered Pydantic models are still auto-registered temporarily but
        emit ``DeprecationWarning`` because cold-start restoration requires
        explicit module-level registration.
        """
        return {
            "type": "session",
            "session_id": self._session_id,
            "service_session_id": self.service_session_id,
            "state": _serialize_state(self.state),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentSession:
        """Restore session from a previously serialized dict.

        Values in ``state`` that were serialized via ``SerializationProtocol``
        (containing a ``type`` key) are restored to their original types.

        Args:
            data: Dict from a previous ``to_dict()`` call.

        Returns:
            Restored AgentSession instance.
        """
        session = cls(
            session_id=data["session_id"],
            service_session_id=data.get("service_session_id"),
        )
        session.state = _deserialize_state(data.get("state", {}))
        return session


@experimental(feature_id=ExperimentalFeature.SESSION_STORE)
class SessionStore:
    """In-memory storage for Agent Framework session snapshots.

    The store maps an opaque caller-selected ID to an :class:`AgentSession`.
    Reads return independent working copies so one continuation does not mutate
    another stored snapshot. The store has no eviction; callers that need TTLs,
    durable storage, or distributed coordination should provide another
    implementation with the same async methods.

    Session IDs are opaque non-empty strings. Custom implementations are
    responsible for applying any backend-specific key restrictions and must use
    parameterized queries and their backend's normal key-handling protections.
    """

    def __init__(self) -> None:
        """Create an empty session store."""
        self._sessions: dict[str, AgentSession] = {}

    @staticmethod
    def validate_session_id(session_id: str) -> None:
        """Validate an ID for use with a session store.

        Args:
            session_id: Session-store ID to validate.

        Raises:
            ValueError: If the ID is not a non-empty string.
        """
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")

    async def get(self, session_id: str) -> AgentSession | None:
        """Return a copy of the stored session, or ``None`` when absent.

        Args:
            session_id: Opaque caller-selected session ID.

        Returns:
            An independent copy of the stored session, or ``None``.

        Raises:
            ValueError: If ``session_id`` is empty.
        """
        mark_feature_used(FeatureIndex.CORE_SESSION_STORE)
        SessionStore.validate_session_id(session_id)
        session = self._sessions.get(session_id)
        return copy.deepcopy(session) if session is not None else None

    async def set(self, session_id: str, session: AgentSession) -> None:
        """Store ``session`` under ``session_id``, replacing any existing entry.

        Args:
            session_id: Opaque caller-selected session ID.
            session: The session to store.

        Raises:
            ValueError: If ``session_id`` is empty.
        """
        mark_feature_used(FeatureIndex.CORE_SESSION_STORE)
        SessionStore.validate_session_id(session_id)
        self._sessions[session_id] = copy.deepcopy(session)

    async def delete(self, session_id: str) -> None:
        """Delete the stored session, if present.

        Args:
            session_id: Opaque caller-selected session ID.

        Raises:
            ValueError: If ``session_id`` is empty.
        """
        mark_feature_used(FeatureIndex.CORE_SESSION_STORE)
        SessionStore.validate_session_id(session_id)
        self._sessions.pop(session_id, None)


_SESSION_FILE_REPLACE_ATTEMPTS = 3
_SESSION_FILE_REPLACE_RETRY_DELAY_SECONDS = 0.01
# Only Windows reports a briefly-held destination as ``PermissionError``; on POSIX the
# same code means the caller genuinely may not replace the file.
_RETRY_REPLACE_ON_THIS_PLATFORM: bool = os.name == "nt"


def _replace_session_file(source: Path, target: Path) -> None:
    """Replace ``target`` with ``source``, retrying briefly on transient lock contention.

    Windows raises :class:`PermissionError` when the destination file is briefly held
    open (for example right after a previous replacement), even though callers already
    serialize access per snapshot. A bounded retry preserves the documented
    last-writer-wins behaviour instead of surfacing the transient failure.

    The retry is Windows-only: on POSIX a :class:`PermissionError` means the caller
    really is not allowed to replace the file, so retrying would only delay the same
    failure. The whole sequence is bounded at ~30 ms and re-raises the original error
    once the attempts are exhausted.
    """
    attempts = _SESSION_FILE_REPLACE_ATTEMPTS if _RETRY_REPLACE_ON_THIS_PLATFORM else 1
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(_SESSION_FILE_REPLACE_RETRY_DELAY_SECONDS * (attempt + 1))


@experimental(feature_id=ExperimentalFeature.SESSION_STORE)
class FileSessionStore(SessionStore):
    """File-backed storage for Agent Framework session snapshots.

    Each session is stored as one JSON or MessagePack file beneath
    ``storage_path``. JSON is the default; pass ``serialization_format="msgpack"``
    for a compact binary representation.
    Writes use a unique sibling temporary file followed by :func:`os.replace`
    so readers never observe a partially written snapshot. Concurrent writers
    use last-writer-wins semantics.

    The complete snapshot is encoded and decoded in one call through a typed
    :mod:`msgspec` codec. The dynamic state mapping is routed through the
    explicit :func:`register_state_type` registry during encoding and restored
    after the typed envelope and snapshot version are validated.

    Security posture:
        Persisted session snapshots are stored as plaintext JSON or binary
        MessagePack on the local filesystem.
        Treat ``storage_path`` as trusted application storage, not as a secret
        store. Opaque store keys are encoded as portable filename stems, and
        resolved-path validation prevents path traversal via ``session_id``.
        These protections do not encrypt file contents or coordinate concurrent
        updates across processes or hosts. Process-local operations are
        serialized per file, and atomic replacement prevents partial writes;
        cross-process writers still use last-writer-wins semantics. Use OS-level
        file permissions, trusted directories, and carefully review what session
        state is allowed to be persisted.
    """

    MAX_SESSION_ID_LENGTH: ClassVar[int] = 128
    _FILE_LOCK_STRIPE_COUNT: ClassVar[int] = 64
    _FILE_OPERATION_LOCKS: ClassVar[tuple[threading.Lock, ...]] = tuple(
        threading.Lock() for _ in range(_FILE_LOCK_STRIPE_COUNT)
    )
    _ENCODED_SESSION_PREFIX: ClassVar[str] = "~session-"

    def __init__(
        self,
        storage_path: str | Path,
        *,
        serialization_format: Literal["json", "msgpack"] = "json",
    ) -> None:
        """Initialize file-backed session storage.

        Args:
            storage_path: Directory where session snapshot files are stored.

        Keyword Args:
            serialization_format: ``"json"`` (default) for readable JSON files
                or ``"msgpack"`` for binary MessagePack files.

        Raises:
            ValueError: If ``serialization_format`` is unsupported.
        """
        if serialization_format not in ("json", "msgpack"):
            raise ValueError("serialization_format must be 'json' or 'msgpack'")
        self.storage_path = Path(storage_path)
        self.storage_path.mkdir(parents=True, exist_ok=True)
        self._storage_root = self.storage_path.resolve()
        self.serialization_format = serialization_format
        if serialization_format == "json":
            self._encoder = _SESSION_SNAPSHOT_ENCODER
            self._decoder = _SESSION_SNAPSHOT_DECODER
            self._file_extension = _JSON_FILE_EXTENSION
        else:
            self._encoder = _SESSION_SNAPSHOT_MSGPACK_ENCODER
            self._decoder = _SESSION_SNAPSHOT_MSGPACK_DECODER
            self._file_extension = _MSGPACK_FILE_EXTENSION

    async def get(self, session_id: str) -> AgentSession | None:
        """Load a session snapshot, or return ``None`` when it does not exist."""
        mark_feature_used(FeatureIndex.CORE_SESSION_STORE)
        file_path = self._session_file_path(session_id)
        file_lock = self._session_file_lock(file_path)

        def _read() -> AgentSession | None:
            with file_lock:
                try:
                    serialized = file_path.read_bytes()
                except FileNotFoundError:
                    return None
                try:
                    snapshot = self._decoder.decode(serialized)
                except msgspec.ValidationError as exc:
                    raise ValueError(f"Session snapshot '{file_path}' has an invalid schema.") from exc
                except msgspec.DecodeError as exc:
                    try:
                        quarantine_path = self._quarantine_corrupt_snapshot(file_path, serialized)
                    except OSError as quarantine_error:
                        raise ValueError(
                            f"Failed to deserialize session from '{file_path}', and the corrupt snapshot "
                            "could not be quarantined."
                        ) from quarantine_error
                    if quarantine_path is None:
                        raise ValueError(
                            f"Failed to deserialize session from '{file_path}'. "
                            "The snapshot changed while being read; retry."
                        ) from exc
                    raise ValueError(
                        f"Failed to deserialize session from '{file_path}'. The corrupt snapshot was quarantined to "
                        f"'{quarantine_path}'; retry to create a new session."
                    ) from exc
                if snapshot.version != _SESSION_SNAPSHOT_VERSION:
                    raise ValueError(
                        f"Unsupported session snapshot version {snapshot.version!r} in '{file_path}'; "
                        f"expected {_SESSION_SNAPSHOT_VERSION!r}."
                    )
                raw_state: object = snapshot.state
                if not isinstance(raw_state, dict):
                    raise ValueError(f"Session snapshot state in '{file_path}' must be a mapping.")
                try:
                    state = _deserialize_state(cast(dict[str, Any], raw_state))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Failed to restore session state from '{file_path}'.") from exc
                session = AgentSession(
                    session_id=snapshot.session_id,
                    service_session_id=snapshot.service_session_id,
                )
                session.state = state
                return session

        return await asyncio.to_thread(_read)

    async def set(self, session_id: str, session: AgentSession) -> None:
        """Persist a session snapshot atomically."""
        mark_feature_used(FeatureIndex.CORE_SESSION_STORE)
        file_path = self._session_file_path(session_id)
        file_lock = self._session_file_lock(file_path)
        if type(session) is not AgentSession:
            raise TypeError(
                "FileSessionStore supports AgentSession instances only; "
                "custom AgentSession subclasses require a custom SessionStore."
            )
        service_session_id = session.service_session_id
        serialized_service_session_id = (
            dict(service_session_id) if isinstance(service_session_id, Mapping) else service_session_id
        )
        snapshot = _SessionSnapshot(
            type="session",
            session_id=session.session_id,
            service_session_id=serialized_service_session_id,
            state=_SessionStatePayload(session.state),
        )
        serialized = self._encoder.encode(snapshot)

        def _write() -> None:
            with file_lock:
                temp_path = file_path.with_name(f".{file_path.name}.{uuid.uuid4().hex}.tmp")
                try:
                    temp_path.write_bytes(serialized)
                    _replace_session_file(temp_path, file_path)
                finally:
                    temp_path.unlink(missing_ok=True)

        await asyncio.to_thread(_write)

    async def delete(self, session_id: str) -> None:
        """Delete a persisted session snapshot, if present."""
        mark_feature_used(FeatureIndex.CORE_SESSION_STORE)
        file_path = self._session_file_path(session_id)
        file_lock = self._session_file_lock(file_path)

        def _delete() -> None:
            with file_lock:
                file_path.unlink(missing_ok=True)

        await asyncio.to_thread(_delete)

    @staticmethod
    def validate_session_id(session_id: str) -> None:
        """Validate an ID for use as a built-in file-store key.

        Args:
            session_id: Session-store ID to validate.

        Raises:
            ValueError: If the ID is empty or too long.
        """
        SessionStore.validate_session_id(session_id)
        if len(session_id) > FileSessionStore.MAX_SESSION_ID_LENGTH:
            raise ValueError(f"session_id must be at most {FileSessionStore.MAX_SESSION_ID_LENGTH} characters")

    @staticmethod
    def _quarantine_corrupt_snapshot(file_path: Path, serialized: bytes) -> Path | None:
        """Move an unchanged corrupt snapshot aside so a retry can recover."""
        try:
            current_serialized = file_path.read_bytes()
        except FileNotFoundError:
            return None
        if current_serialized != serialized:
            return None
        quarantine_path = file_path.with_name(f".{uuid.uuid4().hex}.corrupt")
        os.replace(file_path, quarantine_path)
        # The bounded name no longer carries the session id, so log the snapshot path here: the
        # quarantine file is otherwise unattributable to the session it came from.
        logger.warning(
            "Session snapshot %s was corrupt; moved it aside to %s so the session can be created again.",
            file_path,
            quarantine_path,
        )
        return quarantine_path

    @classmethod
    def _session_file_lock(cls, file_path: Path) -> threading.Lock:
        """Return the process-local operation lock for a session file."""
        return cls._FILE_OPERATION_LOCKS[hash(file_path) % cls._FILE_LOCK_STRIPE_COUNT]

    def _session_file_path(self, session_id: str) -> Path:
        """Resolve the contained snapshot path for ``session_id``."""
        candidate_path = self._storage_root / self._session_file_name(session_id)
        file_path = candidate_path.resolve()
        if file_path != candidate_path or not file_path.is_relative_to(self._storage_root):
            raise ValueError(f"Session path escaped storage directory: {session_id!r}")
        return file_path

    def _session_file_name(self, session_id: str) -> str:
        """Return the portable snapshot filename for ``session_id``."""
        self.validate_session_id(session_id)
        file_stem = _session_file_stem(session_id, encoded_prefix=self._ENCODED_SESSION_PREFIX)
        return f"{file_stem}{self._file_extension}"


class InMemoryHistoryProvider(HistoryProvider):
    """Built-in history provider that stores messages in session.state.

    Messages are stored in ``state["messages"]`` as a list of
    ``Message`` objects. Serialization to/from dicts is handled by
    ``AgentSession.to_dict()``/``from_dict()`` using ``SerializationProtocol``.

    This provider holds no instance state — all data lives in the session's
    state dict, passed as a named ``state`` parameter to ``get_messages``/``save_messages``.

    This is the default provider auto-added by the agent for local sessions
    when no providers are configured and service-side storage is not requested.
    """

    DEFAULT_SOURCE_ID: ClassVar[str] = "in_memory"

    def __init__(
        self,
        source_id: str | None = None,
        *,
        load_messages: bool = True,
        store_inputs: bool = True,
        store_context_messages: bool = False,
        store_context_from: set[str] | None = None,
        store_outputs: bool = True,
        skip_excluded: bool = False,
    ) -> None:
        """Initialize the in-memory history provider.

        Args:
            source_id: Unique identifier for this provider instance.
                Defaults to DEFAULT_SOURCE_ID when not provided.
            load_messages: Whether to load messages before invocation.
            store_inputs: Whether to store input messages.
            store_context_messages: Whether to store context from other providers.
            store_context_from: If set, only store context from these source_ids.
            store_outputs: Whether to store response messages.
            skip_excluded: When True, ``get_messages`` omits messages whose
                ``additional_properties["_excluded"]`` is truthy. This is
                useful when a ``CompactionProvider`` marks messages as excluded
                in stored history and you want the loaded context to reflect
                those exclusions. Defaults to False (load all messages).
        """
        super().__init__(
            source_id=source_id or self.DEFAULT_SOURCE_ID,
            load_messages=load_messages,
            store_inputs=store_inputs,
            store_context_messages=store_context_messages,
            store_context_from=store_context_from,
            store_outputs=store_outputs,
        )
        self.skip_excluded = skip_excluded

    async def get_messages(
        self, session_id: str | None, *, state: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[Message]:
        """Retrieve messages from session state."""
        mark_feature_used(FeatureIndex.CORE_IN_MEMORY_HISTORY_PROVIDER)
        if state is None:
            return []
        messages = list(state.get("messages", []))
        if self.skip_excluded:
            messages = [m for m in messages if not m.additional_properties.get("_excluded", False)]
        return messages

    async def save_messages(
        self,
        session_id: str | None,
        messages: Sequence[Message],
        *,
        state: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Persist messages to session state."""
        mark_feature_used(FeatureIndex.CORE_IN_MEMORY_HISTORY_PROVIDER)
        if state is None or not messages:
            return
        existing = state.get("messages", [])
        new_messages = filter_new_messages(existing, messages)

        if new_messages:
            state["messages"] = [*existing, *new_messages]

    async def replace_messages(
        self,
        session_id: str | None,
        transform: Callable[[Sequence[Message]], Sequence[Message]],
        *,
        state: dict[str, Any] | None = None,
    ) -> None:
        """Transform the unfiltered session history without yielding between read and write."""
        mark_feature_used(FeatureIndex.CORE_IN_MEMORY_HISTORY_PROVIDER)
        if state is not None:
            state["messages"] = list(transform(tuple(state.get("messages", []))))


@experimental(feature_id=ExperimentalFeature.FILE_HISTORY)
class FileHistoryProvider(HistoryProvider):
    """File-backed history provider that stores one history file per session.

    JSON Lines is the default: each message is one JSON object per line.
    Pass ``serialization_format="msgpack"`` to store length-prefixed binary
    MessagePack records instead. Both formats use :mod:`msgspec` by default.
    The custom ``dumps`` and ``loads`` constructor arguments remain available
    for JSON Lines compatibility but are deprecated.
    Appends and atomic replacements are serialized within the process.

    Security posture:
        Persisted history is stored as plaintext JSONL or binary MessagePack on
        the local filesystem.
        Treat ``storage_path`` as trusted application storage, not as a secret
        store. Encoded fallback filenames and resolved-path validation help
        prevent path traversal via ``session_id``, but they do not encrypt file
        contents or provide cross-process / cross-host locking. Use OS-level
        file permissions, trusted directories, and carefully review what agent
        or tool output is allowed to be persisted.
    """

    DEFAULT_SOURCE_ID: ClassVar[str] = "file_history"
    DEFAULT_SESSION_FILE_STEM: ClassVar[str] = "default"
    _FILE_LOCK_STRIPE_COUNT: ClassVar[int] = 64
    _ENCODED_SESSION_PREFIX: ClassVar[str] = "~session-"
    _MSGPACK_RECORD_HEADER_BYTES: ClassVar[int] = 4
    _MAX_MSGPACK_RECORD_BYTES: ClassVar[int] = 64 * 1024 * 1024
    _FILE_WRITE_LOCKS: ClassVar[tuple[threading.Lock, ...]] = tuple(
        threading.Lock() for _ in range(_FILE_LOCK_STRIPE_COUNT)
    )

    def __init__(
        self,
        storage_path: str | Path,
        *,
        source_id: str = DEFAULT_SOURCE_ID,
        load_messages: bool = True,
        store_inputs: bool = True,
        store_context_messages: bool = False,
        store_context_from: set[str] | None = None,
        store_outputs: bool = True,
        skip_excluded: bool = False,
        serialization_format: Literal["json", "msgpack"] = "json",
        dumps: JsonDumps | None = None,
        loads: JsonLoads | None = None,
    ) -> None:
        """Initialize the file history provider.

        Args:
            storage_path: Directory path where session history files will be stored.

        Keyword Args:
            source_id: Unique identifier for this provider instance.
            load_messages: Whether to load messages before invocation.
            store_inputs: Whether to store input messages.
            store_context_messages: Whether to store context from other providers.
            store_context_from: If set, only store context from these source_ids.
            store_outputs: Whether to store response messages.
            skip_excluded: When True, ``get_messages`` omits messages whose
                ``additional_properties["_excluded"]`` is truthy.
            serialization_format: ``"json"`` (default) for JSON Lines or
                ``"msgpack"`` for length-prefixed binary MessagePack records.
            dumps: Deprecated. Callable that serializes a message payload dict
                to single-line JSON text or UTF-8 bytes. Omit this argument to
                use the built-in msgspec codec.
            loads: Deprecated. Callable that deserializes JSON text or bytes
                back to a message payload dict. Omit this argument to use the
                built-in msgspec codec.

        Raises:
            ValueError: If the format is unsupported or custom JSON codecs are
                supplied with MessagePack.
        """
        if serialization_format not in ("json", "msgpack"):
            raise ValueError("serialization_format must be 'json' or 'msgpack'")
        if serialization_format == "msgpack" and (dumps is not None or loads is not None):
            raise ValueError("Custom dumps and loads are supported only with serialization_format='json'")
        if dumps is not None or loads is not None:
            warnings.warn(
                "The FileHistoryProvider constructor arguments `dumps` and `loads` are deprecated and will be "
                "removed in a future version. Omit them to use the built-in msgspec codec selected by "
                "`serialization_format`.",
                DeprecationWarning,
                stacklevel=2,
            )
        super().__init__(
            source_id=source_id,
            load_messages=load_messages,
            store_inputs=store_inputs,
            store_context_messages=store_context_messages,
            store_context_from=store_context_from,
            store_outputs=store_outputs,
        )
        self.storage_path = Path(storage_path)
        self.storage_path.mkdir(parents=True, exist_ok=True)
        self._storage_root = self.storage_path.resolve()
        self.skip_excluded = skip_excluded
        self.serialization_format = serialization_format
        self._file_extension = _JSON_LINES_FILE_EXTENSION if serialization_format == "json" else _MSGPACK_FILE_EXTENSION
        self.dumps = dumps or _default_json_dumps
        self.loads = loads or _default_json_loads
        self._async_write_locks_by_loop: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop,
            tuple[asyncio.Lock, ...],
        ] = weakref.WeakKeyDictionary()

    async def get_messages(
        self,
        session_id: str | None,
        *,
        state: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> list[Message]:
        """Retrieve messages from the session's history file."""
        mark_feature_used(FeatureIndex.CORE_FILE_HISTORY_PROVIDER)
        del state, kwargs
        file_path = self._session_file_path(session_id)
        async_lock = self._session_async_write_lock(file_path)
        thread_lock = self._session_write_lock(file_path)

        def _read_messages() -> list[Message]:
            with thread_lock:
                if not file_path.exists():
                    return []

                if self.serialization_format == "json":
                    return self._read_json_messages(file_path)
                return self._read_msgpack_messages(file_path)

        async with async_lock:
            messages = await asyncio.to_thread(_read_messages)
        if self.skip_excluded:
            messages = [m for m in messages if not m.additional_properties.get("_excluded", False)]
        return messages

    async def save_messages(
        self,
        session_id: str | None,
        messages: Sequence[Message],
        *,
        state: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Append messages to the session's history file."""
        mark_feature_used(FeatureIndex.CORE_FILE_HISTORY_PROVIDER)
        del state, kwargs
        if not messages:
            return

        file_path = self._session_file_path(session_id)
        async_lock = self._session_async_write_lock(file_path)
        file_lock = self._session_write_lock(file_path)

        def _append_messages() -> None:
            with file_lock:
                if self.serialization_format == "json":
                    existing_messages = self._read_json_messages(file_path) if file_path.exists() else []
                    new_messages = filter_new_messages(existing_messages, messages)
                    if new_messages:
                        with file_path.open("a", encoding="utf-8") as file_handle:
                            for message in new_messages:
                                file_handle.write(f"{self._serialize_json_message(message)}\n")
                    return
                existing_messages = self._read_msgpack_messages(file_path) if file_path.exists() else []
                new_messages = filter_new_messages(existing_messages, messages)
                if not new_messages:
                    return
                # Check the whole batch first so a record the reader would reject never reaches
                # the file and the existing history stays loadable. Records are encoded into one
                # reused buffer, once to check and once to write, so memory is bounded by the
                # largest record rather than the batch.
                record = bytearray()
                for message in new_messages:
                    self._encode_msgpack_record(message, record)
                with file_path.open("ab") as file_handle:
                    append_offset = file_handle.seek(0, os.SEEK_END)
                    try:
                        for message in new_messages:
                            # Encode and check again: the bytes written must be the checked bytes,
                            # and to_dict() may not return the same result as during the preflight.
                            self._encode_msgpack_record(message, record)
                            file_handle.write(len(record).to_bytes(self._MSGPACK_RECORD_HEADER_BYTES, "big"))
                            file_handle.write(record)
                    except BaseException:
                        # Drop any records this call already appended so the history stays loadable.
                        file_handle.truncate(append_offset)
                        raise

        async with async_lock:
            await asyncio.to_thread(_append_messages)

    async def replace_messages(
        self,
        session_id: str | None,
        transform: Callable[[Sequence[Message]], Sequence[Message]],
        *,
        state: dict[str, Any] | None = None,
    ) -> None:
        """Transform the unfiltered session history and atomically replace its file."""
        mark_feature_used(FeatureIndex.CORE_FILE_HISTORY_PROVIDER)
        file_path = self._session_file_path(session_id)
        is_json = self.serialization_format == "json"

        def replace_history() -> None:
            with self._session_write_lock(file_path):
                read_messages = self._read_json_messages if is_json else self._read_msgpack_messages
                existing = read_messages(file_path) if file_path.exists() else []
                replacement = transform(tuple(existing))
                temporary_path: Path | None = None
                try:
                    with tempfile.NamedTemporaryFile(dir=file_path.parent, prefix=".maf-history-", delete=False) as out:
                        temporary_path = Path(out.name)
                        record = bytearray()
                        for message in replacement:
                            if is_json:
                                out.write(self._serialize_json_message(message).encode("utf-8") + b"\n")
                            else:
                                self._encode_msgpack_record(message, record)
                                out.write(len(record).to_bytes(self._MSGPACK_RECORD_HEADER_BYTES, "big"))
                                out.write(record)
                    _replace_session_file(temporary_path, file_path)
                finally:
                    if temporary_path is not None:
                        temporary_path.unlink(missing_ok=True)

        async with self._session_async_write_lock(file_path):
            await asyncio.to_thread(replace_history)

    def _encode_msgpack_record(self, message: Message, record: bytearray) -> None:
        """Encode ``message`` into ``record`` and reject it if the reader would refuse the record."""
        _DEFAULT_MSGPACK_ENCODER.encode_into(message.to_dict(), record)
        if len(record) > self._MAX_MSGPACK_RECORD_BYTES:
            raise ValueError(
                f"Message encodes to {len(record)} bytes, which exceeds the "
                f"{self._MAX_MSGPACK_RECORD_BYTES}-byte MessagePack history record limit."
            )

    def _read_json_messages(self, file_path: Path) -> list[Message]:
        """Read JSON Lines messages from ``file_path``."""
        messages: list[Message] = []
        with file_path.open(encoding="utf-8") as file_handle:
            for line_number, line in enumerate(file_handle, start=1):
                serialized = line.strip()
                if not serialized:
                    continue
                try:
                    payload = self.loads(serialized)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Failed to deserialize history line {line_number} from '{file_path}'.") from exc
                messages.append(self._parse_message_payload(payload, file_path=file_path, record_number=line_number))
        return messages

    def _read_msgpack_messages(self, file_path: Path) -> list[Message]:
        """Read length-prefixed MessagePack records from ``file_path``."""
        messages: list[Message] = []
        with file_path.open("rb") as file_handle:
            record_number = 0
            while True:
                header = file_handle.read(self._MSGPACK_RECORD_HEADER_BYTES)
                if not header:
                    return messages
                record_number += 1
                if len(header) != self._MSGPACK_RECORD_HEADER_BYTES:
                    raise ValueError(f"History record {record_number} in '{file_path}' has a truncated length header.")
                record_length = int.from_bytes(header, "big")
                if record_length <= 0 or record_length > self._MAX_MSGPACK_RECORD_BYTES:
                    raise ValueError(
                        f"History record {record_number} in '{file_path}' has invalid length {record_length}."
                    )
                serialized = file_handle.read(record_length)
                if len(serialized) != record_length:
                    raise ValueError(f"History record {record_number} in '{file_path}' is truncated.")
                try:
                    payload = _DEFAULT_MSGPACK_DECODER.decode(serialized)
                except msgspec.DecodeError as exc:
                    raise ValueError(
                        f"Failed to deserialize history record {record_number} from '{file_path}'."
                    ) from exc
                messages.append(self._parse_message_payload(payload, file_path=file_path, record_number=record_number))

    @staticmethod
    def _parse_message_payload(payload: Any, *, file_path: Path, record_number: int) -> Message:
        """Validate and reconstruct one stored Message payload."""
        if not isinstance(payload, Mapping):
            raise ValueError(f"History record {record_number} in '{file_path}' did not deserialize to a mapping.")
        try:
            return Message.from_dict(dict(cast(Mapping[str, Any], payload)))
        except ValueError as exc:
            raise ValueError(
                f"History record {record_number} in '{file_path}' is not a valid Message payload."
            ) from exc

    def _serialize_json_message(self, message: Message) -> str:
        """Serialize a message payload to a single JSON Lines record."""
        serialized = self.dumps(message.to_dict())
        if isinstance(serialized, bytes):
            serialized_text = serialized.decode("utf-8")
        elif isinstance(serialized, str):
            serialized_text = serialized
        else:
            raise TypeError("FileHistoryProvider.dumps must return str or bytes.")

        if "\n" in serialized_text or "\r" in serialized_text:
            raise ValueError("FileHistoryProvider.dumps must return single-line JSON for JSON Lines storage.")
        return serialized_text

    def _session_file_path(self, session_id: str | None) -> Path:
        """Resolve the on-disk history file path for a session."""
        file_path = (self._storage_root / f"{self._session_file_stem(session_id)}{self._file_extension}").resolve()
        if not file_path.is_relative_to(self._storage_root):
            raise ValueError(f"Session history path escaped storage directory: {session_id!r}")
        return file_path

    def _session_file_stem(self, session_id: str | None) -> str:
        """Return the filename stem for a session."""
        raw_session_id = session_id or self.DEFAULT_SESSION_FILE_STEM
        return _session_file_stem(raw_session_id, encoded_prefix=self._ENCODED_SESSION_PREFIX)

    def _session_async_write_lock(self, file_path: Path) -> asyncio.Lock:
        """Return the event-loop-local async lock for a session history file."""
        loop = asyncio.get_running_loop()
        locks = self._async_write_locks_by_loop.get(loop)
        if locks is None:
            locks = tuple(asyncio.Lock() for _ in range(self._FILE_LOCK_STRIPE_COUNT))
            self._async_write_locks_by_loop[loop] = locks
        return locks[self._lock_index(file_path)]

    @classmethod
    def _session_write_lock(cls, file_path: Path) -> threading.Lock:
        """Return the process-local thread lock for a session history file."""
        return cls._FILE_WRITE_LOCKS[cls._lock_index(file_path)]

    @classmethod
    def _lock_index(cls, file_path: Path) -> int:
        """Map a session history file to a bounded lock stripe."""
        return hash(file_path) % cls._FILE_LOCK_STRIPE_COUNT

    @classmethod
    def _is_literal_session_file_stem_safe(cls, session_id: str) -> bool:
        """Return whether the session ID can be used directly as a filename stem."""
        return _is_literal_session_file_stem_safe(session_id)
