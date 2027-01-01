# Copyright (c) Microsoft. All rights reserved.

"""Share Invocations identity, wire conversion, and streaming cleanup helpers."""

from __future__ import annotations

import copy
import json
import logging
import math
import sys
import weakref
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from typing import Any, cast

from agent_framework import AgentResponse, AgentResponseUpdate, ChatResponse, ChatResponseUpdate, WorkflowEvent
from agent_framework.observability import OBSERVABILITY_SETTINGS
from agent_framework_foundry_hosting._consent import is_allowed_oauth_consent_link
from agent_framework_foundry_hosting._shared import (
    FoundryRequestScope,
    InvalidHostedRequest,
    _FactoryFailure,  # pyright: ignore[reportPrivateUsage]
    _InputParserFailure,  # pyright: ignore[reportPrivateUsage]
    _InvalidContinuationError,  # pyright: ignore[reportPrivateUsage]
    _InvalidTurnError,  # pyright: ignore[reportPrivateUsage]
    _ParserContractError,  # pyright: ignore[reportPrivateUsage]
    is_agent_session_conflict,
)
from agent_framework_foundry_hosting._workflows_shared import (
    OUTPUT_OMITTED_KEY,
    WorkflowBlockedError,
    WorkflowConflictError,
    _WorkflowScopeError,  # pyright: ignore[reportPrivateUsage]
    encode_wire_date,
)
from anyio import CancelScope
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext, get_request_context
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send


def invocation_partition_key(
    config: AgentConfig,
    *,
    context: FoundryAgentRequestContext | None = None,
    scope: FoundryRequestScope | None = None,
) -> str | tuple[str, str]:
    """Resolve the session key, preserving hosted session/user boundaries."""
    if context is None:
        context = get_request_context()

    if config.is_hosted:
        if not context.user_id:
            raise RuntimeError(
                "The hosted environment is missing user_id in the request context. "
                "Please ensure that the request is coming from a valid Foundry platform service."
            )
        hosted_scope = scope or FoundryRequestScope.from_context(config, context)
        return hosted_scope.session_id, context.user_id

    if not context.session_id:
        raise RuntimeError(
            "The request context is missing session_id. Please ensure that the request is a valid request."
        )
    return context.session_id


def invocation_request_scope(
    config: AgentConfig, request: Request, context: FoundryAgentRequestContext
) -> FoundryRequestScope | None:
    """Resolve hosted identity, requiring a routed query when the platform session is unconfigured."""
    if not config.is_hosted:
        return None
    if not context.user_id:
        raise RuntimeError("The hosted environment is missing user_id in the request context.")

    routed_session_ids = request.query_params.getlist("agent_session_id")
    if len(routed_session_ids) > 1:
        raise RuntimeError("Hosted Invocations requires exactly one agent_session_id query parameter.")
    routed_session_id = routed_session_ids[0] if routed_session_ids else None
    if config.session_id:
        if routed_session_id is not None and routed_session_id != config.session_id:
            raise RuntimeError("The request agent_session_id does not match the platform session ID.")
        return FoundryRequestScope.from_context(config, context)

    if not routed_session_id or routed_session_id != context.session_id:
        raise RuntimeError(
            "Hosted Invocations without FOUNDRY_AGENT_SESSION_ID require an explicit routed "
            "agent_session_id query parameter matching the request context."
        )
    if not context.call_id:
        raise RuntimeError("Foundry hosted requests require a trusted user ID and call ID.")
    return FoundryRequestScope(
        session_id=routed_session_id,
        user_id=context.user_id,
        call_id=context.call_id,
        is_hosted=True,
    )


class _WorkflowOutputError(TypeError):
    """Workflow application data cannot be represented as JSON."""


class _AgentOutputError(RuntimeError):
    """The agent asked the caller for something that this host cannot send. The message is host-authored."""


class _ReplayUnavailableError(RuntimeError):
    """A completed call cannot be replayed, because its output passed the stored output limit."""


class _PreparationError(RuntimeError):
    """The host's setup does not permit this turn.

    The caller gets fixed text, unless ``public`` marks the message as host-authored text for the developer.
    """

    def __init__(self, message: str, *, public: bool = False) -> None:
        super().__init__(message)
        self.public = public


INVALID_JSON_MESSAGE = "The request body is not valid JSON."
SESSION_LOCKED_MESSAGE = "Another request is currently operating on this session. Please retry in a few seconds."
PREPARATION_FAILED_MESSAGE = "Failed to prepare invocation request."


def _validate_workflow_mapping_keys(value: Any, path: str, active: set[int]) -> None:
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, Any], value)
        identifier = id(mapping)
        if identifier in active:
            raise _WorkflowOutputError(f"Workflow output at {path} is not JSON-serializable: circular mapping.")
        active.add(identifier)
        try:
            for index, (key, item) in enumerate(mapping.items()):
                if not isinstance(key, str):
                    raise _WorkflowOutputError(
                        f"Workflow output at {path} is not JSON-serializable: "
                        f"mapping keys must be strings, found {type(key).__name__}."
                    )
                _validate_workflow_mapping_keys(item, f"{path}.value[{index}]", active)
        finally:
            active.remove(identifier)
    elif isinstance(value, (list, tuple)):
        sequence = cast(Sequence[Any], value)
        identifier = id(sequence)
        if identifier in active:
            raise _WorkflowOutputError(f"Workflow output at {path} is not JSON-serializable: circular sequence.")
        active.add(identifier)
        try:
            for index, item in enumerate(sequence):
                _validate_workflow_mapping_keys(item, f"{path}[{index}]", active)
        finally:
            active.remove(identifier)


def _serialize_workflow_object(value: Any, path: str) -> Any:
    """Convert one supported non-JSON object (framework response, model, dataclass, date) to plain data."""
    if isinstance(value, (AgentResponse, AgentResponseUpdate, ChatResponse, ChatResponseUpdate)):
        return value.to_dict(exclude={"continuation_token"})
    if isinstance(value, BaseModel):
        _validate_workflow_mapping_keys(value.model_dump(mode="python"), f"{path}.model", set())
        return value.model_dump(mode="json")
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, (date, datetime)):
        return encode_wire_date(value)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raise _WorkflowOutputError(
        f"Workflow output at {path} is not JSON-serializable: unsupported type {type(value).__name__}."
    )


def _normalize_workflow_json(value: Any, path: str, active: set[int]) -> Any:
    """Recursively validate and normalize workflow output into strict JSON-compatible values."""
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _WorkflowOutputError(f"Workflow output at {path} is not JSON-serializable: number must be finite.")
        return value
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, Any], value)
        identifier = id(mapping)
        if identifier in active:
            raise _WorkflowOutputError(f"Workflow output at {path} is not JSON-serializable: circular mapping.")
        active.add(identifier)
        try:
            result: dict[str, Any] = {}
            for index, (key, item) in enumerate(mapping.items()):
                if not isinstance(key, str):
                    raise _WorkflowOutputError(
                        f"Workflow output at {path} is not JSON-serializable: "
                        f"mapping keys must be strings, found {type(key).__name__}."
                    )
                result[key] = _normalize_workflow_json(item, f"{path}.value[{index}]", active)
            return result
        finally:
            active.remove(identifier)
    if isinstance(value, (list, tuple)):
        sequence = cast(Sequence[Any], value)
        identifier = id(sequence)
        if identifier in active:
            raise _WorkflowOutputError(f"Workflow output at {path} is not JSON-serializable: circular sequence.")
        active.add(identifier)
        try:
            return [_normalize_workflow_json(item, f"{path}[{index}]", active) for index, item in enumerate(sequence)]
        finally:
            active.remove(identifier)
    identifier = id(value)
    if identifier in active:
        raise _WorkflowOutputError(f"Workflow output at {path} is not JSON-serializable: circular serialized value.")
    active.add(identifier)
    try:
        serialized = _serialize_workflow_object(value, path)
        return _normalize_workflow_json(serialized, f"{path}.serialized", active)
    finally:
        active.remove(identifier)


def _workflow_output(value: Any) -> Any:
    """Normalize typed application data without text coercion or skipped values."""
    try:
        normalized = _normalize_workflow_json(value, "$", set())
        return json.loads(json.dumps(normalized, allow_nan=False, ensure_ascii=False).encode("utf-8"))
    except _WorkflowOutputError:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise _WorkflowOutputError(f"Workflow output type {type(value).__name__} is not JSON-serializable.") from exc


def _reject_disallowed_consent_links(value: Any, allowed_origins: frozenset[str] | None) -> None:
    """Fail a frame that would relay an OAuth consent link outside the host's allowlist."""
    if isinstance(value, dict):
        entry = cast(dict[str, Any], value)
        if entry.get("type") == "oauth_consent_request" and not is_allowed_oauth_consent_link(
            entry.get("consent_link"), allowed_origins
        ):
            raise _WorkflowOutputError("Workflow output contains an OAuth consent link outside the allowed origins.")
        for nested in entry.values():
            _reject_disallowed_consent_links(nested, allowed_origins)
    elif isinstance(value, list):
        for nested in cast(list[Any], value):
            _reject_disallowed_consent_links(nested, allowed_origins)


def _workflow_frame(  # pyright: ignore[reportUnusedFunction]
    event: WorkflowEvent[Any],
    allowed_oauth_consent_origins: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    if event.type not in ("output", "request_info"):
        return None
    frame: dict[str, Any] = {"type": event.type, "data": event.data}
    if event.type == "request_info":
        frame["request_id"] = event.request_id
        frame["source_executor_id"] = event.source_executor_id
    else:
        frame["executor_id"] = event.executor_id
    normalized = cast(dict[str, Any], _workflow_output(frame))
    _reject_disallowed_consent_links(normalized, allowed_oauth_consent_origins)
    return normalized


def _workflow_snapshot_frames(  # pyright: ignore[reportUnusedFunction]
    snapshot: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return the frames that a retry of a completed call replays.

    Raises:
        _ReplayUnavailableError: If the call's output passed the stored output limit and no frame was kept.
    """
    if (
        snapshot is None
        or not {"output"} <= set(snapshot) <= {"output", OUTPUT_OMITTED_KEY}
        or not isinstance(snapshot["output"], list)
        or snapshot.get(OUTPUT_OMITTED_KEY, True) is not True
    ):
        raise RuntimeError("The stored Invocations workflow output snapshot is invalid.")
    if OUTPUT_OMITTED_KEY in snapshot and not snapshot["output"]:
        raise _ReplayUnavailableError("The output of this call was not stored.")
    frames: list[dict[str, Any]] = []
    for item in cast(list[Any], snapshot["output"]):
        if not isinstance(item, Mapping):
            raise RuntimeError("The stored Invocations workflow output snapshot is invalid.")
        frame = cast(dict[str, Any], _workflow_output(item))
        if frame.get("type") == "output":
            if set(frame) != {"type", "data", "executor_id"}:
                raise RuntimeError("The stored Invocations workflow output snapshot is invalid.")
        elif frame.get("type") == "request_info":
            if set(frame) != {"type", "data", "request_id", "source_executor_id"}:
                raise RuntimeError("The stored Invocations workflow output snapshot is invalid.")
        else:
            raise RuntimeError("The stored Invocations workflow output snapshot is invalid.")
        frames.append(frame)
    return frames


def _workflow_frame_size(frame: Mapping[str, Any]) -> int:
    return len(json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


_TEXT_UPDATE_TYPES = frozenset({"agent_response_update", "chat_response_update"})
# An update with any other member (a finish reason, a merge mode, a continuation) is stored as its own frame.
_TEXT_UPDATE_KEYS = frozenset({
    "type",
    "contents",
    "role",
    "author_name",
    "agent_id",
    "response_id",
    "message_id",
    "created_at",
    "additional_properties",
})


def _appended_text(frame: Mapping[str, Any]) -> str | None:
    """Return the text of an output frame that only appends plain text to a streamed message, else ``None``."""
    data = frame.get("data")
    if frame.get("type") != "output" or not isinstance(data, dict):
        return None
    update = cast(dict[str, Any], data)
    if (
        update.get("type") not in _TEXT_UPDATE_TYPES
        or not _TEXT_UPDATE_KEYS.issuperset(update)
        or update.get("additional_properties")
    ):
        return None
    contents = update.get("contents")
    if not isinstance(contents, list) or len(cast(list[Any], contents)) != 1:
        return None
    part = cast(list[Any], contents)[0]
    if not isinstance(part, dict):
        return None
    content = cast(dict[str, Any], part)
    text = content.get("text")
    if (
        content.get("type") != "text"
        or not isinstance(text, str)
        # Annotations, a replace merge mode and other members change what the text means.
        or set(content) - {"type", "text", "additional_properties"}
        or content.get("additional_properties")
    ):
        return None
    return text


def _continues_text(earlier: Mapping[str, Any], later: Mapping[str, Any]) -> bool:
    """Whether two text-only update frames belong to one message of one executor."""
    first, second = cast(dict[str, Any], earlier["data"]), cast(dict[str, Any], later["data"])
    return (
        earlier.get("executor_id") == later.get("executor_id")
        and {key: value for key, value in first.items() if key != "contents"}
        == {key: value for key, value in second.items() if key != "contents"}
        and set(first["contents"][0]) == set(second["contents"][0])
    )


class _WorkflowFrameBuffer:  # pyright: ignore[reportUnusedClass]
    """Hold the frames of one turn within a byte limit.

    Adjacent frames that only append plain text to one message are held as one frame, so a long streamed
    answer is one frame and not one frame for each model update. The size is the UTF-8 size of the held frames.
    """

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._frames: list[dict[str, Any]] = []
        self._text_parts: list[str] | None = None
        self._size = 0
        self.exceeded = False

    def add(self, frame: dict[str, Any]) -> bool:
        """Hold one frame. Past the limit, drop every held frame and return ``False`` from then on."""
        if self.exceeded:
            return False
        text = _appended_text(frame)
        if text is not None and self._text_parts is not None and _continues_text(self._frames[-1], frame):
            if text:
                self._text_parts.append(text)
                # JSON escapes each character on its own, so the merged frame grows by the escaped text.
                self._size += len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2
        else:
            self._seal()
            # The caller also sends this frame, so a frame that later grows is a copy.
            self._frames.append(copy.deepcopy(frame) if text is not None else frame)
            self._text_parts = None if text is None else [text]
            self._size += _workflow_frame_size(frame)
        if self._size > self._max_bytes:
            self.exceeded = True
            self._frames.clear()
            self._text_parts = None
        return not self.exceeded

    def _seal(self) -> None:
        if self._text_parts is not None and len(self._text_parts) > 1:
            self._frames[-1]["data"]["contents"][0]["text"] = "".join(self._text_parts)
        self._text_parts = None

    def frames(self) -> list[dict[str, Any]]:
        """Return the held frames. Call it once, after the last ``add``."""
        self._seal()
        return self._frames


def _sse(event: str, data: Mapping[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _developer_cause(exc: BaseException) -> BaseException:
    """Return the developer's exception behind a host wrapper, so that a log names the real failure."""
    if isinstance(exc, (_PreparationError, _FactoryFailure)) and exc.__cause__ is not None:
        return exc.__cause__
    return exc


def log_invocation_failure(logger: logging.Logger, message: str) -> None:
    """Log the exception being handled; include its text and traceback only with sensitive data enabled.

    A host wrapper around a developer's exception is logged as that exception, so the log names the real failure.
    """
    exc = sys.exc_info()[1]
    if exc is not None:
        exc = _developer_cause(exc)
    logger.error(
        "%s (error_type=%s).",
        message,
        type(exc).__name__,
        exc_info=exc if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED else None,
        stacklevel=2,
    )


def invocation_error(message: str, status: int, code: str) -> dict[str, Any]:
    """Build the error object that every Invocations failure carries, in a JSON body or an SSE event."""
    return {"message": message, "code": code, "status": status}


def invocation_error_response(message: str, status: int, code: str) -> JSONResponse:
    """Build a non-streaming error in the AgentServer SDK's own ``{"error": {...}}`` envelope."""
    return JSONResponse({"error": invocation_error(message, status, code)}, status_code=status)


def session_locked_response() -> JSONResponse:
    """Reject a request for a session that has a turn running in this process.

    The status and the code are the ones of the OpenAI service for a busy conversation, which the Responses
    hosts also return. The request did not run, so the caller can send it again.
    """
    return invocation_error_response(SESSION_LOCKED_MESSAGE, 400, "conversation_locked")


def invocation_error_event(message: str, status: int, code: str) -> str:
    """Build the SSE ``error`` event for a failure after the stream started."""
    return _sse("error", invocation_error(message, status, code))


def preparation_failure(exc: BaseException, *, turn_code: str) -> tuple[str, int, str] | None:
    """Classify a failure from parsing, a factory, or turn validation; ``None`` means another failure.

    Only ``InvalidHostedRequest`` and host-authored texts reach the caller. A JSON decoding error from a
    parser is the caller's malformed body, because an Invocations parser reads the raw body itself.
    """
    if isinstance(exc, _InputParserFailure):
        if isinstance(exc.__cause__, (json.JSONDecodeError, UnicodeDecodeError)):
            return INVALID_JSON_MESSAGE, 400, "invalid_request"
        return PREPARATION_FAILED_MESSAGE, 500, "request_preparation_failed"
    if isinstance(exc, _FactoryFailure):
        return PREPARATION_FAILED_MESSAGE, 500, "request_preparation_failed"
    if isinstance(exc, _PreparationError):
        return str(exc) if exc.public else PREPARATION_FAILED_MESSAGE, 500, "request_preparation_failed"
    if isinstance(exc, _ParserContractError):
        return str(exc), 500, "request_preparation_failed"
    if isinstance(exc, _InvalidContinuationError):
        return str(exc), 409, turn_code
    if isinstance(exc, _InvalidTurnError):
        return str(exc), 400, turn_code
    if isinstance(exc, InvalidHostedRequest):
        return str(exc), 400, "invalid_request"
    return None


def log_preparation_failure(logger: logging.Logger, exc: BaseException, status: int) -> None:
    """Log a failed preparation; a caller error is expected traffic and is not logged as an error."""
    if status < 500:
        return
    if isinstance(exc, _InputParserFailure):
        logger.error(
            "Invocations input parser failed (error_type=%s).",
            type(exc.__cause__).__name__ if exc.__cause__ is not None else "unknown",
            stacklevel=2,
        )
        return
    cause = _developer_cause(exc)
    logger.error(
        "Failed to prepare Invocations request (error_type=%s).",
        type(cause).__name__,
        exc_info=cause if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED else None,
        stacklevel=2,
    )


def _invocation_failure(  # pyright: ignore[reportUnusedFunction]
    exc: Exception,
) -> tuple[str, int, str]:
    # Classify a wrapped developer exception first, so that its cause chain cannot select a caller-visible code.
    known = preparation_failure(exc, turn_code="invalid_agent_turn")
    if known is not None:
        return known
    if isinstance(exc, _AgentOutputError):
        return str(exc), 500, "invalid_agent_output"
    if is_agent_session_conflict(exc):
        return "Another request advanced this agent session; reload before retrying.", 409, "session_conflict"
    return "Agent invocation failed.", 500, "invocation_failed"


def _workflow_failure(  # pyright: ignore[reportUnusedFunction]
    exc: Exception,
) -> tuple[str, int, str]:
    if isinstance(exc, _WorkflowOutputError):
        return str(exc), 500, "invalid_workflow_output"
    if isinstance(exc, _ReplayUnavailableError):
        message = (
            "This call completed, but its output was larger than max_stored_output_bytes and was not stored. "
            "Do not send the call again; continue with the next turn."
        )
        return message, 409, "replay_unavailable"
    # Classify a wrapped developer exception first, so that its cause chain cannot select a caller-visible code.
    known = preparation_failure(exc, turn_code="invalid_workflow_turn")
    if known is not None:
        return known
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, WorkflowBlockedError):
            return (
                "This workflow turn was interrupted or failed; start a new Foundry sandbox.",
                409,
                "workflow_blocked",
            )
        if isinstance(cause, WorkflowConflictError):
            return str(cause), 409, "workflow_conflict"
        cause = cause.__cause__
    if is_agent_session_conflict(exc):
        return "Another request advanced this workflow; reload before retrying.", 409, "workflow_conflict"
    if isinstance(exc, _WorkflowScopeError):
        return "Workflow state is not available in this trusted scope.", 403, "workflow_scope"
    return "Workflow invocation failed.", 500, "workflow_invocation_failed"


class _InvocationStreamingResponse(StreamingResponse):
    def __init__(self, content: AsyncGenerator[str], *, on_close: Callable[[], None] | None = None) -> None:
        super().__init__(
            content,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
        self._content = content
        self._on_close = on_close
        if on_close is not None:
            # A generator that never starts runs no ``finally``, and a response that is never sent runs no
            # ``__call__``. The session must not stay busy in either case.
            weakref.finalize(self, on_close)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # The SDK may wrap the iterator in a keep-alive pump; join it before closing its source.
            try:
                close = getattr(self.body_iterator, "aclose", None)
                if close is not None:
                    await close()
            finally:
                try:
                    if self.body_iterator is not self._content:
                        await self._content.aclose()
                finally:
                    if self._on_close is not None:
                        self._on_close()


class _WorkflowStreamingResponse(_InvocationStreamingResponse):  # pyright: ignore[reportUnusedClass]
    def __init__(
        self, content: AsyncGenerator[str], *, keep_alive: bool, on_close: Callable[[], None] | None = None
    ) -> None:
        super().__init__(content, on_close=on_close)
        self._keep_alive = keep_alive

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            with CancelScope(shield=True):
                if self._keep_alive and self.body_iterator is not self._content:
                    close = getattr(self.body_iterator, "aclose", None)
                    if close is None:
                        raise TypeError("The Invocations SDK stream iterator must support aclose.")
                    await close()
                try:
                    await self._content.aclose()
                finally:
                    # Without the SDK pump, finish its wrapper in the task that created its context tokens.
                    async for _ in self.body_iterator:
                        pass
