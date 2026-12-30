# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import contextvars
import copy
import hashlib
import inspect
import json
import logging
import struct
import sys
import threading
import typing
import warnings
import weakref
from collections import Counter, deque
from collections.abc import (
    AsyncIterable,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from datetime import time as datetime_time
from decimal import Decimal
from functools import cache, partial, wraps
from time import perf_counter, time, time_ns
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Generic,
    Literal,
    TypeAlias,
    TypedDict,
    cast,
    get_args,
    get_origin,
    overload,
)
from uuid import UUID, uuid4

from opentelemetry import trace
from opentelemetry.metrics import Histogram, NoOpHistogram
from opentelemetry.util.types import AttributeValue
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, create_model
from pydantic_core import to_jsonable_python

from ._serialization import SerializationMixin
from .exceptions import ResponseInvalidatedException, ToolException, UserInputRequiredException
from .observability import (
    OPERATION_DURATION_BUCKET_BOUNDARIES,
    OtelAttr,
    capture_exception,
    get_function_span,
    get_function_span_attributes,
    get_meter,
)

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover
if sys.version_info >= (3, 12):
    from typing import override  # pragma: no cover
else:
    from typing_extensions import override  # pragma: no cover


if TYPE_CHECKING:
    from ._clients import SupportsChatGetResponse
    from ._compaction import CompactionStrategy, TokenizerProtocol
    from ._mcp import MCPTool
    from ._middleware import (
        ChatAndFunctionMiddlewareTypes,
        FunctionInvocationContext,
        FunctionMiddlewarePipeline,
        FunctionMiddlewareTypes,
        MiddlewareTypes,
    )
    from ._sessions import AgentSession
    from ._types import (
        ChatOptions,
        ChatResponse,
        ChatResponseUpdate,
        Content,
        Message,
        ResponseStream,
        UsageDetails,
    )

else:
    MCPTool = Any  # type: ignore[assignment,misc]


logger = logging.getLogger("agent_framework")


def _generate_function_call_occurrence_id() -> str:
    """Generate an Agent Framework identity for one function-call occurrence."""
    return f"af-call-{uuid4().hex}"


DEFAULT_MAX_ITERATIONS: Final[int] = 40
DEFAULT_MAX_CONSECUTIVE_ERRORS_PER_REQUEST: Final[int] = 3
SHELL_TOOL_KIND_VALUE: Final[str] = "shell"
_LOCAL_TOOL_RESULT_KEY: Final[str] = "agent_framework.local_tool_result"
_TOOL_APPROVAL_STATE_KEY: Final[str] = "tool_approval"
_APPROVAL_SESSION_IS_AUTHORITATIVE_KEY: Final[str] = "_approval_session_is_authoritative"
_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY: Final[str] = "_parent_tool_approval_source_ids"
_PARENT_SERVICE_SESSION_STATE_KEYS_CONTEXT_KEY: Final[str] = "_parent_service_session_state_keys"
_PENDING_FUNCTION_SETTLEMENT_STATE_KEY: Final[str] = "_pending_function_settlement"
_FUNCTION_RUN_INPUT_MESSAGES_CONTEXT_KEY: Final[str] = "_function_run_input_messages"
_FUNCTION_RECOVERY_ENABLED_CONTEXT_KEY: Final[str] = "_function_recovery_enabled"


def _load_pending_function_settlement(session: AgentSession | None) -> dict[str, Any] | None:
    """Return a validated pending function-settlement record from the session."""
    if session is None:
        return None
    raw_record = session.state.get(_PENDING_FUNCTION_SETTLEMENT_STATE_KEY)
    if raw_record is None:
        return None
    record = cast(dict[str, Any], raw_record) if isinstance(raw_record, dict) else {}
    runs = record.get("runs")
    if (
        not isinstance(runs, list)
        or not runs
        or not all(
            isinstance(run, dict)
            and isinstance(cast(dict[str, Any], run).get("input_messages"), list)
            and isinstance(cast(dict[str, Any], run).get("messages"), list)
            and isinstance(request_keys := cast(dict[str, Any], run).get("request_keys"), list)
            and all(isinstance(key, str) for key in cast(list[Any], request_keys))
            for run in cast(list[Any], runs)
        )
    ):
        raise RuntimeError("The session contains an invalid pending function-settlement record.")
    return record


def _message_from_state(value: Any) -> Message:
    """Restore a Message from session state, whether it is still serialized or the session codec already rebuilt it."""
    from ._types import Message

    if isinstance(value, Message):
        value = value.to_dict()
    if isinstance(value, Mapping):
        return Message.from_dict(dict(cast(Mapping[str, Any], value)))
    raise RuntimeError("The session contains an invalid message in its pending function-settlement record.")


_TOOL_CONTROL_CONTENT_TYPES: Final[tuple[str, ...]] = ("function_approval_response", "function_result")


def _repeatable_input_key(message: Message, content: Content) -> str | None:
    """Return a comparable digest for plain input content, or ``None`` for content a retry is not matched on.

    A digest keeps user text and payloads out of a second place in the session state.
    """
    if content.type not in ("text", "data", "uri"):
        return None
    fields = {name: value for name, value in content.to_dict().items() if name != "additional_properties"}
    payload = json.dumps([message.role, message.author_name, fields], sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _repeatable_input_keys(messages: Iterable[Message]) -> list[str]:
    """Return the digests of the plain content that a retry of ``messages`` would repeat."""
    return [
        key
        for message in messages
        for content in message.contents
        if (key := _repeatable_input_key(message, content)) is not None
    ]


class _ReplacedRunInput(list["Message"]):
    """Keep provider-processed messages for replay, but match retries against the caller's original input."""

    def __init__(self, messages: Sequence[Message], request_keys: list[str]) -> None:
        super().__init__(messages)
        self.request_keys = request_keys


def _restore_pending_function_settlement_messages(
    record: Mapping[str, Any],
) -> list[Message]:
    """Restore the record's messages in chronological order: each failed run's input, then its transcript.

    A replay phase answers calls that an earlier run already stored, so its transcript starts with their results.
    Providers reject any other message between a call and its result, so input that carries only tool controls
    (approval decisions, Host results) stays ahead of those results and the rest of the input follows them.
    """
    restored: list[Message] = []
    for run in cast(list[Mapping[str, Any]], record["runs"]):
        inputs = [_message_from_state(raw_message) for raw_message in cast(list[Any], run["input_messages"])]
        transcript = [_message_from_state(raw_message) for raw_message in cast(list[Any], run["messages"])]
        replayed = 0
        while replayed < len(transcript) and transcript[replayed].role == "tool":
            replayed += 1
        if not replayed:
            restored.extend([*inputs, *transcript])
            continue
        controls_only = [
            all(content.type in _TOOL_CONTROL_CONTENT_TYPES for content in message.contents) for message in inputs
        ]
        restored.extend(message for message, only in zip(inputs, controls_only, strict=True) if only)
        restored.extend(transcript[:replayed])
        restored.extend(message for message, only in zip(inputs, controls_only, strict=True) if not only)
        restored.extend(transcript[replayed:])
    return restored


def _pending_function_settlement_results_are_present(
    session: AgentSession | None,
    messages: Sequence[Message],
) -> bool:
    """Return whether every retained result is present in the history just persisted."""
    record = _load_pending_function_settlement(session)
    if record is None:
        return False
    expected = [
        content.to_dict()
        for message in _restore_pending_function_settlement_messages(record)
        for content in message.contents
        if content.type == "function_result"
    ]
    if not expected:
        return False
    available = [
        content.to_dict() for message in messages for content in message.contents if content.type == "function_result"
    ]
    for result in expected:
        try:
            available.remove(result)
        except ValueError:
            return False
    return True


def _clear_pending_function_settlement(session: AgentSession | None) -> None:
    """Clear recovery only after its results have reached their history owner."""
    if session is not None:
        session.state.pop(_PENDING_FUNCTION_SETTLEMENT_STATE_KEY, None)


def _commit_pending_function_settlement(session: AgentSession | None) -> None:  # pyright: ignore[reportUnusedFunction]
    """Mark everything recorded so far, and the running request's input, as saved by a per-service-call write.

    The run continues after the write, so a later tool batch can record new results. Those must not bring the input
    back, or a retry would repeat messages that history already holds. The record keeps one empty segment with the
    running request's keys: later results join it without input, and a retry still drops the repeated request. The
    run's end removes the record if no later result joined it.
    """
    record = _load_pending_function_settlement(session)
    if session is None or record is None:
        return
    request_keys = record.get("next_request_keys")
    if request_keys is None:
        request_keys = cast(list[Mapping[str, Any]], record["runs"])[-1]["request_keys"]
    session.state[_PENDING_FUNCTION_SETTLEMENT_STATE_KEY] = {
        "runs": [{"input_messages": [], "request_keys": list(request_keys), "messages": []}],
        "run_inputs_added": True,
    }


def _drop_committed_function_settlement(session: AgentSession | None) -> None:  # pyright: ignore[reportUnusedFunction]
    """Remove a record that holds no results when its run ends; history already holds everything it covered."""
    record = _load_pending_function_settlement(session)
    if session is None or record is None:
        return
    if not any(
        content.type == "function_result"
        for message in _restore_pending_function_settlement_messages(record)
        for content in message.contents
    ):
        _clear_pending_function_settlement(session)


def _filter_pending_settlement_replays(  # pyright: ignore[reportUnusedFunction]
    messages: Sequence[Message], record: Mapping[str, Any]
) -> list[Message]:
    """Remove input that the record already holds, so retrying an interrupted run does not apply it twice.

    A record represents the results it produced and the interrupted run's own input. A verbatim retry therefore
    drops its tool outputs and approval decisions, and each plain message content (text, data, uri) that the most
    recent failed run's request held. Without the second part, a model that sees the request twice may repeat the
    tool call. Only the most recent request is matched: text from an older run that the caller sends again on
    purpose is new input. A caller that replays the whole exchange also sends the calls of the recorded results.
    Those calls are dropped with their results, because the record or the stored history already holds them, and a
    call kept without its result is one the provider rejects.
    """
    recovered_results = [
        content
        for message in _restore_pending_function_settlement_messages(record)
        for content in message.contents
        if content.type == "function_result"
    ]
    recovered_ids = {content.id for content in recovered_results if content.id is not None}
    recovered_call_ids = {content.call_id for content in recovered_results if content.call_id is not None}
    recorded_input = Counter(cast(list[str], cast(list[Mapping[str, Any]], record["runs"])[-1]["request_keys"]))
    filtered: list[Message] = []
    dropped = False
    for message in messages:
        contents: list[Content] = []
        for content in message.contents:
            response_call = content.function_call if content.type == "function_approval_response" else None
            call_id = response_call.call_id if response_call is not None else content.call_id
            occurrence_id = response_call.id if response_call is not None else content.id
            is_replay = content.type in ("function_result", "function_approval_response", "function_call") and (
                occurrence_id in recovered_ids or call_id in recovered_call_ids
            )
            repeat_key = _repeatable_input_key(message, content)
            is_repeat = repeat_key is not None and recorded_input[repeat_key] > 0
            if is_repeat and repeat_key is not None:
                recorded_input[repeat_key] -= 1
            if is_replay or is_repeat:
                dropped = True
            else:
                contents.append(content)
        if contents:
            filtered.append(message if len(contents) == len(message.contents) else copy.copy(message))
            if filtered[-1] is not message:
                filtered[-1].contents = contents
    if dropped:
        logger.info("Ignored replayed input already held by the session's pending function-settlement record.")
    return filtered


def _completed_results_of(failure: BaseException) -> list[tuple[Content, Sequence[Content]]]:
    """Return the completed ``(call, results)`` pairs a fail-closed abort carries; other exceptions carry none."""
    from ._middleware import MiddlewareFailure

    if isinstance(failure, MiddlewareFailure):
        # A subclass may skip MiddlewareFailure.__init__, so the list may not exist yet.
        return getattr(failure, "_completed_function_results", [])
    return []


def _retain_completed_results(failure: BaseException, completed: Iterable[tuple[Content, Sequence[Content]]]) -> None:
    """Attach completed ``(call, results)`` pairs to a fail-closed abort so recovery keeps their real results."""
    from ._middleware import MiddlewareFailure

    if isinstance(failure, MiddlewareFailure):
        vars(failure).setdefault("_completed_function_results", []).extend(completed)


def _record_pending_function_settlement(
    session: AgentSession | None,
    *,
    input_messages: Sequence[Message],
    transcript_messages: Sequence[Message],
) -> None:
    """Persist completed local function results until the enclosing run commits."""
    if session is None or not any(
        content.type == "function_result" for message in transcript_messages for content in message.contents
    ):
        return
    record = _load_pending_function_settlement(session)
    if record is None:
        record = cast(dict[str, Any], {"runs": [], "run_inputs_added": False})
    if not record.get("run_inputs_added") or not record["runs"]:
        # One segment per failed run keeps its input ahead of its own transcript, so a second failure does not
        # reorder the first run's tool exchange behind the second run's input. The segment also remembers the
        # run's whole request, including the part a retry filter dropped, so the next retry matches it in full.
        stashed_keys = record.pop("next_request_keys", None)
        if stashed_keys is None and isinstance(input_messages, _ReplacedRunInput):
            stashed_keys = input_messages.request_keys
        record["runs"].append({
            "input_messages": [message.to_dict() for message in input_messages],
            "request_keys": _repeatable_input_keys(input_messages) if stashed_keys is None else stashed_keys,
            "messages": [],
        })
        record["run_inputs_added"] = True
    record["runs"][-1]["messages"].extend(message.to_dict() for message in transcript_messages)
    # Attached last, so the session never holds a record without a run.
    session.state[_PENDING_FUNCTION_SETTLEMENT_STATE_KEY] = record


def _pair_calls_with_results(
    function_calls: Sequence[Content],
    completed_function_results: Sequence[tuple[Content, Sequence[Content]]],
    *,
    error_result: str,
    error_exception: str,
) -> tuple[list[Content], list[Content]]:
    """Pair every call of an aborted batch with the results that its tool already produced.

    A completed result group belongs to the call it ran for. Match by occurrence id first, then by ``call_id``, so
    repeated call ids stay apart. One group serves one call. A call without a group gets one error result.
    Approval-response wrappers are unwrapped to their underlying call.

    Returns:
        The underlying calls and their results, both in call order.
    """
    from ._types import Content

    unused = [
        (completed_call, results)
        for completed_call, group in completed_function_results
        if (results := [copy.copy(content) for content in group if content.type == "function_result"])
    ]
    calls_with_ids: list[tuple[Content, str]] = []
    for function_call in function_calls:
        call = _underlying_function_call(function_call)
        if call.type == "function_call" and call.call_id is not None:
            calls_with_ids.append((call, call.call_id))
    result_groups: list[list[Content] | None] = [None] * len(calls_with_ids)

    # Reserve every exact occurrence match before the call_id fallback. Otherwise an earlier id-less call could
    # consume a result that belongs to a later call with a known occurrence id.
    for call_index, (call, _) in enumerate(calls_with_ids):
        if call.id is None:
            continue
        slot = next((i for i, (done, _) in enumerate(unused) if done.id == call.id), None)
        if slot is not None:
            result_groups[call_index] = unused.pop(slot)[1]

    for call_index, (call, call_id) in enumerate(calls_with_ids):
        if result_groups[call_index] is not None:
            continue
        slot = next(
            (
                i
                for i, (done, _) in enumerate(unused)
                if done.call_id == call_id and (call.id is None or done.id is None)
            ),
            None,
        )
        if slot is not None:
            result_groups[call_index] = unused.pop(slot)[1]

    results: list[Content] = []
    for (call, call_id), group in zip(calls_with_ids, result_groups, strict=True):
        if group is not None:
            results.extend(group)
        else:
            results.append(
                Content.from_function_result(
                    call_id=call_id,
                    id=call.id,
                    result=error_result,
                    exception=error_exception,
                    additional_properties=call.additional_properties,
                )
            )
    return [call for call, _ in calls_with_ids], results


async def _abort_function_batch(
    failure: BaseException,
    function_calls: Sequence[Content],
    *,
    session: AgentSession | None,
    recovery_input_messages: Sequence[Message],
    recovery_enabled: bool,
    settle: Callable[[Sequence[Content]], Awaitable[None]] | None,
    replay: bool,
    assistant_messages: Sequence[Message] = (),
) -> None:
    """Keep what a fail-closed abort leaves behind, so the session stays usable and the caller can retry.

    Every call of the batch gets the real result that its tool already produced, or one error result. With local
    history, the results go into the session's settlement record. On a service-managed conversation, ``settle`` sends
    them to the service. The caller re-raises ``failure`` afterwards.

    ``replay`` marks the phases that re-run calls from an earlier turn. Their assistant message is already stored,
    and no model request has carried this run's input to the service. Results in that input, such as a Host's answers
    to the other half of a mixed batch, go to the service with the rest, or those calls stay open.
    """
    from ._types import Message

    is_unknown_call = isinstance(failure, _UnknownFunctionCallError)
    calls, results = _pair_calls_with_results(
        function_calls,
        _completed_results_of(failure),
        error_result=(
            f"Error: Tool execution was aborted before a result was produced. {failure.args[0]}"
            if is_unknown_call
            else "Error: Tool execution was aborted by middleware before a result was produced."
        ),
        error_exception="KeyError" if is_unknown_call else "MiddlewareFailure",
    )
    if not calls:
        return
    if recovery_enabled:
        record = [Message(role="tool", contents=results)]
        if not replay:
            assistant_transcript = [copy.copy(message) for message in assistant_messages if message.role == "assistant"]
            if assistant_transcript:
                record[:0] = assistant_transcript
            else:
                record.insert(0, Message(role="assistant", contents=[copy.copy(call) for call in calls]))
        _record_pending_function_settlement(session, input_messages=recovery_input_messages, transcript_messages=record)
    if settle is not None:
        answered = {result.call_id for result in results}
        input_results = [
            content
            for message in (recovery_input_messages if replay else ())
            for content in message.contents
            if content.type == "function_result" and content.call_id not in answered
        ]
        await settle([*input_results, *results])


def _has_authoritative_approval_session(invocation_session: AgentSession | None) -> bool:
    """Return whether approval state belongs to a caller-owned session."""
    return invocation_session is not None


_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY: Final[str] = "already_approved_approval_request_groups"
_APPROVAL_RESPONSES_KEY: Final[str] = "approval_responses"
_FUNCTION_CALL_ORDER_KEY: Final[str] = "function_call_order"
_PENDING_APPROVAL_REQUESTS_KEY: Final[str] = "pending_approval_requests"
_PENDING_MIXED_PAUSE_BATCH_KEY: Final[str] = "pending_mixed_pause_batch"
_DEFERRED_FUNCTION_CALLS_KEY: Final[str] = "deferred_function_calls"
_DEFERRED_BUDGET_STATE_KEY: Final[str] = "deferred_budget_state"
_BUDGET_ELAPSED_SECONDS_KEY: Final[str] = "elapsed_seconds"
_BUDGET_PAUSED_AT_KEY: Final[str] = "paused_at"
_APPROVAL_REQUEST_ID_KEY: Final[str] = "_approval_request_id"
_FUNCTION_INVOCATION_BUDGET_STATE_KEY: Final[str] = "_function_invocation_budget_state"
_FUNCTION_RESULT_CARRIER_CONTEXT_KEY: Final[str] = "_function_result_carrier"
_FUNCTION_RESULT_PAYLOAD_BUDGET_CONTEXT_KEY: Final[str] = "_function_result_payload_budget"
_FUNCTION_RESULT_PAYLOAD_BUDGET_STATE_KEY: Final[str] = "_function_result_payload_budget"
_APPROVED_ARGUMENTS_CONTEXT_KEY: Final[str] = "_approved_function_arguments"
_SECURITY_ARGUMENTS_SNAPSHOT_CONTEXT_KEY: Final[str] = "_security_function_arguments"
_PREPARED_ARGUMENTS_CONTEXT_KEY: Final[str] = "_prepared_function_arguments"
_AUTO_ARGUMENT_PREPARATION_CONTEXT_KEY: Final[str] = "_auto_prepare_function_arguments"
_CLASSIFIED_WITHOUT_APPROVAL_CONTEXT_KEY: Final[str] = "_classified_without_approval"
_CLASSIFIED_WITHOUT_APPROVAL_CONTEXT: Final[contextvars.ContextVar[bool | None]] = contextvars.ContextVar(
    "agent_framework_core_classified_without_approval",
    default=None,
)
_CLASSIFIED_WITHOUT_APPROVAL_FUNCTION_NAME_CONTEXT: Final[contextvars.ContextVar[str | None]] = contextvars.ContextVar(
    "agent_framework_core_classified_without_approval_function_name",
    default=None,
)
_SECURITY_ARGUMENT_MATERIALIZATION_CONTEXT: Final[
    contextvars.ContextVar[tuple[Any, Callable[[Any], None], asyncio.Task[Any] | None] | None]
] = contextvars.ContextVar("agent_framework_core_security_argument_materialization_context", default=None)
_FUNCTION_INVOCATION_LIMIT_FALLBACK_TEXT: Final[str] = (
    "Function invocation limit reached before a final answer could be produced."
)
_USER_VISIBLE_CONTENT_TYPES: Final[set[str]] = {"data", "uri", "error", "hosted_file", "hosted_vector_store"}


@contextmanager
def _suspend_security_argument_materialization() -> Generator[None]:
    """Prevent nested tool calls from inheriting one invocation's materialization capability."""
    token = _SECURITY_ARGUMENT_MATERIALIZATION_CONTEXT.set(None)
    try:
        yield
    finally:
        _SECURITY_ARGUMENT_MATERIALIZATION_CONTEXT.reset(token)


class _FunctionArgumentValidationError(TypeError):
    """An argument-validation failure raised before the function body starts."""

    def __init__(
        self,
        message: str,
        *,
        redacted_message: str | None = None,
        safe_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.redacted_message = redacted_message or message
        self.safe_message = safe_message or "Argument parsing failed."


_VALIDATION_ERROR_PREFIX: Final[str] = "Error: "
_MAX_VALIDATION_DIAGNOSTIC_LENGTH: Final[int] = 512
_MAX_VALIDATION_DIAGNOSTIC_ITEMS: Final[int] = 5
_MAX_VALIDATION_DIAGNOSTIC_NAME_LENGTH: Final[int] = 64

_JSON_SCHEMA_VALIDATION_REASONS: Final[dict[str, str]] = {
    "string": "must be a string",
    "integer": "must be an integer",
    "number": "must be a number",
    "boolean": "must be a boolean",
    "array": "must be an array",
    "object": "must be an object",
    "null": "must be null",
}

_PYDANTIC_VALIDATION_REASONS: Final[dict[str, str]] = {
    "missing": "is required",
    "extra_forbidden": "is not a declared field",
    "string_type": "must be a string",
    "string_sub_type": "must be a string",
    "int_type": "must be an integer",
    "int_parsing": "must be an integer",
    "float_type": "must be a number",
    "float_parsing": "must be a number",
    "bool_type": "must be a boolean",
    "list_type": "must be an array",
    "tuple_type": "must be an array",
    "set_type": "must be an array",
    "frozenset_type": "must be an array",
    "dict_type": "must be an object",
    "model_type": "must be an object",
    "model_attributes_type": "must be an object",
    "literal_error": "must match a declared option",
    "enum": "must match a declared option",
}


def _bounded_validation_name(value: str) -> str:
    """Keep schema-owned names short and single-line in model-visible diagnostics."""
    normalized = " ".join(value.split())
    if len(normalized) > _MAX_VALIDATION_DIAGNOSTIC_NAME_LENGTH:
        return f"{normalized[: _MAX_VALIDATION_DIAGNOSTIC_NAME_LENGTH - 3]}..."
    return normalized


def _format_safe_validation_diagnostic(
    *,
    tool_name: str,
    details: Iterable[str],
) -> str:
    """Bound a diagnostic assembled only from declared names and fixed reasons."""
    safe_tool_name = _bounded_validation_name(tool_name)
    detail_list: list[str] = []
    seen: set[str] = set()
    has_more = False
    for detail in details:
        if detail in seen:
            continue
        if len(detail_list) == _MAX_VALIDATION_DIAGNOSTIC_ITEMS:
            has_more = True
            break
        seen.add(detail)
        detail_list.append(detail)
    summary = "; ".join(detail_list)
    if has_more:
        summary = f"{summary}; and more validation issues"
    if not summary:
        summary = "arguments do not match the declared schema"
    message = f"Argument parsing failed for tool {safe_tool_name}: {summary}."
    message_limit = _MAX_VALIDATION_DIAGNOSTIC_LENGTH - len(_VALIDATION_ERROR_PREFIX)
    if len(message) > message_limit:
        message = f"{message[: message_limit - 3]}..."
    return message


def _format_pydantic_validation_diagnostic(
    *,
    tool_name: str,
    schema: Mapping[str, Any],
    errors: Sequence[Mapping[str, Any]],
) -> str:
    """Summarize Pydantic errors without rendering caller-controlled locations or messages."""
    properties = schema.get("properties")
    declared_fields: Mapping[str, Any] = cast(Mapping[str, Any], properties) if isinstance(properties, Mapping) else {}
    return _format_safe_validation_diagnostic(
        tool_name=tool_name, details=_iter_safe_pydantic_diagnostics(declared_fields, errors)
    )


def _iter_safe_pydantic_diagnostics(
    declared_fields: Mapping[str, Any],
    errors: Iterable[Mapping[str, Any]],
) -> Iterable[str]:
    """Yield safe summaries so the output cap counts distinct issues, not raw errors."""
    for error in errors:
        location: Any = error.get("loc")
        field_name: str | None = None
        top_level_error = False
        if isinstance(location, tuple) and location:
            location_field: Any = cast(Sequence[Any], location)[0]
            if isinstance(location_field, str):
                field_name = location_field
                top_level_error = len(cast(Sequence[Any], location)) == 1
        error_type = error.get("type")
        reason = _PYDANTIC_VALIDATION_REASONS.get(
            error_type if isinstance(error_type, str) else "",
            "does not satisfy the declared constraints",
        )
        if isinstance(field_name, str) and field_name in declared_fields:
            field_schema = declared_fields[field_name]
            is_union = isinstance(field_schema, Mapping) and ("anyOf" in field_schema or "oneOf" in field_schema)
            if top_level_error:
                field_reason = reason
            elif is_union:
                field_reason = "must match one of its declared types"
            else:
                field_reason = "contains nested arguments that do not meet declared constraints"
            yield f"{_bounded_validation_name(field_name)} {field_reason}"
        elif error_type == "extra_forbidden":
            yield "unexpected arguments are not allowed"
        elif error_type == "missing":
            yield "required arguments are missing"
        else:
            yield "arguments do not match the declared schema"


def _format_schema_validation_diagnostic(
    *,
    tool_name: str,
    schema: Mapping[str, Any],
    reason: Literal["missing", "unexpected", "enum", "type"],
    fields: Sequence[str] = (),
) -> str:
    """Summarize schema validation using schema-declared fields and fixed reasons."""
    properties = schema.get("properties")
    declared_fields: Mapping[str, Any] = cast(Mapping[str, Any], properties) if isinstance(properties, Mapping) else {}
    details: Iterable[str]
    if reason == "missing":
        # The validator supplies missing names from `required`, which need not appear in `properties`.
        details = (f"{_bounded_validation_name(field)} is required" for field in fields)
    elif reason == "unexpected":
        details = ["unexpected arguments are not allowed"]
        declared_names = sorted(field for field in declared_fields if isinstance(field, str))
        if declared_names:
            shown_names = declared_names[:_MAX_VALIDATION_DIAGNOSTIC_ITEMS]
            declared_summary = ", ".join(_bounded_validation_name(field) for field in shown_names)
            omitted = len(declared_names) - len(shown_names)
            if omitted:
                declared_summary = f"{declared_summary}, and {omitted} more"
            details.append(f"declared fields: {declared_summary}")
    elif reason == "enum":
        details = (
            f"{_bounded_validation_name(field_name)} must match a declared option"
            for field_name in fields
            if field_name in declared_fields
        )
    else:
        details = []
        for field_name in fields:
            if field_name not in declared_fields:
                continue
            field_schema: Any = declared_fields[field_name]
            schema_type: Any = None
            if isinstance(field_schema, Mapping):
                schema_type = cast(Mapping[str, Any], field_schema).get("type")
            if isinstance(schema_type, str):
                type_reason = _JSON_SCHEMA_VALIDATION_REASONS.get(schema_type, "must match its declared type")
            elif isinstance(schema_type, list):
                type_reason = "must match one of its declared types"
            else:
                type_reason = "must match its declared type"
            details.append(f"{_bounded_validation_name(field_name)} {type_reason}")
    return _format_safe_validation_diagnostic(tool_name=tool_name, details=details)


class _UnknownFunctionCallError(KeyError):
    """A configured fatal unknown function call."""


class _FunctionArgumentsChangedAfterApproval(Exception):
    """Signal that middleware changed an approval-bound invocation."""

    def __init__(self, arguments: Mapping[str, Any]) -> None:
        super().__init__("Function arguments changed after approval.")
        self.arguments = dict(arguments)


@dataclass(frozen=True)
class _OpaqueArgumentToken:
    """Identity token that is unsuitable for approval or security authority."""

    value_type_name: str
    identity: int


@cache
def _pydantic_tzinfo_type() -> type:
    """Return the fixed-offset time zone type pydantic parses UTC offsets into."""
    # pydantic-core only exports this type from 2.10, so take it from a parsed value.
    return type(TypeAdapter(datetime).validate_python("2000-01-01T00:00:00Z").tzinfo)


def _timedelta_token(value: timedelta) -> tuple[Any, ...]:
    return (timedelta, value.days, value.seconds, value.microseconds)


def _time_zone_token(zone: tzinfo | None) -> tuple[Any, ...] | None:
    """Return a token for no time zone or a fixed-offset one, or None for any other time zone."""
    if zone is None:
        return (None,)
    if type(zone) is timezone:
        # A timezone holds its offset and, when one was given, its name (repr() shows it).
        offset, *name = cast(Any, zone).__getinitargs__()
        if type(offset) is timedelta and all(type(part) is str for part in name):
            return (timezone, _timedelta_token(offset), *name)
        return None
    if type(zone) is _pydantic_tzinfo_type():
        # pydantic's time zone holds only its offset.
        return (type(zone), _timedelta_token(cast(timedelta, zone.utcoffset(None))))
    return None


def _immutable_scalar_token(value: Any) -> tuple[Any, ...] | None:
    """Return a token for an immutable value an input model produces, or None for any other value.

    These are the values an input model converts JSON arguments to (for example
    "2026-01-02" -> date). Only the exact types are trusted, because a subclass can add
    mutable state. A token lists every field of the value that a tool can observe, so two
    values share a token only when a tool cannot tell them apart. Neither ``==`` nor
    ``str()`` does that: Decimal("1.0") equals Decimal("1.00"), equal instants in different
    time zones compare equal, and ``str()`` leaves out a datetime's ``fold``, a UUID's
    ``is_safe`` and a time zone's name.
    """
    value_type = cast(type[object], type(value))
    if value_type is date:
        return (date, value.year, value.month, value.day)
    if value_type is datetime or value_type is datetime_time:
        zone = _time_zone_token(value.tzinfo)
        if zone is None:
            return None
        date_fields = (value.year, value.month, value.day) if value_type is datetime else ()
        return (value_type, *date_fields, value.hour, value.minute, value.second, value.microsecond, value.fold, zone)
    if value_type is timedelta:
        return _timedelta_token(value)
    if value_type is Decimal:
        return (Decimal, value.as_tuple())
    if value_type is UUID:
        return (UUID, value.int, value.is_safe)
    return None


def _unordered_token(tokens: Iterable[Any]) -> frozenset[tuple[Any, int]]:
    """Return an order-free token that keeps how many items share each token.

    A plain frozenset would merge distinct items that share a token: a set or dict can hold
    several NaNs, because NaN is not equal to itself, and every NaN gets the same token.
    """
    return frozenset(Counter(tokens).items())


def _argument_comparison_token(value: Any) -> Any:
    """Build an immutable, type-aware token without copying argument objects."""
    if isinstance(value, BaseModel):
        return _argument_comparison_token(value.model_dump(exclude_unset=True))
    if isinstance(value, dict):
        return (
            "dict",
            _unordered_token(
                (_argument_comparison_token(key), _argument_comparison_token(item))
                for key, item in cast(dict[Any, Any], value).items()
            ),
        )
    if isinstance(value, list):
        return ("list", tuple(_argument_comparison_token(item) for item in cast(list[Any], value)))
    if isinstance(value, tuple):
        return ("tuple", tuple(_argument_comparison_token(item) for item in cast(tuple[Any, ...], value)))
    if isinstance(value, frozenset):
        return ("frozenset", _unordered_token(_argument_comparison_token(item) for item in cast(frozenset[Any], value)))
    if isinstance(value, set):
        return ("set", _unordered_token(_argument_comparison_token(item) for item in cast(set[Any], value)))
    if isinstance(value, float):
        return ("float", struct.pack("!d", value))
    if value is None or isinstance(value, bool | int | str | bytes):
        return (type(value), value)
    scalar_token = _immutable_scalar_token(value)
    if scalar_token is not None:
        return scalar_token
    value_type = cast(type[object], type(value))
    return _OpaqueArgumentToken(f"{value_type.__module__}.{value_type.__qualname__}", id(value))


def _contains_opaque_argument_token(token: Any) -> bool:
    """Return whether a comparison token contains identity-only values."""
    if isinstance(token, _OpaqueArgumentToken):
        return True
    if isinstance(token, tuple | frozenset):
        return any(_contains_opaque_argument_token(item) for item in cast(Iterable[Any], token))
    return False


def _argument_authority_token(value: Any, *, boundary: str) -> Any:
    """Build an argument token that is safe to use as authority."""
    token = _argument_comparison_token(value)
    if _contains_opaque_argument_token(token):
        from ._middleware import MiddlewareFailure

        raise MiddlewareFailure(
            f"Cannot safely bind {boundary} to opaque mutable function arguments. "
            "Use JSON-native values or an immutable Pydantic representation."
        )
    return token


@dataclass(frozen=True)
class _PreparedArgumentsState:
    """Exact prepared arguments and their immutable comparison token."""

    arguments: dict[str, Any]
    token: Any


ApprovalMode: TypeAlias = Literal["always_require", "never_require"]
ChatClientT = TypeVar("ChatClientT", bound="SupportsChatGetResponse[Any]")
ResponseModelBoundT = TypeVar("ResponseModelBoundT", bound=BaseModel)


@dataclass
class _FunctionResultCarrier:
    """Host-only properties retained independently of model-facing tool output."""

    additional_properties: dict[str, Any]
    item_additional_properties: dict[str, Any]
    private_metadata: dict[str, Any] = field(default_factory=dict[str, Any])
    result_adapter: _FunctionResultAdapter | None = None
    error_result_finalizer: Callable[[], None] | None = None
    exclusive_outer_keys: frozenset[str] = frozenset()
    exclusive_item_keys: frozenset[str] = frozenset()
    result_already_parsed: bool = False


class _FunctionResultAdapter(typing.Protocol):
    """Private operation-scoped result hook for integration-owned metadata."""

    def postprocess(
        self,
        contents: list[Content],
        context: FunctionInvocationContext,
        function: FunctionTool,
    ) -> list[Content]:
        raise NotImplementedError

    def handle_error(
        self,
        context: FunctionInvocationContext,
        function: FunctionTool,
    ) -> None:
        pass


class _FunctionResultPostprocessor(typing.Protocol):
    """Private final-result hook that cannot be replaced by a user parser."""

    def before_invoke(
        self,
        context: FunctionInvocationContext | None,
        function: FunctionTool,
    ) -> None:
        pass

    def postprocess(
        self,
        contents: list[Content],
        context: FunctionInvocationContext | None,
        function: FunctionTool,
    ) -> list[Content]:
        raise NotImplementedError

    def postprocess_raw(
        self,
        result: Any,
        context: FunctionInvocationContext | None,
        function: FunctionTool,
    ) -> Any:
        pass

    def handle_error(
        self,
        context: FunctionInvocationContext | None,
        function: FunctionTool,
    ) -> None:
        pass


class _FunctionResultPayloadBudget:
    """Bound retained Host payloads across one function-invocation request."""

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        self._state = state if state is not None else {}
        self._state["limit_bytes"] = self._normalize_counter(self._state.get("limit_bytes"))
        self._state["retained_bytes"] = self._normalize_counter(self._state.get("retained_bytes"))

    @staticmethod
    def _normalize_counter(value: Any) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    @property
    def limit_bytes(self) -> int:
        return cast(int, self._state["limit_bytes"])

    @property
    def retained_bytes(self) -> int:
        return cast(int, self._state["retained_bytes"])

    def remaining(self, per_result_limit: int | None) -> int | None:
        if per_result_limit is None:
            return None
        self._state["limit_bytes"] = max(self.limit_bytes, per_result_limit)
        return max(self.limit_bytes - self.retained_bytes, 0)

    def reserve(self, size_bytes: int, per_result_limit: int | None) -> bool:
        if per_result_limit is None:
            return True
        remaining = self.remaining(per_result_limit)
        if remaining is None or size_bytes > remaining:
            return False
        self._state["retained_bytes"] = self.retained_bytes + size_bytes
        return True


class _SkipParsingSentinel:
    """Sentinel signaling that :meth:`FunctionTool.invoke` should return the raw value.

    When passed as ``result_parser`` to :class:`FunctionTool` (or the ``@tool`` decorator),
    the default :meth:`FunctionTool.parse_result` is bypassed and the wrapped function's
    return value is returned unchanged from :meth:`FunctionTool.invoke`. Callers may also
    request the raw value on a per-call basis by passing ``skip_parsing=True`` to
    :meth:`FunctionTool.invoke`.

    Raw invocation bypasses operation-scoped adapters that depend on normalized
    ``Content`` items. Scalar values therefore do not gain per-item security labels.
    A tool's private final-result hook may still process raw values it explicitly
    supports, such as an existing ``list[Content]``.

    Use the module-level ``SKIP_PARSING`` singleton — do not instantiate this class.
    """

    _instance: ClassVar[_SkipParsingSentinel | None] = None

    def __new__(cls) -> _SkipParsingSentinel:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "SKIP_PARSING"


SKIP_PARSING: Final[_SkipParsingSentinel] = _SkipParsingSentinel()
"""Sentinel for ``FunctionTool(result_parser=...)`` meaning "do not parse the result"."""

# region Helpers


def _get_tool_name(tool: Any) -> str | None:
    """Extract a tool name from a tool object or dict tool definition."""
    if isinstance(tool, Mapping):
        if tool.get("type") == "function":  # type: ignore
            name = tool.get("name")  # type: ignore
            if isinstance(name, str):
                return name

        func = tool.get("function", None)  # type: ignore
        if func and isinstance(func, Mapping):
            name = func.get("name")  # type: ignore
            return name if isinstance(name, str) else None

        return None

    name = getattr(tool, "name", None)
    return name if isinstance(name, str) else None


def _parse_inputs(  # pyright: ignore[reportUnusedFunction]
    inputs: Content | dict[str, Any] | str | list[Content | dict[str, Any] | str] | None,
) -> list[Content]:
    """Parse the inputs for a tool, ensuring they are of type Content.

    Args:
        inputs: The inputs to parse. Can be a single item or list of Content, dicts, or strings.

    Returns:
        A list of Content objects.

    Raises:
        ValueError: If an unsupported input type is encountered.
        TypeError: If the input type is not supported.
    """
    if inputs is None:
        return []

    from ._types import Content

    parsed_inputs: list[Content] = []
    if not isinstance(inputs, list):
        inputs = [inputs]
    for input_item in inputs:
        if isinstance(input_item, str):
            # If it's a string, we assume it's a URI or similar identifier.
            # Convert it to a UriContent or similar type as needed.
            parsed_inputs.append(Content.from_uri(uri=input_item, media_type="text/plain"))
        elif isinstance(input_item, dict):
            # If it's a dict, we assume it contains properties for a specific content type.
            # we check if the required keys are present to determine the type.
            # for instance, if it has "uri" and "media_type", we treat it as UriContent.
            # if it only has uri and media_type without a specific type indicator, we treat it as DataContent.
            # etc.
            if "uri" in input_item:
                # Use Content.from_uri for proper URI content, DataContent for backwards compatibility
                parsed_inputs.append(Content.from_uri(**input_item))
            elif "file_id" in input_item:
                parsed_inputs.append(Content.from_hosted_file(**input_item))
            elif "vector_store_id" in input_item:
                parsed_inputs.append(Content.from_hosted_vector_store(**input_item))
            elif "data" in input_item:
                # DataContent helper handles both uri and data parameters
                parsed_inputs.append(Content.from_data(**input_item))
            else:
                raise ValueError(f"Unsupported input type: {input_item}")
        elif isinstance(input_item, Content):
            parsed_inputs.append(input_item)
        else:
            raise TypeError(f"Unsupported input type: {type(input_item).__name__}. Expected Content or dict.")
    return parsed_inputs


# region Tools


def _default_histogram() -> Histogram:
    """Get the default histogram for function invocation duration.

    Returns:
        A Histogram instance for recording function invocation duration,
        or a no-op histogram if observability is disabled.
    """
    from .observability import OBSERVABILITY_SETTINGS  # local import to avoid circulars

    if not OBSERVABILITY_SETTINGS.ENABLED:
        return NoOpHistogram(
            name=OtelAttr.MEASUREMENT_FUNCTION_INVOCATION_DURATION,
            unit=OtelAttr.DURATION_UNIT,
        )
    meter = get_meter()
    try:
        return meter.create_histogram(
            name=OtelAttr.MEASUREMENT_FUNCTION_INVOCATION_DURATION,
            unit=OtelAttr.DURATION_UNIT,
            description="Measures the duration of a function's execution",
            explicit_bucket_boundaries_advisory=OPERATION_DURATION_BUCKET_BOUNDARIES,
        )
    except TypeError:
        return meter.create_histogram(
            name=OtelAttr.MEASUREMENT_FUNCTION_INVOCATION_DURATION,
            unit=OtelAttr.DURATION_UNIT,
            description="Measures the duration of a function's execution",
        )


def _annotation_includes_function_invocation_context(annotation: Any) -> bool:
    """Check whether an annotation resolves to FunctionInvocationContext."""
    from ._middleware import FunctionInvocationContext

    candidates = get_args(annotation) or (annotation,)
    return any(
        candidate is FunctionInvocationContext or candidate == "FunctionInvocationContext" for candidate in candidates
    )


_ToolParameterFormat: TypeAlias = Literal["compact", "json"]
_ToolDescriptionFormat: TypeAlias = _ToolParameterFormat | Mapping[str, _ToolParameterFormat]
_NormalizedToolDescriptionFormat: TypeAlias = _ToolParameterFormat | dict[str, _ToolParameterFormat]
_TOOL_DESCRIPTION_FORMAT_ERROR = "tool_description_format must be 'compact', 'json', or a tool-name mapping."
# model_dump's fallback (str for values JSON mode doesn't know) only exists on newer Pydantic 2 versions.
_MODEL_DUMP_HAS_FALLBACK = "fallback" in inspect.signature(BaseModel.model_dump).parameters


def _normalize_tool_description_format(  # pyright: ignore[reportUnusedFunction]
    value: object,
) -> _NormalizedToolDescriptionFormat:
    """Validate and detach model-facing tool parameter description settings."""
    if isinstance(value, str):
        if value not in ("compact", "json"):
            raise ValueError(_TOOL_DESCRIPTION_FORMAT_ERROR)
        return value
    if not isinstance(value, Mapping):
        raise TypeError(_TOOL_DESCRIPTION_FORMAT_ERROR)

    normalized: dict[str, _ToolParameterFormat] = {}
    for name, choice in cast(Mapping[object, object], value).items():
        if not isinstance(name, str):
            raise TypeError("tool_description_format mapping keys must be strings.")
        if not isinstance(choice, str):
            raise TypeError(f"tool_description_format[{name!r}] must be a string ('compact' or 'json').")
        if choice not in ("compact", "json"):
            raise ValueError(f"tool_description_format[{name!r}] must be 'compact' or 'json'; got {choice!r}.")
        normalized[name] = choice
    return normalized


def _canonicalize_schema(schema: Any) -> Any:
    """Recursively sort schema dictionary keys deterministically to preserve prompt cache stability.

    Sorts all object-level keyword keys alphabetically, and recursively canonicalizes nested
    schemas in mappings (properties, patternProperties, $defs, definitions, dependentSchemas)
    and sequences (items, allOf, anyOf, oneOf). Non-dict/list values are returned unmodified.
    """
    if isinstance(schema, dict):
        schema_dict = cast(dict[str, Any], schema)
        result: dict[str, Any] = {}
        for key, val in sorted(schema_dict.items(), key=lambda pair: pair[0]):
            if isinstance(val, (dict, list)):
                result[key] = _canonicalize_schema(val)
            else:
                result[key] = val
        return result
    if isinstance(schema, list):
        schema_list = cast(list[Any], schema)
        return [_canonicalize_schema(item) for item in schema_list]
    return schema


def _format_tool_parameters(  # pyright: ignore[reportUnusedFunction]
    parameters: dict[str, Any],
    *,
    parameter_format: _ToolParameterFormat,
) -> tuple[_ToolParameterFormat, dict[str, Any]]:
    """Return the effective format and detached parameter data for tool descriptions.

    Compact data maps parameter names to scalar type, requiredness, and optional
    description, enum, and default metadata. Schemas with unrepresented constraints
    retain their full JSON Schema so callers can explain the fallback to the model.
    """
    if parameter_format not in ("compact", "json"):
        raise ValueError("parameter_format must be 'compact' or 'json'.")

    if parameter_format == "json":
        return "json", copy.deepcopy(parameters)

    properties = parameters.get("properties")
    required = parameters.get("required", [])
    if (
        parameters.get("type") != "object"
        or parameters.keys() - {"type", "properties", "required", "title", "description"}
        or not isinstance(properties, dict)
        or not isinstance(required, list)
    ):
        return "json", copy.deepcopy(parameters)

    property_schemas = cast(dict[object, Any], properties)
    required_names = cast(list[object], required)
    if not all(isinstance(name, str) and name in property_schemas for name in required_names):
        return "json", copy.deepcopy(parameters)

    compact: dict[str, Any] = {}
    for name, property_schema in property_schemas.items():
        if not isinstance(name, str) or not isinstance(property_schema, dict):
            return "json", copy.deepcopy(parameters)

        schema = cast(dict[str, Any], property_schema)
        if schema.get("type") not in ("string", "integer", "number", "boolean", "null") or schema.keys() - {
            "type",
            "title",
            "description",
            "enum",
            "default",
        }:
            return "json", copy.deepcopy(parameters)

        compact[name] = {
            "type": schema["type"],
            "required": name in required_names,
            **{key: copy.deepcopy(schema[key]) for key in ("description", "enum", "default") if key in schema},
        }

    return "compact", compact


ClassT = TypeVar("ClassT", bound="SerializationMixin")


class _FunctionToolCounterState(TypedDict):
    """Mutable invocation counters shared by fresh bindings for one method owner."""

    invocation_count: int
    invocation_exception_count: int


_FUNCTION_TOOL_COUNTER_STATE_LOCK = threading.Lock()


class FunctionTool(SerializationMixin):
    """A tool that wraps a Python function to make it callable by AI models.

    This class wraps a Python function to make it callable by AI models with automatic
    parameter validation and JSON schema generation. Inferred and Pydantic input models
    provide recursive runtime validation. Caller-supplied JSON schema mappings are passed
    through to providers and receive only the lightweight checks documented on
    :paramref:`input_model`; they are not an authorization or security boundary.

    Attributes:
        name: The name of the tool.
        description: A description of the tool, suitable for use in describing the purpose to a model.
        additional_properties: Additional properties associated with the tool.

    Examples:
        .. code-block:: python

            from typing import Annotated
            from pydantic import BaseModel, Field
            from agent_framework import FunctionTool, tool


            # Using the decorator with string annotations
            @tool(approval_mode="never_require")
            def get_weather(
                location: Annotated[str, "The city name"],
                unit: Annotated[str, "Temperature unit"] = "celsius",
            ) -> str:
                '''Get the weather for a location.'''
                return f"Weather in {location}: 22°{unit[0].upper()}"


            # Using direct instantiation with Field
            class WeatherArgs(BaseModel):
                location: Annotated[str, Field(description="The city name")]
                unit: Annotated[str, Field(description="Temperature unit")] = "celsius"


            weather_func = FunctionTool(
                name="get_weather",
                description="Get the weather for a location",
                func=lambda location, unit="celsius": f"Weather in {location}: 22°{unit[0].upper()}",
                approval_mode="never_require",
                input_model=WeatherArgs,
            )

            # Invoke the function
            result = await weather_func.invoke(arguments=WeatherArgs(location="Seattle"))
    """

    INJECTABLE: ClassVar[set[str]] = {"func"}
    DEFAULT_EXCLUDE: ClassVar[set[str]] = {
        "additional_properties",
        "input_model",
        "_invocation_duration_histogram",
        "_cached_parameters",
        "_input_schema",
        "_schema_supplied",
        "_invoke_sync_on_event_loop",
        "_result_postprocessor",
    }
    # Copies keep their wrapped agent and runtime metrics instrument by reference.
    _SHALLOW_COPY_FIELDS: ClassVar[set[str]] = {
        "raw_representation",
        "_wrapped_agent",
        "_invocation_duration_histogram",
    }
    _PICKLE_OMIT_FIELDS: ClassVar[set[str]] = {"raw_representation", "_bound_counter_states"}

    def __init__(
        self,
        *,
        name: str,
        description: str = "",
        approval_mode: ApprovalMode | None = None,
        kind: str | None = None,
        max_invocations: int | None = None,
        max_invocation_exceptions: int | None = None,
        additional_properties: dict[str, Any] | None = None,
        func: Callable[..., Any] | None = None,
        input_model: type[BaseModel] | Mapping[str, Any] | None = None,
        result_parser: Callable[[Any], str | list[Content]] | _SkipParsingSentinel | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the FunctionTool.

        Keyword Args:
            name: The name of the function.
            description: A description of the function.
            approval_mode: Whether or not approval is required to run this tool.
                Default is that approval is NOT required (``"never_require"``).
            kind: Optional provider-agnostic tool classification
                (for example ``"shell"``).
            max_invocations: The maximum number of times this function can be invoked
                across the **lifetime of this tool instance**. For a method tool, each
                attribute access still returns a fresh bound tool; counters are shared
                across those bindings for the same owner instance when it supports weak
                references. For an owner that cannot be weakly referenced, retain the
                bound tool to preserve its limits across calls. If None (default), there
                is no limit. Should be at least 1. If the tool is called multiple
                times in one iteration, those will execute, after that it will stop working. For example,
                if max_invocations is 3 and the tool is called 5 times in a single iteration,
                these will complete, but any subsequent calls to the tool (in the same or future iterations)
                will raise a ToolException.

                .. note::
                    This counter lives on the tool instance and is never automatically
                    reset. For module-level or singleton tools in long-running
                    applications, the counter accumulates across all requests. Use
                    :attr:`invocation_count` to inspect or reset the counter manually,
                    or consider using
                    ``FunctionInvocationConfiguration["max_function_calls"]``
                    for per-request limits instead.

            max_invocation_exceptions: The maximum number of exceptions allowed during invocations.
                For method tools, the same owner-bound counter and fallback behavior as
                :paramref:`max_invocations` applies. If None, there is no limit. Should be at least 1.
            additional_properties: Additional properties to set on the function.
            func: The function to wrap. When ``None``, creates a declaration-only tool
                that has no implementation. Declaration-only tools are useful when you want
                the agent to reason about tool usage without executing them, or when the
                actual implementation exists elsewhere (e.g., client-side rendering).
            input_model: The Pydantic model that defines the input parameters for the function.
                This can also be a JSON schema dictionary.
                If not provided and ``func`` is not ``None``, it will be inferred from
                the function signature. When ``func`` is ``None`` and ``input_model`` is
                not provided, the tool will use an empty input model (no parameters) in
                its JSON schema. For declaration-only tools that should declare
                parameters, explicitly provide ``input_model`` (either a Pydantic
                ``BaseModel`` or a JSON schema dictionary) so the model can reason about
                the expected arguments.

                A dictionary is preserved as supplied and checked only for top-level
                ``required`` fields, ``additionalProperties: false``, and property
                ``enum`` and primitive ``type`` values. Nested constraints,
                compositions such as ``oneOf``, references such as ``$ref``, and other
                JSON Schema keywords are not comprehensively enforced at runtime. Use a
                Pydantic model when runtime validation matters. Treat dictionary schemas
                as declarations for trusted settings and non-sensitive functions only;
                never rely on them as an authorization or security boundary.
            result_parser: An optional callable with signature ``Callable[[Any], str | list[Content]]`` that
                overrides the default result parsing behavior. When provided, this callable
                converts the raw function return value to a string or content items instead of the
                built-in :meth:`parse_result` logic. Exceptions raised by a custom parser propagate
                from :meth:`invoke`; the raw result is not used as a fallback. Handle recoverable
                conversion errors inside the parser if a fallback is needed. Pass the :data:`SKIP_PARSING` sentinel
                instead of a callable to opt out of parsing entirely; in that case
                :meth:`invoke` returns the wrapped function's raw return value. Depending
                on your function, it may be easiest to just do the serialization directly
                in the function body rather than providing a custom ``result_parser``.
            **kwargs: Additional keyword arguments.
        """
        # Core attributes (formerly from BaseTool)
        self.name = name
        self.description = description
        self.kind = kind
        self.additional_properties = additional_properties
        self._invoke_sync_on_event_loop = False
        for key, value in kwargs.items():
            setattr(self, key, value)

        # FunctionTool-specific attributes
        self.func = func
        self._instance = None  # Store the instance for bound methods
        self._context_parameter_name: str | None = None
        self._input_model_explicitly_provided = input_model is not None
        if self.func:
            self._discover_injected_parameters()

        # Initialize schema cache (will be lazily populated)
        self._input_schema_cached: dict[str, Any] | None = None

        # Track if schema was supplied as JSON dict (for optimization)
        if isinstance(input_model, Mapping):
            self._schema_supplied = True
            self._input_schema_cached = dict(input_model)
            self.input_model: type[BaseModel] | None = None
        else:
            self._schema_supplied = False
            self.input_model = self._resolve_input_model(input_model)
            # Defer schema generation to avoid issues with forward references
        self._cached_parameters: dict[str, Any] | None = None
        self.approval_mode = approval_mode or "never_require"
        if max_invocations is not None and max_invocations < 1:
            raise ValueError("max_invocations must be at least 1 or None.")
        if max_invocation_exceptions is not None and max_invocation_exceptions < 1:
            raise ValueError("max_invocation_exceptions must be at least 1 or None.")
        self.max_invocations = max_invocations
        self._counter_state: _FunctionToolCounterState | None = None
        self._invocation_count = 0
        self.max_invocation_exceptions = max_invocation_exceptions
        self._invocation_exception_count = 0
        self._bound_counter_states: list[tuple[weakref.ReferenceType[Any], _FunctionToolCounterState]] | None = None
        self._invocation_duration_histogram = _default_histogram()
        self.type: Literal["function_tool"] = "function_tool"
        self.result_parser = result_parser
        self._result_postprocessor: _FunctionResultPostprocessor | None = None

    @property
    def invocation_count(self) -> int:
        """Return the invocation count for this tool or its bound method owner."""
        if (counter_state := getattr(self, "_counter_state", None)) is not None:
            return counter_state["invocation_count"]
        return getattr(self, "_invocation_count", 0)

    @invocation_count.setter
    def invocation_count(self, value: int) -> None:
        if (counter_state := getattr(self, "_counter_state", None)) is not None:
            counter_state["invocation_count"] = value
        else:
            self._invocation_count = value

    @property
    def invocation_exception_count(self) -> int:
        """Return the exception count for this tool or its bound method owner."""
        if (counter_state := getattr(self, "_counter_state", None)) is not None:
            return counter_state["invocation_exception_count"]
        return getattr(self, "_invocation_exception_count", 0)

    @invocation_exception_count.setter
    def invocation_exception_count(self, value: int) -> None:
        if (counter_state := getattr(self, "_counter_state", None)) is not None:
            counter_state["invocation_exception_count"] = value
        else:
            self._invocation_exception_count = value

    def __copy__(self) -> FunctionTool:
        """Copy the tool with an independent counter state."""
        result = cast(FunctionTool, super().__copy__())
        result._counter_state = None
        result._invocation_count = self.invocation_count
        result._invocation_exception_count = self.invocation_exception_count
        result._bound_counter_states = None
        return result

    def __deepcopy__(self, memo: dict[int, Any]) -> FunctionTool:
        """Deep-copy the tool with an independent counter state."""
        result = cast(FunctionTool, super().__deepcopy__(memo))
        result._counter_state = None
        result._invocation_count = self.invocation_count
        result._invocation_exception_count = self.invocation_exception_count
        result._bound_counter_states = None
        return result

    def __getstate__(self) -> dict[str, Any]:
        """Return pickle state with public counter keys for older FunctionTool readers."""
        state = super().__getstate__()
        state["invocation_count"] = self.invocation_count
        state["invocation_exception_count"] = self.invocation_exception_count
        return state

    def __setstate__(self, state: dict[str, Any] | tuple[dict[str, Any], dict[str, Any]]) -> None:
        """Restore serialized tool state without its runtime owner registry."""
        self._counter_state = None
        super().__setstate__(state)
        self._bound_counter_states = None

    def _counter_state_for_owner(self, owner: Any) -> _FunctionToolCounterState | None:
        """Get counter state for a weak-referenceable owner, or None for fallback behavior."""
        try:
            owner_reference = weakref.ref(owner)
        except TypeError:
            return None

        entries = self._bound_counter_states or []
        for reference, state in entries:
            current_owner = reference()
            if current_owner is owner:
                return state
        # Dropping the last reference can run a finalizer that binds another tool.
        # Keep the owners seen by the locked scan alive until after unlocking.
        scanned_owners: list[Any] = []
        with _FUNCTION_TOOL_COUNTER_STATE_LOCK:
            entries = self._bound_counter_states or []
            live_entries: list[tuple[weakref.ReferenceType[Any], _FunctionToolCounterState]] = []
            matching_state: _FunctionToolCounterState | None = None
            for reference, state in entries:
                current_owner = reference()
                if current_owner is owner:
                    matching_state = state
                elif current_owner is not None:
                    scanned_owners.append(current_owner)
                    live_entries.append((reference, state))

            if matching_state is not None:
                live_entries.append((owner_reference, matching_state))
                self._bound_counter_states = live_entries
                return matching_state

            state = _FunctionToolCounterState(invocation_count=0, invocation_exception_count=0)
            live_entries.append((owner_reference, state))
            self._bound_counter_states = live_entries
            return state

    def _discover_injected_parameters(self) -> None:
        """Inspect the wrapped function for runtime injection parameters."""
        func = self.func.func if isinstance(self.func, FunctionTool) else self.func
        if func is None:
            return

        signature = inspect.signature(func)
        try:
            type_hints = typing.get_type_hints(func)
        except Exception:
            type_hints = {name: param.annotation for name, param in signature.parameters.items()}

        for name, param in signature.parameters.items():
            if name in {"self", "cls"}:
                continue
            annotation = type_hints.get(name, param.annotation)
            if self._is_context_parameter(name, annotation):
                if self._context_parameter_name is not None:
                    raise ValueError(f"Function '{self.name}' defines multiple FunctionInvocationContext parameters.")
                self._context_parameter_name = name

    def _is_context_parameter(self, name: str, annotation: Any) -> bool:
        """Check whether a callable parameter should receive FunctionInvocationContext injection."""
        if _annotation_includes_function_invocation_context(annotation):
            return True
        return self._input_model_explicitly_provided and name == "ctx" and annotation is inspect.Parameter.empty

    def __str__(self) -> str:
        """Return a string representation of the tool."""
        if self.description:
            return f"{self.__class__.__name__}(name={self.name}, description={self.description})"
        return f"{self.__class__.__name__}(name={self.name})"

    @property
    def declaration_only(self) -> bool:
        """Indicate whether the function is declaration only (i.e., has no implementation)."""
        # Check for explicit _declaration_only attribute first (used in tests)
        declaration_flag = getattr(self, "_declaration_only", False)
        if isinstance(declaration_flag, bool) and declaration_flag:
            return True
        return self.func is None

    def __get__(self, obj: Any, objtype: type | None = None) -> FunctionTool:
        """Implement the descriptor protocol to support bound methods.

        When a FunctionTool is accessed as an attribute of a class instance,
        this method is called to bind the instance to the function.

        Args:
            obj: The instance that owns the descriptor, or None for class access.
            objtype: The type that owns the descriptor.

        Returns:
            A new FunctionTool with the instance bound to the wrapped function.
        """
        if obj is None:
            # Accessed from the class, not an instance
            return self

        # Check if the wrapped function is a method (has 'self' parameter)
        if self.func is not None:
            sig = inspect.signature(self.func)
            params = list(sig.parameters.keys())
            if params and params[0] in {"self", "cls"}:
                # Create a new FunctionTool with the bound method
                import copy

                bound_func = copy.copy(self)
                bound_func._instance = obj
                bound_func._counter_state = self._counter_state_for_owner(obj)
                return bound_func

        return self

    def _resolve_input_model(self, input_model: type[BaseModel] | None) -> type[BaseModel]:
        """Resolve the input model for the function."""
        if input_model is not None:
            if inspect.isclass(input_model) and issubclass(input_model, BaseModel):
                return input_model
            raise TypeError("input_model must be a Pydantic BaseModel subclass or a JSON schema dict.")

        if self.func is None:
            return create_model(f"{self.name}_input")

        func = self.func.func if isinstance(self.func, FunctionTool) else self.func
        if func is None:
            return create_model(f"{self.name}_input")
        sig = inspect.signature(func)
        try:
            type_hints = typing.get_type_hints(func, include_extras=True)
        except Exception:
            type_hints = {}
        fields: dict[str, Any] = {
            pname: (
                _parse_annotation(type_hints.get(pname, param.annotation))
                if type_hints.get(pname, param.annotation) is not inspect.Parameter.empty
                else str,
                param.default if param.default is not inspect.Parameter.empty else ...,
            )
            for pname, param in sig.parameters.items()
            if pname not in {"self", "cls"}
            and pname != self._context_parameter_name
            and param.kind not in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
        }
        return create_model(f"{self.name}_input", **fields)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Call the wrapped function with the provided arguments."""
        if self.declaration_only:
            raise ToolException(f"Function '{self.name}' is declaration only and cannot be invoked.")
        if self.max_invocations is not None and self.invocation_count >= self.max_invocations:
            raise ToolException(
                f"Function '{self.name}' has reached its maximum invocation limit, you can no longer use this tool."
            )
        if (
            self.max_invocation_exceptions is not None
            and self.invocation_exception_count >= self.max_invocation_exceptions
        ):
            raise ToolException(
                f"Function '{self.name}' has reached its maximum exception limit, "
                f"you tried to use this tool too many times and it kept failing."
            )
        self.invocation_count += 1
        try:
            func = self.func
            if func is None:
                raise ToolException(f"Function '{self.name}' has no implementation.")
            # If we have a bound instance, call the function with self
            result = func(self._instance, *args, **kwargs) if self._instance is not None else func(*args, **kwargs)
            return self._await_invocation_result(result) if inspect.isawaitable(result) else result
        except Exception:
            self.invocation_exception_count += 1
            raise

    async def _await_invocation_result(self, result: Any) -> Any:
        """Await a function result and count exceptions raised by the awaitable."""
        try:
            return await result
        except Exception:
            self.invocation_exception_count += 1
            raise

    async def _invoke_function(self, call_kwargs: Mapping[str, Any]) -> Any:
        """Run sync tools off the event loop during async invocation."""
        func = self.func.func if isinstance(self.func, FunctionTool) else self.func
        if inspect.iscoroutinefunction(func) or getattr(self, "_invoke_sync_on_event_loop", False):
            res = self.__call__(**call_kwargs)
        else:
            res = await asyncio.to_thread(self.__call__, **call_kwargs)
        return await res if inspect.isawaitable(res) else res

    def _prepare_arguments(self, arguments: BaseModel | Mapping[str, Any] | None) -> dict[str, Any]:
        """Validate and normalize arguments immediately before function execution."""
        if arguments is None:
            return {}

        validated_by_model = False
        try:
            if isinstance(arguments, Mapping):
                parsed_arguments = dict(arguments)
                if self.input_model is not None and not self._schema_supplied:
                    # exclude_unset (not exclude_none): keep arguments the model
                    # explicitly provided even when their value is null, and drop
                    # only the ones it left out, so the function's own defaults
                    # apply. Excluding null instead would strip a required nullable
                    # parameter the model deliberately set to null, failing the
                    # invocation on the missing argument (#5934).
                    parsed_arguments = self.input_model.model_validate(parsed_arguments).model_dump(exclude_unset=True)
                    validated_by_model = True
            elif isinstance(arguments, BaseModel):
                if (
                    self.input_model is not None
                    and not self._schema_supplied
                    and not isinstance(arguments, self.input_model)
                ):
                    raise TypeError(f"Expected {self.input_model.__name__}, got {type(arguments).__name__}")
                if self.input_model is not None and not self._schema_supplied:
                    # An instance can skip validation (model_construct) or be changed after it,
                    # so its data is validated like mapping arguments and the function receives
                    # the annotated types (#8661). Checking its JSON form is not enough: a date
                    # in a datetime field serializes to a valid string. Validation reports any
                    # mismatch, so the dump skips pydantic's serializer warnings.
                    parsed_arguments = arguments.model_dump(exclude_unset=True, warnings=False)
                    parsed_arguments = self.input_model.model_validate(parsed_arguments).model_dump(exclude_unset=True)
                    validated_by_model = True
                else:
                    parsed_arguments = arguments.model_dump(exclude_unset=True)
            else:
                raise TypeError(
                    f"Expected mapping-like arguments for tool '{self.name}', got {type(arguments).__name__}"
                )
        except ValidationError as exc:
            raise _FunctionArgumentValidationError(
                f"Invalid arguments for '{self.name}': {exc}",
                redacted_message=f"Invalid arguments for '{self.name}'.",
                safe_message=_format_pydantic_validation_diagnostic(
                    tool_name=self.name,
                    schema=self.parameters(),
                    # The formatter reads only locations and error types; it never renders Pydantic messages or inputs.
                    errors=exc.errors(),
                ),
            ) from exc
        except TypeError as exc:
            raise _FunctionArgumentValidationError(
                str(exc),
                redacted_message=f"Invalid arguments for '{self.name}'.",
                safe_message=_format_safe_validation_diagnostic(
                    tool_name=self.name,
                    details=["arguments do not match the declared schema"],
                ),
            ) from exc

        if validated_by_model:
            # The input model already enforced the full schema and converted JSON values
            # to the annotated Python types (e.g. datetime, set, tuple), which the
            # lightweight JSON type checks below would wrongly reject (#8661).
            return parsed_arguments

        try:
            return _validate_arguments_against_schema(
                arguments=parsed_arguments,
                schema=self.parameters(),
                tool_name=self.name,
            )
        except TypeError as exc:
            raise _FunctionArgumentValidationError(
                str(exc),
                safe_message=(
                    exc.safe_message
                    if isinstance(exc, _FunctionArgumentValidationError)
                    else _format_safe_validation_diagnostic(
                        tool_name=self.name,
                        details=["arguments do not match the declared schema"],
                    )
                ),
            ) from exc

    @staticmethod
    def _arguments_as_mapping(arguments: Any) -> dict[str, Any] | None:
        """Return arguments as a mapping without applying schema validation."""
        candidate = arguments
        if candidate is None:
            return {}
        if isinstance(candidate, BaseModel):
            return candidate.model_dump(exclude_unset=True)
        if isinstance(candidate, Mapping):
            return dict(cast(Mapping[str, Any], candidate))
        return None

    @classmethod
    def _approval_visible_arguments(
        cls,
        arguments: BaseModel | Mapping[str, Any] | None,
        context: FunctionInvocationContext | None,
    ) -> dict[str, Any] | None:
        """Return the non-expanded arguments that an approval request may disclose."""
        if context is not None and "original_arguments_for_messages" in context.metadata:
            return cls._arguments_as_mapping(context.metadata["original_arguments_for_messages"])
        return cls._arguments_as_mapping(arguments)

    def _prepare_context_arguments(
        self,
        context: FunctionInvocationContext,
        arguments: BaseModel | Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Prepare current context arguments once, reusing an unchanged prepared snapshot."""
        current_arguments = self._arguments_as_mapping(arguments)
        prepared_state = context.metadata.get(_PREPARED_ARGUMENTS_CONTEXT_KEY)
        if (
            current_arguments is not None
            and isinstance(prepared_state, _PreparedArgumentsState)
            and _argument_comparison_token(current_arguments) == prepared_state.token
        ):
            context.arguments = prepared_state.arguments
            return prepared_state.arguments

        validated_arguments = self._prepare_arguments(arguments)
        context.arguments = validated_arguments
        context.metadata[_PREPARED_ARGUMENTS_CONTEXT_KEY] = _PreparedArgumentsState(
            arguments=validated_arguments,
            token=_argument_comparison_token(validated_arguments),
        )
        return validated_arguments

    @staticmethod
    def _ensure_security_arguments_unchanged(
        context: FunctionInvocationContext | None,
        current_arguments: Mapping[str, Any] | None,
    ) -> None:
        """Fail closed when arguments change after security middleware processed them."""
        if context is None:
            return
        security_token = context.metadata.get(_SECURITY_ARGUMENTS_SNAPSHOT_CONTEXT_KEY)
        if security_token is not None and (
            current_arguments is None
            or _argument_authority_token(dict(current_arguments), boundary="security policy") != security_token
        ):
            from ._middleware import MiddlewareFailure

            raise MiddlewareFailure(
                "Function arguments changed after security middleware processed them. "
                "Install argument-repair middleware before security middleware."
            )

    @staticmethod
    def _ensure_approved_arguments_unchanged(
        context: FunctionInvocationContext | None,
        approval_visible_arguments: Mapping[str, Any] | None,
    ) -> None:
        """Require a replacement approval when middleware changes approved arguments."""
        if context is None:
            return
        if approval_visible_arguments is None:
            return
        approved_token = context.metadata.get(_APPROVED_ARGUMENTS_CONTEXT_KEY)
        if approved_token is None:
            return
        if _argument_authority_token(dict(approval_visible_arguments), boundary="approval") != approved_token:
            raise _FunctionArgumentsChangedAfterApproval(approval_visible_arguments)

    @overload
    async def invoke(
        self,
        *,
        arguments: BaseModel | Mapping[str, Any] | None = None,
        context: FunctionInvocationContext | None = None,
        tool_call_id: str | None = None,
        skip_parsing: Literal[True],
        **kwargs: Any,
    ) -> Any: ...

    @overload
    async def invoke(
        self,
        *,
        arguments: BaseModel | Mapping[str, Any] | None = None,
        context: FunctionInvocationContext | None = None,
        tool_call_id: str | None = None,
        skip_parsing: Literal[False] = False,
        **kwargs: Any,
    ) -> list[Content]: ...

    async def invoke(
        self,
        *,
        arguments: BaseModel | Mapping[str, Any] | None = None,
        context: FunctionInvocationContext | None = None,
        tool_call_id: str | None = None,
        skip_parsing: bool = False,
        **kwargs: Any,
    ) -> list[Content] | Any:
        """Run the AI function with the provided arguments as a Pydantic model.

        The raw return value of the wrapped function is automatically parsed into a
        ``list[Content]`` using :meth:`parse_result` or the custom ``result_parser``
        configured on the tool. Every result — text, rich media, or serialized
        objects — is represented uniformly as Content items.

        Exceptions raised by a custom result parser propagate to the caller without
        falling back to the raw result. During automatic tool invocation, these
        exceptions follow the existing tool-error handling, including the
        ``include_detailed_errors`` setting. Default parsing retains its string fallback.

        Parsing can be skipped in two ways: configure the tool with
        ``result_parser=SKIP_PARSING`` to always skip parsing, or pass
        ``skip_parsing=True`` per call. Either way the wrapped function's raw value
        is returned. This is intended for callers (e.g. sandboxed runtimes) that
        consume the value from Python directly and would otherwise undo the
        ``Content`` wrapping. Operation-scoped adapters that run after ``Content``
        normalization are bypassed, so scalar raw values do not gain per-item
        security labels. Private final-result hooks may still process compatible
        raw values such as an existing ``list[Content]``.

        Keyword Args:
            arguments: A mapping or model instance containing the arguments for the function.
            context: Explicit function invocation context carrying runtime kwargs.
            tool_call_id: Optional tool call identifier used for telemetry and tracing.
            skip_parsing: When ``True``, bypass parsing and return the wrapped function's
                raw value instead of a ``list[Content]``. This also bypasses
                operation-scoped adapters that require normalized content. Defaults
                to ``False``.
            kwargs: Direct function argument values. When provided, every keyword
                must match a declared tool parameter. Runtime data must be passed
                via ``context``.

        Returns:
            ``list[Content]`` by default. The raw function return value (``Any``) when
            ``skip_parsing=True`` (or the tool was constructed with
            ``result_parser=SKIP_PARSING``).

        Raises:
            TypeError: If arguments is not mapping-like or fails schema checks.
        """
        if self.declaration_only:
            raise ToolException(f"Function '{self.name}' is declaration only and cannot be invoked.")
        global OBSERVABILITY_SETTINGS
        from ._middleware import FunctionInvocationContext
        from ._types import Content
        from .observability import OBSERVABILITY_SETTINGS

        configured_parser = self.result_parser
        skip_parsing = skip_parsing or configured_parser is SKIP_PARSING

        parameter_names = set(self.parameters().get("properties", {}).keys())
        direct_argument_kwargs = (
            {key: value for key, value in kwargs.items() if key in parameter_names} if arguments is None else {}
        )
        unexpected_kwargs = {key: value for key, value in kwargs.items() if key not in direct_argument_kwargs}
        if unexpected_kwargs:
            unexpected_names = ", ".join(sorted(unexpected_kwargs))
            raise TypeError(
                f"Unexpected keyword argument(s) for tool '{self.name}': {unexpected_names}. "
                "Pass runtime data via FunctionInvocationContext instead."
            )
        if arguments is None and direct_argument_kwargs:
            arguments = direct_argument_kwargs
        if arguments is None and context is not None:
            arguments = context.arguments

        security_materialization = _SECURITY_ARGUMENT_MATERIALIZATION_CONTEXT.get()
        if security_materialization is not None:
            active_context, materialize, origin_task = security_materialization
            if (
                asyncio.current_task() is origin_task
                and active_context.function is self
                and (context is None or context is active_context)
            ):
                direct_arguments = self._arguments_as_mapping(arguments)
                if direct_arguments is not None:
                    active_context.arguments = direct_arguments
                active_context.metadata[_AUTO_ARGUMENT_PREPARATION_CONTEXT_KEY] = True
                materialize(active_context)
                arguments = active_context.arguments
                context = active_context

        runtime_kwargs = dict(context.kwargs) if context is not None else {}
        current_arguments = self._arguments_as_mapping(arguments)
        approval_visible_arguments = self._approval_visible_arguments(arguments, context)
        self._ensure_security_arguments_unchanged(context, current_arguments)
        validated_arguments = (
            self._prepare_context_arguments(context, arguments)
            if context is not None
            else self._prepare_arguments(arguments)
        )

        effective_context = context
        if effective_context is None and self._context_parameter_name is not None:
            effective_context = FunctionInvocationContext(
                function=self,
                arguments=validated_arguments,
                kwargs=runtime_kwargs,
            )
        if effective_context is not None:
            effective_context.function = self
            effective_context.arguments = validated_arguments
            effective_context.kwargs = dict(runtime_kwargs)

        self._ensure_approved_arguments_unchanged(effective_context, approval_visible_arguments)

        call_kwargs = dict(validated_arguments)
        observable_kwargs = dict(validated_arguments)
        if self._context_parameter_name is not None and effective_context is not None:
            call_kwargs[self._context_parameter_name] = effective_context

        if effective_context is not None:
            carrier = effective_context.metadata.get(_FUNCTION_RESULT_CARRIER_CONTEXT_KEY)
            if isinstance(carrier, _FunctionResultCarrier):
                carrier.result_adapter = None
        if self._result_postprocessor is not None:
            self._result_postprocessor.before_invoke(effective_context, self)

        if not OBSERVABILITY_SETTINGS.ENABLED:
            logger.info(f"Function name: {self.name}")
            logger.debug(f"Function arguments: {observable_kwargs}")
            try:
                with _suspend_security_argument_materialization():
                    result = await self._invoke_function(call_kwargs)
            except Exception:
                if self._result_postprocessor is not None:
                    self._result_postprocessor.handle_error(effective_context, self)
                raise
            if skip_parsing:
                if self._result_postprocessor is not None:
                    result = self._result_postprocessor.postprocess_raw(result, effective_context, self)
                logger.info(f"Function {self.name} succeeded.")
                logger.debug(f"Function result: {type(result).__name__}")
                return result
            carrier = (
                effective_context.metadata.get(_FUNCTION_RESULT_CARRIER_CONTEXT_KEY) if effective_context else None
            )
            if (
                isinstance(carrier, _FunctionResultCarrier)
                and carrier.result_already_parsed
                and configured_parser is None
            ):
                parsed = result
            elif callable(configured_parser):
                try:
                    parsed = configured_parser(result)
                except Exception as exception:
                    if (
                        isinstance(carrier, _FunctionResultCarrier)
                        and carrier.result_adapter is not None
                        and effective_context is not None
                    ):
                        result_adapter = carrier.result_adapter
                        carrier.result_adapter = None
                        result_adapter.handle_error(effective_context, self)
                    if self._result_postprocessor is not None:
                        self._result_postprocessor.handle_error(effective_context, self)
                    self.invocation_exception_count += 1
                    if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
                        logger.error(f"Function {self.name}: result parser failed. Error: {exception}")
                    else:
                        logger.error(f"Function {self.name}: result parser failed.")
                    raise
            else:
                try:
                    parsed = FunctionTool.parse_result(result)
                except Exception:
                    logger.warning(f"Function {self.name}: result parser failed, falling back to str().")
                    parsed = [Content.from_text(str(result))]
            if isinstance(parsed, str):
                parsed = [Content.from_text(parsed)]
            if self._result_postprocessor is not None:
                parsed = self._result_postprocessor.postprocess(parsed, effective_context, self)
            if (
                isinstance(carrier, _FunctionResultCarrier)
                and carrier.result_adapter is not None
                and effective_context is not None
            ):
                result_adapter = carrier.result_adapter
                carrier.result_adapter = None
                parsed = result_adapter.postprocess(parsed, effective_context, self)
            logger.info(f"Function {self.name} succeeded.")
            if parsed:
                types = [item.type for item in parsed]
                logger.debug(f"Function result: {len(parsed)} item(s) ({', '.join(types)})")
            else:
                logger.debug("Function result: None")
            return parsed

        span_attributes = get_function_span_attributes(self, tool_call_id=tool_call_id)
        # Keep metric dimensions explicit so span-only attributes cannot flow into the histogram.
        metric_attributes: dict[str, AttributeValue] = {
            OtelAttr.OPERATION: OtelAttr.TOOL_EXECUTION_OPERATION,
            OtelAttr.TOOL_NAME: self.name,
            OtelAttr.TOOL_TYPE: "function",
            OtelAttr.MEASUREMENT_FUNCTION_TAG_NAME: self.name,
        }
        # Filter out framework kwargs that are not JSON serializable.
        serializable_kwargs = {
            k: v
            for k, v in observable_kwargs.items()
            if k
            not in {
                "chat_options",
                "tools",
                "tool_choice",
                "session",
                "conversation_id",
                "options",
                "response_format",
            }
        }
        # gen_ai.tool.call.arguments/result were introduced above v1.36.0; only emit them
        # as span attributes when that semconv version is active.
        emit_tool_call_attrs = OBSERVABILITY_SETTINGS.emit_tool_call_attributes
        if emit_tool_call_attrs:
            span_attributes.update({
                OtelAttr.TOOL_ARGUMENTS: (
                    json.dumps(serializable_kwargs, default=str, ensure_ascii=False) if serializable_kwargs else "None"
                )
            })
        with get_function_span(attributes=span_attributes) as span:
            logger.info(f"Function name: {self.name}")
            if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
                logger.debug(f"Function arguments: {serializable_kwargs}")
            start_time_stamp = perf_counter()
            end_time_stamp: float | None = None
            try:
                with _suspend_security_argument_materialization():
                    result = await self._invoke_function(call_kwargs)
                end_time_stamp = perf_counter()
            except Exception as exception:
                end_time_stamp = perf_counter()
                if self._result_postprocessor is not None:
                    self._result_postprocessor.handle_error(effective_context, self)
                metric_attributes[OtelAttr.ERROR_TYPE] = type(exception).__name__
                capture_exception(span=span, exception=exception, timestamp=time_ns())
                if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
                    logger.error("Function failed. Error: %s", exception)
                else:
                    logger.error("Function %s failed (%s).", self.name, type(exception).__name__)
                raise
            else:
                if skip_parsing:
                    if self._result_postprocessor is not None:
                        result = self._result_postprocessor.postprocess_raw(result, effective_context, self)
                    logger.info(f"Function {self.name} succeeded.")
                    if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
                        result_str = str(result)
                        logger.debug(f"Function result: {result_str}")
                        if emit_tool_call_attrs:
                            span.set_attribute(OtelAttr.TOOL_RESULT, result_str)
                    return result
                carrier = (
                    effective_context.metadata.get(_FUNCTION_RESULT_CARRIER_CONTEXT_KEY) if effective_context else None
                )
                if (
                    isinstance(carrier, _FunctionResultCarrier)
                    and carrier.result_already_parsed
                    and configured_parser is None
                ):
                    parsed = result
                elif callable(configured_parser):
                    try:
                        parsed = configured_parser(result)
                    except Exception as exception:
                        if (
                            isinstance(carrier, _FunctionResultCarrier)
                            and carrier.result_adapter is not None
                            and effective_context is not None
                        ):
                            result_adapter = carrier.result_adapter
                            carrier.result_adapter = None
                            result_adapter.handle_error(effective_context, self)
                        if self._result_postprocessor is not None:
                            self._result_postprocessor.handle_error(effective_context, self)
                        self.invocation_exception_count += 1
                        metric_attributes[OtelAttr.ERROR_TYPE] = type(exception).__name__
                        if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
                            capture_exception(span=span, exception=exception, timestamp=time_ns())
                            logger.error(f"Function {self.name}: result parser failed. Error: {exception}")
                        else:
                            span.set_attribute(OtelAttr.ERROR_TYPE, type(exception).__name__)
                            span.set_status(status=trace.StatusCode.ERROR)
                            logger.error(f"Function {self.name}: result parser failed.")
                        raise
                else:
                    try:
                        parsed = FunctionTool.parse_result(result)
                    except Exception:
                        logger.warning(f"Function {self.name}: result parser failed, falling back to str().")
                        parsed = [Content.from_text(str(result))]
                if isinstance(parsed, str):
                    parsed = [Content.from_text(parsed)]
                if self._result_postprocessor is not None:
                    parsed = self._result_postprocessor.postprocess(parsed, effective_context, self)
                if (
                    isinstance(carrier, _FunctionResultCarrier)
                    and carrier.result_adapter is not None
                    and effective_context is not None
                ):
                    result_adapter = carrier.result_adapter
                    carrier.result_adapter = None
                    parsed = result_adapter.postprocess(parsed, effective_context, self)
                logger.info(f"Function {self.name} succeeded.")
                if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
                    result_str = "\n".join(c.text or "" for c in parsed if c.type == "text") or str(parsed)
                    logger.debug(f"Function result: {result_str}")
                    if emit_tool_call_attrs:
                        span.set_attribute(OtelAttr.TOOL_RESULT, result_str)
                return parsed
            finally:
                duration = (end_time_stamp or perf_counter()) - start_time_stamp
                span.set_attribute(OtelAttr.MEASUREMENT_FUNCTION_INVOCATION_DURATION, duration)
                self._invocation_duration_histogram.record(duration, attributes=metric_attributes)
                logger.info("Function duration: %fs", duration)

    @property
    def _input_schema(self) -> dict[str, Any]:
        """Get the input schema, generating it lazily if needed."""
        if self._input_schema_cached is None:
            if self.input_model is not None:
                # Try to rebuild the model in case it has forward references
                with suppress(Exception):
                    self.input_model.model_rebuild(force=True, raise_errors=False)
                self._input_schema_cached = self.input_model.model_json_schema()
            else:
                self._input_schema_cached = {}
        return self._input_schema_cached

    def parameters(self) -> dict[str, Any]:
        """Create the JSON schema of the parameters.

        Returns:
            A dictionary containing the JSON schema for the function's parameters,
            with deterministic recursive sorting to preserve prompt cache stability.
            The result is cached after the first call for performance.
        """
        if self._cached_parameters is None:
            raw_schema = self._input_schema
            canonical = _canonicalize_schema(raw_schema) if isinstance(raw_schema, dict) else raw_schema
            self._cached_parameters = canonical if isinstance(canonical, dict) else {}
        return self._cached_parameters

    @staticmethod
    def _make_dumpable(value: Any) -> Any:
        """Recursively convert a value to a JSON-dumpable form."""
        from ._types import Content

        if isinstance(value, (list, tuple)):
            list_value = cast(list[object] | tuple[object, ...], value)
            return [FunctionTool._make_dumpable(item) for item in list_value]
        if isinstance(value, dict):
            dict_value = cast(dict[object, object], value)
            return {key: FunctionTool._make_dumpable(item) for key, item in dict_value.items()}
        if isinstance(value, Content):
            return value.to_dict(exclude={"raw_representation", "additional_properties"})
        if isinstance(value, BaseModel):
            return FunctionTool._dump_model(value)
        if hasattr(value, "to_dict"):
            return value.to_dict()
        if hasattr(value, "text") and isinstance(value.text, str):
            return value.text
        return value

    @staticmethod
    def _dump_model(model: BaseModel) -> Any:
        """Dump a Pydantic model in JSON mode.

        JSON mode applies enum, datetime and UUID encoding and JSON-only serializers, and values it
        doesn't know become their str() form. Pydantic versions without ``model_dump(..., fallback=...)``
        get the same output from ``to_jsonable_python(..., serialize_unknown=True)``. If Pydantic still
        can't dump the model (bytes that aren't valid UTF-8, a reference cycle), a placeholder is returned,
        so no part of the model is sent without its serializers and exclusions.
        """
        try:
            if _MODEL_DUMP_HAS_FALLBACK:
                return model.model_dump(mode="json", fallback=str)
            return to_jsonable_python(model, by_alias=False, serialize_unknown=True)
        except Exception as exception:
            logger.warning(
                "Replacing %s in the tool result with a placeholder: it can't be serialized as JSON (%s).",
                type(model).__name__,
                type(exception).__name__,
            )
            return f"[{type(model).__name__} could not be serialized as JSON]"

    @staticmethod
    def parse_result(result: Any) -> list[Content]:
        """Convert a raw function return value to a list of Content items.

        Every tool result is represented as a uniform ``list[Content]``.  Text
        results become ``Content(type="text")``, rich media (images, audio,
        files) are preserved as-is, and arbitrary objects are serialized to JSON
        text.

        This is called automatically by :meth:`invoke` before returning the result,
        ensuring that the result stored in ``Content.from_function_result`` is
        already in a form that can be passed directly to LLM APIs.

        Args:
            result: The raw return value from the wrapped function.

        Returns:
            A list of Content items representing the tool output.
        """
        from ._types import Content

        if result is None:
            return [Content.from_text("")]
        if isinstance(result, str):
            return [Content.from_text(result)]
        if isinstance(result, Content):
            return [result]
        if isinstance(result, (list, tuple)) and any(isinstance(item, Content) for item in result):  # type: ignore[reportUnknownVariableType]
            parsed_items: list[Content] = []
            for item in result:  # type: ignore[reportUnknownVariableType]
                if isinstance(item, Content):
                    parsed_items.append(item)
                else:
                    dumpable = FunctionTool._make_dumpable(item)
                    text = dumpable if isinstance(dumpable, str) else json.dumps(dumpable, default=str)
                    parsed_items.append(Content.from_text(text))
            return parsed_items
        dumpable = FunctionTool._make_dumpable(result)
        if isinstance(dumpable, str):
            return [Content.from_text(dumpable)]
        return [Content.from_text(json.dumps(dumpable, default=str))]

    def to_json_schema_spec(self) -> dict[str, Any]:
        """Convert a FunctionTool to the JSON Schema function specification format.

        Returns:
            A dictionary containing the function specification in JSON Schema format.
        """
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters(),
            },
        }

    @override
    def to_dict(self, *, exclude: set[str] | None = None, exclude_none: bool = True) -> dict[str, Any]:
        as_dict = super().to_dict(exclude=exclude, exclude_none=exclude_none)
        if not (exclude and "input_model" in exclude):
            as_dict["input_model"] = self.parameters()  # Use cached parameters()
        excluded_fields = self.DEFAULT_EXCLUDE | (exclude or set())
        for field_name in ("invocation_count", "invocation_exception_count"):
            if field_name not in excluded_fields:
                as_dict[field_name] = getattr(self, field_name)
        return as_dict


ToolTypes: TypeAlias = FunctionTool | MCPTool | Mapping[str, Any] | object


def _raise_duplicate_tool_name(tool_name: str, duplicate_error_message: str | None = None) -> None:
    message = duplicate_error_message or "Tool names must be unique."
    raise ValueError(f"Duplicate tool name '{tool_name}'. {message}")


def _append_unique_tools(
    existing_tools: list[ToolTypes],
    new_tools: Sequence[ToolTypes],
    *,
    duplicate_error_message: str | None = None,
) -> list[ToolTypes]:
    seen_by_name: dict[str, ToolTypes] = {}
    for tool_item in existing_tools:
        if tool_name := _get_tool_name(tool_item):
            seen_by_name[tool_name] = tool_item

    for tool_item in new_tools:
        tool_name = _get_tool_name(tool_item)
        if tool_name is None:
            existing_tools.append(tool_item)
            continue

        existing_tool = seen_by_name.get(tool_name)
        if existing_tool is None:
            seen_by_name[tool_name] = tool_item
            existing_tools.append(tool_item)
            continue

        if existing_tool is tool_item:
            continue

        _raise_duplicate_tool_name(tool_name, duplicate_error_message)

    return existing_tools


def _ensure_unique_tool_names(
    tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]],
    *,
    duplicate_error_message: str | None = None,
) -> list[ToolTypes]:
    normalized_tools = normalize_tools(tools)
    return _append_unique_tools([], normalized_tools, duplicate_error_message=duplicate_error_message)


def normalize_tools(
    tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None,
) -> list[ToolTypes]:
    """Normalize tool inputs while preserving non-callable tool objects.

    Args:
        tools: A single tool or sequence of tools.

    Returns:
        A normalized list where callable inputs are converted to ``FunctionTool``
        using :func:`tool`, and existing tool objects are passed through unchanged.

    Tool-collection wrappers are flattened in two forms:

    - non-tool, non-callable iterables
    - mapping-like objects that expose a ``.tools`` collection (for example
      ``ToolboxVersionObject`` from azure-ai-projects)

    This lets callers write ``tools=[toolbox, my_func]`` and have the
    toolbox's contents spread in alongside individual tools.
    """
    if not tools:
        return []

    if isinstance(tools, (str, bytes, bytearray, Mapping)) or not isinstance(tools, Sequence):
        tools = cast(list[ToolTypes | Callable[..., Any]], [tools])

    from ._mcp import MCPTool

    normalized: list[ToolTypes] = []
    for tool_item in tools:  # type: ignore[reportUnknownVariableType]
        # check known types, these are also callable, so we need to do that first
        if isinstance(tool_item, FunctionTool):
            normalized.append(tool_item)
            continue
        if isinstance(tool_item, dict):
            normalized.append(tool_item)  # type: ignore[reportUnknownArgumentType]
            continue
        if isinstance(tool_item, MCPTool):
            normalized.append(tool_item)
            continue
        if callable(tool_item):  # type: ignore[reportUnknownArgumentType]
            normalized.append(tool(tool_item))
            continue
        # Mapping-like tool collections (for example ToolboxVersionObject) are
        # not flattened by the generic Iterable branch below because they are
        # also Mapping instances. If they expose a ``tools`` collection, spread
        # that collection into the normalized list.
        collection_tools = getattr(tool_item, "tools", None)  # type: ignore[reportUnknownArgumentType]
        if isinstance(collection_tools, Iterable) and not isinstance(
            collection_tools, (str, bytes, bytearray, Mapping)
        ):
            normalized.extend(normalize_tools(list(collection_tools)))  # type: ignore[reportUnknownArgumentType]
            continue
        # Tool-collection wrapper (e.g. FoundryToolbox): a non-tool, non-callable
        # iterable. Flatten its contents so ``tools=[toolbox, my_func]`` works.
        # Strings, mappings, and Pydantic BaseModel are excluded — BaseModel
        # instances iterate over (field, value) tuples, not tools, so they
        # should pass through as leaf tool specs (handled below).
        if isinstance(tool_item, Iterable) and not isinstance(tool_item, (str, bytes, bytearray, Mapping, BaseModel)):
            normalized.extend(normalize_tools(list(tool_item)))  # type: ignore[reportUnknownArgumentType]
            continue
        normalized.append(tool_item)  # type: ignore[reportUnknownArgumentType]
    return normalized


# region AI Function Decorator


def _parse_annotation(annotation: Any) -> Any:
    """Parse a type annotation and return the corresponding type.

    If the second annotation (after the type) is a string, then we convert that to a Pydantic Field description.
    The rest are returned as-is, allowing for multiple annotations.

    Literal types are returned as-is to preserve their enum-like values.

    Args:
        annotation: The type annotation to parse.

    Returns:
        The parsed annotation, potentially wrapped in Annotated with a Field.
    """
    origin = get_origin(annotation)
    if origin is not None:
        # Literal types should be returned as-is - their args are the allowed values,
        # not type annotations to be parsed. For example, Literal["Data", "Security"]
        # has args ("Data", "Security") which are the valid string values.
        if origin is Literal:
            return annotation

        args = get_args(annotation)
        # For other generics, return the origin type (e.g., list for List[int])
        if len(args) > 1 and isinstance(args[1], str):
            # Create a new Annotated type with the updated Field
            args_list = list(args)
            if len(args_list) == 2:
                return Annotated[args_list[0], Field(description=args_list[1])]
            return Annotated[args_list[0], Field(description=args_list[1]), tuple(args_list[2:])]
    return annotation


def _matches_json_schema_type(value: Any, schema_type: str) -> bool:
    """Check a value against a simple JSON schema primitive type."""
    match schema_type:
        case "string":
            return isinstance(value, str)
        case "integer":
            # JSON Schema "integer" is a number without a fraction, so 3.0
            # is valid (#9843). bool is not an integer here.
            return (isinstance(value, int) and not isinstance(value, bool)) or (
                isinstance(value, float) and value.is_integer()
            )
        case "number":
            return (isinstance(value, int | float)) and not isinstance(value, bool)
        case "boolean":
            return isinstance(value, bool)
        case "array":
            return isinstance(value, list)
        case "object":
            return isinstance(value, dict)
        case "null":
            return value is None
        case _:
            return True


def _normalize_json_schema_value(value: Any, allowed_types: list[str]) -> Any:
    """Coerce a value to the type the schema asked for, where JSON is looser.

    JSON has a single number type, so a model sends ``3.0`` for a parameter the
    schema declares as ``integer``. Accepting it is only half the fix: a tool that
    runs ``range(count)`` or indexes with it still raises on a float. Whole-number
    floats become ``int`` when ``integer`` is the only numeric type allowed. When
    ``number`` is allowed too the value's own type is the answer, so nothing is
    narrowed to fit a declaration that also permits fractions.
    """
    if isinstance(value, float) and value.is_integer() and "integer" in allowed_types and "number" not in allowed_types:
        return int(value)
    return value


def _validate_arguments_against_schema(
    *,
    arguments: Mapping[str, Any],
    schema: Mapping[str, Any],
    tool_name: str,
) -> dict[str, Any]:
    """Run lightweight, top-level argument checks for schema-supplied tools."""
    parsed_arguments = dict(arguments)

    required_fields = [field for field in schema.get("required", []) if isinstance(field, str)]
    missing_fields = [field for field in required_fields if field not in parsed_arguments]
    if missing_fields:
        raise _FunctionArgumentValidationError(
            f"Missing required argument(s) for '{tool_name}': {', '.join(sorted(missing_fields))}",
            safe_message=_format_schema_validation_diagnostic(
                tool_name=tool_name,
                schema=schema,
                reason="missing",
                fields=missing_fields,
            ),
        )

    properties: Mapping[str, Any] = schema.get("properties", {})
    if schema.get("additionalProperties") is False:
        unexpected_fields = sorted(field for field in parsed_arguments if field not in properties)
        if unexpected_fields:
            raise _FunctionArgumentValidationError(
                f"Unexpected argument(s) for '{tool_name}': {', '.join(unexpected_fields)}",
                safe_message=_format_schema_validation_diagnostic(
                    tool_name=tool_name,
                    schema=schema,
                    reason="unexpected",
                ),
            )

    for field_name, field_value in list(parsed_arguments.items()):
        if not isinstance(properties.get(field_name), dict):
            continue

        enum_values = properties.get(field_name, {}).get("enum")
        if isinstance(enum_values, list) and enum_values and field_value not in enum_values:
            raise _FunctionArgumentValidationError(
                f"Invalid value for '{field_name}' in '{tool_name}': value is not in {enum_values!r}",
                safe_message=_format_schema_validation_diagnostic(
                    tool_name=tool_name,
                    schema=schema,
                    reason="enum",
                    fields=[field_name],
                ),
            )

        schema_type = properties.get(field_name, {}).get("type")
        if isinstance(schema_type, str):
            if not _matches_json_schema_type(field_value, schema_type):
                raise _FunctionArgumentValidationError(
                    f"Invalid type for '{field_name}' in '{tool_name}': "
                    f"expected {schema_type}, got {type(field_value).__name__}",
                    safe_message=_format_schema_validation_diagnostic(
                        tool_name=tool_name,
                        schema=schema,
                        reason="type",
                        fields=[field_name],
                    ),
                )
            parsed_arguments[field_name] = _normalize_json_schema_value(field_value, [schema_type])
            continue

        if isinstance(schema_type, list):
            allowed_types: list[str] = [item for item in schema_type if isinstance(item, str)]  # type: ignore[reportUnknownVariableType]
            if allowed_types and not any(_matches_json_schema_type(field_value, item) for item in allowed_types):
                raise _FunctionArgumentValidationError(
                    f"Invalid type for '{field_name}' in '{tool_name}': expected one of "
                    f"{allowed_types}, got {type(field_value).__name__}",
                    safe_message=_format_schema_validation_diagnostic(
                        tool_name=tool_name,
                        schema=schema,
                        reason="type",
                        fields=[field_name],
                    ),
                )
            parsed_arguments[field_name] = _normalize_json_schema_value(field_value, allowed_types)

    return parsed_arguments


@overload
def tool(
    func: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
    schema: type[BaseModel] | Mapping[str, Any] | None = None,
    approval_mode: ApprovalMode | None = None,
    kind: str | None = None,
    max_invocations: int | None = None,
    max_invocation_exceptions: int | None = None,
    additional_properties: dict[str, Any] | None = None,
    result_parser: Callable[[Any], str | list[Content]] | _SkipParsingSentinel | None = None,
) -> FunctionTool: ...


@overload
def tool(
    func: None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    schema: type[BaseModel] | Mapping[str, Any] | None = None,
    approval_mode: ApprovalMode | None = None,
    kind: str | None = None,
    max_invocations: int | None = None,
    max_invocation_exceptions: int | None = None,
    additional_properties: dict[str, Any] | None = None,
    result_parser: Callable[[Any], str | list[Content]] | _SkipParsingSentinel | None = None,
) -> Callable[[Callable[..., Any]], FunctionTool]: ...


def tool(
    func: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    schema: type[BaseModel] | Mapping[str, Any] | None = None,
    approval_mode: ApprovalMode | None = None,
    kind: str | None = None,
    max_invocations: int | None = None,
    max_invocation_exceptions: int | None = None,
    additional_properties: dict[str, Any] | None = None,
    result_parser: Callable[[Any], str | list[Content]] | _SkipParsingSentinel | None = None,
) -> FunctionTool | Callable[[Callable[..., Any]], FunctionTool]:
    """Decorate a function to turn it into a FunctionTool that can be passed to models and executed automatically.

    This decorator creates a Pydantic model from the function's signature,
    which will be used to validate the arguments passed to the function
    and to generate the JSON schema for the function's parameters.

    To add descriptions to parameters, use the ``Annotated`` type from ``typing``
    with a string description as the second argument. You can also use Pydantic's
    ``Field`` class for more advanced configuration.

    Alternatively, you can provide an explicit schema via the ``schema`` parameter
    to bypass automatic inference from the function signature.

    Args:
        func: The function to decorate. This parameter enables the decorator to be used
            both with and without parentheses: ``@tool`` directly decorates the function,
            while ``@tool()`` or ``@tool(name="custom")`` returns a decorator. For
            declaration-only tools (no implementation), use :class:`FunctionTool` directly
            with ``func=None``—see the example below.

    Keyword Args:
        name: The name of the function. If not provided, the function's ``__name__``
            attribute will be used.
        description: A description of the function. If not provided, the function's
            docstring will be used.
        schema: An explicit input schema for the function. This can be a Pydantic
            ``BaseModel`` subclass or a JSON schema dictionary (``Mapping[str, Any]``).
            Dictionary schemas are passed through to providers and receive only
            lightweight top-level checks for ``required``, ``additionalProperties:
            false``, property ``enum``, and primitive property ``type``. Nested
            constraints, compositions such as ``oneOf``, references such as ``$ref``,
            and other JSON Schema keywords are not comprehensively enforced at runtime.
            Use a Pydantic model when runtime validation matters. Dictionary schemas are
            intended for trusted settings and non-sensitive functions and must not be
            treated as an authorization or security boundary.
            When provided, the schema is used instead of inferring one from the
            function's signature. Defaults to ``None`` (infer from signature).
        approval_mode: Whether or not approval is required to run this tool.
            Default is that approval is NOT required (``"never_require"``).
        kind: Optional provider-agnostic tool classification.
        max_invocations: The maximum number of times this function can be invoked
            across the **lifetime of this tool instance**. If None (default), there is
            no limit. Should be at least 1. For per-request limits, use
            ``FunctionInvocationConfiguration["max_function_calls"]`` instead.
        max_invocation_exceptions: The maximum number of exceptions allowed during invocations.
            If None, there is no limit, should be at least 1.
        additional_properties: Additional properties to set on the function.
        result_parser: An optional callable with signature ``Callable[[Any], str | list[Content]]`` that
            overrides the default result parsing. When provided, this callable converts the
            raw function return value to a string or content items instead of using the built-in
            :meth:`FunctionTool.parse_result`. Exceptions raised by a custom parser propagate
            from :meth:`FunctionTool.invoke`; the raw result is not used as a fallback.
            Handle recoverable conversion errors inside the parser if a fallback is needed.
            Depending on your function, it may be easiest to do the serialization directly in the function body rather
            than providing a custom ``result_parser``.

    Note:
        The auto-invocation flow evaluates ``approval_mode`` when it classifies the function-call batch.
        A call classified as requiring approval waits for an approved response before execution.
        Direct calls to :meth:`FunctionTool.invoke` do not enforce ``approval_mode``.

        With an authoritative ``AgentSession``, a mixed approval batch defers local execution until its
        required responses arrive. Known local calls that need no approval at the initial batch
        classification are stored as implicitly allowed without a prompt. Changing a tool's
        ``approval_mode`` before resume does not revoke that recorded allowance. The allowance covers
        only the recorded call in that batch; newly classified calls use the current tool policy.

        Resume uses the recorded name and arguments with the current tool registry. Function and security
        middleware checks still apply. Local calls deferred only for Host input, without an approval batch,
        are reclassified against current tool policy on resume.

    Example:

        .. code-block:: python

            from agent_framework import tool
            from typing import Annotated


            @tool(approval_mode="never_require")
            def tool_example(
                arg1: Annotated[str, "The first argument"],
                arg2: Annotated[int, "The second argument"],
            ) -> str:
                # An example function that takes two arguments and returns a string.
                return f"arg1: {arg1}, arg2: {arg2}"


            # the same function but with approval required to run
            @tool(approval_mode="always_require")
            def tool_example(
                arg1: Annotated[str, "The first argument"],
                arg2: Annotated[int, "The second argument"],
            ) -> str:
                # An example function that takes two arguments and returns a string.
                return f"arg1: {arg1}, arg2: {arg2}"


            # With custom name and description
            @tool(name="custom_weather", description="Custom weather function")
            def another_weather_func(location: str) -> str:
                return f"Weather in {location}"


            # Async functions are also supported
            @tool(approval_mode="never_require")
            async def async_get_weather(location: str) -> str:
                '''Get weather asynchronously.'''
                # Simulate async operation
                return f"Weather in {location}"


            # With an explicit Pydantic model schema
            from pydantic import BaseModel, Field


            class WeatherInput(BaseModel):
                location: Annotated[str, Field(description="City name")]
                unit: str = "celsius"


            @tool(schema=WeatherInput)
            def get_weather(location: str, unit: str = "celsius") -> str:
                '''Get weather for a location.'''
                return f"Weather in {location}: 22 {unit}"


            # Declaration-only tool (no implementation)
            # Use FunctionTool directly when you need a tool declaration without
            # an executable function. The agent can request this tool, but it won't
            # be executed automatically. Useful for testing agent reasoning or when
            # the implementation is handled externally (e.g., client-side rendering).
            from agent_framework import FunctionTool

            declaration_only_tool = FunctionTool(
                name="get_current_time",
                description="Get the current time in ISO 8601 format.",
                func=None,  # Explicitly no implementation - makes declaration_only=True
            )

    """

    def decorator(func: Callable[..., Any]) -> FunctionTool:
        @wraps(func)
        def wrapper(f: Callable[..., Any]) -> FunctionTool:
            tool_name: str = name or getattr(f, "__name__", "unknown_function")
            tool_desc: str = description or (f.__doc__ or "")
            return FunctionTool(
                name=tool_name,
                description=tool_desc,
                approval_mode=approval_mode,
                kind=kind,
                max_invocations=max_invocations,
                max_invocation_exceptions=max_invocation_exceptions,
                additional_properties=additional_properties or {},
                func=f,
                input_model=schema,
                result_parser=result_parser,
            )

        return wrapper(func)

    return decorator(func) if func else decorator


# region Function Invoking Chat Client


class FunctionInvocationConfiguration(TypedDict, total=False):
    """Configuration for function invocation in chat clients.

    The configuration controls the tool execution loop that runs when the model
    requests function calls. Key settings:

    - ``enabled``: Master switch for the function invocation loop.
    - ``max_iterations``: Limits the number of **LLM roundtrips** (iterations).
      Each iteration may execute one or more function calls in parallel, so
      this does *not* directly limit the total number of function executions.
    - ``max_function_calls``: Limits the **total number of individual function
      invocations** across all iterations within a single request. This is the
      primary knob for controlling cost and preventing runaway tool usage. When
      the limit is reached, the loop stops invoking tools and forces the model
      to produce a text response. Default is ``None`` (unlimited).

      This is a **best-effort** limit: it is checked *after* each batch of
      parallel tool calls completes, not before. If the model requests 20
      parallel calls in a single iteration and the limit is 10, all 20 will
      execute before the loop stops.
    - ``max_duration_seconds``: Wall-clock time budget (in seconds) for the
      entire function-invocation loop, measured cumulatively across approval
      round-trips. When exceeded, the loop disables further tool calls and
      forces the model to produce a text response, reusing the same
      graceful-degradation path as ``max_function_calls``. Default is
      ``None`` (no time limit).

      This is a **best-effort** limit: the clock is checked *after* each batch
      of tool calls completes. The budget includes time spent waiting for human
      approval responses — this is intentional so that long-running unattended
      sessions are always bounded, even if individual approval steps are slow.
    - ``max_consecutive_errors_per_request``: How many consecutive errors
      before abandoning the tool loop for this request.
    - ``allow_concurrent_invocation``: Whether executable calls from one model
      response may run concurrently. Set to ``False`` to execute them in model
      order. Defaults to ``True``.
    - ``terminate_on_unknown_calls``: Whether to raise an error when the model
      requests a function that is not in the tool map.
    - ``additional_tools``: Extra tools available during execution but not
      advertised to the model in the tool list.
    - ``include_detailed_errors``: Whether to include exception details in the
      function result returned to the model. Exception text may contain sensitive
      information regardless of its source, so enable this only for a trusted channel.
    - ``disable_approval_response_binding``: Whether to stop binding inbound local
      tool-approval responses to the approval requests the framework recorded in the
      :class:`~agent_framework.AgentSession`. Binding is enabled by default: a local
      ``function_approval_response`` authorizes execution only when it matches a
      pending request recorded by the framework in an authoritative session, so an
      approval replayed or fabricated in caller-supplied message history cannot
      authorize a tool on its own. Hosted (provider-issued) approvals are provider
      protocol data and always pass through unchanged. Because the recorded request
      is the authority, resuming a local approval requires the caller to pass the
      same ``AgentSession`` back on the next run; a run with no session cannot resume
      one. Replaying a transcript whose approval already has a terminal result is
      unaffected: such an approval is settled history and can no longer execute
      anything, so it is left in place. Set this to ``True`` only when equivalent
      binding is enforced elsewhere.

    Note:
        ``max_iterations``, ``max_function_calls``, and ``max_duration_seconds``
        are complementary limits. ``max_iterations`` caps the number of model
        round-trips, ``max_function_calls`` caps the cumulative number of
        individual tool executions, and ``max_duration_seconds`` caps cumulative
        elapsed wall time. When multiple limits trigger in the same batch, the
        stop reason is assigned to whichever condition is detected first in
        execution order (duration is checked before the call-count check).

    Example:
        .. code-block:: python

            from agent_framework.openai import OpenAIChatClient

            client = OpenAIChatClient(api_key="your_api_key")

            # Limit to 5 LLM roundtrips, 20 total function executions,
            # and a 30-second wall-clock budget.
            client.function_invocation_configuration["max_iterations"] = 5
            client.function_invocation_configuration["max_function_calls"] = 20
            client.function_invocation_configuration["max_duration_seconds"] = 30.0
    """

    enabled: bool
    max_iterations: int
    max_function_calls: int | None
    max_duration_seconds: float | None
    max_consecutive_errors_per_request: int
    terminate_on_unknown_calls: bool
    additional_tools: Sequence[FunctionTool]
    include_detailed_errors: bool
    allow_concurrent_invocation: bool
    disable_approval_response_binding: bool


def normalize_function_invocation_configuration(
    config: FunctionInvocationConfiguration | None,
) -> FunctionInvocationConfiguration:
    normalized: FunctionInvocationConfiguration = {
        "enabled": True,
        "max_iterations": DEFAULT_MAX_ITERATIONS,
        "max_function_calls": None,
        "max_duration_seconds": None,
        "max_consecutive_errors_per_request": DEFAULT_MAX_CONSECUTIVE_ERRORS_PER_REQUEST,
        "terminate_on_unknown_calls": False,
        "additional_tools": [],
        "include_detailed_errors": False,
        "allow_concurrent_invocation": True,
        "disable_approval_response_binding": False,
    }
    if config:
        normalized.update(config)
    if normalized["max_iterations"] < 1:
        raise ValueError("max_iterations must be at least 1.")
    if normalized["max_function_calls"] is not None and normalized["max_function_calls"] < 1:
        raise ValueError("max_function_calls must be at least 1 or None.")
    if normalized["max_duration_seconds"] is not None and not (normalized["max_duration_seconds"] > 0):
        raise ValueError("max_duration_seconds must be greater than 0 or None.")
    if normalized["max_consecutive_errors_per_request"] < 0:
        raise ValueError("max_consecutive_errors_per_request must be 0 or more.")
    return normalized


def _function_execution_error_result(
    function_call: Content,
    tool_name: str,
    exception: Exception,
    config: FunctionInvocationConfiguration,
    context: FunctionInvocationContext | None = None,
) -> Content:
    from .observability import OBSERVABILITY_SETTINGS

    include_detailed_errors = config.get("include_detailed_errors", False)
    recommendation = "" if include_detailed_errors else " Set include_detailed_errors=True for the full detail."
    if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
        logger.warning(
            "Function '%s' raised an exception; returning an error result to the model.%s Exception: %r",
            tool_name,
            recommendation,
            exception,
        )
    else:
        logger.warning(
            "Function '%s' raised an exception; returning an error result to the model.%s",
            tool_name,
            recommendation,
        )
    message = "Error: Function failed."
    if include_detailed_errors:
        message = f"{message} Exception: {exception}"
    return _finalize_function_result(
        call_id=function_call.call_id,  # type: ignore[arg-type]
        id=function_call.id,
        result=message,
        exception=str(exception),
        base_additional_properties=function_call.additional_properties,
        context=context,
    )


def _function_argument_validation_error_result(
    function_call: Content,
    exception: _FunctionArgumentValidationError,
    config: FunctionInvocationConfiguration,
    context: FunctionInvocationContext | None = None,
) -> Content:
    """Build the stable tool result for argument-validation failures."""
    from ._types import Content

    exception_message = (
        exception.redacted_message
        if context is not None and _SECURITY_ARGUMENTS_SNAPSHOT_CONTEXT_KEY in context.metadata
        else str(exception)
    )
    message = "Error: Argument parsing failed."
    if context is None or _SECURITY_ARGUMENTS_SNAPSHOT_CONTEXT_KEY not in context.metadata:
        message = f"{_VALIDATION_ERROR_PREFIX}{exception.safe_message}"
    if config.get("include_detailed_errors", False):
        message = "Error: Argument parsing failed."
        message = f"{message} Exception: {exception_message}"
    return Content.from_function_result(
        call_id=function_call.call_id,  # type: ignore[arg-type]
        id=function_call.id,
        result=message,
        exception=exception_message,
        additional_properties=function_call.additional_properties,
    )


def _replacement_arguments(tool: FunctionTool, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Return middleware-repaired arguments in the JSON form a replacement approval request holds.

    The request is persisted with the session, so its arguments must be JSON-native. Approving it
    prepares the JSON arguments again, so they must reproduce the repaired values exactly. JSON
    cannot carry a datetime's ``fold`` or a UUID's ``is_safe``, and offsets parse into pydantic's
    own time zone type; for such values every approval would only lead to another replacement.
    """
    from ._middleware import MiddlewareFailure

    message = (
        "Function arguments changed after approval to values a replacement approval request cannot "
        "represent exactly. Middleware should produce the values the tool's input model parses from JSON."
    )
    try:
        json_arguments = cast(dict[str, Any], to_jsonable_python(dict(arguments)))
    except Exception as exc:
        # Not only PydanticSerializationError: bytes that are not UTF-8 raise UnicodeDecodeError, a
        # circular value raises ValueError, and a value that runs code while it is serialized can
        # raise anything. None of them can be represented, so all of them fail closed the same way.
        raise MiddlewareFailure(message) from exc
    try:
        repaired = tool._prepare_arguments(arguments)  # pyright: ignore[reportPrivateUsage]
    except _FunctionArgumentValidationError:
        # Arguments that do not validate (such as approval-visible security placeholders, or a
        # short-circuited repair) produce no values to reproduce.
        return json_arguments
    try:
        reproduced = tool._prepare_arguments(json_arguments)  # pyright: ignore[reportPrivateUsage]
    except _FunctionArgumentValidationError as exc:
        raise MiddlewareFailure(message) from exc
    if _argument_comparison_token(reproduced) != _argument_comparison_token(repaired):
        raise MiddlewareFailure(message)
    return json_arguments


def _replacement_approval_request(
    function_call: Content,
    arguments: Mapping[str, Any],
    tool: FunctionTool,
) -> Content:
    """Create a new approval generation for middleware-repaired arguments."""
    from ._types import Content

    call_id = function_call.call_id
    if call_id is None:
        raise KeyError(f'Function "{function_call.name}" is missing call_id.')
    occurrence_id = function_call.id or call_id
    request_id = f"{occurrence_id}:replacement:{uuid4().hex}"
    repaired_call = Content.from_function_call(
        call_id=call_id,
        name=function_call.name,  # type: ignore[arg-type]
        arguments=_replacement_arguments(tool, arguments),
        id=occurrence_id,
        annotations=copy.deepcopy(function_call.annotations),
        additional_properties=copy.deepcopy(function_call.additional_properties),
    )
    return Content.from_function_approval_request(
        id=request_id,
        function_call=repaired_call,
        additional_properties={
            _APPROVAL_REQUEST_ID_KEY: request_id,
            "_replacement_approval_request": True,
            "reason": "Function arguments changed after approval.",
        },
    )


def _finalize_function_result(
    *,
    call_id: str,
    id: str | None = None,
    result: Any,
    base_additional_properties: Mapping[str, Any] | None = None,
    exception: str | None = None,
    context: FunctionInvocationContext | None = None,
) -> Content:
    """Build the stable function-result wrapper and apply private Host metadata."""
    from ._types import Content, merge_additional_properties

    carrier: _FunctionResultCarrier | None = None
    if context is not None:
        raw_carrier = context.metadata.pop(_FUNCTION_RESULT_CARRIER_CONTEXT_KEY, None)
        if isinstance(raw_carrier, _FunctionResultCarrier):
            carrier = raw_carrier

    additional_properties = dict(base_additional_properties or {})
    if carrier is not None:
        for key in carrier.exclusive_outer_keys:
            additional_properties.pop(key, None)
        additional_properties = merge_additional_properties(
            additional_properties,
            carrier.additional_properties,
        )

    function_result = Content.from_function_result(
        call_id=call_id,
        id=id,
        result=result,
        exception=exception,
        additional_properties=additional_properties,
    )
    if carrier is not None and function_result.items is not None:
        updated_items = list(function_result.items)
        for index, item in enumerate(updated_items):
            updated_item = copy.copy(item)
            updated_item.additional_properties = dict(updated_item.additional_properties)
            for key in carrier.exclusive_outer_keys | carrier.exclusive_item_keys:
                updated_item.additional_properties.pop(key, None)
            is_hidden_variable_reference = (
                updated_item.type == "text" and updated_item.additional_properties.get("_variable_reference") is True
            )
            if not is_hidden_variable_reference:
                updated_item.additional_properties = merge_additional_properties(
                    updated_item.additional_properties,
                    carrier.item_additional_properties,
                )
            updated_items[index] = updated_item
        function_result.items = updated_items

    if exception is not None and carrier is not None and carrier.error_result_finalizer is not None:
        carrier.error_result_finalizer()
    return function_result


def _termination_result(call: Content, result: Any, context: FunctionInvocationContext | None = None) -> Content:
    """Keep terminal results and pause controls intact; ordinary content is the payload of this call's result."""
    from ._types import Content

    if isinstance(result, Content):
        if result.type in ("function_result", "function_approval_request") or result.user_input_request:
            return result
        result = [result]
    return _finalize_function_result(
        call_id=call.call_id,  # type: ignore[arg-type]
        id=call.id,
        result=result,
        base_additional_properties=call.additional_properties,
        context=context,
    )


async def _auto_invoke_function(
    function_call_content: Content,
    custom_args: dict[str, Any] | None = None,
    *,
    classified_without_approval: bool = False,
    config: FunctionInvocationConfiguration,
    tool_map: dict[str, FunctionTool],
    invocation_session: AgentSession | None = None,
    middleware_pipeline: FunctionMiddlewarePipeline | None = None,
    live_tools: list[ToolTypes] | None = None,
    host_payload_budget: _FunctionResultPayloadBudget | None = None,
) -> Content:
    """Invoke a function call requested by the agent, applying middleware that is defined.

    Args:
        function_call_content: The function call content from the model.
        custom_args: Additional custom arguments to merge with parsed arguments.
        classified_without_approval: Whether this invocation was classified in the no-approval path.

    Keyword Args:
        config: The function invocation configuration.
        tool_map: A mapping of tool names to FunctionTool instances.
        invocation_session: The agent session for this invocation, if any.
        middleware_pipeline: Optional middleware pipeline to apply during execution.
        live_tools: The live, mutable tools list for the current agent run, exposed on
            the FunctionInvocationContext so tools can add/remove tools at runtime.
        host_payload_budget: Shared request budget for retained Host-only function result payloads.

    Returns:
        The function result content.

    Raises:
        KeyError: If the requested function is not found in the tool map.
        MiddlewareTermination: If middleware requests loop termination.
        MiddlewareFailure: If middleware (or the tool) aborts the run fail-closed.
            Unlike ordinary exceptions, which are converted into tool-error results,
            this explicit signal is re-raised so it propagates to the run's caller.
        UserInputRequiredException: If the tool requires user input to proceed.
    """
    from ._types import Content

    # Note: The scenarios for approval_mode="always_require", declaration_only, and
    # terminate_on_unknown_calls are all handled in _try_execute_function_calls before
    # this function is called. This function only handles the actual execution of approved,
    # non-declaration-only functions.

    approval_response: Content | None = None

    if function_call_content.type == "function_call":
        tool = tool_map.get(function_call_content.name)  # type: ignore[arg-type]
        # Tool should exist because _try_execute_function_calls validates this
        if tool is None:
            exc = KeyError(f'Function "{function_call_content.name}" not found.')
            return Content.from_function_result(
                call_id=function_call_content.call_id,  # type: ignore[arg-type]
                result=f'Error: Requested function "{function_call_content.name}" not found.',
                exception=str(exc),
                additional_properties=function_call_content.additional_properties,
            )
    else:
        # Note: Unapproved tools (approved=False) are handled in _replace_approval_contents_with_results
        # and never reach this function, so we only handle approved=True cases here.
        approved_function_call = function_call_content.function_call
        if (
            approved_function_call is None
            or approved_function_call.type != "function_call"
            or approved_function_call.name is None
        ):
            return function_call_content
        tool = tool_map.get(approved_function_call.name)
        if tool is None:
            # we assume it is a hosted tool
            return function_call_content

        approval_response = function_call_content
        function_call_content = approved_function_call

    parsed_args: dict[str, Any] = dict(function_call_content.parse_arguments() or {})

    # Filter out internal framework kwargs before passing to tools.
    # conversation_id is an internal tracking ID that should not be forwarded to tools.
    runtime_kwargs: dict[str, Any] = {
        key: value
        for key, value in (custom_args or {}).items()
        if key
        not in {
            "_function_middleware_pipeline",
            "middleware",
            "conversation_id",
            _PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY,
            _PARENT_SERVICE_SESSION_STATE_KEYS_CONTEXT_KEY,
            _CLASSIFIED_WITHOUT_APPROVAL_CONTEXT_KEY,
        }
    }
    raw_parent_approval_source_ids = (custom_args or {}).get(_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY)
    parent_approval_source_ids: frozenset[str]
    parent_approval_source_ids = (
        cast("frozenset[str]", raw_parent_approval_source_ids)
        if isinstance(raw_parent_approval_source_ids, frozenset)
        else frozenset()
    )
    raw_parent_service_keys = (custom_args or {}).get(_PARENT_SERVICE_SESSION_STATE_KEYS_CONTEXT_KEY)
    parent_service_session_state_keys: frozenset[str] = (
        cast("frozenset[str]", raw_parent_service_keys)
        if isinstance(raw_parent_service_keys, frozenset)
        else frozenset()
    )
    if invocation_session is not None:
        runtime_kwargs["session"] = invocation_session
    args = dict(parsed_args)
    effective_classified_without_approval = classified_without_approval and (
        approval_response is None
        or bool((approval_response.additional_properties or {}).get("_approval_exemption_only"))
    )

    from ._middleware import FunctionInvocationContext, MiddlewareFailure, MiddlewareTermination

    if middleware_pipeline is None or not middleware_pipeline.has_middlewares:
        # No middleware - execute directly
        direct_context = None
        try:
            if getattr(tool, "_context_parameter_name", None):
                direct_context = FunctionInvocationContext(
                    function=tool,
                    arguments=args,
                    session=invocation_session,
                    kwargs=runtime_kwargs.copy(),
                    parent_service_session_state_keys=parent_service_session_state_keys,
                    tools=live_tools,
                )
                direct_context.metadata[_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY] = parent_approval_source_ids
                direct_context.metadata[_CLASSIFIED_WITHOUT_APPROVAL_CONTEXT_KEY] = (
                    effective_classified_without_approval
                )
                if approval_response is not None:
                    direct_context.metadata["approval_response"] = approval_response
                if host_payload_budget is not None:
                    direct_context.metadata[_FUNCTION_RESULT_PAYLOAD_BUDGET_CONTEXT_KEY] = host_payload_budget
            classified_token = _CLASSIFIED_WITHOUT_APPROVAL_CONTEXT.set(effective_classified_without_approval)
            classified_name_token = _CLASSIFIED_WITHOUT_APPROVAL_FUNCTION_NAME_CONTEXT.set(
                function_call_content.name if effective_classified_without_approval else None
            )
            try:
                function_result = await tool.invoke(
                    arguments=args,
                    context=direct_context,
                    tool_call_id=function_call_content.call_id,
                )
            finally:
                _CLASSIFIED_WITHOUT_APPROVAL_FUNCTION_NAME_CONTEXT.reset(classified_name_token)
                _CLASSIFIED_WITHOUT_APPROVAL_CONTEXT.reset(classified_token)
            return _finalize_function_result(
                call_id=function_call_content.call_id,  # type: ignore[arg-type]
                id=function_call_content.id,
                result=function_result,
                base_additional_properties=function_call_content.additional_properties,
                context=direct_context,
            )
        except (MiddlewareFailure, MiddlewareTermination, UserInputRequiredException):
            # Explicit control-flow signals escape the loop, with or without function middleware; only ordinary
            # exceptions are absorbed into tool-error results below.
            raise
        except _FunctionArgumentValidationError as exc:
            return _function_argument_validation_error_result(function_call_content, exc, config)
        except Exception as exc:
            return _function_execution_error_result(function_call_content, tool.name, exc, config, direct_context)
    # Execute through middleware pipeline if available
    arguments_prepared = False
    try:
        args = tool._prepare_arguments(args)  # pyright: ignore[reportPrivateUsage]
        arguments_prepared = True
    except _FunctionArgumentValidationError:
        # Invalid provider arguments are intentionally exposed to middleware so
        # it has a supported opportunity to repair them before final validation.
        pass

    middleware_context = FunctionInvocationContext(
        function=tool,
        arguments=args,
        session=invocation_session,
        kwargs=runtime_kwargs.copy(),
        parent_service_session_state_keys=parent_service_session_state_keys,
        tools=live_tools,
    )
    middleware_context.metadata[_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY] = parent_approval_source_ids
    middleware_context.metadata[_CLASSIFIED_WITHOUT_APPROVAL_CONTEXT_KEY] = effective_classified_without_approval
    if host_payload_budget is not None:
        middleware_context.metadata[_FUNCTION_RESULT_PAYLOAD_BUDGET_CONTEXT_KEY] = host_payload_budget
    middleware_context.metadata[_AUTO_ARGUMENT_PREPARATION_CONTEXT_KEY] = True
    if arguments_prepared:
        middleware_context.metadata[_PREPARED_ARGUMENTS_CONTEXT_KEY] = _PreparedArgumentsState(
            arguments=args,
            token=_argument_comparison_token(args),
        )

    call_id = function_call_content.call_id
    if call_id is None:
        raise KeyError(f'Function "{function_call_content.name}" is missing call_id.')

    # Pass both provider correlation and framework occurrence identity to middleware.
    middleware_context.metadata["call_id"] = call_id
    if function_call_content.id is not None:
        middleware_context.metadata["function_call_occurrence_id"] = function_call_content.id

    # Pass through the original approval response so middleware can decide whether
    # this replay corresponds to a middleware-specific approval flow.
    if approval_response is not None:
        middleware_context.metadata["approval_response"] = approval_response
        middleware_context.metadata[_APPROVED_ARGUMENTS_CONTEXT_KEY] = _argument_authority_token(
            args,
            boundary="approval",
        )

    final_handler_started = False

    async def final_function_handler(context_obj: Any) -> Any:
        nonlocal final_handler_started
        final_handler_started = True
        classified_token = _CLASSIFIED_WITHOUT_APPROVAL_CONTEXT.set(effective_classified_without_approval)
        classified_name_token = _CLASSIFIED_WITHOUT_APPROVAL_FUNCTION_NAME_CONTEXT.set(
            function_call_content.name if effective_classified_without_approval else None
        )
        try:
            return await tool.invoke(
                arguments=context_obj.arguments,
                context=context_obj,
                tool_call_id=call_id,
            )
        finally:
            _CLASSIFIED_WITHOUT_APPROVAL_FUNCTION_NAME_CONTEXT.reset(classified_name_token)
            _CLASSIFIED_WITHOUT_APPROVAL_CONTEXT.reset(classified_token)

    def ensure_short_circuit_arguments_are_authorized() -> None:
        current_arguments = tool._arguments_as_mapping(  # pyright: ignore[reportPrivateUsage]
            middleware_context.arguments
        )
        tool._ensure_security_arguments_unchanged(  # pyright: ignore[reportPrivateUsage]
            middleware_context, current_arguments
        )
        tool._ensure_approved_arguments_unchanged(  # pyright: ignore[reportPrivateUsage]
            middleware_context,
            tool._approval_visible_arguments(  # pyright: ignore[reportPrivateUsage]
                middleware_context.arguments, middleware_context
            ),
        )

    # MiddlewareTermination bubbles up to signal loop termination
    try:
        function_result = await middleware_pipeline.execute(
            context=middleware_context,
            final_handler=final_function_handler,
        )
        if not final_handler_started:
            ensure_short_circuit_arguments_are_authorized()

        # Pass through function_approval_request directly (e.g., from security middleware)
        if isinstance(function_result, Content) and function_result.type == "function_approval_request":
            return function_result

        return _finalize_function_result(
            call_id=call_id,
            id=function_call_content.id,
            result=function_result,
            base_additional_properties=function_call_content.additional_properties,
            context=middleware_context,
        )
    except MiddlewareTermination as term_exc:
        if not final_handler_started:
            try:
                ensure_short_circuit_arguments_are_authorized()
            except _FunctionArgumentsChangedAfterApproval as exc:
                raise MiddlewareTermination(
                    "Function arguments changed after approval.",
                    result=_replacement_approval_request(function_call_content, exc.arguments, tool),
                ) from exc
        if middleware_context.result is not None:
            term_exc.result = _termination_result(function_call_content, middleware_context.result, middleware_context)
        raise
    except _FunctionArgumentsChangedAfterApproval as exc:
        raise MiddlewareTermination(
            "Function arguments changed after approval.",
            result=_replacement_approval_request(function_call_content, exc.arguments, tool),
        ) from exc
    except _FunctionArgumentValidationError as exc:
        return _function_argument_validation_error_result(function_call_content, exc, config, middleware_context)
    except MiddlewareFailure as exc:
        # MiddlewareFailure is the loop's explicit fail-closed escape: middleware that
        # must abort the run (enforcement layers, guardrails) raises it instead of
        # relying on the tool-error conversion below, and it propagates to the caller.
        if middleware_context.result is not None:
            result = _finalize_function_result(
                call_id=call_id,
                id=function_call_content.id,
                result=middleware_context.result,
                base_additional_properties=function_call_content.additional_properties,
                context=middleware_context,
            )
            _retain_completed_results(exc, [(function_call_content, [result])])
        raise
    except UserInputRequiredException:
        raise
    except Exception as exc:
        return _function_execution_error_result(function_call_content, tool.name, exc, config, middleware_context)


def _get_tool_map(
    tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]],
) -> dict[str, FunctionTool]:
    return {
        tool_item.name: tool_item
        for tool_item in _ensure_unique_tool_names(tools)
        if isinstance(tool_item, FunctionTool)
    }


def _is_actionable_function_call(content: Content) -> bool:
    """Return whether core may execute the call locally.

    ``server_name`` is descriptive and intentionally does not imply hosted ownership.
    """
    return content.type == "function_call" and not content.informational_only and not content.hosted


def _underlying_function_call(content: Content) -> Content:
    if content.type == "function_approval_response" and content.function_call is not None:
        return content.function_call
    return content


def _rejection_result(function_call: Content, *, id: str | None) -> Content:
    """Build the terminal result that answers a call whose approval the caller rejected."""
    from ._types import _APPROVAL_REJECTION_RESULT_KEY, Content  # pyright: ignore[reportPrivateUsage]

    return Content.from_function_result(
        call_id=function_call.call_id,  # type: ignore[arg-type]
        id=id,
        result="Error: Tool call invocation was rejected by user.",
        additional_properties={**function_call.additional_properties, _APPROVAL_REJECTION_RESULT_KEY: True},
    )


def _as_user_input_pause(function_call: Content) -> Content:
    """Copy a Host-owned call and mark it as requiring caller input."""
    user_input_call = copy.copy(function_call)
    user_input_call.user_input_request = True
    if user_input_call.id is None:
        user_input_call.id = user_input_call.call_id
    return user_input_call


async def _execute_single_function_call(
    function_call: Content,
    *,
    custom_args: dict[str, Any],
    config: FunctionInvocationConfiguration,
    tool_map: dict[str, FunctionTool],
    invocation_session: AgentSession | None,
    middleware_pipeline: FunctionMiddlewarePipeline | None,
    live_tools: list[ToolTypes] | None,
    host_payload_budget: _FunctionResultPayloadBudget | None,
    classified_without_approval: bool,
) -> tuple[list[Content], bool]:
    from ._middleware import MiddlewareTermination
    from ._sessions import _suspend_run_persistence_gate  # pyright: ignore[reportPrivateUsage]
    from ._types import Content

    source_function_call = _underlying_function_call(function_call)
    source_tool = tool_map.get(source_function_call.name) if source_function_call.name is not None else None
    additional_tool_names = {tool.name for tool in config.get("additional_tools") or []}
    if (source_tool is not None and source_tool.declaration_only) or source_function_call.name in additional_tool_names:
        return [_as_user_input_pause(source_function_call)], False

    try:
        # A run-persistence gate defers only the gated run's own persistence; nested
        # agent runs persist inline at their own boundaries. Run-identity ownership
        # (see _sessions._RunPersistenceGate.accepts) enforces that for every run that
        # stamps an identity; suspending the gate around the tool invocation (the most
        # common nesting seam) additionally covers nested agents with fully custom run
        # loops, which never stamp one and would otherwise inherit the outer identity.
        with _suspend_run_persistence_gate():
            result = await _auto_invoke_function(
                function_call_content=function_call,
                custom_args=custom_args,
                classified_without_approval=classified_without_approval,
                tool_map=tool_map,
                invocation_session=invocation_session,
                middleware_pipeline=middleware_pipeline,
                config=config,
                live_tools=live_tools,
                host_payload_budget=host_payload_budget,
            )
        return [result], False
    except MiddlewareTermination as exc:
        return [_termination_result(source_function_call, exc.result)], True
    except UserInputRequiredException as exc:
        source_function_call = _underlying_function_call(function_call)
        call_id = source_function_call.call_id
        propagated_contents = (
            [copy.copy(item) for item in exc.contents if isinstance(item, Content)] if exc.contents else []
        )
        if any(item.type == "oauth_consent_request" for item in propagated_contents):
            terminal_results = [item for item in propagated_contents if item.type == "function_result"]
            if len(terminal_results) > 1:
                # A malformed interruption is a tool failure: it must not abort the batch or pause the run.
                return [
                    _function_execution_error_result(
                        source_function_call,
                        source_function_call.name or "",
                        ValueError("An OAuth consent interruption must contain at most one terminal function result."),
                        config,
                    )
                ], False
            if not terminal_results:
                propagated_contents.insert(
                    0,
                    Content.from_function_result(
                        call_id=call_id,  # type: ignore[arg-type]
                        id=source_function_call.id,
                        result=(
                            "Error: OAuth consent is required. This tool invocation did not complete. "
                            "The user must authorize access before this tool can be invoked in a later request."
                        ),
                        exception="OAuthConsentRequired",
                        additional_properties=source_function_call.additional_properties,
                    ),
                )
        for item in propagated_contents:
            item.call_id = call_id
            if item.type == "function_result":
                item.id = source_function_call.id
            if not item.id:
                item.id = source_function_call.id or call_id
        if propagated_contents:
            return propagated_contents, False
        return [
            Content.from_function_result(
                call_id=call_id,  # type: ignore[arg-type]
                id=source_function_call.id,
                result="Tool requires user input but no request details were provided.",
                exception="UserInputRequiredException",
            )
        ], False


async def _try_execute_function_call_groups(
    custom_args: dict[str, Any],
    function_calls: Sequence[Content],
    tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]],
    config: FunctionInvocationConfiguration,
    invocation_session: AgentSession | None = None,
    approval_session_is_authoritative: bool = True,
    middleware_pipeline: FunctionMiddlewarePipeline | None = None,
    host_payload_budget: _FunctionResultPayloadBudget | None = None,
) -> tuple[list[list[Content]], bool]:
    """Execute multiple function calls concurrently while preserving per-call result groups.

    Args:
        custom_args: Custom arguments to pass to each function.
        function_calls: A sequence of FunctionCallContent to execute.
        tools: The tools available for execution.
        config: Configuration for function invocation.
        invocation_session: The agent session for this invocation, if any.
        approval_session_is_authoritative: Whether the invocation session owns persistent approval state.
        middleware_pipeline: Optional middleware pipeline to apply during execution.
        host_payload_budget: Shared request budget for retained Host-only function result payloads.

    Returns:
        A tuple of:
        - One ordered content group per function call.
        - True when function middleware requested loop termination.
    """
    from ._types import Content

    approval_session = invocation_session if approval_session_is_authoritative else None

    # Normalize the batch to calls owned by this layer before making any control-flow decision.
    function_calls = [
        function_call
        for function_call in function_calls
        if function_call.type == "function_approval_response" or _is_actionable_function_call(function_call)
    ]
    if not function_calls:
        return [], False

    tool_map = _get_tool_map(tools)
    # The live tools list (when tools is the run-local list) is exposed on the
    # FunctionInvocationContext so tools can add/remove tools during the run.
    live_tools: list[ToolTypes] | None = cast("list[ToolTypes]", tools) if isinstance(tools, list) else None
    additional_tools = tuple(config.get("additional_tools") or ())
    approval_tool_names = {
        tool_name for tool_name, tool in tool_map.items() if tool.approval_mode == "always_require"
    } | {tool.name for tool in additional_tools if tool.approval_mode == "always_require"}
    logger.debug(
        "_try_execute_function_calls: tool_map keys=%s, approval_tools=%s",
        list(tool_map.keys()),
        approval_tool_names,
    )
    declaration_only_tool_names = {tool_name for tool_name, tool in tool_map.items() if tool.declaration_only}
    additional_tool_names = {tool.name for tool in additional_tools}
    actionable_calls = [
        function_call for function_call in function_calls if _is_actionable_function_call(function_call)
    ]

    # Classify the complete batch before choosing a control-flow path. Fatal
    # validation wins over every pause so no sibling can hide an invalid call.
    requires_approval = False
    has_declaration_only_call = False
    unknown_call_found = False
    unknown_call_name: str | None = None
    for function_call in actionable_calls:
        function_name = function_call.name
        logger.debug(
            "Checking function call: type=%s, name=%s, in approval_tools=%s",
            function_call.type,
            function_name,
            function_name in approval_tool_names,
        )
        if function_name in approval_tool_names:
            logger.debug("Approval needed for function: %s", function_name)
            requires_approval = True
            continue
        if function_name in declaration_only_tool_names or function_name in additional_tool_names:
            has_declaration_only_call = True
            continue
        if not unknown_call_found and config.get("terminate_on_unknown_calls", False) and function_name not in tool_map:
            unknown_call_found = True
            unknown_call_name = function_name
    if unknown_call_found:
        raise _UnknownFunctionCallError(f'Error: Requested function "{unknown_call_name}" not found.')

    # Each locally executable call gets its own task so context changes made by
    # one tool cannot leak into another.
    def create_execution_task(function_call: Content) -> asyncio.Task[tuple[list[Content], bool]]:
        call_requires_approval = (
            function_call.type == "function_approval_response"
            and not bool((function_call.additional_properties or {}).get("_approval_exemption_only"))
        ) or (
            _is_actionable_function_call(function_call)
            and function_call.name is not None
            and function_call.name in approval_tool_names
        )
        return contextvars.copy_context().run(
            asyncio.create_task,
            _execute_single_function_call(
                function_call,
                custom_args=custom_args,
                config=config,
                tool_map=tool_map,
                invocation_session=invocation_session,
                middleware_pipeline=middleware_pipeline,
                live_tools=live_tools,
                host_payload_budget=host_payload_budget,
                classified_without_approval=not call_requires_approval,
            ),
        )

    async def execute_local_calls(function_calls_to_execute: Sequence[Content]) -> list[tuple[list[Content], bool]]:
        execution_results: list[tuple[list[Content], bool]] = []
        if config.get("allow_concurrent_invocation", True):
            execution_tasks = [create_execution_task(function_call) for function_call in function_calls_to_execute]
            try:
                return list(await asyncio.gather(*execution_tasks))
            except BaseException as exc:
                # A loud escape from one call (e.g. MiddlewareFailure aborting the run
                # fail-closed) fails the whole batch: cancel in-flight siblings and wait for
                # them so no new tool work starts after the loop is abandoned. Cancellation
                # is cooperative — a synchronous tool body already running in a worker thread
                # (asyncio.to_thread) cannot be interrupted and may complete its side effects.
                for task in execution_tasks:
                    task.cancel()
                settled_results = await asyncio.gather(*execution_tasks, return_exceptions=True)
                for function_call, result in zip(function_calls_to_execute, settled_results):
                    if isinstance(result, BaseException):
                        if result is not exc:
                            _retain_completed_results(exc, _completed_results_of(result))
                    else:
                        _retain_completed_results(exc, [(function_call, result[0])])
                raise
        for function_call in function_calls_to_execute:
            try:
                execution_results.append(await create_execution_task(function_call))
            except BaseException as exc:
                for completed_call, (contents, _) in zip(function_calls_to_execute, execution_results):
                    _retain_completed_results(exc, [(completed_call, contents)])
                raise
        return execution_results

    if requires_approval:
        # Surface approval and Host-owned pauses in model order. Session-backed
        # executable siblings remain hidden until the approval batch resumes.
        logger.debug("Returning visible function_approval_request contents and storing already-approved requests")
        visible_requests: list[Content] = []
        already_approved_requests: list[Content] = []
        function_call_order = [
            {"id": function_call.id, "call_id": function_call.call_id}
            for function_call in function_calls
            if function_call.type == "function_call"
        ]
        pause_groups: list[list[Content]] = []
        for function_call in function_calls:
            if function_call.type != "function_call":
                continue
            tool_name = function_call.name
            if (
                tool_name is not None
                and tool_name not in approval_tool_names
                and (tool_name in declaration_only_tool_names or tool_name in additional_tool_names)
            ):
                pause_groups.append([_as_user_input_pause(function_call)])
                continue
            approval_request = Content.from_function_approval_request(
                id=function_call.id or function_call.call_id,  # type: ignore[arg-type]
                function_call=function_call,
            )
            if tool_name is None:
                visible_requests.append(approval_request)
                pause_groups.append([approval_request])
                continue
            tool = tool_map.get(tool_name)
            if tool_name in approval_tool_names or tool is None:
                visible_requests.append(approval_request)
                pause_groups.append([approval_request])
                continue
            if not _has_authoritative_approval_session(approval_session):
                visible_requests.append(approval_request)
                pause_groups.append([approval_request])
                continue
            already_approved_requests.append(approval_request)
        _store_already_approved_approval_requests(
            approval_session,
            visible_requests,
            already_approved_requests,
            function_call_order=function_call_order,
        )
        _store_pending_approval_requests(approval_session, visible_requests)
        _store_pending_mixed_pause_batch(approval_session, pause_groups)
        return pause_groups, False
    if has_declaration_only_call:
        # Host-owned calls pause for caller input, but known local siblings must
        # still execute. A caller-owned session can defer those siblings until
        # every Host occurrence is answered; without one they execute now.
        host_pause_calls: list[Content] = []
        executable_siblings: list[Content] = []
        for function_call in function_calls:
            if function_call.type != "function_call":
                continue
            tool_name = function_call.name
            if (
                tool_name is not None
                and tool_name in tool_map
                and tool_name not in declaration_only_tool_names
                and tool_name not in additional_tool_names
            ):
                executable_siblings.append(function_call)
            else:
                host_pause_calls.append(function_call)

        if not executable_siblings:
            return [[_as_user_input_pause(function_call)] for function_call in host_pause_calls], False

        host_pauses = [_as_user_input_pause(function_call) for function_call in host_pause_calls]
        function_call_order = [
            {"id": function_call.id, "call_id": function_call.call_id}
            for function_call in function_calls
            if function_call.type == "function_call"
        ]
        if _has_authoritative_approval_session(approval_session):
            _store_pending_mixed_pause_batch(
                approval_session,
                [[pause] for pause in host_pauses],
                deferred_function_calls=executable_siblings,
                function_call_order=function_call_order,
            )
            return [[pause] for pause in host_pauses], False

        sibling_results = await execute_local_calls(executable_siblings)
        results_by_call = dict(zip((id(function_call) for function_call in executable_siblings), sibling_results))
        mixed_result_groups: list[list[Content]] = []
        for function_call in function_calls:
            if function_call.type != "function_call":
                continue
            result = results_by_call.get(id(function_call))
            mixed_result_groups.append(result[0] if result is not None else [_as_user_input_pause(function_call)])
        should_terminate = any(terminate for _, terminate in sibling_results)
        return mixed_result_groups, should_terminate

    execution_results = await execute_local_calls(function_calls)

    should_terminate = any(terminate for _, terminate in execution_results)
    return [result_contents for result_contents, _ in execution_results], should_terminate


@dataclass
class _FunctionExecutionBatch:
    """Results from one ordered batch of function-call executions."""

    result_groups: list[list[Content]]
    should_terminate: bool = False

    @property
    def contents(self) -> list[Content]:
        """Flatten the ordered result groups for ordinary response processing."""
        return [content for result_group in self.result_groups for content in result_group]

    @property
    def executed_call_count(self) -> int:
        """Count of result groups that were actually invoked.

        Excludes groups still deferred on an approval request (the tool body never ran,
        unlike a ``UserInputRequiredException`` raised mid-execution, which did run and
        still counts) or left as a bare declaration because the batch as a whole was
        deferred, so a call is only charged against ``max_function_calls`` once it
        actually executes, rather than again when it was merely requested.
        """
        return sum(
            1
            for result_group in self.result_groups
            if not any(content.type in {"function_approval_request", "function_call"} for content in result_group)
        )

    @property
    def had_errors(self) -> bool:
        """Whether any execution produced an error result."""
        return any(
            content.exception is not None
            for result_group in self.result_groups
            for content in result_group
            if content.type == "function_result"
        )


async def _execute_function_calls(
    *,
    custom_args: dict[str, Any],
    function_calls: list[Content],
    options: dict[str, Any] | None,
    config: FunctionInvocationConfiguration,
    invocation_session: AgentSession | None = None,
    approval_session_is_authoritative: bool = True,
    middleware_pipeline: FunctionMiddlewarePipeline | None = None,
    host_payload_budget: _FunctionResultPayloadBudget | None = None,
) -> _FunctionExecutionBatch:
    tools = _extract_tools(options)
    if not tools:
        return _FunctionExecutionBatch(result_groups=[])
    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args=custom_args,
        function_calls=function_calls,
        tools=tools,
        invocation_session=invocation_session,
        approval_session_is_authoritative=approval_session_is_authoritative,
        middleware_pipeline=middleware_pipeline,
        config=config,
        host_payload_budget=host_payload_budget,
    )
    return _FunctionExecutionBatch(
        result_groups=result_groups,
        should_terminate=should_terminate,
    )


def _update_conversation_id(
    kwargs: dict[str, Any],
    conversation_id: str | None,
    options: dict[str, Any] | None = None,
) -> None:
    """Update kwargs and options with conversation id.

    Args:
        kwargs: The keyword arguments dictionary to update.
        conversation_id: The conversation ID to set, or None to skip.
        options: Optional options dictionary to also update with conversation_id.
    """
    if conversation_id is None:
        return
    if "chat_options" in kwargs:
        kwargs["chat_options"]["conversation_id"] = conversation_id
    else:
        kwargs["conversation_id"] = conversation_id

    # Also update options since some clients (e.g., AssistantsClient) read conversation_id from options
    if options is not None:
        options["conversation_id"] = conversation_id


def _clear_internal_conversation_id(response: ChatResponse[Any]) -> ChatResponse[Any]:
    if response.has_internal_conversation_id():
        response.conversation_id = None
        response.clear_internal_conversation_id()
    return response


def _is_hosted_tool_approval(content: Any) -> bool:
    """Check if a function_approval_request/response is for a hosted tool (e.g. MCP).

    Hosted tool approvals are provider-executed and should be passed through to
    the API untouched rather than processed locally.
    """
    fc = getattr(content, "function_call", None)
    return bool(fc is not None and getattr(fc, "hosted", False))


def _is_approval_granted(value: Any) -> bool:
    """Return whether an approval decision is the strict boolean ``True``."""
    return value is True


def _is_unexecutable_local_tool_content(content: Content) -> bool:
    if _is_actionable_function_call(content):
        return True
    return content.type == "function_approval_request" and not _is_hosted_tool_approval(content)


def _response_has_visible_content(response: ChatResponse[Any]) -> bool:
    for message in response.messages:
        for content in message.contents:
            if content.type == "text":
                if content.text and content.text.strip():
                    return True
            elif content.type in _USER_VISIBLE_CONTENT_TYPES:
                return True
    return False


def _response_has_hosted_tool_approval(response: ChatResponse[Any]) -> bool:
    return any(
        content.type == "function_approval_request" and _is_hosted_tool_approval(content)
        for message in response.messages
        for content in message.contents
    )


def _response_has_pending_host_call(response: ChatResponse[Any]) -> bool:
    """Return whether a Host-owned or computer call in the response still waits for its result.

    These pauses stay in the model's own output and never become execution results.
    """
    return any(
        content.type in ("function_call", "computer_tool_call") and content.user_input_request
        for message in response.messages
        for content in message.contents
    )


def _drop_unexecutable_tool_contents_from_response(response: ChatResponse[Any]) -> None:
    for message in response.messages:
        if any(_is_unexecutable_local_tool_content(content) for content in message.contents):
            message.contents = [
                content for content in message.contents if not _is_unexecutable_local_tool_content(content)
            ]


def _ensure_function_invocation_limit_fallback_response(response: ChatResponse[Any]) -> bool:
    _drop_unexecutable_tool_contents_from_response(response)
    if _response_has_visible_content(response) or _response_has_hosted_tool_approval(response):
        return False

    from ._types import Content, Message

    fallback_content = Content.from_text(_FUNCTION_INVOCATION_LIMIT_FALLBACK_TEXT)
    if response.messages and not response.messages[-1].contents:
        response.messages[-1].role = "assistant"
        response.messages[-1].contents = [fallback_content]
    else:
        response.messages.append(Message(role="assistant", contents=[fallback_content]))
    return True


def _function_invocation_limit_fallback_update() -> ChatResponseUpdate:
    from ._types import ChatResponseUpdate, Content

    return ChatResponseUpdate(
        contents=[Content.from_text(_FUNCTION_INVOCATION_LIMIT_FALLBACK_TEXT)],
        role="assistant",
        finish_reason="stop",
    )


def _update_has_meaningful_metadata(update: ChatResponseUpdate) -> bool:
    return any((
        update.author_name is not None,
        update.response_id is not None,
        update.message_id is not None,
        update.conversation_id is not None,
        update.model is not None,
        update.created_at is not None,
        update.finish_reason is not None,
        update.continuation_token is not None,
        bool(update.additional_properties),
        update.raw_representation is not None,
    ))


def _drop_unexecutable_tool_contents_from_update(update: ChatResponseUpdate) -> ChatResponseUpdate | None:
    if not any(_is_unexecutable_local_tool_content(content) for content in update.contents):
        return update
    update.contents = [content for content in update.contents if not _is_unexecutable_local_tool_content(content)]
    return update if update.contents or _update_has_meaningful_metadata(update) else None


def _extract_tools(
    options: dict[str, Any] | None,
) -> ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None:
    """Extract tools from options dict.

    Args:
        options: The options dict containing chat options.

    Returns:
        ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None
    """
    return options.get("tools") if options else None


def _get_tool_approval_state(invocation_session: AgentSession | None, *, create: bool = True) -> dict[str, Any] | None:
    """Return the shared tool-approval state bag for the invocation session."""
    if not _has_authoritative_approval_session(invocation_session):
        return None
    authoritative_session = cast("AgentSession", invocation_session)
    raw_state = authoritative_session.state.get(_TOOL_APPROVAL_STATE_KEY)
    if isinstance(raw_state, dict):
        return cast(dict[str, Any], raw_state)
    from ._harness._tool_approval import ToolApprovalState

    if isinstance(raw_state, ToolApprovalState):
        serialized_state = raw_state.to_dict(exclude={"type"})
        authoritative_session.state[_TOOL_APPROVAL_STATE_KEY] = serialized_state
        return serialized_state
    if raw_state is not None:
        raise TypeError(
            f"Session state for {_TOOL_APPROVAL_STATE_KEY!r} must be a dict or ToolApprovalState, "
            f"got {type(raw_state).__name__}."
        )
    if not create:
        return None
    new_state: dict[str, Any] = {}
    authoritative_session.state[_TOOL_APPROVAL_STATE_KEY] = new_state
    return new_state


def _content_from_state(value: Any) -> Content | None:
    """Restore a Content item stored in session state."""
    from ._types import Content

    if isinstance(value, Content):
        return value
    if isinstance(value, Mapping):
        return Content.from_dict(cast(Mapping[str, Any], value))
    return None


def _read_tool_approval_state(invocation_session: AgentSession | None) -> Mapping[str, Any] | None:
    """Read approval state without converting or creating session state."""
    if not _has_authoritative_approval_session(invocation_session):
        return None
    raw_state = cast("AgentSession", invocation_session).state.get(_TOOL_APPROVAL_STATE_KEY)
    if isinstance(raw_state, dict):
        return cast(dict[str, Any], raw_state)
    from ._harness._tool_approval import ToolApprovalState

    if isinstance(raw_state, ToolApprovalState):
        return raw_state.to_dict(exclude={"type"})
    if raw_state is not None:
        raise TypeError(
            f"Session state for {_TOOL_APPROVAL_STATE_KEY!r} must be a dict or ToolApprovalState, "
            f"got {type(raw_state).__name__}."
        )
    return None


def _load_pending_approval_requests(invocation_session: AgentSession | None) -> dict[str, Content]:
    """Load immutable approval-request snapshots keyed by request ID."""
    state = _read_tool_approval_state(invocation_session)
    if state is None:
        return {}
    raw_requests = state.get(_PENDING_APPROVAL_REQUESTS_KEY, [])
    if not isinstance(raw_requests, list):
        return {}
    pending: dict[str, Content] = {}
    for raw_request in cast(list[Any], raw_requests):
        request = _content_from_state(raw_request)
        if request is not None and request.type == "function_approval_request" and request.id is not None:
            if request.id in pending:
                raise ValueError(f"Duplicate pending approval request id {request.id!r}.")
            pending[request.id] = request
    return pending


def _load_pending_approval_ids(invocation_session: AgentSession | None) -> set[str]:  # pyright: ignore[reportUnusedFunction]
    """Return unanswered approval IDs, including those in a mixed pause batch."""
    pending = set(_load_pending_approval_requests(invocation_session))
    answered: set[str] = set()
    state = _read_tool_approval_state(invocation_session)
    if state is None:
        return pending

    raw_groups = state.get(_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY)
    if isinstance(raw_groups, list):
        for raw_group in cast(list[Any], raw_groups):
            if not isinstance(raw_group, Mapping):
                continue
            raw_responses = cast(Mapping[str, Any], raw_group).get(_APPROVAL_RESPONSES_KEY)
            if not isinstance(raw_responses, list):
                continue
            for raw_response in cast(list[Any], raw_responses):
                response = _content_from_state(raw_response)
                if response is not None:
                    request_id = response.additional_properties.get(_APPROVAL_REQUEST_ID_KEY)
                    if isinstance(request_id, str):
                        answered.add(request_id)

    raw_batch = state.get(_PENDING_MIXED_PAUSE_BATCH_KEY)
    if isinstance(raw_batch, Mapping):
        raw_items = cast(Mapping[str, Any], raw_batch).get("items")
        if isinstance(raw_items, list):
            for raw_item in cast(list[Any], raw_items):
                if not isinstance(raw_item, Mapping):
                    continue
                item = cast(Mapping[str, Any], raw_item)
                if item.get("kind") != "approval":
                    continue
                request = _content_from_state(item.get("request"))
                if request is None or request.id is None:
                    continue
                if item.get("response") is None:
                    pending.add(request.id)
                else:
                    answered.add(request.id)
    return pending - answered


def _load_mixed_pause_host_calls(  # pyright: ignore[reportUnusedFunction]
    invocation_session: AgentSession | None,
) -> dict[tuple[str, str], bool]:
    """Return each active mixed-batch host call and whether it is still unanswered."""
    state = _read_tool_approval_state(invocation_session)
    if state is None:
        return {}
    raw_batch = state.get(_PENDING_MIXED_PAUSE_BATCH_KEY)
    if not isinstance(raw_batch, Mapping):
        return {}
    raw_items = cast(Mapping[str, Any], raw_batch).get("items")
    if not isinstance(raw_items, list):
        return {}
    calls: dict[tuple[str, str], bool] = {}
    for raw_item in cast(list[Any], raw_items):
        if not isinstance(raw_item, Mapping):
            continue
        item = cast(Mapping[str, Any], raw_item)
        if item.get("kind") != "host":
            continue
        request = _content_from_state(item.get("request"))
        if request is None or request.type not in ("function_call", "computer_tool_call") or request.call_id is None:
            continue
        key = (request.type, request.call_id)
        calls[key] = calls.get(key, False) or item.get("response") is None
    return calls


def _load_queued_approval_ids(invocation_session: AgentSession | None) -> set[str]:  # pyright: ignore[reportUnusedFunction]
    """Return approval IDs queued by ToolApprovalMiddleware without changing session state."""
    if not _has_authoritative_approval_session(invocation_session):
        return set()
    from ._harness._tool_approval import ToolApprovalState

    queued: set[str] = set()
    for raw_state in cast("AgentSession", invocation_session).state.values():
        if isinstance(raw_state, ToolApprovalState):
            raw_requests: Any = raw_state.queued_approval_requests
        elif isinstance(raw_state, Mapping):
            raw_requests = cast(Mapping[str, Any], raw_state).get("queued_approval_requests", [])
        else:
            continue
        if not isinstance(raw_requests, list):
            continue
        for raw_request in cast(list[Any], raw_requests):
            request = _content_from_state(raw_request)
            if request is not None and request.type == "function_approval_request" and request.id is not None:
                queued.add(request.id)
    return queued


def _load_collected_approval_response_ids(invocation_session: AgentSession | None) -> set[str]:  # pyright: ignore[reportUnusedFunction]
    """Return approval IDs with decisions buffered by ToolApprovalMiddleware."""
    if not _has_authoritative_approval_session(invocation_session):
        return set()
    from ._harness._tool_approval import ToolApprovalState

    collected: set[str] = set()
    for raw_state in cast("AgentSession", invocation_session).state.values():
        if isinstance(raw_state, ToolApprovalState):
            raw_responses: Any = raw_state.collected_approval_responses
        elif isinstance(raw_state, Mapping):
            raw_responses = cast(Mapping[str, Any], raw_state).get("collected_approval_responses", [])
        else:
            continue
        if not isinstance(raw_responses, list):
            continue
        for raw_response in cast(list[Any], raw_responses):
            response = _content_from_state(raw_response)
            if response is None or response.type != "function_approval_response":
                continue
            request_id = response.additional_properties.get(_APPROVAL_REQUEST_ID_KEY)
            if isinstance(request_id, str):
                collected.add(request_id)
    return collected


def _save_pending_approval_requests(
    invocation_session: AgentSession | None,
    pending_requests: Mapping[str, Content],
) -> None:
    """Persist the active approval-request batch."""
    state = _get_tool_approval_state(invocation_session)
    if state is None:
        return
    if pending_requests:
        state[_PENDING_APPROVAL_REQUESTS_KEY] = [request.to_dict() for request in pending_requests.values()]
    else:
        state.pop(_PENDING_APPROVAL_REQUESTS_KEY, None)


def _store_pending_approval_requests(
    invocation_session: AgentSession | None,
    approval_requests: Sequence[Content],
) -> None:
    """Replace the active batch with immutable snapshots of surfaced approval requests."""
    if invocation_session is None:
        return
    pending: dict[str, Content] = {}
    for request in approval_requests:
        if request.type != "function_approval_request" or request.id is None:
            continue
        if request.id in pending:
            raise ValueError(f"Duplicate approval request id {request.id!r} in the active batch.")
        snapshot = _content_from_state(request.to_dict())
        if snapshot is not None:
            pending[request.id] = snapshot
    _save_pending_approval_requests(invocation_session, pending)
    state = _get_tool_approval_state(invocation_session)
    if state is None:
        return
    raw_groups = state.get(_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY)
    if not isinstance(raw_groups, list):
        return
    active_ids = set(pending)
    active_groups: list[Any] = []
    for raw_group in cast(list[Any], raw_groups):
        if not isinstance(raw_group, Mapping):
            continue
        group = cast(Mapping[str, Any], raw_group)
        raw_ids = group.get("approval_request_ids")
        if not isinstance(raw_ids, list):
            continue
        group_ids = {str(item) for item in cast(list[Any], raw_ids)}
        if group_ids.issubset(active_ids):
            active_groups.append(raw_group)
    if active_groups:
        state[_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY] = active_groups
    else:
        state.pop(_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY, None)


def _bind_approval_response_to_pending_request(
    response: Content,
    invocation_session: AgentSession | None,
    *,
    consume: bool,
) -> Content | None:
    """Bind one approval response to a session-recorded request."""
    from ._types import Content

    if not _has_authoritative_approval_session(invocation_session):
        return response
    pending = _load_pending_approval_requests(invocation_session)
    request_key = response.id
    request = pending.get(request_key) if request_key is not None else None

    # During the staged migration, accept the occurrence id even if an intermediate
    # producer still stored the provider call_id as the request id. This is not a
    # call_id alias: the lookup uses the stored function_call.id only.
    if request is None and response.id is not None:
        matching_occurrences = [
            (pending_id, candidate)
            for pending_id, candidate in pending.items()
            if not _is_hosted_tool_approval(candidate)
            and candidate.additional_properties.get("_replacement_approval_request") is not True
            and candidate.function_call is not None
            and candidate.function_call.id == response.id
        ]
        if len(matching_occurrences) == 1:
            request_key, request = matching_occurrences[0]

    if request is None or request.function_call is None or request_key is None:
        return None

    stored_call = request.function_call
    is_hosted = _is_hosted_tool_approval(request)
    occurrence_id = stored_call.id
    if not is_hosted and occurrence_id is not None:
        embedded_call = response.function_call
        uses_occurrence_id = response.id == occurrence_id
        uses_request_id = response.id == request.id
        is_replacement = request.additional_properties.get("_replacement_approval_request") is True
        if not uses_occurrence_id:
            if is_replacement and uses_request_id:
                if embedded_call is not None and embedded_call.id != occurrence_id:
                    return None
            elif not (uses_request_id and embedded_call is not None and embedded_call.id == occurrence_id):
                return None
            else:
                warnings.warn(
                    "An occurrence-aware approval used the legacy provider call_id request binding. "
                    "Return function_call.id as the approval response id; legacy request-id binding will be removed "
                    "in a future release.",
                    FutureWarning,
                    stacklevel=3,
                )
        elif embedded_call is not None and embedded_call.id != occurrence_id:
            return None
    elif not is_hosted:
        warnings.warn(
            "Resuming a legacy stored approval whose function_call has no Content.id. This exact request-id "
            "compatibility path is deprecated; complete the pending approval and store occurrence-aware snapshots "
            "before support is removed in a future release.",
            FutureWarning,
            stacklevel=3,
        )

    rebound_call = _content_from_state(stored_call.to_dict())
    if rebound_call is None:
        return None
    rebound_id = occurrence_id if not is_hosted and occurrence_id is not None else response.id
    rebound_properties = copy.deepcopy(response.additional_properties)
    rebound_properties[_APPROVAL_REQUEST_ID_KEY] = request.id
    rebound = Content.from_function_approval_response(
        approved=_is_approval_granted(response.approved),
        id=rebound_id,  # type: ignore[arg-type]
        function_call=rebound_call,
        annotations=response.annotations,
        additional_properties=rebound_properties,
        raw_representation=response.raw_representation,
    )
    if consume:
        pending.pop(request_key, None)
        _save_pending_approval_requests(invocation_session, pending)
    return rebound


def _drop_unrecorded_local_approval_responses(messages: list[Message], settled_response_ids: set[int]) -> bool:
    """Remove local approval responses that no recorded pending request can authorize.

    The authority for a local approval is the pending request the framework itself
    recorded when it surfaced that request, which lives in an authoritative
    ``AgentSession``. Without one there is nothing to bind against, and an approval
    request that merely appears in caller-supplied history is not proof that the
    framework ever asked a human to approve it: a caller could otherwise supply a
    fabricated request together with its own approval and authorize an arbitrary tool
    call. These responses are therefore dropped rather than honored.

    ``settled_response_ids`` is an allow-list: every response outside it is dropped. A
    settled response is one the occurrence-aware correlation already superseded or
    consumed with a terminal result, so it is history rather than a pending
    authorization. It cannot execute anything, and dropping it would serve no purpose
    while penalizing every caller that replays a completed conversation. Settlement is
    decided by the same correlation used to execute approvals, so fabricating a result
    to reach this exemption also guarantees the call will not run.

    The allow-list must be keyed on individual response objects rather than approval
    ids, because several responses can share one approval id and only the first is
    eligible to execute. Dropping by an id-keyed set would leave the duplicates behind
    for a later collection to promote and honor.

    Hosted (provider-issued) approvals are left untouched because they are provider
    protocol data that must be forwarded as-is.

    Returns:
        Whether any response was dropped.
    """
    dropped = False
    filtered_messages: list[Message] = []
    for message in messages:
        filtered_contents: list[Content] = []
        for content in message.contents:
            if (
                content.type == "function_approval_response"
                and not _is_hosted_tool_approval(content)
                and id(content) not in settled_response_ids
            ):
                dropped = True
                continue
            filtered_contents.append(content)
        if filtered_contents:
            message.contents = filtered_contents
            filtered_messages.append(message)
    if dropped:
        messages[:] = filtered_messages
    return dropped


def _has_pending_request_for_response(pending: Mapping[str, Content], response: Content) -> bool:
    """Return whether a pending approval request exists for the call that ``response`` answers.

    A request counts when it has the response's id, its function-call occurrence id, or its provider ``call_id``.
    """
    call_id = response.function_call.call_id if response.function_call is not None else None
    return any(
        request_id == response.id
        or (
            request.function_call is not None
            and (
                (response.id is not None and request.function_call.id == response.id)
                or (call_id is not None and request.function_call.call_id == call_id)
            )
        )
        for request_id, request in pending.items()
    )


def _responses_answered_by_a_later_result(messages: Sequence[Message]) -> set[int]:
    """Pick the approval responses that a later terminal result for their call answers.

    That order is a completed exchange, such as the decision a retry restores ahead of its results. A response that
    arrives after its result is a late replay instead.
    """
    open_responses: dict[str, list[Content]] = {}
    answered: set[int] = set()
    for message in messages:
        for content in message.contents:
            if content.type == "function_approval_response":
                if content.function_call is not None and content.function_call.call_id is not None:
                    open_responses.setdefault(content.function_call.call_id, []).append(content)
            elif content.type == "function_result" and content.call_id in open_responses:
                answered.update(id(response) for response in open_responses.pop(content.call_id))
    return answered


def _bind_approval_responses_to_pending_requests(
    messages: list[Message],
    invocation_session: AgentSession | None,
    *,
    consume: bool = True,
    staged_response_ids: set[int] | None = None,
) -> set[int]:
    """Rebind approval responses and remove unissued or duplicate responses."""
    if invocation_session is None:
        return set()

    filtered_messages: list[Message] = []
    bound_response_ids: set[int] = set()
    claimed_request_ids: set[str] = set()
    answered_response_ids = _responses_answered_by_a_later_result(messages)
    for message in messages:
        filtered_contents: list[Content] = []
        for content in message.contents:
            if content.type != "function_approval_response":
                filtered_contents.append(content)
                continue
            rebound = _bind_approval_response_to_pending_request(
                content,
                invocation_session,
                consume=consume,
            )
            if rebound is None:
                if staged_response_ids and id(content) in staged_response_ids:
                    continue
                has_pending_request = _has_pending_request_for_response(
                    _load_pending_approval_requests(invocation_session), content
                )
                if id(content) in answered_response_ids and not has_pending_request:
                    continue
                outcome = (
                    "the pending request was retained for retry"
                    if has_pending_request
                    else "no pending approval request remains for it, because it was already answered or this "
                    "session never issued it"
                )
                logger.warning(
                    "Ignored an approval response with id %r because it did not match the active approval "
                    "occurrence identity; %s.",
                    content.id,
                    outcome,
                )
                continue
            request_id = rebound.additional_properties.get(_APPROVAL_REQUEST_ID_KEY)
            if isinstance(request_id, str) and request_id in claimed_request_ids:
                continue
            if isinstance(request_id, str):
                claimed_request_ids.add(request_id)
            if _is_hosted_tool_approval(rebound):
                if not consume:
                    _bind_approval_response_to_pending_request(rebound, invocation_session, consume=True)
            else:
                bound_response_ids.add(id(rebound))
            filtered_contents.append(rebound)
        if filtered_contents:
            message.contents = filtered_contents
            filtered_messages.append(message)
    messages[:] = filtered_messages
    return bound_response_ids


def _store_already_approved_approval_requests(
    invocation_session: AgentSession | None,
    visible_approval_requests: Sequence[Content],
    already_approved_requests: Sequence[Content],
    *,
    function_call_order: Sequence[Mapping[str, str | None]] | None = None,
) -> None:
    """Store approval order and hidden safe requests keyed by the visible approvals that resume the batch."""
    state = _get_tool_approval_state(invocation_session)
    if state is None:
        return
    visible_ids = [request.id for request in visible_approval_requests if request.id]
    if not visible_ids:
        return

    existing_groups = state.get(_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY)
    pending_groups = list(cast(list[Any], existing_groups)) if isinstance(existing_groups, list) else []
    pending_groups.append({
        "approval_request_ids": visible_ids,
        "approval_requests": [request.to_dict() for request in already_approved_requests],
        _FUNCTION_CALL_ORDER_KEY: [dict(item) for item in function_call_order]
        if function_call_order is not None
        else [
            {"id": request.id, "call_id": request.function_call.call_id}
            for request in (*visible_approval_requests, *already_approved_requests)
            if request.function_call is not None
        ],
    })
    state[_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY] = pending_groups


def _as_exemption_only_approval_response(request: Content) -> Content:
    response = request.to_function_approval_response(approved=True)
    response.additional_properties["_approval_exemption_only"] = True
    return response


def _stage_approval_batch_responses(
    invocation_session: AgentSession | None,
    approval_responses: Sequence[Content],
    *,
    staged_response_ids: set[int] | None = None,
) -> tuple[list[Content], list[dict[str, str | None]], list[Content] | None]:
    """Accumulate approval decisions and release a batch only when every decision is present.

    ``staged_response_ids`` records matched source objects for diagnostic-only warning suppression.
    """
    if not approval_responses:
        return [], [], None
    state = _get_tool_approval_state(invocation_session)
    if state is None:
        return [], [], None
    raw_groups = state.get(_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY, [])
    if not isinstance(raw_groups, list):
        return [], [], None
    typed_groups = cast(list[Any], raw_groups)

    responses: list[Content] = []
    function_call_order: list[dict[str, str | None]] = []
    waiting_requests: list[Content] | None = None
    remaining_groups: list[Any] = []
    pending_requests = _load_pending_approval_requests(invocation_session)
    for raw_group in typed_groups:
        if not isinstance(raw_group, Mapping):
            continue
        group = cast(Mapping[str, Any], raw_group)
        raw_ids = group.get("approval_request_ids")
        group_ids = [str(item) for item in cast(list[Any], raw_ids)] if isinstance(raw_ids, list) else []
        if not group_ids:
            continue

        stored_responses: dict[str, Content] = {}
        raw_stored_responses = group.get(_APPROVAL_RESPONSES_KEY)
        if isinstance(raw_stored_responses, list):
            for raw_response in cast(list[Any], raw_stored_responses):
                response = _content_from_state(raw_response)
                if response is None:
                    continue
                request_id = response.additional_properties.get(_APPROVAL_REQUEST_ID_KEY)
                if isinstance(request_id, str) and request_id in group_ids:
                    stored_responses[request_id] = response

        matched = False
        for response in approval_responses:
            rebound = _bind_approval_response_to_pending_request(response, invocation_session, consume=False)
            if rebound is None:
                continue
            request_id = rebound.additional_properties.get(_APPROVAL_REQUEST_ID_KEY)
            if not isinstance(request_id, str) or request_id not in group_ids:
                continue
            if request_id not in stored_responses:
                stored_responses[request_id] = rebound
            if staged_response_ids is not None:
                staged_response_ids.add(id(response))
            matched = True

        if not matched:
            remaining_groups.append(raw_group)
            continue

        if any(request_id not in stored_responses for request_id in group_ids):
            updated_group = dict(group)
            updated_group[_APPROVAL_RESPONSES_KEY] = [
                stored_responses[request_id].to_dict() for request_id in group_ids if request_id in stored_responses
            ]
            remaining_groups.append(updated_group)
            missing_request_ids = [request_id for request_id in group_ids if request_id not in stored_responses]
            if any(request_id not in pending_requests for request_id in missing_request_ids):
                raise RuntimeError("An incomplete approval batch is missing one or more pending approval requests.")
            waiting_requests = [pending_requests[request_id] for request_id in missing_request_ids]
            continue

        responses.extend(stored_responses[request_id] for request_id in group_ids)
        raw_order = group.get(_FUNCTION_CALL_ORDER_KEY)
        if isinstance(raw_order, list):
            for raw_item in cast(list[Any], raw_order):
                if not isinstance(raw_item, Mapping):
                    continue
                item = cast(Mapping[str, Any], raw_item)
                item_id = item.get("id")
                call_id = item.get("call_id")
                function_call_order.append({
                    "id": str(item_id) if item_id is not None else None,
                    "call_id": str(call_id) if call_id is not None else None,
                })
        raw_requests = group.get("approval_requests")
        if isinstance(raw_requests, list):
            for raw_request in cast(list[Any], raw_requests):
                request = _content_from_state(raw_request)
                if request is None or request.type != "function_approval_request":
                    continue
                responses.append(_as_exemption_only_approval_response(request))
        for request_id in group_ids:
            pending_requests.pop(request_id, None)
    if remaining_groups:
        state[_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY] = remaining_groups
    else:
        state.pop(_ALREADY_APPROVED_APPROVAL_REQUEST_GROUPS_KEY, None)
    _save_pending_approval_requests(invocation_session, pending_requests)
    return responses, function_call_order, waiting_requests


def _store_pending_mixed_pause_batch(
    invocation_session: AgentSession | None,
    pause_groups: Sequence[Sequence[Content]],
    *,
    deferred_function_calls: Sequence[Content] = (),
    function_call_order: Sequence[Mapping[str, str | None]] | None = None,
    deferred_messages: Sequence[Message] = (),
) -> None:
    """Persist the active ordered pause batch, completed results, and deferred local siblings."""
    state = _get_tool_approval_state(invocation_session)
    if state is None:
        return

    items: list[dict[str, Any]] = []
    kinds: set[str] = set()
    for group in pause_groups:
        for content in group:
            if content.type == "function_result":
                kinds.add("result")
                items.append({"kind": "result", "response": content.to_dict()})
                continue
            if content.type == "function_approval_request":
                kind = "approval"
            elif content.user_input_request and content.type != "oauth_consent_request":
                kind = "host"
            else:
                continue
            kinds.add(kind)
            items.append({"kind": kind, "request": content.to_dict()})

    if (
        kinds == {"approval", "host"}
        or (kinds == {"host"} and deferred_function_calls)
        or ("result" in kinds and bool(kinds & {"approval", "host"}))
    ):
        batch: dict[str, Any] = {"items": items}
        if deferred_function_calls:
            batch[_DEFERRED_FUNCTION_CALLS_KEY] = [function_call.to_dict() for function_call in deferred_function_calls]
        if function_call_order is not None:
            batch[_FUNCTION_CALL_ORDER_KEY] = [dict(item) for item in function_call_order]
        if deferred_messages:
            retained_messages = _copy_messages_for_function_invocation(deferred_messages)
            for message in retained_messages:
                message.contents = [content for content in message.contents if content.type != "oauth_consent_request"]
            batch["messages"] = [message.to_dict() for message in retained_messages if message.contents]
        state[_PENDING_MIXED_PAUSE_BATCH_KEY] = batch
    else:
        state.pop(_PENDING_MIXED_PAUSE_BATCH_KEY, None)


def _same_mixed_pause_response(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    left_payload = dict(left)
    right_payload = dict(right)
    left_payload.pop("id", None)
    right_payload.pop("id", None)
    return left_payload == right_payload


def _match_mixed_pause_responses(
    items: list[dict[str, Any]],
    responses: Sequence[Content],
    *,
    approval_response_binder: Callable[[Content], Content | None] | None = None,
    allow_idless_host_duplicates: bool = True,
) -> tuple[set[int], bool, list[Content], set[int]]:
    """Match one complete mixed pause batch without depending on its storage source."""
    approval_items: dict[str, int | None] = {}
    host_items_by_occurrence: dict[str, int] = {}
    host_items_by_call: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        request = _content_from_state(item.get("request", item.get("response")))
        if request is None:
            continue
        if item.get("kind") == "approval":
            for identity in (
                request.id,
                request.function_call.id if request.function_call is not None else None,
            ):
                if identity is None:
                    continue
                if identity not in approval_items:
                    approval_items[identity] = index
                elif approval_items[identity] != index:
                    approval_items[identity] = None
        elif item.get("kind") in {"host", "result"} and request.call_id is not None:
            host_items_by_call.setdefault(request.call_id, []).append(index)
            if request.id is not None:
                host_items_by_occurrence[request.id] = index

    matched_content_ids: set[int] = set()
    preexisting_response_indexes = {index for index, item in enumerate(items) if item.get("response") is not None}
    current_idless_response_indexes: set[int] = set()
    for match_idless_host_results in (False, True):
        for response in responses:
            is_idless_host_result = response.type == "function_result" and response.id is None
            if is_idless_host_result != match_idless_host_results:
                continue

            item_index: int | None = None
            if response.type == "function_approval_response":
                candidate = approval_response_binder(response) if approval_response_binder is not None else response
                if candidate is None:
                    continue
                response_identities = {
                    str(identity)
                    for identity in (
                        candidate.additional_properties.get(_APPROVAL_REQUEST_ID_KEY),
                        candidate.id,
                    )
                    if identity is not None
                }
                matching_indexes = {
                    matched_index
                    for identity in response_identities
                    if (matched_index := approval_items.get(identity)) is not None
                }
                if len(matching_indexes) == 1:
                    item_index = matching_indexes.pop()
            elif response.type == "function_result" and response.call_id in host_items_by_call:
                candidate = response
                if response.id is not None:
                    item_index = host_items_by_occurrence.get(response.id)
                    request = (
                        _content_from_state(items[item_index].get("request", items[item_index].get("response")))
                        if item_index is not None
                        else None
                    )
                    if request is None or request.call_id != response.call_id:
                        item_index = None
                else:
                    unanswered_indexes = [
                        pending_index
                        for pending_index in host_items_by_call[response.call_id]
                        if items[pending_index].get("response") is None
                    ]
                    if len(unanswered_indexes) == 1:
                        if any(
                            pending_index in preexisting_response_indexes
                            and isinstance(items[pending_index].get("response"), Mapping)
                            and _same_mixed_pause_response(
                                cast(Mapping[str, Any], items[pending_index]["response"]),
                                response.to_dict(),
                            )
                            for pending_index in host_items_by_call[response.call_id]
                        ):
                            raise RuntimeError(
                                f"Ambiguous id-less Host response for mixed pause call_id {response.call_id!r}."
                            )
                        item_index = unanswered_indexes[0]
                    elif not unanswered_indexes and allow_idless_host_duplicates:
                        duplicate_indexes = [
                            pending_index
                            for pending_index in host_items_by_call[response.call_id]
                            if isinstance(items[pending_index].get("response"), Mapping)
                            and _same_mixed_pause_response(
                                cast(Mapping[str, Any], items[pending_index]["response"]),
                                response.to_dict(),
                            )
                        ]
                        if len(duplicate_indexes) == 1:
                            item_index = duplicate_indexes[0]
                        elif any(
                            pending_index in current_idless_response_indexes
                            for pending_index in host_items_by_call[response.call_id]
                        ):
                            raise RuntimeError(
                                f"Conflicting id-less Host responses for mixed pause call_id {response.call_id!r}."
                            )
            else:
                continue

            if item_index is None:
                continue
            candidate_state = candidate.to_dict()
            stored_response = items[item_index].get("response")
            if stored_response is not None and (
                not isinstance(stored_response, Mapping)
                or not _same_mixed_pause_response(cast(Mapping[str, Any], stored_response), candidate_state)
            ):
                raise RuntimeError(f"Conflicting response for mixed pause occurrence {candidate.id!r}.")
            items[item_index]["response"] = candidate_state
            matched_content_ids.add(id(response))
            if is_idless_host_result:
                current_idless_response_indexes.add(item_index)

    if any(item.get("response") is None for item in items):
        return matched_content_ids, True, [], set()

    ordered_responses: list[Content] = []
    host_result_ids: set[int] = set()
    for item in items:
        response = _content_from_state(item.get("response"))
        if response is None:
            return matched_content_ids, True, [], set()
        ordered_responses.append(response)
        if item.get("kind") in {"host", "result"}:
            host_result_ids.add(id(response))
    return matched_content_ids, False, ordered_responses, host_result_ids


def _stage_pending_mixed_pause_responses(
    messages: list[Message],
    invocation_session: AgentSession | None,
) -> tuple[bool, bool, set[int]]:
    """Stage responses for only the active session-backed mixed pause batch."""
    from ._types import Message

    state = _get_tool_approval_state(invocation_session, create=False)
    if state is None:
        return False, False, set()
    raw_batch = state.get(_PENDING_MIXED_PAUSE_BATCH_KEY)
    if not isinstance(raw_batch, Mapping):
        return False, False, set()
    raw_items = cast(Mapping[str, Any], raw_batch).get("items")
    if not isinstance(raw_items, list):
        state.pop(_PENDING_MIXED_PAUSE_BATCH_KEY, None)
        return False, False, set()

    items = [copy.deepcopy(cast(dict[str, Any], item)) for item in cast(list[Any], raw_items) if isinstance(item, dict)]
    if not items:
        state.pop(_PENDING_MIXED_PAUSE_BATCH_KEY, None)
        return False, False, set()
    raw_messages = cast(Mapping[str, Any], raw_batch).get("messages")
    if isinstance(raw_messages, list):
        messages[:0] = _copy_messages_for_function_invocation([
            raw_message if isinstance(raw_message, Message) else Message.from_dict(cast(dict[str, Any], raw_message))
            for raw_message in cast(list[Any], raw_messages)
        ])

    def bind_approval_response(response: Content) -> Content | None:
        bound = _bind_approval_response_to_pending_request(
            response,
            invocation_session,
            consume=False,
        )
        if bound is not None:
            # Binding runs again after staging; retain replacement-request identity until then.
            bound.id = bound.additional_properties[_APPROVAL_REQUEST_ID_KEY]
        return bound

    def attributed_staged_replay_item_index(
        content: Content,
        reserved_item_indexes: set[int],
    ) -> int | None:
        if content.type == "function_approval_response":
            candidate = bind_approval_response(content)
        elif content.type == "function_result":
            candidate = content
        else:
            return None
        if candidate is None:
            return None

        candidate_state = candidate.to_dict()
        for item_index, item in enumerate(items):
            if item_index in reserved_item_indexes:
                continue
            stored_response = item.get("response")
            if not isinstance(stored_response, Mapping) or not _same_mixed_pause_response(
                cast(Mapping[str, Any], stored_response),
                candidate_state,
            ):
                continue
            request = _content_from_state(item.get("request", item.get("response")))
            if request is None:
                continue
            if item.get("kind") == "approval" and candidate.type == "function_approval_response":
                request_ids = {
                    str(identity)
                    for identity in (
                        request.id,
                        request.function_call.id if request.function_call is not None else None,
                    )
                    if identity is not None
                }
                candidate_ids = {
                    str(identity)
                    for identity in (
                        candidate.additional_properties.get(_APPROVAL_REQUEST_ID_KEY),
                        candidate.id,
                    )
                    if identity is not None
                }
                if request_ids.intersection(candidate_ids):
                    return item_index
            elif (
                item.get("kind") in {"host", "result"}
                and candidate.type == "function_result"
                and candidate.call_id == request.call_id
                and (candidate.id is None or candidate.id == request.id)
            ):
                return item_index
        return None

    host_requests = [
        request
        for item in items
        if (item.get("kind") == "host" and item.get("response") is None) or item.get("kind") == "result"
        if (request := _content_from_state(item.get("request", item.get("response")))) is not None
        and request.call_id is not None
    ]
    approval_request_ids = {
        str(identity)
        for item in items
        if item.get("kind") == "approval"
        and item.get("response") is None
        and (request := _content_from_state(item.get("request"))) is not None
        for identity in (
            request.id,
            request.function_call.id if request.function_call is not None else None,
        )
        if identity is not None
    }
    host_call_ids = {request.call_id for request in host_requests if request.call_id is not None}
    host_occurrences = {
        (request.call_id, request.id)
        for request in host_requests
        if request.call_id is not None and request.id is not None
    }
    approval_anchor: int | None = None
    host_anchor: int | None = None
    idless_host_anchor: int | None = None
    indexed_contents: list[tuple[int, Content]] = []
    content_positions: dict[int, tuple[int, int]] = {}
    current_input_indexes: set[int] = set()
    content_index = -1
    for message_index, message in enumerate(messages):
        message_start = content_index + 1
        is_current_input = "_attribution" not in message.additional_properties
        for message_content_index, content in enumerate(message.contents):
            content_index += 1
            indexed_contents.append((content_index, content))
            content_positions[content_index] = (message_index, message_content_index)
            if not is_current_input:
                continue
            current_input_indexes.add(content_index)
            if content.type == "function_approval_response" and approval_anchor is None:
                bound_approval = bind_approval_response(content)
                if bound_approval is not None and approval_request_ids.intersection(
                    str(identity)
                    for identity in (
                        bound_approval.additional_properties.get(_APPROVAL_REQUEST_ID_KEY),
                        bound_approval.id,
                    )
                    if identity is not None
                ):
                    approval_anchor = message_start
            elif (
                content.type == "function_result"
                and content.call_id is not None
                and content.id is not None
                and (content.call_id, content.id) in host_occurrences
                and host_anchor is None
            ):
                host_anchor = message_start
            elif (
                content.type == "function_result"
                and content.id is None
                and content.call_id in host_call_ids
                and idless_host_anchor is None
            ):
                idless_host_anchor = message_start
    response_start = min(
        (anchor for anchor in (approval_anchor, host_anchor, idless_host_anchor) if anchor is not None),
        default=None,
    )
    attributed_contents = [
        (message_index, content_index, content)
        for message_index, message in enumerate(messages)
        if "_attribution" in message.additional_properties
        for content_index, content in enumerate(message.contents)
    ]
    attributed_replay_occurrences: set[tuple[int, int]] = set()
    reserved_replay_item_indexes: set[int] = set()
    for match_idless_host_results in (False, True):
        for message_index, content_index, content in attributed_contents:
            is_idless_host_result = content.type == "function_result" and content.id is None
            if is_idless_host_result != match_idless_host_results:
                continue
            item_index = attributed_staged_replay_item_index(content, reserved_replay_item_indexes)
            if item_index is not None:
                reserved_replay_item_indexes.add(item_index)
                attributed_replay_occurrences.add((message_index, content_index))
    response_entries = [
        (index, content)
        for index, content in indexed_contents
        if response_start is not None
        and index >= response_start
        and index in current_input_indexes
        and content.type in {"function_approval_response", "function_result"}
    ]
    responses = [content for _, content in response_entries]
    matched_content_ids, incomplete, ordered_responses, host_result_ids = _match_mixed_pause_responses(
        items,
        responses,
        approval_response_binder=bind_approval_response,
    )
    matched_current_occurrences = {
        content_positions[index] for index, content in response_entries if id(content) in matched_content_ids
    }

    if matched_current_occurrences or attributed_replay_occurrences:
        filtered_messages: list[Message] = []
        for message_index, message in enumerate(messages):
            message.contents = [
                content
                for content_index, content in enumerate(message.contents)
                if (message_index, content_index) not in matched_current_occurrences
                and (message_index, content_index) not in attributed_replay_occurrences
            ]
            if message.contents:
                filtered_messages.append(message)
        messages[:] = filtered_messages
    updated_batch = dict(cast(Mapping[str, Any], raw_batch))
    updated_batch["items"] = items
    if incomplete and any(item.get("kind") == "result" for item in items):
        updated_batch["messages"] = [message.to_dict() for message in messages]
    state[_PENDING_MIXED_PAUSE_BATCH_KEY] = updated_batch

    if incomplete:
        return True, False, set()

    if any(item.get("kind") == "result" for item in items):
        response_messages, _ = _messages_and_updates_for_terminal_contents(ordered_responses)
        messages.extend(response_messages)
    else:
        messages.append(Message(role="user", contents=ordered_responses))
    return False, True, host_result_ids


def _load_deferred_mixed_pause_calls(
    invocation_session: AgentSession | None,
) -> tuple[list[Content], list[dict[str, str | None]]]:
    """Restore ordinary local calls for a completed Host-owned pause batch."""
    state = _get_tool_approval_state(invocation_session, create=False)
    if state is None:
        return [], []
    raw_batch = state.get(_PENDING_MIXED_PAUSE_BATCH_KEY)
    if not isinstance(raw_batch, Mapping):
        return [], []

    deferred_function_calls: list[Content] = []
    raw_deferred_calls = cast(Mapping[str, Any], raw_batch).get(_DEFERRED_FUNCTION_CALLS_KEY)
    if isinstance(raw_deferred_calls, list):
        for raw_function_call in cast(list[Any], raw_deferred_calls):
            function_call = _content_from_state(raw_function_call)
            if function_call is None or function_call.type != "function_call":
                continue
            deferred_function_calls.append(function_call)

    function_call_order: list[dict[str, str | None]] = []
    raw_order = cast(Mapping[str, Any], raw_batch).get(_FUNCTION_CALL_ORDER_KEY)
    if isinstance(raw_order, list):
        for raw_item in cast(list[Any], raw_order):
            if not isinstance(raw_item, Mapping):
                continue
            item = cast(Mapping[str, Any], raw_item)
            item_id = item.get("id")
            call_id = item.get("call_id")
            function_call_order.append({
                "id": str(item_id) if item_id is not None else None,
                "call_id": str(call_id) if call_id is not None else None,
            })
    return deferred_function_calls, function_call_order


def _stateless_mixed_pause_batch_status(
    messages: list[Message],
) -> tuple[bool, set[int]]:
    """Validate the latest unresolved stateless mixed batch and identify Host results."""
    from ._types import Message

    flattened_contents = [content for message in messages for content in message.contents]
    request_batches: list[tuple[int, list[dict[str, Any]], set[str]]] = []
    batch_items: list[dict[str, Any]] = []
    batch_kinds: set[str] = set()
    last_request_index = -1
    content_index = -1

    def answers_current_batch(content: Content) -> bool:
        if content.type not in {"function_approval_response", "function_result"}:
            return False
        for item in batch_items:
            request = _content_from_state(item.get("request"))
            if request is None:
                continue
            if item.get("kind") == "approval":
                function_call = request.function_call
                if content.type == "function_approval_response" and content.id in {
                    request.id,
                    function_call.id if function_call is not None else None,
                }:
                    return True
                if (
                    content.type == "function_result"
                    and function_call is not None
                    and content.call_id == function_call.call_id
                ):
                    return True
            elif (
                item.get("kind") == "host"
                and content.type == "function_result"
                and content.call_id == request.call_id
                and (content.id is None or request.id is None or content.id == request.id)
            ):
                return True
        return False

    def finish_current_batch() -> None:
        nonlocal batch_items, batch_kinds
        if not batch_items:
            return
        request_batches.append((last_request_index, batch_items, batch_kinds))
        batch_items = []
        batch_kinds = set()

    for message in messages:
        if (
            message.role == "user"
            and batch_items
            and not any(answers_current_batch(content) for content in message.contents)
        ):
            finish_current_batch()
        for content in message.contents:
            content_index += 1
            if batch_items and answers_current_batch(content):
                finish_current_batch()
            if content.type == "function_approval_request":
                kind = "approval"
            elif content.type == "function_call" and content.user_input_request:
                kind = "host"
            else:
                continue
            last_request_index = content_index
            batch_kinds.add(kind)
            batch_items.append({"kind": kind, "request": content.to_dict()})
    finish_current_batch()

    responses_by_batch: list[list[Content]] = [[] for _ in request_batches]
    latest_approval_by_identity: dict[str, int] = {}
    latest_approval_by_call: dict[str, int] = {}
    latest_host_by_occurrence: dict[tuple[str, str], int] = {}
    latest_host_by_call: dict[str, int] = {}
    latest_idless_host_by_call: dict[str, int] = {}
    reserved_host_result_ids: set[int] = set()
    response_content_indices: dict[int, int] = {}
    host_result_content_indices: dict[int, int] = {}
    next_batch_index = 0

    def register_request_batch(batch_index: int) -> None:
        for item in request_batches[batch_index][1]:
            request = _content_from_state(item.get("request"))
            if request is None:
                continue
            if item.get("kind") == "approval":
                function_call = request.function_call
                for identity in (
                    request.id,
                    function_call.id if function_call is not None else None,
                ):
                    if identity is not None:
                        latest_approval_by_identity[identity] = batch_index
                if function_call is not None and function_call.call_id is not None:
                    latest_approval_by_call[function_call.call_id] = batch_index
            elif item.get("kind") == "host" and request.call_id is not None:
                latest_host_by_call[request.call_id] = batch_index
                if request.id is None:
                    latest_idless_host_by_call[request.call_id] = batch_index
                else:
                    latest_host_by_occurrence[request.call_id, request.id] = batch_index

    for response_index, content in enumerate(flattened_contents):
        if content.type not in {"function_approval_response", "function_result"}:
            continue
        while next_batch_index < len(request_batches) and request_batches[next_batch_index][0] < response_index:
            register_request_batch(next_batch_index)
            next_batch_index += 1

        owner_candidates: list[tuple[int, str]] = []
        approval_batch_index: int | None = None
        host_batch_index: int | None = None
        exact_host_batch_index: int | None = None
        if content.type == "function_approval_response":
            identities = {
                str(identity)
                for identity in (
                    content.additional_properties.get(_APPROVAL_REQUEST_ID_KEY),
                    content.id,
                )
                if identity is not None
            }
            owner_candidates.extend(
                (batch_index, "approval")
                for identity in identities
                if (batch_index := latest_approval_by_identity.get(identity)) is not None
            )
        elif content.call_id is not None:
            approval_batch_index = latest_approval_by_call.get(content.call_id)
            if approval_batch_index is not None:
                owner_candidates.append((approval_batch_index, "approval"))
            if content.id is None:
                host_batch_index = latest_host_by_call.get(content.call_id)
            else:
                exact_host_batch_index = latest_host_by_occurrence.get((content.call_id, content.id))
                host_batch_index = max(
                    (
                        batch_index
                        for batch_index in (
                            exact_host_batch_index,
                            latest_idless_host_by_call.get(content.call_id),
                        )
                        if batch_index is not None
                    ),
                    default=None,
                )
            if host_batch_index is not None:
                owner_candidates.append((host_batch_index, "host"))

        if not owner_candidates:
            continue
        if exact_host_batch_index is not None:
            owner_batch_index, owner_kind = exact_host_batch_index, "host"
        else:
            owner_batch_index, owner_kind = max(
                owner_candidates,
                key=lambda candidate: (candidate[0], candidate[1] == "host"),
            )
        responses_by_batch[owner_batch_index].append(content)
        response_content_indices[id(content)] = response_index
        if owner_kind == "host" and (exact_host_batch_index is not None or approval_batch_index != owner_batch_index):
            reserved_host_result_ids.add(id(content))
            host_result_content_indices[id(content)] = response_index

    batch_matches: list[tuple[set[int], bool, list[Content], set[int]]] = []
    matched_host_result_ids = set(reserved_host_result_ids)
    for batch_index, (_, items, _) in enumerate(request_batches):
        responses = responses_by_batch[batch_index]
        match = _match_mixed_pause_responses(
            items,
            responses,
            allow_idless_host_duplicates=False,
        )
        batch_matches.append(match)
        matched_response_ids = match[0]
        for response in responses:
            response_id = id(response)
            if response.type == "function_result" and response_id in matched_response_ids:
                matched_host_result_ids.add(response_id)
                host_result_content_indices[response_id] = response_content_indices[response_id]

    # The collected mapping keeps one response per approval id, so an earlier response would hide a
    # later one sharing its id. Every unsettled response object must count as pending instead.
    settled_approval_response_ids: set[int] = set()
    _collect_approval_responses(
        messages,
        non_approval_result_ids=matched_host_result_ids,
        settled_response_ids=settled_approval_response_ids,
    )
    pending_approval_response_ids = {
        id(content)
        for message in messages
        for content in message.contents
        if content.type == "function_approval_response"
        and not _is_hosted_tool_approval(content)
        and content.id is not None
        and content.function_call is not None
        and content.function_call.call_id is not None
        and id(content) not in settled_approval_response_ids
    }
    pending_approval_batch_indices = {
        batch_index
        for batch_index, responses in enumerate(responses_by_batch)
        if any(id(response) in pending_approval_response_ids for response in responses)
    }
    first_pending_approval_content_index = min(
        (request_batches[batch_index][0] for batch_index in pending_approval_batch_indices),
        default=None,
    )
    active_host_result_ids = {
        result_id
        for result_id, response_index in host_result_content_indices.items()
        if first_pending_approval_content_index is not None and response_index > first_pending_approval_content_index
    }
    for batch_index in range(len(request_batches) - 1, -1, -1):
        _, _, kinds = request_batches[batch_index]
        matched_response_ids, incomplete, ordered_responses, ordered_host_result_ids = batch_matches[batch_index]
        if kinds != {"approval", "host"}:
            continue
        if incomplete:
            return True, active_host_result_ids

        if matched_response_ids.isdisjoint(pending_approval_response_ids):
            continue

        original_host_result_ids = matched_response_ids & active_host_result_ids
        active_host_result_ids.difference_update(original_host_result_ids)
        active_host_result_ids.update(ordered_host_result_ids)
        filtered_messages: list[Message] = []
        for message in messages:
            message.contents = [content for content in message.contents if id(content) not in matched_response_ids]
            if message.contents:
                filtered_messages.append(message)
        filtered_messages.append(Message(role="user", contents=ordered_responses))
        messages[:] = filtered_messages
        return False, active_host_result_ids
    return False, active_host_result_ids


def _collect_approval_responses(
    messages: list[Message],
    *,
    non_approval_result_ids: set[int] | None = None,
    protected_response_ids: set[int] | None = None,
    protected_result_ids_to_remove: set[int] | None = None,
    settled_response_ids: set[int] | None = None,
) -> dict[str, Content]:
    """Collect approval responses (both approved and rejected) from messages.

    Hosted tool approvals (e.g. MCP) are excluded because they must be
    forwarded to the API as-is rather than processed locally.

    When ``settled_response_ids`` is supplied it is populated with the object identity of
    every approval response this correlation considered settled, meaning superseded by a
    later request or consumed by a terminal result. Unlike the returned mapping, which
    keeps one response per approval id, this set covers every individual response object,
    so callers that need to reason about duplicate approval ids must use it rather than
    the mapping values.
    """
    approval_responses: list[Content] = []
    pending_by_call_id: dict[str, deque[Content]] = {}
    pending_by_approval_id: dict[str, Content] = {}
    pending_requests_by_call_id: dict[str, deque[Content]] = {}
    pending_requests_by_id: dict[str, Content] = {}
    latest_requests_by_id: dict[str, Content] = {}
    request_ids_by_occurrence: dict[str, str] = {}
    response_requests: dict[int, Content] = {}
    protected_requests: list[Content] = []
    closed_request_occurrences: set[int] = set()
    latest_closed_request_by_call_id: dict[str, Content] = {}
    result_ids_by_request_occurrence: dict[int, set[int]] = {}
    resolved_response_ids: set[int] = set()
    for message in messages:
        for content in message.contents:
            if content.type == "function_approval_request" and content.id is not None:
                if superseded := pending_by_approval_id.pop(content.id, None):
                    resolved_response_ids.add(id(superseded))
                function_call = content.function_call
                if (
                    function_call is not None
                    and function_call.call_id is not None
                    and not _is_hosted_tool_approval(content)
                    and content.id not in pending_requests_by_id
                ):
                    pending_requests_by_id[content.id] = content
                    latest_requests_by_id[content.id] = content
                    pending_requests_by_call_id.setdefault(function_call.call_id, deque()).append(content)
                    if function_call.id is not None:
                        request_ids_by_occurrence[function_call.id] = content.id
                continue
            if content.type == "function_approval_response" and not _is_hosted_tool_approval(content):
                function_call = content.function_call
                if function_call is None or function_call.call_id is None:
                    continue
                request_id = request_ids_by_occurrence.get(content.id, content.id) if content.id is not None else None
                request = latest_requests_by_id.get(request_id) if request_id is not None else None
                is_protected = protected_response_ids is not None and id(content) in protected_response_ids
                if not is_protected and request is not None and id(request) in closed_request_occurrences:
                    # Closed already, so it can never execute; mark it settled so replay stays inert.
                    resolved_response_ids.add(id(content))
                    continue
                approval_responses.append(content)
                if content.id is not None:
                    pending_by_approval_id[content.id] = content
                if request is not None:
                    if is_protected:
                        protected_requests.append(request)
                    else:
                        response_requests[id(content)] = request
                        if request.id is not None and pending_requests_by_id.get(request.id) is request:
                            pending_requests_by_id.pop(request.id, None)
                pending_by_call_id.setdefault(function_call.call_id, deque()).append(content)
                continue
            if content.call_id is None:
                continue
            if non_approval_result_ids is not None and id(content) in non_approval_result_ids:
                continue
            is_terminal_result = content.type == "function_result"
            is_follow_up_request = content.user_input_request and content.type not in {
                "function_approval_request",
                "function_approval_response",
            }
            if not (is_terminal_result or is_follow_up_request):
                continue
            pending_responses = pending_by_call_id.get(content.call_id)
            while pending_responses and id(pending_responses[0]) in resolved_response_ids:
                pending_responses.popleft()
            if pending_responses and (
                protected_response_ids is None or id(pending_responses[0]) not in protected_response_ids
            ):
                resolved = pending_responses.popleft()
                resolved_response_ids.add(id(resolved))
                if request := response_requests.get(id(resolved)):
                    closed_request_occurrences.add(id(request))
                if resolved.id is not None and pending_by_approval_id.get(resolved.id) is resolved:
                    pending_by_approval_id.pop(resolved.id, None)
                continue
            if not is_terminal_result:
                continue
            pending_requests = pending_requests_by_call_id.get(content.call_id)
            while pending_requests and (
                pending_requests[0].id is None
                or pending_requests_by_id.get(pending_requests[0].id) is not pending_requests[0]
            ):
                pending_requests.popleft()
            if pending_requests:
                request = pending_requests.popleft()
                closed_request_occurrences.add(id(request))
                latest_closed_request_by_call_id[content.call_id] = request
                result_ids_by_request_occurrence.setdefault(id(request), set()).add(id(content))
                if request.id is not None and pending_requests_by_id.get(request.id) is request:
                    pending_requests_by_id.pop(request.id, None)
            elif request := latest_closed_request_by_call_id.get(content.call_id):
                result_ids_by_request_occurrence.setdefault(id(request), set()).add(id(content))

    if protected_result_ids_to_remove is not None:
        for request in protected_requests:
            protected_result_ids_to_remove.update(result_ids_by_request_occurrence.get(id(request), ()))

    collected_responses: dict[str, Content] = {}
    for content in approval_responses:
        if id(content) in resolved_response_ids or content.id is None:
            continue
        collected_responses.setdefault(content.id, content)
    if settled_response_ids is not None:
        settled_response_ids.update(resolved_response_ids)
    return collected_responses


def _collect_unanswered_approval_requests(messages: Sequence[Message]) -> list[Content]:
    unanswered_by_id: dict[str, Content] = {}
    requests_by_call_id: dict[str, deque[Content]] = {}
    request_ids_by_occurrence: dict[str, str] = {}
    latest_requests_by_id: dict[str, Content] = {}
    closed_request_occurrences: set[int] = set()
    answered_requests_by_call_id: dict[str, deque[Content | None]] = {}

    for message in messages:
        for content in message.contents:
            if content.type == "function_approval_request":
                function_call = content.function_call
                if content.id is None or function_call is None or function_call.call_id is None:
                    continue
                if content.id not in unanswered_by_id:
                    unanswered_by_id[content.id] = content
                    latest_requests_by_id[content.id] = content
                    requests_by_call_id.setdefault(function_call.call_id, deque()).append(content)
                    if function_call.id is not None:
                        request_ids_by_occurrence[function_call.id] = content.id
                continue
            if content.type == "function_approval_response":
                function_call = content.function_call
                if content.id is not None:
                    request_id = request_ids_by_occurrence.get(content.id, content.id)
                    request = latest_requests_by_id.get(request_id)
                    if request is not None and id(request) in closed_request_occurrences:
                        continue
                    if request is not None and unanswered_by_id.get(request_id) is request:
                        unanswered_by_id.pop(request_id, None)
                    if function_call is not None and function_call.call_id is not None:
                        answered_requests_by_call_id.setdefault(function_call.call_id, deque()).append(request)
                continue
            if content.call_id is None:
                continue
            is_terminal_result = content.type == "function_result"
            is_follow_up_request = content.user_input_request and content.type not in {
                "function_approval_request",
                "function_approval_response",
            }
            if not (is_terminal_result or is_follow_up_request):
                continue
            answered_requests = answered_requests_by_call_id.get(content.call_id)
            if answered_requests:
                request = answered_requests.popleft()
                if request is not None:
                    closed_request_occurrences.add(id(request))
                continue
            requests = requests_by_call_id.get(content.call_id)
            while requests and (requests[0].id is None or unanswered_by_id.get(requests[0].id) is not requests[0]):
                requests.popleft()
            if requests:
                resolved = requests.popleft()
                closed_request_occurrences.add(id(resolved))
                if resolved.id is not None:
                    unanswered_by_id.pop(resolved.id, None)

    return list(unanswered_by_id.values())


def _derive_stateless_approval_response_order(
    messages: Sequence[Message],
    approval_responses: Sequence[Content],
) -> list[dict[str, str | None]]:
    """Recover approval order from unresolved requests when no session state exists."""
    response_content_ids = {id(response) for response in approval_responses}
    history_without_responses: list[Message] = []
    for message in messages:
        copied_message = copy.copy(message)
        copied_message.contents = [content for content in message.contents if id(content) not in response_content_ids]
        history_without_responses.append(copied_message)

    response_ids = {response.id for response in approval_responses if response.id is not None}
    response_call_ids = {
        response.function_call.call_id
        for response in approval_responses
        if response.function_call is not None and response.function_call.call_id is not None
    }
    order: list[dict[str, str | None]] = []
    for request in _collect_unanswered_approval_requests(history_without_responses):
        function_call = request.function_call
        if function_call is None:
            continue
        if (
            request.id not in response_ids
            and function_call.id not in response_ids
            and function_call.call_id not in response_call_ids
        ):
            continue
        order.append({"id": function_call.id or request.id, "call_id": function_call.call_id})
    return order


_APPROVAL_CONTENT_TYPES: Final[frozenset[str]] = frozenset({"function_approval_request", "function_approval_response"})
_PLAIN_CONTENT_TYPES: Final[frozenset[str]] = frozenset({"text", "data", "uri"})


def _layout_kind(message: Message) -> Literal["call", "result", "approval", "plain", "other"]:
    """Classify a message by what a provider sees of it, for ``_keep_results_behind_their_calls``."""
    types = {content.type for content in message.contents}
    if "function_call" in types:
        return "call"
    if types == {"function_result"}:
        return "result"
    if types <= _APPROVAL_CONTENT_TYPES:
        # Providers drop approval contents, so a message that holds only those does not separate anything.
        return "approval"
    if types <= _PLAIN_CONTENT_TYPES | _APPROVAL_CONTENT_TYPES:
        return "plain"
    return "other"


def _keep_results_behind_their_calls(messages: list[Message]) -> None:
    """Reorder the model input so that no plain message sits between a tool call and its result.

    Providers such as Chat Completions and Anthropic reject any message between a call and its result. A turn that
    carries user text next to an approval decision or a Host result produces that order, and stored history keeps it,
    so every later turn would fail. This pass moves such a result message up, directly behind the message that holds
    its call. It only reorders the list: it never edits a message, never touches stored history, and leaves a valid
    order as it is. A result message stays where it is when one of its results has no open call, when it shares its
    message with other content, or when content other than plain text (reasoning, hosted tool items) sits between it
    and its call. The pass must not raise: approved tools have already run when it is called.
    """
    kinds = [_layout_kind(message) for message in messages]
    open_calls: dict[str, list[int]] = {}
    anchors: dict[int, int] = {}
    unpaired: set[int] = set()
    for index, message in enumerate(messages):
        for content in message.contents:
            if content.call_id is None:
                continue
            if content.type == "function_call":
                open_calls.setdefault(content.call_id, []).append(index)
            elif content.type == "function_result" and kinds[index] == "result":
                # The nearest call wins, so a stale call that never got a result does not take a later result.
                if calls := open_calls.get(content.call_id):
                    anchors[index] = max(anchors.get(index, -1), calls.pop())
                else:
                    unpaired.add(index)

    insert_before: dict[int, list[int]] = {}
    for index, anchor in anchors.items():
        if index in unpaired:
            continue
        between = range(anchor + 1, index)
        if any(kinds[position] == "other" for position in between):
            continue
        if (gap := next((position for position in between if kinds[position] == "plain"), None)) is not None:
            insert_before.setdefault(gap, []).append(index)
    if not insert_before:
        return

    moved = {index for indexes in insert_before.values() for index in indexes}
    reordered: list[Message] = []
    for index, message in enumerate(messages):
        reordered.extend(messages[moved_index] for moved_index in sorted(insert_before.get(index, ())))
        if index not in moved:
            reordered.append(message)
    messages[:] = reordered
    logger.debug("Moved %d tool result message(s) directly behind their calls.", len(moved))


def _drop_answered_approval_requests(messages: list[Message]) -> None:
    """Remove local approval requests that no longer wait for a decision from the model input.

    A retry restores the results of a failed run behind a history that still holds the request they answer, after the
    history filter has run. Providers ignore such a request or, like Anthropic, turn its message into an empty one
    between a call and its result. This applies the history filter's rule to the whole input. A request that still
    waits for a decision stays, and so does a hosted one, which is provider protocol data.
    """
    from ._sessions import _approval_controls_to_keep  # pyright: ignore[reportPrivateUsage]

    keep = _approval_controls_to_keep(messages)
    answered = {
        id(content)
        for message in messages
        for content in message.contents
        if content.type == "function_approval_request"
        and not _is_hosted_tool_approval(content)
        and id(content) not in keep
    }
    if not answered:
        return
    cleaned: list[Message] = []
    for message in messages:
        contents = [content for content in message.contents if id(content) not in answered]
        if not contents:
            continue
        if len(contents) == len(message.contents):
            cleaned.append(message)
        else:
            trimmed = copy.copy(message)
            trimmed.contents = contents
            cleaned.append(trimmed)
    messages[:] = cleaned


def _remove_unanswered_approval_batches_from_model_input(messages: list[Message]) -> None:
    pending_requests = _collect_unanswered_approval_requests(messages)
    if not pending_requests:
        return

    pending_approval_ids = {request.id for request in pending_requests if request.id is not None}
    pending_call_ids = {
        request.function_call.call_id
        for request in pending_requests
        if request.function_call is not None and request.function_call.call_id is not None
    }
    open_calls_by_id: dict[str, deque[tuple[Content, int]]] = {}
    bound_call_content_ids: set[int] = set()
    call_batch_message_indices: set[int] = set()
    bound_approval_ids: set[str] = set()

    for message_index, message in enumerate(messages):
        for content in message.contents:
            if content.type == "function_call" and content.call_id:
                open_calls_by_id.setdefault(content.call_id, deque()).append((content, message_index))
                continue
            if content.type == "function_result" and content.call_id:
                if open_calls := open_calls_by_id.get(content.call_id):
                    resolved_call, _ = open_calls.popleft()
                    bound_call_content_ids.discard(id(resolved_call))
                continue
            if (
                content.type != "function_approval_request"
                or content.id is None
                or content.id not in pending_approval_ids
                or content.id in bound_approval_ids
                or content.function_call is None
                or content.function_call.call_id is None
            ):
                continue
            bound_approval_ids.add(content.id)
            open_calls = open_calls_by_id.get(content.function_call.call_id)
            bound_call = next(
                (call for call in open_calls or () if id(call[0]) not in bound_call_content_ids),
                None,
            )
            if bound_call is None:
                call_batch_message_indices.add(message_index)
            else:
                bound_call_content_ids.add(id(bound_call[0]))
                call_batch_message_indices.add(bound_call[1])

    unanswered_call_content_ids = {
        id(function_call) for open_calls in open_calls_by_id.values() for function_call, _ in open_calls
    }
    fully_pending_call_message_indices: set[int] = set()
    for message_index in call_batch_message_indices:
        call_contents = [
            content
            for content in messages[message_index].contents
            if content.type in {"function_call", "mcp_server_tool_call"}
        ]
        if call_contents and all(
            id(content) in unanswered_call_content_ids or content.call_id in pending_call_ids
            for content in call_contents
        ):
            fully_pending_call_message_indices.add(message_index)

    for call_message_index in tuple(fully_pending_call_message_indices):
        reasoning_index = call_message_index - 1
        while (
            reasoning_index >= 0
            and messages[reasoning_index].role == "assistant"
            and messages[reasoning_index].contents
            and all(content.type == "text_reasoning" for content in messages[reasoning_index].contents)
        ):
            fully_pending_call_message_indices.add(reasoning_index)
            reasoning_index -= 1

    filtered_messages: list[Message] = []
    for message_index, message in enumerate(messages):
        filtered_contents = [
            content
            for content in message.contents
            if not (
                (content.type == "function_approval_request" and content.id in pending_approval_ids)
                or (
                    message_index in call_batch_message_indices
                    and (
                        (content.type == "function_call" and id(content) in unanswered_call_content_ids)
                        or (content.type == "mcp_server_tool_call" and content.call_id in pending_call_ids)
                    )
                )
                or (message_index in fully_pending_call_message_indices and content.type == "text_reasoning")
            )
        ]
        if not filtered_contents:
            continue
        message.contents = filtered_contents
        filtered_messages.append(message)
    messages[:] = filtered_messages


@dataclass
class _ApprovalCallOccurrence:
    function_call: Content
    approval_id: str | None = None
    closed: bool = False


def _replace_approval_contents_with_results(
    messages: list[Message],
    pending_approval_responses: dict[str, Content],
    approved_function_result_groups: list[list[Content]],
    *,
    non_approval_result_ids: set[int] | None = None,
) -> list[Content]:
    """Replace approval request/response contents with function call/result contents in-place.

    Returns:
        The terminal contents produced while resolving the approval responses, in response order.
    """
    result_groups_by_call_id: dict[str, deque[list[Content]]] = {}
    for result_group in approved_function_result_groups:
        call_id = next(
            (
                result.function_call.call_id
                if result.type == "function_approval_request" and result.function_call is not None
                else result.call_id
                for result in result_group
                if result.call_id is not None
                or (
                    result.type == "function_approval_request"
                    and result.function_call is not None
                    and result.function_call.call_id is not None
                )
            ),
            None,
        )
        if call_id is not None:
            result_groups_by_call_id.setdefault(call_id, deque()).append(result_group)

    occurrences_by_call_id: dict[str, list[_ApprovalCallOccurrence]] = {}
    occurrences_by_approval_id: dict[str, list[_ApprovalCallOccurrence]] = {}
    seen_approval_requests: set[tuple[str, str, str | None, str]] = set()
    resolved_contents: list[Content] = []

    def find_open_occurrence(call_id: str, *, require_unbound: bool = False) -> _ApprovalCallOccurrence | None:
        for occurrence in occurrences_by_call_id.get(call_id, []):
            if occurrence.closed:
                continue
            if require_unbound and (occurrence.approval_id is not None or occurrence.function_call.user_input_request):
                continue
            return occurrence
        return None

    def find_open_host_occurrence(result: Content) -> _ApprovalCallOccurrence | None:
        if result.call_id is None:
            return None
        occurrences = occurrences_by_call_id.get(result.call_id, [])
        if result.id is not None:
            exact = next(
                (
                    occurrence
                    for occurrence in occurrences
                    if not occurrence.closed
                    and occurrence.function_call.user_input_request
                    and occurrence.function_call.id == result.id
                ),
                None,
            )
            if exact is not None:
                return exact
        return next(
            (
                occurrence
                for occurrence in occurrences
                if not occurrence.closed and occurrence.function_call.user_input_request
            ),
            None,
        )

    def find_approval_occurrence(approval_id: str) -> _ApprovalCallOccurrence | None:
        for occurrence in occurrences_by_approval_id.get(approval_id, []):
            if not occurrence.closed:
                return occurrence
        return None

    for msg in messages:
        contents_to_remove: list[int] = []
        replacement_groups_by_index: dict[int, list[Content]] = {}

        for content_idx, content in enumerate(msg.contents):
            if content.type == "function_call" and content.call_id:
                occurrences_by_call_id.setdefault(content.call_id, []).append(
                    _ApprovalCallOccurrence(function_call=content)
                )
            elif content.type == "function_approval_request":
                if _is_hosted_tool_approval(content):
                    continue
                if content.function_call is None or content.function_call.call_id is None or content.id is None:
                    continue
                call_id = content.function_call.call_id
                occurrence = find_open_occurrence(call_id, require_unbound=True)
                request_identity = (
                    content.id,
                    call_id,
                    content.function_call.name,
                    str(content.function_call.arguments),
                )
                if occurrence is None and request_identity in seen_approval_requests:
                    contents_to_remove.append(content_idx)
                    continue
                seen_approval_requests.add(request_identity)
                if occurrence is None:
                    occurrence = _ApprovalCallOccurrence(
                        function_call=content.function_call,
                        approval_id=content.id,
                    )
                    occurrences_by_call_id.setdefault(call_id, []).append(occurrence)
                    msg.contents[content_idx] = content.function_call
                else:
                    occurrence.approval_id = content.id
                    contents_to_remove.append(content_idx)
                occurrences_by_approval_id.setdefault(content.id, []).append(occurrence)
            elif content.type == "function_approval_response":
                if _is_hosted_tool_approval(content):
                    continue
                if content.function_call is None or content.function_call.call_id is None or content.id is None:
                    continue
                if content.id not in pending_approval_responses:
                    contents_to_remove.append(content_idx)
                    continue
                call_id = content.function_call.call_id
                occurrence = find_approval_occurrence(content.id)
                if occurrence is None:
                    occurrence = find_open_occurrence(call_id)
                replacements: list[Content] | None
                if _is_approval_granted(content.approved):
                    call_result_groups = result_groups_by_call_id.get(call_id)
                    replacements = call_result_groups.popleft() if call_result_groups else None
                else:
                    replacements = [
                        _rejection_result(
                            content.function_call,
                            id=occurrence.function_call.id if occurrence is not None else content.function_call.id,
                        )
                    ]
                if not replacements:
                    continue
                replacement_groups_by_index[content_idx] = replacements
                if occurrence is not None:
                    replacement_request = next(
                        (
                            replacement
                            for replacement in replacements
                            if replacement.type == "function_approval_request"
                        ),
                        None,
                    )
                    if replacement_request is not None:
                        occurrence.approval_id = replacement_request.id
                    else:
                        occurrence.closed = True
                resolved_contents.extend(replacements)
            elif content.type == "function_result":
                if content.call_id is None:
                    continue
                if non_approval_result_ids is not None and id(content) in non_approval_result_ids:
                    if occurrence := find_open_host_occurrence(content):
                        occurrence.closed = True
                    continue
                occurrence = find_open_occurrence(content.call_id)
                if occurrence is None:
                    continue
                occurrence.closed = True

        if replacement_groups_by_index:
            msg.role = (
                "assistant"
                if any(
                    replacement.user_input_request
                    for replacements in replacement_groups_by_index.values()
                    for replacement in replacements
                )
                else "tool"
            )
        if contents_to_remove or replacement_groups_by_index:
            removed_indexes = set(contents_to_remove)
            updated_contents: list[Content] = []
            for idx, existing in enumerate(msg.contents):
                if idx in removed_indexes:
                    continue
                replacements = replacement_groups_by_index.get(idx)
                if replacements is not None:
                    updated_contents.extend(replacements)
                else:
                    updated_contents.append(existing)
            msg.contents = updated_contents

    messages_to_remove: list[int] = []
    for msg_idx, msg in enumerate(messages):
        if not msg.contents:
            messages_to_remove.append(msg_idx)
    for msg_idx in reversed(messages_to_remove):
        messages.pop(msg_idx)
    return resolved_contents


def _ensure_function_call_identity(item: Content) -> tuple[str, str]:
    """Assign the same occurrence and correlation IDs before either persistence or execution."""
    if item.id is None:
        item.id = _generate_function_call_occurrence_id()
    if not item.call_id:
        item.call_id = item.id
        warnings.warn(
            "An actionable function_call had an empty call_id. Agent Framework used its generated "
            "Content.id for local correlation. Providers should supply and preserve their service call_id; "
            "this fallback will be removed in a future release.",
            FutureWarning,
            stacklevel=4,
        )
    return item.id, item.call_id


def _extract_function_calls(response: ChatResponse) -> list[Content]:
    completed_occurrence_ids: set[str] = set()
    open_occurrence_ids_by_call_id: dict[str, deque[str]] = {}
    seen_occurrence_ids: set[str] = set()
    candidate_calls: list[Content] = []
    for message in response.messages:
        for item in message.contents:
            if item.type == "function_result" and item.call_id:
                if open_occurrence_ids := open_occurrence_ids_by_call_id.get(item.call_id):
                    completed_occurrence_ids.add(open_occurrence_ids.popleft())
                continue
            if not _is_actionable_function_call(item):
                continue
            occurrence_id, call_id = _ensure_function_call_identity(item)
            if occurrence_id in seen_occurrence_ids:
                continue
            seen_occurrence_ids.add(occurrence_id)
            candidate_calls.append(item)
            open_occurrence_ids_by_call_id.setdefault(call_id, deque()).append(occurrence_id)
    return [function_call for function_call in candidate_calls if function_call.id not in completed_occurrence_ids]


def _prepend_function_call_messages(response: ChatResponse, function_call_messages: list[Message]) -> None:
    response.messages[:0] = function_call_messages


def _copy_messages_for_function_invocation(messages: Any) -> list[Message]:
    from ._types import normalize_messages

    copied_messages: list[Message] = []
    for message in normalize_messages(messages):
        copied_message = copy.copy(message)
        copied_message.contents = list(message.contents)
        copied_message.additional_properties = dict(message.additional_properties)
        copied_messages.append(copied_message)
    return copied_messages


def _function_call_limit_reached(total_function_calls: int, max_function_calls: int | None) -> bool:
    return max_function_calls is not None and total_function_calls >= max_function_calls


def _update_consecutive_error_count(
    errors_in_a_row: int,
    *,
    had_errors: bool,
    max_errors: int,
) -> tuple[int, bool]:
    if not had_errors:
        return 0, False
    errors_in_a_row += 1
    reached_error_limit = errors_in_a_row >= max_errors
    if reached_error_limit:
        logger.warning(
            "Maximum consecutive function call errors reached (%d). Stopping further function calls for this request.",
            max_errors,
        )
    return errors_in_a_row, reached_error_limit


def _disable_tools_at_function_call_limit(
    options: dict[str, Any],
    total_function_calls: int,
    max_function_calls: int | None,
) -> bool:
    if not _function_call_limit_reached(total_function_calls, max_function_calls):
        return False
    logger.info(
        "Maximum function calls reached (%d/%d). Stopping further function calls for this request.",
        total_function_calls,
        max_function_calls,
    )
    options["tool_choice"] = "none"
    return True


def _portable_budget_snapshot(budget_state: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a process-local function budget into durable elapsed state."""
    snapshot = copy.deepcopy(dict(budget_state))
    raw_start_time = snapshot.pop("start_time", perf_counter())
    start_time = float(raw_start_time) if isinstance(raw_start_time, int | float) else perf_counter()
    snapshot[_BUDGET_ELAPSED_SECONDS_KEY] = max(0.0, perf_counter() - start_time)
    snapshot[_BUDGET_PAUSED_AT_KEY] = time()
    return snapshot


def _restore_session_budget_state(
    invocation_session: AgentSession | None,
    budget_state: dict[str, Any],
) -> None:
    """Restore a process-local budget clock from durable session state."""
    state = _get_tool_approval_state(invocation_session, create=False)
    if invocation_session is None:
        return
    raw_snapshot: Any = None
    if state is not None:
        raw_batch = state.get(_PENDING_MIXED_PAUSE_BATCH_KEY)
        if isinstance(raw_batch, Mapping):
            raw_snapshot = cast(Mapping[str, Any], raw_batch).get(_DEFERRED_BUDGET_STATE_KEY)
    if not isinstance(raw_snapshot, Mapping):
        root_snapshot = invocation_session.state.get(_FUNCTION_INVOCATION_BUDGET_STATE_KEY)
        if isinstance(root_snapshot, Mapping):
            typed_root_snapshot = cast(Mapping[str, Any], root_snapshot)
            if _BUDGET_ELAPSED_SECONDS_KEY in typed_root_snapshot or _BUDGET_PAUSED_AT_KEY in typed_root_snapshot:
                raw_snapshot = typed_root_snapshot
    if not isinstance(raw_snapshot, Mapping):
        return

    snapshot = copy.deepcopy(dict(cast(Mapping[str, Any], raw_snapshot)))
    if _BUDGET_ELAPSED_SECONDS_KEY not in snapshot and _BUDGET_PAUSED_AT_KEY not in snapshot:
        return
    raw_elapsed = snapshot.pop(_BUDGET_ELAPSED_SECONDS_KEY, 0.0)
    raw_paused_at = snapshot.pop(_BUDGET_PAUSED_AT_KEY, None)
    elapsed = float(raw_elapsed) if isinstance(raw_elapsed, int | float) else 0.0
    paused_at = float(raw_paused_at) if isinstance(raw_paused_at, int | float) else time()
    elapsed += max(0.0, time() - paused_at)
    budget_state.clear()
    budget_state.update(snapshot)
    budget_state["start_time"] = perf_counter() - max(0.0, elapsed)


def _clear_budget_state_from_session(
    invocation_session: AgentSession | None,
    budget_state: dict[str, Any],
) -> None:
    """Persist a pending Host budget portably, otherwise clear completed state."""
    if invocation_session is None:
        return
    tool_state = cast("dict[str, Any]", invocation_session.state.get(_TOOL_APPROVAL_STATE_KEY))
    if isinstance(tool_state, dict):
        pending = tool_state.get(_PENDING_APPROVAL_REQUESTS_KEY)
        if pending:
            return
        pending_pause_batch = tool_state.get(_PENDING_MIXED_PAUSE_BATCH_KEY)
        if isinstance(pending_pause_batch, Mapping):
            updated_batch = dict(cast(Mapping[str, Any], pending_pause_batch))
            updated_batch[_DEFERRED_BUDGET_STATE_KEY] = _portable_budget_snapshot(budget_state)
            tool_state[_PENDING_MIXED_PAUSE_BATCH_KEY] = updated_batch
            invocation_session.state.pop(_FUNCTION_INVOCATION_BUDGET_STATE_KEY, None)
            return
    invocation_session.state.pop(_FUNCTION_INVOCATION_BUDGET_STATE_KEY, None)


def _response_invalidation_cleanup(
    invocation_session: AgentSession | None,
    budget_state: dict[str, Any],
    stream_error: list[ResponseInvalidatedException] | None = None,
) -> Callable[[ResponseInvalidatedException], None]:
    """Capture the last valid continuation and return invalidation cleanup."""
    service_session_id = (
        copy.deepcopy(invocation_session.service_session_id) if invocation_session is not None else None
    )

    def cleanup(error: ResponseInvalidatedException) -> None:
        if stream_error is not None:
            stream_error[:] = [error]
        budget_state.clear()
        if invocation_session is None:
            return
        invocation_session.state.pop(_FUNCTION_INVOCATION_BUDGET_STATE_KEY, None)
        invocation_session.service_session_id = service_session_id

    return cleanup


_InvalidationResultT = TypeVar("_InvalidationResultT")


async def _await_provider_call(
    operation: Callable[..., Awaitable[_InvalidationResultT]],
    on_invalidated: Callable[[ResponseInvalidatedException], None],
    *,
    on_failure: Callable[[], Awaitable[None]] | None = None,
    **kwargs: Any,
) -> _InvalidationResultT:
    """Await one provider operation, clean up invalidated local calls and report any other failure.

    ``on_failure`` runs before the failure leaves, so a caller can settle a service thread that the failure left
    open. Cancellation is a stop signal and is not a failure. An invalidated response is not one either: its calls
    are gone and no further model request may follow.
    """
    try:
        return await operation(**kwargs)
    except ResponseInvalidatedException as error:
        on_invalidated(error)
        raise
    except Exception:
        if on_failure is not None:
            await on_failure()
        raise


class _ProviderStreamScope:
    """Close a provider stream on exit, forwarding the error its owning stream is being closed with.

    Closing an async generator raises ``GeneratorExit`` at its suspended ``yield``, which hides why the
    consumer closed it. Without this, the provider stream would finish cleanup as a success.
    """

    def __init__(self, stream: ResponseStream[Any, Any], owner: Sequence[ResponseStream[Any, Any]]) -> None:
        self._stream = stream
        self._owner = owner

    async def __aenter__(self) -> ResponseStream[Any, Any]:
        return self._stream

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        closing_error = self._owner[0]._closing_error if self._owner else None  # pyright: ignore[reportPrivateUsage]
        if isinstance(exc, GeneratorExit) and closing_error is not None:
            try:
                await self._stream.close(closing_error)
            except Exception:
                logger.warning("Stream cleanup failed while handling an existing exception.", exc_info=True)
            return
        await self._stream.__aexit__(exc_type, exc, tb)


async def _iterate_provider_stream(
    stream: AsyncIterable[_InvalidationResultT],
    on_invalidated: Callable[[ResponseInvalidatedException], None],
    on_failure: Callable[[], Awaitable[None]] | None = None,
) -> AsyncIterable[_InvalidationResultT]:
    """Yield one provider stream, clean up invalidated local calls and report any other failure.

    The stream is advanced by hand, so ``on_failure`` sees only what the stream raises. An error that the consumer
    throws into this generator while it waits at ``yield`` is not a provider failure.
    """
    iterator = aiter(stream)
    while True:
        try:
            item = await anext(iterator)
        except StopAsyncIteration:
            return
        except ResponseInvalidatedException as error:
            on_invalidated(error)
            raise
        except Exception:
            if on_failure is not None:
                await on_failure()
            raise
        yield item


def _apply_batch_limit_decision(
    action: Literal["continue", "return", "stop"],
    options: dict[str, Any],
    budget_state: dict[str, Any],
    total_function_calls: int,
    max_function_calls: int | None,
    max_duration_seconds: float | None = None,
) -> None:
    if action != "continue" and action != "stop":
        return
    if max_duration_seconds is not None:
        elapsed = perf_counter() - budget_state["start_time"]
        if elapsed >= max_duration_seconds:
            logger.info(
                "Maximum duration reached (%.2fs / %.2fs). Stopping further function calls for this request.",
                elapsed,
                max_duration_seconds,
            )
            options["tool_choice"] = "none"
            budget_state["truncated"] = True

    if action == "stop":
        options["tool_choice"] = "none"
        budget_state["truncated"] = True
    else:
        if _disable_tools_at_function_call_limit(options, total_function_calls, max_function_calls):
            budget_state["truncated"] = True


def _record_function_calls(
    budget_state: dict[str, Any],
    total_function_calls: int,
    function_call_count: int,
) -> int:
    total_function_calls += function_call_count
    budget_state["total_function_calls"] = total_function_calls
    return total_function_calls


def _reset_required_tool_choice(options: dict[str, Any]) -> None:
    tool_choice = options.get("tool_choice")
    required_mode = isinstance(tool_choice, Mapping) and cast(Mapping[str, Any], tool_choice).get("mode") == "required"
    if tool_choice == "required" or required_mode:
        options["tool_choice"] = None


def _prepare_messages_for_next_iteration(prepared_messages: list[Message], response: ChatResponse[Any]) -> None:
    from ._types import Message

    if response.conversation_id is None:
        prepared_messages.extend(response.messages)
        return
    local_results = [
        content
        for message in response.messages[:-1]
        for content in message.contents
        if content.type in {"function_result", "shell_tool_result", "computer_tool_result"}
        and content.additional_properties.get(_LOCAL_TOOL_RESULT_KEY) is True
    ]
    prepared_messages[:] = (
        [Message(role="tool", contents=local_results)] if local_results else []
    ) + response.messages[-1:]


@dataclass
class _FunctionProcessingResult:
    """Control data produced while resolving or executing function calls.

    ``fresh_results`` holds the results that this step produced and that no model request has carried yet. A service
    thread that holds the matching calls needs them to stay valid when the next model request fails.
    """

    errors_in_a_row: int
    action: Literal["return", "continue", "stop"] = "continue"
    function_call_count: int = 0
    response_messages: tuple[Message, ...] = ()
    streaming_updates: tuple[ChatResponseUpdate, ...] = ()
    middleware_terminated: bool = False
    fresh_results: tuple[Content, ...] = ()
    caller_owned_results: bool = False
    service_recovery_input_messages: Sequence[Message] | None = None


def _fresh_results_of(contents: Iterable[Content]) -> tuple[Content, ...]:
    """Pick the function results a locally run tool produced out of a step's contents."""
    return tuple(content for content in contents if content.type == "function_result")


def _with_staged_host_results(
    input_messages: Sequence[Message],
    prepared_messages: Sequence[Message],
    host_result_ids: set[int],
) -> list[Message]:
    """Add the Host results that an earlier partial resume supplied to this run's input.

    The session holds those results until the batch completes, and no request has carried them to the service. A
    settlement or a retained retry must send them with the rest, or their calls stay open on the service.
    """
    from ._types import Message

    supplied = {
        (content.call_id, content.id)
        for message in input_messages
        for content in message.contents
        if content.type == "function_result"
    }
    staged = [
        copy.copy(content)
        for message in prepared_messages
        for content in message.contents
        if id(content) in host_result_ids and (content.call_id, content.id) not in supplied
    ]
    messages = [*input_messages, Message(role="tool", contents=staged)] if staged else list(input_messages)
    if isinstance(input_messages, _ReplacedRunInput):
        return _ReplacedRunInput(messages, input_messages.request_keys)
    return messages


_FunctionCallExecutor: TypeAlias = Callable[..., Awaitable[_FunctionExecutionBatch]]


def _messages_and_updates_for_terminal_contents(
    contents: Sequence[Content],
) -> tuple[tuple[Message, ...], tuple[ChatResponseUpdate, ...]]:
    from ._types import ChatResponseUpdate, Message

    messages: list[Message] = []
    updates: list[ChatResponseUpdate] = []
    current_role: Literal["assistant", "tool"] | None = None
    current_contents: list[Content] = []

    for content in contents:
        role: Literal["assistant", "tool"] = (
            "assistant" if content.type == "function_call" or content.user_input_request else "tool"
        )
        if current_role is not None and role != current_role:
            messages.append(Message(role=current_role, contents=current_contents))
            updates.append(ChatResponseUpdate(role=current_role, contents=current_contents))
            current_contents = []
        current_role = role
        current_contents.append(content)

    if current_role is not None:
        messages.append(Message(role=current_role, contents=current_contents))
        updates.append(ChatResponseUpdate(role=current_role, contents=current_contents))
    return tuple(messages), tuple(updates)


def _handle_function_call_results(
    *,
    response: ChatResponse,
    execution_results: list[Content],
    function_call_count: int,
    function_call_messages: list[Message] | None,
    errors_in_a_row: int,
    had_errors: bool,
    max_errors: int,
    middleware_terminated: bool,
) -> _FunctionProcessingResult:
    """Append execution results to the response and determine the next loop action."""
    from ._types import ChatResponseUpdate, Message

    if any(
        result.type in {"function_approval_request", "function_call"} or result.user_input_request
        for result in execution_results
    ):
        user_input_calls = [result for result in execution_results if result.type == "function_call"]
        user_input_by_occurrence = {result.id: result for result in user_input_calls if result.id is not None}
        user_input_by_call = {(result.call_id, result.name): result for result in user_input_calls if result.id is None}
        approval_requests = (
            [result for result in execution_results if result.type == "function_approval_request"]
            if user_input_calls
            else []
        )
        approval_by_occurrence = {
            result.function_call.id: result
            for result in approval_requests
            if result.function_call is not None and result.function_call.id is not None
        }
        approval_by_call = {
            (result.function_call.call_id, result.function_call.name): result
            for result in approval_requests
            if result.function_call is not None and result.function_call.id is None
        }
        inserted_approval_requests: set[int] = set()
        for message in response.messages:
            updated_contents: list[Content] = []
            for content in message.contents:
                if content.type != "function_call":
                    updated_contents.append(content)
                    continue
                replacement = (
                    user_input_by_occurrence.get(content.id)
                    if content.id is not None
                    else user_input_by_call.get((content.call_id, content.name))
                )
                updated_contents.append(replacement if replacement is not None else content)
                approval_request = (
                    approval_by_occurrence.get(content.id)
                    if content.id is not None
                    else approval_by_call.get((content.call_id, content.name))
                )
                if approval_request is not None:
                    updated_contents.append(approval_request)
                    inserted_approval_requests.add(id(approval_request))
            message.contents = updated_contents
        # Only add items that aren't already in the message (e.g. function_approval_request wrappers).
        # Declaration-only function_call items are already present from the LLM response.
        new_items = [
            result
            for result in execution_results
            if result.type != "function_call" and id(result) not in inserted_approval_requests
        ]
        response_messages, _ = _messages_and_updates_for_terminal_contents(new_items)
        if (
            response_messages
            and all(message.role == "assistant" for message in response_messages)
            and response.messages
            and response.messages[0].role == "assistant"
        ):
            for message in response_messages:
                response.messages[0].contents.extend(message.contents)
        else:
            response.messages.extend(response_messages)
        streaming_items: list[Content] = []
        for result in execution_results:
            if result.type == "function_call":
                metadata_only_result = copy.copy(result)
                metadata_only_result.arguments = None
                streaming_items.append(metadata_only_result)
            else:
                streaming_items.append(result)
        _, streaming_updates = _messages_and_updates_for_terminal_contents(streaming_items)
        return _FunctionProcessingResult(
            errors_in_a_row=errors_in_a_row,
            action="return",
            function_call_count=function_call_count,
            response_messages=response_messages,
            streaming_updates=streaming_updates,
            middleware_terminated=middleware_terminated,
        )

    errors_in_a_row, reached_error_limit = _update_consecutive_error_count(
        errors_in_a_row,
        had_errors=had_errors,
        max_errors=max_errors,
    )

    response.messages.append(Message(role="tool", contents=execution_results))
    if function_call_messages is not None:
        function_call_messages.extend(response.messages)
    return _FunctionProcessingResult(
        errors_in_a_row=errors_in_a_row,
        action="stop" if reached_error_limit else "continue",
        function_call_count=function_call_count,
        streaming_updates=(ChatResponseUpdate(contents=execution_results, role="tool"),),
        middleware_terminated=middleware_terminated,
        fresh_results=_fresh_results_of(execution_results),
    )


def _merge_deferred_mixed_pause_results(
    prepared_messages: list[Message],
    *,
    host_result_ids: set[int],
    deferred_function_calls: Sequence[Content],
    result_groups: Sequence[Sequence[Content]],
    function_call_order: Sequence[Mapping[str, str | None]],
) -> None:
    """Append Host and local results in the original model call order."""
    host_results = [
        content for message in prepared_messages for content in message.contents if id(content) in host_result_ids
    ]
    host_by_occurrence = {content.id: content for content in host_results if content.id is not None}
    host_by_call: dict[str, deque[Content]] = {}
    for content in host_results:
        if content.call_id is not None:
            host_by_call.setdefault(content.call_id, deque()).append(content)

    result_groups_by_occurrence: dict[str, list[Content]] = {}
    result_groups_by_call: dict[str, deque[list[Content]]] = {}
    for function_call, result_group in zip(deferred_function_calls, result_groups):
        copied_group = list(result_group)
        if function_call.id is not None:
            result_groups_by_occurrence[function_call.id] = copied_group
        if function_call.call_id is not None:
            result_groups_by_call.setdefault(function_call.call_id, deque()).append(copied_group)

    ordered_contents: list[Content] = []
    used_host_results: set[int] = set()
    for order_item in function_call_order:
        occurrence_id = order_item.get("id")
        call_id = order_item.get("call_id")
        if occurrence_id is not None and occurrence_id in result_groups_by_occurrence:
            ordered_contents.extend(result_groups_by_occurrence.pop(occurrence_id))
            continue
        if occurrence_id is not None and (host_result := host_by_occurrence.get(occurrence_id)) is not None:
            ordered_contents.append(host_result)
            used_host_results.add(id(host_result))
            continue
        if call_id is not None and (call_groups := result_groups_by_call.get(call_id)):
            ordered_contents.extend(call_groups.popleft())
            continue
        if call_id is not None and (call_results := host_by_call.get(call_id)):
            host_result = call_results.popleft()
            if id(host_result) not in used_host_results:
                ordered_contents.append(host_result)
                used_host_results.add(id(host_result))

    for result_group in result_groups_by_occurrence.values():
        ordered_contents.extend(result_group)
    ordered_contents.extend(content for content in host_results if id(content) not in used_host_results)

    for message in prepared_messages:
        message.contents = [content for content in message.contents if id(content) not in host_result_ids]
    prepared_messages[:] = [message for message in prepared_messages if message.contents]
    model_messages, _ = _messages_and_updates_for_terminal_contents(ordered_contents)
    prepared_messages.extend(model_messages)


async def _resolve_deferred_mixed_pause_calls(
    *,
    prepared_messages: list[Message],
    options: dict[str, Any] | None,
    errors_in_a_row: int,
    max_errors: int,
    budget_state: dict[str, Any],
    execute_function_calls: _FunctionCallExecutor,
    invocation_session: AgentSession | None,
    host_result_ids: set[int],
    deferred_function_calls: Sequence[Content],
    function_call_order: Sequence[Mapping[str, str | None]],
    settle_results: Callable[[Sequence[Content]], Awaitable[None]] | None,
    recovery_input_messages: Sequence[Message],
    recovery_enabled: bool,
) -> _FunctionProcessingResult:
    """Reclassify and execute ordinary calls released by a Host-owned pause batch."""
    from ._middleware import MiddlewareFailure
    from ._types import Content

    if options and options.get("tool_choice") == "none":
        result_groups = [
            [
                Content.from_function_result(
                    call_id=function_call.call_id,  # type: ignore[arg-type]
                    id=function_call.id,
                    result="Error: Function invocation limit reached before the deferred tool could run.",
                    exception="FunctionInvocationLimit",
                    additional_properties=function_call.additional_properties,
                )
            ]
            for function_call in deferred_function_calls
        ]
        should_terminate = False
        executed_function_count = 0
        had_errors = True
    else:
        try:
            execution = await execute_function_calls(
                function_calls=list(deferred_function_calls),
                options=options,
            )
        except MiddlewareFailure as exc:
            await _abort_function_batch(
                exc,
                deferred_function_calls,
                session=invocation_session,
                recovery_input_messages=recovery_input_messages,
                recovery_enabled=recovery_enabled,
                settle=settle_results,
                replay=True,
            )
            raise
        result_groups = execution.result_groups
        should_terminate = execution.should_terminate
        executed_function_count = execution.executed_call_count
        had_errors = execution.had_errors

    _merge_deferred_mixed_pause_results(
        prepared_messages,
        host_result_ids=host_result_ids,
        deferred_function_calls=deferred_function_calls,
        result_groups=result_groups,
        function_call_order=function_call_order,
    )

    terminal_contents = [content for result_group in result_groups for content in result_group]
    pending_requests = [content for content in terminal_contents if content.type == "function_approval_request"]
    if pending_requests:
        _store_pending_approval_requests(invocation_session, pending_requests)
        if invocation_session is not None:
            invocation_session.state[_FUNCTION_INVOCATION_BUDGET_STATE_KEY] = _portable_budget_snapshot(budget_state)

    errors_in_a_row, reached_error_limit = _update_consecutive_error_count(
        errors_in_a_row,
        had_errors=had_errors,
        max_errors=max_errors,
    )
    requires_user_input = any(
        content.type in {"function_approval_request", "function_call"} or content.user_input_request
        for content in terminal_contents
    )
    response_messages, streaming_updates = _messages_and_updates_for_terminal_contents(terminal_contents)
    fresh_results = _fresh_results_of(terminal_contents)
    action: Literal["return", "continue", "stop"] = "continue"
    if should_terminate or requires_user_input:
        action = "return"
    elif reached_error_limit:
        action = "stop"
    return _FunctionProcessingResult(
        errors_in_a_row=errors_in_a_row,
        action=action,
        function_call_count=executed_function_count,
        response_messages=response_messages,
        streaming_updates=streaming_updates,
        middleware_terminated=should_terminate,
        fresh_results=fresh_results,
        caller_owned_results=bool(host_result_ids and fresh_results),
    )


async def _resolve_approval_responses(
    *,
    prepared_messages: list[Message],
    options: dict[str, Any] | None,
    errors_in_a_row: int,
    max_errors: int,
    execute_function_calls: _FunctionCallExecutor,
    budget_state: dict[str, Any] | None = None,
    invocation_session: AgentSession | None = None,
    approval_session_is_authoritative: bool = True,
    disable_approval_response_binding: bool = False,
    middleware_pipeline: FunctionMiddlewarePipeline | None = None,
    settle_results: Callable[[Sequence[Content]], Awaitable[None]] | None = None,
    recovery_input_messages: Sequence[Message] = (),
    recovery_enabled: bool = False,
) -> _FunctionProcessingResult:
    """Resolve inbound approval responses before the next model call.

    ``settle_results``, when provided, receives the results of the approved batch if executing it aborts with
    ``MiddlewareFailure``, so a service-managed conversation can be settled before the abort propagates (the
    replay's original calls belong to an earlier, already-persisted model turn).
    """
    from ._middleware import MiddlewareFailure
    from ._types import Content, Message

    approval_session = invocation_session if approval_session_is_authoritative else None
    completed_mixed_batch = False
    deferred_function_calls: list[Content] = []
    deferred_function_call_order: list[dict[str, str | None]] = []
    if _has_authoritative_approval_session(approval_session):
        incomplete_mixed_batch, completed_mixed_batch, host_result_ids = _stage_pending_mixed_pause_responses(
            prepared_messages,
            approval_session,
        )
        if incomplete_mixed_batch:
            return _FunctionProcessingResult(errors_in_a_row=errors_in_a_row, action="return")
        if completed_mixed_batch:
            deferred_function_calls, deferred_function_call_order = _load_deferred_mixed_pause_calls(approval_session)
            if not recovery_enabled:
                recovery_input_messages = _with_staged_host_results(
                    recovery_input_messages, prepared_messages, host_result_ids
                )
    else:
        partial_mixed_batch, host_result_ids = _stateless_mixed_pause_batch_status(prepared_messages)
        if not disable_approval_response_binding:
            # Runs before the partial-batch check below so untrusted inbound history is filtered
            # rather than raising. Settled occurrences are identified by the same correlation used
            # to execute approvals, so replaying a completed conversation is unaffected and only
            # responses that could still authorize an execution are removed.
            # Dropping responses changes which calls in the batch are still awaiting an answer, so the batch
            # is reclassified. Reclassification reorders the transcript and can change which responses are
            # settled, so repeat until nothing more is dropped; each pass removes at least one response.
            settled_response_ids: set[int] = set()
            _collect_approval_responses(
                prepared_messages,
                non_approval_result_ids=host_result_ids,
                settled_response_ids=settled_response_ids,
            )

            dropped_any = False
            while _drop_unrecorded_local_approval_responses(prepared_messages, settled_response_ids):
                dropped_any = True
                partial_mixed_batch, host_result_ids = _stateless_mixed_pause_batch_status(prepared_messages)

                settled_response_ids = set()
                _collect_approval_responses(
                    prepared_messages,
                    non_approval_result_ids=host_result_ids,
                    settled_response_ids=settled_response_ids,
                )
            if dropped_any:
                logger.warning(
                    "Ignored one or more local tool-approval responses because this run has no authoritative "
                    "AgentSession holding the matching approval request. Pass the same AgentSession back on the "
                    "run that resumes an approval, or set the 'disable_approval_response_binding' function "
                    "invocation configuration option to restore the previous unbound behavior."
                )
        if partial_mixed_batch:
            raise RuntimeError(
                "A mixed function-call batch requires responses for every approval and Host-owned request."
            )

    if completed_mixed_batch:
        state = _get_tool_approval_state(approval_session, create=False)
        if state is not None:
            state.pop(_PENDING_MIXED_PAUSE_BATCH_KEY, None)
        if deferred_function_calls:
            deferred_processing = await _resolve_deferred_mixed_pause_calls(
                prepared_messages=prepared_messages,
                options=options,
                errors_in_a_row=errors_in_a_row,
                max_errors=max_errors,
                budget_state=budget_state if budget_state is not None else {},
                execute_function_calls=execute_function_calls,
                invocation_session=approval_session,
                host_result_ids=host_result_ids,
                deferred_function_calls=deferred_function_calls,
                function_call_order=deferred_function_call_order,
                settle_results=settle_results,
                recovery_input_messages=recovery_input_messages,
                recovery_enabled=recovery_enabled,
            )
            deferred_processing.service_recovery_input_messages = recovery_input_messages
            return deferred_processing

    pending_responses_before_binding = list(
        _collect_approval_responses(prepared_messages, non_approval_result_ids=host_result_ids).values()
    )
    staged_response_ids: set[int] = set()
    staged_responses, function_call_order, waiting_requests = _stage_approval_batch_responses(
        approval_session,
        pending_responses_before_binding,
        staged_response_ids=staged_response_ids,
    )
    if waiting_requests is not None:
        response_messages, streaming_updates = _messages_and_updates_for_terminal_contents(waiting_requests)
        return _FunctionProcessingResult(
            errors_in_a_row=errors_in_a_row,
            action="return",
            response_messages=response_messages,
            streaming_updates=streaming_updates,
        )

    bound_response_ids = _bind_approval_responses_to_pending_requests(
        prepared_messages,
        approval_session,
        consume=False,
        staged_response_ids=staged_response_ids,
    )
    active_pending_ids = (
        set(_load_pending_approval_requests(approval_session))
        if _has_authoritative_approval_session(approval_session)
        else None
    )

    # 1. Restore safe siblings hidden with a prior approval batch.
    if staged_responses:
        prepared_messages.append(Message(role="user", contents=staged_responses))
    if not function_call_order and approval_session is None and not host_result_ids:
        pending_stateless_responses = _collect_approval_responses(prepared_messages)
        function_call_order = _derive_stateless_approval_response_order(
            prepared_messages,
            list(pending_stateless_responses.values()),
        )
    if function_call_order:
        ordered_ids = {item["id"] for item in function_call_order if item["id"] is not None}
        ordered_call_ids = {item["call_id"] for item in function_call_order if item["call_id"] is not None}
        batch_responses: list[Content] = []
        for message in prepared_messages:
            for content in message.contents:
                function_call = content.function_call if content.type == "function_approval_response" else None
                call_id = function_call.call_id if function_call is not None else content.call_id
                if (
                    content.type == "function_approval_response"
                    and (content.id in ordered_ids or call_id in ordered_call_ids)
                ) or id(content) in host_result_ids:
                    batch_responses.append(content)

        remaining_responses = list(batch_responses)
        ordered_responses: list[Content] = []
        for order_item in function_call_order:
            matching_index = next(
                (
                    index
                    for index, response in enumerate(remaining_responses)
                    if order_item["id"] is not None and response.id == order_item["id"]
                ),
                None,
            )
            if matching_index is None:
                matching_index = next(
                    (
                        index
                        for index, response in enumerate(remaining_responses)
                        if order_item["call_id"] is not None
                        and (
                            response.function_call.call_id
                            if response.type == "function_approval_response" and response.function_call is not None
                            else response.call_id
                        )
                        == order_item["call_id"]
                    ),
                    None,
                )
            if matching_index is not None:
                ordered_responses.append(remaining_responses.pop(matching_index))

        batch_response_ids = {id(response) for response in batch_responses}
        if batch_response_ids:
            for message in prepared_messages:
                message.contents = [content for content in message.contents if id(content) not in batch_response_ids]
            prepared_messages[:] = [message for message in prepared_messages if message.contents]
            prepared_messages.append(Message(role="user", contents=ordered_responses))

    # 2. With no new decision, hide any still-pending batch from model input while keeping it resumable in history.
    protected_result_ids_to_remove: set[int] = set()
    if not (
        pending_approval_responses := _collect_approval_responses(
            prepared_messages,
            non_approval_result_ids=host_result_ids,
            protected_response_ids=bound_response_ids,
            protected_result_ids_to_remove=protected_result_ids_to_remove,
        )
    ):
        _remove_unanswered_approval_batches_from_model_input(prepared_messages)
        return _FunctionProcessingResult(errors_in_a_row=errors_in_a_row)

    if protected_result_ids_to_remove:
        for message in prepared_messages:
            message.contents = [
                content for content in message.contents if id(content) not in protected_result_ids_to_remove
            ]
        prepared_messages[:] = [message for message in prepared_messages if message.contents]

    if bound_response_ids:
        pending = _load_pending_approval_requests(approval_session)
        consumed_pending = False
        for response in pending_approval_responses.values():
            request_id = response.additional_properties.get(_APPROVAL_REQUEST_ID_KEY)
            if id(response) in bound_response_ids and isinstance(request_id, str):
                consumed_pending = pending.pop(request_id, None) is not None or consumed_pending
        if consumed_pending:
            _save_pending_approval_requests(approval_session, pending)

    # 3. Execute approved decisions once. Rejected decisions are converted to results during normalization below.
    responses_to_execute = [
        response for response in pending_approval_responses.values() if _is_approval_granted(response.approved)
    ]
    responses_not_granted = [
        response for response in pending_approval_responses.values() if not _is_approval_granted(response.approved)
    ]
    if middleware_pipeline is not None and responses_not_granted:
        middleware_pipeline._notify_approval_responses(  # pyright: ignore[reportPrivateUsage]
            responses_not_granted, session=invocation_session
        )
    execution_result_groups: list[list[Content]] = []
    executed_function_count = 0
    should_terminate = False
    reached_error_limit = False
    if responses_to_execute and options and options.get("tool_choice") == "none":
        # No tool may run on this resume: a limit was reached, or the caller asked for a plain answer. The approval is
        # consumed, so answer each approved call with an error result, as the deferred path does. Without a result,
        # the orphaned call makes the provider reject this request and every later one.
        execution_result_groups = [
            [
                Content.from_function_result(
                    call_id=approved_call.call_id,  # type: ignore[arg-type]
                    id=approved_call.id,
                    result="Error: Function invocation limit reached before the approved tool could run.",
                    exception="FunctionInvocationLimit",
                    additional_properties=approved_call.additional_properties,
                )
            ]
            for approved_call in (_underlying_function_call(response) for response in responses_to_execute)
        ]
        errors_in_a_row, reached_error_limit = _update_consecutive_error_count(
            errors_in_a_row,
            had_errors=True,
            max_errors=max_errors,
        )
    elif responses_to_execute:
        try:
            execution = await execute_function_calls(
                function_calls=responses_to_execute,
                options=options,
            )
        except MiddlewareFailure as exc:
            # Fail-closed abort during an approved replay: the original calls belong to an already-persisted model
            # turn, so settle them on a service-managed conversation before propagating. A rejected decision is
            # consumed by now and its result already exists, so it is kept with the rest.
            _retain_completed_results(
                exc,
                [
                    (call, [_rejection_result(call, id=call.id)])
                    for call in map(_underlying_function_call, responses_not_granted)
                    if call.type == "function_call" and call.call_id is not None
                ],
            )
            await _abort_function_batch(
                exc,
                list(pending_approval_responses.values()),
                session=invocation_session,
                recovery_input_messages=recovery_input_messages,
                recovery_enabled=recovery_enabled,
                settle=settle_results,
                replay=True,
            )
            raise
        execution_result_groups = execution.result_groups
        executed_function_count = len(execution_result_groups)
        should_terminate = execution.should_terminate
        errors_in_a_row, reached_error_limit = _update_consecutive_error_count(
            errors_in_a_row,
            had_errors=execution.had_errors,
            max_errors=max_errors,
        )

    # 4. Snapshot unanswered siblings before normalization removes their wrappers, then merge them with
    # replacement requests produced while resolving this response.
    produced_replacement_request = any(
        content.type == "function_approval_request"
        and content.additional_properties.get("_replacement_approval_request") is True
        for result_group in execution_result_groups
        for content in result_group
    )
    pending_before_normalization = (
        [
            request
            for request in _collect_unanswered_approval_requests(prepared_messages)
            if active_pending_ids is None or request.id in active_pending_ids
        ]
        if produced_replacement_request
        else []
    )
    terminal_contents = _replace_approval_contents_with_results(
        prepared_messages,
        pending_approval_responses,
        execution_result_groups,
        non_approval_result_ids=host_result_ids,
    )
    pending_by_id = {
        request.id: request
        for request in (*pending_before_normalization, *_collect_unanswered_approval_requests(prepared_messages))
        if request.id is not None
    }
    if pending_by_id:
        surfaced_request_ids = {
            content.id for content in terminal_contents if content.type == "function_approval_request"
        }
        terminal_contents.extend(
            request for request_id, request in pending_by_id.items() if request_id not in surfaced_request_ids
        )
        _store_pending_approval_requests(approval_session, list(pending_by_id.values()))

    # 5. Return role-correct output and tell the outer loop whether to return, stop tools, or call the model.
    requires_user_input = any(
        result.type == "function_call" or result.user_input_request for result in terminal_contents
    )
    response_messages, streaming_updates = _messages_and_updates_for_terminal_contents(terminal_contents)
    action: Literal["return", "continue", "stop"] = "continue"
    if should_terminate or requires_user_input:
        action = "return"
    elif reached_error_limit:
        action = "stop"
    return _FunctionProcessingResult(
        errors_in_a_row=errors_in_a_row,
        action=action,
        function_call_count=executed_function_count,
        response_messages=response_messages,
        streaming_updates=streaming_updates,
        middleware_terminated=should_terminate,
        fresh_results=_fresh_results_of(terminal_contents),
        caller_owned_results=bool(host_result_ids and _fresh_results_of(terminal_contents)),
        service_recovery_input_messages=recovery_input_messages,
    )


async def _process_model_function_calls(
    *,
    response: ChatResponse,
    options: dict[str, Any] | None,
    function_call_messages: list[Message] | None,
    errors_in_a_row: int,
    max_errors: int,
    execute_function_calls: _FunctionCallExecutor,
    invocation_session: AgentSession | None = None,
    approval_session_is_authoritative: bool = True,
) -> _FunctionProcessingResult:
    """Execute function calls from a newly completed model response."""
    approval_session = invocation_session if approval_session_is_authoritative else None
    approval_requests = [
        content
        for message in response.messages
        for content in message.contents
        if content.type == "function_approval_request"
    ]
    # 1. Extract only actionable, unanswered calls from this model turn.
    tools = _extract_tools(options)
    function_calls = _extract_function_calls(response)
    if not (function_calls and tools):
        if approval_requests:
            _store_pending_approval_requests(approval_session, approval_requests)
        return _FunctionProcessingResult(errors_in_a_row=errors_in_a_row, action="return")

    # 2. Execute the batch once while preserving each call's result group.
    execution = await execute_function_calls(
        function_calls=function_calls,
        options=options,
    )

    # 3. Fold results into the response and translate errors or middleware termination into the next loop action.
    processing_result = _handle_function_call_results(
        response=response,
        execution_results=execution.contents,
        function_call_count=execution.executed_call_count,
        function_call_messages=function_call_messages,
        errors_in_a_row=errors_in_a_row,
        had_errors=execution.had_errors,
        max_errors=max_errors,
        middleware_terminated=execution.should_terminate,
    )
    has_pending_computer_call = any(
        content.type == "computer_tool_call" and content.user_input_request
        for message in response.messages
        for content in message.contents
    )
    if execution.should_terminate or has_pending_computer_call:
        processing_result.action = "return"
    if processing_result.action == "return":
        returned_approval_requests = [
            content
            for message in response.messages
            for content in message.contents
            if content.type == "function_approval_request"
        ]
        if returned_approval_requests:
            _store_pending_approval_requests(approval_session, returned_approval_requests)
    return processing_result


@dataclass(frozen=True)
class _SettlementTarget:
    """What a settlement request needs from the run it settles.

    ``options`` and ``request_kwargs`` are the run's own dicts, not copies. The loop updates the continuation in them
    after every model response, and a settlement must send to the continuation that is current when it runs.
    """

    super_get_response: Callable[..., Any]
    options: dict[str, Any]
    request_kwargs: dict[str, Any]
    compaction_strategy: CompactionStrategy | None
    tokenizer: TokenizerProtocol | None
    invocation_session: AgentSession | None


def _settlement_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """Return the options of a request that only settles results: no tool may run, and the service finishes it now."""
    settlement_options = {**options, "tool_choice": "none"}
    if "background" in settlement_options:
        settlement_options["background"] = False
    return settlement_options


OptionsCoT = TypeVar(
    "OptionsCoT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="ChatOptions[None]",
    covariant=True,
)


class FunctionInvocationLayer(Generic[OptionsCoT]):
    """Layer for chat clients to apply function invocation around get_response."""

    def __init__(
        self,
        *,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        function_invocation_configuration: FunctionInvocationConfiguration | None = None,
        **kwargs: Any,
    ) -> None:
        from ._middleware import categorize_middleware

        # Chat clients install only chat and function middleware. Agent middleware in
        # a bundle raises (a bundle must never be partially installed); bare agent
        # middleware is warned about and skipped inside categorize_middleware.
        categorized_middleware = categorize_middleware(middleware, supported_categories=("chat", "function"))
        self.function_middleware: list[FunctionMiddlewareTypes] = list(categorized_middleware["function"])
        self._cached_function_middleware_pipeline: FunctionMiddlewarePipeline | None = None
        self.function_invocation_configuration = normalize_function_invocation_configuration(
            function_invocation_configuration
        )
        if (chat_middleware := (categorized_middleware["chat"] or None)) is not None:
            kwargs["middleware"] = chat_middleware
        super().__init__(**kwargs)

    def _finalize_function_invocation_updates(
        self,
        updates: Sequence[ChatResponseUpdate],
        *,
        response_format: Any | None = None,
    ) -> ChatResponse[Any]:
        """Aggregate all model turns and tool results without reapplying per-turn processing."""
        from ._types import ChatResponse

        return ChatResponse.from_updates(updates, output_format_type=response_format)

    def _update_function_invocation_continuation_state(
        self,
        kwargs: dict[str, Any],
        response: ChatResponse[Any],
        *,
        session: AgentSession | None,
        options: dict[str, Any] | None = None,
    ) -> None:
        """Update continuation state after a function-loop service call."""
        conversation_id = response.conversation_id
        if conversation_id is None:
            return

        _update_conversation_id(kwargs, conversation_id, options)
        if (
            session is not None
            and not response.has_internal_conversation_id()
            and session.service_session_id != conversation_id
        ):
            session.service_session_id = conversation_id

    async def _settle_terminal_service_results(
        self,
        target: _SettlementTarget,
        *,
        response: ChatResponse[Any],
        result_messages: Sequence[Message],
        input_messages: Sequence[Message] | None = None,
        allow_non_oauth_results: bool = False,
        recovery_input_messages: Sequence[Message] = (),
    ) -> ChatResponse[Any] | None:
        """Commit terminal function results to service-owned history before returning.

        OAuth consent and middleware termination stop the ordinary model loop. This extra no-tool
        request commits their completed results to service-owned history. Incomplete local approval
        batches remain pending, while Host-owned, computer, and service-issued approval requests keep
        their own continuation protocols.

        If the request fails, the service still holds the calls. The results, and any resume input in
        ``recovery_input_messages`` that no request has carried, stay in the session so a retry can send
        them. The error propagates, and the continuation stays on the last accepted response.

        Returns:
            The accepted reconciliation response, or ``None`` when no request was sent.
        """
        from ._sessions import is_local_history_conversation_id
        from ._types import ChatResponse, Message

        continuation_id = response.conversation_id or cast("str | None", target.options.get("conversation_id"))
        if continuation_id is None or is_local_history_conversation_id(continuation_id):
            return None
        results = [
            copy.copy(content)
            for message in result_messages
            for content in message.contents
            if content.type == "function_result"
        ]
        if not results:
            return None
        has_oauth_consent = any(
            content.type == "oauth_consent_request" for message in result_messages for content in message.contents
        )
        if not has_oauth_consent and not allow_non_oauth_results:
            return None
        completed_calls = {(content.id, content.call_id) for content in results}
        pending_calls: set[tuple[str | None, str | None]] = set()
        framework_pending_contents: list[Content] = []
        pause_contents: list[Content] = []
        for message in result_messages:
            for content in message.contents:
                if content.type == "function_result":
                    pause_contents.append(content)
                elif content.type == "function_approval_request" or (
                    content.user_input_request and content.type != "oauth_consent_request"
                ):
                    source_call = content.function_call or content
                    if content.type == "function_approval_request" and source_call.hosted:
                        continue
                    identity = (source_call.id, source_call.call_id)
                    if identity not in completed_calls and identity not in pending_calls:
                        pause_contents.append(content)
                        pending_calls.add(identity)
                        if source_call.type == "function_call" or (
                            content.user_input_request
                            and source_call.type not in {"computer_tool_call", "shell_tool_call"}
                        ):
                            framework_pending_contents.append(content)
        if pending_calls:
            if framework_pending_contents:
                _store_pending_mixed_pause_batch(
                    target.invocation_session, [pause_contents], deferred_messages=input_messages or ()
                )
            return None
        if _response_has_pending_host_call(response):
            return None
        settlement_options = {**_settlement_options(target.options), "conversation_id": continuation_id}
        settlement_messages = (
            _copy_messages_for_function_invocation(input_messages)
            if input_messages is not None
            else [Message(role="tool", contents=results)]
        )
        for message in settlement_messages:
            message.contents = [content for content in message.contents if content.type != "oauth_consent_request"]
        try:
            settlement = await target.super_get_response(
                messages=[message for message in settlement_messages if message.contents],
                stream=False,
                options=settlement_options,
                compaction_strategy=target.compaction_strategy,
                tokenizer=target.tokenizer,
                client_kwargs=target.request_kwargs,
            )
        except Exception:
            _record_pending_function_settlement(
                target.invocation_session,
                input_messages=recovery_input_messages,
                transcript_messages=[Message(role="tool", contents=[copy.copy(result) for result in results])],
            )
            raise
        if not isinstance(settlement, ChatResponse) or settlement.conversation_id is None:
            raise RuntimeError("Function-result settlement did not return a service continuation ID.")
        settlement = cast("ChatResponse[Any]", settlement)
        # The service accepted the outputs. Preserve that advance even if its new output is invalid.
        self._update_function_invocation_continuation_state(
            target.request_kwargs, settlement, session=target.invocation_session, options=target.options
        )
        response.conversation_id = settlement.conversation_id
        if settlement.response_id is not None:
            response.response_id = settlement.response_id
        if settlement.continuation_token is not None:
            raise RuntimeError("Function-result settlement returned an unfinished service response.")
        if any(
            content.type in {"function_call", "function_approval_request", "computer_tool_call", "shell_tool_call"}
            or content.user_input_request
            for message in settlement.messages
            for content in message.contents
        ):
            raise RuntimeError("The service requested new tool execution or user input while settling results.")
        return settlement

    async def _settle_service_results(self, target: _SettlementTarget, results: Sequence[Content]) -> None:
        """Send results that no model request carried to a service-managed conversation.

        A run can stop after its tools produced results and before a model request carried them: a tool batch
        aborted, or the next model request failed. The service already holds the calls, so it rejects every later
        request over the conversation until each call has an output. This request sends the results with
        ``tool_choice="none"`` and without ``background``, then moves the continuation to the settlement response:
        for response-ID continuations, that response is the first endpoint whose chain includes the outputs; for
        conversation object ids, the move is a no-op. The answer is discarded, and the caller still gets the
        original error.

        Everything here is best effort. A settlement failure is logged and never masks the error that led here. The
        request costs one extra model call, only when a service-managed conversation is in play, and it can fail the
        way the request it stands in for failed (rate limit, outage, content filter). The thread stays as it was then.
        """
        from ._sessions import is_local_history_conversation_id
        from ._types import ChatResponse, Message
        from .observability import OBSERVABILITY_SETTINGS

        continuation_id = cast("str | None", target.options.get("conversation_id"))
        if not results or continuation_id is None or is_local_history_conversation_id(continuation_id):
            return
        try:
            settlement = await target.super_get_response(
                messages=[Message(role="tool", contents=[copy.copy(result) for result in results])],
                stream=False,
                options=_settlement_options(target.options),
                compaction_strategy=target.compaction_strategy,
                tokenizer=target.tokenizer,
                client_kwargs=target.request_kwargs,
            )
            if isinstance(settlement, ChatResponse):
                self._update_function_invocation_continuation_state(
                    target.request_kwargs,
                    cast("ChatResponse[Any]", settlement),
                    session=target.invocation_session,
                    options=target.options,
                )
        except Exception as exc:
            _record_pending_function_settlement(
                target.invocation_session,
                input_messages=(),
                transcript_messages=[Message(role="tool", contents=[copy.copy(result) for result in results])],
            )
            # Provider errors can carry service text, so the traceback is logged only with sensitive data enabled.
            logger.warning(
                "Failed to settle dangling function calls on the service-managed conversation (%s); "
                "the next request over this conversation may be rejected by the service.",
                type(exc).__name__,
                exc_info=OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED,
            )

    async def _retain_service_results_for_retry(
        self,
        session: AgentSession | None,
        input_messages: Sequence[Message],
        results: Sequence[Content],
    ) -> None:
        """Keep local results when a Host-owned result must be resubmitted with them."""
        from ._types import Message

        if results:
            _record_pending_function_settlement(
                session,
                input_messages=input_messages,
                transcript_messages=[Message(role="tool", contents=[copy.copy(result) for result in results])],
            )

    def _model_failure_handler(
        self,
        target: _SettlementTarget,
        results: Sequence[Content],
        *,
        caller_owned_results: bool,
        recovery_input_messages: Sequence[Message],
        recovery_enabled: bool,
    ) -> Callable[[], Awaitable[None]]:
        if caller_owned_results:
            # Local recovery already recorded these results before the request; a second copy would send each twice.
            return partial(
                self._retain_service_results_for_retry,
                target.invocation_session,
                recovery_input_messages,
                () if recovery_enabled else results,
            )
        return partial(self._settle_service_results, target, results)

    @staticmethod
    def _clear_service_recovery_after_request(
        session: AgentSession | None,
        messages: Sequence[Message],
        *,
        recovery_enabled: bool,
    ) -> None:
        if not recovery_enabled and _pending_function_settlement_results_are_present(session, messages):
            _clear_pending_function_settlement(session)

    def _get_function_middleware_pipeline(
        self,
        runtime_middleware: Sequence[FunctionMiddlewareTypes],
    ) -> FunctionMiddlewarePipeline:
        from ._middleware import FunctionMiddlewarePipeline

        effective_middleware = [*self.function_middleware, *runtime_middleware]
        if self._cached_function_middleware_pipeline is not None and self._cached_function_middleware_pipeline.matches(
            effective_middleware
        ):
            return self._cached_function_middleware_pipeline

        self._cached_function_middleware_pipeline = FunctionMiddlewarePipeline(*effective_middleware)
        return self._cached_function_middleware_pipeline

    async def _get_response_with_function_invocation(
        self,
        *,
        super_get_response: Callable[..., Any],
        messages: Sequence[Message],
        options: dict[str, Any],
        request_kwargs: dict[str, Any],
        compaction_strategy: CompactionStrategy | None,
        tokenizer: TokenizerProtocol | None,
        execute_function_calls: _FunctionCallExecutor,
        invocation_session: AgentSession | None,
        approval_session_is_authoritative: bool,
        budget_state: dict[str, Any],
        max_errors: int,
        middleware_pipeline: FunctionMiddlewarePipeline | None = None,
        recovery_input_messages: Sequence[Message] = (),
        recovery_enabled: bool = False,
    ) -> ChatResponse[Any]:
        """Run the non-streaming function invocation loop."""
        from ._compaction import _reconcile_compaction_summaries  # pyright: ignore[reportPrivateUsage]
        from ._middleware import MiddlewareFailure
        from ._types import ChatResponse, _add_usage_with_provenance  # pyright: ignore[reportPrivateUsage]

        errors_in_a_row = 0
        total_function_calls = int(budget_state.get("total_function_calls", 0) or 0)
        max_function_calls = self.function_invocation_configuration.get("max_function_calls")
        max_duration_seconds = self.function_invocation_configuration.get("max_duration_seconds")
        prepared_messages = _copy_messages_for_function_invocation(messages)
        function_call_messages: list[Message] = []
        response: ChatResponse[Any] | None = None
        aggregated_usage: UsageDetails | None = None
        unmeasured_usage: set[str] = set()
        max_iterations = self.function_invocation_configuration.get("max_iterations", DEFAULT_MAX_ITERATIONS)
        attempt_start = int(budget_state.get("attempt_count", 0) or 0)
        target = _SettlementTarget(
            super_get_response=super_get_response,
            options=options,
            request_kwargs=request_kwargs,
            compaction_strategy=compaction_strategy,
            tokenizer=tokenizer,
            invocation_session=invocation_session,
        )

        # Apply limit decisions early to prevent execution during replay if limits are already breached.
        _apply_batch_limit_decision(
            "continue",
            options,
            budget_state,
            total_function_calls,
            max_function_calls,
            max_duration_seconds,
        )

        # Phase 1: resolve inbound approvals before consuming another model iteration.
        approval_processing = await _resolve_approval_responses(
            prepared_messages=prepared_messages,
            options=options,
            errors_in_a_row=errors_in_a_row,
            max_errors=max_errors,
            budget_state=budget_state,
            execute_function_calls=execute_function_calls,
            invocation_session=invocation_session,
            approval_session_is_authoritative=approval_session_is_authoritative,
            disable_approval_response_binding=self.function_invocation_configuration.get(
                "disable_approval_response_binding", False
            ),
            middleware_pipeline=middleware_pipeline,
            settle_results=partial(self._settle_service_results, target),
            recovery_input_messages=recovery_input_messages,
            recovery_enabled=recovery_enabled,
        )
        if recovery_enabled:
            _record_pending_function_settlement(
                invocation_session,
                input_messages=recovery_input_messages,
                transcript_messages=approval_processing.response_messages,
            )
        # Host results staged by an earlier partial resume are part of the input that no request has carried yet.
        service_recovery_input_messages: Sequence[Message] = (
            approval_processing.service_recovery_input_messages
            if approval_processing.service_recovery_input_messages is not None
            else recovery_input_messages
        )
        function_call_messages.extend(approval_processing.response_messages)
        errors_in_a_row = approval_processing.errors_in_a_row
        total_function_calls = _record_function_calls(
            budget_state,
            total_function_calls,
            approval_processing.function_call_count,
        )
        if approval_processing.action == "return":
            response = ChatResponse(messages=list(function_call_messages))
            settlement = await self._settle_terminal_service_results(
                target,
                response=response,
                result_messages=approval_processing.response_messages,
                input_messages=prepared_messages,
                allow_non_oauth_results=approval_processing.middleware_terminated,
                recovery_input_messages=service_recovery_input_messages,
            )
            if settlement is not None:
                aggregated_usage = _add_usage_with_provenance(
                    aggregated_usage, unmeasured_usage, settlement.usage_details
                )
            response.usage_details = aggregated_usage
            response._unmeasured_usage_counts = set(unmeasured_usage)  # pyright: ignore[reportPrivateUsage]
            _clear_budget_state_from_session(invocation_session, budget_state)
            return _clear_internal_conversation_id(response)

        if options.get("tool_choice") != "none":
            _apply_batch_limit_decision(
                approval_processing.action,
                options,
                budget_state,
                total_function_calls,
                max_function_calls,
                max_duration_seconds,
            )

        # Stored or supplied input can leave a stale request, or another message, between a call and its result.
        # Providers reject that.
        _drop_answered_approval_requests(prepared_messages)
        _keep_results_behind_their_calls(prepared_messages)

        # Phase 2: alternate model turns and local execution until a terminal response or safety limit is reached.
        # If the next request fails, `fresh_results` are settled unless a mixed Host batch still needs its caller.
        fresh_results = approval_processing.fresh_results
        caller_owned_results = approval_processing.caller_owned_results
        for attempt_idx in range(attempt_start, max_iterations):
            budget_state["attempt_count"] = attempt_idx + 1
            on_invalidated = _response_invalidation_cleanup(invocation_session, budget_state)
            on_failure = self._model_failure_handler(
                target,
                fresh_results,
                caller_owned_results=caller_owned_results,
                recovery_input_messages=service_recovery_input_messages,
                recovery_enabled=recovery_enabled,
            )
            response = cast(
                ChatResponse[Any],
                await _await_provider_call(
                    super_get_response,
                    on_invalidated,
                    on_failure=on_failure,
                    messages=prepared_messages,
                    stream=False,
                    options=options,
                    compaction_strategy=compaction_strategy,
                    tokenizer=tokenizer,
                    client_kwargs=request_kwargs,
                ),
            )
            self._clear_service_recovery_after_request(
                invocation_session,
                prepared_messages,
                recovery_enabled=recovery_enabled,
            )
            caller_owned_results = False
            # Compaction inserts summaries only into prepared_messages while its exclusion
            # flags land on Message objects shared with the transcript. Reconcile summaries
            # supported entirely by transcript-owned messages before returning or persisting
            # the response (issue #8099). This is unconditional because compaction may come
            # from the inner client's default strategy, which this layer does not see here.
            _reconcile_compaction_summaries(
                function_call_messages,
                prepared_messages,
                {id(message) for message in function_call_messages},
            )
            if options.get("tool_choice") == "none" and budget_state.get("truncated"):
                _ensure_function_invocation_limit_fallback_response(response)
            aggregated_usage = _add_usage_with_provenance(aggregated_usage, unmeasured_usage, response.usage_details)
            self._update_function_invocation_continuation_state(
                request_kwargs,
                response,
                session=invocation_session,
                options=options,
            )

            terminal_prefix_length = len(function_call_messages)
            try:
                function_processing = await _process_model_function_calls(
                    response=response,
                    options=options,
                    function_call_messages=function_call_messages,
                    errors_in_a_row=errors_in_a_row,
                    max_errors=max_errors,
                    execute_function_calls=execute_function_calls,
                    invocation_session=invocation_session,
                    approval_session_is_authoritative=approval_session_is_authoritative,
                )
            except (MiddlewareFailure, _UnknownFunctionCallError) as exc:
                # Before propagating a fail-closed abort, settle the batch's calls on a
                # service-managed conversation and advance the persisted continuation.
                await _abort_function_batch(
                    exc,
                    _extract_function_calls(response),
                    session=invocation_session,
                    recovery_input_messages=recovery_input_messages,
                    recovery_enabled=recovery_enabled,
                    settle=partial(self._settle_service_results, target),
                    replay=False,
                    assistant_messages=response.messages,
                )
                raise
            if recovery_enabled:
                _record_pending_function_settlement(
                    invocation_session,
                    input_messages=recovery_input_messages,
                    transcript_messages=response.messages,
                )
            total_function_calls = _record_function_calls(
                budget_state,
                total_function_calls,
                function_processing.function_call_count,
            )
            if function_processing.action == "return":
                settlement = await self._settle_terminal_service_results(
                    target,
                    response=response,
                    result_messages=response.messages,
                    allow_non_oauth_results=function_processing.middleware_terminated,
                )
                if settlement is not None:
                    aggregated_usage = _add_usage_with_provenance(
                        aggregated_usage, unmeasured_usage, settlement.usage_details
                    )
                response.usage_details = aggregated_usage
                response._unmeasured_usage_counts = set(unmeasured_usage)  # pyright: ignore[reportPrivateUsage]
                _prepend_function_call_messages(response, function_call_messages[:terminal_prefix_length])
                _clear_budget_state_from_session(invocation_session, budget_state)
                return _clear_internal_conversation_id(response)
            _apply_batch_limit_decision(
                function_processing.action,
                options,
                budget_state,
                total_function_calls,
                max_function_calls,
                max_duration_seconds,
            )
            errors_in_a_row = function_processing.errors_in_a_row
            fresh_results = function_processing.fresh_results
            _reset_required_tool_choice(options)
            _prepare_messages_for_next_iteration(prepared_messages, response)

        # Phase 3: the iteration budget is exhausted, so request one final response with tools disabled.
        if response is not None:
            logger.info(
                "Maximum iterations reached (%d). Requesting final response without tools.",
                max_iterations,
            )
        options["tool_choice"] = "none"
        on_invalidated = _response_invalidation_cleanup(invocation_session, budget_state)
        on_failure = self._model_failure_handler(
            target,
            fresh_results,
            caller_owned_results=caller_owned_results,
            recovery_input_messages=service_recovery_input_messages,
            recovery_enabled=recovery_enabled,
        )
        response = cast(
            ChatResponse[Any],
            await _await_provider_call(
                super_get_response,
                on_invalidated,
                on_failure=on_failure,
                messages=prepared_messages,
                stream=False,
                options=options,
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                client_kwargs=request_kwargs,
            ),
        )
        self._clear_service_recovery_after_request(
            invocation_session,
            prepared_messages,
            recovery_enabled=recovery_enabled,
        )
        # See the Phase 2 reconciliation: the final no-tools call can compact further
        # groups, so those summaries must also reach the returned transcript.
        _reconcile_compaction_summaries(
            function_call_messages,
            prepared_messages,
            {id(message) for message in function_call_messages},
        )
        _ensure_function_invocation_limit_fallback_response(response)
        aggregated_usage = _add_usage_with_provenance(aggregated_usage, unmeasured_usage, response.usage_details)
        self._update_function_invocation_continuation_state(
            request_kwargs,
            response,
            session=invocation_session,
            options=options,
        )
        response.usage_details = aggregated_usage
        response._unmeasured_usage_counts = set(unmeasured_usage)  # pyright: ignore[reportPrivateUsage]
        _prepend_function_call_messages(response, function_call_messages)
        _clear_budget_state_from_session(invocation_session, budget_state)
        return _clear_internal_conversation_id(response)

    async def _stream_response_with_function_invocation(
        self,
        *,
        super_get_response: Callable[..., Any],
        messages: Sequence[Message],
        options: dict[str, Any],
        request_kwargs: dict[str, Any],
        compaction_strategy: CompactionStrategy | None,
        tokenizer: TokenizerProtocol | None,
        execute_function_calls: _FunctionCallExecutor,
        invocation_session: AgentSession | None,
        approval_session_is_authoritative: bool,
        budget_state: dict[str, Any],
        max_errors: int,
        middleware_pipeline: FunctionMiddlewarePipeline | None = None,
        invalidation_error: list[ResponseInvalidatedException],
        recovery_input_messages: Sequence[Message] = (),
        recovery_enabled: bool = False,
        owner: Sequence[ResponseStream[Any, Any]] = (),
    ) -> AsyncIterable[ChatResponseUpdate]:
        """Run the streaming function invocation loop.

        ``owner`` holds the ``ResponseStream`` that wraps this generator. When it is closed with an
        error, the active provider stream is closed with the same error instead of as a success.
        """
        from ._middleware import MiddlewareFailure
        from ._types import (
            ChatResponse,
            ChatResponseUpdate,
            Content,
            _add_usage_with_provenance,  # pyright: ignore[reportPrivateUsage]
            _with_unreported_counts,  # pyright: ignore[reportPrivateUsage]
        )

        errors_in_a_row = 0
        total_function_calls = int(budget_state.get("total_function_calls", 0) or 0)
        max_function_calls = self.function_invocation_configuration.get("max_function_calls")
        max_duration_seconds = self.function_invocation_configuration.get("max_duration_seconds")
        prepared_messages = _copy_messages_for_function_invocation(messages)
        response: ChatResponse[Any] | None = None
        completed_usage: UsageDetails | None = None
        turn_usage: UsageDetails | None = None
        last_projected_usage: UsageDetails | None = None
        # Counts no round has reported. Snapshots keep them as None so they are not metered as zero.
        completed_unmeasured: set[str] = set()
        turn_unmeasured: set[str] = set()
        max_iterations = self.function_invocation_configuration.get("max_iterations", DEFAULT_MAX_ITERATIONS)
        attempt_start = int(budget_state.get("attempt_count", 0) or 0)

        def project_cumulative_usage(update: ChatResponseUpdate) -> ChatResponseUpdate:
            """Project one provider turn's usage as a cumulative outer-stream snapshot."""
            nonlocal turn_usage, last_projected_usage
            projected_contents: list[Content] | None = None
            for index, content in enumerate(update.contents):
                if content.type != "usage":
                    continue
                if content.merge_mode == "replace":
                    turn_usage = copy.deepcopy(content.usage_details)
                    turn_unmeasured.clear()
                else:
                    turn_usage = _add_usage_with_provenance(turn_usage, turn_unmeasured, content.usage_details)
                if completed_usage is None:
                    continue
                if projected_contents is None:
                    projected_contents = list(update.contents)
                cumulative_unmeasured = set(completed_unmeasured)
                cumulative_usage = _with_unreported_counts(
                    _add_usage_with_provenance(
                        completed_usage,
                        cumulative_unmeasured,
                        (turn_usage and _with_unreported_counts(turn_usage, turn_unmeasured)),
                    ),
                    cumulative_unmeasured,
                )
                # Copy only the objects mutated below. Other fields stay read-only, and raw provider objects may not
                # support deepcopy.
                projected_content = copy.copy(content)
                projected_content.usage_details = copy.deepcopy(cumulative_usage)
                projected_content.merge_mode = "replace"
                projected_contents[index] = projected_content
                last_projected_usage = cumulative_usage
            if projected_contents is None:
                return update
            projected_update = copy.copy(update)
            projected_update.contents = projected_contents
            return projected_update

        def reported_usage(turn_response: ChatResponse[Any]) -> UsageDetails | None:
            """Return one finalized turn's usage with never-reported counts kept as None."""
            usage = turn_response.usage_details
            unmeasured = turn_response._unmeasured_usage_counts  # pyright: ignore[reportPrivateUsage]
            return usage and _with_unreported_counts(usage, unmeasured)

        def finish_usage_turn(final_usage: UsageDetails | None) -> ChatResponseUpdate | None:
            """Complete one provider turn and emit a correction if its final usage was not streamed."""
            nonlocal completed_usage, turn_usage, last_projected_usage
            turn_total = (
                final_usage
                if final_usage is not None
                else (turn_usage and _with_unreported_counts(turn_usage, turn_unmeasured))
            )
            turn_unmeasured.clear()
            if turn_total is None:
                turn_usage = None
                last_projected_usage = None
                return None
            had_completed_usage = completed_usage is not None
            completed_usage = _add_usage_with_provenance(completed_usage, completed_unmeasured, turn_total)
            completed_snapshot = _with_unreported_counts(completed_usage, completed_unmeasured)
            correction = None
            if had_completed_usage and completed_snapshot != last_projected_usage:
                correction = ChatResponseUpdate(
                    contents=[
                        Content.from_usage(
                            copy.deepcopy(completed_snapshot),
                            merge_mode="replace",
                        )
                    ]
                )
            turn_usage = None
            last_projected_usage = None
            return correction

        target = _SettlementTarget(
            super_get_response=super_get_response,
            options=options,
            request_kwargs=request_kwargs,
            compaction_strategy=compaction_strategy,
            tokenizer=tokenizer,
            invocation_session=invocation_session,
        )

        async def settle_service_results(
            response: ChatResponse[Any],
            result_messages: Sequence[Message],
            *,
            input_messages: Sequence[Message] | None = None,
            allow_non_oauth_results: bool = False,
            recovery_input_messages: Sequence[Message] = (),
        ) -> ChatResponseUpdate | None:
            nonlocal completed_usage
            settlement = await self._settle_terminal_service_results(
                target,
                response=response,
                result_messages=result_messages,
                input_messages=input_messages,
                allow_non_oauth_results=allow_non_oauth_results,
                recovery_input_messages=recovery_input_messages,
            )
            if settlement is None:
                return None
            if settlement.usage_details is not None:
                completed_usage = _add_usage_with_provenance(
                    completed_usage, completed_unmeasured, settlement.usage_details
                )
            return ChatResponseUpdate(
                response_id=settlement.response_id,
                conversation_id=settlement.conversation_id,
                contents=(
                    [
                        Content.from_usage(
                            copy.deepcopy(_with_unreported_counts(completed_usage, completed_unmeasured)),
                            merge_mode="replace",
                        )
                    ]
                    if completed_usage is not None
                    else []
                ),
            )

        # Apply limit decisions early to prevent execution during replay if limits are already breached.
        _apply_batch_limit_decision(
            "continue",
            options,
            budget_state,
            total_function_calls,
            max_function_calls,
            max_duration_seconds,
        )

        # Phase 1: resolve and emit inbound approval outcomes before opening another provider stream.
        approval_processing = await _resolve_approval_responses(
            prepared_messages=prepared_messages,
            options=options,
            errors_in_a_row=errors_in_a_row,
            max_errors=max_errors,
            budget_state=budget_state,
            execute_function_calls=execute_function_calls,
            invocation_session=invocation_session,
            approval_session_is_authoritative=approval_session_is_authoritative,
            disable_approval_response_binding=self.function_invocation_configuration.get(
                "disable_approval_response_binding", False
            ),
            middleware_pipeline=middleware_pipeline,
            settle_results=partial(self._settle_service_results, target),
            recovery_input_messages=recovery_input_messages,
            recovery_enabled=recovery_enabled,
        )
        if recovery_enabled:
            _record_pending_function_settlement(
                invocation_session,
                input_messages=recovery_input_messages,
                transcript_messages=approval_processing.response_messages,
            )
        # Host results staged by an earlier partial resume are part of the input that no request has carried yet.
        service_recovery_input_messages: Sequence[Message] = (
            approval_processing.service_recovery_input_messages
            if approval_processing.service_recovery_input_messages is not None
            else recovery_input_messages
        )
        errors_in_a_row = approval_processing.errors_in_a_row
        total_function_calls = _record_function_calls(
            budget_state,
            total_function_calls,
            approval_processing.function_call_count,
        )
        if approval_processing.action == "return":
            settlement_update = await settle_service_results(
                ChatResponse(messages=list(approval_processing.response_messages)),
                approval_processing.response_messages,
                input_messages=prepared_messages,
                allow_non_oauth_results=approval_processing.middleware_terminated,
                recovery_input_messages=service_recovery_input_messages,
            )
            if settlement_update is not None:
                yield settlement_update
        for update in approval_processing.streaming_updates:
            yield update
        if approval_processing.action == "return":
            _clear_budget_state_from_session(invocation_session, budget_state)
            return

        if options.get("tool_choice") != "none":
            _apply_batch_limit_decision(
                approval_processing.action,
                options,
                budget_state,
                total_function_calls,
                max_function_calls,
                max_duration_seconds,
            )

        # Stored or supplied input can leave a stale request, or another message, between a call and its result.
        # Providers reject that.
        _drop_answered_approval_requests(prepared_messages)
        _keep_results_behind_their_calls(prepared_messages)

        # Phase 2: stream each model turn, finalize it, execute its calls, then advance the transcript.
        # If the next request fails, `fresh_results` are settled unless a mixed Host batch still needs its caller.
        fresh_results = approval_processing.fresh_results
        caller_owned_results = approval_processing.caller_owned_results
        for attempt_idx in range(attempt_start, max_iterations):
            budget_state["attempt_count"] = attempt_idx + 1
            on_invalidated = _response_invalidation_cleanup(invocation_session, budget_state, invalidation_error)
            on_failure = self._model_failure_handler(
                target,
                fresh_results,
                caller_owned_results=caller_owned_results,
                recovery_input_messages=service_recovery_input_messages,
                recovery_enabled=recovery_enabled,
            )
            inner_stream = cast(
                "ResponseStream[ChatResponseUpdate, ChatResponse[Any]]",
                await _await_provider_call(
                    super_get_response,
                    on_invalidated,
                    on_failure=on_failure,
                    messages=prepared_messages,
                    stream=True,
                    options=options,
                    compaction_strategy=compaction_strategy,
                    tokenizer=tokenizer,
                    client_kwargs=request_kwargs,
                ),
            )
            drop_unexecutable_calls = options.get("tool_choice") == "none" and budget_state.get("truncated")
            streamed_identities_by_call_id: dict[str, tuple[str, str]] = {}
            streamed_names_by_call_id: dict[str, str] = {}
            last_streamed_identity: tuple[str, str] | None = None
            warned_empty_call_ids: set[str] = set()
            async with _ProviderStreamScope(inner_stream, owner):
                async for update in _iterate_provider_stream(inner_stream, on_invalidated, on_failure):
                    for content in update.contents:
                        if content.type != "function_call":
                            continue
                        if not _is_actionable_function_call(content):
                            continue
                        had_occurrence_id = content.id is not None
                        provider_call_id = content.call_id
                        identity = streamed_identities_by_call_id.get(provider_call_id) if provider_call_id else None
                        if (
                            identity is not None
                            and provider_call_id is not None
                            and content.id is None
                            and content.name
                            and (
                                streamed_names_by_call_id.get(provider_call_id) != content.name
                                or isinstance(content.arguments, Mapping)
                            )
                        ):
                            identity = None
                        if identity is None and not provider_call_id and not content.name:
                            identity = last_streamed_identity

                        if identity is None:
                            occurrence_id = content.id or _generate_function_call_occurrence_id()
                            effective_call_id = provider_call_id or ("" if had_occurrence_id else occurrence_id)
                        else:
                            occurrence_id, effective_call_id = identity
                        if content.id is not None:
                            occurrence_id = content.id
                        if provider_call_id:
                            effective_call_id = provider_call_id

                        content.id = occurrence_id
                        if not content.call_id and not had_occurrence_id:
                            content.call_id = effective_call_id
                            if identity is None and occurrence_id not in warned_empty_call_ids:
                                warnings.warn(
                                    "An actionable function_call had an empty call_id. Agent Framework used its "
                                    "generated Content.id for local correlation. Providers should supply and preserve "
                                    "their service call_id; this fallback will be removed in a future release.",
                                    FutureWarning,
                                    stacklevel=3,
                                )
                                warned_empty_call_ids.add(occurrence_id)
                        identity = (occurrence_id, effective_call_id)
                        if effective_call_id:
                            streamed_identities_by_call_id[effective_call_id] = identity
                            if content.name:
                                streamed_names_by_call_id[effective_call_id] = content.name
                        last_streamed_identity = identity
                    if drop_unexecutable_calls:
                        update = _drop_unexecutable_tool_contents_from_update(update)
                        if update is None:
                            continue
                    yield project_cumulative_usage(update)

                response = await _await_provider_call(inner_stream.get_final_response, on_invalidated)
            self._clear_service_recovery_after_request(
                invocation_session,
                prepared_messages,
                recovery_enabled=recovery_enabled,
            )
            caller_owned_results = False
            if usage_correction := finish_usage_turn(reported_usage(response)):
                yield usage_correction
            fallback_added = False
            if options.get("tool_choice") == "none" and budget_state.get("truncated"):
                fallback_added = _ensure_function_invocation_limit_fallback_response(response)
            self._update_function_invocation_continuation_state(
                request_kwargs,
                response,
                session=invocation_session,
                options=options,
            )

            if not any(
                item.type == "function_approval_request" or _is_actionable_function_call(item)
                for message in response.messages
                for item in message.contents
            ):
                if fallback_added:
                    yield _function_invocation_limit_fallback_update()
                _clear_budget_state_from_session(invocation_session, budget_state)
                return

            try:
                function_processing = await _process_model_function_calls(
                    response=response,
                    options=options,
                    function_call_messages=None,
                    errors_in_a_row=errors_in_a_row,
                    max_errors=max_errors,
                    execute_function_calls=execute_function_calls,
                    invocation_session=invocation_session,
                    approval_session_is_authoritative=approval_session_is_authoritative,
                )
            except (MiddlewareFailure, _UnknownFunctionCallError) as exc:
                # See the non-streaming loop: settle and advance before propagating.
                await _abort_function_batch(
                    exc,
                    _extract_function_calls(response),
                    session=invocation_session,
                    recovery_input_messages=recovery_input_messages,
                    recovery_enabled=recovery_enabled,
                    settle=partial(self._settle_service_results, target),
                    replay=False,
                    assistant_messages=response.messages,
                )
                raise
            if recovery_enabled:
                _record_pending_function_settlement(
                    invocation_session,
                    input_messages=recovery_input_messages,
                    transcript_messages=response.messages,
                )
            errors_in_a_row = function_processing.errors_in_a_row
            total_function_calls = _record_function_calls(
                budget_state,
                total_function_calls,
                function_processing.function_call_count,
            )
            if function_processing.action == "return":
                settlement_update = await settle_service_results(
                    response,
                    response.messages,
                    allow_non_oauth_results=function_processing.middleware_terminated,
                )
                if settlement_update is not None:
                    yield settlement_update
            for update in function_processing.streaming_updates:
                yield update
            if function_processing.action != "continue" and function_processing.action != "stop":
                # "return" action: model produced a terminal response.
                _clear_budget_state_from_session(invocation_session, budget_state)
                return
            _apply_batch_limit_decision(
                function_processing.action,
                options,
                budget_state,
                total_function_calls,
                max_function_calls,
                max_duration_seconds,
            )
            fresh_results = function_processing.fresh_results
            _reset_required_tool_choice(options)
            _prepare_messages_for_next_iteration(prepared_messages, response)

        # Phase 3: the iteration budget is exhausted, so stream one final response with tools disabled.
        if response is not None:
            logger.info(
                "Maximum iterations reached (%d). Requesting final response without tools.",
                max_iterations,
            )
        options["tool_choice"] = "none"
        on_invalidated = _response_invalidation_cleanup(invocation_session, budget_state, invalidation_error)
        on_failure = self._model_failure_handler(
            target,
            fresh_results,
            caller_owned_results=caller_owned_results,
            recovery_input_messages=service_recovery_input_messages,
            recovery_enabled=recovery_enabled,
        )
        final_inner_stream = cast(
            "ResponseStream[ChatResponseUpdate, ChatResponse[Any]]",
            await _await_provider_call(
                super_get_response,
                on_invalidated,
                on_failure=on_failure,
                messages=prepared_messages,
                stream=True,
                options=options,
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                client_kwargs=request_kwargs,
            ),
        )
        turn_usage = None
        turn_unmeasured.clear()
        last_projected_usage = None
        async with _ProviderStreamScope(final_inner_stream, owner):
            async for update in _iterate_provider_stream(final_inner_stream, on_invalidated, on_failure):
                update = _drop_unexecutable_tool_contents_from_update(update)
                if update is None:
                    continue
                yield project_cumulative_usage(update)
            final_response = await _await_provider_call(final_inner_stream.get_final_response, on_invalidated)
        self._clear_service_recovery_after_request(
            invocation_session,
            prepared_messages,
            recovery_enabled=recovery_enabled,
        )
        if usage_correction := finish_usage_turn(reported_usage(final_response)):
            yield usage_correction
        fallback_added = _ensure_function_invocation_limit_fallback_response(final_response)
        self._update_function_invocation_continuation_state(
            request_kwargs,
            final_response,
            session=invocation_session,
            options=options,
        )
        if fallback_added:
            yield _function_invocation_limit_fallback_update()
        _clear_budget_state_from_session(invocation_session, budget_state)

    @overload
    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: Literal[False] = ...,
        options: ChatOptions[ResponseModelBoundT],
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[ChatResponse[ResponseModelBoundT]]: ...

    @overload
    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: Literal[False] = ...,
        options: OptionsCoT | ChatOptions[None] | None = None,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[ChatResponse[Any]]: ...

    @overload
    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: Literal[True],
        options: OptionsCoT | ChatOptions[Any] | None = None,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> ResponseStream[ChatResponseUpdate, ChatResponse[Any]]: ...

    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: bool = False,
        options: OptionsCoT | ChatOptions[Any] | None = None,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[ChatResponse[Any]] | ResponseStream[ChatResponseUpdate, ChatResponse[Any]]:
        from ._middleware import _as_middleware_list, categorize_middleware  # pyright: ignore[reportPrivateUsage]
        from ._types import ResponseStream

        super_get_response = cast(
            Callable[..., Any],
            super().get_response,  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        )

        # Build the run-local middleware pipeline and recover shared budget/session state for approval re-entry.
        request_kwargs = dict(client_kwargs) if client_kwargs is not None else {}
        if middleware is not None:
            request_kwargs["middleware"] = [
                *_as_middleware_list(
                    cast("MiddlewareTypes | Sequence[MiddlewareTypes] | None", request_kwargs.get("middleware"))
                ),
                *middleware,
            ]
        # Same contract as the constructor: this seam installs chat and function
        # middleware only; a bundle carrying an agent member fails loudly instead of
        # silently losing that member.
        categorized_runtime_middleware = categorize_middleware(
            request_kwargs.pop("middleware", []), supported_categories=("chat", "function")
        )

        runtime_function_middleware = categorized_runtime_middleware["function"]
        function_middleware_pipeline = self._get_function_middleware_pipeline(runtime_function_middleware)
        requires_session_state = any(
            getattr(item, "_requires_session_state", False) is True
            for item in (*self.function_middleware, *runtime_function_middleware)
        )
        if categorized_runtime_middleware["chat"]:
            request_kwargs["middleware"] = categorized_runtime_middleware["chat"]
        raw_budget_state = request_kwargs.pop(_FUNCTION_INVOCATION_BUDGET_STATE_KEY, None)
        budget_state: dict[str, Any] = (
            cast(dict[str, Any], raw_budget_state) if isinstance(raw_budget_state, dict) else {}
        )

        additional_function_arguments = (
            dict(function_invocation_kwargs) if function_invocation_kwargs is not None else {}
        )
        if options and (additional_opts := options.get("additional_function_arguments")):
            additional_function_arguments.update(cast(Mapping[str, Any], additional_opts))
        raw_run_input_messages = additional_function_arguments.pop(_FUNCTION_RUN_INPUT_MESSAGES_CONTEXT_KEY, ())
        recovery_input_messages = (
            cast("Sequence[Message]", raw_run_input_messages) if isinstance(raw_run_input_messages, Sequence) else ()
        )
        recovery_enabled = additional_function_arguments.pop(_FUNCTION_RECOVERY_ENABLED_CONTEXT_KEY, False) is True
        from ._sessions import AgentSession as _AgentSession

        raw_session = request_kwargs.get("session")
        invocation_session = raw_session if isinstance(raw_session, _AgentSession) else None
        approval_session_is_authoritative = (
            request_kwargs.pop(_APPROVAL_SESSION_IS_AUTHORITATIVE_KEY, True) is not False
        )
        if invocation_session is None and requires_session_state:
            invocation_session = _AgentSession()
            approval_session_is_authoritative = False
        if approval_session_is_authoritative:
            _restore_session_budget_state(invocation_session, budget_state)

        # Record the process-local start time once for this logical run segment.
        # Durable Host pauses persist elapsed state separately because perf_counter
        # origins are not portable across processes.
        budget_state.setdefault("start_time", perf_counter())
        raw_host_payload_budget = budget_state.get(_FUNCTION_RESULT_PAYLOAD_BUDGET_STATE_KEY)
        host_payload_budget_state = (
            cast(dict[str, Any], raw_host_payload_budget) if isinstance(raw_host_payload_budget, dict) else {}
        )
        budget_state[_FUNCTION_RESULT_PAYLOAD_BUDGET_STATE_KEY] = host_payload_budget_state
        host_payload_budget = _FunctionResultPayloadBudget(host_payload_budget_state)
        max_errors = self.function_invocation_configuration.get(
            "max_consecutive_errors_per_request", DEFAULT_MAX_CONSECUTIVE_ERRORS_PER_REQUEST
        )

        # Bind one executor with the run's custom arguments, middleware, configuration, and session.
        execute_function_calls = partial(
            _execute_function_calls,
            custom_args=additional_function_arguments,
            config=self.function_invocation_configuration,
            invocation_session=invocation_session,
            approval_session_is_authoritative=approval_session_is_authoritative,
            middleware_pipeline=function_middleware_pipeline,
            host_payload_budget=host_payload_budget,
        )

        # Give the loop private mutable options and one shared run-local tool list for progressive tool changes.
        # Make options mutable so we can update conversation_id during function invocation loop
        mutable_options: dict[str, Any] = dict(options) if options else {}
        # Remove additional_function_arguments from options passed to underlying chat client
        # It's for tool invocation only and not recognized by chat service APIs
        mutable_options.pop("additional_function_arguments", None)
        if not self.function_invocation_configuration.get("enabled", True):
            return super_get_response(
                messages=messages,
                stream=stream,
                options=mutable_options,
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                function_invocation_kwargs=function_invocation_kwargs,
                client_kwargs=request_kwargs,
            )
        # Establish a single, run-local mutable tools list so that tools can add or remove
        # tools during the run (progressive tool exposure). A fresh list is created via
        # normalize_tools so the caller's original tools container is never mutated, while
        # the same list object is shared with the model (options["tools"]) and the tool map
        # rebuilt on every loop iteration.
        if mutable_options.get("tools"):
            mutable_options["tools"] = normalize_tools(mutable_options["tools"])

        # Dispatch to the shape-specific loop; both loops follow the same approval -> model -> execution phases.
        if not stream:
            return self._get_response_with_function_invocation(
                super_get_response=super_get_response,
                messages=messages,
                options=mutable_options,
                request_kwargs=request_kwargs,
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                execute_function_calls=execute_function_calls,
                invocation_session=invocation_session,
                approval_session_is_authoritative=approval_session_is_authoritative,
                budget_state=budget_state,
                max_errors=max_errors,
                middleware_pipeline=function_middleware_pipeline,
                recovery_input_messages=recovery_input_messages,
                recovery_enabled=recovery_enabled,
            )

        response_format = mutable_options.get("response_format")
        invalidation_error: list[ResponseInvalidatedException] = []

        def finalize_stream(updates: Sequence[ChatResponseUpdate]) -> ChatResponse[Any]:
            if invalidation_error:
                raise invalidation_error[0]
            return self._finalize_function_invocation_updates(updates, response_format=response_format)

        owner: list[ResponseStream[Any, Any]] = []
        function_stream = ResponseStream(
            self._stream_response_with_function_invocation(
                super_get_response=super_get_response,
                messages=messages,
                options=mutable_options,
                request_kwargs=request_kwargs,
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                execute_function_calls=execute_function_calls,
                invocation_session=invocation_session,
                approval_session_is_authoritative=approval_session_is_authoritative,
                budget_state=budget_state,
                max_errors=max_errors,
                middleware_pipeline=function_middleware_pipeline,
                invalidation_error=invalidation_error,
                recovery_input_messages=recovery_input_messages,
                recovery_enabled=recovery_enabled,
                owner=owner,
            ),
            finalizer=finalize_stream,
        )
        owner.append(function_stream)
        return function_stream


# Alias for the @tool decorator, used by security tools and samples
ai_function = tool
