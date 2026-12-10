# Copyright (c) Microsoft. All rights reserved.

"""Share request contracts, factory dispatch, and host lifecycle across Foundry hosts."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Hashable,
    Iterable,
    Mapping,
    Sequence,
)
from copy import deepcopy
from dataclasses import dataclass, is_dataclass
from dataclasses import fields as dataclass_fields
from types import MappingProxyType, MemberDescriptorType
from typing import Any, Final, Generic, Literal, TypeAlias, cast
from urllib.parse import urlsplit

from agent_framework import (
    ChatOptions,
    Content,
    Message,
)
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext
from azure.ai.agentserver.core.storage import (
    FoundryStorageConflictError,
    FoundryStoragePreconditionError,
)
from azure.ai.agentserver.responses import ResponseContext, ResponsesServerOptions
from azure.ai.agentserver.responses.models import CreateResponse, Item
from pydantic import BaseModel
from typing_extensions import TypeVar

from . import RESPONSES_ALLOWED_REQUEST_FIELDS

logger = logging.getLogger(__name__)


DEFAULT_ALLOWED_URI_SCHEMES: Final[frozenset[str]] = frozenset({"data", "file", "https"})
_INVALID_URI_CHARACTERS = re.compile(r"[\s\x00-\x1f\x7f]")
_MAX_ATTACHMENT_URI_LENGTH = 8 * 1024

_URI_CONTENT_FIELDS: dict[str, tuple[str, ...]] = {
    "input_image": ("image_url",),
    "input_file": ("file_url", "file_data"),
    "computer_screenshot": ("image_url",),
}


def _validate_uri_scheme_filter(values: Collection[str]) -> frozenset[str]:
    if isinstance(values, str) or not isinstance(values, Collection):
        raise TypeError("allowed_uri_schemes must be a collection of URI scheme strings.")
    if any(
        not isinstance(value, str)
        or not value
        or not (value[0].isascii() and value[0].isalpha())
        or any(not (character.isascii() and (character.isalnum() or character in "+-.")) for character in value[1:])
        for value in values
    ):
        raise ValueError("allowed_uri_schemes must contain valid URI scheme names.")
    return frozenset(value.lower() for value in values)


def _input_uri_error(part: object, allowed_uri_schemes: Collection[str]) -> str | None:
    if not isinstance(part, Mapping):
        return None
    fields = cast(Mapping[str, Any], part)
    part_type = fields.get("type")
    uri_fields = _URI_CONTENT_FIELDS.get(part_type) if isinstance(part_type, str) else None
    if uri_fields is None:
        return None

    for field in uri_fields:
        if field not in fields:
            continue
        uri = fields.get(field)
        if not isinstance(uri, str) or not uri:
            return field
        inline_data = uri.startswith("data:")
        if not inline_data and len(uri) > _MAX_ATTACHMENT_URI_LENGTH:
            return field
        if _INVALID_URI_CHARACTERS.search(uri) is not None:
            return field
        if inline_data:
            if "data" not in allowed_uri_schemes:
                return field
            continue
        if field == "file_data":
            return field
        separator = uri.find(":")
        if separator <= 0:
            return field
        scheme = uri[:separator]
        if not (scheme[0].isascii() and scheme[0].isalpha()) or any(
            not (character.isascii() and (character.isalnum() or character in "+-.")) for character in scheme[1:]
        ):
            return field
        scheme = scheme.lower()
        if scheme not in allowed_uri_schemes:
            return field
        if scheme == "data":
            return field
        try:
            parsed_uri = urlsplit(uri)
            hostname = parsed_uri.hostname if scheme == "https" else None
            port = parsed_uri.port if scheme == "https" else None
        except ValueError:
            return field
        if (
            parsed_uri.scheme.lower() != scheme
            or (scheme == "https" and not hostname)
            or (scheme == "https" and port is not None and not 0 <= port <= 65535)
        ):
            return field
    return None


def _filter_input_uri_schemes(
    items: Sequence[Any],
    allowed_uri_schemes: Collection[str] | None,
    *,
    on_disallowed: Literal["raise", "warn"] = "raise",
) -> tuple[list[Any], int]:
    """Validate or remove disallowed attachment references in user message content."""
    if allowed_uri_schemes is None:
        return list(items), 0
    allowed = _validate_uri_scheme_filter(allowed_uri_schemes)
    filtered_items: list[Any] = []
    removed_parts = 0
    removed_messages = 0
    for item in items:
        if not isinstance(item, Mapping):
            filtered_items.append(item)
            continue
        item_mapping = cast(Mapping[str, Any], item)
        if item_mapping.get("type") == "computer_call_output":
            output = item_mapping.get("output")
            invalid_field = _input_uri_error(output, allowed)
            if invalid_field is not None:
                if on_disallowed == "raise":
                    raise InvalidHostedRequest(
                        f"Input contains an invalid or disallowed attachment URI in `{invalid_field}`."
                    )
                removed_parts += 1
                continue
        content = item_mapping.get("content")
        if item_mapping.get("type", "message") != "message" or not isinstance(content, list):
            filtered_items.append(item)
            continue
        parts = cast(list[object], content)
        retained_parts: list[Any] = []
        for part in parts:
            invalid_field = _input_uri_error(part, allowed)
            if invalid_field is None:
                retained_parts.append(part)
                continue
            if on_disallowed == "raise":
                raise InvalidHostedRequest(
                    f"Input contains an invalid or disallowed attachment URI in `{invalid_field}`."
                )
            removed_parts += 1
        if len(retained_parts) == len(parts):
            filtered_items.append(item)
        elif not retained_parts:
            removed_messages += 1
        else:
            filtered_item = dict(item_mapping)
            filtered_item["content"] = retained_parts
            filtered_items.append(filtered_item)
    if removed_parts or removed_messages:
        logger.warning(
            "Responses input URI filtering removed messages=%d, content_items=%d.",
            removed_messages,
            removed_parts,
        )
    return filtered_items, removed_parts


def _workflow_reply_children(value: object) -> list[Any]:
    """Return nested values of every shape workflow reply type coercion can produce."""
    if isinstance(value, type) or inspect.isroutine(value):
        return []

    children: list[Any] = []
    if isinstance(value, Mapping):
        children.extend(cast(Mapping[Any, Any], value).values())
    elif isinstance(value, Collection):
        children.extend(cast(Collection[Any], value))
    if is_dataclass(cast(object, value)):
        children.extend(getattr(cast(object, value), field.name, None) for field in dataclass_fields(cast(Any, value)))
    if isinstance(value, BaseModel):
        children.extend(value.__dict__.values())
        children.extend((value.model_extra or {}).values())
    # Other coerced objects can store state in __dict__ or in slots.
    state = getattr(cast(object, value), "__dict__", None)
    if isinstance(state, Mapping):
        children.extend(cast(Mapping[str, Any], state).values())
    value_type = type(cast(object, value))
    for owner in value_type.__mro__:
        slot_names = owner.__dict__.get("__slots__", ())
        if isinstance(slot_names, str):
            slot_names = (slot_names,)
        for slot_name in cast(Iterable[str], slot_names):
            if slot_name in ("__dict__", "__weakref__"):
                continue
            descriptor_name = slot_name
            if slot_name.startswith("__") and not slot_name.endswith("__"):
                descriptor_name = f"_{owner.__name__.lstrip('_')}{slot_name}"
            descriptor = owner.__dict__.get(descriptor_name)
            if isinstance(descriptor, MemberDescriptorType):
                try:
                    children.append(descriptor.__get__(cast(object, value), value_type))
                except AttributeError:
                    continue
    return children


def _validate_workflow_reply_uri_schemes(  # pyright: ignore[reportUnusedFunction]
    replies: Sequence[Any], allowed_uri_schemes: Collection[str] | None
) -> None:
    """Validate coerced Content attachments, not application mappings or tool-result data."""
    if allowed_uri_schemes is None:
        return
    allowed = _validate_uri_scheme_filter(allowed_uri_schemes)
    remaining = list(replies)
    visited: set[int] = set()
    while remaining:
        reply = remaining.pop()
        if reply is None or isinstance(reply, (str, bytes, bytearray, int, float, bool)) or id(reply) in visited:
            continue
        visited.add(id(reply))
        if isinstance(reply, Message):
            remaining.extend(reply.contents)
            continue
        if not isinstance(reply, Content):
            # Only typed Content/Message is validated; plain application fields are traversed, not checked.
            remaining.extend(_workflow_reply_children(reply))
            continue
        if reply.type in ("uri", "data"):
            invalid_field = _input_uri_error({"type": "input_image", "image_url": reply.uri}, allowed)
            if invalid_field is not None:
                raise InvalidHostedRequest(
                    "A typed content workflow reply contains an invalid or disallowed attachment URI."
                )
        remaining.extend([
            reply.screenshot,
            reply.function_call,
            reply.items,
            reply.inputs,
            reply.outputs,
            reply.output,
        ])


RequestT = TypeVar("RequestT")


AgentRequestT = TypeVar("AgentRequestT", contravariant=True)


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


def validate_sse_keep_alive_interval(value: int | None) -> None:
    """Validate an explicit heartbeat interval without replacing SDK environment resolution."""
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("sse_keep_alive_interval_seconds must be an integer or None.")
        if value <= 0:
            raise ValueError("sse_keep_alive_interval_seconds must be positive when supplied.")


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


class _InvalidTurnError(InvalidHostedRequest):  # pyright: ignore[reportUnusedClass]
    """The turn has a type or an option that this host cannot run. The caller must change the request."""


class _InvalidContinuationError(InvalidHostedRequest):  # pyright: ignore[reportUnusedClass]
    """The turn does not fit the stored state. The caller can reload that state and send a fitting turn."""


class _InputParserFailure(Exception):  # pyright: ignore[reportUnusedClass]
    """A developer parser failed before returning a hosted request."""


class _ParserContractError(TypeError):  # pyright: ignore[reportUnusedClass]
    """A developer parser broke the host contract. The message is host-authored and safe to return."""


class _FactoryFailure(Exception):  # pyright: ignore[reportUnusedClass]
    """A developer factory raised an exception other than InvalidHostedRequest.

    The wrapper keeps the exception's type from selecting a caller-visible code; the host logs the cause.
    """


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
        self._workflow_responses: Callable[[Collection[str] | None], dict[str, Any]] | None = None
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
        allowed_uri_schemes: Collection[str] | None = DEFAULT_ALLOWED_URI_SCHEMES,
        on_disallowed: Literal["raise", "warn"] = "raise",
    ) -> list[Message]:
        """Convert current input to messages, excluding native approval controls.

        Agent hosts validate and restore approval controls independently. Native
        workflow parsers should use ``get_workflow_responses`` for pending replies.

        ``allowed_roles`` and ``allowed_content_types`` filter converted messages and
        their content. Disallowed input raises ``InvalidHostedRequest`` by default.
        With ``on_disallowed="warn"``, it is removed and a warning reports only counts.
        ``allowed_uri_schemes`` defaults to ``https``, ``data``, and ``file``. Set an
        application-specific scheme collection to accept other attachment references;
        explicitly pass ``None`` to disable URI filtering for trusted callers.
        """
        if on_disallowed not in ("raise", "warn"):
            raise ValueError("on_disallowed must be 'raise' or 'warn'.")

        role_filter = self._validate_filter(allowed_roles, "allowed_roles")
        content_filter = self._validate_filter(allowed_content_types, "allowed_content_types")
        from ._responses_shared import _items_to_messages  # pyright: ignore[reportPrivateUsage]

        items, _ = _filter_input_uri_schemes(
            self.get_input_items(),
            allowed_uri_schemes,
            on_disallowed=on_disallowed,
        )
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

    def get_workflow_responses(
        self, *, allowed_uri_schemes: Collection[str] | None = DEFAULT_ALLOWED_URI_SCHEMES
    ) -> dict[str, Any]:
        """Decode replies against this turn's exact scoped workflow checkpoint.

        Use this explicitly in ``parse_input`` to resume a native workflow.
        Unknown, duplicate, stale, and incomplete reply batches are rejected before
        the host claims the workflow or executes any response handler. Typed attachment
        replies accept ``https``, ``data``, and ``file`` schemes by default; pass an
        application-specific collection to change that policy, or ``None`` to disable
        URI filtering for trusted callers.
        """
        if self._workflow_responses is None:
            raise RuntimeError("Workflow replies require a native workflow host and a pending stored checkpoint.")
        return self._workflow_responses(allowed_uri_schemes)

    def _set_workflow_responses(self, loader: Callable[[Collection[str] | None], dict[str, Any]]) -> None:
        self._workflow_responses = loader


_RequestCallStyle: TypeAlias = Literal["keyword", "positional"]


def _request_call_style(  # pyright: ignore[reportUnusedFunction]
    factory: Callable[..., object], kind: str
) -> _RequestCallStyle:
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
        except TypeError as exc:
            raise TypeError(message) from exc
        return "keyword"
    first = next(iter(signature.parameters.values()), None)
    if named is not None and named.kind is inspect.Parameter.POSITIONAL_ONLY and first is not named:
        raise TypeError(message)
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


def _call_factory(  # pyright: ignore[reportUnusedFunction]
    factory: Callable[..., Any], request: object, style: _RequestCallStyle
) -> Any:
    """Call a validated factory once; a factory exception is never retried with the other call form."""
    return factory(request=request) if style == "keyword" else factory(request)


StoreT = TypeVar("StoreT")


def _store_scope(  # pyright: ignore[reportUnusedFunction]
    config: AgentConfig, platform_context: FoundryAgentRequestContext
) -> FoundryRequestScope | None:
    if not config.is_hosted:
        return None
    return FoundryRequestScope.from_context(config, platform_context)


def _store_name(  # pyright: ignore[reportUnusedFunction]
    root: str, scope: FoundryRequestScope | None, context_id: str | None = None
) -> str:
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
