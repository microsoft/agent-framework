# Copyright (c) Microsoft. All rights reserved.

"""Host native workflows through Responses, with durable output preceding publication."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, aclosing
from contextvars import ContextVar
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from typing import Any, Literal, cast, get_args, get_origin

from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    ChatResponse,
    ChatResponseUpdate,
    CheckpointStorage,
    Content,
    FinishReason,
    Message,
    WorkflowCheckpoint,
    WorkflowEvent,
)
from agent_framework.exceptions import ContentError
from agent_framework_foundry_hosting._consent import normalize_allowed_oauth_consent_origins
from agent_framework_foundry_hosting._shared import (
    ContextScopedStoreProvider,
    FoundryRequestScope,
    InvalidHostedRequest,
    _FactoryFailure,  # pyright: ignore[reportPrivateUsage]
    _input_uri_error,  # pyright: ignore[reportPrivateUsage]
    _InputParserFailure,  # pyright: ignore[reportPrivateUsage]
    _InvalidContinuationError,  # pyright: ignore[reportPrivateUsage]
    _InvalidTurnError,  # pyright: ignore[reportPrivateUsage]
    _ParserContractError,  # pyright: ignore[reportPrivateUsage]
    _RunningTurns,  # pyright: ignore[reportPrivateUsage]
    _ShutdownChain,  # pyright: ignore[reportPrivateUsage]
    _validate_uri_scheme_filter,  # pyright: ignore[reportPrivateUsage]
    _validate_workflow_reply_uri_schemes,  # pyright: ignore[reportPrivateUsage]
    mark_foundry_hosting_used,
)
from agent_framework_foundry_hosting._workflows_shared import (
    _NO_PREVIOUS_CHECKPOINT,  # pyright: ignore[reportPrivateUsage]
    DEFAULT_MAX_STORED_OUTPUT_BYTES,
    OUTPUT_OMITTED_KEY,
    CheckpointStoreProvider,
    HostedWorkflowRun,
    WorkflowBlockedError,
    WorkflowConflictError,
    WorkflowResolver,
    WorkflowSource,
    WorkflowTurn,
    _WorkflowContinuationError,  # pyright: ignore[reportPrivateUsage]
    _WorkflowScopeError,  # pyright: ignore[reportPrivateUsage]
    encode_wire_date,
    parse_workflow_turn,
    prepare_workflow_kwargs,
    validate_max_stored_output_bytes,
    validate_reclaim_superseded_state,
    validate_turn_checkpoint_types,
    validate_workflow_source,
    workflow_agents,
)
from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled
from azure.ai.agentserver.core import get_request_context
from azure.ai.agentserver.responses import ResponseContext, ResponseProviderProtocol
from azure.ai.agentserver.responses._id_generator import IdGenerator
from azure.ai.agentserver.responses.aio import ResponseEventStream
from azure.ai.agentserver.responses.hosting import ResponsesAgentServerHost
from azure.ai.agentserver.responses.models import CreateResponse, MessageContent, ResponseObject, ResponseStreamEvent
from azure.ai.agentserver.responses.streaming._checkpoint import ResponseCheckpointEvent
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from starlette.types import Send

from ._request import ResponsesRequest, build_response_server_options
from ._responses_shared import (
    _CONVERSATION_LOCKED_CODE,  # pyright: ignore[reportPrivateUsage]
    _HOSTED_PROVIDER_USAGE_KEY,  # pyright: ignore[reportPrivateUsage]
    _PENDING_CONTAINER_FILE_CITATIONS_KEY,  # pyright: ignore[reportPrivateUsage]
    _PENDING_URL_CITATIONS_KEY,  # pyright: ignore[reportPrivateUsage]
    _agent_response_updates,  # pyright: ignore[reportPrivateUsage]
    _busy_conversation_rejection,  # pyright: ignore[reportPrivateUsage]
    _conversation_locked_events,  # pyright: ignore[reportPrivateUsage]
    _conversation_turn_key,  # pyright: ignore[reportPrivateUsage]
    _convert_message_content,  # pyright: ignore[reportPrivateUsage]
    _hosted_internal_metadata,  # pyright: ignore[reportPrivateUsage]
    _is_refusal_text_content,  # pyright: ignore[reportPrivateUsage]
    _item_to_message,  # pyright: ignore[reportPrivateUsage]
    _native_approval_id,  # pyright: ignore[reportPrivateUsage]
    _OutputItemTracker,  # pyright: ignore[reportPrivateUsage]
    _PublicResponseFailure,  # pyright: ignore[reportPrivateUsage]
    _request_without_reserved_metadata,  # pyright: ignore[reportPrivateUsage]
    _response_total_usage,  # pyright: ignore[reportPrivateUsage]
    _SignalledIterator,  # pyright: ignore[reportPrivateUsage]
)

logger = logging.getLogger(__name__)
# Private response state: native approval request ID -> approval ID issued to the caller.
_MCP_APPROVAL_WIRE_IDS_KEY = "_foundry_mcp_approval_wire_ids"


@dataclass
class _NativeStreamLifetime:
    events: _SignalledIterator[ResponseStreamEvent | ResponseCheckpointEvent] | None = None


_NATIVE_STREAM_LIFETIME: ContextVar[_NativeStreamLifetime | None] = ContextVar(
    "foundry_native_responses_stream_lifetime", default=None
)


class _NativeWorkflowStreamingResponse(StreamingResponse):
    """Close native work and the SDK's public body iterator in its owning streaming task."""

    def __init__(self, response: StreamingResponse, *, keep_alive: bool) -> None:
        super().__init__(
            response.body_iterator,
            status_code=response.status_code,
            media_type=response.media_type,
            background=response.background,
        )
        self.raw_headers = list(response.raw_headers)
        self._lifetime = _NativeStreamLifetime()
        self._keep_alive = keep_alive

    async def stream_response(self, send: Send) -> None:
        token = _NATIVE_STREAM_LIFETIME.set(self._lifetime)
        try:
            await super().stream_response(send)
        finally:
            with CancelScope(shield=True):
                if self._keep_alive:
                    close = getattr(self.body_iterator, "aclose", None)
                    if callable(close):
                        result = close()
                        if inspect.isawaitable(result):
                            await result
                try:
                    if self._lifetime.events is not None:
                        await self._lifetime.events.aclose()
                finally:
                    async for _ in self.body_iterator:
                        pass
            _NATIVE_STREAM_LIFETIME.reset(token)


def _wire_value(value: Any) -> Any:
    """Encode explicit data types without arbitrary to_dict, repr, or private provider tokens."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (AgentResponse, ChatResponse)):
        return {
            "messages": [_wire_value(message) for message in value.messages],
            "usage_details": _wire_value(value.usage_details),
            "finish_reason": value.finish_reason,
        }
    if isinstance(value, (AgentResponseUpdate, ChatResponseUpdate)):
        return {"contents": [_wire_value(content) for content in value.contents], "finish_reason": value.finish_reason}
    if isinstance(value, (Content, Message)):
        return _wire_value(value.to_dict())
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _wire_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, Any], value)
        if any(not isinstance(key, str) for key in mapping):
            raise TypeError("Workflow JSON output keys must be strings.")
        return {key: _wire_value(item) for key, item in mapping.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_value(item) for item in cast(list[Any] | tuple[Any, ...], value)]
    if isinstance(value, (date, datetime)):
        return encode_wire_date(value)
    raise TypeError("The workflow output is not a supported JSON or framework data type.")


def _snapshot(stream: ResponseEventStream) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(json.dumps(_wire_value(stream.response), allow_nan=False)))


_OUTPUT_NOT_STORED = (
    "The output of this response was larger than max_stored_output_bytes and was not stored, so the response "
    "cannot be recovered."
)


def _stored_snapshot(snapshot: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Return the copy of a response snapshot that the workflow record keeps for recovery.

    A snapshot within the limit is kept whole. A larger one keeps its identity and the host's internal
    metadata, which the next turn reads, and leaves out the output.
    """
    size = len(json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))
    if size <= max_bytes:
        return snapshot
    kept = {key: snapshot[key] for key in ("id", "internal_metadata") if key in snapshot}
    kept[OUTPUT_OMITTED_KEY] = True
    return kept


_TEXT_REPLY_FIELDS: dict[str, str] = {
    "input_text": "text",
    "output_text": "text",
    "text": "text",
    "summary_text": "text",
    "reasoning_text": "text",
    "refusal": "refusal",
}
_REFERENCE_REPLY_FIELDS: dict[str, tuple[str, ...]] = {
    "input_image": ("image_url", "file_id"),
    "input_file": ("file_url", "file_id", "file_data"),
    "computer_screenshot": ("image_url", "file_id"),
}
_OPTIONAL_STRING_REPLY_FIELDS: dict[str, tuple[str, ...]] = {
    "input_image": ("detail",),
    "input_file": ("filename",),
    "computer_screenshot": ("detail",),
}


def _validate_reply_part(part: object) -> MessageContent:
    """Reject content parts whose field types would fail after the continuation is claimed."""
    if not isinstance(part, Mapping):
        raise TypeError("A content part must be an object.")
    fields = cast(Mapping[str, Any], part)
    part_type = fields.get("type")
    if not isinstance(part_type, str):
        raise TypeError("A content part requires a string type.")
    if (text_field := _TEXT_REPLY_FIELDS.get(part_type)) is not None:
        if not isinstance(fields.get(text_field), str):
            raise TypeError(f"A {part_type} content part requires a string {text_field}.")
    elif (reference_fields := _REFERENCE_REPLY_FIELDS.get(part_type)) is not None:
        references = [fields[name] for name in reference_fields if fields.get(name) is not None]
        if not references or not all(isinstance(value, str) and value for value in references):
            raise TypeError(f"A {part_type} content part requires a non-empty string reference.")
        for name in _OPTIONAL_STRING_REPLY_FIELDS[part_type]:
            if fields.get(name) is not None and not isinstance(fields[name], str):
                raise TypeError(f"A {part_type} content part requires a string {name}.")
    else:
        raise ValueError(f"Unsupported content part type: {part_type}")
    return cast(MessageContent, fields)


def _reply_approval_wire_ids(run: HostedWorkflowRun) -> dict[str, str]:
    """Map native approval request IDs pending in the reply checkpoint to the approval IDs issued for them."""
    wire_ids: dict[str, str] = {}
    for wire_id, request_id in run.approvals.items():
        pending = run.pending_requests.get(request_id)
        if (
            pending is not None
            and isinstance(pending.data, Content)
            and pending.data.type == "function_approval_request"
            and pending.data.id
        ):
            wire_ids[pending.data.id] = wire_id
    return wire_ids


def _stored_approval_wire_ids(stream: ResponseEventStream) -> dict[str, str]:
    """Read the reply's approval identity mapping persisted with the response envelope."""
    raw = _hosted_internal_metadata(stream).get(_MCP_APPROVAL_WIRE_IDS_KEY)
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in cast(Mapping[Any, Any], raw).items()
    ):
        raise RuntimeError("The persisted approval identity metadata is invalid.")
    return dict(cast(Mapping[str, str], raw))


def _load_replies(
    request: ResponsesRequest,
    run: HostedWorkflowRun,
    allowed_uri_schemes: Collection[str] | None,
) -> dict[str, Any]:
    items = request.get_input_items()
    allowed = _validate_uri_scheme_filter(allowed_uri_schemes) if allowed_uri_schemes is not None else None
    if not run.pending_requests or not items:
        raise _InvalidContinuationError("Workflow replies require an exact pending stored checkpoint.")
    replies: dict[str, Any] = {}
    for input_item in items:
        item = cast(Mapping[str, Any], input_item)
        if item.get("type") == "mcp_approval_response":
            wire_id, decision = item.get("approval_request_id"), item.get("approve")
            if not isinstance(wire_id, str) or type(decision) is not bool:
                raise _InvalidTurnError("An approval reply requires its exact ID and a boolean decision.")
            request_id = run.approvals.get(wire_id)
            pending = run.pending_requests.get(request_id) if request_id is not None else None
            if (
                pending is None
                or not isinstance(pending.data, Content)
                or pending.data.type != "function_approval_request"
            ):
                raise _InvalidContinuationError("The approval is unavailable in this exact pending checkpoint.")
            response = pending.data.to_function_approval_response(decision)
        elif item.get("type") in ("function_call_output", "computer_call_output"):
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not call_id:
                raise _InvalidTurnError("A workflow reply requires its pending call ID.")
            request_id = run.approvals.get(call_id)
            if request_id is None or request_id not in run.pending_requests:
                raise _InvalidContinuationError(
                    "A reply must match its wire ID in the exact pending workflow checkpoint."
                )
            pending = run.pending_requests[request_id]
            if isinstance(pending.data, Content) and pending.data.type == "function_approval_request":
                raise _InvalidContinuationError("An approval cannot be replaced by a function result.")
            if item.get("type") == "computer_call_output":
                message = _item_to_message(input_item)
                if len(message.contents) != 1:
                    raise _InvalidTurnError("A computer reply requires a typed screenshot and safety acknowledgement.")
                response = message.contents[0]
                if not isinstance(pending.data, Content) or pending.data.type != "computer_tool_call":
                    raise _InvalidContinuationError("The computer reply has no matching pending computer request.")
                response.call_id = pending.data.call_id
            elif (
                pending.response_type is Content
                and isinstance(pending.data, Content)
                and pending.data.type == "function_call"
            ):
                if not pending.data.call_id:
                    raise _InvalidContinuationError("The pending function call has no valid correlation ID.")
                response = Content.from_function_result(pending.data.call_id, result=item.get("output"))
            else:
                response = item.get("output")
                content_list_response = get_origin(pending.response_type) is list and get_args(
                    pending.response_type
                ) == (Content,)
                if isinstance(response, list) and (pending.response_type is Content or content_list_response):
                    try:
                        parts = [_validate_reply_part(part) for part in cast(list[object], response)]
                    except (ContentError, KeyError, TypeError, ValueError) as exc:
                        raise _InvalidTurnError(
                            "A typed content workflow reply must contain supported Responses content parts."
                        ) from exc
                    if allowed is not None and any(_input_uri_error(part, allowed) is not None for part in parts):
                        raise InvalidHostedRequest(
                            "A typed content workflow reply contains an invalid or disallowed attachment URI."
                        )
                    try:
                        contents = [_convert_message_content(part) for part in parts]
                    except (ContentError, KeyError, TypeError, ValueError) as exc:
                        raise _InvalidTurnError(
                            "A typed content workflow reply must contain supported Responses content parts."
                        ) from exc
                    if pending.response_type is Content:
                        if len(contents) != 1:
                            raise _InvalidTurnError("A Content workflow reply requires exactly one content part.")
                        response = contents[0]
                    else:
                        response = contents
                elif isinstance(response, str) and pending.response_type not in (str, Content):
                    try:
                        response = json.loads(response)
                    except json.JSONDecodeError as exc:
                        raise _InvalidTurnError("A typed workflow reply must contain valid JSON.") from exc
        else:
            raise _InvalidContinuationError("Pending workflow replies cannot be mixed with new input.")
        if request_id is None or request_id in replies:
            raise _InvalidContinuationError("Duplicate workflow replies are not allowed.")
        replies[request_id] = response
    if set(replies) != set(run.pending_requests):
        raise _InvalidContinuationError("Answer exactly the complete pending workflow request batch.")
    validated = run.validate_turn(WorkflowTurn(responses=replies))
    _validate_workflow_reply_uri_schemes(list((validated.responses or {}).values()), allowed)
    return dict(validated.responses or {})


def _workflow_response_failure(exc: Exception, phase: str) -> tuple[str, str]:
    """Map a failed native turn to the Responses error code and the text that the caller receives.

    A caller mistake is ``invalid_prompt`` with its reason. A turn that lost to another request is
    ``conversation_locked``. Everything else is ``server_error``; only host-authored text is returned.
    """
    if isinstance(exc, (InvalidHostedRequest, _WorkflowContinuationError, WorkflowBlockedError)):
        return "invalid_prompt", str(exc)
    if isinstance(exc, _WorkflowScopeError):
        # State of another user or sandbox is reported exactly as state that does not exist.
        return "invalid_prompt", _NO_PREVIOUS_CHECKPOINT
    if isinstance(exc, WorkflowConflictError):
        return _CONVERSATION_LOCKED_CODE, str(exc)
    if isinstance(exc, _PublicResponseFailure):
        return "server_error", exc.public_message
    if isinstance(exc, _ParserContractError):
        return "server_error", str(exc)
    message = (
        f"Native workflow {phase} failed. Validate the typed input and current scoped continuation, "
        "or start a fresh workflow lineage."
    )
    return "server_error", message


async def _project(
    event: WorkflowEvent[Any],
    stream: ResponseEventStream,
    tracker: _OutputItemTracker,
    checkpoint: WorkflowCheckpoint | None,
    aliases: dict[str, str],
    *,
    final_answer: bool = False,
) -> list[ResponseStreamEvent]:
    updates: list[AgentResponseUpdate] = []
    complete_message = False
    if event.type in ("executor_completed", "executor_failed"):
        # A later invocation of the same executor is a new run whose usage snapshots restart.
        tracker.close_usage_source(event.executor_id)
        return []
    if event.type == "request_info":
        wire_id = IdGenerator.new_id("call", str(stream.response["id"]))
        if isinstance(event.data, Content) and event.data.type == "function_approval_request":
            content = event.data
        elif isinstance(event.data, Content) and event.data.type in ("function_call", "computer_tool_call"):
            content = Content.from_dict(event.data.to_dict())
            content.call_id = wire_id
            aliases[wire_id] = event.request_id
        else:
            content = Content.from_function_call(
                wire_id,
                "request_info",
                arguments={"request_id": wire_id, "request": _wire_value(event.data)},
            )
            aliases[wire_id] = event.request_id
            if isinstance(event.data, Content) and event.data.type == "oauth_consent_request":
                updates.append(AgentResponseUpdate(contents=[event.data]))
        updates.append(AgentResponseUpdate(contents=[content]))
    elif event.type in ("output", "intermediate", "data"):
        data = event.data
        if isinstance(data, (AgentResponse, ChatResponse)):
            complete_message = True
            updates = _agent_response_updates(
                AgentResponse(
                    messages=data.messages,
                    usage_details=data.usage_details,
                    finish_reason=FinishReason(data.finish_reason) if data.finish_reason is not None else None,
                ),
                str(stream.response["id"]),
            )
        elif isinstance(data, (AgentResponseUpdate, ChatResponseUpdate)):
            updates = [
                AgentResponseUpdate(
                    contents=list(data.contents),
                    role=data.role,
                    message_id=data.message_id,
                    finish_reason=FinishReason(data.finish_reason) if data.finish_reason is not None else None,
                )
            ]
        elif isinstance(data, Message):
            complete_message = True
            updates = _agent_response_updates(AgentResponse(messages=[data]), str(stream.response["id"]))
        elif isinstance(data, list) and data and all(isinstance(item, Message) for item in cast(list[Any], data)):
            complete_message = True
            updates = _agent_response_updates(
                AgentResponse(messages=cast(list[Message], data)), str(stream.response["id"])
            )
        elif isinstance(data, Content):
            updates = [AgentResponseUpdate(contents=[data], message_id=uuid.uuid4().hex)]
        elif isinstance(data, str):
            updates = [AgentResponseUpdate(contents=[Content.from_text(data)], message_id=uuid.uuid4().hex)]
        else:
            value = _wire_value(data)
            json.dumps(value, allow_nan=False)
            events = list(tracker.close())
            events.extend([item async for item in stream.output_item_structured_outputs(value)])
            return events
    final_text = (
        next(
            (
                (update_index, content_index)
                for update_index, update in reversed(list(enumerate(updates)))
                for content_index, content in reversed(list(enumerate(update.contents)))
                if content.type == "text" and content.text and not _is_refusal_text_content(content)
            ),
            None,
        )
        if final_answer
        else None
    )
    events: list[ResponseStreamEvent] = []
    for update_index, update in enumerate(updates):
        final_content_index = final_text[1] if final_text is not None and final_text[0] == update_index else None
        projected = [
            item
            async for item in tracker.handle_update(
                update,
                complete_message=complete_message,
                usage_source=event.executor_id,
                final_answer_content_index=final_content_index,
            )
        ]
        for item_event in projected:
            raw_item = item_event.get("item")
            if item_event.get("type") != "response.output_item.added" or not isinstance(raw_item, Mapping):
                continue
            item = cast(Mapping[str, Any], raw_item)
            if item.get("type") != "mcp_approval_request":
                continue
            native_id = _native_approval_id(item)
            approval_content = next(
                content
                for content in update.contents
                if content.type == "function_approval_request" and content.id == native_id
            )
            pending = checkpoint.pending_request_info_events if checkpoint is not None else {}
            matches = [
                request_id
                for request_id, request in pending.items()
                if isinstance(request.data, Content)
                and request.data.type == "function_approval_request"
                and request.data.to_dict() == approval_content.to_dict()
            ]
            wire_id = item.get("id")
            if not isinstance(wire_id, str) or len(matches) != 1 or matches[0] in aliases.values():
                raise _PublicResponseFailure(
                    RuntimeError("Approval output must match one unique request in the exact pause checkpoint.")
                )
            aliases[wire_id] = matches[0]
        events.extend(projected)
    return events


def _record_buffered_usage(tracker: _OutputItemTracker, buffered: Sequence[WorkflowEvent[Any]]) -> None:
    for event in buffered:
        if event.type in ("executor_completed", "executor_failed"):
            tracker.close_usage_source(event.executor_id)
            continue
        if event.type not in ("output", "intermediate", "data"):
            continue
        data = event.data
        contents = list(_projected_contents(event))
        if isinstance(data, (AgentResponse, ChatResponse)):
            total_usage = _response_total_usage(data.usage_details, data.messages)
            if total_usage is not None:
                contents = [content for content in contents if content.type != "usage"]
                contents.append(total_usage)
        for content in contents:
            if content.type == "usage":
                tracker.record_usage(content, usage_source=event.executor_id)


def _projected_contents(event: WorkflowEvent[Any]) -> Iterator[Content]:
    if event.type not in ("output", "intermediate", "data"):
        return
    data = event.data
    if isinstance(data, (AgentResponse, ChatResponse)):
        messages = data.messages
    elif isinstance(data, Message):
        messages = [data]
    elif isinstance(data, list) and data and all(isinstance(item, Message) for item in cast(list[Any], data)):
        messages = cast(list[Message], data)
    elif isinstance(data, (AgentResponseUpdate, ChatResponseUpdate)):
        yield from data.contents
        return
    elif isinstance(data, Content):
        yield data
        return
    elif isinstance(data, str):
        yield Content.from_text(data)
        return
    else:
        return
    for message in messages:
        yield from message.contents


class ResponsesWorkflowHostServer(ResponsesAgentServerHost):
    """Host a native, checkpoint-owned workflow through the Responses protocol."""

    _shutdown_chain: _ShutdownChain | None = None
    _sdk_shutdown_handler: Callable[[], Awaitable[None]] | None = None

    def __init__(
        self,
        workflow: WorkflowSource[ResponsesRequest],
        *,
        parse_input: Callable[[ResponsesRequest], WorkflowTurn[Any] | Awaitable[WorkflowTurn[Any]]],
        checkpoint_store_provider: ContextScopedStoreProvider[CheckpointStorage] | None = None,
        response_store: ResponseProviderProtocol | None = None,
        reclaim_superseded_state: bool = False,
        max_stored_output_bytes: int = DEFAULT_MAX_STORED_OUTPUT_BYTES,
        background_recovery: bool = False,
        allowed_oauth_consent_origins: Sequence[str] | None = None,
        prefix: str = "",
        sse_keep_alive_interval_seconds: int | None = None,
        shutdown_grace_period_seconds: int = 10,
        on_shutdown: Callable[[], Awaitable[None] | None] | None = None,
        log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None,
        agent_server_kwargs: Mapping[str, Any] | None = None,
    ) -> None:
        """Create a native workflow host with explicit parsing and checkpoint ownership.

        Args:
            workflow: Sync or async request-aware factory, called once per request (including recovery).
                It receives a `ResponsesRequest`: by keyword when it has a parameter named `request`,
                otherwise as its first positional parameter.
                Build fresh workflows, executors, agents, clients, providers, and mutable tools inside the
                factory. Keep workflow and executor IDs stable for checkpoint restoration. The host closes
                context-managed agents returned by the factory; applications own other resource cleanup.
                Construct tool objects inside the factory. A module-level `@tool` creates a shared wrapper,
                which the ownership guard rejects even for a pure function. A function defined elsewhere can
                be wrapped with `tool(function)` inside the factory; applications still own any captured state.

        Keyword Args:
            parse_input: Sync or async parser of this turn's `ResponsesRequest`. Return a typed
                `WorkflowTurn(input=...)` or a complete batch of validated pending `responses`.
            checkpoint_store_provider: Scoped checkpoint storage. Defaults to `CheckpointStoreProvider`.
                Native workflow history and pending replies are checkpoint-owned, not agent-session-owned.
            response_store: Backend for caller-facing Responses persistence, not the wire-level `store` flag.
            reclaim_superseded_state: Delete the workflow records and checkpoints of earlier turns, defaulting
                to `False`. With `False` every turn's state stays until the store's expiry, so the state of
                one conversation or response chain grows with each turn. With `True` each turn deletes the
                state of turns older than the one it continues from; background recovery of an older
                response then fails. Each claim then lists the stored checkpoints. `GET /responses/{id}`
                is not affected: the response store is separate.
            max_stored_output_bytes: Positive limit, in UTF-8 bytes, on the response snapshot that the
                workflow record keeps beside each checkpoint for recovery, defaulting to 4 MiB. The snapshot
                holds output items, not stream deltas. A turn that passes the limit still completes and
                the caller receives its full output; the record then keeps no output, so background
                recovery of that response fails. The response store is not limited by this setting.
            background_recovery: Permit SDK recovery of eligible stored background responses, defaulting
                to `False`. Recovery resumes from workflow checkpoints; it does not enable inner provider
                background or guarantee recovery or exactly-once effects. The SDK's
                `set_resilient_tasks_enabled` setting controls the process-wide Invocations task runtime;
                Responses hosts use this option independently. Framework-generated SDK options keep steering disabled.
            allowed_oauth_consent_origins: HTTPS origins allowed for OAuth consent links. Omission allows
                only the known Foundry consent origins in `DEFAULT_OAUTH_CONSENT_ORIGINS`; a provided
                sequence replaces them, and an empty sequence rejects all origins. Entries are origins
                such as `"https://auth.example.com"`, or `"https://*.example.com"` for any subdomain.
            prefix: URL prefix for the Responses routes, passed to the AgentServer SDK. By default the host serves
                `POST /responses`; with `prefix="/api/v1"` it serves `POST /api/v1/responses` instead. The get,
                delete, cancel, and input-items routes under `/responses/{response_id}` move with it. Other
                routes, such as `/readiness`, do not. See the AgentServer SDK's `ResponsesAgentServerHost`.
            sse_keep_alive_interval_seconds: Positive streaming heartbeat interval in seconds.
                `None` inherits `SSE_KEEPALIVE_INTERVAL` or the installed AgentServer SDK default.
                Set `SSE_KEEPALIVE_INTERVAL=0` to disable heartbeats.
                Zero and negative explicit values are invalid. This is not a request or inference timeout.
            shutdown_grace_period_seconds: Positive shutdown wait in seconds, defaulting to 10.
                The SDK also uses it when DELETE waits for response persistence. Not a request timeout.
            on_shutdown: Optional sync or async callable run during graceful shutdown, after the SDK
                drains in-flight responses. Handlers registered later with `shutdown_handler` run after it.
                A failing handler is logged and does not prevent later handlers.
            log_level: Logging level forwarded unchanged to AgentServer. `None` preserves the SDK default.
            agent_server_kwargs: Caller-owned settings expanded into the AgentServer SDK constructor.
                Hosting does not validate their contents or mutate the mapping. SDK errors propagate.

        Raises:
            TypeError: If the workflow is not a request-aware factory, the parser is not callable, an
                agent-only setting is supplied, the reclaim setting is not a boolean, or the output limit
                is not an integer.
            ValueError: If a supported host setting has an invalid value.
        """
        validate_workflow_source(workflow)
        if not callable(parse_input):
            raise TypeError("parse_input must be a callable.")
        if on_shutdown is not None and not callable(on_shutdown):
            raise TypeError("on_shutdown must be a callable.")
        validate_reclaim_superseded_state(reclaim_superseded_state)
        validate_max_stored_output_bytes(max_stored_output_bytes)
        allowed_origins = normalize_allowed_oauth_consent_origins(allowed_oauth_consent_origins)
        options = build_response_server_options(
            sse_keep_alive_interval_seconds=sse_keep_alive_interval_seconds,
            shutdown_grace_period_seconds=shutdown_grace_period_seconds,
            background_recovery=background_recovery,
        )
        super().__init__(
            prefix=prefix,
            options=options,
            store=response_store,
            log_level=log_level,
            **({} if agent_server_kwargs is None else agent_server_kwargs),
        )
        self._workflow_resolver = WorkflowResolver(workflow)
        self._parse_input = parse_input
        self._checkpoint_store_provider = (
            CheckpointStoreProvider() if checkpoint_store_provider is None else checkpoint_store_provider
        )
        self._background_recovery = background_recovery
        self._reclaim_superseded_state = reclaim_superseded_state
        self._max_stored_output_bytes = max_stored_output_bytes
        self._allowed_oauth_consent_origins = allowed_origins
        self._running_turns = _RunningTurns()
        self._bind_streaming_route(
            prefix=prefix,
            keep_alive=(sse_keep_alive_interval_seconds or self.config.sse_keepalive_interval) > 0,
        )
        self._shutdown_chain = _ShutdownChain(sdk_handler=self._sdk_shutdown_handler, on_shutdown=on_shutdown)
        super().shutdown_handler(self._shutdown_chain.run)
        self.response_handler(self._handle_response)
        mark_foundry_hosting_used()

    def shutdown_handler(self, fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Add a graceful shutdown handler without replacing the SDK's response drain."""
        if self._shutdown_chain is None:
            # The SDK base registers its response drain during construction.
            self._sdk_shutdown_handler = fn
            return super().shutdown_handler(fn)
        self._shutdown_chain.add(fn)
        return fn

    def _bind_streaming_route(self, *, prefix: str, keep_alive: bool) -> None:
        """Adapt the native POST route: reject a busy named conversation, and own the stream's cleanup lifetime."""
        path = f"/{prefix.strip('/')}/responses" if prefix.strip("/") else "/responses"
        for index, route in enumerate(self.router.routes):
            if not isinstance(route, Route) or route.path != path or "POST" not in (route.methods or ()):
                continue
            endpoint = cast(Callable[[Request], Awaitable[Response]], route.endpoint)

            async def native_endpoint(
                request: Request, handler: Callable[[Request], Awaitable[Response]] = endpoint
            ) -> Response:
                # A response that the host fails later is still created and stored by the SDK.
                rejection = await _busy_conversation_rejection(request, self._running_turns)
                if rejection is not None:
                    return rejection
                response = await handler(request)
                if isinstance(response, StreamingResponse):
                    return _NativeWorkflowStreamingResponse(response, keep_alive=keep_alive)
                return response

            self.router.routes[index] = Route(
                route.path,
                endpoint=native_endpoint,
                methods=list(route.methods or ()),
                name=route.name,
                include_in_schema=route.include_in_schema,
            )
            return
        raise RuntimeError("The native Responses streaming route is unavailable.")

    async def _handle_response(
        self,
        request: CreateResponse,
        context: ResponseContext,
        cancellation_signal: asyncio.Event,
    ) -> AsyncGenerator[ResponseStreamEvent | ResponseCheckpointEvent]:
        """Keep factory, resources, and native generator cleanup in one persistent task.

        A named conversation runs one turn at a time in this process.
        """
        key = _conversation_turn_key(get_request_context().user_id, context.conversation_id)
        slot = self._running_turns.start(key) if key is not None else None
        # A recovered response is the turn that was running, so it is never rejected here.
        if key is not None and slot is None and not context.is_recovery:
            # Two requests passed the route check at the same instant, and this one lost.
            stream = ResponseEventStream(
                response_id=context.response_id, request=_request_without_reserved_metadata(request)
            )
            for event in _conversation_locked_events(stream):
                yield event
            return
        try:
            lifetime = _NATIVE_STREAM_LIFETIME.get()
            inner = self._run_workflow(request, context, cancellation_signal)
            if lifetime is None or request.get("background") is True:
                async with aclosing(inner):
                    async for event in inner:
                        yield event
                return
            events = _SignalledIterator(inner)
            lifetime.events = events
            async with aclosing(events):
                async for event in events:
                    yield event
        finally:
            if slot is not None:
                slot.release()

    async def _run_workflow(
        self,
        request: CreateResponse,
        context: ResponseContext,
        cancellation_signal: asyncio.Event,
    ) -> AsyncGenerator[ResponseStreamEvent | ResponseCheckpointEvent]:
        """Validate, run, pair, close owned resources, and only then publish terminal success."""
        stream = ResponseEventStream(
            response_id=context.response_id,
            request=_request_without_reserved_metadata(request),
        )
        run: HostedWorkflowRun | None = None
        phase = "preparation"
        completed = False
        preserve_for_recovery = False
        resources: AsyncExitStack | None = None
        tracker: _OutputItemTracker | None = None
        buffered: list[WorkflowEvent[Any]] = []
        sequence = 0

        def wire(event: ResponseStreamEvent) -> ResponseStreamEvent:
            nonlocal sequence
            payload = dict(event)
            payload["sequence_number"] = sequence
            sequence += 1
            return cast(ResponseStreamEvent, payload)

        async def abort() -> bool:
            if run is None:
                return True
            try:
                await run.abort()
            except Exception as exc:
                logger.error("Native workflow abort persistence failed (%s).", type(exc).__name__)
                return False
            return True

        try:
            platform_context = get_request_context()
            scope = FoundryRequestScope.from_context(
                self.config, platform_context, local_session_id=context.response_id
            )
            hosted_request = await ResponsesRequest.from_context(request, context, scope)
            try:
                workflow = await self._workflow_resolver.resolve(hosted_request)
            except InvalidHostedRequest:
                raise
            except Exception as exc:
                raise _FactoryFailure("The workflow factory failed.") from exc
            resources = AsyncExitStack()
            await resources.__aenter__()
            resilient = (
                self._background_recovery and request.get("background") is True and request.get("store") is not False
            )
            if context.is_recovery and not resilient:
                raise _PublicResponseFailure(
                    RuntimeError(
                        "Native workflow recovery requires a stored background response and background_recovery=True."
                    )
                )
            phase = "scoped continuation"
            run = await HostedWorkflowRun.prepare(
                workflow,
                scope=scope,
                response_id=context.response_id,
                config=self.config,
                platform_context=platform_context,
                checkpoint_store_provider=self._checkpoint_store_provider,
                previous_response_id=request.get("previous_response_id"),
                conversation_id=context.conversation_id,
                stored=request.get("store") is not False,
                recovery=context.is_recovery,
                fresh_factory=True,
                reclaim_superseded=self._reclaim_superseded_state,
            )
            output_omitted = False
            if context.is_recovery and run.snapshot is not None:
                if run.snapshot.get("id") != context.response_id:
                    raise _PublicResponseFailure(
                        RuntimeError("The recovered output does not match this exact outer response.")
                    )
                output_omitted = run.snapshot.get(OUTPUT_OMITTED_KEY) is True
                if not output_omitted:
                    stream = ResponseEventStream(
                        response_id=context.response_id, response=cast(ResponseObject, run.snapshot)
                    )
            yield wire(stream.emit_created())
            yield wire(stream.emit_in_progress())
            hosted_request._set_workflow_responses(  # pyright: ignore[reportPrivateUsage]
                lambda allowed_uri_schemes: _load_replies(hosted_request, run, allowed_uri_schemes)
            )
            phase = "input parsing"
            turn = (
                run.recovery_turn()
                if context.is_recovery
                else await parse_workflow_turn(self._parse_input, hosted_request)
            )
            phase = "input validation"
            turn = run.validate_turn(turn)
            if not context.is_recovery and turn.responses is not None:
                approval_wire_ids = _reply_approval_wire_ids(run)
                if approval_wire_ids:
                    _hosted_internal_metadata(stream)[_MCP_APPROVAL_WIRE_IDS_KEY] = approval_wire_ids
            validate_turn_checkpoint_types(self._checkpoint_store_provider, turn, stored=run.stored)
            client_kwargs, function_kwargs = prepare_workflow_kwargs(
                workflow,
                turn,
                scope,
                stored=run.stored,
                fresh_factory=True,
            )
            if cancellation_signal.is_set():
                return
            # A rejected turn opens no connection, and a failed open leaves the lineage unclaimed.
            for agent in workflow_agents(workflow):
                if isinstance(agent, AbstractAsyncContextManager):
                    await resources.enter_async_context(agent)
            await run.claim()
            if output_omitted:
                if not run.has_completed_output or run.snapshot is None:
                    # The output so far is gone, so the response cannot continue. As any failed turn,
                    # the claimed lineage is then blocked.
                    raise _PublicResponseFailure(RuntimeError(f"{_OUTPUT_NOT_STORED} Start a fresh workflow lineage."))
                # The turn itself completed. Finish its commit so that later turns continue from it,
                # and fail only this response.
                await run.commit(run.snapshot)
                completed = True
                yield wire(
                    stream.emit_failed(
                        code="server_error",
                        message=f"{_OUTPUT_NOT_STORED} The workflow turn completed; continue from this response.",
                    )
                )
                return
            if not context.is_recovery and turn.responses is not None and run.previous_snapshot is not None:
                previous_metadata = run.previous_snapshot.get("internal_metadata", {})
                if not isinstance(previous_metadata, Mapping):
                    raise RuntimeError("The previous workflow output metadata is invalid.")
                previous_metadata = cast(Mapping[str, Any], previous_metadata)
                for key in (_PENDING_URL_CITATIONS_KEY, _PENDING_CONTAINER_FILE_CITATIONS_KEY):
                    if key in previous_metadata:
                        _hosted_internal_metadata(stream)[key] = previous_metadata[key]
            aliases = dict(run.approvals) if context.is_recovery else {}
            represented_pending: set[str] = set(run.pending_requests) if context.is_recovery else set()
            tracker = _OutputItemTracker(stream, self._allowed_oauth_consent_origins)
            tracker.set_approval_wire_ids(_stored_approval_wire_ids(stream))

            async def flush(
                checkpoint_id: str | None,
                *,
                final_answer: bool = False,
                final_if_idle: bool = False,
                finalize_search: bool = False,
            ) -> list[ResponseStreamEvent]:
                nonlocal stream, tracker, aliases
                checkpoint = await run.get_checkpoint(checkpoint_id) if run.stored else None
                pending = checkpoint.pending_request_info_events if checkpoint is not None else {}
                final_answer = (
                    final_answer or (final_if_idle and checkpoint is not None and not checkpoint.messages)
                ) and not pending
                next_aliases = {key: value for key, value in aliases.items() if value in pending}
                draft = ResponseEventStream(
                    response_id=context.response_id, response=cast(ResponseObject, _snapshot(stream))
                )
                draft.emit_created()
                draft.emit_in_progress()
                next_tracker = _OutputItemTracker(draft, self._allowed_oauth_consent_origins)
                next_tracker.set_approval_wire_ids(_stored_approval_wire_ids(draft))
                events: list[ResponseStreamEvent] = []
                final_index = next(
                    (
                        index
                        for index in range(len(buffered) - 1, -1, -1)
                        if buffered[index].type == "output"
                        and any(
                            content.type == "text" and content.text and not _is_refusal_text_content(content)
                            for content in _projected_contents(buffered[index])
                        )
                    ),
                    None,
                )
                if final_answer and final_index is not None:
                    for event in buffered:
                        for content in _projected_contents(event):
                            if content.type == "function_result":
                                next_tracker.record_function_result_sources(content)
                for index, event in enumerate(buffered):
                    events.extend(
                        await _project(
                            event,
                            draft,
                            next_tracker,
                            checkpoint,
                            next_aliases,
                            final_answer=final_answer and index == final_index,
                        )
                    )
                    if final_answer and index == final_index:
                        events.extend(next_tracker.close(final_answer=True))
                events.extend(next_tracker.close(finalize_search=finalize_search))
                if final_answer:
                    next_tracker.discard_pending_citations()
                _hosted_internal_metadata(draft)[_HOSTED_PROVIDER_USAGE_KEY] = next_tracker.usage_details
                await run.stage(
                    _stored_snapshot(_snapshot(draft), self._max_stored_output_bytes),
                    approvals=next_aliases,
                    checkpoint_id=checkpoint_id,
                )
                stream, tracker, aliases = draft, next_tracker, next_aliases
                buffered.clear()
                return events

            async def checkpoint_stamp() -> str | None:  # ruff: ignore[unused-async]
                return run.checkpoint_id

            phase = "execution"
            if not run.has_completed_output:
                pending_flush = False
                pending_checkpoint: str | None = None

                async def flush_pending(
                    *, final_answer: bool = False, final_if_idle: bool = False
                ) -> list[ResponseStreamEvent]:
                    nonlocal pending_flush
                    pending_flush = False
                    cancelled: asyncio.CancelledError | None = None
                    task: asyncio.Task[list[ResponseStreamEvent]] | None = None
                    with CancelScope(shield=True):
                        task = asyncio.create_task(
                            flush(pending_checkpoint, final_answer=final_answer, final_if_idle=final_if_idle)
                        )
                        while True:
                            try:
                                await asyncio.shield(task)
                                break
                            except asyncio.CancelledError as exc:
                                if task.cancelled():
                                    raise
                                cancelled = exc
                            except Exception as exc:
                                if cancelled is not None:
                                    logger.error(
                                        "Native workflow completed superstep persistence failed (%s).",
                                        type(exc).__name__,
                                    )
                                    raise cancelled from exc
                                raise
                    if cancelled is not None:
                        raise cancelled
                    if task is None:
                        raise RuntimeError("Completed superstep persistence did not start.")
                    await checkpoint_if_cancelled()
                    return task.result()

                iterator = _SignalledIterator(
                    run.events(turn, client_kwargs=client_kwargs, function_invocation_kwargs=function_kwargs),
                    context.shutdown,
                    cancellation_signal,
                    stamp=checkpoint_stamp,
                )
                try:
                    async with aclosing(iterator):
                        async for event in iterator:
                            if pending_flush and event.type in (
                                "superstep_started",
                                "request_info",
                                "output",
                                "intermediate",
                                "data",
                            ):
                                for output_event in await flush_pending():
                                    yield wire(output_event)
                                if resilient:
                                    yield stream.checkpoint()
                            if (
                                (event.type == "request_info" and event.request_id not in represented_pending)
                                or event.type in ("output", "intermediate", "data")
                                or (event.type in ("executor_completed", "executor_failed") and buffered)
                            ):
                                buffered.append(event)
                            elif event.type == "superstep_started" and run.stored and run.snapshot is None:
                                await run.stage(
                                    _stored_snapshot(_snapshot(stream), self._max_stored_output_bytes),
                                    checkpoint_id=iterator.stamp,
                                )
                                if resilient:
                                    yield stream.checkpoint()
                            elif event.type == "superstep_completed":
                                pending_checkpoint = iterator.stamp
                                pending_flush = True
                except BaseException:
                    if pending_flush:
                        try:
                            await flush_pending(final_if_idle=True)
                        except Exception as exc:
                            logger.error(
                                "Native workflow completed superstep persistence failed (%s).", type(exc).__name__
                            )
                    raise
                if pending_flush:
                    output_events = await flush_pending(
                        final_answer=not iterator.signalled,
                        final_if_idle=iterator.signalled and context.shutdown.is_set() and resilient,
                    )
                    if not iterator.signalled or (context.shutdown.is_set() and resilient):
                        for output_event in output_events:
                            yield wire(output_event)
                        if resilient:
                            yield stream.checkpoint()
                if iterator.signalled:
                    if context.shutdown.is_set() and resilient and run.snapshot is not None:
                        preserve_for_recovery = True
                        await context.exit_for_recovery()
                    if cancellation_signal.is_set():
                        await abort()
                        return
                    raise _PublicResponseFailure(
                        RuntimeError("The workflow stopped without a recoverable background pair.")
                    )
            if cancellation_signal.is_set():
                await abort()
                return
            phase = "final output persistence"
            if buffered or tracker.has_pending_search_calls:
                for event in await flush(run.checkpoint_id, final_answer=True, finalize_search=True):
                    yield wire(event)
            if not run.pending_requests:
                tracker.discard_pending_citations()
            terminal = (
                stream.emit_incomplete(reason=tracker.incomplete_reason, usage=tracker.usage)
                if tracker.oauth_consent_requested or tracker.incomplete_reason is not None
                else stream.emit_completed(usage=tracker.usage)
            )
            await run.commit(_stored_snapshot(_snapshot(stream), self._max_stored_output_bytes))
            completed = True
            yield wire(terminal)
        except (asyncio.CancelledError, GeneratorExit):
            if not preserve_for_recovery:
                await abort()
            raise
        except Exception as exc:
            preserve_for_recovery = False
            wrapped = isinstance(exc, (_InputParserFailure, _FactoryFailure)) and exc.__cause__ is not None
            cause = exc.__cause__ if wrapped else exc
            logger.error("Native Responses workflow failed during %s (%s).", phase, type(cause).__name__)
            persisted_abort = await abort()
            code, message = _workflow_response_failure(exc, phase)
            if not persisted_abort:
                code = "server_error"
                message = "Workflow persistence failed; start a fresh workflow lineage and inspect the host logs."
            if sequence == 0:
                yield wire(stream.emit_created())
                yield wire(stream.emit_in_progress())
            if tracker is not None:
                # The failed superstep's outputs are withheld, but their tokens were consumed.
                _record_buffered_usage(tracker, buffered)
                try:
                    for event in tracker.close(finalize_search=True):
                        yield wire(event)
                except Exception as close_error:
                    logger.error("Native workflow failed-output cleanup failed (%s).", type(close_error).__name__)
            yield wire(
                stream.emit_failed(
                    message=message,
                    code=code,
                    usage=tracker.usage if tracker is not None else None,
                )
            )
        finally:
            try:
                if not completed and not preserve_for_recovery:
                    await abort()
            finally:
                if resources is not None:
                    await resources.aclose()
