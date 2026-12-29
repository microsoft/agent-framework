# Copyright (c) Microsoft. All rights reserved.

"""Tests for message mapping functionality.

This module tests the MessageMapper which converts Agent Framework events
to OpenAI-compatible streaming events. Tests use REAL classes from
agent_framework, not mocks, to ensure proper serialization.
"""

from typing import Any

import pytest

# Import Agent Framework types
from agent_framework._types import (
    AgentResponseUpdate,
    Content,
    UsageDetails,
)

# Import real workflow event classes - NOT mocks!
from agent_framework._workflows._events import (
    WorkflowEvent,
    WorkflowRunState,
)

# Import factory functions from conftest for parameterized test data creation
from conftest import (  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]
    create_agent_run_response,
    create_executor_completed_event,
    create_executor_failed_event,
    create_executor_invoked_event,
)  # pyrefly: ignore[missing-import]
from openai.types.responses import ResponseOutputRefusal, ResponseOutputText

from agent_framework_devui._mapper import MessageMapper
from agent_framework_devui.models._openai_custom import (
    AgentCompletedEvent,
    AgentFailedEvent,
    AgentFrameworkRequest,
    AgentStartedEvent,
)

# Note: mapper and test_request fixtures are provided by conftest.py


# =============================================================================
# Test Helpers
# =============================================================================


def create_test_content(content_type: str, **kwargs: Any) -> Any:
    """Create test content objects."""
    if content_type == "text":
        return Content.from_text(text=kwargs.get("text", "Hello, world!"))
    if content_type == "function_call":
        return Content.from_function_call(
            call_id=kwargs.get("call_id", "test_call_id"),
            name=kwargs.get("name", "test_func"),
            arguments=kwargs.get("arguments", {"param": "value"}),
        )
    if content_type == "error":
        return Content.from_error(
            message=kwargs.get("message", "Test error"), error_code=kwargs.get("code", "test_error")
        )
    raise ValueError(f"Unknown content type: {content_type}")


def create_test_agent_update(contents: list[Any]) -> AgentResponseUpdate:
    """Create test AgentResponseUpdate."""
    return AgentResponseUpdate(contents=contents, role="assistant", message_id="test_msg", response_id="test_resp")


# =============================================================================
# Basic Content Mapping Tests
# =============================================================================


async def test_critical_isinstance_bug_detection(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """CRITICAL: Test that would have caught the isinstance vs hasattr bug."""
    content = create_test_content("text", text="Bug detection test")
    update = create_test_agent_update([content])

    # Key assertions that would have caught the bug
    assert hasattr(update, "contents")  # Real attribute
    assert not hasattr(update, "response")  # Fake attribute should not exist

    # Test isinstance works with real types
    assert isinstance(update, AgentResponseUpdate)

    # Test mapper conversion - should NOT produce "Unknown event"
    events = await mapper.convert_event(update, test_request)

    assert len(events) > 0
    assert all(hasattr(event, "type") for event in events)
    assert all(event.type != "unknown" for event in events)


async def test_text_content_mapping(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test TextContent mapping with proper OpenAI event hierarchy."""
    content = create_test_content("text", text="Hello, clean test!")
    update = create_test_agent_update([content])

    events = await mapper.convert_event(update, test_request)

    # With proper OpenAI hierarchy, we expect 3 events:
    # 1. response.output_item.added (message)
    # 2. response.content_part.added (text part)
    # 3. response.output_text.delta (actual text)
    assert len(events) == 3

    # Check message output item
    assert events[0].type == "response.output_item.added"
    assert events[0].item.type == "message"
    assert events[0].item.role == "assistant"

    # Check content part
    assert events[1].type == "response.content_part.added"
    assert events[1].part.type == "output_text"

    # Check text delta
    assert events[2].type == "response.output_text.delta"
    assert events[2].delta == "Hello, clean test!"


@pytest.mark.parametrize(("reasoning_text", "expected_delta"), [(None, ""), ("", ""), ("Thinking...", "Thinking...")])
async def test_reasoning_content_mapping_handles_missing_text(
    mapper: MessageMapper,
    test_request: AgentFrameworkRequest,
    caplog: pytest.LogCaptureFixture,
    reasoning_text: str | None,
    expected_delta: str,
) -> None:
    """Missing reasoning text must not emit an error or discard the following answer."""
    update = create_test_agent_update([
        Content.from_text_reasoning(text=reasoning_text),
        Content.from_text(text="Final answer."),
    ])

    events = await mapper.convert_event(update, test_request)

    assert all(event.type != "error" for event in events)
    reasoning_events = [event for event in events if event.type == "response.reasoning_text.delta"]
    assert len(reasoning_events) == 1
    assert reasoning_events[0].delta == expected_delta
    assert any(event.type == "response.output_text.delta" and event.delta == "Final answer." for event in events)
    assert "Error converting agent update" not in caplog.text


async def test_marked_refusal_text_mapping(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    content = Content.from_text(
        "I cannot help.",
        additional_properties={"core": {"model_output_kind": "refusal"}},
    )
    update = create_test_agent_update([content])

    events = await mapper.convert_event(update, test_request)

    assert [event.type for event in events] == [
        "response.output_item.added",
        "response.content_part.added",
        "response.refusal.delta",
    ]
    assert events[1].part.type == "refusal"
    assert events[2].delta == "I cannot help."


async def test_marked_refusal_text_aggregation(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    update = create_test_agent_update([
        Content.from_text(
            "I cannot help.",
            additional_properties={"model_output_kind": "refusal"},
        )
    ])

    events = await mapper.convert_event(update, test_request)
    response = await mapper.aggregate_to_response(events, test_request)

    messages = [item for item in response.output if item.type == "message"]
    assert len(messages) == 1
    assert len(messages[0].content) == 1
    assert messages[0].content[0].type == "refusal"
    assert messages[0].content[0].refusal == "I cannot help."


async def test_mixed_text_and_refusal_keep_separate_content_indexes(
    mapper: MessageMapper,
    test_request: AgentFrameworkRequest,
) -> None:
    update = create_test_agent_update([
        Content.from_text("Partial answer."),
        Content.from_text(
            "I cannot continue.",
            additional_properties={"model_output_kind": "refusal"},
        ),
    ])

    events = await mapper.convert_event(update, test_request)
    response = await mapper.aggregate_to_response(events, test_request)

    part_events = [event for event in events if event.type == "response.content_part.added"]
    assert [(event.content_index, event.part.type) for event in part_events] == [
        (0, "output_text"),
        (1, "refusal"),
    ]
    messages = [item for item in response.output if item.type == "message"]
    assert len(messages) == 1
    assert [content.type for content in messages[0].content] == ["output_text", "refusal"]
    output_text = messages[0].content[0]
    refusal = messages[0].content[1]
    assert isinstance(output_text, ResponseOutputText)
    assert isinstance(refusal, ResponseOutputRefusal)
    assert output_text.text == "Partial answer."
    assert refusal.refusal == "I cannot continue."


async def test_function_call_mapping(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test FunctionCallContent mapping."""
    content = create_test_content("function_call", name="test_func", arguments={"location": "TestCity"})
    update = create_test_agent_update([content])

    events = await mapper.convert_event(update, test_request)

    # Should generate: response.output_item.added + response.function_call_arguments.delta
    assert len(events) >= 2
    assert events[0].type == "response.output_item.added"
    assert events[1].type == "response.function_call_arguments.delta"

    # Check JSON is in delta event
    delta_events = [e for e in events if e.type == "response.function_call_arguments.delta"]
    full_json = "".join(event.delta for event in delta_events)
    assert "TestCity" in full_json


async def test_streaming_function_call_mapping_adds_item_once(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Test repeated function metadata does not add duplicate output items."""
    first_update = create_test_agent_update([
        Content.from_function_call(
            call_id="call_123",
            name="get_weather",
            arguments='{"location":',
        )
    ])
    second_update = create_test_agent_update([
        Content.from_function_call(
            call_id="call_123",
            name="get_weather",
            arguments='"Seattle"}',
        )
    ])

    events = [
        *await mapper.convert_event(first_update, test_request),
        *await mapper.convert_event(second_update, test_request),
    ]

    added_events = [event for event in events if event.type == "response.output_item.added"]
    assert len(added_events) == 1
    delta_events = [event for event in events if event.type == "response.function_call_arguments.delta"]
    assert "".join(event.delta for event in delta_events) == '{"location":"Seattle"}'


async def test_function_result_content_with_string_result(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Test FunctionResultContent with plain string result (regular tools)."""
    content = Content.from_function_result(
        call_id="test_call_123",
        result="Hello, World!",
    )
    update = create_test_agent_update([content])

    events = await mapper.convert_event(update, test_request)

    assert len(events) >= 1
    result_events = [e for e in events if e.type == "response.function_result.complete"]
    assert len(result_events) == 1
    assert result_events[0].output == "Hello, World!"
    assert result_events[0].call_id == "test_call_123"
    assert result_events[0].status == "completed"


async def test_function_result_content_with_nested_content_objects(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Test FunctionResultContent with nested Content objects (MCP tools case)."""
    content = Content.from_function_result(
        call_id="mcp_call_456",
        result=[Content.from_text(text="Hello from MCP!")],
    )
    update = create_test_agent_update([content])

    events = await mapper.convert_event(update, test_request)

    assert len(events) >= 1
    result_events = [e for e in events if e.type == "response.function_result.complete"]
    assert len(result_events) == 1
    assert "Hello from MCP!" in result_events[0].output
    assert result_events[0].call_id == "mcp_call_456"


async def test_error_content_mapping(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test ErrorContent mapping."""
    content = create_test_content("error", message="Test error", code="test_code")
    update = create_test_agent_update([content])

    events = await mapper.convert_event(update, test_request)

    assert len(events) == 1
    assert events[0].type == "error"
    assert events[0].message == "Test error"
    assert events[0].code == "test_code"


async def test_mixed_content_types(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test multiple content types together."""
    contents = [
        create_test_content("text", text="Starting..."),
        create_test_content("function_call", name="process", arguments={"data": "test"}),
        create_test_content("text", text="Done!"),
    ]
    update = create_test_agent_update(contents)

    events = await mapper.convert_event(update, test_request)

    assert len(events) >= 3
    event_types = {event.type for event in events}
    assert "response.output_text.delta" in event_types
    assert "response.function_call_arguments.delta" in event_types


async def test_usage_content_preserves_token_details(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Test usage aggregation preserves cache and reasoning token details."""
    first_update = create_test_agent_update([
        Content.from_usage({
            "input_token_count": 10,
            "output_token_count": 5,
            "total_token_count": 15,
            "cache_creation_input_token_count": 3,
            "cache_read_input_token_count": 4,
            "reasoning_output_token_count": 2,
        })
    ])
    second_update = create_test_agent_update([
        Content.from_usage({
            "input_token_count": 4,
            "output_token_count": 3,
            "total_token_count": 7,
            "cache_creation_input_token_count": 1,
            "cache_read_input_token_count": 2,
            "reasoning_output_token_count": 1,
        })
    ])

    assert await mapper.convert_event(first_update, test_request) == []
    assert await mapper.convert_event(second_update, test_request) == []

    response = await mapper.aggregate_to_response([], test_request)

    assert response.usage is not None
    assert response.usage.input_tokens == 14
    assert response.usage.output_tokens == 8
    assert response.usage.total_tokens == 22
    assert response.usage.input_tokens_details.cached_tokens == 6
    assert response.usage.input_tokens_details.cache_write_tokens == 4
    assert response.usage.output_tokens_details.reasoning_tokens == 3


async def test_usage_replacement_snapshots_match_latest_values(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Replacement usage snapshots reset earlier totals while later incremental usage still adds."""
    updates = [
        create_test_agent_update([
            Content.from_usage({
                "input_token_count": 4,
                "output_token_count": 6,
                "total_token_count": 10,
                "cache_creation_input_token_count": 2,
                "cache_read_input_token_count": 1,
                "reasoning_output_token_count": 3,
            })
        ]),
        create_test_agent_update([
            Content.from_usage(
                {
                    "input_token_count": 20,
                    "output_token_count": 5,
                    "total_token_count": 25,
                    "cache_creation_input_token_count": 7,
                    "cache_read_input_token_count": 8,
                    "reasoning_output_token_count": 9,
                },
                merge_mode="replace",
            )
        ]),
        create_test_agent_update([
            Content.from_usage({
                "input_token_count": 1,
                "output_token_count": 2,
                "total_token_count": 3,
                "cache_creation_input_token_count": 2,
                "cache_read_input_token_count": 3,
                "reasoning_output_token_count": 4,
            })
        ]),
    ]

    for update in updates:
        assert await mapper.convert_event(update, test_request) == []

    response = await mapper.aggregate_to_response([], test_request)

    assert response.usage is not None
    assert response.usage.input_tokens == 21
    assert response.usage.output_tokens == 7
    assert response.usage.total_tokens == 28
    assert response.usage.input_tokens_details.cached_tokens == 11
    assert response.usage.input_tokens_details.cache_write_tokens == 9
    assert response.usage.output_tokens_details.reasoning_tokens == 13


async def test_usage_accumulation_is_isolated_between_requests(mapper: MessageMapper) -> None:
    """Interleaved streams keep usage totals scoped to their own request."""
    first_request = AgentFrameworkRequest(metadata={"entity_id": "first"}, input="first", stream=True)
    second_request = AgentFrameworkRequest(metadata={"entity_id": "second"}, input="second", stream=True)

    updates = (
        (
            first_request,
            Content.from_usage({"input_token_count": 10, "output_token_count": 0, "total_token_count": 10}),
        ),
        (
            second_request,
            Content.from_usage({"input_token_count": 7, "output_token_count": 0, "total_token_count": 7}),
        ),
        (
            first_request,
            Content.from_usage(
                {"input_token_count": 25, "output_token_count": 0, "total_token_count": 25},
                merge_mode="replace",
            ),
        ),
    )
    for request, usage in updates:
        update = create_test_agent_update([usage])
        assert await mapper.convert_event(update, request) == []

    first_response = await mapper.aggregate_to_response([], first_request)
    second_response = await mapper.aggregate_to_response([], second_request)

    assert first_response.usage is not None
    assert first_response.usage.total_tokens == 25
    assert second_response.usage is not None
    assert second_response.usage.total_tokens == 7


async def test_usage_replacement_snapshots_are_detached_from_producer_data(mapper: MessageMapper) -> None:
    """Reusing a producer-owned usage mapping cannot mutate an earlier request's snapshot."""
    first_request = AgentFrameworkRequest(metadata={"entity_id": "first"}, input="first", stream=True)
    second_request = AgentFrameworkRequest(metadata={"entity_id": "second"}, input="second", stream=True)
    usage_details: UsageDetails = {"input_token_count": 25, "output_token_count": 0, "total_token_count": 25}

    first_update = create_test_agent_update([Content.from_usage(usage_details, merge_mode="replace")])
    assert await mapper.convert_event(first_update, first_request) == []

    usage_details["input_token_count"] = 7
    usage_details["total_token_count"] = 7
    second_update = create_test_agent_update([Content.from_usage(usage_details, merge_mode="replace")])
    assert await mapper.convert_event(second_update, second_request) == []

    first_response = await mapper.aggregate_to_response([], first_request)
    second_response = await mapper.aggregate_to_response([], second_request)

    assert first_response.usage is not None
    assert first_response.usage.total_tokens == 25
    assert second_response.usage is not None
    assert second_response.usage.total_tokens == 7


async def test_zero_usage_content_does_not_use_estimate(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Test a zero replacement snapshot resets earlier usage instead of falling back to estimates."""
    updates = [
        create_test_agent_update([Content.from_usage({"input_token_count": 8, "output_token_count": 2})]),
        create_test_agent_update([
            Content.from_usage(
                {"input_token_count": 0, "output_token_count": 0, "total_token_count": 0},
                merge_mode="replace",
            )
        ]),
    ]

    for update in updates:
        assert await mapper.convert_event(update, test_request) == []

    response = await mapper.aggregate_to_response([], test_request)

    assert response.usage is not None
    assert response.usage.input_tokens == 0
    assert response.usage.output_tokens == 0
    assert response.usage.total_tokens == 0


async def test_missing_usage_is_not_estimated(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Completed responses omit usage when the framework reported none."""
    response = await mapper.aggregate_to_response([], test_request)

    assert response.usage is None


# =============================================================================
# Agent Lifecycle Event Tests
# =============================================================================


async def test_agent_lifecycle_events(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test that agent lifecycle events are properly converted to OpenAI format."""
    # Test AgentStartedEvent
    start_event = AgentStartedEvent()
    events = await mapper.convert_event(start_event, test_request)

    assert len(events) == 2  # response.created and response.in_progress
    assert events[0].type == "response.created"
    assert events[1].type == "response.in_progress"
    assert events[0].response.model == "devui"
    assert events[0].response.status == "in_progress"

    # Test AgentCompletedEvent
    complete_event = AgentCompletedEvent()
    events = await mapper.convert_event(complete_event, test_request)
    # AgentCompletedEvent no longer emits response.completed to avoid duplicates
    assert len(events) == 0

    # Test AgentFailedEvent
    error = Exception("Test error")
    failed_event = AgentFailedEvent(error=error)
    events = await mapper.convert_event(failed_event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.failed"
    assert events[0].response.status == "failed"
    assert events[0].response.error.message == "Test error"


async def test_response_id_is_stable_across_lifecycle_and_aggregation(mapper: MessageMapper) -> None:
    """The server tracking ID remains the OpenAI response ID for the full lifecycle."""
    request = AgentFrameworkRequest(
        model="devui",
        input="hello",
        extra_body={"response_id": "resp_tracking_123"},
    )

    started_events = await mapper.convert_event(AgentStartedEvent(), request)
    failed_events = await mapper.convert_event(AgentFailedEvent(error=RuntimeError("failed")), request)
    response = await mapper.aggregate_to_response([*started_events, *failed_events], request)

    assert [event.response.id for event in started_events] == ["resp_tracking_123", "resp_tracking_123"]
    assert failed_events[0].response.id == "resp_tracking_123"
    assert response.id == "resp_tracking_123"
    assert response.status == "failed"
    assert response.output == []


async def test_failed_response_retains_partial_output(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """A failed response includes text emitted before the failure."""
    partial_events = await mapper.convert_event(
        create_test_agent_update([Content.from_text(text="Partial output")]),
        test_request,
    )
    failed_events = await mapper.convert_event(
        AgentFailedEvent(error=RuntimeError("failed after output")),
        test_request,
    )

    response = await mapper.aggregate_to_response([*partial_events, *failed_events], test_request)

    assert response.status == "failed"
    assert response.error is not None
    assert response.error.message == "failed after output"
    assert response.output_text == "Partial output"


async def test_failed_response_retains_populated_message_output_item(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """A failed workflow response retains complete message output items."""
    output_events = await mapper.convert_event(
        WorkflowEvent("output", executor_id="final_executor", data="Partial workflow output"),
        test_request,
    )
    failed_events = await mapper.convert_event(
        AgentFailedEvent(error=RuntimeError("failed after workflow output")),
        test_request,
    )

    response = await mapper.aggregate_to_response([*output_events, *failed_events], test_request)

    assert response.status == "failed"
    assert response.error is not None
    assert response.error.message == "failed after workflow output"
    assert response.output_text == "Partial workflow output"


async def test_aggregation_preserves_delta_and_complete_message_order(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Delta-built and complete messages retain their first-seen order."""
    delta_events = await mapper.convert_event(
        create_test_agent_update([Content.from_text(text="First")]),
        test_request,
    )
    complete_events = await mapper.convert_event(
        WorkflowEvent("output", executor_id="final_executor", data="Second"),
        test_request,
    )

    response = await mapper.aggregate_to_response([*delta_events, *complete_events], test_request)

    assert response.output_text == "FirstSecond"
    assert [item.id for item in response.output if item.type == "message"] == [
        delta_events[0].item.id,
        complete_events[0].item.id,
    ]


async def test_agent_run_response_mapping(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test that mapper handles complete AgentResponse (non-streaming)."""
    response = create_agent_run_response("Complete response from run()")

    events = await mapper.convert_event(response, test_request)

    assert len(events) > 0
    text_events = [e for e in events if e.type == "response.output_text.delta"]
    assert len(text_events) > 0
    assert text_events[0].delta == "Complete response from run()"


# =============================================================================
# Workflow Executor Event Tests (using REAL classes, not mocks!)
# =============================================================================


async def test_executor_invoked_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test WorkflowEvent(type='executor_invoked') using the REAL class from agent_framework."""
    # Use real class, not mock!
    event = create_executor_invoked_event(executor_id="exec_123")

    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.output_item.added"
    # Access as dict since item might be ExecutorActionItem
    item = events[0].item if isinstance(events[0].item, dict) else events[0].item.model_dump()
    assert item["type"] == "executor_action"
    assert item["executor_id"] == "exec_123"
    assert item["status"] == "in_progress"


async def test_executor_completed_event_simple_data(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test WorkflowEvent(type='executor_completed') with simple dict data."""
    # Create event with simple data
    event = WorkflowEvent.executor_completed(executor_id="exec_123", data={"simple": "result"})

    # First need to invoke the executor to set up context
    invoke_event = create_executor_invoked_event(executor_id="exec_123")
    await mapper.convert_event(invoke_event, test_request)

    # Now complete it
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.output_item.done"
    item = events[0].item if isinstance(events[0].item, dict) else events[0].item.model_dump()
    assert item["type"] == "executor_action"
    assert item["executor_id"] == "exec_123"
    assert item["status"] == "completed"
    # Result should be serialized
    assert item["result"] == {"simple": "result"}


async def test_executor_completed_event_with_agent_response(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Test WorkflowEvent(type='executor_completed') with nested AgentExecutorResponse.

    This is a REGRESSION TEST for the serialization bug where
    WorkflowEvent.data contained AgentExecutorResponse with nested
    AgentResponse and Message objects (SerializationMixin) that
    Pydantic couldn't serialize.
    """
    # Create event with realistic nested data - the exact structure that caused the bug
    event = create_executor_completed_event(executor_id="exec_agent", with_agent_response=True)

    # Verify the data has the problematic structure
    assert hasattr(event.data, "agent_response")
    assert hasattr(event.data, "full_conversation")

    # First invoke the executor
    invoke_event = create_executor_invoked_event(executor_id="exec_agent")
    await mapper.convert_event(invoke_event, test_request)

    # Now complete - this should NOT raise serialization errors
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.output_item.done"

    # Get the item (might be Pydantic model or dict)
    item = events[0].item if isinstance(events[0].item, dict) else events[0].item.model_dump()
    assert item["type"] == "executor_action"
    assert item["executor_id"] == "exec_agent"
    assert item["status"] == "completed"

    # The result should be serialized (converted to dict)
    result = item["result"]
    assert result is not None
    # Should be a dict or list, not the original object
    assert isinstance(result, (dict, list))


async def test_executor_completed_event_serialization_to_json(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """REGRESSION TEST: Verify the full JSON serialization works.

    This tests the exact failure mode from the bug: calling model_dump_json()
    on the event containing nested SerializationMixin objects.
    """
    # Create the problematic event
    event = create_executor_completed_event(executor_id="exec_json_test", with_agent_response=True)

    # Invoke first
    invoke_event = create_executor_invoked_event(executor_id="exec_json_test")
    await mapper.convert_event(invoke_event, test_request)

    # Complete
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    done_event = events[0]

    # This is the critical test - model_dump_json() should NOT raise
    # "Unable to serialize unknown type: <class 'agent_framework._types.AgentResponse'>"
    try:
        json_str = done_event.model_dump_json()
        assert json_str is not None
        assert len(json_str) > 0
        # Verify it's valid JSON by checking it contains expected fields
        assert "executor_action" in json_str
        assert "exec_json_test" in json_str
        assert "completed" in json_str
    except Exception as e:
        pytest.fail(f"model_dump_json() raised an exception: {e}")


async def test_executor_failed_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test WorkflowEvent(type='executor_failed') using the REAL class."""
    # First invoke the executor
    invoke_event = create_executor_invoked_event(executor_id="exec_fail")
    await mapper.convert_event(invoke_event, test_request)

    # Now fail it
    event = create_executor_failed_event(executor_id="exec_fail", error_message="Executor failed")
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.output_item.done"
    item = events[0].item if isinstance(events[0].item, dict) else events[0].item.model_dump()
    assert item["type"] == "executor_action"
    assert item["executor_id"] == "exec_fail"
    assert item["status"] == "failed"
    assert "Executor failed" in str(item["error"])


async def test_executor_events_carry_created_at_timestamp(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """REGRESSION TEST: Executor mapped events must include a created_at timestamp.

    Without created_at, the frontend synthesizes timestamps using
    Math.max(baseTimestamp, lastTimestamp + 1) with second precision, forcing
    a minimum 1-second gap between sequential events regardless of their actual
    elapsed time.  This makes instant workflows appear to take multiple seconds
    in the DevUI timeline.
    """
    invoke_event = create_executor_invoked_event(executor_id="exec_ts")
    complete_event = create_executor_completed_event(executor_id="exec_ts")
    fail_event = create_executor_failed_event(executor_id="exec_ts_fail")

    invoked_results = await mapper.convert_event(invoke_event, test_request)
    completed_results = await mapper.convert_event(complete_event, test_request)

    # Set up a separate context for the failed path
    mapper2 = MessageMapper()
    await mapper2.convert_event(create_executor_invoked_event(executor_id="exec_ts_fail"), test_request)
    failed_results = await mapper2.convert_event(fail_event, test_request)

    for label, results in [
        ("executor_invoked", invoked_results),
        ("executor_completed", completed_results),
        ("executor_failed", failed_results),
    ]:
        assert results, f"mapper.convert_event should return events for {label}"
        for event in results:
            assert getattr(event, "created_at", None) is not None, (
                f"{label} mapped event {type(event).__name__} is missing 'created_at'. "
                "The frontend relies on this field for accurate workflow timeline timings."
            )
            assert event.created_at > 0, (
                f"{label} mapped event {type(event).__name__} has a non-positive "
                f"created_at value ({event.created_at!r}); expected a valid Unix timestamp."
            )


def test_custom_output_item_event_models_have_created_at_field() -> None:
    """MODEL TEST: CustomResponseOutputItemAddedEvent and Done must declare created_at.

    This guards against accidentally removing the field from the model definition.
    A missing field causes a downstream ValidationError instead of a clear test failure.
    """
    from agent_framework_devui.models._openai_custom import (
        CustomResponseOutputItemAddedEvent,
        CustomResponseOutputItemDoneEvent,
    )

    assert "created_at" in CustomResponseOutputItemAddedEvent.model_fields, (
        "CustomResponseOutputItemAddedEvent is missing 'created_at' in model_fields. "
        "The frontend uses this field for accurate workflow timeline timings."
    )
    assert "created_at" in CustomResponseOutputItemDoneEvent.model_fields, (
        "CustomResponseOutputItemDoneEvent is missing 'created_at' in model_fields. "
        "The frontend uses this field for accurate workflow timeline timings."
    )


async def test_executor_completed_maps_to_output_item_done_event(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Test executor_completed events are mapped to CustomResponseOutputItemDoneEvent.

    Ensures executor_completed does not fall through to the legacy
    ResponseWorkflowEventComplete path, which lacks a top-level created_at field.
    """
    from agent_framework_devui.models._openai_custom import ResponseWorkflowEventComplete

    invoke_event = create_executor_invoked_event(executor_id="exec_output_item")
    await mapper.convert_event(invoke_event, test_request)

    complete_event = create_executor_completed_event(executor_id="exec_output_item")
    results = await mapper.convert_event(complete_event, test_request)

    assert results, "mapper.convert_event should return events for executor_completed"

    workflow_events = [r for r in results if isinstance(r, ResponseWorkflowEventComplete)]
    assert not workflow_events, (
        "executor_completed should map to CustomResponseOutputItemDoneEvent, not ResponseWorkflowEventComplete."
    )

    output_item_done = [r for r in results if r.type == "response.output_item.done"]
    assert output_item_done, f"Expected at least one response.output_item.done event; got: {[r.type for r in results]}"


# =============================================================================
# Workflow Lifecycle Event Tests
# =============================================================================


async def test_workflow_started_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test WorkflowEvent(type='started') using the REAL class."""

    event = WorkflowEvent.started()
    events = await mapper.convert_event(event, test_request)

    # WorkflowEvent(type='started') should emit response.created and response.in_progress
    assert len(events) == 2
    assert events[0].type == "response.created"
    assert events[1].type == "response.in_progress"


async def test_workflow_status_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test WorkflowEvent(type='status') using the REAL class."""

    event = WorkflowEvent.status(state=WorkflowRunState.IN_PROGRESS)
    events = await mapper.convert_event(event, test_request)

    # Should emit some status-related event
    assert len(events) >= 0  # May emit events or may be filtered


# =============================================================================
# Magentic Event Tests - Testing WorkflowEvent[AgentResponseUpdate] with additional_properties
# =============================================================================


async def test_magentic_executor_event_with_agent_delta_metadata(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Test that WorkflowEvent[AgentResponseUpdate] with magentic_event_type='agent_delta' is handled correctly.

    This tests the ACTUAL event format Magentic emits - not a fake MagenticAgentDeltaEvent class.
    Magentic emits type='intermediate' WorkflowEvent instances with additional_properties
    containing magentic_event_type.
    """
    from agent_framework._types import AgentResponseUpdate
    from agent_framework._workflows._events import WorkflowEvent

    # Create the REAL event format that Magentic emits
    update = AgentResponseUpdate(
        contents=[Content.from_text(text="Hello from agent")],
        role="assistant",
        author_name="Writer",
        additional_properties={
            "magentic_event_type": "agent_delta",
            "agent_id": "writer_agent",
        },
    )
    event = WorkflowEvent("intermediate", executor_id="magentic_executor", data=update)

    events = await mapper.convert_event(event, test_request)

    # Should be treated as a regular WorkflowEvent[AgentResponseUpdate] with text content
    # The mapper should emit text delta events
    assert len(events) >= 1
    text_events = [e for e in events if getattr(e, "type", "") == "response.output_text.delta"]
    assert len(text_events) >= 1
    assert text_events[0].delta == "Hello from agent"


async def test_magentic_orchestrator_message_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test that WorkflowEvent[AgentResponseUpdate] with magentic_event_type='orchestrator_message' is handled.

    Magentic emits orchestrator planning/instruction messages using type='intermediate'
    WorkflowEvent instances with additional_properties containing magentic_event_type='orchestrator_message'.
    """
    from agent_framework._types import AgentResponseUpdate
    from agent_framework._workflows._events import WorkflowEvent

    # Create orchestrator message event (REAL format from Magentic)
    update = AgentResponseUpdate(
        contents=[Content.from_text(text="Planning: First, the writer will create content...")],
        role="assistant",
        author_name="Orchestrator",
        additional_properties={
            "magentic_event_type": "orchestrator_message",
            "orchestrator_message_kind": "task_ledger",
            "orchestrator_id": "magentic_orchestrator",
        },
    )
    event = WorkflowEvent("intermediate", executor_id="magentic_orchestrator", data=update)

    events = await mapper.convert_event(event, test_request)

    # Currently, mapper treats this as regular WorkflowEvent[AgentResponseUpdate] (no special handling)
    # This test documents the current behavior
    assert len(events) >= 1
    text_events = [e for e in events if getattr(e, "type", "") == "response.output_text.delta"]
    assert len(text_events) >= 1
    assert "Planning:" in text_events[0].delta


async def test_magentic_events_use_same_event_class_as_other_workflows(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Verify Magentic uses the same WorkflowEvent class as other workflows.

    This test documents that Magentic does NOT define separate event classes like
    MagenticAgentDeltaEvent - it reuses WorkflowEvent with metadata in
    additional_properties. Any mapper code checking for 'MagenticAgentDeltaEvent'
    class names is dead code.
    """
    from agent_framework._types import AgentResponseUpdate
    from agent_framework._workflows._events import WorkflowEvent

    # Create events the way different workflows do it
    # 1. Regular workflow (no additional_properties)
    regular_update = AgentResponseUpdate(
        contents=[Content.from_text(text="Regular workflow response")],
        role="assistant",
    )
    regular_event = WorkflowEvent("intermediate", executor_id="regular_executor", data=regular_update)

    # 2. Magentic workflow (with additional_properties)
    magentic_update = AgentResponseUpdate(
        contents=[Content.from_text(text="Magentic workflow response")],
        role="assistant",
        additional_properties={"magentic_event_type": "agent_delta"},
    )
    magentic_event = WorkflowEvent("intermediate", executor_id="magentic_executor", data=magentic_update)

    # Both should be the SAME class
    assert type(regular_event) is type(magentic_event)
    assert isinstance(regular_event, WorkflowEvent)
    assert isinstance(magentic_event, WorkflowEvent)

    # Both should be handled by the same isinstance check in mapper
    regular_events = await mapper.convert_event(regular_event, test_request)
    magentic_events = await mapper.convert_event(magentic_event, test_request)

    # Both produce text delta events
    regular_text = [e for e in regular_events if getattr(e, "type", "") == "response.output_text.delta"]
    magentic_text = [e for e in magentic_events if getattr(e, "type", "") == "response.output_text.delta"]

    assert len(regular_text) >= 1
    assert len(magentic_text) >= 1


# =============================================================================
# Unknown Content Fallback Tests
# =============================================================================


async def test_unknown_content_fallback(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test graceful handling of unknown content types."""

    class MockUnknownContent:
        def __init__(self):
            self.__class__.__name__ = "WeirdUnknownContent"

    context = mapper._get_or_create_context(test_request)
    unknown_content = MockUnknownContent()

    event = await mapper._create_unknown_content_event(unknown_content, context)

    assert event.type == "response.output_text.delta"
    assert "Unknown content type" in event.delta
    assert "WeirdUnknownContent" in event.delta


# =============================================================================
# output event (type='output') Tests
# =============================================================================


async def test_workflow_output_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test output event (type='output') is converted to output_item.added."""
    from agent_framework._workflows._events import WorkflowEvent

    event = WorkflowEvent("output", executor_id="final_executor", data="Final workflow output")
    events = await mapper.convert_event(event, test_request)

    # output event (type='output') should emit output_item.added
    assert len(events) == 1
    assert events[0].type == "response.output_item.added"
    # Check item contains the output text
    item = events[0].item
    assert item.type == "message"
    assert item.metadata["workflow_event_type"] == "output"
    assert item.metadata["workflow_output_kind"] == "terminal"
    assert item.metadata["executor_id"] == "final_executor"
    assert any("Final workflow output" in str(c) for c in item.content)


async def test_workflow_output_event_with_list_data(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test output event (type='output') with list data (common for sequential/concurrent workflows)."""
    from agent_framework import Message
    from agent_framework._workflows._events import WorkflowEvent

    # Sequential/Concurrent workflows often output list[Message]
    messages = [
        Message(role="user", contents=[Content.from_text(text="Hello")]),
        Message(role="assistant", contents=[Content.from_text(text="World")]),
    ]
    event = WorkflowEvent("output", executor_id="complete", data=messages)
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.output_item.added"


async def test_workflow_intermediate_event_with_agent_response_update_dispatched(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """A WorkflowEvent with type='intermediate' wrapping an AgentResponseUpdate is mapped
    just like type='output' / type='data' — to OpenAI text-delta events."""
    from agent_framework._workflows._events import WorkflowEvent

    update = AgentResponseUpdate(
        contents=[Content.from_text(text="intermediate progress")],
        role="assistant",
        author_name="non-designated-agent",
    )
    event = WorkflowEvent("intermediate", executor_id="non_designated", data=update)
    events = await mapper.convert_event(event, test_request)

    assert len(events) >= 1
    added_events = [e for e in events if getattr(e, "type", "") == "response.output_item.added"]
    assert added_events
    item = added_events[0].item
    assert item.metadata["workflow_event_type"] == "intermediate"
    assert item.metadata["workflow_output_kind"] == "intermediate"
    assert item.metadata["executor_id"] == "non_designated"
    text_events = [e for e in events if getattr(e, "type", "") == "response.output_text.delta"]
    assert len(text_events) >= 1
    assert text_events[0].metadata["workflow_event_type"] == "intermediate"
    assert text_events[0].metadata["workflow_output_kind"] == "intermediate"
    assert text_events[0].metadata["executor_id"] == "non_designated"
    assert text_events[0].delta == "intermediate progress"


async def test_workflow_intermediate_event_with_string_payload_renders_visible_text(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """A WorkflowEvent with type='intermediate' wrapping a plain string surfaces as a
    visible output item — not a generic completed-trace event. Without this, executors
    that ``await ctx.yield_output("plan: …")`` from non-designated nodes are silently
    dropped in DevUI."""
    from agent_framework._workflows._events import WorkflowEvent

    event = WorkflowEvent("intermediate", executor_id="planner", data="plan: starting work")
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.output_item.added"
    item = events[0].item
    assert item.type == "message"
    assert item.metadata["workflow_event_type"] == "intermediate"
    assert item.metadata["workflow_output_kind"] == "intermediate"
    assert item.metadata["executor_id"] == "planner"
    assert any("plan: starting work" in str(c) for c in item.content)


async def test_workflow_intermediate_event_with_message_payload_renders_visible_text(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """type='intermediate' wrapping a Message surfaces visibly — same path as type='output'."""
    from agent_framework import Message
    from agent_framework._workflows._events import WorkflowEvent

    msg = Message(role="assistant", contents=[Content.from_text(text="research note")])
    event = WorkflowEvent("intermediate", executor_id="researcher", data=msg)
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.output_item.added"
    item = events[0].item
    assert item.metadata["workflow_event_type"] == "intermediate"
    assert item.metadata["workflow_output_kind"] == "intermediate"
    assert item.metadata["executor_id"] == "researcher"
    assert any("research note" in str(c) for c in item.content)


async def test_workflow_data_event_keeps_intermediate_compatibility_metadata(
    mapper: MessageMapper, test_request: AgentFrameworkRequest
) -> None:
    """Deprecated type='data' workflow events remain visible and explicitly intermediate."""
    from agent_framework._workflows._events import WorkflowEvent

    with pytest.warns(DeprecationWarning):
        event = WorkflowEvent.emit(executor_id="legacy", data="legacy progress")
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.output_item.added"
    item = events[0].item
    assert item.metadata["workflow_event_type"] == "data"
    assert item.metadata["workflow_output_kind"] == "intermediate"
    assert item.metadata["executor_id"] == "legacy"
    assert any("legacy progress" in str(c) for c in item.content)


# =============================================================================
# failed event (type='failed') Tests
# =============================================================================


async def test_workflow_failed_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test failed event (type='failed') is converted to response.failed."""
    from agent_framework._workflows._events import WorkflowErrorDetails, WorkflowEvent

    details = WorkflowErrorDetails(
        error_type="TestError",
        message="Workflow failed due to test error",
        executor_id="failing_executor",
    )
    event = WorkflowEvent.failed(details=details)
    events = await mapper.convert_event(event, test_request)

    # failed event (type='failed') should emit response.failed
    assert len(events) >= 1
    # Find the failed event
    failed_events = [e for e in events if getattr(e, "type", "") == "response.failed"]
    assert len(failed_events) == 1, f"Expected response.failed, got types: {[getattr(e, 'type', '') for e in events]}"
    # Check response contains error info
    response = failed_events[0].response
    assert response.status == "failed"
    assert response.error is not None
    # Verify error message is correctly extracted from details.message (not "Unknown error")
    assert "Workflow failed due to test error" in response.error.message
    assert "Unknown error" not in response.error.message


async def test_workflow_failed_event_with_extra(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test failed event (type='failed') includes extra context when available."""
    from agent_framework._workflows._events import WorkflowErrorDetails, WorkflowEvent

    details = WorkflowErrorDetails(
        error_type="ValidationError",
        message="Input validation failed",
        executor_id="validation_executor",
        extra={"field": "email", "reason": "invalid format"},
    )
    event = WorkflowEvent.failed(details=details)
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.failed"
    response = events[0].response
    # Verify both the message and extra context are included
    assert "Input validation failed" in response.error.message
    assert "extra:" in response.error.message
    assert "email" in response.error.message


async def test_workflow_failed_event_with_traceback(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test failed event (type='failed') includes traceback when available."""
    from agent_framework._workflows._events import WorkflowErrorDetails, WorkflowEvent

    details = WorkflowErrorDetails(
        error_type="ValueError",
        message="Invalid input provided",
        traceback="Traceback (most recent call last):\n  File ...\nValueError: Invalid input",
        executor_id="validation_executor",
    )
    event = WorkflowEvent.failed(details=details)
    events = await mapper.convert_event(event, test_request)

    assert len(events) == 1
    assert events[0].type == "response.failed"


# =============================================================================
# WorkflowWarningEvent and WorkflowErrorEvent Tests
# =============================================================================


async def test_workflow_warning_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test WorkflowEvent(type='warning') is converted to trace event."""
    from agent_framework._workflows._events import WorkflowEvent

    event = WorkflowEvent.warning("This is a warning message")
    events = await mapper.convert_event(event, test_request)

    # WorkflowEvent(type='warning') should emit a trace event
    assert len(events) == 1
    assert events[0].type == "response.trace.completed"
    assert events[0].data["event_type"] == "warning"


async def test_workflow_error_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test WorkflowEvent(type='error') is converted to trace event."""
    from agent_framework._workflows._events import WorkflowEvent

    event = WorkflowEvent.error(ValueError("Something went wrong"))
    events = await mapper.convert_event(event, test_request)

    # WorkflowEvent(type='error') should emit a trace event
    assert len(events) == 1
    assert events[0].type == "response.trace.completed"
    assert events[0].data["event_type"] == "error"


# =============================================================================
# request_info event (type='request_info') Tests (Human-in-the-Loop)
# =============================================================================


async def test_request_info_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test request_info event (type='request_info') is converted to HIL request event."""
    from agent_framework._workflows._events import WorkflowEvent

    event = WorkflowEvent.request_info(
        request_id="req_123",
        source_executor_id="approval_executor",
        request_data={"action": "approve", "details": "Please approve this action"},
        response_type=str,
    )
    events = await mapper.convert_event(event, test_request)

    # request_info event (type='request_info') should emit response.request_info.requested
    assert len(events) >= 1
    # Check that request info is captured
    has_hil_event = any(getattr(e, "type", "") == "response.request_info.requested" for e in events)
    assert has_hil_event, f"Expected response.request_info.requested, got: {[getattr(e, 'type', '') for e in events]}"

    # Verify the event contains the expected data
    hil_event = [e for e in events if getattr(e, "type", "") == "response.request_info.requested"][0]
    assert hil_event.request_id == "req_123"
    assert hil_event.source_executor_id == "approval_executor"


# =============================================================================
# SuperStep Event Tests
# =============================================================================


async def test_superstep_started_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test superstep_started event (type='superstep_started') is handled gracefully."""
    from agent_framework._workflows._events import WorkflowEvent

    event = WorkflowEvent.superstep_started(iteration=1)
    events = await mapper.convert_event(event, test_request)

    # superstep_started event (type='superstep_started') may not emit events (internal workflow signal)
    # Just ensure it doesn't crash
    assert isinstance(events, list)


async def test_superstep_completed_event(mapper: MessageMapper, test_request: AgentFrameworkRequest) -> None:
    """Test superstep_completed event (type='superstep_completed') is handled gracefully."""
    from agent_framework._workflows._events import WorkflowEvent

    event = WorkflowEvent.superstep_completed(iteration=1)
    events = await mapper.convert_event(event, test_request)

    # superstep_completed event (type='superstep_completed') may not emit events (internal workflow signal)
    # Just ensure it doesn't crash
    assert isinstance(events, list)


# =============================================================================
# Reasoning Content Tests
# =============================================================================


async def test_map_reasoning_content_with_none_text(mapper: MessageMapper) -> None:
    """Test that TextReasoningContent with None text falls back to empty string without raising validation error."""
    from unittest.mock import MagicMock

    context = {"item_id": "item-1", "output_index": 0, "content_index": 0, "sequence_counter": 0}
    content = MagicMock()
    content.text = None

    event = await mapper._map_reasoning_content(content, context)
    assert event.type == "response.reasoning_text.delta"
    assert event.delta == ""


async def test_map_reasoning_content_with_valid_text(mapper: MessageMapper) -> None:
    """Test that TextReasoningContent with valid text maps delta properly."""
    from unittest.mock import MagicMock

    context = {"item_id": "item-1", "output_index": 0, "content_index": 0, "sequence_counter": 0}
    content = MagicMock()
    content.text = "Thinking through the steps..."

    event = await mapper._map_reasoning_content(content, context)
    assert event.type == "response.reasoning_text.delta"
    assert event.delta == "Thinking through the steps..."
