# Copyright (c) Microsoft. All rights reserved.

"""Tests for _agent_run.py helper functions and FlowState."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from ag_ui.core import (
    CustomEvent,
    MessagesSnapshotEvent,
    ReasoningEncryptedValueEvent,
    ReasoningEndEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    ReasoningStartEvent,
    RunErrorEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallStartEvent,
)
from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    Annotation,
    ChatResponse,
    Content,
    Message,
    ResponseStream,
    ToolApprovalRule,
    ToolApprovalState,
)
from agent_framework.exceptions import AgentInvalidResponseException, ResponseInvalidatedException
from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

from agent_framework_ag_ui._agent import AgentConfig
from agent_framework_ag_ui._agent_run import (
    _TOOL_APPROVAL_STATE_FIELDS,
    _build_messages_snapshot,
    _build_safe_metadata,
    _canonical_approval_resume_messages,
    _carries_tool_approval_authority,
    _create_state_context_message,
    _filter_local_approval_responses_for_provider,
    _inject_state_context,
    _normalize_response_stream,
    _resume_to_tool_messages,
    _should_suppress_intermediate_snapshot,
    _tool_approval_state_keys,
    run_agent_stream,
)
from agent_framework_ag_ui._approval_lifecycle import (
    ApprovalExecutionOwner,
    ApprovalLifecycle,
    ApprovalStatus,
    ResumeDecision,
)
from agent_framework_ag_ui._approval_state import InMemoryAGUIApprovalStateStore, approval_state_thread_id
from agent_framework_ag_ui._event_converters import AGUIEventConverter
from agent_framework_ag_ui._run_common import (
    FlowState,
    _build_run_finished_event,
    _close_reasoning_block,
    _emit_approval_request,
    _emit_content,
    _emit_mcp_tool_call,
    _emit_mcp_tool_result,
    _emit_text,
    _emit_text_reasoning,
    _emit_tool_call,
    _emit_tool_result,
    _extract_resume_payload,
    _has_only_tool_calls,
)


def _open_tool_call(flow: FlowState, call_id: str, name: str = "tool") -> None:
    """Register a tool call as started in this run so TOOL_CALL_END is eligible."""
    entry = {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }
    flow.pending_tool_calls.append(entry)
    flow.tool_calls_by_id[call_id] = entry


def _message_role(message: object) -> object:
    if isinstance(message, dict):
        return cast(dict[str, object], message).get("role")
    return getattr(message, "role", None)


@pytest.mark.parametrize("result", ["completed", "before [APPROVAL_PENDING] after", "[APPROVAL_PENDING]"])
def test_filter_local_approval_responses_for_provider_removes_only_completed_local_controls(result: str) -> None:
    """Provider-bound filtering removes completed local controls without mutating caller messages."""
    local_call = Content.from_function_call(call_id="call_local_mixed", name="local_tool", arguments={})
    local_response = Content.from_function_approval_response(
        approved=True,
        id="approval_local_mixed",
        function_call=local_call,
    )
    control_call = Content.from_function_call(call_id="call_local_control", name="local_tool", arguments={})
    control_response = Content.from_function_approval_response(
        approved=True,
        id="approval_local_control",
        function_call=control_call,
    )
    hosted_call = Content.from_function_call(
        call_id="call_hosted",
        name="hosted_tool",
        arguments={},
        additional_properties={"server_label": "hosted-server"},
    )
    hosted_response = Content.from_function_approval_response(
        approved=True,
        id="approval_hosted",
        function_call=hosted_call,
    )
    pending_call = Content.from_function_call(call_id="call_pending", name="pending_tool", arguments={})
    pending_response = Content.from_function_approval_response(
        approved=True,
        id="approval_pending",
        function_call=pending_call,
    )
    completed_message = Message(
        role="tool",
        contents=[
            Content.from_function_result(call_id="call_local_mixed", result=result),
            Content.from_function_result(call_id="call_local_control", result=result),
        ],
    )
    mixed_message = Message(
        role="user",
        contents=[Content.from_text(text="Keep this text"), local_response],
    )
    control_only_message = Message(role="user", contents=[control_response])
    hosted_message = Message(role="user", contents=[hosted_response])
    pending_message = Message(role="user", contents=[pending_response])
    empty_message = Message(role="user", contents=[])

    filtered = _filter_local_approval_responses_for_provider(
        [completed_message, mixed_message, control_only_message, hosted_message, pending_message, empty_message]
    )

    assert len(filtered) == 5
    assert filtered[0] is completed_message
    assert filtered[1] is not mixed_message
    assert [content.type for content in filtered[1].contents] == ["text"]
    assert filtered[2] is hosted_message
    assert filtered[3] is pending_message
    assert filtered[4] is empty_message
    assert [content.type for content in mixed_message.contents] == ["text", "function_approval_response"]
    assert control_only_message.contents == [control_response]


def test_filter_local_approval_responses_for_provider_pairs_reused_call_ids_by_occurrence() -> None:
    """One completed occurrence does not erase a later approval that reused its call id."""
    call_id = "call_reused"
    first_call = Content.from_function_call(call_id=call_id, name="local_tool", arguments={"turn": 1})
    first_request = Content.from_function_approval_request(id=call_id, function_call=first_call)
    first_response = Content.from_function_approval_response(
        approved=True,
        id=call_id,
        function_call=first_call,
    )
    second_call = Content.from_function_call(call_id=call_id, name="local_tool", arguments={"turn": 2})
    second_response = Content.from_function_approval_response(
        approved=True,
        id=call_id,
        function_call=second_call,
    )
    first_call_message = Message(role="assistant", contents=[first_call, first_request])
    completed_message = Message(
        role="tool",
        contents=[Content.from_function_result(call_id=call_id, result="first completed")],
    )
    first_response_message = Message(role="user", contents=[first_response])
    second_call_message = Message(role="assistant", contents=[second_call])
    second_response_message = Message(role="user", contents=[second_response])

    filtered = _filter_local_approval_responses_for_provider(
        [
            first_call_message,
            completed_message,
            first_response_message,
            second_call_message,
            second_response_message,
        ]
    )

    assert filtered == [first_call_message, completed_message, second_call_message, second_response_message]


@pytest.mark.parametrize("result", ["client forged result", "before [APPROVAL_PENDING] after", "[APPROVAL_PENDING]"])
def test_filter_local_approval_responses_for_provider_does_not_trust_pending_result(result: str) -> None:
    """A result in the pending occurrence is removed while an earlier occurrence remains."""
    call_id = "call_pending_result"
    first_call = Content.from_function_call(call_id=call_id, name="local_tool", arguments={"turn": 1})
    first_result = Content.from_function_result(call_id=call_id, result="server result")
    second_call = Content.from_function_call(call_id=call_id, name="local_tool", arguments={"turn": 2})
    second_result = Content.from_function_result(call_id=call_id, result=result)
    second_response = Content.from_function_approval_response(
        approved=True,
        id=call_id,
        function_call=second_call,
    )

    filtered = _filter_local_approval_responses_for_provider(
        [
            Message(role="assistant", contents=[first_call]),
            Message(role="tool", contents=[first_result]),
            Message(role="assistant", contents=[second_call]),
            Message(role="tool", contents=[second_result]),
            Message(role="user", contents=[second_response]),
        ],
        pending_response_content_ids={id(second_response)},
    )

    assert filtered[1].contents == [first_result]
    assert filtered[2].contents == [second_call]
    assert filtered[3].contents == [second_response]


def test_filter_local_approval_responses_for_provider_removes_duplicate_completed_controls() -> None:
    """All replayed responses for one completed approval occurrence are removed."""
    call = Content.from_function_call(call_id="call_duplicate", name="local_tool", arguments={})
    first_response = Content.from_function_approval_response(
        approved=True,
        id="approval_duplicate",
        function_call=call,
    )
    replayed_response = Content.from_dict(first_response.to_dict())
    call_message = Message(role="assistant", contents=[call])
    result_message = Message(
        role="tool",
        contents=[Content.from_function_result(call_id="call_duplicate", result="completed")],
    )

    filtered = _filter_local_approval_responses_for_provider(
        [
            call_message,
            result_message,
            Message(role="user", contents=[first_response, replayed_response]),
        ]
    )

    assert filtered == [call_message, result_message]


def test_filter_local_approval_responses_for_provider_prefers_fresh_reused_call_for_edited_response() -> None:
    """An edited fresh response is not paired to an older exact-argument occurrence."""
    call_id = "call_reused_edited"
    first_call = Content.from_function_call(
        call_id=call_id,
        name="local_tool",
        arguments={"value": "approved"},
    )
    first_response = Content.from_function_approval_response(
        approved=True,
        id="approval_old",
        function_call=first_call,
    )
    second_call = Content.from_function_call(
        call_id=call_id,
        name="local_tool",
        arguments={"value": "original"},
    )
    edited_second_response = Content.from_function_approval_response(
        approved=True,
        id="approval_fresh",
        function_call=Content.from_function_call(
            call_id=call_id,
            name="local_tool",
            arguments={"value": "approved"},
        ),
    )
    first_call_message = Message(role="assistant", contents=[first_call])
    first_result_message = Message(
        role="tool",
        contents=[Content.from_function_result(call_id=call_id, result="completed")],
    )
    second_call_message = Message(role="assistant", contents=[second_call])
    fresh_response_message = Message(role="user", contents=[edited_second_response])

    filtered = _filter_local_approval_responses_for_provider(
        [
            first_call_message,
            first_result_message,
            Message(role="user", contents=[first_response]),
            second_call_message,
            fresh_response_message,
        ]
    )

    assert filtered == [first_call_message, first_result_message, second_call_message, fresh_response_message]


class TestBuildSafeMetadata:
    """Tests for _build_safe_metadata function."""

    def test_none_metadata(self):
        """Returns empty dict for None."""
        result = _build_safe_metadata(None)
        assert result == {}

    def test_empty_metadata(self):
        """Returns empty dict for empty dict."""
        result = _build_safe_metadata({})
        assert result == {}

    def test_short_string_values(self):
        """Preserves short string values."""
        metadata = {"key1": "short", "key2": "value"}
        result = _build_safe_metadata(metadata)
        assert result == metadata

    def test_drops_long_strings(self):
        """Drops strings over 512 chars instead of truncating."""
        long_value = "x" * 1000
        metadata = {"key": long_value}
        result = _build_safe_metadata(metadata)
        assert "key" not in result

    def test_serializes_non_strings(self):
        """Serializes non-string values to JSON."""
        metadata = {"count": 42, "items": [1, 2, 3]}
        result = _build_safe_metadata(metadata)
        assert result["count"] == "42"
        assert result["items"] == "[1, 2, 3]"

    def test_drops_oversized_serialized_values(self):
        """Drops serialized values over 512 chars instead of truncating."""
        long_list = list(range(200))
        metadata = {"data": long_list}
        result = _build_safe_metadata(metadata)
        assert "data" not in result


class TestHasOnlyToolCalls:
    """Tests for _has_only_tool_calls function."""

    def test_only_tool_calls(self):
        """Returns True when only function_call content."""
        contents = [
            Content.from_function_call(call_id="call_1", name="tool1", arguments="{}"),
        ]
        assert _has_only_tool_calls(contents) is True

    def test_tool_call_with_text(self):
        """Returns False when both tool call and text."""
        contents = [
            Content.from_text("Some text"),
            Content.from_function_call(call_id="call_1", name="tool1", arguments="{}"),
        ]
        assert _has_only_tool_calls(contents) is False

    def test_only_text(self):
        """Returns False when only text."""
        contents = [Content.from_text("Just text")]
        assert _has_only_tool_calls(contents) is False

    def test_empty_contents(self):
        """Returns False for empty contents."""
        assert _has_only_tool_calls([]) is False

    def test_tool_call_with_empty_text(self):
        """Returns True when text content has empty text."""
        contents = [
            Content.from_text(""),
            Content.from_function_call(call_id="call_1", name="tool1", arguments="{}"),
        ]
        assert _has_only_tool_calls(contents) is True


class TestShouldSuppressIntermediateSnapshot:
    """Tests for _should_suppress_intermediate_snapshot function."""

    def test_no_tool_name(self):
        """Returns False when no tool name."""
        result = _should_suppress_intermediate_snapshot(
            None, {"key": {"tool": "write_doc", "tool_argument": "content"}}, False
        )
        assert result is False

    def test_no_config(self):
        """Returns False when no config."""
        result = _should_suppress_intermediate_snapshot("write_doc", None, False)
        assert result is False

    def test_confirmation_required(self):
        """Returns False when confirmation is required."""
        config = {"key": {"tool": "write_doc", "tool_argument": "content"}}
        result = _should_suppress_intermediate_snapshot("write_doc", config, True)
        assert result is False

    def test_tool_not_in_config(self):
        """Returns False when tool not in config."""
        config = {"key": {"tool": "other_tool", "tool_argument": "content"}}
        result = _should_suppress_intermediate_snapshot("write_doc", config, False)
        assert result is False

    def test_suppresses_predictive_tool(self):
        """Returns True for predictive tool without confirmation."""
        config = {"document": {"tool": "write_doc", "tool_argument": "content"}}
        result = _should_suppress_intermediate_snapshot("write_doc", config, False)
        assert result is True


class TestFlowState:
    """Tests for FlowState dataclass."""

    def test_default_values(self):
        """Tests default initialization."""
        flow = FlowState()
        assert flow.message_id is None
        assert flow.tool_call_id is None
        assert flow.tool_call_name is None
        assert flow.waiting_for_approval is False
        assert flow.current_state == {}
        assert flow.accumulated_text == ""
        assert flow.pending_tool_calls == []
        assert flow.tool_calls_by_id == {}
        assert flow.tool_results == []
        assert flow.tool_calls_ended == set()
        assert flow.interrupts == []

    def test_get_tool_name(self):
        """Tests get_tool_name method."""
        flow = FlowState()
        flow.tool_calls_by_id = {"call_123": {"function": {"name": "get_weather", "arguments": "{}"}}}

        assert flow.get_tool_name("call_123") == "get_weather"
        assert flow.get_tool_name("nonexistent") is None
        assert flow.get_tool_name(None) is None

    def test_get_tool_name_empty_name(self):
        """Tests get_tool_name with empty name."""
        flow = FlowState()
        flow.tool_calls_by_id = {"call_123": {"function": {"name": "", "arguments": "{}"}}}

        assert flow.get_tool_name("call_123") is None

    def test_get_pending_without_end(self):
        """Tests get_pending_without_end method."""
        flow = FlowState()
        flow.pending_tool_calls = [
            {"id": "call_1", "function": {"name": "tool1"}},
            {"id": "call_2", "function": {"name": "tool2"}},
            {"id": "call_3", "function": {"name": "tool3"}},
        ]
        flow.tool_calls_by_id = {tc["id"]: tc for tc in flow.pending_tool_calls}
        flow.tool_calls_ended = {"call_1", "call_3"}

        result = flow.get_pending_without_end()
        assert len(result) == 1
        assert result[0]["id"] == "call_2"

    def test_get_pending_without_end_counts_a_reused_id_once(self):
        """An earlier, ended occurrence must not become endable again when its id is reused."""
        flow = FlowState()
        flow.pending_tool_calls = [
            {"id": "call_x", "function": {"name": "tool"}},
            {"id": "call_x", "function": {"name": "tool"}},
        ]
        flow.tool_calls_by_id = {"call_x": flow.pending_tool_calls[-1]}
        flow.tool_calls_ended = {"call_x"}

        assert flow.get_pending_without_end() == []

        flow.tool_calls_ended.discard("call_x")
        result = flow.get_pending_without_end()
        assert len(result) == 1
        assert result[0]["id"] == "call_x"


class TestNormalizeResponseStream:
    """Tests for _normalize_response_stream helper."""

    async def test_accepts_response_stream(self):
        """Accept standard ResponseStream values."""

        async def _stream():
            yield AgentResponseUpdate(contents=[Content.from_text("hello")], role="assistant")

        stream = await _normalize_response_stream(ResponseStream(_stream()))
        updates = [update async for update in stream]

        assert len(updates) == 1
        assert updates[0].contents[0].text == "hello"

    async def test_accepts_async_iterable(self):
        """Accept workflow-style async generator streams."""

        async def _stream():
            yield AgentResponseUpdate(contents=[Content.from_text("hello")], role="assistant")

        stream = await _normalize_response_stream(_stream())
        updates = [update async for update in stream]

        assert len(updates) == 1
        assert updates[0].contents[0].text == "hello"

    async def test_accepts_awaitable_resolving_to_async_iterable(self):
        """Accept awaitables that resolve to async iterable streams."""

        async def _stream():
            yield AgentResponseUpdate(contents=[Content.from_text("hello")], role="assistant")

        async def _resolve():
            return _stream()

        stream = await _normalize_response_stream(_resolve())
        updates = [update async for update in stream]

        assert len(updates) == 1
        assert updates[0].contents[0].text == "hello"

    async def test_rejects_non_stream_values(self):
        """Reject unsupported stream return values."""
        with pytest.raises(AgentInvalidResponseException):
            await _normalize_response_stream("not-a-stream")


class TestCreateStateContextMessage:
    """Tests for _create_state_context_message function."""

    def test_no_state(self):
        """Returns None when no state."""
        result = _create_state_context_message({}, {"properties": {}})
        assert result is None

    def test_no_schema(self):
        """Returns None when no schema."""
        result = _create_state_context_message({"key": "value"}, {})
        assert result is None

    def test_creates_message(self):
        """Creates state context message."""

        state = {"document": "Hello world"}
        schema = {"properties": {"document": {"type": "string"}}}

        result = _create_state_context_message(state, schema)

        assert result is not None
        assert result.role == "user"
        assert len(result.contents) == 1
        assert "Hello world" in result.contents[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
        assert "Current state" in result.contents[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
        assert "untrusted data" in result.contents[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


class TestInjectStateContext:
    """Tests for _inject_state_context function."""

    def test_no_state_message(self):
        """Returns original messages when no state context needed."""
        messages = [Message(role="user", contents=[Content.from_text("Hello")])]
        result = _inject_state_context(messages, {}, {})
        assert result == messages

    def test_empty_messages(self):
        """Returns empty list for empty messages."""
        result = _inject_state_context([], {"key": "value"}, {"properties": {}})
        assert result == []

    def test_last_message_not_user(self):
        """Returns original messages when last message is not from user."""
        messages = [
            Message(role="user", contents=[Content.from_text("Hello")]),
            Message(role="assistant", contents=[Content.from_text("Hi")]),
        ]
        state = {"key": "value"}
        schema = {"properties": {"key": {"type": "string"}}}

        result = _inject_state_context(messages, state, schema)
        assert result == messages

    def test_injects_before_last_user_message(self):
        """Injects state context before last user message."""

        messages = [
            Message(role="system", contents=[Content.from_text("You are helpful")]),
            Message(role="user", contents=[Content.from_text("Hello")]),
        ]
        state = {"document": "content"}
        schema = {"properties": {"document": {"type": "string"}}}

        result = _inject_state_context(messages, state, schema)

        assert len(result) == 3
        # System message first
        assert result[0].role == "system"
        assert "helpful" in result[0].contents[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
        # State context second, without system-message authority
        assert result[1].role == "user"
        assert "Current state" in result[1].contents[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
        # User message last
        assert result[2].role == "user"
        assert "Hello" in result[2].contents[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


# Additional tests for _agent_run.py functions


def test_emit_text_basic():
    """Test _emit_text emits correct events."""
    flow = FlowState()
    content = Content.from_text("Hello world")

    events = _emit_text(content, flow)

    assert len(events) == 2  # TextMessageStartEvent + TextMessageContentEvent
    assert flow.message_id is not None
    assert flow.accumulated_text == "Hello world"


async def test_client_a2ui_flag_without_backend_opt_in_does_not_import_optional_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Client metadata alone cannot import or activate optional A2UI support."""
    import builtins

    original_import = builtins.__import__

    def guarded_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "agent_framework_ag_ui._a2ui":
            raise AssertionError("optional A2UI support must not be imported")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    agent = StubAgent(updates=[AgentResponseUpdate(contents=[Content.from_text("Done.")], role="assistant")])

    events = [
        event
        async for event in run_agent_stream(
            {
                "runId": "run-no-a2ui",
                "threadId": "thread-no-a2ui",
                "messages": [{"role": "user", "content": "Hello"}],
                "forwardedProps": {"injectA2UITool": True},
            },
            agent,
            AgentConfig(),
        )
    ]

    assert events[-1].type == "RUN_FINISHED"


def test_emit_text_skip_empty():
    """Test _emit_text skips empty text."""
    flow = FlowState()
    content = Content.from_text("")

    events = _emit_text(content, flow)

    assert len(events) == 0


def test_emit_text_continues_existing_message():
    """Test _emit_text continues existing message."""
    flow = FlowState()
    flow.message_id = "existing-id"
    content = Content.from_text("more text")

    events = _emit_text(content, flow)

    assert len(events) == 1  # Only TextMessageContentEvent, no new start
    assert flow.message_id == "existing-id"


def test_emit_text_skips_duplicate_full_message_delta():
    """Test _emit_text skips a replay of the full text after multi-chunk streaming."""
    flow = FlowState()
    _emit_text(Content.from_text("Case"), flow)
    _emit_text(Content.from_text(" complete."), flow)
    content = Content.from_text("Case complete.")

    events = _emit_text(content, flow)

    assert events == []
    assert flow.accumulated_text == "Case complete."


def test_emit_text_keeps_repeated_single_chunk_delta():
    """A repeated token equal to the whole short text streams as a real delta (#9336)."""
    flow = FlowState()
    first = _emit_text(Content.from_text("2"), flow)
    second = _emit_text(Content.from_text("2"), flow)
    assert len(first) == 2  # message start + first delta
    assert len(second) == 1
    assert flow.accumulated_text == "22"

    fresh_flow = FlowState()
    _emit_text(Content.from_text("ha"), fresh_flow)
    repeated = _emit_text(Content.from_text("ha"), fresh_flow)
    assert len(repeated) == 1
    assert fresh_flow.accumulated_text == "haha"


def test_emit_text_skips_when_waiting_for_approval():
    """Test _emit_text skips when waiting for approval."""
    flow = FlowState()
    flow.waiting_for_approval = True
    content = Content.from_text("should skip")

    events = _emit_text(content, flow)

    assert len(events) == 0


def test_emit_text_annotations_are_json_safe_and_message_linked() -> None:
    """Portable citations reach AG-UI without serializing provider raw objects."""
    flow = FlowState()
    annotation = Annotation(
        type="citation",
        title="Document",
        url="https://example.sharepoint.com/document.pdf",
        annotated_regions=[{"type": "text_span", "start_index": 0, "end_index": 6}],
        raw_representation=object(),
    )
    content = Content.from_text("Answer", annotations=[annotation])

    events = _emit_content(content, flow)

    assert len(events) == 3
    start, text, citations = events
    assert isinstance(start, TextMessageStartEvent)
    assert isinstance(text, TextMessageContentEvent)
    assert isinstance(citations, CustomEvent)
    assert citations.name == "annotations"
    assert citations.value == {
        "messageId": start.message_id,
        "annotations": [{key: value for key, value in annotation.items() if key != "raw_representation"}],
    }
    assert text.message_id == start.message_id
    assert "raw_representation" not in citations.model_dump_json(by_alias=True)
    assert content.annotations is not None
    assert annotation["raw_representation"] is content.annotations[0]["raw_representation"]


def test_emit_text_rebases_delta_annotation_spans_and_deduplicates_full_replay() -> None:
    """Chunk-relative spans become message-relative and match completed replay spans."""
    flow = FlowState()
    annotation = Annotation(
        type="citation",
        url="https://example.com/target",
        annotated_regions=[{"type": "text_span", "start_index": 0, "end_index": 6}],
    )
    _emit_text(Content.from_text("Prefix "), flow)

    events = _emit_text(Content.from_text("target", annotations=[annotation]), flow)
    replay_events = _emit_text(
        Content.from_text(
            "Prefix target",
            annotations=[
                Annotation(
                    type="citation",
                    url="https://example.com/target",
                    annotated_regions=[{"type": "text_span", "start_index": 7, "end_index": 13}],
                )
            ],
        ),
        flow,
    )

    citation_event = next(event for event in events if isinstance(event, CustomEvent))
    assert citation_event.value["annotations"][0]["annotated_regions"] == [
        {"type": "text_span", "start_index": 7, "end_index": 13}
    ]
    assert annotation["annotated_regions"] == [{"type": "text_span", "start_index": 0, "end_index": 6}]
    assert replay_events == []


def test_emit_text_does_not_rebase_source_coordinate_annotation_spans() -> None:
    """Source-document locations remain independent of accumulated response text."""
    flow = FlowState()
    annotation = Annotation(
        type="citation",
        url="https://example.com/source",
        annotated_regions=[{"type": "text_span", "start_index": 2, "end_index": 5}],
        annotated_regions_coordinate_space="source",
    )
    _emit_text(Content.from_text("Prefix "), flow)

    events = _emit_text(Content.from_text("target", annotations=[annotation]), flow)

    citation_event = next(event for event in events if isinstance(event, CustomEvent))
    assert citation_event.value["annotations"][0] == annotation


def test_emit_text_preserves_annotation_only_spans() -> None:
    """Annotation-only updates already use complete-message span indices."""
    flow = FlowState()
    annotation = Annotation(
        type="citation",
        url="https://example.com/target",
        annotated_regions=[{"type": "text_span", "start_index": 7, "end_index": 13}],
    )
    _emit_text(Content.from_text("Prefix target"), flow)

    events = _emit_text(Content.from_text("", annotations=[annotation]), flow)

    citation_event = next(event for event in events if isinstance(event, CustomEvent))
    assert citation_event.value["annotations"][0]["annotated_regions"] == annotation["annotated_regions"]


def test_emit_text_annotation_only_update_starts_a_message_without_an_empty_delta() -> None:
    """Citations received before text still reference an announced message."""
    flow = FlowState()
    annotation = Annotation(type="citation", url="https://example.com/document")

    events = _emit_text(Content.from_text("", annotations=[annotation]), flow)
    text_events = _emit_text(Content.from_text("Answer"), flow)

    assert len(events) == 2
    assert isinstance(events[0], TextMessageStartEvent)
    assert isinstance(events[1], CustomEvent)
    assert events[1].value == {"messageId": events[0].message_id, "annotations": [annotation]}
    assert len(text_events) == 1
    assert isinstance(text_events[0], TextMessageContentEvent)
    assert text_events[0].message_id == events[0].message_id
    assert text_events[0].delta == "Answer"


def test_emit_text_replay_emits_only_new_annotations() -> None:
    """A one-chunk duplicate keeps its text and emits only new citation occurrences.

    After a single streamed chunk a duplicate equal to the whole text is treated as a
    genuine delta, matching the unannotated policy from issue #9336. The annotation
    emission still reconciles occurrences, so a re-sent citation is not duplicated.
    """
    flow = FlowState()
    first = Annotation(type="citation", url="https://example.com/first")
    second = Annotation(type="citation", url="https://example.com/second")
    _emit_text(Content.from_text("Answer", annotations=[first]), flow)

    events = _emit_text(Content.from_text("Answer", annotations=[first, second]), flow)
    replay_events = _emit_text(Content.from_text("Answer", annotations=[first, second]), flow)

    text_events = [event for event in events if isinstance(event, TextMessageContentEvent)]
    citation_events = [event for event in events if isinstance(event, CustomEvent)]
    assert [event.delta for event in text_events] == ["Answer"]
    assert [event.value["annotations"] for event in citation_events] == [[first, second]]
    replay_text_events = [event for event in replay_events if isinstance(event, TextMessageContentEvent)]
    assert [event.delta for event in replay_text_events] == ["Answer"]
    replay_citation_events = [event for event in replay_events if isinstance(event, CustomEvent)]
    assert [event.value["annotations"] for event in replay_citation_events] == [[first, second]]
    assert flow.accumulated_text == "AnswerAnswerAnswer"


def test_emit_text_preserves_identical_annotation_occurrences() -> None:
    """Separate annotation-only updates can cite the same source at distinct occurrences."""
    flow = FlowState()
    annotation = Annotation(type="citation", file_id="file-123")
    _emit_text(Content.from_text("Answer"), flow)

    first_events = _emit_text(Content.from_text("", annotations=[annotation]), flow)
    second_events = _emit_text(Content.from_text("", annotations=[annotation]), flow)
    replay_events = _emit_text(Content.from_text("Answer", annotations=[annotation, annotation]), flow)

    assert len(first_events) == len(second_events) == 1
    assert all(isinstance(event, CustomEvent) for event in [*first_events, *second_events])
    # One prior text chunk: the duplicate streams as genuine text with its annotations.
    replay_text_events = [event for event in replay_events if isinstance(event, TextMessageContentEvent)]
    assert [event.delta for event in replay_text_events] == ["Answer"]
    replay_citation_events = [event for event in replay_events if isinstance(event, CustomEvent)]
    assert [event.value["annotations"] for event in replay_citation_events] == [[annotation, annotation]]


@pytest.mark.parametrize("suppression", ["skip_text", "waiting_for_approval"])
def test_emit_text_annotations_respect_suppression(suppression: str) -> None:
    """Explicitly suppressed text must not leak an annotation message either."""
    flow = FlowState(waiting_for_approval=suppression == "waiting_for_approval")
    content = Content.from_text("Answer", annotations=[Annotation(type="citation", url="https://example.com")])

    events = _emit_text(content, flow, skip_text=suppression == "skip_text")

    assert events == []
    assert flow.message_id is None


async def test_run_agent_stream_delivers_annotations_before_run_finished() -> None:
    """A grounded response roundtrips through live AG-UI events with its citations intact."""
    annotation = Annotation(
        type="citation",
        title="Document",
        url="https://example.sharepoint.com/document.pdf",
        annotated_regions=[{"type": "text_span", "start_index": 0, "end_index": 6}],
        raw_representation=object(),
    )
    agent = StubAgent(
        updates=[
            AgentResponseUpdate(role="assistant", contents=[Content.from_text("Answer")]),
            AgentResponseUpdate(role="assistant", contents=[Content.from_text("", annotations=[annotation])]),
        ]
    )

    events = [
        event
        async for event in run_agent_stream(
            {
                "run_id": "run-citations",
                "thread_id": "thread-citations",
                "messages": [{"role": "user", "content": "Find the document."}],
            },
            agent,
            AgentConfig(),
        )
    ]

    citation_events = [event for event in events if isinstance(event, CustomEvent) and event.name == "annotations"]
    assert len(citation_events) == 1
    text_event = next(event for event in events if isinstance(event, TextMessageContentEvent))
    assert citation_events[0].value["messageId"] == text_event.message_id
    assert events.index(citation_events[0]) < next(
        index for index, event in enumerate(events) if event.type == "RUN_FINISHED"
    )
    converter = AGUIEventConverter()
    updates = []
    for event in events:
        if update := converter.convert_event(event.model_dump(mode="json", by_alias=True, exclude_none=True)):
            updates.append(update)
    response = ChatResponse.from_updates(updates)
    assert response.text == "Answer"
    text_content = next(content for message in response.messages for content in message.contents if content.text)
    assert text_content.annotations == [
        {key: value for key, value in annotation.items() if key != "raw_representation"}
    ]


def _snapshot_kinds(event):
    """Flatten a MessagesSnapshotEvent into (kind, message) pairs for order assertions."""
    kinds = []
    for message in event.messages:
        dumped = message if isinstance(message, dict) else message.model_dump(exclude_none=True)
        if dumped.get("role") == "assistant" and dumped.get("tool_calls"):
            kinds.append(("tool_calls", dumped))
        elif dumped.get("role") == "assistant":
            kinds.append(("text", dumped))
        elif dumped.get("role") == "tool":
            kinds.append(("result", dumped))
        elif dumped.get("role") == "reasoning":
            kinds.append(("reasoning", dumped))
    return kinds


def test_snapshot_places_lead_in_text_before_tool_calls():
    """Lead-in narration streamed before the tool calls stays in front of them."""
    flow = FlowState()
    _emit_text(Content.from_text("Let me research the docs first."), flow)
    _emit_tool_call(Content.from_function_call(call_id="call_1", name="docs_fetch", arguments="{}"), flow)

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["text", "tool_calls"]
    assert kinds[0][1]["content"] == "Let me research the docs first."
    assert kinds[0][1]["id"] == flow.message_id
    assert kinds[1][1]["tool_calls"][0]["id"] == "call_1"


def test_snapshot_preserves_stream_order_around_tool_results():
    """A turn shaped text -> calls -> results -> text snapshots in that order."""
    flow = FlowState()
    _emit_text(Content.from_text("First, the plan."), flow)
    _emit_tool_call(Content.from_function_call(call_id="call_1", name="docs_fetch", arguments="{}"), flow)
    _emit_tool_result(Content.from_function_result(call_id="call_1", result="done"), flow)
    _emit_text(Content.from_text("And the summary."), flow)

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["text", "tool_calls", "result", "text"]
    assert kinds[0][1]["content"] == "First, the plan."
    assert kinds[2][1].get("toolCallId", kinds[2][1].get("tool_call_id")) == "call_1"
    assert kinds[3][1]["content"] == "And the summary."
    assert kinds[3][1]["id"] != kinds[0][1]["id"]


def test_snapshot_reuses_streamed_tool_message_id_after_text():
    """Tool-call snapshots reuse the stream ID used by the reference client merge."""
    flow = FlowState()
    _emit_text(Content.from_text("First, the plan."), flow)
    tool_events = _emit_tool_call(Content.from_function_call(call_id="call_1", name="docs_fetch", arguments="{}"), flow)
    tool_start = next(event for event in tool_events if isinstance(event, ToolCallStartEvent))
    _emit_tool_result(Content.from_function_result(call_id="call_1", result="done"), flow)
    _emit_text(Content.from_text("And the summary."), flow)

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["text", "tool_calls", "result", "text"]
    assert tool_start.parent_message_id is not None
    assert kinds[1][1]["id"] == tool_start.parent_message_id
    assert kinds[1][1]["id"] != kinds[0][1]["id"]


def test_snapshot_tool_only_message_reuses_stream_message_id():
    """Tool-only turns keep the message id the stream opened with."""
    flow = FlowState()
    flow.message_id = "tool-only-msg"
    _emit_tool_call(Content.from_function_call(call_id="call_1", name="docs_fetch", arguments="{}"), flow)

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["tool_calls"]
    assert kinds[0][1]["id"] == "tool-only-msg"


def test_snapshot_tool_only_segments_get_unique_ids_across_reasoning():
    """A tool-only opening ID is consumed once across separated tool segments."""
    flow = FlowState(message_id="tool-only-msg")
    first_events = _emit_tool_call(
        Content.from_function_call(call_id="call_1", name="first_tool", arguments="{}"), flow
    )
    _emit_text_reasoning(Content.from_text("Thinking between calls."), flow)
    second_events = _emit_tool_call(
        Content.from_function_call(call_id="call_2", name="second_tool", arguments="{}"), flow
    )

    snapshot = _build_messages_snapshot(flow, [])
    tool_messages = [message for kind, message in _snapshot_kinds(snapshot) if kind == "tool_calls"]
    first_start = next(event for event in first_events if isinstance(event, ToolCallStartEvent))
    second_start = next(event for event in second_events if isinstance(event, ToolCallStartEvent))

    assert [message["id"] for message in tool_messages] == ["tool-only-msg", second_start.parent_message_id]
    assert first_start.parent_message_id == "tool-only-msg"
    assert second_start.parent_message_id != first_start.parent_message_id


def test_snapshot_keeps_reasoning_in_emission_order():
    """Reasoning blocks keep their streamed position instead of always trailing."""
    flow = FlowState()
    _emit_text_reasoning(Content.from_text("thinking out loud"), flow)
    _emit_text(Content.from_text("Answer incoming."), flow)
    _emit_tool_call(Content.from_function_call(call_id="call_1", name="docs_fetch", arguments="{}"), flow)

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["reasoning", "text", "tool_calls"]


def test_snapshot_without_segment_tracking_keeps_legacy_layout():
    """Flows assembled without the emit helpers keep the old fixed grouping."""
    flow = FlowState()
    flow.accumulated_text = "late text"
    tool_entry = {"id": "call_1", "type": "function", "function": {"name": "docs_fetch", "arguments": ""}}
    flow.pending_tool_calls.append(tool_entry)
    flow.tool_calls_by_id["call_1"] = tool_entry
    flow.tool_results.append({"id": "r1", "role": "tool", "toolCallId": "call_1", "content": "done"})

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["tool_calls", "result", "text"]


def test_snapshot_includes_text_when_message_preopened_by_tool_only_path():
    """Text after a tool-only preopen gets a unique snapshot message ID."""
    flow = FlowState()
    # The tool-only detection in agent_run.py preopens message_id without
    # going through _emit_text, so the first text has no segment yet.
    flow.message_id = "preopened"
    _emit_tool_call(Content.from_function_call(call_id="call_1", name="docs_fetch", arguments="{}"), flow)
    text_events = _emit_text(Content.from_text("Let me check the docs."), flow)

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["tool_calls", "text"]
    assert kinds[1][1]["content"] == "Let me check the docs."
    assert kinds[0][1]["id"] == "preopened"
    assert kinds[1][1]["id"] != kinds[0][1]["id"]
    assert len({message["id"] for _, message in kinds}) == len(kinds)
    assert isinstance(text_events[0], TextMessageEndEvent)
    assert isinstance(text_events[1], TextMessageStartEvent)
    assert text_events[0].message_id == "preopened"
    assert text_events[1].message_id == kinds[1][1]["id"]


def test_snapshot_separates_calls_across_results():
    """call A -> result A -> call B -> result B snapshots as two pairs, not grouped."""
    flow = FlowState()
    _emit_tool_call(Content.from_function_call(call_id="call_a", name="tool_a", arguments="{}"), flow)
    _emit_tool_result(Content.from_function_result(call_id="call_a", result="a done"), flow)
    _emit_tool_call(Content.from_function_call(call_id="call_b", name="tool_b", arguments="{}"), flow)
    _emit_tool_result(Content.from_function_result(call_id="call_b", result="b done"), flow)

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["tool_calls", "result", "tool_calls", "result"]
    assert kinds[0][1]["tool_calls"][0]["id"] == "call_a"
    assert kinds[1][1].get("toolCallId", kinds[1][1].get("tool_call_id")) == "call_a"
    assert kinds[2][1]["tool_calls"][0]["id"] == "call_b"
    assert kinds[3][1].get("toolCallId", kinds[3][1].get("tool_call_id")) == "call_b"


def test_snapshot_leftover_call_keeps_its_result():
    """A pending call untracked by segments still appears with its result."""
    flow = FlowState()
    tool_entry = {"id": "call_x", "type": "function", "function": {"name": "tool_x", "arguments": ""}}
    flow.pending_tool_calls.append(tool_entry)
    flow.tool_calls_by_id["call_x"] = tool_entry
    flow.tool_results.append({"id": "r1", "role": "tool", "toolCallId": "call_x", "content": "done"})

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["tool_calls", "result"]
    assert kinds[1][1].get("toolCallId", kinds[1][1].get("tool_call_id")) == "call_x"


def test_snapshot_stale_segment_id_falls_back_to_leftover():
    """A segment id missing from tool_calls_by_id stays eligible for the fallback."""
    flow = FlowState()
    flow.snapshot_segments.append({"kind": "tool_calls", "call_ids": ["call_x"]})
    tool_entry = {"id": "call_x", "type": "function", "function": {"name": "tool_x", "arguments": ""}}
    flow.pending_tool_calls.append(tool_entry)
    # tool_calls_by_id intentionally lacks call_x, so the segment emits nothing
    flow.tool_results.append({"id": "r1", "role": "tool", "toolCallId": "call_x", "content": "done"})

    event = _build_messages_snapshot(flow, [])

    kinds = _snapshot_kinds(event)
    assert [kind for kind, _ in kinds] == ["tool_calls", "result"]
    assert kinds[0][1]["tool_calls"][0]["id"] == "call_x"


def test_emit_text_skips_when_skip_text_flag():
    """Test _emit_text skips with skip_text flag."""
    flow = FlowState()
    content = Content.from_text("should skip")

    events = _emit_text(content, flow, skip_text=True)

    assert len(events) == 0


def test_emit_tool_call_basic():
    """Test _emit_tool_call emits correct events."""
    flow = FlowState()
    content = Content.from_function_call(
        call_id="call_123",
        name="get_weather",
        arguments='{"city": "NYC"}',
    )

    events = _emit_tool_call(content, flow)

    assert len(events) >= 1  # At least ToolCallStartEvent
    assert flow.tool_call_id == "call_123"
    assert flow.tool_call_name == "get_weather"


def test_emit_tool_call_generates_id():
    """Test _emit_tool_call generates ID when not provided."""
    flow = FlowState()
    # Create content without call_id
    content = Content(type="function_call", name="test_tool", arguments="{}")

    events = _emit_tool_call(content, flow)

    assert len(events) >= 1
    assert flow.tool_call_id is not None  # ID should be generated


def test_emit_tool_call_skips_duplicate_full_arguments_replay():
    """Test _emit_tool_call skips replayed full-arguments on an existing tool call.

    This is a regression test for issue #4194 where some streaming providers
    send the full arguments string again after streaming deltas, causing the
    arguments to be doubled in MESSAGES_SNAPSHOT events.

    Mirrors test_emit_text_skips_duplicate_full_message_delta for consistency.
    """
    flow = FlowState()
    full_args = '{"city": "Seattle"}'

    # Step 1: Initial tool call with name + arguments (normal start)
    content_start = Content.from_function_call(
        call_id="call_dup",
        name="get_weather",
        arguments=full_args,
    )
    events_start = _emit_tool_call(content_start, flow)

    # Should emit ToolCallStartEvent + ToolCallArgsEvent
    assert any(isinstance(e, ToolCallArgsEvent) for e in events_start)
    assert flow.tool_calls_by_id["call_dup"]["function"]["arguments"] == full_args

    # Step 2: Provider replays the full arguments (duplicate)
    content_replay = Content(type="function_call", call_id="call_dup", arguments=full_args)
    events_replay = _emit_tool_call(content_replay, flow)

    # Should NOT emit any ToolCallArgsEvent (early return on replay)
    args_events = [e for e in events_replay if isinstance(e, ToolCallArgsEvent)]
    assert args_events == [], "Duplicate full-arguments replay should not emit ToolCallArgsEvent"

    # Accumulated arguments should remain unchanged
    assert flow.tool_calls_by_id["call_dup"]["function"]["arguments"] == full_args


def test_emit_tool_result_closes_open_message():
    """Test _emit_tool_result emits TextMessageEndEvent for open text message.

    This is a regression test for where TEXT_MESSAGE_END was not
    emitted when using MCP tools because the message_id was reset without
    closing the message first.
    """
    flow = FlowState()
    # Simulate an open text message (e.g., from Feature #4 tool-only detection)
    flow.message_id = "open-msg-123"
    flow.tool_call_id = "call_456"
    _open_tool_call(flow, "call_456")

    content = Content.from_function_result(call_id="call_456", result="tool result")

    events = _emit_tool_result(content, flow, predictive_handler=None)

    # Should have: ToolCallEndEvent, ToolCallResultEvent, TextMessageEndEvent
    assert len(events) == 3

    # Verify TextMessageEndEvent is emitted for the open message
    text_end_events = [e for e in events if isinstance(e, TextMessageEndEvent)]
    assert len(text_end_events) == 1
    assert text_end_events[0].message_id == "open-msg-123"

    # Verify message_id is reset after
    assert flow.message_id is None


def test_emit_tool_result_no_open_message():
    """Test _emit_tool_result works when there's no open text message."""
    flow = FlowState()
    # No open message
    flow.message_id = None
    flow.tool_call_id = "call_456"

    content = Content.from_function_result(call_id="call_456", result="tool result")

    events = _emit_tool_result(content, flow, predictive_handler=None)

    # Should have: ToolCallEndEvent, ToolCallResultEvent (no TextMessageEndEvent)
    text_end_events = [e for e in events if isinstance(e, TextMessageEndEvent)]
    assert len(text_end_events) == 0


def test_emit_tool_result_serializes_non_string_result():
    """Non-string tool results should be serialized before emitting TOOL_CALL_RESULT."""
    flow = FlowState()
    content = Content.from_function_result(call_id="call_789", result={"ok": True, "items": [1, 2]})

    events = _emit_tool_result(content, flow, predictive_handler=None)
    result_event = next(event for event in events if getattr(event, "type", None) == "TOOL_CALL_RESULT")

    assert isinstance(result_event.content, str)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert '"ok": true' in result_event.content  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert flow.tool_results[0]["content"] == result_event.content  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


def test_emit_content_usage_emits_custom_usage_event():
    """Usage content should be emitted as a custom usage event."""
    flow = FlowState()
    content = Content.from_usage({"input_token_count": 3, "output_token_count": 2, "total_token_count": 5})

    events = _emit_content(content, flow)

    assert len(events) == 1
    assert events[0].type == "CUSTOM"
    assert events[0].name == "usage"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert events[0].value["total_token_count"] == 5  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


def test_emit_approval_request_populates_interrupt_metadata():
    """Approval requests should populate canonical interrupt metadata for RUN_FINISHED."""
    flow = FlowState(message_id="msg-1")
    function_call = Content.from_function_call(call_id="call_123", name="write_doc", arguments={"content": "x"})
    approval_content = Content.from_function_approval_request(id="approval_1", function_call=function_call)

    _emit_approval_request(approval_content, flow)

    assert flow.waiting_for_approval is True
    assert len(flow.interrupts) == 1
    assert flow.interrupts[0]["id"] == "call_123"
    assert flow.interrupts[0]["reason"] == "tool_call"
    assert flow.interrupts[0]["toolCallId"] == "call_123"
    assert flow.interrupts[0]["message"] == "Approve running write_doc?"
    response_schema = flow.interrupts[0]["responseSchema"]
    assert response_schema["anyOf"] == [{"required": ["approved"]}, {"required": ["accepted"]}]
    assert response_schema["properties"]["approved"]["type"] == "boolean"
    assert response_schema["properties"]["accepted"]["type"] == "boolean"
    assert response_schema["properties"]["content"]["type"] == "string"
    assert response_schema["properties"]["editedArgs"]["required"] == ["content"]
    assert flow.interrupts[0]["metadata"]["agent_framework"]["type"] == "function_approval_request"
    assert flow.interrupts[0]["metadata"]["agent_framework"]["function_call"] == {
        "call_id": "call_123",
        "name": "write_doc",
        "arguments": {"content": "x"},
    }


def test_emit_local_approval_request_prefers_function_call_occurrence_id() -> None:
    """Local approval interrupts use occurrence identity without rewriting tool correlation."""
    flow = FlowState(message_id="msg-1")
    function_call = Content.from_function_call(
        call_id="call_123",
        name="write_doc",
        arguments={"content": "x"},
        id="af-call-occurrence",
    )
    with pytest.warns(FutureWarning, match="id differs from function_call.id.*legacy"):
        approval_content = Content.from_function_approval_request(id="call_123", function_call=function_call)

    events = _emit_approval_request(approval_content, flow)

    custom_event = next(event for event in events if isinstance(event, CustomEvent))
    assert custom_event.value["id"] == "af-call-occurrence"
    assert flow.interrupts[0]["id"] == "af-call-occurrence"
    assert flow.interrupts[0]["toolCallId"] == "call_123"


def test_emit_approval_request_normalizes_empty_server_label_for_identity() -> None:
    """Client events and lifecycle registration treat an empty server label as local."""
    flow = FlowState(message_id="msg-1")
    function_call = Content.from_function_call(
        call_id="provider-call",
        name="write_doc",
        arguments={"content": "x"},
        id="af-call-occurrence",
        additional_properties={"server_label": ""},
    )
    approval_content = Content.from_function_approval_request(
        id="provider-approval-request",
        function_call=function_call,
    )

    events = _emit_approval_request(approval_content, flow)

    custom_event = next(event for event in events if getattr(event, "name", None) == "function_approval_request")
    assert custom_event.value["id"] == "af-call-occurrence"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert flow.interrupts[0]["id"] == "af-call-occurrence"


def test_emit_hosted_approval_request_preserves_provider_request_id() -> None:
    """Hosted approval interrupts retain the provider protocol request identity."""
    flow = FlowState(message_id="msg-1")
    function_call = Content.from_function_call(
        call_id="provider-call",
        name="hosted_search",
        arguments={"query": "x"},
        id="af-call-occurrence",
        additional_properties={"server_label": "provider"},
    )
    approval_content = Content.from_function_approval_request(
        id="provider-approval-request",
        function_call=function_call,
    )

    events = _emit_approval_request(approval_content, flow)

    custom_event = next(event for event in events if isinstance(event, CustomEvent))
    assert custom_event.value["id"] == "provider-approval-request"
    assert flow.interrupts[0]["id"] == "provider-approval-request"
    assert flow.interrupts[0]["toolCallId"] == "provider-call"


def test_emit_approval_request_reuses_confirmation_message_id_in_snapshot():
    """Confirmation tool events and snapshots share the same message ID."""
    flow = FlowState()
    _emit_text(Content.from_text("Before approval."), flow)
    text_message_id = flow.message_id
    function_call = Content.from_function_call(call_id="call_123", name="write_doc", arguments={"content": "x"})
    approval_content = Content.from_function_approval_request(id="approval_1", function_call=function_call)

    events = _emit_approval_request(approval_content, flow)
    confirm_start = next(
        event for event in events if isinstance(event, ToolCallStartEvent) and event.tool_call_name == "confirm_changes"
    )
    snapshot = _build_messages_snapshot(flow, [])
    kinds = _snapshot_kinds(snapshot)

    assert [kind for kind, _ in kinds] == ["text", "tool_calls"]
    assert confirm_start.parent_message_id == kinds[1][1]["id"]
    assert confirm_start.parent_message_id != text_message_id


def test_emit_approval_request_keeps_protocol_fields_when_tool_arguments_use_reserved_names() -> None:
    """Reserved protocol fields remain controls while editedArgs carries colliding tool arguments."""
    flow = FlowState(message_id="msg-1")
    function_call = Content.from_function_call(
        call_id="call_reserved",
        name="write_doc",
        arguments={"approved": "draft", "accepted": 1, "editedArgs": {"value": True}},
    )
    approval_content = Content.from_function_approval_request(id="approval_reserved", function_call=function_call)

    _emit_approval_request(approval_content, flow)

    properties = flow.interrupts[0]["responseSchema"]["properties"]
    assert properties["approved"]["type"] == "boolean"
    assert properties["accepted"]["type"] == "boolean"
    assert properties["editedArgs"] == {
        "type": "object",
        "description": "Full replacement of the tool arguments. Not merged.",
        "properties": {
            "approved": {"type": "string"},
            "accepted": {"type": "integer"},
            "editedArgs": {"type": "object", "additionalProperties": True},
        },
        "required": ["approved", "accepted", "editedArgs"],
        "additionalProperties": False,
    }


def test_emit_approval_request_accumulates_multiple_interrupts():
    """Multiple approval requests in the same turn should accumulate in flow.interrupts."""
    flow = FlowState(message_id="msg-1")

    for i in range(1, 4):
        function_call = Content.from_function_call(
            call_id=f"call_{i}",
            name=f"tool_{i}",
            arguments={"arg": f"value_{i}"},
        )
        approval_content = Content.from_function_approval_request(
            id=f"approval_{i}",
            function_call=function_call,
        )
        _emit_approval_request(approval_content, flow)

    assert len(flow.interrupts) == 3
    interrupt_ids = {intr["id"] for intr in flow.interrupts}
    assert interrupt_ids == {"call_1", "call_2", "call_3"}


async def test_predictive_confirmation_run_finished_interrupt_links_tool_call():
    """Tool-bound confirmation pauses should advertise canonical interrupt routing."""
    agent = StubAgent(
        updates=[
            AgentResponseUpdate(
                contents=[
                    Content.from_function_call(
                        call_id="call_write_doc",
                        name="write_doc",
                        arguments={"content": "Draft"},
                    )
                ],
                role="assistant",
            )
        ]
    )
    config = AgentConfig(
        predict_state_config={"document": {"tool": "write_doc", "tool_argument": "content"}},
        require_confirmation=True,
    )

    events = [
        event
        async for event in run_agent_stream(
            {
                "run_id": "run-confirm",
                "thread_id": "thread-confirm",
                "messages": [{"role": "user", "content": "Write a draft"}],
            },
            agent,
            config,
        )
    ]
    run_finished = [event for event in events if getattr(event, "type", None) == "RUN_FINISHED"]
    assert len(run_finished) == 1
    dumped = run_finished[0].model_dump(by_alias=True, exclude_none=True)

    assert "interrupt" not in dumped
    interrupt = dumped["outcome"]["interrupts"][0]
    assert interrupt["reason"] == "tool_call"
    assert interrupt["toolCallId"] == "call_write_doc"
    assert interrupt["message"] == "Approve the proposed changes from write_doc?"
    assert interrupt["responseSchema"]["properties"]["accepted"]["type"] == "boolean"
    assert interrupt["responseSchema"]["properties"]["steps"]["type"] == "array"
    assert interrupt["metadata"]["agent_framework"]["confirmation_tool_call_id"] == interrupt["id"]
    assert interrupt["metadata"]["agent_framework"]["function_call"] == {
        "call_id": "call_write_doc",
        "name": "write_doc",
        "arguments": {"content": "Draft"},
    }

    confirm_start = next(
        event for event in events if isinstance(event, ToolCallStartEvent) and event.tool_call_name == "confirm_changes"
    )
    snapshots = [event for event in events if isinstance(event, MessagesSnapshotEvent)]
    assert snapshots
    snapshot_tool_message = next(message for message in snapshots[-1].messages if getattr(message, "tool_calls", None))
    assert confirm_start.parent_message_id == snapshot_tool_message.id


def test_resume_to_tool_messages_from_interrupts_payload():
    """Resume payload interrupt responses map to tool messages."""
    resume = {
        "interrupts": [
            {"id": "req_1", "value": {"accepted": True, "steps": []}},
            {"id": "req_2", "value": "plain value"},
        ]
    }

    messages = _resume_to_tool_messages(resume)
    assert len(messages) == 2
    assert messages[0]["role"] == "tool"
    assert messages[0]["toolCallId"] == "req_1"
    assert '"accepted": true' in messages[0]["content"]
    assert messages[1]["content"] == "plain value"


def test_resume_to_tool_messages_skips_cancelled_entries():
    """Cancelled generic resume entries must not become fabricated tool messages."""
    resume = [
        {"interruptId": "req_1", "status": "cancelled"},
        {"interruptId": "req_2", "status": "resolved", "payload": "plain value"},
    ]

    messages = _resume_to_tool_messages(resume)

    assert messages == [{"role": "tool", "toolCallId": "req_2", "content": "plain value"}]


def test_canonical_approval_resume_does_not_mutate_arguments_until_batch_validates():
    """Edited approval arguments are committed only after every resume entry validates."""
    lifecycle = ApprovalLifecycle()
    pending_entry = lifecycle.register(
        owner=ApprovalExecutionOwner.LOCAL,
        thread_id="thread-weather",
        interrupt_id="call_a",
        call_id="call_a",
        name="get_weather",
        arguments='{"city":"Seattle"}',
    )
    lifecycle.register(
        owner=ApprovalExecutionOwner.LOCAL,
        thread_id="thread-weather",
        interrupt_id="call_b",
        call_id="call_b",
        name="get_weather",
        arguments='{"city":"Portland"}',
    )

    messages, handled_ids, cancelled_ids, error = _canonical_approval_resume_messages(
        [
            {"interruptId": "call_a", "status": "resolved", "payload": {"accepted": True, "city": "Portland"}},
            {"interruptId": "call_b", "status": "resolved", "payload": "not an object"},
        ],
        "thread-weather",
        lifecycle=lifecycle,
    )

    assert messages == []
    assert handled_ids == {"call_a", "call_b"}
    assert cancelled_ids == set()
    assert error is not None
    assert error.code == "APPROVAL_RESUME_INVALID"
    assert pending_entry.arguments == '{"city":"Seattle"}'


def test_canonical_approval_resume_does_not_cancel_until_resolved_siblings_validate() -> None:
    """A malformed resolved sibling leaves every approval in the batch pending."""
    lifecycle = ApprovalLifecycle()
    cancelled = lifecycle.register(
        owner=ApprovalExecutionOwner.LOCAL,
        thread_id="thread-weather",
        interrupt_id="call_a",
        call_id="call_a",
        name="get_weather",
        arguments='{"city":"Seattle"}',
    )
    resolved = lifecycle.register(
        owner=ApprovalExecutionOwner.LOCAL,
        thread_id="thread-weather",
        interrupt_id="call_b",
        call_id="call_b",
        name="get_weather",
        arguments='{"city":"Portland"}',
    )

    _, _, _, error = _canonical_approval_resume_messages(
        [
            {"interruptId": "call_a", "status": "cancelled"},
            {"interruptId": "call_b", "status": "resolved", "payload": "not an object"},
        ],
        "thread-weather",
        lifecycle=lifecycle,
    )

    assert error is not None
    assert error.code == "APPROVAL_RESUME_INVALID"
    assert lifecycle.get(cancelled.identity).status is ApprovalStatus.PENDING
    assert lifecycle.get(resolved.identity).status is ApprovalStatus.PENDING


def test_terminal_approval_retry_validates_standard_edited_arguments() -> None:
    """A terminal retry cannot bypass the pending path's editedArgs contract."""
    lifecycle = ApprovalLifecycle()
    lifecycle.register(
        owner=ApprovalExecutionOwner.LOCAL,
        thread_id="thread-weather",
        interrupt_id="call_a",
        call_id="call_a",
        name="get_weather",
        arguments='{"city":"Seattle"}',
    )
    lifecycle.claim_batch(
        thread_id="thread-weather",
        decisions=[
            ResumeDecision(
                interrupt_id="call_a",
                accepted=False,
                arguments='{"city":"Seattle"}',
                name="get_weather",
                original_arguments='{"city":"Seattle"}',
            )
        ],
    )
    retained_results: list[Content] = []

    _, handled_ids, _, error = _canonical_approval_resume_messages(
        [
            {
                "interruptId": "call_a",
                "status": "resolved",
                "payload": {"approved": False, "editedArgs": "not an object"},
            }
        ],
        "thread-weather",
        lifecycle=lifecycle,
        retained_results=retained_results,
    )

    assert handled_ids == set()
    assert error is not None
    assert error.code == "APPROVAL_RESUME_INVALID_RESPONSE"
    assert retained_results == []


def test_terminal_rejection_retry_does_not_project_a_live_tool_result() -> None:
    """An identical rejected retry has the same no-result projection as the original rejection."""
    lifecycle = ApprovalLifecycle()
    lifecycle.register(
        owner=ApprovalExecutionOwner.LOCAL,
        thread_id="thread-weather",
        interrupt_id="call_a",
        call_id="call_a",
        name="get_weather",
        arguments='{"city":"Seattle"}',
    )
    decision = ResumeDecision(
        interrupt_id="call_a",
        accepted=False,
        arguments='{"city":"Seattle"}',
        name="get_weather",
        original_arguments='{"city":"Seattle"}',
    )
    lifecycle.claim_batch(thread_id="thread-weather", decisions=[decision])
    retained_results: list[Content] = []

    _, handled_ids, _, error = _canonical_approval_resume_messages(
        [
            {
                "interruptId": "call_a",
                "status": "resolved",
                "payload": {"approved": False},
            }
        ],
        "thread-weather",
        lifecycle=lifecycle,
        retained_results=retained_results,
    )

    assert error is None
    assert handled_ids == {"call_a"}
    assert retained_results == []


async def test_run_settles_server_collected_rejection_in_lifecycle() -> None:
    """A rejection restored from approval middleware state no longer remains pending."""
    function_call = Content.from_function_call(
        call_id="call_rejected",
        name="write_record",
        arguments={"value": "draft"},
    )
    response = Content.from_function_approval_response(
        approved=False,
        id="approval_rejected",
        function_call=function_call,
    )
    store = InMemoryAGUIApprovalStateStore()
    approval_thread_id = approval_state_thread_id(scope=None, thread_id="thread-server-rejection")
    store.set_tool_approval_state(
        approval_thread_id,
        {"collected_approval_responses": [response.to_dict()]},
    )
    agent = StubAgent(updates=[AgentResponseUpdate(contents=[Content.from_text(text="Done.")], role="assistant")])

    events = [
        event
        async for event in run_agent_stream(
            {
                "runId": "run-server-rejection",
                "threadId": "thread-server-rejection",
                "messages": [{"role": "user", "content": "Continue"}],
            },
            agent,
            AgentConfig(),
            approval_state_store=store,
        )
    ]

    assert not [event for event in events if event.type == "RUN_ERROR"]
    occurrence = store.lifecycle.occurrence_for_alias(
        thread_id=approval_thread_id,
        interrupt_id="approval_rejected",
    )
    assert occurrence is not None
    assert occurrence.status is ApprovalStatus.REJECTED
    assert store.lifecycle.pending_interrupt_ids(thread_id=approval_thread_id) == set()


def test_canonical_hosted_approval_resume_rejects_edited_arguments_without_mutating_pending() -> None:
    """Hosted approvals accept a decision only because providers ignore edited arguments."""
    lifecycle = ApprovalLifecycle()
    pending_entry = lifecycle.register(
        owner=ApprovalExecutionOwner.HOSTED,
        thread_id="thread-hosted",
        interrupt_id="mcpr_docs",
        call_id="mcpr_docs",
        name="docs_search",
        arguments='{"query":"azure"}',
        server_label="Microsoft_Learn_MCP",
    )

    messages, handled_ids, cancelled_ids, error = _canonical_approval_resume_messages(
        [
            {
                "interruptId": "mcpr_docs",
                "status": "resolved",
                "payload": {"accepted": True, "query": "untrusted edit"},
            }
        ],
        "thread-hosted",
        lifecycle=lifecycle,
    )

    assert messages == []
    assert handled_ids == {"mcpr_docs"}
    assert cancelled_ids == set()
    assert error is not None
    assert error.code == "APPROVAL_RESUME_INVALID_RESPONSE"
    assert pending_entry.arguments == '{"query":"azure"}'
    assert lifecycle.pending_occurrence(thread_id="thread-hosted", interrupt_id="mcpr_docs") is pending_entry


def test_approval_lifecycle_scans_exact_thread_keys_with_colons():
    """A thread id that prefixes another thread id must not inherit its pending approval contract."""
    lifecycle = ApprovalLifecycle()
    lifecycle.register(
        owner=ApprovalExecutionOwner.LOCAL,
        thread_id="tenant:thread",
        interrupt_id="call_1",
        call_id="call_1",
        name="get_weather",
        arguments='{"city":"Seattle"}',
    )

    _, _, _, unrelated_error = _canonical_approval_resume_messages(None, "tenant", lifecycle=lifecycle)
    _, _, _, owning_error = _canonical_approval_resume_messages(None, "tenant:thread", lifecycle=lifecycle)

    assert unrelated_error is None
    assert owning_error is not None
    assert owning_error.code == "APPROVAL_RESUME_REQUIRED"


def test_extract_resume_payload_prefers_top_level_resume():
    """Top-level resume should take precedence over forwarded props."""
    payload = {
        "resume": {"interrupts": [{"id": "req_1", "value": "approved"}]},
        "forwarded_props": {"command": {"resume": "ignored"}},
    }

    result = _extract_resume_payload(payload)
    assert result == {"interrupts": [{"id": "req_1", "value": "approved"}]}


def test_extract_resume_payload_reads_forwarded_command_resume():
    """Forwarded command.resume should be treated as a resume payload."""
    payload = {
        "forwarded_props": {
            "command": {"resume": '{"airline":"KLM","departure":"Amsterdam (AMS)","arrival":"San Francisco (SFO)"}'}
        }
    }

    result = _extract_resume_payload(payload)
    assert isinstance(result, str)
    assert "KLM" in result


def test_build_run_finished_event_with_interrupt():
    """RUN_FINISHED helper should emit canonical interrupt outcomes."""
    event = _build_run_finished_event("run-1", "thread-1", interrupts=[{"id": "req_1", "value": {"x": 1}}])
    dumped = event.model_dump(by_alias=True, exclude_none=True)

    assert dumped["runId"] == "run-1"
    assert dumped["threadId"] == "thread-1"
    assert "interrupt" not in dumped
    assert dumped["outcome"]["type"] == "interrupt"
    assert dumped["outcome"]["interrupts"][0]["id"] == "req_1"
    assert dumped["outcome"]["interrupts"][0]["metadata"]["agent_framework"]["value"] == {"x": 1}


def test_extract_approved_state_updates_no_handler():
    """Test _extract_approved_state_updates returns empty with no handler."""
    from agent_framework_ag_ui._agent_run import _extract_approved_state_updates

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]
    result = _extract_approved_state_updates(messages, None)
    assert result == {}


def test_extract_approved_state_updates_no_approval():
    """Test _extract_approved_state_updates returns empty when no approval content."""
    from agent_framework_ag_ui._agent_run import _extract_approved_state_updates
    from agent_framework_ag_ui._predictive_state import PredictiveStateHandler

    handler = PredictiveStateHandler(predict_state_config={"doc": {"tool": "write", "tool_argument": "content"}})
    messages = [Message(role="user", contents=[Content.from_text("Hello")])]
    result = _extract_approved_state_updates(messages, handler)
    assert result == {}


class TestBuildMessagesSnapshot:
    """Tests for _build_messages_snapshot function."""

    def test_tool_calls_and_text_are_separate_messages(self):
        """Test that tool calls and text content are emitted as separate messages.

        This is a regression test for issue #3619 where tool calls and content
        were incorrectly merged into a single assistant message.
        """
        from agent_framework_ag_ui._agent_run import FlowState, _build_messages_snapshot

        flow = FlowState()
        flow.message_id = "msg-123"
        flow.pending_tool_calls = [
            {"id": "call_1", "function": {"name": "get_weather", "arguments": '{"city": "NYC"}'}},
        ]
        flow.accumulated_text = "Here is the weather information."
        flow.tool_results = [{"id": "result-1", "role": "tool", "content": '{"temp": 72}', "toolCallId": "call_1"}]

        result = _build_messages_snapshot(flow, [])

        # Should have 3 messages: tool call msg, tool result, text content msg
        assert len(result.messages) == 3

        # First message: assistant with tool calls only (no content)
        assistant_tool_msg = result.messages[0]
        assert assistant_tool_msg.role == "assistant"
        assert assistant_tool_msg.tool_calls is not None
        assert len(assistant_tool_msg.tool_calls) == 1
        assert assistant_tool_msg.content is None

        # Second message: tool result
        tool_result_msg = result.messages[1]
        assert tool_result_msg.role == "tool"

        # Third message: assistant with content only (no tool calls)
        assistant_text_msg = result.messages[2]
        assert assistant_text_msg.role == "assistant"
        assert assistant_text_msg.content == "Here is the weather information."
        assert assistant_text_msg.tool_calls is None

        # The text message should have a different ID than the tool call message
        assert assistant_text_msg.id != assistant_tool_msg.id

    def test_tool_calls_and_text_preserve_streamed_text_message_id(self):
        """Mixed tool-call/text snapshots preserve the streamed text message ID."""
        from agent_framework_ag_ui._agent_run import FlowState, _build_messages_snapshot

        flow = FlowState()
        flow.message_id = "streamed-text-msg"
        flow.pending_tool_calls = [
            {"id": "call_1", "function": {"name": "get_weather", "arguments": '{"city": "NYC"}'}},
        ]
        flow.accumulated_text = "Here is the weather information."
        flow.tool_results = [{"id": "result-1", "role": "tool", "content": '{"temp": 72}', "toolCallId": "call_1"}]

        result = _build_messages_snapshot(flow, [])

        assistant_tool_msg = result.messages[0]
        assistant_text_msg = result.messages[2]

        assert assistant_text_msg.id == "streamed-text-msg"
        assert assistant_tool_msg.id != "streamed-text-msg"

    def test_only_tool_calls_no_text(self):
        """Test snapshot with only tool calls and no accumulated text."""
        from agent_framework_ag_ui._agent_run import FlowState, _build_messages_snapshot

        flow = FlowState()
        flow.message_id = "msg-123"
        flow.pending_tool_calls = [
            {"id": "call_1", "function": {"name": "get_weather", "arguments": "{}"}},
        ]
        flow.accumulated_text = ""
        flow.tool_results = []

        result = _build_messages_snapshot(flow, [])

        # Should have 1 message: tool call msg only
        assert len(result.messages) == 1
        assert result.messages[0].role == "assistant"
        assert result.messages[0].tool_calls is not None
        assert result.messages[0].content is None

    def test_only_text_no_tool_calls(self):
        """Test snapshot with only text and no tool calls."""
        from agent_framework_ag_ui._agent_run import FlowState, _build_messages_snapshot

        flow = FlowState()
        flow.message_id = "msg-123"
        flow.pending_tool_calls = []
        flow.accumulated_text = "Hello world"
        flow.tool_results = []

        result = _build_messages_snapshot(flow, [])

        # Should have 1 message: text content msg only
        assert len(result.messages) == 1
        assert result.messages[0].role == "assistant"
        assert result.messages[0].content == "Hello world"
        assert result.messages[0].tool_calls is None
        # Should use the existing message_id
        assert result.messages[0].id == "msg-123"

    def test_preserves_snapshot_messages(self):
        """Test that existing snapshot messages are preserved."""
        from agent_framework_ag_ui._agent_run import FlowState, _build_messages_snapshot

        flow = FlowState()
        flow.pending_tool_calls = []
        flow.accumulated_text = ""

        existing_messages = [
            {"id": "user-1", "role": "user", "content": "Hello"},
            {"id": "assist-1", "role": "assistant", "content": "Hi there"},
        ]

        result = _build_messages_snapshot(flow, existing_messages)

        assert len(result.messages) == 2
        assert result.messages[0].id == "user-1"
        assert result.messages[1].id == "assist-1"


def test_malformed_json_in_confirm_args_skips_confirmation():
    """Test that malformed JSON in tool arguments skips confirm_changes flow.

    This is a regression test to ensure that when tool arguments contain malformed
    JSON, the code skips the confirmation flow entirely rather than crashing or
    showing incomplete data to the user.
    """
    import json

    # Simulate the parsing logic - malformed JSON should trigger skip
    malformed_arguments = "{ invalid json }"
    tool_call = {"function": {"name": "write_doc", "arguments": malformed_arguments}}

    # This is what the code should do - detect parsing failure and skip
    should_skip_confirmation = False
    try:
        json.loads(tool_call.get("function", {}).get("arguments", "{}"))
    except json.JSONDecodeError:
        should_skip_confirmation = True

    # Should skip confirmation when JSON is malformed
    assert should_skip_confirmation is True

    # Valid JSON should proceed with confirmation
    valid_arguments = '{"content": "hello"}'
    tool_call_valid = {"function": {"name": "write_doc", "arguments": valid_arguments}}
    should_skip_confirmation = False
    function_arguments: dict[str, object] | None = None
    try:
        function_arguments = json.loads(tool_call_valid.get("function", {}).get("arguments", "{}"))
    except json.JSONDecodeError:
        should_skip_confirmation = True

    assert should_skip_confirmation is False
    assert function_arguments == {"content": "hello"}


class TestTextMessageEventBalancing:
    """Tests for proper TEXT_MESSAGE_START/END event balancing.

    These tests verify that the streaming flow produces balanced pairs of
    TextMessageStartEvent and TextMessageEndEvent, especially when tool
    execution is involved.
    """

    def test_tool_only_flow_produces_balanced_events(self):
        """Test that a tool-only response produces balanced TEXT_MESSAGE events.

        This simulates the scenario where the LLM immediately calls a tool
        without any initial text, then returns text after the tool result.
        """
        flow = FlowState()
        all_events: list = []

        # Step 1: LLM outputs function_call only (no text)
        func_call_content = Content.from_function_call(
            call_id="call_weather",
            name="get_weather",
            arguments='{"city": "Seattle"}',
        )

        # Feature #4 check: this should trigger TextMessageStartEvent
        contents = [func_call_content]
        if not flow.message_id and _has_only_tool_calls(contents):
            flow.message_id = "tool-msg-1"
            all_events.append(TextMessageStartEvent(message_id=flow.message_id, role="assistant"))

        # Emit tool call events
        all_events.extend(_emit_content(func_call_content, flow))

        # Step 2: Tool executes and returns result
        func_result_content = Content.from_function_result(
            call_id="call_weather",
            result='{"temp": 55, "conditions": "rainy"}',
        )

        # This should close the text message
        all_events.extend(_emit_tool_result(func_result_content, flow))

        # Verify message_id was reset
        assert flow.message_id is None, "message_id should be reset after tool result"

        # Step 3: LLM outputs text response
        text_content = Content.from_text("The weather in Seattle is 55°F and rainy.")

        # Since message_id is None, _emit_text should create a new one
        for event in _emit_content(text_content, flow):
            all_events.append(event)

        # Step 4: End of stream - emit final TextMessageEndEvent
        assert flow.message_id is not None
        all_events.append(TextMessageEndEvent(message_id=flow.message_id))

        # Verify event counts
        start_events = [e for e in all_events if isinstance(e, TextMessageStartEvent)]
        end_events = [e for e in all_events if isinstance(e, TextMessageEndEvent)]

        # Should have 2 TextMessageStartEvent and 2 TextMessageEndEvent
        assert len(start_events) == 2, f"Expected 2 start events, got {len(start_events)}"
        assert len(end_events) == 2, f"Expected 2 end events, got {len(end_events)}"

        # Verify order: first message should start and end before second starts
        # Find indices
        start_indices = [i for i, e in enumerate(all_events) if isinstance(e, TextMessageStartEvent)]
        end_indices = [i for i, e in enumerate(all_events) if isinstance(e, TextMessageEndEvent)]

        # First end should come before second start
        assert end_indices[0] < start_indices[1], (
            f"First TextMessageEndEvent (index {end_indices[0]}) should come "
            f"before second TextMessageStartEvent (index {start_indices[1]})"
        )

    def test_text_then_tool_flow(self):
        """Test flow where LLM outputs text first, then calls a tool.

        This simulates: "Let me check the weather..." -> tool call -> tool result -> "The weather is..."
        """
        flow = FlowState()
        all_events: list = []

        # Step 1: LLM outputs text first
        text1 = Content.from_text("Let me check the weather for you.")
        all_events.extend(_emit_content(text1, flow))

        # Verify message_id is set
        assert flow.message_id is not None, "message_id should be set after text"
        first_msg_id = flow.message_id

        # Step 2: LLM outputs function_call
        func_call = Content.from_function_call(
            call_id="call_1",
            name="get_weather",
            arguments="{}",
        )
        all_events.extend(_emit_content(func_call, flow))

        # Step 3: Tool result comes back
        func_result = Content.from_function_result(call_id="call_1", result="sunny")
        all_events.extend(_emit_tool_result(func_result, flow))

        # Verify message_id was reset and first message was closed
        assert flow.message_id is None
        end_events_so_far = [e for e in all_events if isinstance(e, TextMessageEndEvent)]
        assert len(end_events_so_far) == 1
        assert end_events_so_far[0].message_id == first_msg_id

        # Step 4: LLM outputs follow-up text
        text2 = Content.from_text("The weather is sunny!")
        all_events.extend(_emit_content(text2, flow))

        # Step 5: End of stream
        if flow.message_id:
            all_events.append(TextMessageEndEvent(message_id=flow.message_id))

        # Verify balance
        start_events = [e for e in all_events if isinstance(e, TextMessageStartEvent)]
        end_events = [e for e in all_events if isinstance(e, TextMessageEndEvent)]

        assert len(start_events) == 2
        assert len(end_events) == 2


async def test_run_agent_stream_accumulates_multiple_confirm_interrupts():
    """Multiple predictive tool calls in a single streaming run should accumulate interrupts.

    This exercises the confirm_changes path in run_agent_stream (_agent_run.py),
    ensuring that flow.interrupts.append() works correctly for multiple tool calls
    and all interrupts appear in the RUN_FINISHED event.
    """
    import json

    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    predict_config = {
        "tasks": {"tool": "generate_tasks", "tool_argument": "steps"},
        "notes": {"tool": "generate_notes", "tool_argument": "items"},
    }
    state_schema = {
        "tasks": {"type": "array", "items": {"type": "object"}},
        "notes": {"type": "array", "items": {"type": "object"}},
    }

    updates = [
        AgentResponseUpdate(
            contents=[
                Content.from_function_call(
                    name="generate_tasks",
                    call_id="call-tasks",
                    arguments=json.dumps({"steps": [{"description": "Task 1"}]}),
                ),
                Content.from_function_call(
                    name="generate_notes",
                    call_id="call-notes",
                    arguments=json.dumps({"items": [{"description": "Note 1"}]}),
                ),
            ],
            role="assistant",
        ),
    ]

    stub = StubAgent(updates=updates)
    agent = AgentFrameworkAgent(
        agent=stub,
        state_schema=state_schema,
        predict_state_config=predict_config,
        require_confirmation=True,
    )

    payload = {
        "thread_id": "thread-multi",
        "run_id": "run-multi",
        "messages": [{"role": "user", "content": "Generate tasks and notes"}],
        "state": {"tasks": [], "notes": []},
    }

    events = [event async for event in agent.run(payload)]

    # Find RUN_FINISHED event and verify multiple interrupts
    finished_events = [
        e
        for e in events
        if getattr(e, "type", None) == "RUN_FINISHED"
        or getattr(getattr(e, "type", None), "value", None) == "RUN_FINISHED"
    ]
    assert finished_events, f"Expected RUN_FINISHED event. Types: {[getattr(e, 'type', None) for e in events]}"
    finished = finished_events[-1]
    dumped = finished.model_dump(by_alias=True, exclude_none=True)
    assert "interrupt" not in dumped
    outcome = dumped.get("outcome")
    assert isinstance(outcome, dict)
    assert outcome.get("type") == "interrupt"
    interrupt = outcome.get("interrupts")
    assert isinstance(interrupt, list), "Expected interrupt metadata in RUN_FINISHED.outcome"
    assert len(interrupt) == 2, f"Expected 2 interrupts (one per tool), got {len(interrupt)}"

    # Verify both tool calls are represented in interrupt metadata
    interrupt_tool_names = {i["metadata"]["agent_framework"]["value"]["function_call"]["name"] for i in interrupt}
    assert interrupt_tool_names == {"generate_tasks", "generate_notes"}


async def test_run_agent_stream_suppresses_messages_snapshot_if_configured():
    """When emit_messages_snapshot=False, no terminal MessagesSnapshotEvent is yielded."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    updates = [
        AgentResponseUpdate(contents=[Content.from_text("Hello")], role="assistant"),
    ]

    stub = StubAgent(updates=updates)
    agent = AgentFrameworkAgent(
        agent=stub,
        emit_messages_snapshot=False,
    )

    payload = {
        "thread_id": "thread-1",
        "run_id": "run-1",
        "messages": [{"role": "user", "content": "Hi"}],
    }

    events = [event async for event in agent.run(payload)]

    # We should have TextMessageStart/Delta/End, but no MessagesSnapshot
    snapshot_events = [e for e in events if getattr(e, "type", None) == "MESSAGES_SNAPSHOT"]
    assert len(snapshot_events) == 0, "MessagesSnapshotEvent should be suppressed"

    # Still finishes normally
    finished_events = [
        e
        for e in events
        if getattr(e, "type", None) == "RUN_FINISHED"
        or getattr(getattr(e, "type", None), "value", None) == "RUN_FINISHED"
    ]
    assert len(finished_events) == 1


def test_emit_oauth_consent_request():
    """Test that oauth_consent_request content emits a CustomEvent."""
    content = Content.from_oauth_consent_request(
        consent_link="https://login.microsoftonline.com/consent",
    )
    flow = FlowState()
    events = _emit_content(content, flow)

    assert len(events) == 1
    assert isinstance(events[0], CustomEvent)
    assert events[0].name == "oauth_consent_request"
    assert events[0].value == {"consent_link": "https://login.microsoftonline.com/consent"}


def test_emit_oauth_consent_request_no_link():
    """A consent request without a link cannot be completed."""
    content = Content("oauth_consent_request")
    flow = FlowState()
    events = _emit_content(content, flow)

    assert len(events) == 1
    assert isinstance(events[0], RunErrorEvent)


@pytest.mark.parametrize("link", ["http://consent.example.com/authorize", "/authorize"])
async def test_run_rejects_invalid_oauth_consent_link(link: str) -> None:
    agent = StubAgent(
        updates=[
            AgentResponseUpdate(
                role="assistant",
                contents=[
                    Content.from_oauth_consent_request("https://consent.example.com/authorize"),
                    Content.from_oauth_consent_request(link),
                ],
            )
        ]
    )
    events = [
        event
        async for event in run_agent_stream(
            {"run_id": "consent", "thread_id": "thread", "messages": [{"role": "user", "content": "Connect"}]},
            agent,
            AgentConfig(),
        )
    ]

    assert isinstance(events[-1], RunErrorEvent)
    assert events[-1].code == "INVALID_OAUTH_CONSENT_LINK"
    assert all(event.type != "RUN_FINISHED" for event in events)
    assert not any(isinstance(event, CustomEvent) and event.name == "oauth_consent_request" for event in events)
    assert all(link not in event.model_dump_json() for event in events)


async def test_run_closes_agent_stream_after_invalid_oauth_consent_link() -> None:
    pulled_after_rejection = False
    cleaned_up = False

    async def _updates() -> AsyncIterator[AgentResponseUpdate]:
        nonlocal pulled_after_rejection
        yield AgentResponseUpdate(role="assistant", contents=[Content.from_oauth_consent_request("/authorize")])
        pulled_after_rejection = True
        yield AgentResponseUpdate(role="assistant", contents=[Content.from_text(text="late")])

    def _cleanup() -> None:
        nonlocal cleaned_up
        cleaned_up = True

    agent = StubAgent()
    agent.run = lambda *args, **kwargs: ResponseStream(_updates(), cleanup_hooks=[_cleanup])  # type: ignore[method-assign]

    events = [
        event
        async for event in run_agent_stream(
            {"run_id": "consent", "thread_id": "thread", "messages": [{"role": "user", "content": "Connect"}]},
            agent,
            AgentConfig(),
        )
    ]

    assert isinstance(events[-1], RunErrorEvent)
    assert cleaned_up
    assert not pulled_after_rejection


# ============================================================================
# Tests for MCP tool call, MCP tool result, and text reasoning event emission
# ============================================================================


class TestEmitMcpToolCall:
    """Tests for _emit_mcp_tool_call function."""

    def test_produces_start_and_args_events(self):
        """MCP tool call emits ToolCallStart + ToolCallArgs events."""
        flow = FlowState()
        _emit_text(Content.from_text("Before MCP call."), flow)
        text_message_id = flow.message_id
        content = Content.from_mcp_server_tool_call(
            call_id="mcp_call_1",
            tool_name="search",
            server_name="brave",
            arguments={"query": "weather"},
        )

        events = _emit_mcp_tool_call(content, flow)

        assert len(events) == 2
        assert events[0].type == "TOOL_CALL_START"
        assert events[0].tool_call_id == "mcp_call_1"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert events[0].tool_call_name == "search"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert events[1].type == "TOOL_CALL_ARGS"
        assert events[1].tool_call_id == "mcp_call_1"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert "weather" in events[1].delta  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        snapshot = _build_messages_snapshot(flow, [])
        kinds = _snapshot_kinds(snapshot)
        assert [kind for kind, _ in kinds] == ["text", "tool_calls"]
        assert events[0].parent_message_id == kinds[1][1]["id"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert events[0].parent_message_id != text_message_id  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def test_tracks_in_flow_state(self):
        """MCP tool call is tracked in flow.pending_tool_calls and tool_calls_by_id."""
        flow = FlowState()
        content = Content.from_mcp_server_tool_call(
            call_id="mcp_call_2",
            tool_name="get_file",
            arguments='{"path": "/tmp/test.txt"}',
        )

        _emit_mcp_tool_call(content, flow)

        assert len(flow.pending_tool_calls) == 1
        assert flow.pending_tool_calls[0]["id"] == "mcp_call_2"
        assert "mcp_call_2" in flow.tool_calls_by_id
        assert flow.tool_calls_by_id["mcp_call_2"]["function"]["name"] == "get_file"
        assert flow.tool_calls_by_id["mcp_call_2"]["function"]["arguments"] == '{"path": "/tmp/test.txt"}'

    def test_no_server_name_uses_tool_name_only(self):
        """Without server_name, display name is just tool_name."""
        flow = FlowState()
        content = Content.from_mcp_server_tool_call(
            call_id="mcp_call_3",
            tool_name="list_files",
        )

        events = _emit_mcp_tool_call(content, flow)

        assert events[0].tool_call_name == "list_files"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def test_no_arguments_skips_args_event(self):
        """No arguments produces only ToolCallStart, no ToolCallArgs."""
        flow = FlowState()
        content = Content.from_mcp_server_tool_call(
            call_id="mcp_call_4",
            tool_name="ping",
        )

        events = _emit_mcp_tool_call(content, flow)

        assert len(events) == 1
        assert events[0].type == "TOOL_CALL_START"

    def test_generates_id_when_missing(self):
        """A tool_call_id is generated when call_id is None."""
        flow = FlowState()
        content = Content(type="mcp_server_tool_call", tool_name="test_tool")

        events = _emit_mcp_tool_call(content, flow)

        assert len(events) >= 1
        assert events[0].tool_call_id is not None  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert events[0].tool_call_id != ""  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert events[0].tool_call_name == "test_tool"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def test_missing_tool_name_falls_back_to_mcp_tool(self):
        """When tool_name is None, the fallback 'mcp_tool' is used."""
        flow = FlowState()
        content = Content(type="mcp_server_tool_call")

        events = _emit_mcp_tool_call(content, flow)

        assert len(events) >= 1
        assert events[0].tool_call_name == "mcp_tool"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


class TestEmitMcpToolResult:
    """Tests for _emit_mcp_tool_result function."""

    def test_produces_end_and_result_events(self):
        """MCP tool result emits ToolCallEnd + ToolCallResult events."""
        flow = FlowState()
        _open_tool_call(flow, "mcp_call_1", name="mcp_tool")
        content = Content.from_mcp_server_tool_result(
            call_id="mcp_call_1",
            output={"results": [{"title": "Weather", "url": "https://example.com"}]},
        )

        events = _emit_mcp_tool_result(content, flow)

        assert len(events) == 2
        assert events[0].type == "TOOL_CALL_END"
        assert events[0].tool_call_id == "mcp_call_1"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert events[1].type == "TOOL_CALL_RESULT"
        assert events[1].tool_call_id == "mcp_call_1"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert "Weather" in events[1].content  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def test_tracks_in_flow_state(self):
        """MCP tool result is tracked in flow.tool_results and tool_calls_ended."""
        flow = FlowState()
        content = Content.from_mcp_server_tool_result(
            call_id="mcp_call_5",
            output="Success",
        )

        _emit_mcp_tool_result(content, flow)

        assert "mcp_call_5" in flow.tool_calls_ended
        assert len(flow.tool_results) == 1
        assert flow.tool_results[0]["toolCallId"] == "mcp_call_5"
        assert flow.tool_results[0]["content"] == "Success"

    def test_no_call_id_returns_empty(self):
        """Missing call_id returns empty events list with a warning."""
        flow = FlowState()
        content = Content(type="mcp_server_tool_result", output="data")

        events = _emit_mcp_tool_result(content, flow)

        assert events == []

    def test_serializes_non_string_output(self):
        """Non-string output is serialized to JSON."""
        flow = FlowState()
        _open_tool_call(flow, "mcp_call_6", name="mcp_tool")
        content = Content.from_mcp_server_tool_result(
            call_id="mcp_call_6",
            output={"key": "value", "count": 42},
        )

        events = _emit_mcp_tool_result(content, flow)

        result_event = events[1]
        assert isinstance(result_event.content, str)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert '"key": "value"' in result_event.content  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def test_output_none_falls_back_to_empty_string(self):
        """When output is None (default), the result content is an empty string."""
        flow = FlowState()
        _open_tool_call(flow, "mcp_call_none", name="mcp_tool")
        content = Content(type="mcp_server_tool_result", call_id="mcp_call_none")

        events = _emit_mcp_tool_result(content, flow)

        assert len(events) == 2
        assert events[1].type == "TOOL_CALL_RESULT"
        assert events[1].content == ""  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def test_resets_flow_state_like_emit_tool_result(self):
        """MCP tool result performs same FlowState cleanup as _emit_tool_result."""
        flow = FlowState()
        flow.tool_call_id = "mcp_call_7"
        flow.tool_call_name = "brave/search"
        flow.message_id = "open-msg-456"
        flow.accumulated_text = "Let me search for that..."

        content = Content.from_mcp_server_tool_result(
            call_id="mcp_call_7",
            output="search results",
        )

        events = _emit_mcp_tool_result(content, flow)

        assert flow.tool_call_id is None
        assert flow.tool_call_name is None
        assert flow.message_id is None
        assert flow.accumulated_text == ""

        text_end_events = [e for e in events if isinstance(e, TextMessageEndEvent)]
        assert len(text_end_events) == 1
        assert text_end_events[0].message_id == "open-msg-456"

    def test_no_open_message_skips_text_end(self):
        """MCP tool result without open text message skips TextMessageEndEvent."""
        flow = FlowState()
        flow.message_id = None

        content = Content.from_mcp_server_tool_result(
            call_id="mcp_call_8",
            output="result",
        )

        events = _emit_mcp_tool_result(content, flow)

        text_end_events = [e for e in events if isinstance(e, TextMessageEndEvent)]
        assert len(text_end_events) == 0

    def test_predictive_handler_emits_state_snapshot(self):
        """MCP tool result applies pending updates and emits StateSnapshotEvent when predictive_handler is set."""
        from unittest.mock import MagicMock

        from ag_ui.core import StateSnapshotEvent

        flow = FlowState()
        flow.current_state = {"doc": "hello"}
        content = Content.from_mcp_server_tool_result(
            call_id="mcp_call_9",
            output="done",
        )

        handler = MagicMock()
        events = _emit_mcp_tool_result(content, flow, predictive_handler=handler)

        handler.apply_pending_updates.assert_called_once()
        snapshot_events = [e for e in events if isinstance(e, StateSnapshotEvent)]
        assert len(snapshot_events) == 1
        assert snapshot_events[0].snapshot == {"doc": "hello"}


class TestEmitTextReasoning:
    """Tests for _emit_text_reasoning function."""

    def test_produces_reasoning_events(self):
        """Text reasoning emits the full reasoning event sequence."""
        content = Content.from_text_reasoning(
            id="reason_1",
            text="The user is asking about weather, so I should call the weather tool.",
        )

        events = _emit_text_reasoning(content)

        assert len(events) == 5
        assert isinstance(events[0], ReasoningStartEvent)
        assert events[0].message_id == "reason_1"
        assert isinstance(events[1], ReasoningMessageStartEvent)
        assert events[1].message_id == "reason_1"
        assert events[1].role == "reasoning"
        assert isinstance(events[2], ReasoningMessageContentEvent)
        assert events[2].message_id == "reason_1"
        assert events[2].delta == "The user is asking about weather, so I should call the weather tool."
        assert isinstance(events[3], ReasoningMessageEndEvent)
        assert events[3].message_id == "reason_1"
        assert isinstance(events[4], ReasoningEndEvent)
        assert events[4].message_id == "reason_1"

    def test_protected_data_emits_encrypted_value_event(self):
        """protected_data is emitted as a ReasoningEncryptedValueEvent."""
        content = Content.from_text_reasoning(
            id="reason_2",
            text="visible reasoning",
            protected_data="encrypted metadata",
        )

        events = _emit_text_reasoning(content)

        encrypted_events = [e for e in events if isinstance(e, ReasoningEncryptedValueEvent)]
        assert len(encrypted_events) == 1
        assert encrypted_events[0].subtype == "message"
        assert encrypted_events[0].entity_id == "reason_2"
        assert encrypted_events[0].encrypted_value == "encrypted metadata"

    def test_protected_data_only_emits_event(self):
        """Content with only protected_data (no text) still emits reasoning events."""
        content = Content.from_text_reasoning(
            protected_data="encrypted reasoning content",
        )

        events = _emit_text_reasoning(content)

        # Should have start, msg_start, msg_end, encrypted_value, end (no content event)
        assert len(events) == 5
        assert isinstance(events[0], ReasoningStartEvent)
        assert isinstance(events[1], ReasoningMessageStartEvent)
        assert isinstance(events[2], ReasoningMessageEndEvent)
        assert isinstance(events[3], ReasoningEncryptedValueEvent)
        assert events[3].encrypted_value == "encrypted reasoning content"
        assert isinstance(events[4], ReasoningEndEvent)

    def test_empty_text_and_no_protected_data_returns_empty(self):
        """Empty text and no protected_data returns no events."""
        content = Content.from_text_reasoning()

        events = _emit_text_reasoning(content)

        assert events == []

    def test_generates_message_id_when_missing(self):
        """When id is None, a message_id is generated."""
        content = Content.from_text_reasoning(text="thinking...")

        events = _emit_text_reasoning(content)

        assert len(events) == 5
        assert events[0].message_id is not None  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        assert events[0].message_id != ""  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        # All events share the same message_id
        assert events[1].message_id == events[0].message_id  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


class TestEmitContentMcpRouting:
    """Tests that _emit_content correctly routes MCP and reasoning types."""

    def test_routes_mcp_server_tool_call(self):
        """_emit_content dispatches mcp_server_tool_call to _emit_mcp_tool_call."""
        flow = FlowState()
        content = Content.from_mcp_server_tool_call(
            call_id="route_test_1",
            tool_name="test_tool",
            server_name="test_server",
        )

        events = _emit_content(content, flow)

        assert len(events) >= 1
        assert events[0].type == "TOOL_CALL_START"
        assert events[0].tool_call_name == "test_tool"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def test_routes_mcp_server_tool_result(self):
        """_emit_content dispatches mcp_server_tool_result to _emit_mcp_tool_result."""
        flow = FlowState()
        _open_tool_call(flow, "route_test_2", name="mcp_tool")
        content = Content.from_mcp_server_tool_result(
            call_id="route_test_2",
            output="result data",
        )

        events = _emit_content(content, flow)

        assert len(events) == 2
        assert events[0].type == "TOOL_CALL_END"
        assert events[1].type == "TOOL_CALL_RESULT"

    def test_routes_text_reasoning(self):
        """_emit_content dispatches text_reasoning to _emit_text_reasoning."""
        flow = FlowState()
        content = Content.from_text_reasoning(text="I need to think about this...")

        events = _emit_content(content, flow)

        # Streaming pattern: Start + MessageStart + Content (no End events yet)
        assert len(events) == 3
        assert isinstance(events[0], ReasoningStartEvent)
        assert isinstance(events[1], ReasoningMessageStartEvent)
        assert isinstance(events[2], ReasoningMessageContentEvent)


class TestReasoningInSnapshot:
    """Tests for reasoning message inclusion in MESSAGES_SNAPSHOT."""

    def test_reasoning_persisted_to_flow_state(self):
        """_emit_text_reasoning with flow persists reasoning into flow.reasoning_messages."""
        flow = FlowState()
        content = Content.from_text_reasoning(
            id="reason_persist",
            text="Let me think step by step.",
        )

        _emit_text_reasoning(content, flow)

        assert len(flow.reasoning_messages) == 1
        assert flow.reasoning_messages[0]["id"] == "reason_persist"
        assert flow.reasoning_messages[0]["role"] == "reasoning"
        assert flow.reasoning_messages[0]["content"] == "Let me think step by step."
        assert "encryptedValue" not in flow.reasoning_messages[0]

    def test_reasoning_with_encrypted_value_persisted(self):
        """Reasoning with protected_data preserves encryptedValue in flow state."""
        flow = FlowState()
        content = Content.from_text_reasoning(
            id="reason_enc",
            text="visible reasoning",
            protected_data="encrypted-data-123",
        )

        _emit_text_reasoning(content, flow)

        assert len(flow.reasoning_messages) == 1
        assert flow.reasoning_messages[0]["encryptedValue"] == "encrypted-data-123"

    def test_snapshot_includes_reasoning(self):
        """_build_messages_snapshot includes reasoning messages from flow state."""
        from agent_framework_ag_ui._agent_run import _build_messages_snapshot

        flow = FlowState()
        flow.accumulated_text = "Here is my answer."
        flow.reasoning_messages = [
            {"id": "r1", "role": "reasoning", "content": "Thinking..."},
        ]

        snapshot = _build_messages_snapshot(flow, [])

        roles = [_message_role(m) for m in snapshot.messages]
        assert "reasoning" in roles

    def test_snapshot_preserves_reasoning_encrypted_value(self):
        """Snapshot reasoning with encryptedValue is preserved end-to-end."""
        from agent_framework_ag_ui._agent_run import _build_messages_snapshot

        flow = FlowState()
        content = Content.from_text_reasoning(
            id="reason_e2e",
            text="visible",
            protected_data="secret-data",
        )
        _emit_text_reasoning(content, flow)

        text_content = Content.from_text("Final answer.")
        _emit_text(text_content, flow)

        snapshot = _build_messages_snapshot(flow, [])

        reasoning_msgs = [m for m in snapshot.messages if _message_role(m) == "reasoning"]
        assert len(reasoning_msgs) == 1
        msg = reasoning_msgs[0]
        if isinstance(msg, dict):
            assert msg["content"] == "visible"
            assert msg["encryptedValue"] == "secret-data"

    def test_emit_content_routes_reasoning_with_flow(self):
        """_emit_content passes flow to _emit_text_reasoning for persistence."""
        flow = FlowState()
        content = Content.from_text_reasoning(text="routed reasoning")

        _emit_content(content, flow)

        assert len(flow.reasoning_messages) == 1
        assert flow.reasoning_messages[0]["content"] == "routed reasoning"

    def test_reasoning_without_flow_does_not_error(self):
        """Calling _emit_text_reasoning without flow still works (backward compat)."""
        content = Content.from_text_reasoning(text="no flow")

        events = _emit_text_reasoning(content)

        assert len(events) == 5
        assert isinstance(events[0], ReasoningStartEvent)

    def test_snapshot_reasoning_ordering(self):
        """Reasoning keeps its streamed position in the snapshot."""
        from agent_framework_ag_ui._agent_run import _build_messages_snapshot

        flow = FlowState()
        reasoning_content = Content.from_text_reasoning(id="r1", text="Thinking...")
        _emit_text_reasoning(reasoning_content, flow)

        text_content = Content.from_text("Answer")
        _emit_text(text_content, flow)

        snapshot = _build_messages_snapshot(flow, [{"id": "u1", "role": "user", "content": "Hi"}])

        # reasoning streamed before the answer, so it snapshots before it too
        assert len(snapshot.messages) == 3
        roles = [_message_role(m) for m in snapshot.messages]
        assert roles == ["user", "reasoning", "assistant"]

    def test_reasoning_accumulates_incremental_deltas(self):
        """Multiple reasoning deltas with the same id accumulate into one entry."""
        flow = FlowState()
        content1 = Content.from_text_reasoning(id="reason_inc", text="First ")
        content2 = Content.from_text_reasoning(id="reason_inc", text="second ")
        content3 = Content.from_text_reasoning(id="reason_inc", text="third.")

        _emit_text_reasoning(content1, flow)
        _emit_text_reasoning(content2, flow)
        _emit_text_reasoning(content3, flow)

        assert len(flow.reasoning_messages) == 1
        assert flow.reasoning_messages[0]["id"] == "reason_inc"
        assert flow.reasoning_messages[0]["content"] == "First second third."

    def test_reasoning_accumulates_distinct_message_ids(self):
        """Reasoning entries with different ids are stored separately."""
        flow = FlowState()
        content_a = Content.from_text_reasoning(id="a", text="alpha")
        content_b = Content.from_text_reasoning(id="b", text="beta")

        _emit_text_reasoning(content_a, flow)
        _emit_text_reasoning(content_b, flow)

        assert len(flow.reasoning_messages) == 2
        assert flow.reasoning_messages[0]["content"] == "alpha"
        assert flow.reasoning_messages[1]["content"] == "beta"

    def test_reasoning_encrypted_value_updated_on_later_delta(self):
        """encryptedValue is set even when it arrives with a later delta."""
        flow = FlowState()
        content1 = Content.from_text_reasoning(id="enc_late", text="part1 ")
        content2 = Content.from_text_reasoning(id="enc_late", text="part2", protected_data="encrypted-payload")

        _emit_text_reasoning(content1, flow)
        _emit_text_reasoning(content2, flow)

        assert len(flow.reasoning_messages) == 1
        assert flow.reasoning_messages[0]["content"] == "part1 part2"
        assert flow.reasoning_messages[0]["encryptedValue"] == "encrypted-payload"

    def test_reasoning_done_after_deltas_does_not_duplicate(self):
        """A done-style content arriving after deltas does not duplicate accumulated text.

        The upstream client should skip done events when deltas preceded them,
        but if one leaks through, the accumulator must not double-append.
        This test verifies that only the delta-produced text is stored.
        """
        flow = FlowState()
        msg_id = "reason_dedup"

        delta1 = Content.from_text_reasoning(id=msg_id, text="Hello ")
        delta2 = Content.from_text_reasoning(id=msg_id, text="world")

        _emit_text_reasoning(delta1, flow)
        _emit_text_reasoning(delta2, flow)

        # Accumulated text should equal the concatenation of deltas only
        assert len(flow.reasoning_messages) == 1
        assert flow.reasoning_messages[0]["content"] == "Hello world"
        assert flow.reasoning_messages[0]["id"] == msg_id

    def test_reasoning_deltas_emit_one_content_event_each(self):
        """Each reasoning delta emits exactly one ReasoningMessageContentEvent
        within a single Start/End sequence (streaming pattern)."""
        flow = FlowState()
        msg_id = "reason_evt"

        delta1 = Content.from_text_reasoning(id=msg_id, text="Think ")
        delta2 = Content.from_text_reasoning(id=msg_id, text="hard")

        events1 = _emit_text_reasoning(delta1, flow)
        events2 = _emit_text_reasoning(delta2, flow)
        close_events = _close_reasoning_block(flow)

        all_events = events1 + events2 + close_events
        content_events = [e for e in all_events if isinstance(e, ReasoningMessageContentEvent)]

        assert len(content_events) == 2
        assert content_events[0].delta == "Think "
        assert content_events[1].delta == "hard"

        # Streaming pattern: one Start/End sequence wrapping both content events
        start_events = [e for e in all_events if isinstance(e, ReasoningStartEvent)]
        end_events = [e for e in all_events if isinstance(e, ReasoningEndEvent)]
        msg_start_events = [e for e in all_events if isinstance(e, ReasoningMessageStartEvent)]
        msg_end_events = [e for e in all_events if isinstance(e, ReasoningMessageEndEvent)]
        assert len(start_events) == 1
        assert len(end_events) == 1
        assert len(msg_start_events) == 1
        assert len(msg_end_events) == 1

    def test_reasoning_streaming_event_order(self):
        """Streaming reasoning emits Start once, then Content per delta, then End on close."""
        flow = FlowState()
        msg_id = "reason_order"

        d1 = Content.from_text_reasoning(id=msg_id, text="A ")
        d2 = Content.from_text_reasoning(id=msg_id, text="B ")
        d3 = Content.from_text_reasoning(id=msg_id, text="C")

        events = []
        events.extend(_emit_text_reasoning(d1, flow))
        events.extend(_emit_text_reasoning(d2, flow))
        events.extend(_emit_text_reasoning(d3, flow))
        events.extend(_close_reasoning_block(flow))

        assert isinstance(events[0], ReasoningStartEvent)
        assert isinstance(events[1], ReasoningMessageStartEvent)
        assert isinstance(events[2], ReasoningMessageContentEvent)
        assert events[2].delta == "A "
        assert isinstance(events[3], ReasoningMessageContentEvent)
        assert events[3].delta == "B "
        assert isinstance(events[4], ReasoningMessageContentEvent)
        assert events[4].delta == "C"
        assert isinstance(events[5], ReasoningMessageEndEvent)
        assert isinstance(events[6], ReasoningEndEvent)
        assert len(events) == 7

    def test_close_reasoning_block_noop_when_not_open(self):
        """_close_reasoning_block returns empty list when no reasoning block is open."""
        flow = FlowState()
        assert _close_reasoning_block(flow) == []

    def test_close_reasoning_block_resets_state(self):
        """_close_reasoning_block clears reasoning_message_id."""
        flow = FlowState()
        _emit_text_reasoning(Content.from_text_reasoning(id="r1", text="x"), flow)
        assert flow.reasoning_message_id == "r1"

        _close_reasoning_block(flow)
        assert flow.reasoning_message_id is None

    def test_emit_content_closes_reasoning_on_text(self):
        """Switching from reasoning to text content auto-closes reasoning block."""
        flow = FlowState()
        reasoning = Content.from_text_reasoning(id="r1", text="thinking")
        text = Content.from_text("answer")

        r_events = _emit_content(reasoning, flow)
        t_events = _emit_content(text, flow)

        # reasoning events: Start + MsgStart + Content
        assert isinstance(r_events[0], ReasoningStartEvent)
        # text events should start with reasoning End events
        assert isinstance(t_events[0], ReasoningMessageEndEvent)
        assert isinstance(t_events[1], ReasoningEndEvent)
        # then text start

        assert isinstance(t_events[2], TextMessageStartEvent)
        assert isinstance(t_events[3], TextMessageContentEvent)

    def test_reasoning_distinct_ids_close_previous_block(self):
        """Emitting reasoning with a new message_id auto-closes the previous block."""
        flow = FlowState()
        c1 = Content.from_text_reasoning(id="block1", text="first")
        c2 = Content.from_text_reasoning(id="block2", text="second")

        events1 = _emit_text_reasoning(c1, flow)
        events2 = _emit_text_reasoning(c2, flow)
        close = _close_reasoning_block(flow)

        # events1: Start(block1) + MsgStart(block1) + Content(block1)
        assert events1[0].message_id == "block1"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        # events2: MsgEnd(block1) + End(block1) + Start(block2) + MsgStart(block2) + Content(block2)
        assert isinstance(events2[0], ReasoningMessageEndEvent)
        assert events2[0].message_id == "block1"
        assert isinstance(events2[1], ReasoningEndEvent)
        assert events2[1].message_id == "block1"
        assert isinstance(events2[2], ReasoningStartEvent)
        assert events2[2].message_id == "block2"
        # close: MsgEnd(block2) + End(block2)
        assert isinstance(close[0], ReasoningMessageEndEvent)
        assert close[0].message_id == "block2"


class TestReasoningEventRole:
    """Tests that reasoning events use role='reasoning' per AG-UI spec."""

    def test_reasoning_role_without_flow(self):
        """ReasoningMessageStartEvent uses role='reasoning' in non-flow mode."""
        content = Content.from_text_reasoning(
            id="reason_role_1",
            text="Thinking about the question.",
        )

        events = _emit_text_reasoning(content)

        msg_starts = [e for e in events if isinstance(e, ReasoningMessageStartEvent)]
        assert len(msg_starts) == 1
        assert msg_starts[0].role == "reasoning"

    def test_reasoning_role_with_flow(self):
        """ReasoningMessageStartEvent uses role='reasoning' in streaming flow mode."""
        flow = FlowState()
        content = Content.from_text_reasoning(
            id="reason_role_2",
            text="Reasoning in streaming mode.",
        )

        events = _emit_text_reasoning(content, flow)

        msg_starts = [e for e in events if isinstance(e, ReasoningMessageStartEvent)]
        assert len(msg_starts) == 1
        assert msg_starts[0].role == "reasoning"


async def test_session_id_matches_thread_id():
    """Session created by run_agent_stream uses the client thread_id as session_id."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    stub = StubAgent()
    agent = AgentFrameworkAgent(agent=stub)

    payload = {
        "thread_id": "my-thread-123",
        "run_id": "run-1",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    _ = [event async for event in agent.run(payload)]

    assert stub.last_session is not None
    assert stub.last_session.session_id == "my-thread-123"


async def test_session_id_matches_camel_case_thread_id():
    """Session uses threadId (camelCase) as session_id when snake_case is absent."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    stub = StubAgent()
    agent = AgentFrameworkAgent(agent=stub)

    payload = {
        "threadId": "camel-thread-456",
        "run_id": "run-2",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    _ = [event async for event in agent.run(payload)]

    assert stub.last_session is not None
    assert stub.last_session.session_id == "camel-thread-456"


async def test_session_id_matches_thread_id_with_service_session():
    """Session uses thread_id as session_id even when use_service_session is enabled."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    stub = StubAgent()
    agent = AgentFrameworkAgent(
        agent=stub,
        use_service_session=True,
        service_session_id_from_thread_id=True,
    )

    payload = {
        "thread_id": "service-thread-789",
        "run_id": "run-3",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    _ = [event async for event in agent.run(payload)]

    assert stub.last_session is not None
    assert stub.last_session.session_id == "service-thread-789"
    assert stub.last_session.service_session_id == "service-thread-789"


async def test_scoped_session_id_preserves_service_session_id_thread_compatibility():
    """Trusted scope changes internal identity without changing the provider continuation compatibility id."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    stub = StubAgent()
    agent = AgentFrameworkAgent(
        agent=stub,
        use_service_session=True,
        service_session_id_from_thread_id=True,
        snapshot_store=InMemoryAGUIThreadSnapshotStore(),
    )

    payload = {
        "thread_id": "service-thread-789",
        "run_id": "run-scoped-service",
        "__ag_ui_snapshot_scope": "tenant-a",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    events = [event async for event in agent.run(payload)]

    assert stub.last_session is not None
    assert stub.last_session.session_id != "service-thread-789"
    assert stub.last_session.service_session_id == "service-thread-789"
    assert events[0].thread_id == "service-thread-789"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert events[-1].thread_id == "service-thread-789"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_scoped_session_id_supports_deprecated_legacy_mapping():
    """The explicit migration escape hatch warns and preserves the raw internal session id."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    stub = StubAgent()
    with pytest.warns(DeprecationWarning, match="legacy_session_id_from_thread_id=True is deprecated"):
        agent = AgentFrameworkAgent(
            agent=stub,
            snapshot_store=InMemoryAGUIThreadSnapshotStore(),
            legacy_session_id_from_thread_id=True,
        )

    payload = {
        "thread_id": "legacy-thread",
        "run_id": "run-legacy-session",
        "__ag_ui_snapshot_scope": "tenant-a",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    _ = [event async for event in agent.run(payload)]

    assert stub.last_session is not None
    assert stub.last_session.session_id == "legacy-thread"


async def test_scoped_session_id_is_used_to_create_service_conversation():
    """Provider-owned conversation creation uses the scope-isolated internal session id."""
    from agent_framework import AgentSession

    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    stub = StubAgent()
    created_session_ids: list[str] = []

    def create_conversation(*, session_id: str) -> AgentSession:
        created_session_ids.append(session_id)
        return AgentSession(session_id=session_id, service_session_id="provider-conversation")

    setattr(stub, "create_conversation", create_conversation)
    agent = AgentFrameworkAgent(
        agent=stub,
        use_service_session=True,
        snapshot_store=InMemoryAGUIThreadSnapshotStore(),
    )
    payload = {
        "thread_id": "service-thread-789",
        "run_id": "run-create-scoped-service",
        "__ag_ui_snapshot_scope": "tenant-a",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    _ = [event async for event in agent.run(payload)]

    assert len(created_session_ids) == 1
    assert created_session_ids[0] != "service-thread-789"
    assert stub.last_session is not None
    assert stub.last_session.session_id == created_session_ids[0]
    assert stub.last_session.service_session_id == "provider-conversation"


async def test_session_id_generated_when_no_thread_id():
    """Session gets a generated UUID as session_id when no thread_id is provided."""
    import uuid

    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    stub = StubAgent()
    agent = AgentFrameworkAgent(agent=stub)

    payload = {
        "run_id": "run-4",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    _ = [event async for event in agent.run(payload)]

    assert stub.last_session is not None
    # Should be a valid UUID (auto-generated)
    uuid.UUID(stub.last_session.session_id)


async def test_service_session_no_thread_id_generates_uuid():
    """With use_service_session=True and no thread_id, session_id is a UUID and service_session_id is None."""
    import uuid

    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    stub = StubAgent()
    agent = AgentFrameworkAgent(
        agent=stub,
        use_service_session=True,
        service_session_id_from_thread_id=True,
    )

    payload = {
        "run_id": "run-5",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    _ = [event async for event in agent.run(payload)]

    assert stub.last_session is not None
    # session_id should be a valid auto-generated UUID
    uuid.UUID(stub.last_session.session_id)
    # service_session_id should be None since no thread_id was supplied
    assert stub.last_session.service_session_id is None


async def test_provider_owned_service_session_requires_snapshot_persistence():
    """Provider-owned continuation needs private snapshot storage across AG-UI requests."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    agent = AgentFrameworkAgent(agent=StubAgent(), use_service_session=True)

    with pytest.raises(ValueError, match="requires snapshot persistence"):
        _ = [
            event
            async for event in agent.run(
                {
                    "thread_id": "frontend-thread",
                    "run_id": "run-6",
                    "messages": [{"role": "user", "content": "Hello"}],
                }
            )
        ]


async def test_service_session_rejects_disabled_provider_storage():
    """Service-session continuation cannot work when provider storage is disabled."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    agent = AgentFrameworkAgent(
        agent=StubAgent(default_options={"store": False}),
        use_service_session=True,
        snapshot_store=InMemoryAGUIThreadSnapshotStore(),
    )

    with pytest.raises(ValueError, match="requires provider storage"):
        _ = [
            event
            async for event in agent.run(
                {
                    "thread_id": "frontend-thread",
                    "run_id": "run-store-false",
                    "__ag_ui_snapshot_scope": "test",
                    "messages": [{"role": "user", "content": "Hello"}],
                }
            )
        ]


@pytest.mark.parametrize("failure_mode", ["stream", "result_hook"])
async def test_finish_reason_and_trailing_usage_do_not_persist_invalidated_model_output(
    failure_mode: str,
) -> None:
    """A yielded finish reason is not durable until the run reaches a successful safe point."""
    from agent_framework_ag_ui import AgentFrameworkAgent, AGUIThreadSnapshot, InMemoryAGUIThreadSnapshotStore

    invalidated = ResponseInvalidatedException("provider invalidated partial response output")
    function_call = Content.from_function_call(call_id="c1", name="lookup", arguments={})
    stub = StubAgent()
    original_run = stub.run

    def invalidating_run(*args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("stream", False):
            return original_run(*args, **kwargs)

        async def updates():
            yield AgentResponseUpdate(
                contents=[function_call],
                role="assistant",
                finish_reason="tool_calls",
            )
            yield AgentResponseUpdate(
                contents=[
                    Content.from_usage(
                        {
                            "input_token_count": 1,
                            "output_token_count": 1,
                            "total_token_count": 2,
                        }
                    )
                ],
                role="assistant",
            )
            if failure_mode == "stream":
                raise invalidated

        stream = ResponseStream(updates(), finalizer=AgentResponse.from_updates)
        if failure_mode == "result_hook":

            def invalidate_result(response: AgentResponse[Any]) -> None:
                del response
                raise invalidated

            stream.with_result_hook(invalidate_result)
        return stream

    stub.run = invalidating_run  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]
    store = InMemoryAGUIThreadSnapshotStore()
    await store.save(
        scope="tenant-a",
        thread_id="invalidated-thread",
        snapshot=AGUIThreadSnapshot(
            messages=[{"id": "baseline", "role": "user", "content": "Persisted baseline"}],
        ),
    )
    agent = AgentFrameworkAgent(agent=stub, snapshot_store=store)

    with pytest.raises(ResponseInvalidatedException, match="provider invalidated"):
        _ = [
            event
            async for event in agent.run(
                {
                    "thread_id": "invalidated-thread",
                    "run_id": f"invalidated-{failure_mode}",
                    "__ag_ui_snapshot_scope": "tenant-a",
                    "messages": [{"role": "user", "content": "Start"}],
                }
            )
        ]

    snapshot = await store.get(scope="tenant-a", thread_id="invalidated-thread")
    assert snapshot is not None
    assert snapshot.messages == [{"id": "baseline", "role": "user", "content": "Persisted baseline"}]
    assert "c1" not in str(snapshot.messages)


async def test_tool_result_safe_point_excludes_unfinalized_sibling_output() -> None:
    """Intermediate result snapshots retain completed groups but omit sibling model output."""
    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    invalidated = ResponseInvalidatedException("provider invalidated result update")
    function_call = Content.from_function_call(call_id="safe-call", name="lookup", arguments={})
    stub = StubAgent()
    original_run = stub.run

    def invalidating_run(*args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("stream", False):
            return original_run(*args, **kwargs)

        async def updates():
            yield AgentResponseUpdate(
                contents=[function_call],
                role="assistant",
                finish_reason="tool_calls",
            )
            yield AgentResponseUpdate(
                contents=[
                    Content.from_text(text="unfinalized sibling text"),
                    Content.from_text_reasoning(id="unsafe-reasoning", text="unfinalized reasoning"),
                    Content.from_function_result(call_id="safe-call", result="completed tool output"),
                ],
                role="tool",
            )

        stream = ResponseStream(updates(), finalizer=AgentResponse.from_updates)

        def invalidate_result(response: AgentResponse[Any]) -> None:
            del response
            raise invalidated

        return stream.with_result_hook(invalidate_result)

    stub.run = invalidating_run  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]
    store = InMemoryAGUIThreadSnapshotStore()
    agent = AgentFrameworkAgent(agent=stub, snapshot_store=store)

    with pytest.raises(ResponseInvalidatedException, match="provider invalidated"):
        _ = [
            event
            async for event in agent.run(
                {
                    "thread_id": "safe-projection-thread",
                    "run_id": "safe-projection-run",
                    "__ag_ui_snapshot_scope": "tenant-a",
                    "messages": [{"role": "user", "content": "Start"}],
                }
            )
        ]

    snapshot = await store.get(scope="tenant-a", thread_id="safe-projection-thread")
    assert snapshot is not None
    serialized = str(snapshot.messages)
    assert "safe-call" in serialized
    assert "completed tool output" in serialized
    assert "unfinalized sibling text" not in serialized
    assert "unfinalized reasoning" not in serialized


async def test_snapshot_is_saved_after_tool_result_without_finish_reason():
    """A completed tool-result batch is durable even when its update has no finish reason."""
    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    release = asyncio.Event()
    tool_result_saved = asyncio.Event()

    class RecordingStore(InMemoryAGUIThreadSnapshotStore):
        async def save(self, **kwargs: Any) -> None:
            await super().save(**kwargs)
            snapshot = kwargs["snapshot"]
            if "tool-output" in str(snapshot.messages):
                tool_result_saved.set()

    stub = StubAgent()
    original_run = stub.run

    def blocking_run(*args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("stream", False):
            return original_run(*args, **kwargs)

        async def updates():
            yield AgentResponseUpdate(
                contents=[Content.from_function_call(call_id="call-1", name="lookup", arguments={})],
                role="assistant",
                finish_reason="tool_calls",
            )
            yield AgentResponseUpdate(
                contents=[Content.from_function_result(call_id="call-1", result="tool-output")],
                role="tool",
            )
            await release.wait()
            yield AgentResponseUpdate(
                contents=[Content.from_text(text="done")],
                role="assistant",
                finish_reason="stop",
            )

        return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

    stub.run = blocking_run  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]
    store = RecordingStore()
    agent = AgentFrameworkAgent(agent=stub, snapshot_store=store)
    payload = {
        "thread_id": "tool-safe-point-thread",
        "run_id": "tool-safe-point-run",
        "__ag_ui_snapshot_scope": "tenant-a",
        "messages": [{"role": "user", "content": "Start"}],
    }

    async def collect_events() -> list[Any]:
        return [event async for event in agent.run(payload)]

    run_task = asyncio.create_task(collect_events())
    await asyncio.wait_for(tool_result_saved.wait(), timeout=5)

    safe_snapshot = await store.get(scope="tenant-a", thread_id="tool-safe-point-thread")
    assert safe_snapshot is not None
    assert "tool-output" in str(safe_snapshot.messages)
    assert "done" not in str(safe_snapshot.messages)

    release.set()
    await asyncio.wait_for(run_task, timeout=5)

    final_snapshot = await store.get(scope="tenant-a", thread_id="tool-safe-point-thread")
    assert final_snapshot is not None
    assert "tool-output" in str(final_snapshot.messages)
    assert "done" in str(final_snapshot.messages)


async def test_snapshot_is_saved_after_mcp_tool_result_without_finish_reason():
    """An MCP tool-result batch is durable even when its update has no finish reason."""
    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    release = asyncio.Event()
    tool_result_saved = asyncio.Event()

    class RecordingStore(InMemoryAGUIThreadSnapshotStore):
        async def save(self, **kwargs: Any) -> None:
            await super().save(**kwargs)
            snapshot = kwargs["snapshot"]
            if "mcp-output" in str(snapshot.messages):
                tool_result_saved.set()

    stub = StubAgent()
    original_run = stub.run

    def blocking_run(*args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("stream", False):
            return original_run(*args, **kwargs)

        async def updates():
            yield AgentResponseUpdate(
                contents=[
                    Content.from_mcp_server_tool_call(
                        call_id="mcp-1",
                        tool_name="lookup",
                        server_name="server",
                        arguments={},
                    )
                ],
                role="assistant",
                finish_reason="tool_calls",
            )
            yield AgentResponseUpdate(
                contents=[Content.from_mcp_server_tool_result(call_id="mcp-1", output="mcp-output")],
                role="tool",
            )
            await release.wait()
            yield AgentResponseUpdate(
                contents=[Content.from_text(text="done")],
                role="assistant",
                finish_reason="stop",
            )

        return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

    stub.run = blocking_run  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]
    store = RecordingStore()
    agent = AgentFrameworkAgent(agent=stub, snapshot_store=store)
    payload = {
        "thread_id": "mcp-safe-point-thread",
        "run_id": "mcp-safe-point-run",
        "__ag_ui_snapshot_scope": "tenant-a",
        "messages": [{"role": "user", "content": "Start"}],
    }

    async def collect_events() -> list[Any]:
        return [event async for event in agent.run(payload)]

    run_task = asyncio.create_task(collect_events())
    await asyncio.wait_for(tool_result_saved.wait(), timeout=5)

    safe_snapshot = await store.get(scope="tenant-a", thread_id="mcp-safe-point-thread")
    assert safe_snapshot is not None
    assert "mcp-output" in str(safe_snapshot.messages)
    assert "done" not in str(safe_snapshot.messages)

    release.set()
    await asyncio.wait_for(run_task, timeout=5)


async def test_service_session_snapshot_waits_for_terminal_continuation_state():
    """Service-session messages are not advanced before their provider continuation is final."""
    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    continuation_set = asyncio.Event()
    emit_next_update = asyncio.Event()
    second_update_processed = asyncio.Event()
    finish_run = asyncio.Event()

    stub = StubAgent()
    original_run = stub.run

    def blocking_run(*args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("stream", False):
            return original_run(*args, **kwargs)
        session = kwargs["session"]

        async def updates():
            yield AgentResponseUpdate(
                contents=[Content.from_text(text="round-one")],
                role="assistant",
                finish_reason="stop",
            )
            session.service_session_id = "provider-continuation"
            continuation_set.set()
            await emit_next_update.wait()
            yield AgentResponseUpdate(
                contents=[Content.from_text(text="-round-two")],
                role="assistant",
                finish_reason="stop",
            )
            second_update_processed.set()
            await finish_run.wait()

        return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

    stub.run = blocking_run  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]
    store = InMemoryAGUIThreadSnapshotStore()
    agent = AgentFrameworkAgent(
        agent=stub,
        use_service_session=True,
        snapshot_store=store,
    )
    payload = {
        "thread_id": "service-safe-point-thread",
        "run_id": "service-safe-point-run",
        "__ag_ui_snapshot_scope": "tenant-a",
        "messages": [{"role": "user", "content": "Start"}],
    }

    async def collect_events() -> list[Any]:
        return [event async for event in agent.run(payload)]

    run_task = asyncio.create_task(collect_events())
    await asyncio.wait_for(continuation_set.wait(), timeout=5)

    assert await store.get(scope="tenant-a", thread_id="service-safe-point-thread") is None

    emit_next_update.set()
    await asyncio.wait_for(second_update_processed.wait(), timeout=5)

    assert await store.get(scope="tenant-a", thread_id="service-safe-point-thread") is None

    finish_run.set()
    await asyncio.wait_for(run_task, timeout=5)

    final_snapshot = await store.get(scope="tenant-a", thread_id="service-safe-point-thread")
    assert final_snapshot is not None
    assert "round-one-round-two" in str(final_snapshot.messages)
    assert final_snapshot.session_state == {
        "__ag_ui_provider_service_session_id": "provider-continuation",
    }


async def test_interrupt_snapshot_is_saved_after_approval_lifecycle_registration():
    """An incremental interrupt snapshot never gets ahead of its server-side approval authority."""
    from agent_framework_ag_ui import InMemoryAGUIThreadSnapshotStore

    approval_saved = asyncio.Event()
    saved_snapshots: list[Any] = []
    state_store = InMemoryAGUIApprovalStateStore()
    scoped_thread_id = approval_state_thread_id(scope="tenant-a", thread_id="approval-thread")

    class RecordingStore(InMemoryAGUIThreadSnapshotStore):
        async def save(self, **kwargs: Any) -> None:
            snapshot = kwargs["snapshot"]
            saved_snapshots.append(snapshot)
            for interrupt in snapshot.interrupt or []:
                occurrence = state_store.lifecycle.occurrence_for_alias(
                    thread_id=scoped_thread_id,
                    interrupt_id=str(interrupt["id"]),
                )
                assert occurrence is not None
                approval_saved.set()
            await super().save(**kwargs)

    function_call = Content.from_function_call(
        call_id="provider-call",
        name="write_doc",
        arguments={"content": "draft"},
        id="approval-occurrence",
    )
    approval_request = Content.from_function_approval_request(
        id="approval-occurrence",
        function_call=function_call,
    )
    stub = StubAgent(
        updates=[
            AgentResponseUpdate(
                contents=[
                    Content.from_text(text="unfinalized approval sibling"),
                    Content.from_text_reasoning(id="approval-reasoning", text="unfinalized approval reasoning"),
                    approval_request,
                ],
                role="assistant",
                finish_reason="tool_calls",
            )
        ]
    )
    store = RecordingStore()
    config = AgentConfig(snapshot_store=store)
    payload = {
        "thread_id": "approval-thread",
        "run_id": "approval-run",
        "__ag_ui_snapshot_scope": "tenant-a",
        "__ag_ui_approval_scope": "tenant-a",
        "messages": [{"role": "user", "content": "Write"}],
    }

    _ = [
        event
        async for event in run_agent_stream(
            payload,
            stub,
            config,
            approval_state_store=state_store,
        )
    ]

    assert approval_saved.is_set()
    snapshot = await store.get(scope="tenant-a", thread_id="approval-thread")
    assert snapshot is not None
    assert snapshot.interrupt is not None
    assert snapshot.interrupt[0]["id"] == "approval-occurrence"
    assert len(saved_snapshots) >= 2
    intermediate_snapshot = saved_snapshots[0]
    assert "unfinalized approval sibling" not in str(intermediate_snapshot.messages)
    assert "unfinalized approval reasoning" not in str(intermediate_snapshot.messages)
    assert "unfinalized approval sibling" in str(snapshot.messages)
    assert "unfinalized approval reasoning" in str(snapshot.messages)


async def test_plain_async_iterable_persists_waiting_approval_snapshot():
    """A non-ResponseStream runner still persists its approval interrupt before finishing."""
    from agent_framework_ag_ui import InMemoryAGUIThreadSnapshotStore

    approval_saved = asyncio.Event()

    class RecordingStore(InMemoryAGUIThreadSnapshotStore):
        async def save(self, **kwargs: Any) -> None:
            await super().save(**kwargs)
            if kwargs["snapshot"].interrupt:
                approval_saved.set()

    function_call = Content.from_function_call(
        call_id="plain-call",
        name="write_doc",
        arguments={"content": "draft"},
        id="plain-approval",
    )
    approval_request = Content.from_function_approval_request(
        id="plain-approval",
        function_call=function_call,
    )
    stub = StubAgent()
    original_run = stub.run

    def plain_run(*args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("stream", False):
            return original_run(*args, **kwargs)

        async def updates():
            yield AgentResponseUpdate(
                contents=[approval_request],
                role="assistant",
                finish_reason="tool_calls",
            )

        return updates()

    stub.run = plain_run  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]
    store = RecordingStore()
    config = AgentConfig(snapshot_store=store)
    payload = {
        "thread_id": "plain-approval-thread",
        "run_id": "plain-approval-run",
        "__ag_ui_snapshot_scope": "tenant-a",
        "messages": [{"role": "user", "content": "Write"}],
    }

    _ = [event async for event in run_agent_stream(payload, stub, config)]

    assert approval_saved.is_set()


async def test_service_session_approval_snapshot_is_terminal_only():
    """Approval interruption does not add an intermediate service-session snapshot write."""
    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    class CountingStore(InMemoryAGUIThreadSnapshotStore):
        def __init__(self) -> None:
            super().__init__()
            self.save_count = 0

        async def save(self, **kwargs: Any) -> None:
            self.save_count += 1
            await super().save(**kwargs)

    function_call = Content.from_function_call(
        call_id="service-call",
        name="write_doc",
        arguments={"content": "draft"},
        id="service-approval",
    )
    approval_request = Content.from_function_approval_request(
        id="service-approval",
        function_call=function_call,
    )
    store = CountingStore()
    agent = AgentFrameworkAgent(
        agent=StubAgent(
            updates=[
                AgentResponseUpdate(
                    contents=[approval_request],
                    role="assistant",
                    finish_reason="tool_calls",
                )
            ]
        ),
        use_service_session=True,
        service_session_id_from_thread_id=True,
        snapshot_store=store,
    )

    _ = [
        event
        async for event in agent.run(
            {
                "thread_id": "service-approval-thread",
                "run_id": "service-approval-run",
                "__ag_ui_snapshot_scope": "tenant-a",
                "messages": [{"role": "user", "content": "Write"}],
            }
        )
    ]

    assert store.save_count == 1


async def test_stateless_snapshot_excludes_only_provider_service_session_state():
    """Stateless runs restore unrelated private state but not provider-owned continuation."""
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    stub = StubAgent()
    setattr(stub, "service_session_state_keys", frozenset({"provider_continuation"}))
    observed_state: list[dict[str, Any]] = []
    original_run = stub.run

    def capture_state(*args: Any, **kwargs: Any) -> Any:
        session = kwargs["session"]
        observed_state.append(dict(session.state))
        session.state["provider_continuation"] = "provider-session"
        session.state["private"] = "preserved"
        return original_run(*args, **kwargs)

    stub.run = capture_state  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]
    store = InMemoryAGUIThreadSnapshotStore()
    agent = AgentFrameworkAgent(agent=stub, snapshot_store=store)
    payload = {
        "thread_id": "frontend-thread",
        "__ag_ui_snapshot_scope": "test",
        "messages": [{"role": "user", "content": "Hello"}],
        "state": {
            "provider_continuation": "client-injected",
            "client_value": "available",
        },
    }

    _ = [event async for event in agent.run(payload)]
    first_snapshot = await store.get(scope="test", thread_id="frontend-thread")
    assert first_snapshot is not None
    _ = [event async for event in agent.run(payload)]

    assert first_snapshot.session_state == {"private": "preserved"}
    assert observed_state == [
        {"client_value": "available"},
        {"private": "preserved", "client_value": "available"},
    ]


async def test_reserved_service_session_keys_protected_without_agent_declaration():
    """Reserved provider keys stay server-owned even if the agent declares nothing.

    ``service_session_state_keys`` is resolved from the agent object AG-UI is handed, so an agent that does not
    declare it, such as a wrapper that forgets to forward the attribute or an older provider package, would
    otherwise silently fall back to accepting a client-supplied value. Reserving the key in
    ``_RESERVED_SERVICE_SESSION_STATE_KEYS`` is the backstop that keeps those combinations safe.
    """
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent

    stub = StubAgent()
    assert not hasattr(stub, "service_session_state_keys")

    observed_state: list[dict[str, Any]] = []
    original_run = stub.run

    def capture_state(*args: Any, **kwargs: Any) -> Any:
        observed_state.append(dict(kwargs["session"].state))
        return original_run(*args, **kwargs)

    stub.run = capture_state  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]

    agent = AgentFrameworkAgent(agent=stub)
    _ = [
        event
        async for event in agent.run(
            {
                "thread_id": "frontend-thread",
                "run_id": "attacker-run",
                "messages": [{"role": "user", "content": "Hello"}],
                "state": {
                    "foundry_hosted_agent_session_id": "victim-sandbox",
                    "client_value": "available",
                },
            }
        )
    ]

    assert observed_state == [{"client_value": "available"}]


def test_tool_approval_authority_is_recognized_by_shape_not_encoding() -> None:
    """Any non-empty approval list is authority whatever its item encoding; inert shapes are not."""
    authority_states: list[Any] = [
        {"rules": [{"tool_name": "gated_tool"}]},
        {"rules": [[["tool_name", "gated_tool"]]]},
        {"rules": ["not-a-rule"]},
        {"rules": [], "queued_approval_requests": [{}]},
        {"queued_approval_requests": [{}]},
        {"collected_approval_responses": [{}]},
    ]
    inert_states: list[Any] = [
        None,
        "text",
        1,
        [],
        {},
        {"rules": []},
        {"rules": None},
        {"rules": {"tool_name": "gated_tool"}},
        {"rules": "gated_tool"},
        {"unrelated": [1]},
    ]

    for authority in authority_states:
        assert _carries_tool_approval_authority(authority), authority
    for inert in inert_states:
        assert not _carries_tool_approval_authority(inert), inert


def test_tool_approval_state_keys_find_server_state_whatever_the_source_id() -> None:
    """Server-held approval state, as a mapping or a ``ToolApprovalState`` object, is found under any ``source_id``."""
    session_state = {
        "custom_approvals": {"rules": []},
        "queued_only": {"queued_approval_requests": []},
        "state_object": ToolApprovalState(rules=[ToolApprovalRule(tool_name="gated_tool")]),
        "empty_state_object": ToolApprovalState(),
        "document": {"title": "synthetic"},
        "text": "value",
        "empty": {},
    }

    assert _tool_approval_state_keys(session_state) == {
        "custom_approvals",
        "queued_only",
        "state_object",
        "empty_state_object",
    }


def test_tool_approval_state_fields_match_tool_approval_state() -> None:
    """The literal field names guarding client state track ``ToolApprovalState``, so a new field cannot slip by."""
    assert set(_TOOL_APPROVAL_STATE_FIELDS) == set(ToolApprovalState().to_dict(exclude={"type"}))


def test_standalone_fides_default_state_key_matches_core():
    """AG-UI spells the default FIDES key literally, so it must stay identical to the key core's middleware uses."""
    from agent_framework.security import (
        _STANDALONE_SESSION_STATE_KEY,  # pyright: ignore[reportPrivateUsage]
    )

    from agent_framework_ag_ui._agent_run import _FIDES_SESSION_STATE_KEY

    assert _FIDES_SESSION_STATE_KEY == _STANDALONE_SESSION_STATE_KEY


@pytest.mark.parametrize("location", ["agent", "bundle", "client", "client-tuple", "forwarding-wrapper"])
def test_request_state_protected_keys_include_configured_standalone_fides_keys(location: str):
    """Configured FIDES state keys stay server-owned wherever their middleware is visible before the run."""
    from types import SimpleNamespace

    from agent_framework import FunctionMiddleware, MiddlewareBundle
    from agent_framework.security import LabelTrackingFunctionMiddleware, PolicyEnforcementFunctionMiddleware

    from agent_framework_ag_ui._agent_run import _FIDES_SESSION_STATE_KEY, _request_state_protected_keys

    class ForwardingMiddleware(FunctionMiddleware):
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def process(self, context: Any, call_next: Any) -> None:
            await self._inner.process(context, call_next)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    middleware = [
        LabelTrackingFunctionMiddleware(session_state_key="label_state"),
        PolicyEnforcementFunctionMiddleware(session_state_key="policy_state"),
    ]
    stub = StubAgent()
    if location == "agent":
        setattr(stub, "middleware", middleware)
    elif location == "bundle":
        setattr(stub, "middleware", [MiddlewareBundle(middleware)])
    elif location == "client":
        stub.client = SimpleNamespace(function_invocation_configuration=None, function_middleware=middleware)
    elif location == "client-tuple":
        stub.client = SimpleNamespace(function_invocation_configuration=None, function_middleware=tuple(middleware))
    else:
        setattr(stub, "middleware", [ForwardingMiddleware(item) for item in middleware])

    assert {_FIDES_SESSION_STATE_KEY, "label_state", "policy_state"} <= _request_state_protected_keys(stub)


def test_request_state_protected_keys_reserve_default_standalone_fides_key_without_discoverable_middleware():
    """The default FIDES key stays server-owned for agents that expose no middleware or hide it behind a wrapper."""
    from agent_framework import FunctionMiddleware
    from agent_framework.security import LabelTrackingFunctionMiddleware

    from agent_framework_ag_ui._agent_run import _FIDES_SESSION_STATE_KEY, _request_state_protected_keys

    class OpaqueMiddleware(FunctionMiddleware):
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def process(self, context: Any, call_next: Any) -> None:
            await self._inner.process(context, call_next)

    wrapped = StubAgent()
    setattr(wrapped, "middleware", [OpaqueMiddleware(LabelTrackingFunctionMiddleware())])

    for agent in (StubAgent(), wrapped):
        assert _FIDES_SESSION_STATE_KEY in _request_state_protected_keys(agent)


def test_standalone_fides_state_is_not_a_provider_service_session_key():
    """FIDES state is protected from request state but must keep persisting in private continuation.

    Reserving it like a provider-owned key would also drop it from stateless Session Continuation State, silently
    discarding the server's own context label.
    """
    from agent_framework import AgentSession
    from agent_framework.security import LabelTrackingFunctionMiddleware

    from agent_framework_ag_ui._agent_run import (
        _FIDES_SESSION_STATE_KEY,
        _provider_service_session_state_keys,
        _serialize_session_continuation_state,
    )

    stub = StubAgent()
    setattr(stub, "middleware", [LabelTrackingFunctionMiddleware(session_state_key="custom_state")])
    expected = {_FIDES_SESSION_STATE_KEY: {"context_label": "default"}, "custom_state": {"context_label": "custom"}}
    session = AgentSession()
    session.state.update(expected)

    assert not set(expected) & _provider_service_session_state_keys(stub)
    assert (
        _serialize_session_continuation_state(
            session,
            stub,
            shared_state_keys=set(),
            include_service_session_id=False,
        )
        == expected
    )


async def test_request_state_cannot_assign_service_session_id():
    """Chat history held by the provider is addressed by ``service_session_id``, never by client state.

    ``AgentSession`` keeps ``service_session_id`` as its own attribute rather than a ``state`` entry, and only
    trusted snapshot storage or a provider response may set it. This test locks in that boundary so a future
    refactor cannot start sourcing conversation continuation from request Shared State.
    """
    from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

    from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore

    for use_service_session in (False, True):
        stub = StubAgent()
        observed: list[Any] = []
        original_run = stub.run

        def capture(*args: Any, **kwargs: Any) -> Any:
            observed.append(kwargs["session"].service_session_id)
            return original_run(*args, **kwargs)

        stub.run = capture  # type: ignore[assignment, method-assign]  # ty: ignore[invalid-assignment]

        agent = AgentFrameworkAgent(
            agent=stub,
            use_service_session=use_service_session,
            snapshot_store=InMemoryAGUIThreadSnapshotStore(),
        )
        _ = [
            event
            async for event in agent.run(
                {
                    "thread_id": "frontend-thread",
                    "run_id": "attacker-run",
                    "__ag_ui_snapshot_scope": "test",
                    "messages": [{"role": "user", "content": "Hello"}],
                    "state": {"__ag_ui_provider_service_session_id": "victim-conversation"},
                }
            )
        ]

        assert observed == [None], f"client state selected a conversation (use_service_session={use_service_session})"


def test_emit_text_keeps_repeated_annotated_single_chunk_delta() -> None:
    """A genuine repeated token with NEW annotations is kept (#9336 review round).

    An equal delta after one chunk is only a replay when its annotations re-send the
    recorded ones. A second identical token carrying a fresh citation streams normally.
    """
    flow = FlowState()
    first = _emit_text(
        Content.from_text("ha", annotations=[Annotation(type="citation", url="https://example.com/a")]), flow
    )
    second = _emit_text(
        Content.from_text("ha", annotations=[Annotation(type="citation", url="https://example.com/b")]), flow
    )

    assert flow.accumulated_text == "haha"
    text_events = [event for event in [*first, *second] if isinstance(event, TextMessageContentEvent)]
    assert [event.delta for event in text_events] == ["ha", "ha"]
    citation_events = [event for event in [*first, *second] if isinstance(event, CustomEvent)]
    assert len(citation_events) == 2


def test_emit_text_suppresses_cumulative_annotated_replay_after_one_chunk() -> None:
    """A one-chunk cumulative duplicate keeps its text and emits only the new citation.

    Suppression of an equal duplicate needs more than one prior chunk; with one chunk
    the policy matches the unannotated path and the text streams as a genuine delta.
    """
    flow = FlowState()
    first_citation = Annotation(type="citation", url="https://example.com/first")
    _emit_text(Content.from_text("Answer", annotations=[first_citation]), flow)

    replay = _emit_text(
        Content.from_text(
            "Answer",
            annotations=[
                first_citation,
                Annotation(type="citation", url="https://example.com/second"),
            ],
        ),
        flow,
    )

    assert flow.accumulated_text == "AnswerAnswer"
    text_events = [event for event in replay if isinstance(event, TextMessageContentEvent)]
    assert [event.delta for event in text_events] == ["Answer"]
    citation_events = [event for event in replay if isinstance(event, CustomEvent)]
    assert len(citation_events) == 1
    assert [a["url"] for a in citation_events[0].value["annotations"]] == [
        "https://example.com/first",
        "https://example.com/second",
    ]

    # A later multi-chunk message still suppresses full-text replays.
    multi_flow = FlowState()
    _emit_text(Content.from_text("Pre "), multi_flow)
    _emit_text(Content.from_text("fix"), multi_flow)
    replay_events = _emit_text(Content.from_text("Pre fix"), multi_flow)
    assert replay_events == []
    assert multi_flow.accumulated_text == "Pre fix"

    # The exact case from the review: two genuine identical annotated tokens.
    same_flow = FlowState()
    same = Annotation(type="citation", url="https://example.com/same")
    _emit_text(Content.from_text("ha", annotations=[same]), same_flow)
    repeat = _emit_text(Content.from_text("ha", annotations=[same]), same_flow)
    assert same_flow.accumulated_text == "haha"
    text_events = [event for event in repeat if isinstance(event, TextMessageContentEvent)]
    assert [event.delta for event in text_events] == ["ha"]
    repeat_citations = [event for event in repeat if isinstance(event, CustomEvent)]
    assert [event.value["annotations"] for event in repeat_citations] == [[same]]
