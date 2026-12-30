# Copyright (c) Microsoft. All rights reserved.

"""Workflow wrapper for AG-UI protocol compatibility."""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import AsyncGenerator, Callable
from typing import Any, cast

import msgspec
from ag_ui.core import (
    BaseEvent,
    MessagesSnapshotEvent,
    ReasoningEncryptedValueEvent,
    ReasoningEndEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    ReasoningStartEvent,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateSnapshotEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from agent_framework import CheckpointID, CheckpointStorage, Content, Message, Workflow, WorkflowCheckpoint
from agent_framework._telemetry import mark_feature_used

from ._feature_usage import FeatureIndex
from ._message_adapters import (
    agent_framework_messages_to_agui,
    agui_messages_to_snapshot_format,
    normalize_agui_input_messages,
)
from ._run_common import (
    _cancelled_resume_interrupt_ids,
    _extract_resume_payload,
    _filter_untrusted_suffix,
    _is_snapshot_hydration_request,
    _normalize_resume_interrupts,
    _reconstruct_messages_from_thread_snapshot,
    _snapshot_messages_match,
    _snapshot_overlap_length,
)
from ._session_ownership import (
    SCOPE_CONFLICT_CODE,
    SCOPE_CONFLICT_LOG_MESSAGE,
    SCOPE_CONFLICT_MESSAGE,
    WORKFLOW_AGENT_TOOL_CODE,
    WORKFLOW_AGENT_TOOL_MESSAGE,
    claim_agent_executors,
    workflow_agent_tool_error,
    workflow_agent_tools,
)
from ._snapshot_session import ThreadSnapshotSession, _event_messages_to_snapshot_dicts
from ._snapshots import (
    _DEFAULT_STATE_INPUT_KEY,
    _SNAPSHOT_SCOPE_INPUT_KEY,
    AGUIThreadSnapshot,
    AGUIThreadSnapshotStore,
)
from ._utils import (
    _AGUI_MCP_TOOL_RESULT_KEY,
    _AGUI_TOOL_RESULT_HOST_PAYLOAD_KEY,
    _AGUI_TOOL_RESULT_MODEL_CONTENT_KEY,
    _bound_host_payload_history,
    _persistable_host_payload_history,
    generate_event_id,
    make_json_safe,
)
from ._workflow_run import (  # pyright: ignore[reportPrivateUsage]
    _extract_responses_from_messages,
    _pending_request_events,
    run_workflow_stream,
)

logger = logging.getLogger(__name__)

WorkflowFactory = Callable[[str], Workflow]
WorkflowRequestOwner = tuple[str | None, str | None]

_REQUEST_OWNER_ATTRIBUTE = "_ag_ui_request_owner"
_CHECKPOINT_REQUEST_OWNER_KEY = "ag_ui_workflow_request_owner"


def _hashable_message_content(content: Any) -> Any:
    """Return a hashable, order-stable form of snapshot message content."""
    if isinstance(content, (str, int, float, bool)) or content is None:
        return content
    return msgspec.json.encode(make_json_safe(content), order="deterministic")


def _snapshot_messages_from_resume_value(
    value: Any,
) -> list[dict[str, Any]]:
    """Convert a resolved workflow resume value into snapshot chat messages when user-visible.

    Values have already been coerced and validated by the execution path. Only
    ``user`` turns are projected so resume cannot
    forge assistant/system/tool history into the backend-owned snapshot.
    """
    if isinstance(value, Content):
        value = [value]
    if isinstance(value, list) and value and all(isinstance(item, Content) for item in value):
        # Reuse the user-content encoder for ordered text/media, excluding tool and
        # approval controls before they can be reinterpreted as snapshot history.
        contents = [item for item in value if item.type in {"text", "uri", "data"}]
        if not contents:
            return []
        return agui_messages_to_snapshot_format(
            agent_framework_messages_to_agui([Message(role="user", contents=contents)])
        )
    value = make_json_safe(value)
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        return [{"role": "user", "content": text}]
    if isinstance(value, dict):
        # Function-approval style payloads are not chat turns.
        if any(key in value for key in ("approved", "accepted", "functionCall", "function_call")):
            return []
        if value.get("role") == "user":
            return agui_messages_to_snapshot_format([_resume_message_to_agui_dict(value)])
        return []
    if isinstance(value, list):
        message_like = [
            _resume_message_to_agui_dict(item)
            for item in value
            if isinstance(item, dict) and item.get("role") == "user"
        ]
        if message_like:
            return agui_messages_to_snapshot_format(message_like)
    return []


_RESUME_USER_ALLOWED_KEYS = frozenset({"id", "role", "content", "contents", "name"})


def _resume_message_to_agui_dict(message: dict[str, Any]) -> dict[str, Any]:
    """Normalize resume user turns for snapshot encoding.

    Only chat-safe user fields are retained. Control fields such as ``tool_calls`` /
    ``toolCalls``, ``actionExecutionId``, or ``function_approvals`` must not enter the
    backend-owned thread snapshot — later hydrate/replay can otherwise reinterpret a
    user turn as assistant/tool-control history.
    """
    normalized = {key: value for key, value in message.items() if key in _RESUME_USER_ALLOWED_KEYS}
    if not normalized.get("id") and message.get("message_id"):
        normalized["id"] = message["message_id"]
    normalized["role"] = "user"
    if normalized.get("content") not in (None, ""):
        normalized.pop("contents", None)
        return normalized
    contents = normalized.get("contents")
    if isinstance(contents, list):
        # Let the snapshot adapter normalize text and media without losing their order.
        normalized["content"] = contents
    normalized.pop("contents", None)
    return normalized


def _message_identity(message: dict[str, Any]) -> tuple[Any, ...]:
    """Stable identity for deduping resume-synthesized turns against request messages."""
    return (message.get("role"), message.get("id"), _hashable_message_content(message.get("content")))


def _message_content_identity(message: dict[str, Any]) -> tuple[Any, ...]:
    """Role+content identity used when message IDs differ across messages vs resume."""
    return (message.get("role"), _hashable_message_content(message.get("content")))


def _current_turn_client_messages(
    stored_messages: list[dict[str, Any]], client_messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Exclude confirmed prior transcript overlap before resume content matching."""
    if not stored_messages or not client_messages:
        return client_messages
    matched_count = max(
        (
            overlap
            for start, stored_message in enumerate(stored_messages)
            if _snapshot_messages_match(stored_message, client_messages[0])
            and (
                (overlap := _snapshot_overlap_length(stored_messages, client_messages, start=start)) >= 2
                or (stored_message.get("id") and stored_message.get("id") == client_messages[0].get("id"))
            )
        ),
        default=0,
    )
    stored_ids = {message.get("id") for message in stored_messages if message.get("id")}
    return [message for message in client_messages[matched_count:] if message.get("id") not in stored_ids]


def _append_unique_snapshot_messages(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    *,
    content_dedupe_against: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Append resume-derived turns that are not already present in the seed.

    Prefer id equality against ``existing``. Role/content fallback is limited to
    ``content_dedupe_against`` (current-turn client overlap / id remaps). Callers
    must not pass replayed prior transcript rows here — those keep their ids and
    would otherwise let an earlier user ``"yes"`` consume a later resume interrupt
    with the same text. When the list is empty or omitted, identical replies across
    separate HITL turns on ``messages: []`` resumes are kept.
    """
    seen_ids = {message.get("id") for message in existing if message.get("id")}
    content_source = content_dedupe_against if content_dedupe_against is not None else []
    # Reserve exact-id overlap before content matching, regardless of incoming order.
    # A client turn matched by id must not also consume a distinct identical reply.
    matched_ids = seen_ids.intersection(message.get("id") for message in incoming if message.get("id"))
    remaining_content = Counter(
        _message_content_identity(message) for message in content_source if message.get("id") not in matched_ids
    )
    merged = list(existing)
    for message in incoming:
        message_id = message.get("id")
        if message_id and message_id in seen_ids:
            continue
        content_key = _message_content_identity(message)
        if remaining_content[content_key] > 0:
            remaining_content[content_key] -= 1
            continue
        if message_id:
            seen_ids.add(message_id)
        merged.append(message)
    return merged


def _checkpoint_id_from_input(input_data: dict[str, Any]) -> str | None:
    """Read an optional checkpoint id to resume from out of the AG-UI forwarded props."""
    forwarded_props = input_data.get("forwarded_props") or input_data.get("forwardedProps")
    if not isinstance(forwarded_props, dict):
        return None
    checkpoint_id = forwarded_props.get("checkpoint_id") or forwarded_props.get("checkpointId")
    if checkpoint_id is None:
        return None
    return str(checkpoint_id)


def _message_response_ids(raw_messages: list[dict[str, Any]]) -> set[str]:
    """Return the request ids that tool or approval-response messages in a request answer."""
    messages, _ = normalize_agui_input_messages(raw_messages, sanitize_tool_history=False)
    return set(_extract_responses_from_messages(messages))


def _checkpoint_request_owner(metadata: dict[str, Any]) -> WorkflowRequestOwner | None:
    """Read AG-UI workflow request ownership from checkpoint metadata."""
    raw_owner = metadata.get(_CHECKPOINT_REQUEST_OWNER_KEY)
    if not isinstance(raw_owner, dict):
        return None
    snapshot_scope = raw_owner.get("snapshot_scope")
    thread_id = raw_owner.get("thread_id")
    if snapshot_scope is not None and not isinstance(snapshot_scope, str):
        return None
    if thread_id is not None and not isinstance(thread_id, str):
        return None
    return snapshot_scope, thread_id


def _checkpoint_generated_thread_id(metadata: dict[str, Any]) -> str | None:
    """Read the generated thread id recorded for a checkpoint whose run omitted ``threadId``."""
    raw_owner = metadata.get(_CHECKPOINT_REQUEST_OWNER_KEY)
    if not isinstance(raw_owner, dict):
        return None
    generated_thread_id = raw_owner.get("generated_thread_id")
    return generated_thread_id if isinstance(generated_thread_id, str) else None


def _workflow_checkpoint_storage(workflow: Workflow) -> CheckpointStorage | None:
    """Return the workflow's build-time checkpoint storage."""
    runner = getattr(workflow, "_runner", None)
    context = getattr(runner, "context", None)
    if context is None:
        return None
    return cast(CheckpointStorage | None, getattr(context, "_checkpoint_storage", None))


class _OwnedWorkflowCheckpointStorage:
    """Attach one AG-UI request owner to checkpoints in their original save."""

    def __init__(
        self, storage: CheckpointStorage, owner: WorkflowRequestOwner, generated_thread_id: str | None = None
    ) -> None:
        self._storage = storage
        self._owner = owner
        self._generated_thread_id = generated_thread_id

    def _owns(self, checkpoint: WorkflowCheckpoint) -> bool:
        checkpoint_owner = _checkpoint_request_owner(checkpoint.metadata)
        if checkpoint_owner == self._owner or (checkpoint_owner is None and self._owner == (None, None)):
            return True
        # A run that omitted threadId also records the id it reported, so a continuation can echo that id.
        generated_thread_id = _checkpoint_generated_thread_id(checkpoint.metadata)
        return (
            checkpoint_owner is not None
            and checkpoint_owner[1] is None
            and generated_thread_id is not None
            and self._owner == (checkpoint_owner[0], generated_thread_id)
        )

    async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:
        """Save a checkpoint with ownership for any pending request occurrences."""
        checkpoint.metadata = dict(checkpoint.metadata)
        owner_metadata: dict[str, str | None] = {"snapshot_scope": self._owner[0], "thread_id": self._owner[1]}
        if self._generated_thread_id is not None:
            owner_metadata["generated_thread_id"] = self._generated_thread_id
        checkpoint.metadata[_CHECKPOINT_REQUEST_OWNER_KEY] = owner_metadata
        return await self._storage.save(checkpoint)

    async def load(self, checkpoint_id: CheckpointID) -> WorkflowCheckpoint:
        """Load a checkpoint only when it belongs to this request owner."""
        checkpoint = await self._storage.load(checkpoint_id)
        if not self._owns(checkpoint):
            raise PermissionError("The workflow checkpoint is unavailable for this AG-UI request owner.")
        return checkpoint

    async def list_checkpoints(self, *, workflow_name: str) -> list[WorkflowCheckpoint]:
        """List checkpoints belonging to this request owner."""
        checkpoints = await self._storage.list_checkpoints(workflow_name=workflow_name)
        return [checkpoint for checkpoint in checkpoints if self._owns(checkpoint)]

    async def delete(self, checkpoint_id: CheckpointID) -> bool:
        """Delete a checkpoint only when it belongs to this request owner."""
        await self.load(checkpoint_id)
        return await self._storage.delete(checkpoint_id)

    async def get_latest(self, *, workflow_name: str) -> WorkflowCheckpoint | None:
        """Get the latest checkpoint belonging to this request owner."""
        checkpoints = await self.list_checkpoints(workflow_name=workflow_name)
        return max(checkpoints, key=lambda checkpoint: checkpoint.timestamp, default=None)

    async def list_checkpoint_ids(self, *, workflow_name: str) -> list[CheckpointID]:
        """List checkpoint IDs belonging to this request owner."""
        return [checkpoint.checkpoint_id for checkpoint in await self.list_checkpoints(workflow_name=workflow_name)]


class _WorkflowSnapshotBuilder:
    """Capture replayable workflow protocol output without retaining raw events."""

    def __init__(self, raw_messages: list[dict[str, Any]]) -> None:
        self._synthesized_messages = agui_messages_to_snapshot_format(raw_messages)
        self._synthesized_message_ids: set[Any] = {
            message_id for message in self._synthesized_messages if (message_id := message.get("id"))
        }
        self._emitted_messages: list[dict[str, Any]] | None = None
        self._open_text_message: dict[str, Any] | None = None
        self._open_reasoning_message: dict[str, Any] | None = None
        self._tool_call_message: dict[str, Any] | None = None
        self._tool_calls_by_id: dict[str, dict[str, Any]] = {}
        self._provisional_reasoning_messages: list[dict[str, Any]] = []
        self.state: dict[str, Any] | None = None
        self.interrupt: list[dict[str, Any]] | None = None

    def append_resume_messages(
        self, messages: list[dict[str, Any]], *, content_dedupe_against: list[dict[str, Any]]
    ) -> None:
        """Seed validated user replies before any workflow output is observed."""
        self._synthesized_messages = _append_unique_snapshot_messages(
            self._synthesized_messages,
            agui_messages_to_snapshot_format(messages),
            content_dedupe_against=content_dedupe_against,
        )
        self._synthesized_message_ids = {
            message_id for message in self._synthesized_messages if (message_id := message.get("id"))
        }

    def observe(self, event: BaseEvent) -> None:
        """Fold one replayable AG-UI event into the latest snapshot state."""
        if isinstance(event, StateSnapshotEvent):
            state = make_json_safe(event.snapshot)
            if isinstance(state, dict):
                self.state = cast(dict[str, Any], state)
            return

        if isinstance(event, MessagesSnapshotEvent):
            self._emitted_messages = _event_messages_to_snapshot_dicts(list(event.messages))
            return

        if isinstance(event, RunFinishedEvent):
            outcome = getattr(event, "outcome", None)
            interrupt = (
                make_json_safe(getattr(outcome, "interrupts", None))
                if getattr(outcome, "type", None) == "interrupt"
                else None
            )
            if isinstance(interrupt, list):
                self.interrupt = [cast(dict[str, Any], item) for item in interrupt if isinstance(item, dict)]
            return

        if self._emitted_messages is not None:
            return

        if isinstance(event, TextMessageStartEvent):
            self._observe_text_start(event)
        elif isinstance(event, TextMessageContentEvent):
            self._observe_text_content(event)
        elif isinstance(event, TextMessageEndEvent):
            self._observe_text_end(event)
        elif isinstance(event, ToolCallStartEvent):
            self._observe_tool_call_start(event)
        elif isinstance(event, ToolCallArgsEvent):
            self._observe_tool_call_args(event)
        elif isinstance(event, ToolCallResultEvent):
            self._observe_tool_call_result(event)
        elif isinstance(event, ReasoningStartEvent):
            # A new reasoning block supersedes anything still open from the last one.
            self._begin_reasoning_block()
        elif isinstance(event, ReasoningMessageStartEvent):
            self._observe_reasoning_start(event)
        elif isinstance(event, ReasoningMessageContentEvent):
            self._observe_reasoning_content(event)
        elif isinstance(event, (ReasoningMessageEndEvent, ReasoningEndEvent)):
            self._observe_reasoning_end(event)
        elif isinstance(event, ReasoningEncryptedValueEvent):
            self._observe_reasoning_encrypted_value(event)

    def build(self) -> AGUIThreadSnapshot:
        """Return the replayable thread snapshot."""
        self._flush_open_reasoning_message()
        self._flush_open_text_message()
        messages = (
            self._emitted_messages if self._emitted_messages is not None else self._replayable_synthesized_messages()
        )
        persisted = _persistable_host_payload_history(messages)
        return AGUIThreadSnapshot(
            messages=_bound_host_payload_history(persisted),
            state=self.state,
            interrupt=self.interrupt,
        )

    def _observe_text_start(self, event: TextMessageStartEvent) -> None:
        self._flush_open_reasoning_message()
        if self._open_text_message is not None and self._open_text_message.get("id") != event.message_id:
            self._flush_open_text_message()
        self._open_text_message = {"id": event.message_id, "role": event.role, "content": ""}

    def _observe_text_content(self, event: TextMessageContentEvent) -> None:
        if self._open_text_message is None or self._open_text_message.get("id") != event.message_id:
            # Text arriving without a start event still opens a message, so it has to
            # close what is open the way `_observe_text_start` does. Without the
            # reasoning flush the reasoning outlives it and `build()` replays it after
            # text that streamed later; without the text flush a message already open
            # under a different id was overwritten and its content lost, which
            # concurrently scheduled executors can trigger by interleaving content
            # events.
            self._flush_open_reasoning_message()
            self._flush_open_text_message()
            self._open_text_message = {"id": event.message_id, "role": "assistant", "content": ""}
        self._open_text_message["content"] = f"{self._open_text_message.get('content', '')}{event.delta}"

    def _observe_text_end(self, event: TextMessageEndEvent) -> None:
        if self._open_text_message is None or self._open_text_message.get("id") != event.message_id:
            return
        self._flush_open_text_message()

    def _observe_tool_call_start(self, event: ToolCallStartEvent) -> None:
        self._flush_open_reasoning_message()
        parent_message_id = event.parent_message_id
        if (
            self._open_text_message is not None
            and parent_message_id is not None
            and self._open_text_message.get("id") == parent_message_id
            and self._open_text_message.get("content")
        ):
            self._open_text_message["id"] = generate_event_id()
        self._flush_open_text_message()
        if self._tool_call_message is None or (
            parent_message_id is not None and self._tool_call_message.get("id") != parent_message_id
        ):
            self._tool_call_message = {
                "id": parent_message_id or generate_event_id(),
                "role": "assistant",
                "tool_calls": [],
            }
            self._append_synthesized_message(self._tool_call_message)

        tool_call = {
            "id": event.tool_call_id,
            "type": "function",
            "function": {"name": event.tool_call_name, "arguments": ""},
        }
        cast(list[dict[str, Any]], self._tool_call_message["tool_calls"]).append(tool_call)
        self._tool_calls_by_id[event.tool_call_id] = tool_call

    def _observe_tool_call_args(self, event: ToolCallArgsEvent) -> None:
        tool_call = self._tool_calls_by_id.get(event.tool_call_id)
        if tool_call is None:
            return
        function_payload = cast(dict[str, Any], tool_call["function"])
        function_payload["arguments"] = f"{function_payload.get('arguments', '')}{event.delta}"

    def _observe_tool_call_result(self, event: ToolCallResultEvent) -> None:
        # `_observe_tool_call_start` closes open reasoning but the result path did not,
        # so reasoning that streamed before a result replayed after it.
        self._flush_open_reasoning_message()
        message: dict[str, Any] = {
            "id": event.message_id,
            "role": "tool",
            "toolCallId": event.tool_call_id,
            "content": event.content,
        }
        if getattr(event, _AGUI_MCP_TOOL_RESULT_KEY, False) is True:
            message[_AGUI_MCP_TOOL_RESULT_KEY] = True
            message[_AGUI_TOOL_RESULT_HOST_PAYLOAD_KEY] = getattr(
                event, _AGUI_TOOL_RESULT_HOST_PAYLOAD_KEY, event.content
            )
            message[_AGUI_TOOL_RESULT_MODEL_CONTENT_KEY] = getattr(
                event,
                _AGUI_TOOL_RESULT_MODEL_CONTENT_KEY,
                [{"type": "text", "text": "Tool result unavailable."}],
            )
        # Through the helper, not `_synthesized_messages.append`, so the id index this
        # branch relies on for collision detection stays in step.
        self._append_synthesized_message(message)
        # A result closes the current tool-call group; later tool calls start a new
        # assistant message so replayed transcripts keep results adjacent to their
        # tool_calls message, which provider APIs require.
        self._tool_call_message = None

    def _flush_open_text_message(self) -> None:
        if self._open_text_message is None:
            return
        if self._open_text_message.get("content"):
            # A text message resumed after an interleaved reasoning block reuses its
            # `message_id`, so flushing both fragments would put two messages under one
            # id. Re-id the later fragment the way `_observe_tool_call_start` re-ids a
            # split message, and only when a collision is real, so the common case
            # keeps the id it streamed under.
            if self._has_synthesized_message_id(self._open_text_message.get("id")):
                self._open_text_message["id"] = generate_event_id()
            self._append_synthesized_message(self._open_text_message)
            # Text between tool calls closes the current tool-call group as well.
            self._tool_call_message = None
        self._open_text_message = None

    def _append_synthesized_message(self, message: dict[str, Any]) -> None:
        """Append a replayable message, keeping the id index in step.

        Every append goes through here so ``_has_synthesized_message_id`` can stay a set
        lookup. Scanning the accumulated list on each flush instead made snapshot
        building quadratic in message count -- about 8us per message at any length
        before, rising to 124us per message by 4000 messages.
        """
        self._synthesized_messages.append(message)
        message_id = message.get("id")
        if message_id:
            self._synthesized_message_ids.add(message_id)

    def _has_synthesized_message_id(self, message_id: Any) -> bool:
        """Whether a message already replays under *message_id*.

        A falsy id never collides: it would otherwise match every message that carries
        no id of its own.
        """
        return bool(message_id) and message_id in self._synthesized_message_ids

    def _begin_reasoning_block(self) -> None:
        """Close whatever is open so a reasoning block replays where it streamed.

        ``_observe_text_start`` and ``_observe_tool_call_start`` already flush open
        reasoning, but nothing flushed open text, so an ``output`` event followed by a
        later ``intermediate`` event left both open and let ``build()``'s flush order
        decide the sequence -- reversing what streamed. Flushing here keeps the two
        slots peers, so they can never both be open and that order cannot matter.
        """
        self._flush_open_reasoning_message()
        self._flush_open_text_message()

    def _observe_reasoning_start(self, event: ReasoningMessageStartEvent) -> None:
        if self._open_reasoning_message is not None and self._open_reasoning_message.get("id") == event.message_id:
            # A repeated start for the block already open is a no-op: reopening it would
            # discard the deltas already folded in, and flushing first would replay two
            # messages under one id.
            return
        self._begin_reasoning_block()
        self._open_reasoning_message = {"id": event.message_id, "role": "reasoning", "content": ""}

    def _observe_reasoning_content(self, event: ReasoningMessageContentEvent) -> None:
        if self._open_reasoning_message is None or self._open_reasoning_message.get("id") != event.message_id:
            self._begin_reasoning_block()
            self._open_reasoning_message = {"id": event.message_id, "role": "reasoning", "content": ""}
        self._open_reasoning_message["content"] = f"{self._open_reasoning_message.get('content', '')}{event.delta}"

    def _observe_reasoning_end(self, event: ReasoningMessageEndEvent | ReasoningEndEvent) -> None:
        if self._open_reasoning_message is None or self._open_reasoning_message.get("id") != event.message_id:
            return
        if isinstance(event, ReasoningMessageEndEvent):
            # REASONING_MESSAGE_END closes the message, not the block, and an
            # encrypted value is block-scoped so it legitimately trails it -- that is
            # the order `_emit_text_reasoning` produces without a flow. Keep the
            # message open so protected-data-only reasoning still has somewhere to
            # land; REASONING_END, the next block, or build() finalizes it.
            return
        self._flush_open_reasoning_message()

    def _observe_reasoning_encrypted_value(self, event: ReasoningEncryptedValueEvent) -> None:
        # Only message-scoped encrypted values belong on a reasoning message; the
        # protocol also uses this event for other subtypes.
        if event.subtype != "message":
            return
        if self._open_reasoning_message is not None and self._open_reasoning_message.get("id") == event.entity_id:
            self._open_reasoning_message["encryptedValue"] = event.encrypted_value
            return
        # Intervening text or tool output can flush the message before its encrypted
        # value arrives; attach it to the message we already synthesized.
        for message in reversed(self._synthesized_messages):
            if message.get("role") == "reasoning" and message.get("id") == event.entity_id:
                message["encryptedValue"] = event.encrypted_value
                return

    def _flush_open_reasoning_message(self) -> None:
        if self._open_reasoning_message is None:
            return
        message = self._open_reasoning_message
        self._open_reasoning_message = None
        # An encrypted-value-only block carries no display text but still has to
        # survive hydration, so it counts as content worth keeping.
        self._append_synthesized_message(message)
        if not (message.get("content") or message.get("encryptedValue")):
            # A block whose only payload is protected data emits no content event, so an
            # empty message here may still be waiting for its encrypted value. Measured
            # on a live fan-out workflow: with a flow the value arrives between
            # REASONING_MESSAGE_START and REASONING_MESSAGE_END, so output interleaved by
            # a concurrent executor can flush this message before it lands; without a
            # flow `_emit_text_reasoning` emits REASONING_MESSAGE_END first, widening the
            # same window. Keep it addressable in the position it streamed rather than
            # dropping it -- attaching the value on arrival instead would replay the
            # reasoning after the output that flushed it. `build()` leaves it out of the
            # snapshot while nothing has claimed it.
            self._provisional_reasoning_messages.append(message)

    def _replayable_synthesized_messages(self) -> list[dict[str, Any]]:
        """Synthesized messages without reasoning shells that nothing ever claimed.

        Filters rather than deletes so ``build()`` stays a projection of accumulated
        state. The single caller builds once per run, so that is not observable today; it
        keeps a shell excluded from one snapshot addressable afterwards, which is the
        behaviour to want if the builder is ever driven incrementally.
        """
        # Compare by identity: a caller-supplied message from `raw_messages` may share
        # an id with one we synthesized, and must not be filtered out with it.
        unclaimed = {
            id(message)
            for message in self._provisional_reasoning_messages
            if not (message.get("content") or message.get("encryptedValue"))
        }
        if not unclaimed:
            return self._synthesized_messages
        return [message for message in self._synthesized_messages if id(message) not in unclaimed]


class AgentFrameworkWorkflow:
    """Base AG-UI workflow wrapper.

    Can wrap a native ``Workflow`` or be subclassed for custom ``run`` behavior.
    """

    def __init__(
        self,
        workflow: Workflow | None = None,
        *,
        workflow_factory: WorkflowFactory | None = None,
        name: str | None = None,
        description: str | None = None,
        snapshot_store: AGUIThreadSnapshotStore | None = None,
        checkpoint_storage: CheckpointStorage | None = None,
    ) -> None:
        """Initialize the AG-UI workflow wrapper.

        Args:
            workflow: Optional workflow instance to expose. One instance serves every request, so its executors keep
                their state across callers. When requests carry an authorization scope, a workflow that holds
                ``AgentExecutor`` instances serves only the first scope that runs it; a run in another scope ends
                with a ``WORKFLOW_SCOPE_CONFLICT`` ``RUN_ERROR``.
            workflow_factory: Optional factory for thread-scoped workflow instances. Build a new workflow, including
                new ``AgentExecutor`` and ``AgentSession`` instances, on every call. Each authorization scope and
                thread then keeps its own executor sessions. The factory receives only the thread id and runs once
                for each scope and thread. Start every session with fresh state, and do not restore session state
                that is keyed by the thread id alone. Use ``checkpoint_storage`` to continue a conversation.
            name: Optional workflow name.
            description: Optional workflow description.
            snapshot_store: Optional AG-UI Thread Snapshot store. Snapshot persistence remains inactive unless
                endpoint setup also provides an explicit Snapshot Scope resolver.
            checkpoint_storage: Optional workflow checkpoint storage. When provided, each run
                creates a checkpoint at the end of every superstep (matching
                ``agent_framework.Workflow.run(checkpoint_storage=...)``), and a run may resume
                from a persisted checkpoint by supplying its id in the AG-UI forwarded props
                (``forwarded_props: {"checkpoint_id": ...}``). Required for checkpoint resume.
        """
        if workflow is not None and workflow_factory is not None:
            raise ValueError("Pass either workflow= or workflow_factory=, not both.")

        self.workflow = workflow
        self._workflow_factory = workflow_factory
        # Cache keyed by (snapshot_scope, thread_id): the Snapshot Scope is the
        # authorization boundary for both snapshots and in-memory workflow_factory
        # instances, so the same thread id under different scopes must never share
        # mutable workflow state.
        self._workflow_by_thread: dict[tuple[str | None, str], Workflow] = {}
        self.name = name if name is not None else getattr(workflow, "name", "workflow")
        self.description = description if description is not None else getattr(workflow, "description", "")
        self.snapshot_store = snapshot_store
        self.checkpoint_storage = checkpoint_storage

    @staticmethod
    def _supplied_thread_id_from_input(input_data: dict[str, Any]) -> str | None:
        """Return the client-supplied thread id, treating an empty value as omitted."""
        thread_id = input_data.get("thread_id") or input_data.get("threadId")
        return str(thread_id) if thread_id else None

    @staticmethod
    def _thread_id_from_input(input_data: dict[str, Any]) -> str:
        """Resolve a stable thread id from AG-UI input payload."""
        return AgentFrameworkWorkflow._supplied_thread_id_from_input(input_data) or str(uuid.uuid4())

    def _resolve_workflow(self, thread_id: str, snapshot_scope: str | None = None) -> Workflow:
        """Get the workflow instance for the current run."""
        if self.workflow is not None:
            return self.workflow

        if self._workflow_factory is None:
            raise NotImplementedError("No workflow is attached. Override run or pass workflow=/workflow_factory=.")

        cache_key = (snapshot_scope, thread_id)
        workflow = self._workflow_by_thread.get(cache_key)
        if workflow is None:
            workflow = self._workflow_factory(thread_id)
            if not isinstance(workflow, Workflow):
                raise TypeError("workflow_factory must return a Workflow instance.")
            self._workflow_by_thread[cache_key] = workflow
        return workflow

    def clear_thread_workflow(self, thread_id: str, snapshot_scope: str | None = None) -> None:
        """Drop cached workflow instances for a thread, optionally limited to one Snapshot Scope."""
        if snapshot_scope is not None:
            self._workflow_by_thread.pop((snapshot_scope, thread_id), None)
            return
        for key in [key for key in self._workflow_by_thread if key[1] == thread_id]:
            del self._workflow_by_thread[key]

    def clear_workflow_cache(self) -> None:
        """Drop all cached thread workflow instances."""
        self._workflow_by_thread.clear()

    async def run(self, input_data: dict[str, Any]) -> AsyncGenerator[BaseEvent]:
        """Run the wrapped workflow and yield AG-UI events.

        Subclasses may override this to provide custom AG-UI streams.

        When ``checkpoint_storage`` is configured on this wrapper, the underlying core
        workflow creates a checkpoint at the end of each superstep, and a run may resume
        from a persisted checkpoint by supplying its id in the AG-UI forwarded props
        (``forwarded_props: {"checkpoint_id": ...}``), which restores the persisted
        workflow state instead of starting a fresh turn.

        Resume also works when storage lives only on the resolved workflow
        (``WorkflowBuilder(checkpoint_storage=...)``) and this wrapper / endpoint omits
        ``checkpoint_storage``, so emitted pause ids remain round-trippable for hosts that
        expose the workflow through ``AgentFrameworkWorkflow`` or
        ``add_agent_framework_fastapi_endpoint`` without duplicating storage configuration.

        Note:
            Checkpointing (the ``agent_framework`` workflow checkpoint mechanism) is
            independent from AG-UI Thread Snapshot persistence (``snapshot_store``).
            The two can be used together, but they persist different things: snapshots
            capture replayable protocol output for a thread, while checkpoints capture
            executor/runtime state for resumable execution.
        """
        mark_feature_used(FeatureIndex.AG_UI)
        thread_id = self._thread_id_from_input(input_data)
        run_id = str(input_data.get("run_id") or input_data.get("runId") or uuid.uuid4())
        snapshot_scope = cast(str | None, input_data.get(_SNAPSHOT_SCOPE_INPUT_KEY))
        raw_messages = list(cast(list[dict[str, Any]], input_data.get("messages", []) or []))
        # Preserve the client-supplied transcript for content-only dedupe of HITL
        # resume turns. Stored history is not a confirmed client-replay overlap.
        resume_payload = _extract_resume_payload(input_data)
        snapshot_session = await ThreadSnapshotSession.open(
            store=self.snapshot_store,
            scope=snapshot_scope,
            thread_id=thread_id,
        )
        stored_snapshot = snapshot_session.stored

        checkpoint_id = _checkpoint_id_from_input(input_data)

        supplied_thread_id = self._supplied_thread_id_from_input(input_data)
        request_owner = (snapshot_scope, supplied_thread_id)
        # Live interrupts bind to the resolved thread id, including a generated one that RUN_STARTED reports, so a
        # continuation must echo it. Checkpoint ownership keeps binding only client-supplied ids and records a
        # generated id as an alias, which keeps legacy id-less checkpoint restores working.
        live_owner = (snapshot_scope, thread_id)
        resume_interrupt_ids = {
            str(interrupt["id"])
            for interrupt in _normalize_resume_interrupts(resume_payload)
            if interrupt.get("id") is not None
        }
        if (
            self.workflow is None
            and checkpoint_id is None
            and supplied_thread_id is None
            and (resume_interrupt_ids or _message_response_ids(raw_messages))
        ):
            # A factory run that omits threadId reports a new generated id, so nothing can be pending on it and a
            # resume entry, tool result, or approval response cannot continue anything.
            yield RunStartedEvent(run_id=run_id, thread_id=thread_id)
            yield RunErrorEvent(
                message="No pending interrupt found for this AG-UI thread.",
                code="WORKFLOW_RESUME_NOT_FOUND",
            )
            return
        workflow = self._resolve_workflow(thread_id, snapshot_scope)
        checkpoint_storage = self.checkpoint_storage or _workflow_checkpoint_storage(workflow)
        owned_checkpoint_storage = (
            _OwnedWorkflowCheckpointStorage(
                checkpoint_storage,
                request_owner,
                generated_thread_id=thread_id if supplied_thread_id is None else None,
            )
            if checkpoint_storage is not None
            else None
        )
        if checkpoint_id is not None and checkpoint_storage is None:
            raise ValueError(
                "Resuming from a checkpoint requires checkpoint_storage to be configured on "
                "AgentFrameworkWorkflow (or the AG-UI endpoint), or WorkflowBuilder "
                "checkpoint storage on the workflow instance."
            )
        live_pending_events = await _pending_request_events(workflow)
        if checkpoint_id is None:
            for request_event in live_pending_events.values():
                owner = getattr(request_event, _REQUEST_OWNER_ATTRIBUTE, None)
                if owner != live_owner and (owner is not None or request_owner != (None, None)):
                    yield RunStartedEvent(run_id=run_id, thread_id=thread_id)
                    yield RunErrorEvent(
                        message="No pending interrupt found for this AG-UI thread.",
                        code="WORKFLOW_RESUME_NOT_FOUND",
                    )
                    return
        if checkpoint_id is not None:
            try:
                if owned_checkpoint_storage is None:
                    raise LookupError(f"checkpoint '{checkpoint_id}' was not found")
                checkpoint = await owned_checkpoint_storage.load(checkpoint_id)
            except PermissionError:
                yield RunStartedEvent(run_id=run_id, thread_id=thread_id)
                yield RunErrorEvent(
                    message=f"No pending interrupt found for checkpointId '{checkpoint_id}'.",
                    code="WORKFLOW_RESUME_NOT_FOUND",
                )
                return
            except Exception as exc:
                yield RunStartedEvent(run_id=run_id, thread_id=thread_id)
                yield RunErrorEvent(
                    message=f"Could not load workflow checkpoint '{checkpoint_id}': {exc}",
                    code="WORKFLOW_CHECKPOINT_LOAD_FAILED",
                )
                return
        effective_pending_events = live_pending_events
        # Resolve persisted requests for response validation, but let a pure cold
        # restore reach the core so it can re-emit its pending interrupt cards.
        if checkpoint_id is not None and resume_payload is not None:
            effective_pending_events = dict(checkpoint.pending_request_info_events or {})
        if checkpoint_id is None:
            for interrupt_id in resume_interrupt_ids:
                request_event = live_pending_events.get(interrupt_id)
                owner = getattr(request_event, _REQUEST_OWNER_ATTRIBUTE, None)
                if owner != live_owner and (owner is not None or request_owner != (None, None)):
                    yield RunStartedEvent(run_id=run_id, thread_id=thread_id)
                    yield RunErrorEvent(
                        message=f"No pending interrupt found for resume interruptId '{interrupt_id}'.",
                        code="WORKFLOW_RESUME_NOT_FOUND",
                    )
                    return

        # A checkpoint resume legitimately carries no new messages; it must reach the
        # core workflow's restore path rather than replaying a stored thread snapshot.
        if _is_snapshot_hydration_request(
            input_data,
            snapshot_enabled=snapshot_session.enabled,
            supports_checkpoint_resume=True,
        ):
            async for event in snapshot_session.hydrate_events(run_id=run_id):
                yield event
            return

        # A replay above starts no workflow, so only a run that reaches the executors decides who owns them.
        unsupported_tools = workflow_agent_tools(workflow)
        if unsupported_tools:
            logger.error(workflow_agent_tool_error(self.name, unsupported_tools))
            yield RunStartedEvent(run_id=run_id, thread_id=thread_id)
            yield RunErrorEvent(message=WORKFLOW_AGENT_TOOL_MESSAGE, code=WORKFLOW_AGENT_TOOL_CODE)
            return
        if not claim_agent_executors(workflow, snapshot_scope):
            logger.error(SCOPE_CONFLICT_LOG_MESSAGE, self.name)
            yield RunStartedEvent(run_id=run_id, thread_id=thread_id)
            yield RunErrorEvent(message=SCOPE_CONFLICT_MESSAGE, code=SCOPE_CONFLICT_CODE)
            return

        builder_seed_messages = raw_messages
        if snapshot_session.enabled:
            stored_messages = stored_snapshot.messages if stored_snapshot is not None else []
            stored_interrupt = stored_snapshot.interrupt if stored_snapshot is not None else None
            if raw_messages:
                # Resume dispatch needs only new input, but it must verify the same input the snapshot will keep.
                builder_seed_messages = (
                    _reconstruct_messages_from_thread_snapshot(
                        stored_messages=stored_messages,
                        incoming_messages=raw_messages,
                        stored_interrupt=stored_interrupt,
                    )
                    if stored_messages
                    else _filter_untrusted_suffix(
                        raw_messages,
                        stored_messages=stored_messages,
                        stored_interrupt=stored_interrupt,
                    )
                )
                input_data = {
                    **input_data,
                    "messages": builder_seed_messages
                    if resume_payload is None
                    else builder_seed_messages[len(stored_messages) :],
                }
            elif resume_payload is not None or checkpoint_id is not None:
                builder_seed_messages = snapshot_session.resume_seeded_messages(raw_messages)

        effective_state = snapshot_session.effective_state(
            request_state=input_data.get("state"),
            deferred_defaults=cast(dict[str, Any] | None, input_data.get(_DEFAULT_STATE_INPUT_KEY)),
        )
        if effective_state:
            input_data["state"] = effective_state

        run_checkpoint_storage = owned_checkpoint_storage
        snapshot_builder = _WorkflowSnapshotBuilder(builder_seed_messages) if snapshot_session.enabled else None

        def append_conversational_responses(values: list[Any]) -> None:
            # Execution owns response validation and approval classification. Project only
            # validated conversational values from its effective live/checkpoint requests.
            if snapshot_builder is None or resume_payload is None:
                return
            hitl_messages = [message for value in values for message in _snapshot_messages_from_resume_value(value)]
            current_turn_client_messages = _current_turn_client_messages(
                stored_snapshot.messages if stored_snapshot is not None else [],
                cast(list[dict[str, Any]], input_data.get("messages") or []),
            )
            snapshot_builder.append_resume_messages(
                hitl_messages,
                content_dedupe_against=agui_messages_to_snapshot_format(current_turn_client_messages),
            )

        if snapshot_builder is not None and effective_state:
            # Seed builder state so a run that emits no StateSnapshotEvent still
            # persists the latest known Shared State instead of dropping it.
            state_snapshot = make_json_safe(effective_state)
            if isinstance(state_snapshot, dict):
                snapshot_builder.state = cast(dict[str, Any], state_snapshot)
        checkpoint_pending_ids = (
            set(checkpoint.pending_request_info_events or {}) if checkpoint_id is not None else set()
        )
        run_error_emitted = False
        async for event in run_workflow_stream(
            input_data,
            workflow,
            checkpoint_storage=run_checkpoint_storage,
            checkpoint_id=checkpoint_id,
            pending_request_events=effective_pending_events,
            on_conversational_responses=append_conversational_responses,
            resolved_thread_id=thread_id,
        ):
            if snapshot_builder is not None:
                snapshot_builder.observe(event)
            if isinstance(event, ToolCallStartEvent) and event.tool_call_name == "request_info":
                interrupt_id = str(event.tool_call_id)
                pending_event = (await _pending_request_events(workflow)).get(interrupt_id)
                if pending_event is not None and (
                    getattr(pending_event, _REQUEST_OWNER_ATTRIBUTE, None) is None
                    or interrupt_id in checkpoint_pending_ids
                ):
                    setattr(pending_event, _REQUEST_OWNER_ATTRIBUTE, live_owner)
            if isinstance(event, RunErrorEvent):
                run_error_emitted = True
                if getattr(event, "code", None) == "WORKFLOW_RESUME_CANCELLED":
                    await snapshot_session.clear_interrupts(
                        interrupt_ids=_cancelled_resume_interrupt_ids(resume_payload)
                    )
            yield event

        if snapshot_builder is not None and not run_error_emitted:
            # RUN_FINISHED has already been yielded; the session swallows store
            # failures so they never surface as a second terminal RUN_ERROR event.
            built = snapshot_builder.build()
            await snapshot_session.save(
                messages=built.messages,
                state=built.state,
                interrupt=built.interrupt,
                session_state=built.session_state,
            )
