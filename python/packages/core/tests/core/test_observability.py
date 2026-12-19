# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterable, Awaitable, Mapping, Sequence
from types import ModuleType
from typing import TYPE_CHECKING, Any, Self, cast
from unittest.mock import Mock, patch

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

if TYPE_CHECKING:
    import opentelemetry._logs as otel_logs
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
else:
    try:
        import opentelemetry.logs as otel_logs
    except ModuleNotFoundError:
        import opentelemetry._logs as otel_logs

    try:
        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    except ModuleNotFoundError:
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from agent_framework import (
    AGENT_FRAMEWORK_USER_AGENT,
    Agent,
    AgentResponse,
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    ContextProvider,
    Message,
    RawAgent,
    ResponseStream,
    SupportsAgentRun,
    UsageDetails,
    WorkflowRunState,
    prepend_agent_framework_to_user_agent,
    tool,
)
from agent_framework._serialization import make_json_safe
from agent_framework.observability import (
    ROLE_EVENT_MAP,
    AgentTelemetryLayer,
    ChatTelemetryLayer,
    MessageListTimestampFilter,
    OtelAttr,
    _capture_message_events_v1_36,
    _capture_message_span_attributes_latest_experimental,
    _get_instructions_from_options,
    _import_otel_logs,
    _to_otel_choice_v1_36,
    _to_otel_input_events_v1_36,
    get_function_span,
)


def _span_attributes(span: Any) -> dict[str, Any]:
    attributes = span.attributes
    return dict(attributes) if attributes is not None else {}


# region Test constants


@pytest.mark.parametrize(
    "module_name",
    ["opentelemetry.logs", "opentelemetry.sdk.logs", "opentelemetry.sdk.logs.export"],
)
def test_import_otel_logs_prefers_public_module(module_name: str) -> None:
    expected = ModuleType(module_name)
    with patch("agent_framework.observability.importlib.import_module", return_value=expected) as import_module:
        assert _import_otel_logs(module_name) is expected
    import_module.assert_called_once_with(module_name)


@pytest.mark.parametrize(
    ("module_name", "missing_name"),
    [
        ("opentelemetry.logs", "opentelemetry.logs"),
        ("opentelemetry.sdk.logs", "opentelemetry.sdk.logs"),
        ("opentelemetry.sdk.logs.export", "opentelemetry.sdk.logs"),
        ("opentelemetry.sdk.logs.export", "opentelemetry.sdk.logs.export"),
    ],
)
def test_import_otel_logs_falls_back_to_legacy_module(module_name: str, missing_name: str) -> None:
    legacy_name = module_name.replace(".logs", "._logs")
    expected = ModuleType(legacy_name)
    with patch(
        "agent_framework.observability.importlib.import_module",
        side_effect=[ModuleNotFoundError(name=missing_name), expected],
    ) as import_module:
        assert _import_otel_logs(module_name) is expected
    assert [call.args[0] for call in import_module.call_args_list] == [module_name, legacy_name]


@pytest.mark.parametrize("module_name", ["opentelemetry.logs", "opentelemetry.sdk.logs.export"])
def test_import_otel_logs_does_not_hide_missing_dependencies(module_name: str) -> None:
    error = ModuleNotFoundError(name="missing_dependency")
    with (
        patch("agent_framework.observability.importlib.import_module", side_effect=error) as import_module,
        pytest.raises(ModuleNotFoundError) as raised,
    ):
        _import_otel_logs(module_name)
    assert raised.value is error
    import_module.assert_called_once_with(module_name)


def test_role_event_map():
    """Test that ROLE_EVENT_MAP contains expected mappings."""
    assert ROLE_EVENT_MAP["system"] == OtelAttr.SYSTEM_MESSAGE
    assert ROLE_EVENT_MAP["user"] == OtelAttr.USER_MESSAGE
    assert ROLE_EVENT_MAP["assistant"] == OtelAttr.ASSISTANT_MESSAGE
    assert ROLE_EVENT_MAP["tool"] == OtelAttr.TOOL_MESSAGE


def test_enum_values():
    """Test that OtelAttr enum has expected values."""
    assert OtelAttr.OPERATION == "gen_ai.operation.name"
    assert OtelAttr.SYSTEM == "gen_ai.system"
    assert OtelAttr.REQUEST_MODEL == "gen_ai.request.model"
    assert OtelAttr.CHAT_COMPLETION_OPERATION == "chat"
    assert OtelAttr.TOOL_EXECUTION_OPERATION == "execute_tool"
    assert OtelAttr.AGENT_INVOKE_OPERATION == "invoke_agent"


# region Test MessageListTimestampFilter


def test_filter_without_index_key():
    """Test filter method when record doesn't have INDEX_KEY."""
    log_filter = MessageListTimestampFilter()
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname="", lineno=0, msg="test message", args=(), exc_info=None
    )
    original_created = record.created

    result = log_filter.filter(record)

    assert result is True
    assert record.created == original_created


def test_filter_with_index_key():
    """Test filter method when record has INDEX_KEY."""
    log_filter = MessageListTimestampFilter()
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname="", lineno=0, msg="test message", args=(), exc_info=None
    )
    original_created = record.created

    # Add the index key
    setattr(record, MessageListTimestampFilter.INDEX_KEY, 5)

    result = log_filter.filter(record)

    assert result is True
    # Should increment by 5 microseconds (5 * 1e-6)
    assert record.created == original_created + 5 * 1e-6


def test_index_key_constant():
    """Test that INDEX_KEY constant is correctly defined."""
    assert MessageListTimestampFilter.INDEX_KEY == "chat_message_index"


# region Test get_function_span


def test_start_span_basic(span_exporter: InMemorySpanExporter):
    """Test starting a span with basic function info."""
    # Create a mock function
    mock_function = Mock()
    mock_function.name = "test_function"
    mock_function.description = "Test function description"
    attributes = {
        OtelAttr.OPERATION: OtelAttr.TOOL_EXECUTION_OPERATION,
        OtelAttr.TOOL_NAME: "test_function",
        OtelAttr.TOOL_DESCRIPTION: "Test function description",
        OtelAttr.TOOL_TYPE: "function",
    }
    span_exporter.clear()
    with get_function_span(attributes) as function_span:  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        assert function_span is not None
        function_span.set_attribute("test_attr", "test_value")

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "execute_tool test_function"
    assert span.attributes["test_attr"] == "test_value"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.TOOL_EXECUTION_OPERATION  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_NAME] == "test_function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_DESCRIPTION] == "Test function description"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


def test_start_span_with_tool_call_id(span_exporter: InMemorySpanExporter):
    """Test starting a span with tool_call_id."""

    tool_call_id = "test_call_123"
    attributes = {
        OtelAttr.OPERATION: OtelAttr.TOOL_EXECUTION_OPERATION,
        OtelAttr.TOOL_NAME: "test_function",
        OtelAttr.TOOL_DESCRIPTION: "Test function",
        OtelAttr.TOOL_TYPE: "function",
        OtelAttr.TOOL_CALL_ID: tool_call_id,
    }

    span_exporter.clear()
    with get_function_span(attributes) as function_span:  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        assert function_span is not None
        function_span.set_attribute("test_attr", "test_value")
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "execute_tool test_function"
    assert span.attributes["test_attr"] == "test_value"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_CALL_ID] == tool_call_id  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    # Verify all attributes
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.TOOL_EXECUTION_OPERATION  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_NAME] == "test_function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_DESCRIPTION] == "Test function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_TYPE] == "function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.fixture
def mock_chat_client():
    """Create a mock chat client for testing."""

    class MockChatClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def __init__(self) -> None:
            super().__init__()
            self.observed_options: list[dict[str, Any]] = []

        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            self.observed_options.append(dict(options))
            if stream:
                return self._get_streaming_response(messages=messages, options=options, **kwargs)

            async def _get() -> ChatResponse:
                return await self._get_non_streaming_response(messages=messages, options=options, **kwargs)

            return _get()

        async def _get_non_streaming_response(
            self, *, messages: Sequence[Message], options: Mapping[str, Any], **kwargs: Any
        ) -> ChatResponse:
            return ChatResponse(
                messages=[Message("assistant", ["Test response"])],
                usage_details=UsageDetails(input_token_count=10, output_token_count=20),
                finish_reason=None,
            )

        def _get_streaming_response(
            self, *, messages: Sequence[Message], options: Mapping[str, Any], **kwargs: Any
        ) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(contents=[Content.from_text("Hello")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text(" world")], role="assistant", finish_reason="stop")

            def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                return ChatResponse.from_updates(updates, output_format_type=options.get("response_format"))

            return ResponseStream(_stream(), finalizer=_finalize)

    return MockChatClient


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_telemetry_conversation_override_is_scoped_and_telemetry_only(
    mock_chat_client: Any,
    span_exporter: InMemorySpanExporter,
    stream: bool,
) -> None:
    """An application conversation id changes telemetry without changing provider options."""
    from agent_framework.observability import (
        _use_telemetry_conversation_id,  # pyright: ignore[reportPrivateUsage]
    )

    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test message"])]
    provider_options = {
        "model": "Test",
        "conversation_id": "provider-conversation",
        "metadata": {"sentinel": "unchanged"},
    }
    expected_options = {
        "model": "Test",
        "conversation_id": "provider-conversation",
        "metadata": {"sentinel": "unchanged"},
    }

    async def invoke() -> None:
        if stream:
            response_stream = client.get_response(messages=messages, stream=True, options=provider_options)
            async for _ in response_stream:
                pass
            await response_stream.get_final_response()
            return
        await client.get_response(messages=messages, stream=False, options=provider_options)

    span_exporter.clear()
    with _use_telemetry_conversation_id("application-thread"):
        await invoke()

    assert provider_options == expected_options
    assert client.observed_options == [expected_options]
    scoped_spans = span_exporter.get_finished_spans()
    assert len(scoped_spans) == 1
    assert scoped_spans[0].attributes is not None
    assert scoped_spans[0].attributes.get(OtelAttr.CONVERSATION_ID) == "application-thread"

    span_exporter.clear()
    await invoke()

    assert provider_options == expected_options
    assert client.observed_options == [expected_options, expected_options]
    unscoped_spans = span_exporter.get_finished_spans()
    assert len(unscoped_spans) == 1
    assert unscoped_spans[0].attributes is not None
    assert unscoped_spans[0].attributes.get(OtelAttr.CONVERSATION_ID) != "application-thread"


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_chat_client_observability(mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data):
    """Test that when diagnostics are enabled, telemetry is applied."""
    client = mock_chat_client()

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    response = await client.get_response(messages=messages, options={"model": "Test"})
    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "chat Test"
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.CHAT_COMPLETION_OPERATION  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "Test"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.INPUT_TOKENS] == 10  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.OUTPUT_TOKENS] == 20  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    if enable_sensitive_data:
        assert span.attributes[OtelAttr.INPUT_MESSAGES] is not None  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
        assert span.attributes[OtelAttr.OUTPUT_MESSAGES] is not None  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_chat_client_observability_accepts_model_in_client_kwargs(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data, stream: bool
):
    """Test that model in client_kwargs overrides the default model without TypeError."""
    client = mock_chat_client()

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    if stream:
        resp_stream = client.get_response(messages=messages, stream=True, client_kwargs={"model": "override-model"})
        async for _ in resp_stream:
            pass
        response = await resp_stream.get_final_response()
    else:
        response = await client.get_response(messages=messages, client_kwargs={"model": "override-model"})
    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.attributes is not None  # ensure attributes dict exists for type checkers
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "override-model"


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_chat_client_observability_accepts_model_option(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that telemetry also captures the modern model option."""
    client = mock_chat_client()

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    response = await client.get_response(messages=messages, options={"model": "Test"})
    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "Test"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_chat_client_streaming_observability(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test streaming telemetry through the chat telemetry mixin."""
    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]
    span_exporter.clear()
    # Collect all yielded updates
    updates = []
    stream = client.get_response(stream=True, messages=messages, options={"model": "Test"})
    async for update in stream:
        updates.append(update)
    await stream.get_final_response()

    # Verify we got the expected updates, this shouldn't be dependent on otel
    assert len(updates) == 2
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "chat Test"
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.CHAT_COMPLETION_OPERATION  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "Test"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    if enable_sensitive_data:
        assert span.attributes[OtelAttr.INPUT_MESSAGES] is not None  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
        assert span.attributes[OtelAttr.OUTPUT_MESSAGES] is not None  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_observability_with_instructions(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that system_instructions from options are captured in LLM span."""
    import json

    client = mock_chat_client()

    messages = [Message(role="user", contents=["Test message"])]
    options = {"model": "Test", "instructions": "You are a helpful assistant."}
    span_exporter.clear()
    response = await client.get_response(messages=messages, options=options)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify system_instructions attribute is set
    assert OtelAttr.SYSTEM_INSTRUCTIONS in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert len(system_instructions) == 1
    assert system_instructions[0]["content"] == "You are a helpful assistant."

    # Verify input_messages excludes system instructions
    input_messages = json.loads(span.attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert [msg.get("role") for msg in input_messages] == ["user"]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_baseline_semconv_omits_system_instructions(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that baseline v1.36.0 telemetry omits the post-v1.36.0 system instructions attribute."""
    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""
    client = mock_chat_client()

    await client.get_response(
        messages=[Message(role="user", contents=["Test message"])],
        options={"model": "Test", "instructions": "You are a helpful assistant."},
    )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert OtelAttr.SYSTEM_INSTRUCTIONS not in spans[0].attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_streaming_observability_with_instructions(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test streaming telemetry captures system_instructions from options."""
    import json

    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]
    options = {"model": "Test", "instructions": "You are a helpful assistant."}
    span_exporter.clear()

    updates = []
    stream = client.get_response(stream=True, messages=messages, options=options)
    async for update in stream:
        updates.append(update)
    await stream.get_final_response()

    assert len(updates) == 2
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify system_instructions attribute is set
    assert OtelAttr.SYSTEM_INSTRUCTIONS in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert len(system_instructions) == 1
    assert system_instructions[0]["content"] == "You are a helpful assistant."

    input_messages = json.loads(span.attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert [msg.get("role") for msg in input_messages] == ["user"]


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_chat_client_streaming_sync_setup_span_is_parented_to_chat_span(
    span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Regression guard for the streaming sync-setup parenting gap.

    When a chat client subclass creates spans inside ``_inner_get_response`` during
    the synchronous setup phase (before returning the ``ResponseStream``), those
    spans must be nested under the chat-completion span produced by
    ``ChatTelemetryLayer``. The chat span is created via ``_start_streaming_span``
    (which does not attach the span as current) and ``with_pull_context_manager``
    only activates the span around each pull, so the synchronous setup window
    would otherwise see the chat span existing-but-not-current. ``ChatTelemetryLayer``
    therefore wraps the synchronous ``super_get_response(...)`` call in
    ``_activate_span(span)`` so subclass spans opened during setup parent correctly.
    """
    from agent_framework.observability import get_tracer

    class SyncSetupChatClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(
            self, *, messages: Sequence[Message], stream: bool, options: Mapping[str, Any], **kwargs: Any
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            assert stream is True, "this fixture only exercises the streaming path"

            # Synchronous setup the subclass performs before the stream object is
            # constructed. Real clients do payload building, auth resolution, etc.
            # here. We model that as a child span the subclass wants to nest under
            # the chat-completion span.
            with get_tracer().start_as_current_span("subclass_sync_setup") as setup_span:
                setup_span.set_attribute("subclass.work", "payload_build")

            async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(contents=[Content.from_text("hi")], role="assistant", finish_reason="stop")

            def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                return ChatResponse.from_updates(updates)

            return ResponseStream(_stream(), finalizer=_finalize)

    client = SyncSetupChatClient()
    span_exporter.clear()

    stream = client.get_response(stream=True, messages=[Message("user", ["go"])], options={"model": "Test"})
    async for _update in stream:
        pass
    await stream.get_final_response()

    spans = span_exporter.get_finished_spans()
    chat_spans = [s for s in spans if s.name == "chat Test"]
    setup_spans = [s for s in spans if s.name == "subclass_sync_setup"]

    assert len(chat_spans) == 1, f"expected exactly one chat span, got {[s.name for s in spans]}"
    assert len(setup_spans) == 1, f"expected exactly one setup span, got {[s.name for s in spans]}"

    chat_span = chat_spans[0]
    setup_span = setup_spans[0]

    # Both spans must be part of the same trace.
    assert setup_span.context is not None
    assert chat_span.context is not None
    assert setup_span.context.trace_id == chat_span.context.trace_id, (
        "setup span ended up in a different trace from the chat span; "
        "they should share the trace produced by ChatTelemetryLayer"
    )

    # And the chat span must be the parent of the setup span.
    assert setup_span.parent is not None, (
        "subclass setup span has no parent; expected it to be a child of the chat span"
    )
    assert setup_span.parent.span_id == chat_span.context.span_id, (
        "subclass setup span is not parented to the chat span "
        f"(parent={setup_span.parent.span_id:x}, chat={chat_span.context.span_id:x}); "
        "this is the streaming sync-setup parenting gap"
    )


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_streaming_input_events_correlated_to_chat_span(
    mock_chat_client,
    span_exporter: InMemorySpanExporter,
    log_record_exporter,
    enable_sensitive_data,
) -> None:
    """Regression guard: streaming input events must carry the chat span's trace/span id.

    ``_capture_message_events_v1_36`` emits the baseline v1.36.0 GenAI message events via the
    native OTel event logger, which derives trace/span correlation from whatever span is
    current in the ambient context at emit time. In the streaming path the chat span is
    started with ``_start_streaming_span`` (not attached as current), so those events must be
    emitted while the chat span is explicitly activated -- otherwise they get correlated with
    the caller's (parent) span instead of this chat operation.
    """
    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]

    stream = client.get_response(stream=True, messages=messages, options={"model": "Test"})
    async for _update in stream:
        pass
    await stream.get_final_response()

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    chat_span = spans[0]
    assert chat_span.context is not None

    user_message_records = [
        record.log_record
        for record in log_record_exporter.get_finished_logs()
        if record.log_record.event_name == OtelAttr.USER_MESSAGE.value
    ]
    assert len(user_message_records) == 1
    user_message_record = user_message_records[0]

    assert user_message_record.trace_id == chat_span.context.trace_id, (
        "input event was not correlated with the chat span's trace"
    )
    assert user_message_record.span_id == chat_span.context.span_id, (
        "input event was not correlated with the chat span; it must be emitted while the "
        "chat span is activated as current"
    )


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_streaming_output_events_correlated_to_chat_span(
    mock_chat_client,
    span_exporter: InMemorySpanExporter,
    log_record_exporter,
    enable_sensitive_data,
) -> None:
    """Regression guard: streaming output (choice) events must carry the chat span's trace/span id.

    ``_finalize_stream`` runs as a cleanup hook after the final iterator pull has already exited
    its ``_activate_span(span)`` context, so the chat span is no longer current by the time output
    events are emitted there. They must therefore be emitted inside an explicit
    ``_activate_span(span)`` block, otherwise they get correlated with whatever span happens to be
    current in the consuming context instead of this chat operation.
    """
    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]

    stream = client.get_response(stream=True, messages=messages, options={"model": "Test"})
    async for _update in stream:
        pass
    await stream.get_final_response()

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    chat_span = spans[0]
    assert chat_span.context is not None

    choice_records = [
        record.log_record
        for record in log_record_exporter.get_finished_logs()
        if record.log_record.event_name == OtelAttr.CHOICE.value
    ]
    assert len(choice_records) == 1
    choice_record = choice_records[0]

    assert choice_record.trace_id == chat_span.context.trace_id, (
        "output event was not correlated with the chat span's trace"
    )
    assert choice_record.span_id == chat_span.context.span_id, (
        "output event was not correlated with the chat span; it must be emitted while the "
        "chat span is activated as current during stream finalization"
    )


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_observability_with_system_message_and_instructions(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test input chat-history system messages stay in input_messages when instructions are separate."""
    import json

    client = mock_chat_client()

    messages = [
        Message(role="system", contents=["Original system message"]),
        Message(role="user", contents=["Test message"]),
    ]
    options = {"model": "Test", "instructions": "Framework system instruction"}
    span_exporter.clear()
    response = await client.get_response(messages=messages, options=options)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert system_instructions == [{"type": "text", "content": "Framework system instruction"}]

    input_messages = json.loads(span.attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert [msg.get("role") for msg in input_messages] == ["system", "user"]
    assert input_messages[0]["parts"][0]["content"] == "Original system message"
    assert input_messages[1]["parts"][0]["content"] == "Test message"


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_observability_without_instructions(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that system_instructions attribute is not set when instructions are not provided."""
    client = mock_chat_client()

    messages = [Message(role="user", contents=["Test message"])]
    options = {"model": "Test"}  # No instructions
    span_exporter.clear()
    response = await client.get_response(messages=messages, options=options)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify system_instructions attribute is NOT set
    assert OtelAttr.SYSTEM_INSTRUCTIONS not in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_observability_with_empty_instructions(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that system_instructions attribute is not set when instructions is an empty string."""
    client = mock_chat_client()

    messages = [Message(role="user", contents=["Test message"])]
    options = {"model": "Test", "instructions": ""}  # Empty string
    span_exporter.clear()
    response = await client.get_response(messages=messages, options=options)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Empty string should not set system_instructions
    assert OtelAttr.SYSTEM_INSTRUCTIONS not in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_observability_with_list_instructions(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that list-type instructions are correctly captured."""
    import json

    client = mock_chat_client()

    messages = [Message(role="user", contents=["Test message"])]
    options = {"model": "Test", "instructions": ["Instruction 1", "Instruction 2"]}
    span_exporter.clear()
    response = await client.get_response(messages=messages, options=options)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify system_instructions attribute contains both instructions
    assert OtelAttr.SYSTEM_INSTRUCTIONS in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert len(system_instructions) == 2
    assert system_instructions[0]["content"] == "Instruction 1"
    assert system_instructions[1]["content"] == "Instruction 2"


async def test_chat_client_without_model_observability(mock_chat_client, span_exporter: InMemorySpanExporter):
    """Test telemetry shouldn't fail when the model is not provided for unknown reason."""
    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]
    span_exporter.clear()
    response = await client.get_response(messages=messages)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    assert span.name == "chat unknown"
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.CHAT_COMPLETION_OPERATION  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "unknown"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


async def test_chat_client_streaming_without_model_observability(mock_chat_client, span_exporter: InMemorySpanExporter):
    """Test streaming telemetry shouldn't fail when the model is not provided for unknown reason."""
    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]
    span_exporter.clear()
    # Collect all yielded updates
    updates = []
    stream = client.get_response(stream=True, messages=messages)
    async for update in stream:
        updates.append(update)
    await stream.get_final_response()

    # Verify we got the expected updates, this shouldn't be dependent on otel
    assert len(updates) == 2
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "chat unknown"
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.CHAT_COMPLETION_OPERATION  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "unknown"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


def test_prepend_user_agent_with_none_value():
    """Test prepend user agent with None value in headers."""
    headers = {"User-Agent": None}
    result = prepend_agent_framework_to_user_agent(headers)

    # Should handle None gracefully
    assert "User-Agent" in result
    assert AGENT_FRAMEWORK_USER_AGENT in str(result["User-Agent"])


@pytest.fixture
def mock_chat_agent():
    """Create a mock chat client agent for testing."""

    class _MockChatClientAgent:
        AGENT_PROVIDER_NAME = "test_agent_system"

        def __init__(self):
            self.id = "test_agent_id"
            self.name = "test_agent"
            self.description = "Test agent description"
            self.default_options: dict[str, Any] = {"model": "TestModel"}

        def run(self, messages=None, *, session=None, stream=False, **kwargs):
            if stream:
                return self._run_stream_impl(messages=messages, **kwargs)
            return self._run_impl(messages=messages, **kwargs)

        async def _run_impl(self, messages=None, *, session=None, **kwargs):
            return AgentResponse(
                messages=[Message("assistant", ["Agent response"])],
                usage_details=UsageDetails(input_token_count=15, output_token_count=25),
                response_id="test_response_id",
            )

        async def _run_stream_impl(self, messages=None, *, session=None, **kwargs):
            from agent_framework import AgentResponse, AgentResponseUpdate, ResponseStream

            async def _stream():
                yield AgentResponseUpdate(contents=[Content.from_text("Hello")], role="assistant")
                yield AgentResponseUpdate(contents=[Content.from_text(" from agent")], role="assistant")

            return ResponseStream(
                _stream(),
                finalizer=AgentResponse.from_updates,
            )

    class MockChatClientAgent(AgentTelemetryLayer, _MockChatClientAgent):  # type: ignore[misc]  # pyrefly: ignore[inconsistent-inheritance]  # ty: ignore[incompatible-method-override]
        pass

    return MockChatClientAgent


async def test_agent_telemetry_conversation_override_is_scoped(
    mock_chat_agent: SupportsAgentRun,
    span_exporter: InMemorySpanExporter,
) -> None:
    """An application-managed conversation id overrides provider continuation for one run only."""
    from agent_framework import AgentSession
    from agent_framework.observability import (
        _use_telemetry_conversation_id,  # pyright: ignore[reportPrivateUsage]
    )

    agent = mock_chat_agent()  # type: ignore[operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]
    session = AgentSession(service_session_id="provider-conversation")
    span_exporter.clear()

    with _use_telemetry_conversation_id("application-thread"):
        await agent.run("First turn", session=session)
    await agent.run("Second turn", session=session)

    spans = span_exporter.get_finished_spans()
    conversation_ids = []
    for span in spans:
        assert span.attributes is not None
        conversation_ids.append(span.attributes.get(OtelAttr.CONVERSATION_ID))

    assert conversation_ids == [
        "application-thread",
        "provider-conversation",
    ]


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_agent_span_captures_response_telemetry_without_inner_chat_span(
    mock_chat_agent: SupportsAgentRun, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Agent spans should retain response telemetry when no inner chat span owns it."""

    agent = mock_chat_agent()  # type: ignore[operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]

    span_exporter.clear()
    response = await agent.run("Test message")
    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "invoke_agent test_agent"
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.AGENT_INVOKE_OPERATION  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.AGENT_ID] == "test_agent_id"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.AGENT_NAME] == "test_agent"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.AGENT_DESCRIPTION] == "Test agent description"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "TestModel"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.RESPONSE_ID] == "test_response_id"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.INPUT_TOKENS] == 15  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.OUTPUT_TOKENS] == 25  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    if enable_sensitive_data:
        assert span.attributes[OtelAttr.OUTPUT_MESSAGES] is not None  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_agent_streaming_response_with_diagnostics_enabled(
    mock_chat_agent: SupportsAgentRun, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test agent streaming telemetry through the agent telemetry mixin."""
    agent = mock_chat_agent()  # type: ignore[operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]
    span_exporter.clear()
    updates = []
    stream = agent.run("Test message", stream=True)
    async for update in stream:
        updates.append(update)
    await stream.get_final_response()

    # Verify we got the expected updates
    assert len(updates) == 2
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "invoke_agent test_agent"
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.AGENT_INVOKE_OPERATION  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.AGENT_ID] == "test_agent_id"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.AGENT_NAME] == "test_agent"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.AGENT_DESCRIPTION] == "Test agent description"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "TestModel"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    if enable_sensitive_data:
        assert span.attributes.get(OtelAttr.OUTPUT_MESSAGES) is not None  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]  # Streaming, so no usage yet


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_agent_streaming_sync_setup_span_is_parented_to_agent_span(
    span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Regression guard for the streaming sync-setup parenting gap in ``AgentTelemetryLayer``.

    Mirrors :func:`test_chat_client_streaming_sync_setup_span_is_parented_to_chat_span`
    but at the agent layer. When an agent's ``run(stream=True)`` synchronously
    constructs the ``ResponseStream`` (rather than returning a coroutine that
    the framework wraps via ``ResponseStream.from_awaitable``), any spans the
    subclass opens during that synchronous setup must still be nested under
    the agent invoke span produced by ``AgentTelemetryLayer``.

    The agent invoke span is created via ``_start_streaming_span`` (which does
    not attach the span as current) and ``with_pull_context_manager`` only
    activates the span around each pull, so the synchronous setup window would
    otherwise see the agent span existing-but-not-current. ``BaseAgent.run``
    happens to side-step this by always wrapping its streaming path in
    ``from_awaitable``, but subclasses that return a stream synchronously do not
    get the same protection. ``AgentTelemetryLayer`` therefore wraps the
    synchronous ``execute()`` call in ``_activate_span(span)`` so subclass spans
    opened during setup parent correctly regardless of the return shape.
    """
    from agent_framework import AgentResponse, AgentResponseUpdate
    from agent_framework.observability import get_tracer

    class _SyncSetupAgent:
        AGENT_PROVIDER_NAME = "test_agent_system"

        def __init__(self) -> None:
            self.id = "sync_setup_agent_id"
            self.name = "sync_setup_agent"
            self.description = "Agent that performs synchronous setup before streaming."
            self.default_options: dict[str, Any] = {"model": "TestModel"}

        def run(self, messages=None, *, session=None, stream=False, **kwargs):  # type: ignore[no-untyped-def]
            assert stream is True, "this fixture only exercises the streaming path"

            # Synchronous setup the agent subclass performs before constructing
            # the ResponseStream (e.g. resolving credentials, building payload,
            # opening transport). Real subclasses may want spans here to nest
            # under the agent invoke span.
            with get_tracer().start_as_current_span("agent_subclass_sync_setup") as setup_span:
                setup_span.set_attribute("agent.subclass.work", "payload_build")

            async def _stream() -> AsyncIterable[AgentResponseUpdate]:
                yield AgentResponseUpdate(contents=[Content.from_text("hi")], role="assistant")

            return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)

    class SyncSetupAgent(AgentTelemetryLayer, _SyncSetupAgent):  # type: ignore
        pass

    agent = SyncSetupAgent()
    span_exporter.clear()

    stream = agent.run("go", stream=True)
    async for _update in stream:
        pass
    await stream.get_final_response()

    spans = span_exporter.get_finished_spans()
    agent_spans = [s for s in spans if s.name == "invoke_agent sync_setup_agent"]
    setup_spans = [s for s in spans if s.name == "agent_subclass_sync_setup"]

    assert len(agent_spans) == 1, f"expected exactly one agent span, got {[s.name for s in spans]}"
    assert len(setup_spans) == 1, f"expected exactly one setup span, got {[s.name for s in spans]}"

    agent_span = agent_spans[0]
    setup_span = setup_spans[0]

    # Both spans must be part of the same trace.
    assert setup_span.context is not None
    assert agent_span.context is not None
    assert setup_span.context.trace_id == agent_span.context.trace_id, (
        "setup span ended up in a different trace from the agent span; "
        "they should share the trace produced by AgentTelemetryLayer"
    )

    # And the agent span must be the parent of the setup span.
    assert setup_span.parent is not None, (
        "agent subclass setup span has no parent; expected it to be a child of the agent span"
    )
    assert setup_span.parent.span_id == agent_span.context.span_id, (
        "agent subclass setup span is not parented to the agent span "
        f"(parent={setup_span.parent.span_id:x}, agent={agent_span.context.span_id:x}); "
        "this is the streaming sync-setup parenting gap at the agent layer"
    )


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_function_call_with_error_handling(
    span_exporter: InMemorySpanExporter, enable_sensitive_data: bool
) -> None:
    """Test that function call errors are properly captured in telemetry."""
    private_error_detail = "founder-secret-token"

    # Create a function that raises an error using the decorator
    @tool(name="failing_function", description="A function that fails")
    async def failing_function(param: str) -> str:
        raise ValueError(f"Function execution failed: {private_error_detail}")

    span_exporter.clear()

    # Execute function and expect it to raise an error
    with pytest.raises(ValueError, match="Function execution failed"):
        await failing_function.invoke(param="test_value", tool_call_id="test_call_456")

    # Verify span was created and error was captured
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify span name and basic attributes
    assert span.name == "execute_tool failing_function"
    assert span.attributes is not None
    assert span.attributes[OtelAttr.OPERATION.value] == OtelAttr.TOOL_EXECUTION_OPERATION
    assert span.attributes[OtelAttr.TOOL_NAME] == "failing_function"
    assert span.attributes[OtelAttr.TOOL_CALL_ID] == "test_call_456"

    # Verify error status was set
    assert span.status.status_code == StatusCode.ERROR
    assert (private_error_detail in (span.status.description or "")) is enable_sensitive_data

    # Verify error type attribute was set
    assert span.attributes[OtelAttr.ERROR_TYPE] == "ValueError"

    exception_events = [event for event in span.events if event.name == "exception"]
    assert bool(exception_events) is enable_sensitive_data
    if enable_sensitive_data:
        exception_event = exception_events[0]
        assert exception_event.attributes is not None
        assert exception_event.attributes["exception.type"] == "ValueError"
        exception_message = exception_event.attributes["exception.message"]
        assert isinstance(exception_message, str)
        assert private_error_detail in exception_message


# region Test OTEL environment variable parsing


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_get_exporters_from_env_with_grpc_endpoint(monkeypatch):
    """Test _get_exporters_from_env with OTEL_EXPORTER_OTLP_ENDPOINT (gRPC)."""
    from agent_framework.observability import _get_exporters_from_env

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")

    exporters = _get_exporters_from_env()

    # Should return 3 exporters (trace, metrics, logs)
    assert len(exporters) == 3


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_get_exporters_from_env_with_http_endpoint(monkeypatch):
    """Test _get_exporters_from_env with OTEL_EXPORTER_OTLP_ENDPOINT (HTTP)."""
    from agent_framework.observability import _get_exporters_from_env

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http")

    exporters = _get_exporters_from_env()

    # Should return 3 exporters (trace, metrics, logs)
    assert len(exporters) == 3


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_get_exporters_from_env_with_individual_endpoints(monkeypatch):
    """Test _get_exporters_from_env with individual signal endpoints."""
    from agent_framework.observability import _get_exporters_from_env

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://localhost:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "http://localhost:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "http://localhost:4319")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")

    exporters = _get_exporters_from_env()

    # Should return 3 exporters (trace, metrics, logs)
    assert len(exporters) == 3


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_get_exporters_from_env_with_headers(monkeypatch):
    """Test _get_exporters_from_env with OTEL_EXPORTER_OTLP_HEADERS."""
    from agent_framework.observability import _get_exporters_from_env

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "key1=value1,key2=value2")

    exporters = _get_exporters_from_env()

    # Should return 3 exporters with headers
    assert len(exporters) == 3


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_get_exporters_from_env_with_signal_specific_headers(monkeypatch):
    """Test _get_exporters_from_env with signal-specific headers."""
    from agent_framework.observability import _get_exporters_from_env

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://localhost:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "trace-key=trace-value")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")

    exporters = _get_exporters_from_env()

    # Should have at least the traces exporter
    assert len(exporters) >= 1


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_get_exporters_from_env_without_env_vars(monkeypatch):
    """Test _get_exporters_from_env returns empty list when no env vars set."""
    from agent_framework.observability import _get_exporters_from_env

    # Clear all OTEL env vars
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    exporters = _get_exporters_from_env()

    # Should return empty list
    assert len(exporters) == 0


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_get_exporters_from_env_missing_grpc_dependency(monkeypatch):
    """Test _get_exporters_from_env raises ImportError when gRPC exporters not installed."""

    from agent_framework.observability import _get_exporters_from_env

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")

    # Mock the import to raise ImportError
    original_import = __builtins__.__import__

    def mock_import(name, *args, **kwargs):
        if "opentelemetry.exporter.otlp.proto.grpc" in name:
            raise ImportError("No module named 'opentelemetry.exporter.otlp.proto.grpc'")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(__builtins__, "__import__", mock_import)

    with pytest.raises(ImportError, match="opentelemetry-exporter-otlp-proto-grpc"):
        _get_exporters_from_env()


# region Test OTLP endpoint computation (base-URL auto-append for HTTP)


def test_get_exporters_from_env_http_base_endpoint_appends_signal_paths(monkeypatch):
    """OTEL_EXPORTER_OTLP_ENDPOINT is a base URL for HTTP; SDK auto-appends
    /v1/{traces,metrics,logs}. Because we read the env var and forward it as the
    constructor ``endpoint=`` arg (which the SDK treats as a full URL), we must
    replicate the auto-append ourselves.
    """
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    for key in (
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env()

    kwargs = create.call_args.kwargs
    assert kwargs["protocol"] == "http/protobuf"
    assert kwargs["traces_endpoint"] == "http://localhost:4318/v1/traces"
    assert kwargs["metrics_endpoint"] == "http://localhost:4318/v1/metrics"
    assert kwargs["logs_endpoint"] == "http://localhost:4318/v1/logs"


def test_get_exporters_from_env_http_base_endpoint_trailing_slash(monkeypatch):
    """A trailing slash on the base endpoint should not produce a doubled slash."""
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318/")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    for key in (
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env()

    kwargs = create.call_args.kwargs
    assert kwargs["traces_endpoint"] == "http://localhost:4318/v1/traces"
    assert kwargs["metrics_endpoint"] == "http://localhost:4318/v1/metrics"
    assert kwargs["logs_endpoint"] == "http://localhost:4318/v1/logs"


def test_get_exporters_from_env_http_signal_specific_used_verbatim(monkeypatch):
    """Signal-specific endpoint env vars are full URLs and must be used verbatim,
    even when a base endpoint is also set.
    """
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://traces.example.com/custom/path")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    for key in (
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env()

    kwargs = create.call_args.kwargs
    # Signal-specific is verbatim — no path appended
    assert kwargs["traces_endpoint"] == "http://traces.example.com/custom/path"
    # Others fall back to base, with path appended
    assert kwargs["metrics_endpoint"] == "http://localhost:4318/v1/metrics"
    assert kwargs["logs_endpoint"] == "http://localhost:4318/v1/logs"


def test_get_exporters_from_env_grpc_base_endpoint_unchanged(monkeypatch):
    """For gRPC, the base endpoint applies to all signals as-is (no path append)."""
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    for key in (
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env()

    kwargs = create.call_args.kwargs
    assert kwargs["protocol"] == "grpc"
    assert kwargs["traces_endpoint"] == "http://localhost:4317"
    assert kwargs["metrics_endpoint"] == "http://localhost:4317"
    assert kwargs["logs_endpoint"] == "http://localhost:4317"


def test_get_exporters_from_env_params_override_env(monkeypatch):
    """endpoint/protocol/headers/timeout/compression params should override the base env vars."""
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://env-endpoint:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "from-env=1")
    for key in (
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env(
            endpoint="http://param-endpoint:4317",
            protocol="http/protobuf",
            headers={"from-param": "2"},
            timeout=5.0,
            compression="gzip",
        )

    kwargs = create.call_args.kwargs
    # Param endpoint/protocol win over env, with HTTP path-append applied to the param endpoint
    assert kwargs["protocol"] == "http/protobuf"
    assert kwargs["traces_endpoint"] == "http://param-endpoint:4317/v1/traces"
    # Param headers win over (replace) base env headers
    assert kwargs["traces_headers"] == {"from-param": "2"}
    # timeout/compression forwarded as-is
    assert kwargs["timeout"] == 5.0
    assert kwargs["compression"] == "gzip"


def test_get_exporters_from_env_signal_specific_env_wins_over_param(monkeypatch):
    """Signal-specific env vars still take precedence over a programmatic base endpoint override."""
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://traces-env:4317")
    for key in (
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env(endpoint="http://param-endpoint:4317")

    kwargs = create.call_args.kwargs
    assert kwargs["traces_endpoint"] == "http://traces-env:4317"
    assert kwargs["metrics_endpoint"] == "http://param-endpoint:4317"


def test_configure_otel_providers_otlp_params(monkeypatch):
    """configure_otel_providers(otlp_endpoint=..., otlp_headers=..., ...) should be forwarded."""
    from unittest.mock import patch

    from agent_framework import observability
    from agent_framework.observability import OBSERVABILITY_SETTINGS, configure_otel_providers

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    OBSERVABILITY_SETTINGS._executed_setup = False

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        configure_otel_providers(
            otlp_endpoint="http://custom:4317",
            otlp_protocol="grpc",
            otlp_headers={"Authorization": "Bearer token"},
            otlp_timeout=7.5,
            otlp_compression="deflate",
        )

    kwargs = create.call_args.kwargs
    assert kwargs["traces_endpoint"] == "http://custom:4317"
    assert kwargs["traces_headers"] == {"Authorization": "Bearer token"}
    assert kwargs["timeout"] == 7.5
    assert kwargs["compression"] == "deflate"


def test_get_exporters_from_env_passes_empty_headers_through_not_none(monkeypatch):
    """An explicit empty otlp_headers={} override must be forwarded as {}, not collapsed to None.

    Regression test for a PR review comment: collapsing an authoritatively-resolved-but-empty
    headers dict to None before calling `_create_otlp_exporters()` let the OTLP exporter
    constructors fall back to reading OTEL_EXPORTER_OTLP_HEADERS themselves, silently
    reattaching an environment-configured credential the caller explicitly tried to suppress.
    """
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer env-secret")
    for key in (
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
    ):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env(endpoint="http://collector:4317", headers={})

    kwargs = create.call_args.kwargs
    # Explicitly empty, not None -- must not be collapsed, or the exporter would re-read
    # OTEL_EXPORTER_OTLP_HEADERS itself and resurrect "Authorization: Bearer env-secret".
    assert kwargs["traces_headers"] == {}
    assert kwargs["metrics_headers"] == {}
    assert kwargs["logs_headers"] == {}


def test_construct_otlp_exporter_shields_headers_env_for_resolved_headers(monkeypatch):
    """When headers were authoritatively resolved (even to {}), construction must not let the
    exporter class see OTEL_EXPORTER_OTLP_HEADERS -- an empty dict is just as falsy to the SDK's
    own `headers or environ.get(...)` fallback as None, so the env var must be hidden instead.
    """
    import os

    from agent_framework.observability import _construct_otlp_exporter

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer env-secret")
    seen: dict[str, str | None] = {}

    class FakeExporter:
        def __init__(self, endpoint: str, headers: dict | None, timeout: float | None, compression: object) -> None:
            seen["header_env_during_construction"] = os.environ.get("OTEL_EXPORTER_OTLP_HEADERS")
            self.endpoint = endpoint
            self.headers = headers

    exporter = _construct_otlp_exporter(
        FakeExporter, "http://collector:4317", {}, None, None, "OTEL_EXPORTER_OTLP_HEADERS"
    )

    assert exporter.headers == {}
    # The env var was hidden from the exporter class during __init__...
    assert seen["header_env_during_construction"] is None
    # ...and restored immediately afterward.
    assert os.environ.get("OTEL_EXPORTER_OTLP_HEADERS") == "Authorization=Bearer env-secret"


def test_construct_otlp_exporter_does_not_shield_when_no_headers_resolved(monkeypatch):
    """When the caller has no opinion on headers (headers=None), the exporter must be left free
    to read OTEL_EXPORTER_OTLP_HEADERS itself, preserving prior behavior for callers (like the
    vs_code_extension_port path) that never pass headers to `_create_otlp_exporters()` at all.
    """
    import os

    from agent_framework.observability import _construct_otlp_exporter

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer env-secret")
    seen: dict[str, str | None] = {}

    class FakeExporter:
        def __init__(self, endpoint: str, headers: dict | None, timeout: float | None, compression: object) -> None:
            seen["header_env_during_construction"] = os.environ.get("OTEL_EXPORTER_OTLP_HEADERS")

    _construct_otlp_exporter(FakeExporter, "http://collector:4317", None, None, None, "OTEL_EXPORTER_OTLP_HEADERS")

    assert seen["header_env_during_construction"] == "Authorization=Bearer env-secret"


def test_get_exporters_from_env_withholds_programmatic_headers_on_origin_mismatch(monkeypatch):
    """Programmatic otlp_headers must not follow a signal to a different-origin endpoint.

    Regression test for a PR review comment: if OTEL_EXPORTER_OTLP_TRACES_ENDPOINT happens to
    point at a different host than the programmatic otlp_endpoint, the programmatic headers
    (e.g. an Authorization credential) must not be sent to that other host.
    """
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://other-host:4317")
    for key in ("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env(
            endpoint="http://my-collector:4317",
            headers={"Authorization": "Bearer secret"},
        )

    kwargs = create.call_args.kwargs
    # traces uses a different origin (other-host) -- the programmatic credential is withheld.
    assert kwargs["traces_headers"] == {}
    # metrics/logs still use the programmatic base endpoint's origin -- credential is attached.
    assert kwargs["metrics_headers"] == {"Authorization": "Bearer secret"}
    assert kwargs["logs_headers"] == {"Authorization": "Bearer secret"}


def test_get_exporters_from_env_env_only_headers_unaffected_by_origin_guard(monkeypatch):
    """The origin-mismatch guard only applies to the new programmatic otlp_endpoint/otlp_headers
    parameters; pure env-var-driven configuration keeps its existing, spec-conformant behavior of
    applying OTEL_EXPORTER_OTLP_HEADERS to every signal regardless of which endpoint it uses.
    """
    from unittest.mock import patch

    from agent_framework import observability

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://my-collector:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer env-secret")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://other-host:4317")
    for key in ("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"):
        monkeypatch.delenv(key, raising=False)

    with patch.object(observability, "_create_otlp_exporters", return_value=[]) as create:
        observability._get_exporters_from_env()

    kwargs = create.call_args.kwargs
    assert kwargs["traces_headers"] == {"Authorization": "Bearer env-secret"}


# region Test create_resource


def test_create_resource_includes_agent_framework_attribute(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resources include the Agent Framework marker as a string, not a boolean."""
    from agent_framework.observability import create_resource

    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)

    resource = create_resource()

    assert resource.attributes["microsoft.agent-framework"] == "True"
    assert "microsoft.foundry" not in resource.attributes


def test_create_resource_agent_framework_attribute_preserves_override_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default marker follows existing environment and explicit attribute precedence."""
    from agent_framework.observability import create_resource

    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "microsoft.agent-framework=environment")

    assert create_resource().attributes["microsoft.agent-framework"] == "environment"
    assert (
        create_resource(attributes={"microsoft.agent-framework": "explicit"}).attributes["microsoft.agent-framework"]
        == "explicit"
    )
    assert (
        create_resource(
            attributes={"microsoft.agent-framework": "explicit"}, **{"microsoft.agent-framework": "keyword"}
        ).attributes["microsoft.agent-framework"]
        == "keyword"
    )


def test_create_resource_from_env(monkeypatch):
    """Test create_resource reads OTEL environment variables."""
    from agent_framework.observability import create_resource

    monkeypatch.setenv("OTEL_SERVICE_NAME", "test-service")
    monkeypatch.setenv("OTEL_SERVICE_VERSION", "1.0.0")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment=production,host.name=server1")

    resource = create_resource()

    assert resource.attributes["service.name"] == "test-service"
    assert resource.attributes["service.version"] == "1.0.0"
    assert resource.attributes["deployment.environment"] == "production"
    assert resource.attributes["host.name"] == "server1"


def test_create_resource_with_parameters_override_env(monkeypatch):
    """Test create_resource parameters override environment variables."""
    from agent_framework.observability import create_resource

    monkeypatch.setenv("OTEL_SERVICE_NAME", "env-service")
    monkeypatch.setenv("OTEL_SERVICE_VERSION", "0.1.0")

    resource = create_resource(service_name="param-service", service_version="2.0.0")

    # Parameters should override env vars
    assert resource.attributes["service.name"] == "param-service"
    assert resource.attributes["service.version"] == "2.0.0"


def test_create_resource_with_custom_attributes(monkeypatch):
    """Test create_resource accepts custom attributes."""
    from agent_framework.observability import create_resource

    resource = create_resource(custom_attr="custom_value", another_attr=123)

    assert resource.attributes["custom_attr"] == "custom_value"
    assert resource.attributes["another_attr"] == 123


def test_create_resource_explicit_values_win_over_resource_attributes_env(monkeypatch):
    """OTEL_RESOURCE_ATTRIBUTES must not silently override explicit service_name/service_version/attributes.

    Regression test for a PR review comment: applying OTEL_RESOURCE_ATTRIBUTES *after* the
    explicit values let the env var overwrite a caller-supplied service.name (or any other
    caller-supplied attribute) if it happened to redefine that key, contradicting the documented
    "explicit parameters take precedence" behavior.
    """
    from agent_framework.observability import create_resource

    monkeypatch.setenv(
        "OTEL_RESOURCE_ATTRIBUTES",
        "service.name=env-service,service.version=0.0.1,deployment.environment=staging",
    )

    resource = create_resource(
        service_name="checkout",
        service_version="2.0.0",
        attributes={"deployment.environment": "production"},
    )

    assert resource.attributes["service.name"] == "checkout"
    assert resource.attributes["service.version"] == "2.0.0"
    assert resource.attributes["deployment.environment"] == "production"


def test_create_resource_env_attributes_still_apply_when_not_overridden(monkeypatch):
    """OTEL_RESOURCE_ATTRIBUTES entries with no explicit override should still come through."""
    from agent_framework.observability import create_resource

    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "host.name=server1")

    resource = create_resource(service_name="checkout")

    assert resource.attributes["service.name"] == "checkout"
    assert resource.attributes["host.name"] == "server1"


def test_create_resource_attributes_param_avoids_keyword_collision(monkeypatch):
    """The `attributes=` dict param must accept keys that collide with create_resource's own
    parameter names (e.g. "service_name"), which is not possible via **kwargs.

    Regression test for a PR review comment: `_configure_providers()` used to call
    `create_resource(service_name=..., **resource_attributes)`, which raised `TypeError:
    got multiple values for argument 'service_name'` if a caller's `resource_attributes` dict
    happened to contain a key like "service_name" or "env_file_path".
    """
    from agent_framework.observability import create_resource

    # Would raise TypeError if passed as **kwargs alongside the explicit service_name= below.
    colliding_attributes = {"service_name": "from-dict", "env_file_path": "from-dict"}

    resource = create_resource(service_name="checkout", attributes=colliding_attributes)

    # The explicit service_name= parameter wins over the same-named dict entry.
    assert resource.attributes["service.name"] == "checkout"
    # The non-colliding key still makes it into the resource, under its literal name.
    assert resource.attributes["env_file_path"] == "from-dict"


def test_create_resource_attributes_param_backward_compatible_non_mapping():
    """create_resource(attributes=<non-mapping>) must keep its pre-existing meaning.

    Regression test for a PR review comment: before `attributes` was a dedicated parameter, it
    was only reachable through **kwargs, so `create_resource(attributes="some_value")` set a
    literal resource attribute named "attributes" with that string value. Now that `attributes`
    is a named parameter documented to accept a mapping, a non-mapping value must not be handed
    to `dict.update()` (which would raise `ValueError: dictionary update sequence element #0 has
    length 1; 2 is required` for a string) -- the old call shape must keep working unchanged.
    """
    from agent_framework.observability import create_resource

    resource = create_resource(attributes="some_value")

    assert resource.attributes["attributes"] == "some_value"


def test_create_resource_attributes_param_mapping_form():
    """create_resource(attributes={...}) merges the mapping's entries as resource attributes."""
    from agent_framework.observability import create_resource

    resource = create_resource(attributes={"deployment_environment": "production", "team": "platform"})

    assert resource.attributes["deployment_environment"] == "production"
    assert resource.attributes["team"] == "platform"
    assert "attributes" not in resource.attributes


# region Test _create_otlp_exporters


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_create_otlp_exporters_grpc_with_single_endpoint():
    """Test _create_otlp_exporters creates gRPC exporters with single endpoint."""
    from agent_framework.observability import _create_otlp_exporters

    exporters = _create_otlp_exporters(endpoint="http://localhost:4317", protocol="grpc")

    # Should return 3 exporters (trace, metrics, logs)
    assert len(exporters) == 3


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_create_otlp_exporters_http_with_single_endpoint():
    """Test _create_otlp_exporters creates HTTP exporters with single endpoint."""
    from agent_framework.observability import _create_otlp_exporters

    exporters = _create_otlp_exporters(endpoint="http://localhost:4318", protocol="http")

    # Should return 3 exporters (trace, metrics, logs)
    assert len(exporters) == 3


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_create_otlp_exporters_with_individual_endpoints():
    """Test _create_otlp_exporters with individual signal endpoints."""
    from agent_framework.observability import _create_otlp_exporters

    exporters = _create_otlp_exporters(
        protocol="grpc",
        traces_endpoint="http://localhost:4317",
        metrics_endpoint="http://localhost:4318",
        logs_endpoint="http://localhost:4319",
    )

    # Should return 3 exporters
    assert len(exporters) == 3


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_create_otlp_exporters_with_headers():
    """Test _create_otlp_exporters with headers."""
    from agent_framework.observability import _create_otlp_exporters

    exporters = _create_otlp_exporters(
        endpoint="http://localhost:4317", protocol="grpc", headers={"Authorization": "Bearer token"}
    )

    # Should return 3 exporters with headers
    assert len(exporters) == 3


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_create_otlp_exporters_grpc_missing_dependency():
    """Test _create_otlp_exporters raises ImportError when gRPC exporters not installed."""
    import sys
    from unittest.mock import patch

    from agent_framework.observability import _create_otlp_exporters

    # Mock the import to raise ImportError
    with (
        patch.dict(sys.modules, {"opentelemetry.exporter.otlp.proto.grpc.trace_exporter": None}),
        pytest.raises(ImportError, match="opentelemetry-exporter-otlp-proto-grpc"),
    ):
        _create_otlp_exporters(endpoint="http://localhost:4317", protocol="grpc")


# region Test configure_otel_providers with views


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_configure_otel_providers_with_views(monkeypatch):
    """Test configure_otel_providers accepts views parameter."""
    from opentelemetry.sdk.metrics import View  # type: ignore[attr-defined]  # ty: ignore[missing-module-member]
    from opentelemetry.sdk.metrics.view import DropAggregation

    from agent_framework.observability import configure_otel_providers

    # Clear all OTEL env vars
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    # Create a view that drops all metrics
    views = [View(instrument_name="*", aggregation=DropAggregation())]  # pyrefly: ignore[not-callable]

    # Should not raise an error
    configure_otel_providers(views=views)


@pytest.mark.skipif(
    True,
    reason="Skipping OTLP exporter tests - optional dependency not installed by default",
)
def test_configure_otel_providers_without_views(monkeypatch):
    """Test configure_otel_providers works without views parameter."""
    from agent_framework.observability import configure_otel_providers

    # Clear all OTEL env vars
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    # Should not raise an error with default empty views
    configure_otel_providers()


# region Test console exporters opt-in


def test_console_exporters_opt_in_false(monkeypatch):
    """Test console exporters are not added when ENABLE_CONSOLE_EXPORTERS is false."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("ENABLE_CONSOLE_EXPORTERS", "false")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    settings = ObservabilitySettings()
    assert settings.enable_console_exporters is False


def test_console_exporters_opt_in_true(monkeypatch):
    """Test console exporters are added when ENABLE_CONSOLE_EXPORTERS is true."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("ENABLE_CONSOLE_EXPORTERS", "true")

    settings = ObservabilitySettings()
    assert settings.enable_console_exporters is True


def test_console_exporters_default_false(monkeypatch):
    """Test console exporters default to False when not set."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)

    settings = ObservabilitySettings()
    assert settings.enable_console_exporters is False


# region Test _parse_headers helper


def test_parse_headers_valid():
    """Test _parse_headers with valid header string."""
    from agent_framework.observability import _parse_headers

    headers = _parse_headers("key1=value1,key2=value2")
    assert headers == {"key1": "value1", "key2": "value2"}


def test_parse_headers_with_spaces():
    """Test _parse_headers handles spaces around keys and values."""
    from agent_framework.observability import _parse_headers

    headers = _parse_headers("key1 = value1 , key2 = value2 ")
    assert headers == {"key1": "value1", "key2": "value2"}


def test_parse_headers_empty_string():
    """Test _parse_headers with empty string."""
    from agent_framework.observability import _parse_headers

    headers = _parse_headers("")
    assert headers == {}


def test_parse_headers_invalid_format():
    """Test _parse_headers ignores invalid pairs."""
    from agent_framework.observability import _parse_headers

    headers = _parse_headers("key1=value1,invalid,key2=value2")
    # Should only include valid pairs
    assert headers == {"key1": "value1", "key2": "value2"}


# region Test OtelAttr enum


def test_otel_attr_repr_and_str():
    """Test OtelAttr __repr__ and __str__ return the string value."""
    assert repr(OtelAttr.OPERATION) == "gen_ai.operation.name"
    assert str(OtelAttr.OPERATION) == "gen_ai.operation.name"
    assert str(OtelAttr.TOOL_EXECUTION_OPERATION) == "execute_tool"


# region Test create_metric_views


def test_create_metric_views():
    """Test create_metric_views returns expected views."""
    from agent_framework.observability import create_metric_views

    views = create_metric_views()

    assert len(views) == 3
    # Check that views are View objects
    from opentelemetry.sdk.metrics.view import View

    for view in views:
        assert isinstance(view, View)


# region Test ObservabilitySettings.is_setup


def test_observability_settings_is_setup_initial(monkeypatch):
    """Test is_setup returns False initially."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    settings = ObservabilitySettings()
    assert settings.is_setup is False


def test_enable_sensitive_telemetry_function(monkeypatch):
    """Test enable_sensitive_telemetry function enables instrumentation."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "false")

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is False

    observability.enable_sensitive_telemetry()
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is True


def test_enable_instrumentation_function(monkeypatch):
    """Test enable_instrumentation function enables instrumentation when disabled via env."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "false")

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is False

    observability.enable_instrumentation()
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    # Sensitive data should remain False when not explicitly enabled
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False


def test_enable_instrumentation_with_sensitive_data(monkeypatch):
    """Test enable_instrumentation function with explicit sensitive_data parameter."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "false")

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.enable_instrumentation(enable_sensitive_data=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is True


def test_enable_instrumentation_explicit_param_overrides_env(monkeypatch):
    """Test that explicit enable_sensitive_data parameter to enable_instrumentation overrides env var."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "true")

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    # Explicit False should override the env var True
    observability.enable_instrumentation(enable_sensitive_data=False)
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False


@pytest.mark.parametrize("message_events", [False, True])
def test_enable_instrumentation_message_events_overrides_env(monkeypatch, message_events: bool) -> None:
    import agent_framework.observability as observability

    monkeypatch.setenv("ENABLE_MESSAGE_EVENTS", str(not message_events))
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "false")
    settings = observability.ObservabilitySettings(enable_instrumentation=False)
    monkeypatch.setattr(observability, "OBSERVABILITY_SETTINGS", settings)
    assert settings.enable_message_events is not message_events

    observability.enable_instrumentation(enable_message_events=message_events)

    assert settings.enable_instrumentation is True
    assert settings.enable_message_events is message_events
    assert settings.enable_sensitive_data is False


@pytest.mark.parametrize("message_events", [False, True])
@pytest.mark.parametrize("source", ["environment", "providers", "instrumentation"])
def test_enable_instrumentation_preserves_message_events(monkeypatch, message_events: bool, source: str) -> None:
    import agent_framework.observability as observability

    monkeypatch.setenv("ENABLE_MESSAGE_EVENTS", str(message_events if source == "environment" else not message_events))
    settings = observability.ObservabilitySettings()
    monkeypatch.setattr(observability, "OBSERVABILITY_SETTINGS", settings)
    if source == "providers":
        with patch.object(settings, "_configure"):
            observability.configure_otel_providers(enable_message_events=message_events)
    elif source == "instrumentation":
        observability.enable_instrumentation(enable_message_events=message_events)

    for env_value in [str(not message_events), None]:
        if env_value is None:
            monkeypatch.delenv("ENABLE_MESSAGE_EVENTS")
        else:
            monkeypatch.setenv("ENABLE_MESSAGE_EVENTS", env_value)
        observability.enable_instrumentation()
        assert settings.enable_message_events is message_events
        observability.enable_instrumentation(enable_message_events=None)
        assert settings.enable_message_events is message_events


@pytest.mark.parametrize("current_value", [False, True])
@pytest.mark.parametrize("message_events", [False, True, None])
@pytest.mark.parametrize("force", [False, True])
def test_enable_instrumentation_message_events_respects_sticky_disable(
    monkeypatch, current_value: bool, message_events: bool | None, force: bool
) -> None:
    import agent_framework.observability as observability

    settings = observability.ObservabilitySettings(enable_message_events=current_value)
    monkeypatch.setattr(observability, "OBSERVABILITY_SETTINGS", settings)
    observability.disable_instrumentation()

    observability.enable_instrumentation(enable_message_events=message_events, enable_sensitive_data=True, force=force)

    assert settings.enable_instrumentation is force
    assert settings.enable_sensitive_data is force
    assert settings.is_user_disabled is not force
    expected = message_events if force and message_events is not None else current_value
    assert settings.enable_message_events is expected


@pytest.mark.parametrize("is_setup", [False, True])
def test_enable_instrumentation_message_events_preserves_providers(
    monkeypatch, span_exporter, log_record_exporter, is_setup: bool
) -> None:
    from opentelemetry import metrics, trace

    import agent_framework.observability as observability

    settings = observability.OBSERVABILITY_SETTINGS
    monkeypatch.setattr(settings, "enable_console_exporters", True)
    monkeypatch.setattr(settings, "_executed_setup", is_setup)
    providers = (trace.get_tracer_provider(), otel_logs.get_logger_provider(), metrics.get_meter_provider())
    with patch.object(settings, "_configure") as configure:
        for message_events in [False, True, None]:
            observability.enable_instrumentation(enable_message_events=message_events)
            assert settings.is_setup is is_setup
            assert settings.enable_console_exporters is True
            assert trace.get_tracer_provider() is providers[0]
            assert otel_logs.get_logger_provider() is providers[1]
            assert metrics.get_meter_provider() is providers[2]
        configure.assert_not_called()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("message_events", [False, True])
@pytest.mark.parametrize("enable_sensitive_data", [False, True], indirect=True)
@pytest.mark.parametrize("semconv", ["", "gen_ai_latest_experimental"])
async def test_enable_instrumentation_controls_message_event_emission(
    mock_chat_client,
    span_exporter: InMemorySpanExporter,
    log_record_exporter,
    enable_sensitive_data: bool,
    stream: bool,
    message_events: bool,
    semconv: str,
) -> None:
    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = semconv
    observability.enable_instrumentation(enable_message_events=message_events)
    client = mock_chat_client()
    messages = [Message("user", ["Test message"])]
    if stream:
        response_stream = client.get_response(messages=messages, options={"model": "Test"}, stream=True)
        async for _ in response_stream:
            pass
        await response_stream.get_final_response()
    else:
        await client.get_response(messages=messages, options={"model": "Test"})

    records = [record.log_record for record in log_record_exporter.get_finished_logs()]
    expected_events = []
    if message_events and enable_sensitive_data:
        expected_events = [OtelAttr.USER_MESSAGE.value]
        if stream:
            expected_events.append(OtelAttr.CHOICE.value)
    assert [record.event_name for record in records] == expected_events
    if records:
        assert records[0].body == {"content": "Test message"}

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    attributes = spans[0].attributes
    assert attributes is not None
    assert (OtelAttr.INPUT_MESSAGES in attributes) is (enable_sensitive_data and bool(semconv))
    assert (OtelAttr.OUTPUT_MESSAGES in attributes) is (enable_sensitive_data and bool(semconv))


def test_enable_instrumentation_does_not_touch_console_exporters(monkeypatch):
    """Test enable_instrumentation does not modify enable_console_exporters (it is an exporter concern)."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is False

    # Simulate load_dotenv() setting env var after import
    monkeypatch.setenv("ENABLE_CONSOLE_EXPORTERS", "true")

    observability.enable_instrumentation()
    # enable_console_exporters is not managed by enable_instrumentation;
    # it is only read by configure_otel_providers.
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is False


def test_enable_instrumentation_does_not_clobber_console_exporters(monkeypatch):
    """Test enable_instrumentation does not reset enable_console_exporters set by prior configure call."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)
    monkeypatch.delenv("VS_CODE_EXTENSION_PORT", raising=False)
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    # Set console exporters via configure_otel_providers
    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers(enable_console_exporters=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True

    # Calling enable_instrumentation should not clobber the value
    observability.enable_instrumentation()
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True


def test_enable_instrumentation_with_sensitive_data_does_not_touch_console_exporters(monkeypatch):
    """Test enable_console_exporters is untouched even when enable_sensitive_data is explicitly passed."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)
    monkeypatch.delenv("VS_CODE_EXTENSION_PORT", raising=False)
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    # Set console exporters via configure_otel_providers
    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers(enable_console_exporters=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True

    # Calling enable_instrumentation with explicit sensitive_data should not clobber console exporters
    observability.enable_instrumentation(enable_sensitive_data=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True


def test_enable_instrumentation_preserves_console_exporters_after_env_removed(monkeypatch):
    """Test enable_instrumentation preserves enable_console_exporters when env var is removed after reload."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_CONSOLE_EXPORTERS", "true")

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True

    # Remove the env var after reload
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)

    # enable_instrumentation should not reset the value
    observability.enable_instrumentation()
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True


def test_configure_otel_providers_reads_env_sensitive_data(monkeypatch):
    """Test configure_otel_providers re-reads ENABLE_SENSITIVE_DATA from os.environ when not explicitly passed."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "false")
    monkeypatch.delenv("VS_CODE_EXTENSION_PORT", raising=False)
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False

    # Simulate load_dotenv() setting env var after import
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "true")

    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers()
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is True


def test_configure_otel_providers_reads_env_vs_code_port(monkeypatch):
    """Test configure_otel_providers re-reads VS_CODE_EXTENSION_PORT from os.environ when not explicitly passed."""
    import importlib
    from unittest.mock import patch as mock_patch

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.delenv("VS_CODE_EXTENSION_PORT", raising=False)
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.vs_code_extension_port is None

    # Simulate load_dotenv() setting env var after import
    monkeypatch.setenv("VS_CODE_EXTENSION_PORT", "4317")

    # Mock _configure to avoid needing optional OTLP gRPC exporter dependency
    with mock_patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers()
    assert observability.OBSERVABILITY_SETTINGS.vs_code_extension_port == 4317


def test_configure_otel_providers_explicit_param_overrides_env(monkeypatch):
    """Test that explicit parameters to configure_otel_providers override env vars."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "true")
    monkeypatch.delenv("VS_CODE_EXTENSION_PORT", raising=False)
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    # Explicit False should override the env var True
    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers(enable_sensitive_data=False)
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False


def test_enable_sensitive_telemetry_does_not_touch_console_exporters(monkeypatch):
    """Test enable_sensitive_telemetry does not modify enable_console_exporters (it is an exporter concern)."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is False

    # Simulate load_dotenv() setting env var after import
    monkeypatch.setenv("ENABLE_CONSOLE_EXPORTERS", "true")

    observability.enable_sensitive_telemetry()
    # enable_console_exporters is not managed by enable_sensitive_telemetry;
    # it is only read by configure_otel_providers.
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is False


def test_enable_sensitive_telemetry_does_not_clobber_console_exporters(monkeypatch):
    """Test enable_sensitive_telemetry does not reset enable_console_exporters set by prior configure call."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)
    monkeypatch.delenv("VS_CODE_EXTENSION_PORT", raising=False)
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    # Set console exporters via configure_otel_providers
    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers(enable_console_exporters=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True

    # Calling enable_sensitive_telemetry should not clobber the value
    observability.enable_sensitive_telemetry()
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True


def test_enable_sensitive_telemetry_preserves_console_exporters_after_env_removed(monkeypatch):
    """Test enable_sensitive_telemetry preserves enable_console_exporters when env var is removed after reload."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_CONSOLE_EXPORTERS", "true")

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True

    # Remove the env var after reload
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)

    # enable_sensitive_telemetry should not reset the value
    observability.enable_sensitive_telemetry()
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True


def test_configure_otel_providers_reads_env_console_exporters(monkeypatch):
    """Test configure_otel_providers re-reads ENABLE_CONSOLE_EXPORTERS from os.environ when not explicitly passed."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.delenv("VS_CODE_EXTENSION_PORT", raising=False)
    monkeypatch.delenv("ENABLE_CONSOLE_EXPORTERS", raising=False)
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is False

    # Simulate load_dotenv() setting env var after import
    monkeypatch.setenv("ENABLE_CONSOLE_EXPORTERS", "true")

    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers()
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is True


def test_configure_otel_providers_explicit_console_exporters_overrides_env(monkeypatch):
    """Test that explicit enable_console_exporters parameter overrides the environment variable."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.setenv("ENABLE_CONSOLE_EXPORTERS", "true")
    monkeypatch.delenv("VS_CODE_EXTENSION_PORT", raising=False)
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    # Explicit False should override the env var True
    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers(enable_console_exporters=False)
    assert observability.OBSERVABILITY_SETTINGS.enable_console_exporters is False


# region Test default-on instrumentation


def test_observability_settings_defaults_instrumentation_true(monkeypatch):
    """ENABLE_INSTRUMENTATION unset → ObservabilitySettings defaults to True."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    settings = ObservabilitySettings()
    assert settings.enable_instrumentation is True


def test_enable_instrumentation_reads_env_sensitive_data(monkeypatch):
    """No-arg enable_instrumentation() re-reads ENABLE_SENSITIVE_DATA from env at call time.

    Covers the fallback branch where the env var is set AFTER import (e.g. via load_dotenv()).
    """
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    # Simulate load_dotenv() setting the env var after import
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "true")
    observability.enable_instrumentation()

    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is True


# region Test GenAI semconv stability opt-in


def test_semconv_defaults_to_latest_experimental_when_unset(monkeypatch):
    """OTEL_SEMCONV_STABILITY_OPT_IN unset → MAF defaults to the latest conventions."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.delenv("OTEL_SEMCONV_STABILITY_OPT_IN", raising=False)
    settings = ObservabilitySettings()

    assert settings.otel_semconv_stability_opt_in is None
    assert settings.use_latest_experimental_gen_ai_semconv is True


def test_semconv_explicit_empty_opts_into_baseline(monkeypatch):
    """Explicitly setting OTEL_SEMCONV_STABILITY_OPT_IN='' opts into the baseline v1.36.0 conventions."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", "")
    settings = ObservabilitySettings()

    assert settings.use_latest_experimental_gen_ai_semconv is False


def test_semconv_explicit_token_opts_into_latest_experimental(monkeypatch):
    """Explicitly including 'gen_ai_latest_experimental' opts into the latest conventions."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", "gen_ai_latest_experimental")
    settings = ObservabilitySettings()

    assert settings.use_latest_experimental_gen_ai_semconv is True


def test_semconv_multi_value_list_checks_for_gen_ai_token(monkeypatch):
    """OTEL_SEMCONV_STABILITY_OPT_IN supports the standard comma-separated multi-value list format."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", "database, gen_ai_latest_experimental")
    settings = ObservabilitySettings()
    assert settings.use_latest_experimental_gen_ai_semconv is True

    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", "database,messaging")
    settings = ObservabilitySettings()
    assert settings.use_latest_experimental_gen_ai_semconv is False


def test_baseline_semconv_skips_current_agent_system_instruction_checks(span_exporter: InMemorySpanExporter):
    """Baseline v1.36.0 returns before inspecting spans for the unsupported system instructions attribute."""
    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""
    agent_span = Mock()

    observability._capture_current_agent_system_instructions_latest_experimental(  # pyright: ignore[reportPrivateUsage]
        agent_span,
        Mock(),
        "You are a helpful assistant.",
    )

    agent_span.is_recording.assert_not_called()


def test_enable_message_events_defaults_true(monkeypatch):
    """ENABLE_MESSAGE_EVENTS unset → defaults to True (backward-compatible with pre-versioning behavior)."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.delenv("ENABLE_MESSAGE_EVENTS", raising=False)
    settings = ObservabilitySettings()

    assert settings.enable_message_events is True


def test_enable_message_events_can_be_disabled(monkeypatch):
    """ENABLE_MESSAGE_EVENTS=false disables the baseline v1.36.0 message events."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("ENABLE_MESSAGE_EVENTS", "false")
    settings = ObservabilitySettings()

    assert settings.enable_message_events is False


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
def test_get_span_attributes_uses_provider_name_under_latest_semconv(span_exporter: InMemorySpanExporter):
    """Under the default (latest) semconv, the provider attribute is gen_ai.provider.name."""
    from agent_framework.observability import _get_span_attributes  # pyright: ignore[reportPrivateUsage]

    attributes = _get_span_attributes(provider_name="test_provider")

    assert attributes[OtelAttr.PROVIDER_NAME] == "test_provider"
    assert OtelAttr.SYSTEM not in attributes


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
def test_get_span_attributes_uses_system_under_baseline_semconv(span_exporter: InMemorySpanExporter):
    """Under the baseline v1.36.0 semconv, the provider attribute reverts to gen_ai.system."""
    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""
    attributes = observability._get_span_attributes(provider_name="test_provider")  # pyright: ignore[reportPrivateUsage]

    assert attributes[OtelAttr.SYSTEM] == "test_provider"
    assert OtelAttr.PROVIDER_NAME not in attributes


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
def test_get_span_attributes_omits_post_v1_36_attributes_under_baseline_semconv(
    span_exporter: InMemorySpanExporter,
):
    """Baseline v1.36.0 omits attributes introduced by later GenAI conventions."""
    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""
    attributes = observability._get_span_attributes(  # pyright: ignore[reportPrivateUsage]
        provider_name="test_provider",
        tools=[{"type": "web_search", "name": "web_search"}],
    )

    assert attributes == {
        OtelAttr.CHOICE_COUNT: 1,
        OtelAttr.SYSTEM: "test_provider",
    }


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_observability_provider_name_under_baseline_semconv(
    mock_chat_client, span_exporter: InMemorySpanExporter
):
    """Chat spans report gen_ai.system (not gen_ai.provider.name) under the baseline v1.36.0 semconv."""
    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""
    client = mock_chat_client()

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    await client.get_response(messages=messages, options={"model": "Test"})

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    attributes = spans[0].attributes
    assert attributes is not None
    assert OtelAttr.SYSTEM in attributes
    assert OtelAttr.PROVIDER_NAME not in attributes


# region Test disable_instrumentation sticky behavior


def test_disable_instrumentation_flips_settings_off(monkeypatch):
    """disable_instrumentation() immediately turns instrumentation and sensitive data off."""
    import importlib

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", "true")

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.enable_sensitive_telemetry()
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is True
    assert observability.OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED is True

    observability.disable_instrumentation()
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is False
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False
    assert observability.OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED is False
    assert observability.OBSERVABILITY_SETTINGS.ENABLED is False


def test_disable_instrumentation_is_sticky_against_enable_instrumentation(monkeypatch):
    """Sticky disable: enable_instrumentation() without force is a no-op after disable."""
    import importlib

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.disable_instrumentation()
    observability.enable_instrumentation(enable_sensitive_data=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is False
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False


def test_disable_instrumentation_is_sticky_against_enable_sensitive_telemetry(monkeypatch):
    """Sticky disable: enable_sensitive_telemetry() without force is a no-op after disable."""
    import importlib

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.disable_instrumentation()
    observability.enable_sensitive_telemetry()
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is False
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False


def test_disable_instrumentation_is_sticky_against_configure_otel_providers(monkeypatch):
    """Sticky disable: configure_otel_providers() does not flip instrumentation back on."""
    import importlib

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.disable_instrumentation()
    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers(enable_sensitive_data=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is False
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False


def test_disable_instrumentation_intercepts_direct_attribute_writes(monkeypatch):
    """Sticky disable: direct OBSERVABILITY_SETTINGS.enable_instrumentation = True is intercepted."""
    import importlib

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.disable_instrumentation()
    observability.OBSERVABILITY_SETTINGS.enable_instrumentation = True
    observability.OBSERVABILITY_SETTINGS.enable_sensitive_data = True
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is False
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is False


def test_enable_instrumentation_force_clears_disable(monkeypatch):
    """enable_instrumentation(force=True) clears the sticky disable."""
    import importlib

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.disable_instrumentation()
    observability.enable_instrumentation(force=True, enable_sensitive_data=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is True


def test_enable_sensitive_telemetry_force_clears_disable(monkeypatch):
    """enable_sensitive_telemetry(force=True) clears the sticky disable."""
    import importlib

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.disable_instrumentation()
    observability.enable_sensitive_telemetry(force=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is True


def test_disable_instrumentation_persists_after_force_until_redisabled(monkeypatch):
    """After force-enable then disable again, the sticky disable is re-armed."""
    import importlib

    monkeypatch.delenv("ENABLE_INSTRUMENTATION", raising=False)
    monkeypatch.delenv("ENABLE_SENSITIVE_DATA", raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    observability.disable_instrumentation()
    observability.enable_instrumentation(force=True)
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True

    observability.disable_instrumentation()
    observability.enable_instrumentation()
    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is False


def test_disable_instrumentation_in_all(monkeypatch):
    """disable_instrumentation must be re-exported from the module's __all__."""
    import agent_framework.observability as observability

    assert "disable_instrumentation" in observability.__all__
    assert callable(observability.disable_instrumentation)


# region Test _to_otel_part content types


def test_to_otel_part_text():
    """Test _to_otel_part with text content."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    content = Content(type="text", text="Hello world")
    result = _to_otel_part_latest_experimental(content)

    assert result == {"type": "text", "content": "Hello world"}


def test_to_otel_part_text_reasoning():
    """Test _to_otel_part with text_reasoning content."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    content = Content(type="text_reasoning", text="Thinking about this...")
    result = _to_otel_part_latest_experimental(content)

    assert result == {"type": "reasoning", "content": "Thinking about this..."}


def test_to_otel_part_uri():
    """Test _to_otel_part with uri content."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    content = Content(type="uri", uri="https://example.com/image.png", media_type="image/png")
    result = _to_otel_part_latest_experimental(content)

    assert result == {
        "type": "uri",
        "uri": "https://example.com/image.png",
        "mime_type": "image/png",
        "modality": "image",
    }


def test_to_otel_part_uri_no_media_type():
    """Test _to_otel_part with uri content without media_type."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    content = Content(type="uri", uri="https://example.com/file")
    result = _to_otel_part_latest_experimental(content)

    assert result == {
        "type": "uri",
        "uri": "https://example.com/file",
        "mime_type": None,
        "modality": None,
    }


def test_to_otel_part_data():
    """Test _to_otel_part with data content."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    data = b"binary data"
    content = Content.from_data(data=data, media_type="application/octet-stream")
    result = _to_otel_part_latest_experimental(content)

    assert result["type"] == "blob"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert result["mime_type"] == "application/octet-stream"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert result["modality"] == "application"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


def test_to_otel_part_function_call():
    """Test _to_otel_part with function_call content."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    content = Content(type="function_call", call_id="call_123", name="test_function", arguments='{"arg1": "value1"}')
    result = _to_otel_part_latest_experimental(content)

    assert result == {
        "type": "tool_call",
        "id": "call_123",
        "name": "test_function",
        "arguments": '{"arg1": "value1"}',
    }


def test_to_otel_part_function_call_reuses_prepared_arguments():
    """Test _to_otel_part does not re-serialize function-call arguments in the observability hot path."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    arguments = {"payload": object()}
    content = Content(type="function_call", call_id="call_789", name="handoff", arguments=arguments)
    result = _to_otel_part_latest_experimental(content)

    assert result is not None
    assert result["arguments"] is arguments


def test_make_json_safe_non_callable_method_attribute():
    """Test make_json_safe handles objects where model_dump/to_dict/dict are non-callable attributes."""
    from agent_framework._serialization import make_json_safe

    class ObjWithNonCallableModelDump:
        model_dump = 42  # not callable

    obj = ObjWithNonCallableModelDump()
    result = make_json_safe(obj)
    assert result == {}


def test_make_json_safe_callable_method_type_error_falls_through():
    """Test make_json_safe falls through when serializer-like methods require arguments."""
    from agent_framework._serialization import make_json_safe

    class ObjWithRequiredArgModelDump:
        def __init__(self) -> None:
            self.value = "fallback"

        def model_dump(self, required: str) -> dict[str, str]:
            return {"required": required}

    obj = ObjWithRequiredArgModelDump()
    result = make_json_safe(obj)
    assert result == {"value": "fallback"}


def test_make_json_safe_plain_enum_uses_its_value():
    """Test make_json_safe serializes plain Enum members as their values instead of walking the enum class."""
    import json
    from enum import Enum

    from agent_framework._serialization import make_json_safe

    class Color(Enum):
        RED = 1
        LABEL = "label"

    result = make_json_safe({"color": Color.RED, "label": Color.LABEL, "nested": [Color.RED]})

    assert result == {"color": 1, "label": "label", "nested": [1]}
    assert json.loads(json.dumps(result)) == result


def test_make_json_safe_enum_with_serializer_hook_keeps_it():
    """Test make_json_safe uses an enum's own to_dict/model_dump/dict hook instead of its raw value."""
    from enum import Enum

    from agent_framework._serialization import make_json_safe

    class Shape(Enum):
        SQUARE = 4

        def to_dict(self):
            return {"name": self.name, "sides": self.value}

    class Mode(Enum):
        FAST = "fast"

        def model_dump(self):
            return {"mode": self.value, "label": "Fast"}

    class Unit(Enum):
        METRE = "m"

        def dict(self):
            return {"symbol": self.value}

    assert make_json_safe({"shape": Shape.SQUARE}) == {"shape": {"name": "SQUARE", "sides": 4}}
    assert make_json_safe(Mode.FAST) == {"mode": "fast", "label": "Fast"}
    assert make_json_safe([Unit.METRE]) == [{"symbol": "m"}]


def test_make_json_safe_mixin_enums_are_unchanged():
    """Test make_json_safe keeps str and int mixin enums as the scalars they already are."""
    import json
    from enum import Enum, IntEnum

    from agent_framework._serialization import make_json_safe

    class Level(str, Enum):
        HIGH = "high"

    class Priority(IntEnum):
        LOW = 1

    result = make_json_safe({"level": Level.HIGH, "priority": Priority.LOW})

    assert result["level"] is Level.HIGH
    assert result["priority"] is Priority.LOW
    assert json.dumps(result) == '{"level": "high", "priority": 1}'


def test_make_json_safe_dict_with_non_string_keys():
    """Test make_json_safe converts non-primitive dict keys to strings."""
    import json
    from datetime import datetime

    from agent_framework._serialization import make_json_safe

    dt_key = datetime(2024, 1, 1)
    obj = {dt_key: "value", 42: "num_value", "str_key": "normal"}
    result = make_json_safe(obj)
    # json.dumps must not raise TypeError
    serialized = json.dumps(result)
    parsed = json.loads(serialized)
    assert parsed[str(dt_key)] == "value"
    assert parsed["42"] == "num_value"
    assert parsed["str_key"] == "normal"


def test_to_otel_part_function_result():
    """Test _to_otel_part with function_result content."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    content = Content(type="function_result", call_id="call_123", result="Success")
    result = _to_otel_part_latest_experimental(content)

    assert result["type"] == "tool_call_response"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert result["id"] == "call_123"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


# region Test baseline v1.36.0 event conversion


def test_to_otel_v1_36_user_message_body():
    """Baseline user events use content rather than the experimental parts shape."""
    events = _to_otel_input_events_v1_36(Message(role="user", contents=["Hello", "world"]))

    assert events == [(OtelAttr.USER_MESSAGE, {"content": "Hello world"})]


def test_to_otel_v1_36_assistant_tool_call_body():
    """Baseline assistant events use the v1.36 function-call nesting."""
    message = Message(
        role="assistant",
        contents=[Content.from_function_call(call_id="call_123", name="get_weather", arguments='{"city":"Paris"}')],
    )

    events = _to_otel_input_events_v1_36(message)

    assert events == [
        (
            OtelAttr.ASSISTANT_MESSAGE,
            {
                "tool_calls": [
                    {
                        "id": "call_123",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city":"Paris"}'},
                    }
                ]
            },
        )
    ]


def test_to_otel_v1_36_tool_results_emit_one_event_per_call():
    """Each baseline tool event has the one required tool-call id."""
    message = Message(
        role="tool",
        contents=[
            Content.from_function_result(call_id="call_1", result="first"),
            Content.from_function_result(call_id="call_2", result={"value": 2}),
        ],
    )

    events = _to_otel_input_events_v1_36(message)

    assert events == [
        (OtelAttr.TOOL_MESSAGE, {"id": "call_1", "content": "first"}),
        (OtelAttr.TOOL_MESSAGE, {"id": "call_2", "content": '{"value": 2}'}),
    ]


def test_to_otel_v1_36_tool_message_without_call_id_is_skipped():
    """A baseline tool event is not emitted when its required call id is unavailable."""
    events = _to_otel_input_events_v1_36(Message(role="tool", contents=["Uncorrelated result"]))

    assert events == []


def test_to_otel_v1_36_choice_body():
    """Baseline choices contain index, finish reason, and a nested message."""
    body = _to_otel_choice_v1_36(
        Message(role="assistant", contents=["Done"]),
        index=1,
        finish_reason="tool_calls",
    )

    assert body == {
        "index": 1,
        "finish_reason": "tool_calls",
        "message": {"content": "Done"},
    }


# region Test workflow observability functions


def test_workflow_tracer_disabled(monkeypatch):
    """Test workflow_tracer returns NoOpTracer when disabled."""
    import importlib

    from opentelemetry import trace

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    tracer = observability.workflow_tracer()
    assert isinstance(tracer, trace.NoOpTracer)


def test_create_workflow_span(span_exporter):
    """Test create_workflow_span creates a span."""
    from agent_framework.observability import create_workflow_span

    span_exporter.clear()  # type: ignore[attr-defined]
    with create_workflow_span("test_workflow", attributes={"key": "value"}):
        pass

    spans = span_exporter.get_finished_spans()  # type: ignore[attr-defined]
    assert len(spans) == 1
    assert spans[0].name == "test_workflow"
    assert spans[0].attributes["key"] == "value"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


def test_start_workflow_span_does_not_attach_as_current(span_exporter: InMemorySpanExporter) -> None:
    """start_workflow_span must not attach, so callers can yield without a dangling OTel token."""
    from opentelemetry import trace

    from agent_framework.observability import start_workflow_span

    span_exporter.clear()  # type: ignore[attr-defined]
    before = trace.get_current_span()
    span = start_workflow_span("test_workflow_unattached", attributes={"key": "value"})
    assert trace.get_current_span() is before
    span.end()

    spans = span_exporter.get_finished_spans()  # type: ignore[attr-defined]
    assert len(spans) == 1
    assert spans[0].name == "test_workflow_unattached"
    assert spans[0].attributes["key"] == "value"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.mark.parametrize("workflow_name", [None, "", "customer_support_pipeline"])
@pytest.mark.parametrize("unattached", [False, True])
def test_workflow_span_uses_scoped_conversation_id(
    span_exporter: InMemorySpanExporter, workflow_name: str | None, unattached: bool
) -> None:
    """Named and unnamed workflow spans retain scoped conversation ids with either span factory."""
    from agent_framework.observability import (
        OtelAttr,
        _use_telemetry_conversation_id,  # pyright: ignore[reportPrivateUsage]
        create_workflow_span,
        start_workflow_span,
    )

    span_factory = start_workflow_span if unattached else create_workflow_span
    attributes: dict[str, str | int] = {OtelAttr.WORKFLOW_NAME: workflow_name} if workflow_name is not None else {}
    span_exporter.clear()  # type: ignore[attr-defined]
    with _use_telemetry_conversation_id("application-thread"):
        with span_factory(OtelAttr.WORKFLOW_RUN_SPAN, attributes=attributes):
            pass
        with span_factory(
            OtelAttr.WORKFLOW_RUN_SPAN,
            attributes={**attributes, OtelAttr.CONVERSATION_ID: "explicit-thread"},
        ):
            pass
        with span_factory(OtelAttr.MESSAGE_SEND_SPAN, attributes=attributes):
            pass
    with span_factory(OtelAttr.WORKFLOW_RUN_SPAN, attributes=attributes):
        pass

    spans = span_exporter.get_finished_spans()  # type: ignore[attr-defined]
    workflow_spans = [
        span
        for span in spans
        if span.attributes is not None and span.attributes.get(OtelAttr.OPERATION) == "invoke_workflow"
    ]
    assert len(workflow_spans) == 3
    expected_name = f"invoke_workflow {workflow_name}" if workflow_name else "invoke_workflow"
    assert all(span.name == expected_name for span in workflow_spans)
    ambient_attributes = workflow_spans[0].attributes
    explicit_attributes = workflow_spans[1].attributes
    unscoped_attributes = workflow_spans[2].attributes
    assert ambient_attributes is not None
    assert explicit_attributes is not None
    assert unscoped_attributes is not None
    assert ambient_attributes[OtelAttr.CONVERSATION_ID] == "application-thread"
    assert explicit_attributes[OtelAttr.CONVERSATION_ID] == "explicit-thread"
    assert OtelAttr.CONVERSATION_ID not in unscoped_attributes
    message_send_span = next(span for span in spans if span.name == OtelAttr.MESSAGE_SEND_SPAN)
    message_send_attributes = message_send_span.attributes
    assert message_send_attributes is not None
    assert OtelAttr.CONVERSATION_ID not in message_send_attributes
    assert OtelAttr.OPERATION not in message_send_attributes
    assert OtelAttr.CONVERSATION_ID not in attributes
    assert OtelAttr.OPERATION not in attributes


def test_create_processing_span(span_exporter):
    """Test create_processing_span creates a span with correct attributes."""
    from agent_framework.observability import OtelAttr, create_processing_span

    span_exporter.clear()  # type: ignore[attr-defined]
    with create_processing_span(
        executor_id="exec_1",
        executor_type="TestExecutor",
        message_type="standard",
        payload_type="str",
    ):
        pass

    spans = span_exporter.get_finished_spans()  # type: ignore[attr-defined]
    assert len(spans) == 1
    assert OtelAttr.EXECUTOR_PROCESS_SPAN in spans[0].name
    assert spans[0].attributes[OtelAttr.EXECUTOR_ID] == "exec_1"
    assert spans[0].attributes[OtelAttr.EXECUTOR_TYPE] == "TestExecutor"


def test_create_edge_group_processing_span(span_exporter):
    """Test create_edge_group_processing_span creates correct span."""
    from agent_framework.observability import OtelAttr, create_edge_group_processing_span

    span_exporter.clear()  # type: ignore[attr-defined]
    with create_edge_group_processing_span(
        edge_group_type="ConditionalEdge",
        edge_group_id="edge_1",
        message_source_id="source_1",
        message_target_id="target_1",
    ):
        pass

    spans = span_exporter.get_finished_spans()  # type: ignore[attr-defined]
    assert len(spans) == 1
    assert OtelAttr.EDGE_GROUP_PROCESS_SPAN in spans[0].name
    assert spans[0].attributes[OtelAttr.EDGE_GROUP_TYPE] == "ConditionalEdge"
    assert spans[0].attributes[OtelAttr.EDGE_GROUP_ID] == "edge_1"
    assert spans[0].attributes[OtelAttr.MESSAGE_SOURCE_ID] == "source_1"
    assert spans[0].attributes[OtelAttr.MESSAGE_TARGET_ID] == "target_1"


def test_create_edge_group_processing_span_invalid_link(span_exporter):
    """Test create_edge_group_processing_span handles invalid trace context gracefully."""
    from agent_framework.observability import create_edge_group_processing_span

    span_exporter.clear()  # type: ignore[attr-defined]
    # Invalid trace context should be handled gracefully
    trace_contexts = [{"traceparent": "invalid-format"}]
    span_ids = ["invalid"]

    with create_edge_group_processing_span(
        edge_group_type="ConditionalEdge",
        source_trace_contexts=trace_contexts,
        source_span_ids=span_ids,
    ):
        pass

    spans = span_exporter.get_finished_spans()  # type: ignore[attr-defined]
    assert len(spans) == 1  # Should still create the span


# region Test EdgeGroupDeliveryStatus enum


def test_edge_group_delivery_status_str_and_repr():
    """Test EdgeGroupDeliveryStatus __str__ and __repr__ return the value."""
    from agent_framework.observability import EdgeGroupDeliveryStatus

    assert str(EdgeGroupDeliveryStatus.DELIVERED) == "delivered"
    assert repr(EdgeGroupDeliveryStatus.DELIVERED) == "delivered"
    assert str(EdgeGroupDeliveryStatus.EXCEPTION) == "exception"


# region Test _create_otlp_exporters with no endpoints


def test_create_otlp_exporters_no_endpoints():
    """Test _create_otlp_exporters returns empty list when no endpoints provided."""
    from agent_framework.observability import _create_otlp_exporters

    exporters = _create_otlp_exporters(protocol="grpc")
    assert exporters == []


# region Test exception handling in chat client traces


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_chat_client_observability_exception(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data: bool
) -> None:
    """Test that exceptions are captured in spans."""
    private_error_detail = "founder-secret-token"

    class FailingChatClient(mock_chat_client):
        async def _inner_get_response(self, *, messages, options, **kwargs):
            raise ValueError(f"Test error: {private_error_detail}")

    client = FailingChatClient()
    messages = [Message(role="user", contents=["Test"])]

    span_exporter.clear()
    with pytest.raises(ValueError, match="Test error"):
        await client.get_response(messages=messages, options={"model": "Test"})

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes is not None
    assert span.attributes[OtelAttr.ERROR_TYPE] == "ValueError"
    assert (private_error_detail in (span.status.description or "")) is enable_sensitive_data
    exception_events = [event for event in span.events if event.name == "exception"]
    assert bool(exception_events) is enable_sensitive_data
    if enable_sensitive_data:
        exception_attributes = exception_events[0].attributes
        assert exception_attributes is not None
        assert private_error_detail in str(exception_attributes.get("exception.message"))


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_streaming_observability_exception(mock_chat_client, span_exporter: InMemorySpanExporter):
    """Test that exceptions in streaming are captured in spans.

    Note: Currently the streaming telemetry doesn't capture exceptions as errors
    in the span status because the span is closed before the exception propagates.
    This test verifies a span is created, but the status may not be ERROR.
    """

    class FailingStreamingChatClient(mock_chat_client):
        def _get_streaming_response(self, *, messages, options, **kwargs):
            async def _stream():
                yield ChatResponseUpdate(contents=[Content.from_text("Hello")], role="assistant")
                raise ValueError("Streaming error")

            return ResponseStream(_stream(), finalizer=ChatResponse.from_updates)

    client = FailingStreamingChatClient()
    messages = [Message(role="user", contents=["Test"])]

    span_exporter.clear()
    with pytest.raises(ValueError, match="Streaming error"):
        async for _ in client.get_response(messages=messages, stream=True, options={"model": "Test"}):
            pass

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    # Note: Streaming exceptions may not be captured as ERROR status
    # because the span closes before the exception is fully propagated


# region Test get_meter and get_tracer


def test_get_meter():
    """Test get_meter returns a meter with various parameters."""
    from agent_framework.observability import get_meter

    # Basic call
    meter = get_meter()
    assert meter is not None

    # With custom parameters
    meter = get_meter(name="custom_meter", version="1.0.0", attributes={"custom": "attribute"})
    assert meter is not None


def test_get_tracer():
    """Test get_tracer returns a tracer with various parameters."""
    from agent_framework.observability import get_tracer

    # Basic call
    tracer = get_tracer()
    assert tracer is not None

    # With custom parameters
    tracer = get_tracer(
        instrumenting_module_name="custom_module",
        instrumenting_library_version="2.0.0",
        attributes={"custom": "attr"},
    )
    assert tracer is not None


# region Test _get_response_attributes


def test_get_response_attributes_with_response_id():
    """Test _get_response_attributes includes response_id."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    response = Mock()
    response.response_id = "resp_123"
    response.finish_reason = None
    response.raw_representation = None
    response.usage_details = None

    attrs = {}  # type: ignore[var-annotated]
    result = _get_response_attributes(attrs, response)

    assert result[OtelAttr.RESPONSE_ID] == "resp_123"


def test_get_response_attributes_with_finish_reason():
    """Test _get_response_attributes includes finish_reason."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    response = Mock()
    response.response_id = None
    response.finish_reason = "stop"
    response.raw_representation = None
    response.usage_details = None

    attrs = {}  # type: ignore[var-annotated]
    result = _get_response_attributes(attrs, response)

    assert OtelAttr.FINISH_REASONS in result


def test_get_response_attributes_with_model():
    """Test _get_response_attributes includes model."""
    from unittest.mock import Mock

    from agent_framework.observability import _get_response_attributes

    response = Mock()
    response.response_id = None
    response.finish_reason = None
    response.raw_representation = None
    response.usage_details = None
    response.model = "gpt-4"

    attrs = {}  # type: ignore[var-annotated]
    result = _get_response_attributes(attrs, response)

    assert result[OtelAttr.RESPONSE_MODEL] == "gpt-4"


def test_get_response_attributes_with_usage():
    """Test _get_response_attributes includes usage details."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    response = Mock()
    response.response_id = None
    response.finish_reason = None
    response.raw_representation = None
    response.usage_details = {"input_token_count": 100, "output_token_count": 50}

    attrs = {}  # type: ignore[var-annotated]
    result = _get_response_attributes(attrs, response)

    assert result[OtelAttr.INPUT_TOKENS] == 100
    assert result[OtelAttr.OUTPUT_TOKENS] == 50


def test_get_response_attributes_with_additional_usage():
    """Test _get_response_attributes maps additional usage details to OTel attributes."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    response = Mock()
    response.response_id = None
    response.finish_reason = None
    response.raw_representation = None
    response.usage_details = {
        "input_token_count": 0,
        "output_token_count": 50,
        "cache_creation_input_token_count": 10,
        "cache_read_input_token_count": 0,
        "reasoning_output_token_count": 30,
    }

    attrs: dict[str, Any] = {}
    result = _get_response_attributes(attrs, response)

    assert result[OtelAttr.INPUT_TOKENS] == 0
    assert result[OtelAttr.OUTPUT_TOKENS] == 50
    assert result[OtelAttr.CACHE_CREATION_INPUT_TOKENS] == 10
    assert result[OtelAttr.CACHE_READ_INPUT_TOKENS] == 0
    assert result[OtelAttr.REASONING_OUTPUT_TOKENS] == 30


def test_get_response_attributes_omits_post_v1_36_usage_under_baseline_semconv(monkeypatch: pytest.MonkeyPatch):
    """Baseline v1.36.0 keeps total usage while omitting newer token breakdowns."""
    from unittest.mock import Mock

    import agent_framework.observability as observability

    monkeypatch.setattr(observability.OBSERVABILITY_SETTINGS, "otel_semconv_stability_opt_in", "")
    response = Mock(
        response_id=None,
        finish_reason=None,
        raw_representation=None,
        model=None,
        usage_details={
            "input_token_count": 100,
            "output_token_count": 50,
            "cache_creation_input_token_count": 10,
            "cache_read_input_token_count": 20,
            "reasoning_output_token_count": 30,
        },
    )

    result = observability._get_response_attributes({}, response)  # pyright: ignore[reportPrivateUsage]

    assert result == {
        OtelAttr.INPUT_TOKENS: 100,
        OtelAttr.OUTPUT_TOKENS: 50,
    }


def test_get_response_attributes_maps_legacy_usage_keys():
    """Test _get_response_attributes maps legacy provider usage keys to standard OTel attributes."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    response = Mock()
    response.response_id = None
    response.finish_reason = None
    response.raw_representation = None
    response.usage_details = {
        "anthropic.cache_creation_input_tokens": 12,
        "openai.cached_input_tokens": 0,
        "completion/reasoning_tokens": 34,
    }

    attrs: dict[str, Any] = {}
    result = _get_response_attributes(attrs, response)

    assert result[OtelAttr.CACHE_CREATION_INPUT_TOKENS] == 12
    assert result[OtelAttr.CACHE_READ_INPUT_TOKENS] == 0
    assert result[OtelAttr.REASONING_OUTPUT_TOKENS] == 34


def test_get_response_attributes_maps_openai_cache_write_tokens():
    """Test _get_response_attributes maps the OpenAI cache write usage key to the OTel attribute."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    response = Mock()
    response.response_id = None
    response.finish_reason = None
    response.raw_representation = None
    response.usage_details = {
        "openai.cache_write_tokens": 1024,
        "openai.cached_input_tokens": 512,
    }

    attrs: dict[str, Any] = {}
    result = _get_response_attributes(attrs, response)

    assert result[OtelAttr.CACHE_CREATION_INPUT_TOKENS] == 1024
    assert result[OtelAttr.CACHE_READ_INPUT_TOKENS] == 512


def test_get_response_attributes_capture_usage_false():
    """Test _get_response_attributes skips usage when capture_usage is False."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    response = Mock()
    response.response_id = None
    response.finish_reason = None
    response.raw_representation = None
    response.usage_details = {
        "input_token_count": 100,
        "output_token_count": 50,
        "cache_creation_input_token_count": 10,
        "cache_read_input_token_count": 20,
        "reasoning_output_token_count": 30,
    }

    attrs = {}  # type: ignore[var-annotated]
    result = _get_response_attributes(attrs, response, capture_usage=False)

    assert OtelAttr.INPUT_TOKENS not in result
    assert OtelAttr.OUTPUT_TOKENS not in result
    assert OtelAttr.CACHE_CREATION_INPUT_TOKENS not in result
    assert OtelAttr.CACHE_READ_INPUT_TOKENS not in result
    assert OtelAttr.REASONING_OUTPUT_TOKENS not in result


def test_get_response_attributes_capture_response_id_false():
    """Test _get_response_attributes skips response_id when capture_response_id is False."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    response = Mock()
    response.response_id = "resp_123"
    response.finish_reason = None
    response.raw_representation = None
    response.usage_details = None

    attrs = {}  # type: ignore[var-annotated]
    result = _get_response_attributes(attrs, response, capture_response_id=False)

    assert OtelAttr.RESPONSE_ID not in result


# region Test _get_exporters_from_env


def test_get_exporters_from_env_no_endpoints(monkeypatch):
    """Test _get_exporters_from_env returns empty list when no endpoints set."""
    from agent_framework.observability import _get_exporters_from_env

    # Clear all OTEL env vars
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    exporters = _get_exporters_from_env()
    assert exporters == []


# region Test ObservabilitySettings._configure


def test_observability_settings_configure_not_enabled(monkeypatch):
    """Test _configure does nothing when instrumentation is not enabled."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    settings = ObservabilitySettings()

    # Should not raise, should just return early
    settings._configure()
    assert settings.is_setup is False


def test_observability_settings_configure_already_setup(monkeypatch):
    """Test _configure does nothing when already set up."""
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "true")
    # Clear OTEL endpoints to avoid import errors
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    settings = ObservabilitySettings()

    # Manually mark as set up
    settings._executed_setup = True

    # Should not re-configure
    settings._configure()
    assert settings.is_setup is True


def test_observability_settings_service_name_overrides_env(monkeypatch):
    """ObservabilitySettings(service_name=...) should be forwarded to create_resource, not just env vars."""
    from agent_framework import observability
    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("OTEL_SERVICE_NAME", "env-service")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    settings = ObservabilitySettings(
        service_name="param-service",
        service_version="3.2.1",
        resource_attributes={"deployment_environment": "test"},
        enable_console_exporters=True,
    )
    with patch.object(observability, "create_resource", wraps=observability.create_resource) as create_resource:
        settings._configure()

    assert create_resource.call_args.kwargs["service_name"] == "param-service"
    assert create_resource.call_args.kwargs["service_version"] == "3.2.1"
    assert create_resource.call_args.kwargs["attributes"] == {"deployment_environment": "test"}


def test_configure_otel_providers_service_name_param(monkeypatch):
    """configure_otel_providers(service_name=...) should be forwarded to create_resource."""
    from agent_framework import observability
    from agent_framework.observability import OBSERVABILITY_SETTINGS, configure_otel_providers

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    OBSERVABILITY_SETTINGS._executed_setup = False

    with patch.object(observability, "create_resource", wraps=observability.create_resource) as create_resource:
        configure_otel_providers(
            service_name="my-service",
            service_version="1.2.3",
            resource_attributes={"deployment_environment": "prod"},
            enable_console_exporters=True,
        )

    assert create_resource.call_args.kwargs["service_name"] == "my-service"
    assert create_resource.call_args.kwargs["service_version"] == "1.2.3"
    assert create_resource.call_args.kwargs["attributes"] == {"deployment_environment": "prod"}


# region Test _to_otel_part edge cases


def test_to_otel_part_generic():
    """Test _to_otel_part with unknown content type uses to_dict fallback."""
    from agent_framework import Content
    from agent_framework.observability import _to_otel_part_latest_experimental

    # Create a content with type that falls to default case
    content = Content(type="annotations", text="some text")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    result = _to_otel_part_latest_experimental(content)

    # Should return result from to_dict
    assert result is not None
    assert isinstance(result, dict)


# region Test finish_reason from raw_representation


def test_get_response_attributes_finish_reason_from_raw():
    """Test _get_response_attributes gets finish_reason from raw_representation."""
    from unittest.mock import Mock

    from agent_framework.observability import OtelAttr, _get_response_attributes

    raw_rep = Mock()
    raw_rep.finish_reason = "length"

    response = Mock()
    response.response_id = None
    response.finish_reason = None  # No direct finish_reason
    response.raw_representation = raw_rep
    response.usage_details = None

    attrs = {}  # type: ignore[var-annotated]
    result = _get_response_attributes(attrs, response)

    assert OtelAttr.FINISH_REASONS in result


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_choice_event_uses_raw_representation_finish_reason(
    span_exporter: InMemorySpanExporter,
    log_record_exporter,
    enable_sensitive_data,
) -> None:
    """Regression guard: choice events must use the raw_representation finish_reason fallback.

    Some providers only populate ``finish_reason`` on ``raw_representation`` rather than the
    normalized ``ChatResponse.finish_reason`` field. ``_capture_message_events_v1_36`` skips
    emitting choice events entirely when no finish_reason is available, so callers must resolve
    the same fallback as ``_get_response_attributes`` before deciding whether to emit.
    """
    from unittest.mock import Mock

    class RawFinishReasonChatClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> Awaitable[ChatResponse]:
            async def _get() -> ChatResponse:
                raw_rep = Mock()
                raw_rep.finish_reason = "stop"
                return ChatResponse(
                    messages=[Message("assistant", ["Hello"])],
                    finish_reason=None,
                    raw_representation=raw_rep,
                )

            return _get()

    client = RawFinishReasonChatClient()
    await client.get_response(messages=[Message(role="user", contents=["Test"])], options={"model": "Test"})

    choice_records = [
        record.log_record
        for record in log_record_exporter.get_finished_logs()
        if record.log_record.event_name == OtelAttr.CHOICE.value
    ]
    assert len(choice_records) == 1
    assert choice_records[0].body["finish_reason"] == "stop"  # type: ignore


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_client_ignores_non_string_raw_representation_finish_reason(
    span_exporter: InMemorySpanExporter,
    log_record_exporter,
    enable_sensitive_data,
) -> None:
    """Regression guard: an unconfigured raw_representation attribute must not crash telemetry.

    ``raw_representation`` is frequently a test double (e.g. ``unittest.mock.Mock()``) whose
    unset ``finish_reason`` attribute auto-vivifies to a ``Mock`` rather than raising
    ``AttributeError``. The raw_representation finish_reason fallback must reject non-string
    values so this never leaks a non-JSON-serializable object into `json.dumps` calls.
    """
    from unittest.mock import Mock

    class UnconfiguredRawChatClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> Awaitable[ChatResponse]:
            async def _get() -> ChatResponse:
                return ChatResponse(
                    messages=[Message("assistant", ["Hello"])],
                    finish_reason=None,
                    raw_representation=Mock(),
                )

            return _get()

    client = UnconfiguredRawChatClient()
    response = await client.get_response(messages=[Message(role="user", contents=["Test"])], options={"model": "Test"})

    assert response.text == "Hello"
    choice_records = [
        record.log_record
        for record in log_record_exporter.get_finished_logs()
        if record.log_record.event_name == OtelAttr.CHOICE.value
    ]
    assert choice_records == []


# region Test agent instrumentation


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_agent_observability(span_exporter: InMemorySpanExporter, enable_sensitive_data):
    """Test AgentTelemetryLayer with a mock agent."""

    class _MockAgent:
        AGENT_PROVIDER_NAME = "test_provider"

        def __init__(self):
            self._id = "test_agent"
            self._name = "Test Agent"
            self._description = "A test agent"
            self._default_options = {}  # type: ignore[var-annotated]

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        async def run(
            self,
            messages=None,
            *,
            stream: bool = False,
            session=None,
            **kwargs,
        ):
            if stream:
                return ResponseStream(
                    self._run_stream(messages=messages, session=session),
                    finalizer=lambda x: AgentResponse.from_updates(x),
                )
            return AgentResponse(messages=[Message("assistant", ["Test response"])])

        async def _run_stream(
            self,
            messages=None,
            *,
            session=None,
            **kwargs,
        ):
            from agent_framework import AgentResponseUpdate

            yield AgentResponseUpdate(contents=[Content.from_text("Test")], role="assistant")

    class MockAgent(AgentTelemetryLayer, _MockAgent):  # type: ignore[misc]  # pyrefly: ignore[inconsistent-inheritance]  # ty: ignore[incompatible-method-override]
        pass

    agent = MockAgent()

    span_exporter.clear()
    with patch("agent_framework.observability.otel_event_logger.emit") as mock_emit:
        response = await agent.run(messages="Hello")

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert mock_emit.call_count == 0


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_agent_observability_with_exception(
    span_exporter: InMemorySpanExporter, enable_sensitive_data: bool
) -> None:
    """Test agent instrumentation captures exceptions."""
    private_error_detail = "founder-secret-token"

    class _FailingAgent:
        AGENT_PROVIDER_NAME = "test_provider"

        def __init__(self):
            self._id = "failing_agent"
            self._name = "Failing Agent"
            self._description = "An agent that fails"
            self._default_options = {}  # type: ignore[var-annotated]

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        async def run(self, messages=None, *, stream: bool = False, session=None, **kwargs):
            raise RuntimeError(f"Agent failed: {private_error_detail}")

    class FailingAgent(AgentTelemetryLayer, _FailingAgent):  # type: ignore[misc]  # pyrefly: ignore[inconsistent-inheritance]  # ty: ignore[incompatible-method-override]
        pass

    agent = FailingAgent()

    span_exporter.clear()
    with pytest.raises(RuntimeError, match="Agent failed"):
        await agent.run(messages="Hello")

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes is not None
    assert span.attributes[OtelAttr.ERROR_TYPE] == "RuntimeError"
    assert (private_error_detail in (span.status.description or "")) is enable_sensitive_data
    exception_events = [event for event in span.events if event.name == "exception"]
    assert bool(exception_events) is enable_sensitive_data
    if enable_sensitive_data:
        exception_attributes = exception_events[0].attributes
        assert exception_attributes is not None
        assert private_error_detail in str(exception_attributes.get("exception.message"))


# region Test agent streaming observability


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_agent_streaming_observability(span_exporter: InMemorySpanExporter, enable_sensitive_data):
    """Test agent streaming instrumentation."""
    from agent_framework import AgentResponseUpdate

    class _StreamingAgent:
        AGENT_PROVIDER_NAME = "test_provider"

        def __init__(self):
            self._id = "streaming_agent"
            self._name = "Streaming Agent"
            self._description = "A streaming test agent"
            self._default_options = {}  # type: ignore[var-annotated]

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        def run(self, messages=None, *, stream=False, session=None, **kwargs):
            if stream:
                return self._run_stream_impl(messages=messages, **kwargs)
            return self._run_impl(messages=messages, **kwargs)

        async def _run_impl(self, messages=None, *, session=None, **kwargs):
            return AgentResponse(messages=[Message("assistant", ["Test"])])

        def _run_stream_impl(self, messages=None, *, session=None, **kwargs):
            async def _stream():
                yield AgentResponseUpdate(contents=[Content.from_text("Hello ")], role="assistant")
                yield AgentResponseUpdate(contents=[Content.from_text("World")], role="assistant")

            return ResponseStream(
                _stream(),
                finalizer=AgentResponse.from_updates,
            )

    class StreamingAgent(AgentTelemetryLayer, _StreamingAgent):  # type: ignore[misc]  # pyrefly: ignore[inconsistent-inheritance]  # ty: ignore[incompatible-method-override]
        pass

    agent = StreamingAgent()

    span_exporter.clear()
    updates = []
    stream = agent.run(messages="Hello", stream=True)
    async for update in stream:
        updates.append(update)
    await stream.get_final_response()

    assert len(updates) == 2
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1


def test_agent_middleware_wraps_agent_telemetry() -> None:
    """Agent middleware must run outside telemetry so middleware time is excluded from agent latency."""
    from agent_framework import Agent
    from agent_framework._middleware import AgentMiddlewareLayer

    assert Agent.__mro__.index(AgentMiddlewareLayer) < Agent.__mro__.index(AgentTelemetryLayer)


# region Test AgentTelemetryLayer error cases


async def test_agent_telemetry_layer_missing_run():
    """Test AgentTelemetryLayer raises error when run method is missing."""

    class InvalidAgent:
        AGENT_PROVIDER_NAME = "test"

        @property
        def id(self):
            return "test"

        @property
        def name(self):
            return "test"

        @property
        def description(self):
            return "test"

    # AgentTelemetryLayer cannot be applied to a class without run method
    # The error will occur when trying to call run on the instance
    class InvalidInstrumentedAgent(AgentTelemetryLayer, InvalidAgent):
        pass

    agent = InvalidInstrumentedAgent()
    # The agent can be instantiated but will fail when run is called
    # because run is not defined
    with pytest.raises(AttributeError):
        # This will fail because InvalidAgent doesn't have a run method
        # that AgentTelemetryLayer's run can delegate to

        await agent.run("test")


# region Test _capture_messages with finish_reason


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_capture_messages_with_finish_reason(mock_chat_client, span_exporter: InMemorySpanExporter):
    """Test that finish_reason is captured in output messages."""
    import json

    class ClientWithFinishReason(mock_chat_client):
        async def _inner_get_response(self, *, messages, options, **kwargs):
            return ChatResponse(
                messages=[Message(role="assistant", contents=["Done"])],
                usage_details=UsageDetails(input_token_count=5, output_token_count=10),
                finish_reason="stop",
            )

    client = ClientWithFinishReason()
    messages = [Message(role="user", contents=["Test"])]

    span_exporter.clear()
    response = await client.get_response(messages=messages, options={"model": "Test"})

    assert response is not None
    assert response.finish_reason == "stop"
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Check output messages include finish_reason
    output_messages = json.loads(span.attributes[OtelAttr.OUTPUT_MESSAGES])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert output_messages[-1].get("finish_reason") == "stop"


# region Test _capture_messages GenAI semconv versioning


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
def test_capture_messages_baseline_semconv_emits_events_only(span_exporter: InMemorySpanExporter):
    """Baseline v1.36.0 conventions (opt-in list without the experimental token): events only, no span attribute."""
    from opentelemetry import trace

    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""
    tracer = trace.get_tracer("test")
    span_exporter.clear()

    with (
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
        tracer.start_as_current_span("test_span"),
    ):
        observability._capture_message_events_v1_36(  # type: ignore[reportPrivateUsage]
            provider_name="test_provider",
            messages=[Message(role="user", contents=["Test"])],
        )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    attributes = spans[0].attributes
    assert attributes is not None
    assert OtelAttr.INPUT_MESSAGES not in attributes
    mock_emit.assert_called_once()
    assert mock_emit.call_args.kwargs["event_name"] == "gen_ai.user.message"
    assert mock_emit.call_args.kwargs["body"] == {"content": "Test"}
    assert mock_emit.call_args.kwargs["attributes"] == {"gen_ai.system": "test_provider"}


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
def test_capture_messages_latest_experimental_emits_span_attribute_only_when_events_disabled(
    span_exporter: InMemorySpanExporter,
):
    """Latest experimental conventions with ENABLE_MESSAGE_EVENTS=false: span attribute only, no events."""
    import json

    from opentelemetry import trace

    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = "gen_ai_latest_experimental"
    observability.OBSERVABILITY_SETTINGS.enable_message_events = False
    tracer = trace.get_tracer("test")
    span_exporter.clear()

    with (
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
        tracer.start_as_current_span("test_span") as span,
    ):
        observability._capture_message_span_attributes_latest_experimental(  # type: ignore[reportPrivateUsage]
            span=span,
            messages=[Message(role="user", contents=["Test"])],
        )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    attributes = spans[0].attributes
    assert attributes is not None
    input_messages = json.loads(cast(str, attributes[OtelAttr.INPUT_MESSAGES]))
    assert [msg.get("role") for msg in input_messages] == ["user"]
    assert mock_emit.call_count == 0


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
def test_capture_messages_defaults_emit_both_events_and_span_attribute(span_exporter: InMemorySpanExporter):
    """Default settings (nothing configured) preserve pre-versioning behavior: both events and span attribute."""
    import json

    from opentelemetry import trace

    import agent_framework.observability as observability

    tracer = trace.get_tracer("test")
    span_exporter.clear()

    with (
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
        tracer.start_as_current_span("test_span") as span,
    ):
        observability._capture_message_events_v1_36(  # type: ignore[reportPrivateUsage]
            provider_name="test_provider",
            messages=[Message(role="user", contents=["Test"])],
        )
        observability._capture_message_span_attributes_latest_experimental(  # type: ignore[reportPrivateUsage]
            span=span,
            messages=[Message(role="user", contents=["Test"])],
        )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    attributes = spans[0].attributes
    assert attributes is not None
    input_messages = json.loads(cast(str, attributes[OtelAttr.INPUT_MESSAGES]))
    assert [msg.get("role") for msg in input_messages] == ["user"]
    mock_emit.assert_called_once()
    assert mock_emit.call_args.kwargs["event_name"] == "gen_ai.user.message"
    assert mock_emit.call_args.kwargs["body"] == {"content": "Test"}


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
def test_capture_messages_baseline_semconv_emits_one_event_per_choice(span_exporter: InMemorySpanExporter):
    """Baseline v1.36 emits each model choice with its required index and finish reason."""
    from opentelemetry import trace

    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""
    tracer = trace.get_tracer("test")

    with (
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
        tracer.start_as_current_span("test_span"),
    ):
        observability._capture_message_events_v1_36(  # type: ignore[reportPrivateUsage]
            provider_name="test_provider",
            messages=[
                Message(role="assistant", contents=["First"]),
                Message(role="assistant", contents=["Second"]),
            ],
            output=True,
            finish_reason=cast(Any, "tool_calls"),
        )

    assert [call.kwargs["event_name"] for call in mock_emit.call_args_list] == ["gen_ai.choice", "gen_ai.choice"]
    assert [call.kwargs["body"] for call in mock_emit.call_args_list] == [
        {"index": 0, "finish_reason": "tool_calls", "message": {"content": "First"}},
        {"index": 1, "finish_reason": "tool_calls", "message": {"content": "Second"}},
    ]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
def test_capture_messages_preserves_custom_finish_reason(span_exporter: InMemorySpanExporter):
    """Custom finish reasons remain available to baseline events and experimental attributes."""
    import json

    from opentelemetry import trace

    import agent_framework.observability as observability

    tracer = trace.get_tracer("test")
    with (
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
        tracer.start_as_current_span("test_span") as span,
    ):
        observability._capture_message_events_v1_36(  # type: ignore[reportPrivateUsage]
            provider_name="test_provider",
            messages=[Message(role="assistant", contents=["Done"])],
            output=True,
            finish_reason=cast(Any, "guardrail"),
        )
        observability._capture_message_span_attributes_latest_experimental(  # type: ignore[reportPrivateUsage]
            span=span,
            messages=[Message(role="assistant", contents=["Done"])],
            output=True,
            finish_reason=cast(Any, "guardrail"),
        )

    assert mock_emit.call_args.kwargs["body"]["finish_reason"] == "guardrail"
    spans = span_exporter.get_finished_spans()
    attributes = spans[0].attributes
    assert attributes is not None
    output_messages = json.loads(cast(str, attributes[OtelAttr.OUTPUT_MESSAGES]))
    assert output_messages[-1]["finish_reason"] == "guardrail"


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
def test_capture_messages_exports_native_otel_event(span_exporter: InMemorySpanExporter, monkeypatch):
    """The SDK receives a native body, dedicated event name, and current span context."""
    from opentelemetry import trace

    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""
    exporter = InMemoryLogRecordExporter()
    logger_provider = LoggerProvider(shutdown_on_exit=False)
    logger_provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    monkeypatch.setattr(
        observability,
        "otel_event_logger",
        otel_logs.get_logger("agent_framework.test", logger_provider=logger_provider),
    )
    tracer = trace.get_tracer("test")

    with tracer.start_as_current_span("test_span") as span:
        observability._capture_message_events_v1_36(  # type: ignore[reportPrivateUsage]
            provider_name="test_provider",
            messages=[Message(role="user", contents=["Test"])],
        )
        span_context = span.get_span_context()

    (readable_record,) = exporter.get_finished_logs()
    record = readable_record.log_record
    assert record.event_name == "gen_ai.user.message"
    assert record.body == {"content": "Test"}
    record_attributes = record.attributes
    assert record_attributes is not None
    assert dict(record_attributes) == {"gen_ai.system": "test_provider"}
    assert record.trace_id == span_context.trace_id
    assert record.span_id == span_context.span_id


# region Test agent streaming exception


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_streaming_exception(span_exporter: InMemorySpanExporter, enable_sensitive_data):
    """Test agent streaming captures exceptions."""
    from agent_framework import AgentResponseUpdate

    class _FailingStreamingAgent:
        AGENT_PROVIDER_NAME = "test_provider"

        def __init__(self):
            self._id = "failing_stream"
            self._name = "Failing Stream"
            self._description = "A failing streaming agent"
            self._default_options = {}  # type: ignore[var-annotated]

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        def run(self, messages=None, *, stream=False, session=None, **kwargs):
            if stream:
                return self._run_stream_impl(messages=messages, **kwargs)
            return self._run_impl(messages=messages, **kwargs)

        async def _run_impl(self, messages=None, *, session=None, **kwargs):
            return AgentResponse(messages=[])

        def _run_stream_impl(self, messages=None, *, session=None, **kwargs):
            async def _stream():
                yield AgentResponseUpdate(contents=[Content.from_text("Starting")], role="assistant")
                raise RuntimeError("Stream failed")

            return ResponseStream(
                _stream(),
                finalizer=AgentResponse.from_updates,
            )

    class FailingStreamingAgent(AgentTelemetryLayer, _FailingStreamingAgent):  # type: ignore[misc]  # pyrefly: ignore[inconsistent-inheritance]  # ty: ignore[incompatible-method-override]
        pass

    agent = FailingStreamingAgent()

    span_exporter.clear()
    with pytest.raises(RuntimeError, match="Stream failed"):
        stream = agent.run(messages="Hello", stream=True)
        async for _ in stream:
            pass

    # Note: When an exception occurs during streaming iteration, the span
    # may not be properly closed/exported because the result_hook (which
    # closes the span) is not called. This is a known limitation.


# region Test instrumentation when disabled


@pytest.mark.parametrize("enable_instrumentation", [False], indirect=True)
async def test_chat_client_when_disabled(mock_chat_client, span_exporter: InMemorySpanExporter):
    """Test that no spans are created when instrumentation is disabled."""
    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]

    span_exporter.clear()
    response = await client.get_response(messages=messages, options={"model": "Test"})

    assert response is not None
    spans = span_exporter.get_finished_spans()
    # No spans should be created when disabled
    assert len(spans) == 0


@pytest.mark.parametrize("enable_instrumentation", [False], indirect=True)
async def test_chat_client_streaming_when_disabled(mock_chat_client, span_exporter: InMemorySpanExporter):
    """Test streaming creates no spans when instrumentation is disabled."""
    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]

    span_exporter.clear()
    updates = []
    async for update in client.get_response(messages=messages, stream=True, options={"model": "Test"}):
        updates.append(update)

    assert len(updates) == 2  # Still works functionally
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 0


@pytest.mark.parametrize("enable_instrumentation", [False], indirect=True)
async def test_agent_when_disabled(span_exporter: InMemorySpanExporter):
    """Test agent creates no spans when instrumentation is disabled."""

    class _TestAgent:
        AGENT_PROVIDER_NAME = "test"

        def __init__(self):
            self._id = "test"
            self._name = "Test"
            self._description = "Test"
            self._default_options = {}  # type: ignore[var-annotated]

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        async def run(self, messages=None, *, stream: bool = False, session=None, **kwargs):
            if stream:
                return ResponseStream(  # type: ignore[call-arg, misc]
                    self._run_stream(messages=messages, **kwargs),
                    finalizer=lambda x: AgentResponse.from_updates(updates=x),
                )
            return AgentResponse(messages=[])

        async def _run_stream(self, messages=None, *, session=None, **kwargs):
            from agent_framework import AgentResponseUpdate

            yield AgentResponseUpdate(contents=[Content.from_text("test")], role="assistant")

    class TestAgent(AgentTelemetryLayer, _TestAgent):  # type: ignore[misc]  # pyrefly: ignore[inconsistent-inheritance]  # ty: ignore[incompatible-method-override]
        pass

    agent = TestAgent()

    span_exporter.clear()
    await agent.run(messages="Hello")

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 0


@pytest.mark.parametrize("enable_instrumentation", [False], indirect=True)
async def test_agent_streaming_when_disabled(span_exporter: InMemorySpanExporter):
    """Test agent streaming creates no spans when disabled."""
    from agent_framework import AgentResponseUpdate

    class _TestAgent:
        AGENT_PROVIDER_NAME = "test"

        def __init__(self):
            self._id = "test"
            self._name = "Test"
            self._description = "Test"
            self._default_options = {}  # type: ignore[var-annotated]

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        def run(self, messages=None, *, stream=False, session=None, **kwargs):
            if stream:
                return self._run_stream(messages=messages, **kwargs)
            return self._run(messages=messages, **kwargs)

        async def _run(self, messages=None, *, session=None, **kwargs):
            return AgentResponse(messages=[])

        async def _run_stream(self, messages=None, *, session=None, **kwargs):
            yield AgentResponseUpdate(contents=[Content.from_text("test")], role="assistant")

    class TestAgent(AgentTelemetryLayer, _TestAgent):  # type: ignore[misc]  # pyrefly: ignore[inconsistent-inheritance]  # ty: ignore[incompatible-method-override]
        pass

    agent = TestAgent()

    span_exporter.clear()
    updates = []
    async for u in agent.run(messages="Hello", stream=True):
        updates.append(u)

    assert len(updates) == 1
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 0


# region Test _configure_providers


def test_configure_log_export_requires_logging_instrumentation_with_new_sdk(monkeypatch) -> None:
    from agent_framework.observability import ObservabilitySettings

    sdk_logs = _import_otel_logs("opentelemetry.sdk.logs")
    monkeypatch.delattr(sdk_logs, "LoggingHandler", raising=False)
    monkeypatch.setitem(sys.modules, "opentelemetry.instrumentation.logging.handler", None)
    settings = ObservabilitySettings()

    with (
        patch("opentelemetry.trace.set_tracer_provider") as set_tracer,
        patch.object(otel_logs, "set_logger_provider") as set_logger,
        patch("opentelemetry.metrics.set_meter_provider") as set_meter,
        pytest.raises(ModuleNotFoundError, match="Please install `opentelemetry-instrumentation-logging`"),
    ):
        settings._configure_providers([InMemoryLogRecordExporter(), InMemorySpanExporter()])
    set_tracer.assert_not_called()
    set_logger.assert_not_called()
    set_meter.assert_not_called()


@pytest.mark.parametrize("handler_path", ["sdk", "relocated"])
@pytest.mark.parametrize(
    ("body", "args", "formatter", "expected_body"),
    [
        ({"status": "ok"}, (), None, {"status": "ok"}),
        (["ok", 1], (), None, ["ok", 1]),
        (WorkflowRunState.FAILED, (), None, "WorkflowRunState.FAILED"),
        ("status=%s", ("ok",), None, "status=ok"),
        ({"status": "ok"}, (), "formatted: %(message)s", "formatted: {'status': 'ok'}"),
    ],
)
def test_configure_providers_preserves_log_bodies(
    body, args, formatter, expected_body, handler_path, monkeypatch
) -> None:
    from agent_framework.observability import ObservabilitySettings

    sdk_logs = _import_otel_logs("opentelemetry.sdk.logs")
    if handler_path == "relocated":
        pytest.importorskip(
            "opentelemetry.instrumentation.logging.handler", reason="The relocated logging handler is not installed."
        )
        monkeypatch.delattr(sdk_logs, "LoggingHandler", raising=False)
    elif not hasattr(sdk_logs, "LoggingHandler"):
        pytest.skip("This SDK no longer provides a logging handler.")

    exporter = InMemoryLogRecordExporter()
    with (
        patch.object(otel_logs, "set_logger_provider") as set_logger,
        patch("agent_framework.observability.logger.addHandler") as add_handler,
    ):
        ObservabilitySettings()._configure_providers([exporter])

    provider = set_logger.call_args.args[0]
    handler = add_handler.call_args.args[0]
    try:
        if formatter:
            handler.setFormatter(logging.Formatter(formatter))
        handler.handle(
            logging.LogRecord("agent_framework", logging.WARNING, __file__, 1, body, args, None, func="test_function")
        )
        provider.force_flush()
        log_record = exporter.get_finished_logs()[0].log_record
        assert log_record.body == expected_body
        assert log_record.attributes is not None
        assert log_record.attributes["code.file.path"] == __file__
        assert log_record.attributes["code.function.name"] == "test_function"
        assert log_record.attributes["code.line.number"] == 1
    finally:
        handler.close()
        provider.shutdown()


def test_configure_providers_share_agent_framework_resource() -> None:
    """Exported logs, spans, and metrics carry the same marked resource."""
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader, MetricExporter

    from agent_framework.observability import ObservabilitySettings

    span_exporter = InMemorySpanExporter()
    log_exporter = InMemoryLogRecordExporter()
    metric_reader = InMemoryMetricReader()
    metric_exporter = Mock(spec=MetricExporter)
    settings = ObservabilitySettings(
        service_name="foundry-test",
        resource_attributes={"deployment.environment": "test"},
    )

    with (
        patch("opentelemetry.trace.set_tracer_provider") as set_tracer,
        patch.object(otel_logs, "set_logger_provider") as set_logger,
        patch("opentelemetry.metrics.set_meter_provider") as set_meter,
        patch("opentelemetry.sdk.metrics.export.PeriodicExportingMetricReader", return_value=metric_reader),
        patch("agent_framework.observability.logger.addHandler") as add_handler,
    ):
        settings._configure_providers([span_exporter, log_exporter, metric_exporter])

    tracer_provider = set_tracer.call_args.args[0]
    logger_provider = set_logger.call_args.args[0]
    meter_provider = set_meter.call_args.args[0]
    try:
        with tracer_provider.get_tracer("test").start_as_current_span("test"):
            pass
        handler = add_handler.call_args.args[0]
        handler.handle(logging.LogRecord("agent_framework", logging.WARNING, __file__, 1, "test log", (), None))
        meter_provider.get_meter("test").create_counter("test_counter").add(1)
        tracer_provider.force_flush()
        logger_provider.force_flush()

        assert log_exporter.get_finished_logs()[0].log_record.body == "test log"
        metrics_data = metric_reader.get_metrics_data()
        assert metrics_data is not None
        resources = [
            span_exporter.get_finished_spans()[0].resource,
            log_exporter.get_finished_logs()[0].resource,
            metrics_data.resource_metrics[0].resource,
        ]
        for resource in resources:
            assert resource is resources[0]
            assert resource.attributes["microsoft.agent-framework"] == "True"
            assert resource.attributes["service.name"] == "foundry-test"
            assert resource.attributes["deployment.environment"] == "test"
    finally:
        tracer_provider.shutdown()
        logger_provider.shutdown()
        meter_provider.shutdown()


def test_configure_providers_with_span_exporters(monkeypatch):
    """Test _configure_providers correctly handles span exporters."""
    from unittest.mock import Mock, patch

    from opentelemetry.sdk.trace.export import SpanExporter

    from agent_framework.observability import ObservabilitySettings

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "true")
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    settings = ObservabilitySettings()

    # Create mock span exporter
    mock_span_exporter = Mock(spec=SpanExporter)

    with patch("opentelemetry.trace.set_tracer_provider") as mock_set_tracer:
        settings._configure_providers([mock_span_exporter])

    mock_set_tracer.assert_called_once()


# region Test histograms


def test_get_duration_histogram():
    """Test _get_duration_histogram creates histogram."""
    from agent_framework.observability import _get_duration_histogram

    histogram = _get_duration_histogram()
    assert histogram is not None


def test_get_token_usage_histogram():
    """Test _get_token_usage_histogram creates histogram."""
    from agent_framework.observability import _get_token_usage_histogram

    histogram = _get_token_usage_histogram()
    assert histogram is not None


# region Test capture_exception


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
def test_capture_exception(span_exporter: InMemorySpanExporter, enable_sensitive_data: bool) -> None:
    """Test capture_exception adds exception info to span."""
    from time import time_ns

    from opentelemetry.trace import StatusCode

    from agent_framework.observability import capture_exception, get_tracer

    private_error_detail = "founder-secret-token"
    span_exporter.clear()
    tracer = get_tracer()

    with tracer.start_as_current_span("test_span") as span:
        exception = ValueError(f"Test error: {private_error_detail}")
        capture_exception(span=span, exception=exception, timestamp=time_ns())

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    exported_span = spans[0]
    assert exported_span.status.status_code == StatusCode.ERROR
    assert exported_span.attributes is not None
    assert exported_span.attributes[OtelAttr.ERROR_TYPE] == "ValueError"
    assert (private_error_detail in (exported_span.status.description or "")) is enable_sensitive_data
    exception_events = [event for event in exported_span.events if event.name == "exception"]
    assert bool(exception_events) is enable_sensitive_data
    if enable_sensitive_data:
        exception_attributes = exception_events[0].attributes
        assert exception_attributes is not None
        assert private_error_detail in str(exception_attributes.get("exception.message"))


# region Test _get_span


def test_get_span_creates_span(span_exporter: InMemorySpanExporter):
    """Test _get_span creates a span with correct attributes."""
    from agent_framework.observability import OtelAttr, _get_span

    span_exporter.clear()
    attributes = {
        OtelAttr.OPERATION: "test_operation",
        OtelAttr.TOOL_NAME: "test_tool",
    }

    with _get_span(attributes=attributes, span_name_attribute=OtelAttr.TOOL_NAME):  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        pass

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert "test_tool" in spans[0].name


# region Test _get_span_attributes


def test_get_span_attributes():
    """Test _get_span_attributes creates correct attribute dict."""
    from agent_framework.observability import OtelAttr, _get_span_attributes

    attrs = _get_span_attributes(
        operation_name="chat",
        provider_name="openai",
        model="gpt-4",
        service_url="https://api.openai.com",
    )

    assert attrs[OtelAttr.OPERATION] == "chat"
    assert OtelAttr.ADDRESS in attrs


def test_get_span_attributes_with_agent_info():
    """Test _get_span_attributes with agent-specific info."""
    from agent_framework.observability import OtelAttr, _get_span_attributes

    attrs = _get_span_attributes(
        operation_name="invoke_agent",
        provider_name="test",
        agent_id="agent_1",
        agent_name="Test Agent",
        agent_description="A test agent",
        thread_id="thread_123",
    )

    assert attrs[OtelAttr.AGENT_ID] == "agent_1"
    assert attrs[OtelAttr.AGENT_NAME] == "Test Agent"
    assert attrs[OtelAttr.AGENT_DESCRIPTION] == "A test agent"


def test_get_span_attributes_emits_otel_tool_definitions() -> None:
    """``tools`` are serialized to OTel GenAI tool definitions on the span."""
    import json as _json

    from agent_framework import tool
    from agent_framework.observability import OtelAttr, _get_span_attributes

    @tool(name="echo", description="Echo input")
    def echo(value: str) -> str:
        return value

    attrs = _get_span_attributes(
        operation_name="chat",
        provider_name="openai",
        model="gpt-4",
        service_url="https://api.openai.com",
        tools=[
            echo,
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Lookup by id",
                    "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
                },
            },
            {"type": "web_search", "name": "web_search"},
        ],
    )

    assert OtelAttr.TOOL_DEFINITIONS in attrs
    definitions = _json.loads(attrs[OtelAttr.TOOL_DEFINITIONS])
    assert definitions == [
        {
            "type": "function",
            "name": "echo",
            "description": "Echo input",
            "parameters": echo.parameters(),
        },
        {
            "type": "function",
            "name": "lookup",
            "description": "Lookup by id",
            "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
        },
        {"type": "web_search", "name": "web_search"},
    ]


def test_get_span_attributes_omits_tool_definitions_when_unparseable() -> None:
    """When no tool can be converted, the tool definitions attribute is omitted."""
    from agent_framework.observability import OtelAttr, _get_span_attributes

    attrs = _get_span_attributes(
        operation_name="chat",
        provider_name="openai",
        model="gpt-4",
        service_url="https://api.openai.com",
        tools=[{"kind": "not_an_otel_tool"}],
    )

    assert OtelAttr.TOOL_DEFINITIONS not in attrs


def test_get_span_attributes_skips_and_names_unserializable_tool(caplog: pytest.LogCaptureFixture) -> None:
    """A tool whose definition isn't JSON-serializable is skipped by name; others survive."""
    import json as _json

    from agent_framework.observability import OtelAttr, _get_span_attributes

    class _Unserializable:
        pass

    with caplog.at_level("WARNING", logger="agent_framework"):
        attrs = _get_span_attributes(
            operation_name="chat",
            provider_name="openai",
            model="gpt-4",
            tools=[
                {"type": "web_search", "name": "good_tool"},
                {"type": "code_interpreter", "name": "bad_tool", "parameters": _Unserializable()},
            ],
        )

    # Serialization must not raise; the serializable tool is still captured and the bad one dropped.
    definitions = _json.loads(attrs[OtelAttr.TOOL_DEFINITIONS])
    assert definitions == [{"type": "web_search", "name": "good_tool"}]
    # The warning names the offending tool so customers can identify it.
    assert any("bad_tool" in record.getMessage() for record in caplog.records)


def test_get_span_attributes_omits_tool_definitions_when_all_unserializable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When every tool definition fails to serialize, the attribute is omitted (no raise)."""
    from agent_framework.observability import OtelAttr, _get_span_attributes

    class _Unserializable:
        pass

    with caplog.at_level("WARNING", logger="agent_framework"):
        attrs = _get_span_attributes(
            operation_name="chat",
            provider_name="openai",
            tools=[{"type": "code_interpreter", "name": "bad_tool", "parameters": _Unserializable()}],
        )

    assert OtelAttr.TOOL_DEFINITIONS not in attrs
    assert any("bad_tool" in record.getMessage() for record in caplog.records)


def test_build_tool_otel_definition_supports_pydantic_tool_models() -> None:
    """Pydantic-based tool specs are reshaped into the OTel GenAI tool-definition shape."""
    from pydantic import BaseModel

    from agent_framework.observability import _build_tool_otel_definition

    class ProviderTool(BaseModel):
        type: str
        name: str
        enabled: bool = True
        note: str | None = None

    result = _build_tool_otel_definition(ProviderTool(type="web_search", name="web_search"))

    # Only OTel-relevant fields are kept; extras such as ``enabled`` are dropped.
    assert result == {"type": "web_search", "name": "web_search"}


def test_serialize_tool_definitions_returns_none_for_empty_input() -> None:
    """``_serialize_tool_definitions`` returns None when no tools are supplied."""
    from agent_framework.observability import _serialize_tool_definitions

    assert _serialize_tool_definitions(None) is None
    assert _serialize_tool_definitions([]) is None


def test_build_tool_otel_definition_function_tool_uses_otel_function_definition() -> None:
    """``FunctionTool`` instances are emitted as flat OTel FunctionToolDefinition dicts."""
    from agent_framework import tool
    from agent_framework.observability import _build_tool_otel_definition

    @tool(name="add", description="Add two numbers")
    def add(x: int, y: int) -> int:
        return x + y

    definition = _build_tool_otel_definition(add)

    assert definition is not None
    assert definition["type"] == "function"
    assert definition["name"] == "add"
    assert definition["description"] == "Add two numbers"
    assert definition["parameters"]["type"] == "object"
    assert set(definition["parameters"]["required"]) == {"x", "y"}
    # The legacy OpenAI Chat Completions ``function`` wrapper is not part of the OTel shape.
    assert "function" not in definition


def test_build_tool_otel_definition_flattens_openai_chat_completions_function_spec() -> None:
    """OpenAI Chat Completions nested ``function`` spec is flattened to the OTel shape."""
    from agent_framework.observability import _build_tool_otel_definition

    openai_spec = {
        "type": "function",
        "function": {
            "name": "lookup_user",
            "description": "Look up a user by id",
            "parameters": {
                "type": "object",
                "properties": {"user_id": {"type": "string"}},
                "required": ["user_id"],
            },
            "strict": True,
        },
    }

    result = _build_tool_otel_definition(openai_spec)

    # Only OTel-relevant fields are kept; extras such as ``strict`` are dropped.
    assert result == {
        "type": "function",
        "name": "lookup_user",
        "description": "Look up a user by id",
        "parameters": {
            "type": "object",
            "properties": {"user_id": {"type": "string"}},
            "required": ["user_id"],
        },
    }


def test_build_tool_otel_definition_keeps_only_relevant_fields_for_hosted_tool_dicts() -> None:
    """Hosted-tool dicts keep only OTel-relevant fields; extras are dropped."""
    from agent_framework.observability import _build_tool_otel_definition

    result = _build_tool_otel_definition({"type": "web_search", "name": "web_search", "max_results": 5})

    assert result == {"type": "web_search", "name": "web_search"}


def test_build_tool_otel_definition_falls_back_to_type_when_name_missing() -> None:
    """Hosted-tool dicts without ``name`` fall back to the ``type`` value."""
    from agent_framework.observability import _build_tool_otel_definition

    result = _build_tool_otel_definition({"type": "code_interpreter"})

    assert result == {"type": "code_interpreter", "name": "code_interpreter"}


def test_build_tool_otel_definition_omits_secrets_from_mcp_tool_spec() -> None:
    """Generic MCP tool specs keep only relevant fields; secrets/extras are dropped."""
    from agent_framework.observability import _build_tool_otel_definition

    mcp_spec = {
        "type": "mcp",
        "name": "github_mcp",
        "description": "GitHub MCP server",
        "server_url": "https://mcp.example.com",
        "authorization": "super-secret-oauth-token",
        "headers": {"Authorization": "Bearer super-secret-oauth-token"},
    }

    result = _build_tool_otel_definition(mcp_spec)

    # Only type/name/description are kept; server_url and secrets are dropped.
    assert result == {"type": "mcp", "name": "github_mcp", "description": "GitHub MCP server"}


def test_build_tool_otel_definition_omits_secrets_from_mcp_tool_mapping() -> None:
    """MCP tool objects exposing a mapping (e.g. Azure SDK models) also drop secrets/extras."""
    from collections.abc import Mapping

    from agent_framework.observability import _build_tool_otel_definition

    class _AzureLikeMcpTool(Mapping):  # type: ignore[type-arg]
        """Minimal stand-in for an Azure SDK ``MCPTool`` model with an ``as_dict``."""

        def __init__(self) -> None:
            self._data = {
                "type": "mcp",
                "name": "azure_mcp",
                "server_label": "azure_mcp",
                "authorization": "super-secret-oauth-token",
                "headers": {"Authorization": "Bearer super-secret-oauth-token"},
            }

        def as_dict(self) -> dict[str, Any]:
            return dict(self._data)

        def __getitem__(self, key: str) -> Any:
            return self._data[key]

        def __iter__(self):  # type: ignore[no-untyped-def]
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    result = _build_tool_otel_definition(_AzureLikeMcpTool())

    # Only type/name are kept; server_label and secrets are dropped.
    assert result == {"type": "mcp", "name": "azure_mcp"}


def test_build_tool_otel_definition_warns_when_type_missing(caplog: pytest.LogCaptureFixture) -> None:
    """Tools without an extractable ``type`` are skipped with a warning."""
    from agent_framework.observability import _build_tool_otel_definition

    with caplog.at_level("WARNING", logger="agent_framework"):
        result = _build_tool_otel_definition({"kind": "not_an_otel_tool"})

    assert result is None
    assert any("missing 'type'" in rec.message for rec in caplog.records)


def test_build_tool_otel_definition_warns_for_unknown_tool_object(caplog: pytest.LogCaptureFixture) -> None:
    """Tools that are neither callable, mapping, BaseModel, nor known type are skipped."""
    from agent_framework.observability import _build_tool_otel_definition

    class _Opaque:
        pass

    with caplog.at_level("WARNING", logger="agent_framework"):
        result = _build_tool_otel_definition(_Opaque())

    assert result is None
    assert any("OpenTelemetry tool definition" in rec.message for rec in caplog.records)


def test_tool_to_otel_json_caches_per_tool_object() -> None:
    """Serializing the same tool object twice reuses the cached OTel JSON fragment."""
    from agent_framework import tool
    from agent_framework.observability import _TOOL_OTEL_JSON_CACHE, _build_tool_otel_json, _tool_to_otel_json

    @tool(name="add", description="Add two numbers")
    def add(x: int, y: int) -> int:
        return x + y

    first = _tool_to_otel_json(add)
    second = _tool_to_otel_json(add)

    # The encoded fragment is cached under the tool object and reused as-is.
    assert first == second
    assert add in _TOOL_OTEL_JSON_CACHE
    assert _TOOL_OTEL_JSON_CACHE[add] == first
    # A fresh (uncached) build produces an equal fragment.
    assert _build_tool_otel_json(add) == first


def test_tool_to_otel_json_skips_cache_for_unhashable_specs() -> None:
    """Plain-dict tool specs are serialized without raising despite being uncacheable."""
    import json

    from agent_framework.observability import _tool_to_otel_json

    spec = {"type": "web_search", "name": "web_search"}

    fragment = _tool_to_otel_json(spec)
    assert fragment is not None
    assert json.loads(fragment) == {"type": "web_search", "name": "web_search"}


def test_tool_to_otel_json_caches_none_for_unparseable_weakrefable_tool() -> None:
    """A weak-referenceable tool that can't be represented caches ``None`` and reuses it.

    Exercises the ``_CACHE_MISS`` sentinel: a cached ``None`` (an unparseable but
    weak-referenceable tool) must be distinguished from a cache miss so the fragment is
    not rebuilt on subsequent calls.
    """
    from unittest.mock import patch

    from agent_framework import observability
    from agent_framework.observability import _CACHE_MISS, _TOOL_OTEL_JSON_CACHE, _tool_to_otel_json

    class _Opaque:
        """Not callable, mapping, BaseModel, or a known tool type — cannot be represented."""

    opaque = _Opaque()

    with patch.object(observability, "_build_tool_otel_json", wraps=observability._build_tool_otel_json) as build_spy:
        first = _tool_to_otel_json(opaque)
        second = _tool_to_otel_json(opaque)

    assert first is None
    assert second is None
    # The unparseable-but-weak-referenceable tool is cached as ``None`` ...
    assert opaque in _TOOL_OTEL_JSON_CACHE
    assert _TOOL_OTEL_JSON_CACHE[opaque] is None
    # ... and the sentinel distinguishes that cached ``None`` from a cache miss, so the
    # fragment is built only once (the second call is served from the cache).
    assert _TOOL_OTEL_JSON_CACHE.get(opaque, _CACHE_MISS) is None
    assert build_spy.call_count == 1


def test_build_tool_otel_definition_supports_serialization_protocol_tool() -> None:
    """Tools satisfying ``SerializationProtocol`` (duck-typed to_dict/from_dict) are reshaped via to_dict()."""
    from collections.abc import MutableMapping

    from agent_framework._serialization import SerializationMixin, SerializationProtocol
    from agent_framework.observability import _build_tool_otel_definition

    class _ProtocolTool:
        """Satisfies SerializationProtocol without subclassing SerializationMixin or BaseModel."""

        def to_dict(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "type": "web_search",
                "name": "protocol_search",
                "description": "Search the web",
                "secret": "should-be-dropped",
            }

        @classmethod
        def from_dict(cls, value: MutableMapping[str, Any], /, **kwargs: Any) -> Self:
            return cls()

    tool_item = _ProtocolTool()
    # The tool matches the protocol via duck typing but is not a SerializationMixin subclass.
    assert isinstance(tool_item, SerializationProtocol)
    assert not isinstance(tool_item, SerializationMixin)

    result = _build_tool_otel_definition(tool_item)

    # Only OTel-relevant fields are kept; extras such as ``secret`` are dropped.
    assert result == {"type": "web_search", "name": "protocol_search", "description": "Search the web"}


# region Test _capture_response


def test_capture_response(span_exporter: InMemorySpanExporter):
    """Test _capture_response sets span attributes and records to histograms."""
    from agent_framework.observability import OtelAttr, _capture_response, get_tracer

    span_exporter.clear()
    tracer = get_tracer()

    # Create real histograms
    from agent_framework.observability import _get_duration_histogram, _get_token_usage_histogram

    token_histogram = _get_token_usage_histogram()
    duration_histogram = _get_duration_histogram()

    attrs = {
        "gen_ai.request.model": "test-model",
        OtelAttr.INPUT_TOKENS: 100,
        OtelAttr.OUTPUT_TOKENS: 50,
    }

    with tracer.start_as_current_span("test_span") as span:
        _capture_response(
            span=span,
            attributes=attrs,
            token_usage_histogram=token_histogram,
            operation_duration_histogram=duration_histogram,
        )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    # Verify attributes were set on the span
    assert spans[0].attributes.get(OtelAttr.INPUT_TOKENS) == 100  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert spans[0].attributes.get(OtelAttr.OUTPUT_TOKENS) == 50  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]


def test_capture_response_records_zero_token_usage():
    """Test _capture_response records zero-valued token usage."""
    from agent_framework.observability import OtelAttr, _capture_response

    span = Mock()
    token_histogram = Mock()
    attrs: dict[str, Any] = {
        OtelAttr.INPUT_TOKENS: 0,
        OtelAttr.OUTPUT_TOKENS: 0,
    }

    _capture_response(span=span, attributes=attrs, token_usage_histogram=token_histogram)

    span.set_attributes.assert_called_once_with(attrs)
    assert token_histogram.record.call_count == 2


async def test_layer_ordering_span_sequence_with_function_calling(span_exporter: InMemorySpanExporter):
    """Test that with correct layer ordering, spans appear in the expected sequence.

    When using the correct layer ordering (FunctionInvocationLayer, ChatMiddlewareLayer,
    ChatTelemetryLayer, BaseChatClient), the spans should appear in this order:
    1. First 'chat' span (initial LLM call that returns function call)
    2. 'execute_tool' span (function invocation)
    3. Second 'chat' span (follow-up LLM call with function result)

    This validates that telemetry is correctly applied inside the function calling loop,
    so each LLM call gets its own span.
    """
    from agent_framework import Content
    from agent_framework._middleware import ChatMiddlewareLayer
    from agent_framework._tools import FunctionInvocationLayer

    @tool(name="get_weather", description="Get the weather for a location")
    def get_weather(location: str) -> str:
        return f"The weather in {location} is sunny."

    # Correct layer ordering: FunctionInvocationLayer BEFORE ChatMiddlewareLayer BEFORE ChatTelemetryLayer
    # This ensures each inner LLM call traverses chat middleware and still gets its own telemetry span
    class MockChatClientWithLayers(
        FunctionInvocationLayer,
        ChatMiddlewareLayer,
        ChatTelemetryLayer,
        BaseChatClient,
    ):
        OTEL_PROVIDER_NAME = "test_provider"

        def __init__(self):
            super().__init__()
            self.call_count = 0
            self.model = "test-model"

        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _get() -> ChatResponse:
                self.call_count += 1
                if self.call_count == 1:
                    return ChatResponse(
                        messages=[
                            Message(
                                role="assistant",
                                contents=[
                                    Content.from_function_call(
                                        call_id="call_123",
                                        name="get_weather",
                                        arguments='{"location": "Seattle"}',
                                    )
                                ],
                            )
                        ],
                    )
                return ChatResponse(
                    messages=[Message(role="assistant", contents=["The weather in Seattle is sunny!"])],
                )

            return _get()

    client = MockChatClientWithLayers()
    span_exporter.clear()

    response = await client.get_response(
        messages=[Message(role="user", contents=["What's the weather in Seattle?"])],
        options={"tools": [get_weather], "tool_choice": "auto"},
    )

    assert response is not None
    assert client.call_count == 2, f"Expected 2 inner LLM calls, got {client.call_count}"

    spans = span_exporter.get_finished_spans()

    assert len(spans) == 3, f"Expected 3 spans (chat, execute_tool, chat), got {len(spans)}: {[s.name for s in spans]}"

    # Sort spans by start time to get the logical order
    sorted_spans = sorted(spans, key=lambda s: s.start_time or 0)

    # First span: initial chat (LLM call that returns function call request)
    assert sorted_spans[0].name.startswith("chat"), f"First span should be 'chat', got '{sorted_spans[0].name}'"

    # Second span: execute_tool (function invocation)
    assert sorted_spans[1].name.startswith("execute_tool"), (
        f"Second span should be 'execute_tool', got '{sorted_spans[1].name}'"
    )
    assert sorted_spans[1].attributes.get(OtelAttr.TOOL_NAME) == "get_weather"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert sorted_spans[1].attributes.get(OtelAttr.OPERATION.value) == OtelAttr.TOOL_EXECUTION_OPERATION  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]

    # Third span: second chat (LLM call with function result)
    assert sorted_spans[2].name.startswith("chat"), f"Third span should be 'chat', got '{sorted_spans[2].name}'"


@pytest.mark.parametrize("stream", [False, True])
async def test_agent_and_chat_spans_do_not_duplicate_response_telemetry(
    span_exporter: InMemorySpanExporter, stream: bool
):
    """The inner chat span owns response-id; usage is aggregated on the agent span."""

    class NestedTelemetryChatClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            if stream:

                async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                    yield ChatResponseUpdate(contents=[Content.from_text("Nested")], role="assistant")
                    yield ChatResponseUpdate(contents=[Content.from_text(" response")], role="assistant")

                def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                    return ChatResponse(
                        messages=[Message(role="assistant", contents=["Nested response"])],
                        response_id="nested_resp_123",
                        usage_details=UsageDetails(input_token_count=11, output_token_count=22),
                        finish_reason="stop",
                    )

                return ResponseStream(_stream(), finalizer=_finalize)

            async def _get() -> ChatResponse:
                return ChatResponse(
                    messages=[Message(role="assistant", contents=["Nested response"])],
                    response_id="nested_resp_123",
                    usage_details=UsageDetails(input_token_count=11, output_token_count=22),
                    finish_reason="stop",
                )

            return _get()

    agent = Agent[ChatOptions](
        client=NestedTelemetryChatClient(),  # ty: ignore[invalid-argument-type]
        id="nested_agent_id",
        name="nested_agent",
        description="Nested telemetry agent",
        default_options={"model": "NestedModel"},
    )

    span_exporter.clear()

    if stream:
        result_stream = agent.run("Test message", stream=True)
        async for _ in result_stream:
            pass
        response = await result_stream.get_final_response()
    else:
        response = await agent.run("Test message")

    assert response is not None

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 2

    span_by_operation = {span.attributes[OtelAttr.OPERATION.value]: span for span in spans}  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    agent_span = span_by_operation[OtelAttr.AGENT_INVOKE_OPERATION]
    chat_span = span_by_operation[OtelAttr.CHAT_COMPLETION_OPERATION]

    assert chat_span.attributes[OtelAttr.RESPONSE_ID] == "nested_resp_123"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert chat_span.attributes[OtelAttr.INPUT_TOKENS] == 11  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert chat_span.attributes[OtelAttr.OUTPUT_TOKENS] == 22  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]

    assert OtelAttr.RESPONSE_ID not in agent_span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    # The agent span carries the aggregated usage from all inner chat completions
    assert agent_span.attributes[OtelAttr.INPUT_TOKENS] == 11  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert agent_span.attributes[OtelAttr.OUTPUT_TOKENS] == 22  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


# region Test non-ASCII character handling in JSON serialization


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_capture_messages_preserves_non_ascii_characters(mock_chat_client, span_exporter: InMemorySpanExporter):
    """Test that non-ASCII characters (e.g., Japanese) are preserved in span attributes."""
    import json

    japanese_text = "こんにちは世界"  # "Hello World" in Japanese

    class ClientWithJapanese(mock_chat_client):
        async def _inner_get_response(self, *, messages, options, **kwargs):
            return ChatResponse(
                messages=[Message(role="assistant", contents=[japanese_text])],
                usage_details=UsageDetails(input_token_count=5, output_token_count=10),
            )

    client = ClientWithJapanese()
    messages = [Message(role="user", contents=[japanese_text])]

    span_exporter.clear()
    response = await client.get_response(messages=messages, options={"model": "Test"})

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify input messages preserve Japanese characters
    input_messages_json = span.attributes[OtelAttr.INPUT_MESSAGES]  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert japanese_text in input_messages_json  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    # Ensure it's not escaped to Unicode
    assert "\\u" not in input_messages_json  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]

    # Verify output messages preserve Japanese characters
    output_messages_json = span.attributes[OtelAttr.OUTPUT_MESSAGES]  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert japanese_text in output_messages_json  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "\\u" not in output_messages_json  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]

    # Verify JSON is valid and contains the text
    input_messages = json.loads(input_messages_json)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert input_messages[0]["parts"][0]["content"] == japanese_text
    output_messages = json.loads(output_messages_json)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert output_messages[0]["parts"][0]["content"] == japanese_text


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_system_instructions_preserves_non_ascii_characters(span_exporter: InMemorySpanExporter):
    """Test that non-ASCII characters are preserved in system instructions span attribute."""
    import json

    from opentelemetry import trace

    chinese_text = "你好世界"  # "Hello World" in Chinese

    tracer = trace.get_tracer("test")
    span_exporter.clear()

    with tracer.start_as_current_span("test_span") as span:
        _capture_message_span_attributes_latest_experimental(
            span=span,
            messages=[Message(role="user", contents=["Test"])],
            system_instructions=chinese_text,
        )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]  # type: ignore[assignment]

    # Verify system instructions preserve Chinese characters
    system_instructions_json = span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS]  # type: ignore[attr-defined]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert isinstance(system_instructions_json, str)
    assert chinese_text in system_instructions_json
    assert "\\u" not in system_instructions_json

    # Verify JSON is valid and contains the text
    system_instructions = json.loads(system_instructions_json)
    assert system_instructions[0]["content"] == chinese_text

    input_messages = json.loads(span.attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[attr-defined]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert [msg.get("role") for msg in input_messages] == ["user"]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
def test_capture_messages_with_prepared_request_info_function_call_arguments(span_exporter: InMemorySpanExporter):
    """Test _capture_messages handles request-info function-call arguments prepared at Content creation."""
    import dataclasses
    import json

    from opentelemetry import trace

    @dataclasses.dataclass
    class HandoffRequest:
        target_agent: str
        reason: str

    arguments = {
        "request_id": "call_dc",
        "data": make_json_safe(HandoffRequest(target_agent="helper", reason="overflow")),
    }
    msg = Message(
        role="assistant",
        contents=[
            Content(
                type="function_call",
                call_id="call_dc",
                name="request_info",
                arguments=arguments,
            )
        ],
    )
    span_exporter.clear()
    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("test_span") as span:
        _capture_message_span_attributes_latest_experimental(span=span, messages=[msg])

    spans = span_exporter.get_finished_spans()
    span = spans[0]  # type: ignore[assignment]
    input_messages = json.loads(span.attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[attr-defined]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    tool_part = input_messages[0]["parts"][0]
    assert tool_part["type"] == "tool_call"
    assert tool_part["arguments"]["data"] == {"target_agent": "helper", "reason": "overflow"}


def test_capture_messages_emits_framework_instructions_separately_from_history(
    span_exporter: InMemorySpanExporter,
):
    """Test separate framework instructions use their own baseline event and experimental span attribute."""
    import json

    from opentelemetry import trace

    tracer = trace.get_tracer("test")
    span_exporter.clear()

    with (
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
        tracer.start_as_current_span("test_span") as span,
    ):
        _capture_message_events_v1_36(
            provider_name="test_provider",
            messages=[Message(role="user", contents=["Test"])],
            system_instructions="Framework system instruction",
        )
        _capture_message_span_attributes_latest_experimental(
            span=span,
            messages=[Message(role="user", contents=["Test"])],
            system_instructions="Framework system instruction",
        )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    input_messages = json.loads(spans[0].attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert [msg.get("role") for msg in input_messages] == ["user"]

    assert [call.kwargs["event_name"] for call in mock_emit.call_args_list] == [
        "gen_ai.system.message",
        "gen_ai.user.message",
    ]
    assert [call.kwargs["body"] for call in mock_emit.call_args_list] == [
        {"content": "Framework system instruction"},
        {"content": "Test"},
    ]


def test_capture_messages_preserves_framework_instructions_and_system_history(
    span_exporter: InMemorySpanExporter,
):
    """Test baseline events preserve separate instructions and original system history."""
    import json

    from opentelemetry import trace

    tracer = trace.get_tracer("test")
    span_exporter.clear()

    with (
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
        tracer.start_as_current_span("test_span") as span,
    ):
        _capture_message_events_v1_36(
            provider_name="test_provider",
            messages=[
                Message(role="system", contents=["Original system message"]),
                Message(role="user", contents=["Test"]),
            ],
            system_instructions="Framework system instruction",
        )
        _capture_message_span_attributes_latest_experimental(
            span=span,
            messages=[
                Message(role="system", contents=["Original system message"]),
                Message(role="user", contents=["Test"]),
            ],
            system_instructions="Framework system instruction",
        )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    input_messages = json.loads(spans[0].attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert [msg.get("role") for msg in input_messages] == ["system", "user"]

    assert [call.kwargs["event_name"] for call in mock_emit.call_args_list] == [
        "gen_ai.system.message",
        "gen_ai.system.message",
        "gen_ai.user.message",
    ]
    assert [call.kwargs["body"] for call in mock_emit.call_args_list] == [
        {"content": "Framework system instruction"},
        {"content": "Original system message"},
        {"content": "Test"},
    ]


def test_capture_messages_reads_time_once_then_steps_per_event():
    """Test the timestamp is read once, then stepped by a fixed amount for each subsequent event."""
    from agent_framework.observability import MESSAGE_EVENT_TIMESTAMP_STEP_NS

    with (
        patch("agent_framework.observability.time_ns", return_value=1_000) as mock_time_ns,
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
    ):
        _capture_message_events_v1_36(
            provider_name="test_provider",
            messages=[Message(role="user", contents=["Test"])],
            system_instructions="Framework system instruction",
        )

    mock_time_ns.assert_called_once()
    assert [call.kwargs["timestamp"] for call in mock_emit.call_args_list] == [
        1_000,
        1_000 + MESSAGE_EVENT_TIMESTAMP_STEP_NS,
    ]


def test_capture_messages_stepped_timestamps_preserve_order_when_clock_collapses():
    """Test the stepped timestamps stay strictly increasing even when the clock reads a single value."""
    with (
        patch("agent_framework.observability.time_ns", return_value=1_000),
        patch("agent_framework.observability.otel_event_logger.emit") as mock_emit,
    ):
        _capture_message_events_v1_36(
            provider_name="test_provider",
            messages=[
                Message(role="user", contents=["First"]),
                Message(role="user", contents=["Second"]),
                Message(role="user", contents=["Third"]),
            ],
            system_instructions="Framework system instruction",
        )

    timestamps = [call.kwargs["timestamp"] for call in mock_emit.call_args_list]
    assert timestamps == sorted(set(timestamps))
    assert len(timestamps) == 4


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_tool_arguments_preserves_non_ascii_characters(span_exporter: InMemorySpanExporter):
    """Test that non-ASCII characters are preserved in tool arguments span attribute."""
    import json

    korean_text = "안녕하세요"  # "Hello" in Korean

    @tool
    def greet(message: str) -> str:
        """Greet with a message."""
        return f"Greeted: {message}"

    span_exporter.clear()
    await greet.invoke(message=korean_text)

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify tool arguments preserve Korean characters
    tool_arguments_json = span.attributes[OtelAttr.TOOL_ARGUMENTS]  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert korean_text in tool_arguments_json  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "\\u" not in tool_arguments_json  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]

    # Verify JSON is valid and contains the text
    tool_arguments = json.loads(tool_arguments_json)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert tool_arguments["message"] == korean_text


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_tool_result_preserves_non_ascii_characters(span_exporter: InMemorySpanExporter):
    """Test that non-ASCII characters are preserved in tool result span attribute."""
    arabic_text = "مرحبا بالعالم"  # "Hello World" in Arabic

    @tool
    def echo(text: str) -> str:
        """Echo the text back."""
        return text

    span_exporter.clear()
    result = await echo.invoke(text=arabic_text)

    assert isinstance(result, list)
    assert result[0].text == arabic_text
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify tool result preserves Arabic characters
    tool_result = span.attributes[OtelAttr.TOOL_RESULT]  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert arabic_text in tool_result  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_tool_arguments_pydantic_preserves_non_ascii_characters(
    span_exporter: InMemorySpanExporter,
) -> None:
    """Test that non-ASCII characters are preserved in tool arguments when using a Pydantic model."""
    import json

    from pydantic import BaseModel

    japanese_text = "こんにちは"  # "Hello" in Japanese

    class Greeting(BaseModel):
        message: str

    @tool
    def greet_with_model(greeting: Greeting) -> str:
        """Greet with a message contained in a Pydantic model."""
        # When invoked via the tool's input_model, greeting is passed as a dict
        if isinstance(greeting, dict):
            return f"Greeted: {greeting['message']}"
        return f"Greeted: {greeting.message}"

    span_exporter.clear()
    # Use the tool's input_model to properly pass the Pydantic model argument
    input_model = greet_with_model.input_model
    await greet_with_model.invoke(arguments=input_model(greeting=Greeting(message=japanese_text)))  # type: ignore[misc, operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Verify tool arguments preserve Japanese characters
    tool_arguments_json = span.attributes[OtelAttr.TOOL_ARGUMENTS]  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert japanese_text in tool_arguments_json  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "\\u" not in tool_arguments_json  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]

    # Verify JSON is valid and contains the text
    tool_arguments = json.loads(tool_arguments_json)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert tool_arguments["greeting"]["message"] == japanese_text


# region Test merged options for instructions


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_instructions_from_default_options(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that instructions from default_options are captured in agent telemetry."""
    import json

    agent = mock_chat_agent()
    agent.default_options = {"model": "TestModel", "instructions": "Default system instructions."}

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    response = await agent.run(messages)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Instructions from default_options should be captured
    assert OtelAttr.SYSTEM_INSTRUCTIONS in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert len(system_instructions) == 1
    assert system_instructions[0]["content"] == "Default system instructions."

    input_messages = json.loads(span.attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert [msg.get("role") for msg in input_messages] == ["user"]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_instructions_preserve_system_messages_in_history(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test agent spans keep chat-history system messages separate from framework instructions."""
    import json

    agent = mock_chat_agent()
    agent.default_options = {"model": "TestModel", "instructions": "Default system instructions."}

    messages = [
        Message(role="system", contents=["Original system message"]),
        Message(role="user", contents=["Test message"]),
    ]
    span_exporter.clear()
    response = await agent.run(messages)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert system_instructions == [{"type": "text", "content": "Default system instructions."}]

    input_messages = json.loads(span.attributes[OtelAttr.INPUT_MESSAGES])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert [msg.get("role") for msg in input_messages] == ["system", "user"]
    assert input_messages[0]["parts"][0]["content"] == "Original system message"
    assert input_messages[1]["parts"][0]["content"] == "Test message"


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_instructions_from_options_override(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that instructions from options are captured when no default_options instructions exist."""
    import json

    agent = mock_chat_agent()
    agent.default_options = {"model": "TestModel"}  # No default instructions

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    response = await agent.run(messages, options={"instructions": "Override instructions."})

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    assert OtelAttr.SYSTEM_INSTRUCTIONS in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert len(system_instructions) == 1
    assert system_instructions[0]["content"] == "Override instructions."


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_instructions_merged_from_default_and_options(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that instructions from both default_options and options are merged (concatenated)."""
    import json

    agent = mock_chat_agent()
    agent.default_options = {"model": "TestModel", "instructions": "Default instructions."}

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    response = await agent.run(messages, options={"instructions": "Additional instructions."})

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    # Merged instructions should contain both default and override, concatenated with newline
    assert OtelAttr.SYSTEM_INSTRUCTIONS in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert len(system_instructions) == 1
    assert "Default instructions." in system_instructions[0]["content"]
    assert "Additional instructions." in system_instructions[0]["content"]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_streaming_instructions_from_default_options(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that streaming agent telemetry captures instructions from default_options."""
    import json

    agent = mock_chat_agent()
    agent.default_options = {"model": "TestModel", "instructions": "Default streaming instructions."}

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    updates = []
    stream = agent.run(messages, stream=True)
    async for update in stream:
        updates.append(update)
    await stream.get_final_response()

    assert len(updates) == 2
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    assert OtelAttr.SYSTEM_INSTRUCTIONS in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert len(system_instructions) == 1
    assert system_instructions[0]["content"] == "Default streaming instructions."


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_streaming_instructions_merged_from_default_and_options(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that streaming agent telemetry captures merged instructions from default_options and options."""
    import json

    agent = mock_chat_agent()
    agent.default_options = {"model": "TestModel", "instructions": "Default instructions."}

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    updates = []
    stream = agent.run(messages, stream=True, options={"instructions": "Stream override."})
    async for update in stream:
        updates.append(update)
    await stream.get_final_response()

    assert len(updates) == 2
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    assert OtelAttr.SYSTEM_INSTRUCTIONS in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    system_instructions = json.loads(span.attributes[OtelAttr.SYSTEM_INSTRUCTIONS])  # type: ignore[arg-type, index]  # pyrefly: ignore[bad-argument-type, unsupported-operation]  # ty: ignore[invalid-argument-type, not-subscriptable]
    assert len(system_instructions) == 1
    assert "Default instructions." in system_instructions[0]["content"]
    assert "Stream override." in system_instructions[0]["content"]


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
async def test_agent_instructions_include_context_provider_extensions(
    mock_chat_client,
    span_exporter: InMemorySpanExporter,
    enable_sensitive_data,
    stream: bool,
) -> None:
    """Agent span instructions include instructions added by context providers."""
    import json

    class UserMemoryProvider(ContextProvider):
        def __init__(self) -> None:
            super().__init__(source_id="user-memory")

        async def before_run(
            self,
            *,
            agent: Any,
            session: Any,
            context: Any,
            state: dict[str, Any],
        ) -> None:
            context.extend_instructions(self.source_id, "The user's name is Alice.")

    agent = Agent(
        client=mock_chat_client(),
        name="memory_agent",
        instructions="You are a friendly assistant.",
        context_providers=[UserMemoryProvider()],
    )

    span_exporter.clear()
    if stream:
        result_stream = agent.run("Hello", stream=True)
        async for _ in result_stream:
            pass
        await result_stream.get_final_response()
    else:
        await agent.run("Hello")

    spans = span_exporter.get_finished_spans()
    agent_spans = [
        span
        for span in spans
        if _span_attributes(span).get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION
    ]
    assert len(agent_spans) == 1

    agent_attributes = agent_spans[0].attributes
    assert agent_attributes is not None
    system_instructions = json.loads(cast(str, agent_attributes[OtelAttr.SYSTEM_INSTRUCTIONS]))
    contents = [item["content"] for item in system_instructions]
    assert any("You are a friendly assistant." in content for content in contents)
    assert any("The user's name is Alice." in content for content in contents)


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_instructions_not_overwritten_by_unrelated_nested_chat(
    mock_chat_client,
    span_exporter: InMemorySpanExporter,
    enable_sensitive_data,
) -> None:
    """Unrelated nested chat calls must not overwrite agent span instructions."""
    import json

    class NestedChatProvider(ContextProvider):
        def __init__(self, nested_client: BaseChatClient[Any]) -> None:
            super().__init__(source_id="nested-chat")
            self.nested_client = nested_client

        async def before_run(
            self,
            *,
            agent: Any,
            session: Any,
            context: Any,
            state: dict[str, Any],
        ) -> None:
            context.extend_instructions(self.source_id, "Context-provided instructions.")

        async def after_run(
            self,
            *,
            agent: Any,
            session: Any,
            context: Any,
            state: dict[str, Any],
        ) -> None:
            await self.nested_client.get_response(
                messages=[Message(role="user", contents=["Nested request"])],
                options={"model": "NestedModel", "instructions": "Unrelated nested instructions."},
                client_kwargs={"session": session},
            )

    agent = Agent(
        client=mock_chat_client(),
        name="guarded_agent",
        instructions="Base agent instructions.",
        context_providers=[NestedChatProvider(mock_chat_client())],
    )

    span_exporter.clear()
    await agent.run("Hello")

    spans = span_exporter.get_finished_spans()
    agent_spans = [
        span
        for span in spans
        if _span_attributes(span).get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION
    ]
    assert len(agent_spans) == 1
    chat_spans = [
        span
        for span in spans
        if _span_attributes(span).get(OtelAttr.OPERATION.value) == OtelAttr.CHAT_COMPLETION_OPERATION
    ]
    assert len(chat_spans) == 2

    agent_attributes = agent_spans[0].attributes
    assert agent_attributes is not None
    system_instructions = json.loads(cast(str, agent_attributes[OtelAttr.SYSTEM_INSTRUCTIONS]))
    contents = [item["content"] for item in system_instructions]
    assert any("Base agent instructions." in content for content in contents)
    assert any("Context-provided instructions." in content for content in contents)
    assert all("Unrelated nested instructions." not in content for content in contents)


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_no_instructions_in_default_or_options(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Test that system_instructions is not set when neither default_options nor options have instructions."""
    agent = mock_chat_agent()
    agent.default_options = {"model": "TestModel"}  # No instructions

    messages = [Message(role="user", contents=["Test message"])]
    span_exporter.clear()
    response = await agent.run(messages)

    assert response is not None
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]

    assert OtelAttr.SYSTEM_INSTRUCTIONS not in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


# region Additional coverage tests


def test_get_instructions_from_options_none():
    """Test _get_instructions_from_options returns None for None input."""
    from agent_framework.observability import _get_instructions_from_options

    assert _get_instructions_from_options(None) is None


def test_get_instructions_from_options_non_dict():
    """Test _get_instructions_from_options returns None for non-dict input."""
    from agent_framework.observability import _get_instructions_from_options

    assert _get_instructions_from_options("not a dict") is None
    assert _get_instructions_from_options(42) is None


def test_get_instructions_from_options_dict_with_instructions():
    """Test _get_instructions_from_options extracts instructions from dict."""
    from agent_framework.observability import _get_instructions_from_options

    assert _get_instructions_from_options({"instructions": "do stuff"}) == "do stuff"
    assert _get_instructions_from_options({"other_key": "value"}) is None


def test_get_instructions_from_options_list_of_strings():
    """A list of plain string instructions is recorded as-is."""
    assert _get_instructions_from_options({"instructions": ["do stuff", "be brief"]}) == ["do stuff", "be brief"]


def test_get_instructions_from_options_structured_blocks():
    """Structured instruction blocks contribute their text without provider metadata."""
    blocks = [
        {"type": "text", "text": "Stable.", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": "Dynamic."},
    ]

    assert _get_instructions_from_options({"instructions": blocks}) == ["Stable.", "Dynamic."]
    assert _get_instructions_from_options({"instructions": blocks[0]}) == "Stable."


def test_get_instructions_from_options_mixed_structured_and_text():
    """Instructions appended to structured blocks during a run are still recorded."""
    instructions = [
        {"type": "text", "text": "Stable.", "cache_control": {"type": "ephemeral"}},
        "Appended by a context provider",
    ]

    assert _get_instructions_from_options({"instructions": instructions}) == [
        "Stable.",
        "Appended by a context provider",
    ]


def test_get_instructions_from_options_without_extractable_text():
    """Entries carrying no usable text yield None rather than provider metadata."""
    assert _get_instructions_from_options({"instructions": [{"type": "image", "source": {"data": "..."}}]}) is None
    assert _get_instructions_from_options({"instructions": []}) is None
    assert _get_instructions_from_options({"instructions": 42}) is None


def test_get_span_attributes_with_non_dict_options():
    """Test _get_span_attributes handles non-dict options gracefully."""
    from agent_framework.observability import _get_span_attributes

    # Pass options as a non-dict value; should not crash
    attrs = _get_span_attributes(
        operation_name="chat",
        provider_name="test",
        all_options="not_a_dict",
    )
    assert attrs[OtelAttr.OPERATION] == "chat"


def test_capture_response_with_error_type(span_exporter: InMemorySpanExporter):
    """Test _capture_response includes error_type in duration histogram attributes."""
    from agent_framework.observability import OtelAttr, _capture_response, get_tracer

    span_exporter.clear()
    tracer = get_tracer()

    from agent_framework.observability import _get_duration_histogram, _get_token_usage_histogram

    token_histogram = _get_token_usage_histogram()
    duration_histogram = _get_duration_histogram()

    attrs = {
        "gen_ai.request.model": "test-model",
        OtelAttr.ERROR_TYPE: "ValueError",
    }

    with tracer.start_as_current_span("test_span") as span:
        _capture_response(
            span=span,
            attributes=attrs,
            token_usage_histogram=token_histogram,
            operation_duration_histogram=duration_histogram,
            duration=0.5,
        )

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes.get(OtelAttr.ERROR_TYPE) == "ValueError"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]


def test_filter_metric_attributes() -> None:
    """_filter_metric_attributes preserves only the allowed GenAI metric attributes."""
    from agent_framework.observability import OtelAttr, _filter_metric_attributes

    attributes = {
        OtelAttr.OPERATION: "chat",
        OtelAttr.PROVIDER_NAME: "test_provider",
        OtelAttr.SYSTEM: "test_system",
        OtelAttr.REQUEST_MODEL: "gpt-4o",
        OtelAttr.RESPONSE_MODEL: "gpt-4o-mini",
        OtelAttr.ADDRESS: "127.0.0.1",
        OtelAttr.PORT: 8000,
        "custom_attribute": "ignored",
        OtelAttr.CONVERSATION_ID: "conv-123",
    }
    filtered = _filter_metric_attributes(attributes)
    assert filtered == {
        OtelAttr.OPERATION: "chat",
        OtelAttr.PROVIDER_NAME: "test_provider",
        OtelAttr.SYSTEM: "test_system",
        OtelAttr.REQUEST_MODEL: "gpt-4o",
        OtelAttr.RESPONSE_MODEL: "gpt-4o-mini",
        OtelAttr.ADDRESS: "127.0.0.1",
        OtelAttr.PORT: 8000,
    }


def test_capture_operation_error_keeps_only_metric_attributes() -> None:
    """The error record carries the metric attribute set plus error.type, nothing else."""
    from agent_framework.observability import _capture_operation_error

    histogram = Mock()
    _capture_operation_error(
        attributes={
            OtelAttr.OPERATION: OtelAttr.CHAT_COMPLETION_OPERATION,
            OtelAttr.REQUEST_MODEL: "test-model",
            OtelAttr.CONVERSATION_ID: "conv-1",
        },
        exception=TimeoutError("slow"),
        operation_duration_histogram=histogram,
        duration=0.25,
    )

    histogram.record.assert_called_once_with(
        0.25,
        attributes={
            OtelAttr.OPERATION: OtelAttr.CHAT_COMPLETION_OPERATION,
            OtelAttr.REQUEST_MODEL: "test-model",
            OtelAttr.ERROR_TYPE: "TimeoutError",
        },
    )


def test_capture_operation_error_without_histogram_or_duration() -> None:
    """No histogram or no duration means nothing is recorded."""
    from agent_framework.observability import _capture_operation_error

    histogram = Mock()
    _capture_operation_error(attributes={}, exception=ValueError("x"), operation_duration_histogram=histogram)
    _capture_operation_error(attributes={}, exception=ValueError("x"), duration=1.0)
    histogram.record.assert_not_called()


async def test_chat_client_records_duration_on_error(
    mock_chat_client: Any, span_exporter: InMemorySpanExporter
) -> None:
    """A failed non-streaming call records gen_ai.client.operation.duration with error.type."""

    class FailingChatClient(mock_chat_client):  # type: ignore[misc, valid-type]
        async def _get_non_streaming_response(self, **kwargs: Any) -> ChatResponse:
            raise ValueError("boom")

    client = FailingChatClient()
    histogram = Mock()
    client.duration_histogram = histogram
    span_exporter.clear()

    with pytest.raises(ValueError, match="boom"):
        await client.get_response(messages=[Message(role="user", contents=["hi"])], options={"model": "Test"})

    histogram.record.assert_called_once()
    duration, kwargs = histogram.record.call_args[0][0], histogram.record.call_args[1]
    assert duration >= 0
    attributes = kwargs["attributes"]
    assert attributes[OtelAttr.ERROR_TYPE] == "ValueError"
    assert attributes[OtelAttr.REQUEST_MODEL] == "Test"
    assert attributes[OtelAttr.OPERATION] == OtelAttr.CHAT_COMPLETION_OPERATION


async def test_chat_client_records_duration_on_streaming_error(
    mock_chat_client: Any, span_exporter: InMemorySpanExporter
) -> None:
    """A stream that fails mid-iteration also records the duration metric with error.type."""

    class FailingStreamChatClient(mock_chat_client):  # type: ignore[misc, valid-type]
        def _get_streaming_response(self, **kwargs: Any) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(contents=[Content.from_text("Hello")], role="assistant")
                raise RuntimeError("stream broke")

            return ResponseStream(_stream(), finalizer=lambda updates: ChatResponse.from_updates(updates))

    client = FailingStreamChatClient()
    histogram = Mock()
    client.duration_histogram = histogram
    span_exporter.clear()

    with pytest.raises(RuntimeError, match="stream broke"):
        async for _ in client.get_response(
            messages=[Message(role="user", contents=["hi"])], stream=True, options={"model": "Test"}
        ):
            pass

    histogram.record.assert_called_once()
    attributes = histogram.record.call_args[1]["attributes"]
    assert attributes[OtelAttr.ERROR_TYPE] == "RuntimeError"
    assert attributes[OtelAttr.REQUEST_MODEL] == "Test"


async def test_chat_client_records_duration_when_stream_setup_fails(
    mock_chat_client: Any, span_exporter: InMemorySpanExporter
) -> None:
    """A stream that fails before it is built records the duration metric with error.type."""

    class FailingSetupChatClient(mock_chat_client):  # type: ignore[misc, valid-type]
        def _get_streaming_response(self, **kwargs: Any) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            raise RuntimeError("setup broke")

    client = FailingSetupChatClient()
    histogram = Mock()
    client.duration_histogram = histogram
    span_exporter.clear()

    with pytest.raises(RuntimeError, match="setup broke"):
        async for _ in client.get_response(
            messages=[Message(role="user", contents=["hi"])], stream=True, options={"model": "Test"}
        ):
            pass

    histogram.record.assert_called_once()
    duration, kwargs = histogram.record.call_args[0][0], histogram.record.call_args[1]
    assert duration >= 0
    attributes = kwargs["attributes"]
    assert attributes[OtelAttr.ERROR_TYPE] == "RuntimeError"
    assert attributes[OtelAttr.REQUEST_MODEL] == "Test"
    assert attributes[OtelAttr.OPERATION] == OtelAttr.CHAT_COMPLETION_OPERATION


async def test_chat_client_records_duration_when_stream_finalizer_fails(
    mock_chat_client: Any, span_exporter: InMemorySpanExporter
) -> None:
    """A stream whose finalizer raises records the duration metric with error.type."""

    class FailingFinalizerChatClient(mock_chat_client):  # type: ignore[misc, valid-type]
        def _get_streaming_response(self, **kwargs: Any) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(contents=[Content.from_text("Hello")], role="assistant")

            def _broken_finalizer(updates: Any) -> ChatResponse:
                raise ValueError("finalizer failed")

            return ResponseStream(_stream(), finalizer=_broken_finalizer)

    client = FailingFinalizerChatClient()
    histogram = Mock()
    client.duration_histogram = histogram
    span_exporter.clear()

    with pytest.raises(ValueError, match="finalizer failed"):
        stream = client.get_response(
            messages=[Message(role="user", contents=["hi"])], stream=True, options={"model": "Test"}
        )
        async for _ in stream:
            pass

    histogram.record.assert_called_once()
    duration, kwargs = histogram.record.call_args[0][0], histogram.record.call_args[1]
    assert duration >= 0
    attributes = kwargs["attributes"]
    assert attributes[OtelAttr.ERROR_TYPE] == "ValueError"
    assert attributes[OtelAttr.REQUEST_MODEL] == "Test"
    assert attributes[OtelAttr.OPERATION] == OtelAttr.CHAT_COMPLETION_OPERATION


async def test_chat_client_records_duration_when_stream_result_hook_fails(
    mock_chat_client: Any, span_exporter: InMemorySpanExporter
) -> None:
    """A stream whose result hook raises records the duration metric with error.type."""

    def _broken_result_hook(response: ChatResponse) -> ChatResponse:
        raise RuntimeError("result hook failed")

    client = mock_chat_client()
    histogram = Mock()
    client.duration_histogram = histogram
    span_exporter.clear()

    with pytest.raises(RuntimeError, match="result hook failed"):
        stream = client.get_response(
            messages=[Message(role="user", contents=["hi"])], stream=True, options={"model": "Test"}
        )
        stream.with_result_hook(_broken_result_hook)
        async for _ in stream:
            pass

    histogram.record.assert_called_once()
    duration, kwargs = histogram.record.call_args[0][0], histogram.record.call_args[1]
    assert duration >= 0
    attributes = kwargs["attributes"]
    assert attributes[OtelAttr.ERROR_TYPE] == "RuntimeError"
    assert attributes[OtelAttr.REQUEST_MODEL] == "Test"
    assert attributes[OtelAttr.OPERATION] == OtelAttr.CHAT_COMPLETION_OPERATION


async def test_embedding_client_records_duration_on_error(span_exporter: InMemorySpanExporter) -> None:
    """A failed embedding call records gen_ai.client.operation.duration with error.type."""
    from agent_framework import BaseEmbeddingClient, GeneratedEmbeddings
    from agent_framework.observability import EmbeddingTelemetryLayer

    class RawFailingEmbeddingClient(BaseEmbeddingClient[str, list[float], Any]):  # type: ignore[type-arg]
        async def get_embeddings(
            self, values: Sequence[str], *, options: Any = None
        ) -> GeneratedEmbeddings[list[float], Any]:
            raise ValueError("embed boom")

    class FailingEmbeddingClient(EmbeddingTelemetryLayer, RawFailingEmbeddingClient):  # type: ignore[misc]
        OTEL_PROVIDER_NAME = "test"

        def service_url(self) -> str:
            return "https://test.example.com"

    client = FailingEmbeddingClient()
    histogram = Mock()
    client.duration_histogram = histogram
    span_exporter.clear()

    with pytest.raises(ValueError, match="embed boom"):
        await client.get_embeddings(["hi"], options={"model": "test-embed"})

    histogram.record.assert_called_once()
    duration, kwargs = histogram.record.call_args[0][0], histogram.record.call_args[1]
    assert duration >= 0
    attributes = kwargs["attributes"]
    assert attributes[OtelAttr.ERROR_TYPE] == "ValueError"
    assert attributes[OtelAttr.REQUEST_MODEL] == "test-embed"
    assert attributes[OtelAttr.OPERATION] == OtelAttr.EMBEDDING_OPERATION


def test_backfill_request_model_when_unknown(span_exporter: InMemorySpanExporter):
    """_backfill_request_model updates the span name and REQUEST_MODEL attribute when unknown."""
    from agent_framework.observability import OtelAttr, get_tracer

    span_exporter.clear()
    tracer = get_tracer()

    attrs: dict[str, Any] = {
        OtelAttr.OPERATION: "chat",
        OtelAttr.REQUEST_MODEL: "unknown",
        OtelAttr.RESPONSE_MODEL: "gpt-4o-mini",
    }

    with tracer.start_as_current_span("chat unknown") as span:
        ChatTelemetryLayer._backfill_request_model(span, attrs)

    assert attrs[OtelAttr.REQUEST_MODEL] == "gpt-4o-mini"
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "chat gpt-4o-mini"


def test_backfill_request_model_noop_when_request_model_known(span_exporter: InMemorySpanExporter):
    """_backfill_request_model leaves a known REQUEST_MODEL and span name untouched."""
    from agent_framework.observability import OtelAttr, get_tracer

    span_exporter.clear()
    tracer = get_tracer()

    attrs: dict[str, Any] = {
        OtelAttr.OPERATION: "chat",
        OtelAttr.REQUEST_MODEL: "gpt-4o",
        OtelAttr.RESPONSE_MODEL: "gpt-4o-mini",
    }

    with tracer.start_as_current_span("chat gpt-4o") as span:
        ChatTelemetryLayer._backfill_request_model(span, attrs)

    assert attrs[OtelAttr.REQUEST_MODEL] == "gpt-4o"
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "chat gpt-4o"


def test_backfill_request_model_noop_when_response_model_missing(span_exporter: InMemorySpanExporter):
    """_backfill_request_model is a no-op when no RESPONSE_MODEL is available."""
    from agent_framework.observability import OtelAttr, get_tracer

    span_exporter.clear()
    tracer = get_tracer()

    attrs: dict[str, Any] = {
        OtelAttr.OPERATION: "chat",
        OtelAttr.REQUEST_MODEL: "unknown",
    }

    with tracer.start_as_current_span("chat unknown") as span:
        ChatTelemetryLayer._backfill_request_model(span, attrs)

    assert attrs[OtelAttr.REQUEST_MODEL] == "unknown"
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "chat unknown"


async def test_chat_client_backfills_request_model_from_response(span_exporter: InMemorySpanExporter):
    """Non-streaming chat: when REQUEST_MODEL is unknown, the response model backfills it."""

    class BackfillingChatClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _get() -> ChatResponse:
                return ChatResponse(
                    messages=[Message("assistant", ["Test response"])],
                    model="resolved-model",
                )

            return _get()

    client = BackfillingChatClient()
    span_exporter.clear()
    # Note: no "model" in options, so REQUEST_MODEL starts as "unknown".
    await client.get_response(messages=[Message(role="user", contents=["Hi"])], options={})

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "chat resolved-model"
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "resolved-model"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.RESPONSE_MODEL] == "resolved-model"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


async def test_chat_client_streaming_backfills_request_model_from_response(
    span_exporter: InMemorySpanExporter,
):
    """Streaming chat: when REQUEST_MODEL is unknown, the response model backfills it."""

    class BackfillingStreamingChatClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(contents=[Content.from_text("Hello")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text(" world")], role="assistant", finish_reason="stop")

            def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                response = ChatResponse.from_updates(updates)
                response.model = "resolved-stream-model"
                return response

            return ResponseStream(_stream(), finalizer=_finalize)

    client = BackfillingStreamingChatClient()
    span_exporter.clear()
    stream = client.get_response(stream=True, messages=[Message(role="user", contents=["Hi"])], options={})
    async for _ in stream:
        pass
    await stream.get_final_response()

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "chat resolved-stream-model"
    assert span.attributes[OtelAttr.REQUEST_MODEL] == "resolved-stream-model"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.RESPONSE_MODEL] == "resolved-stream-model"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


def test_configure_otel_providers_with_env_file_path(monkeypatch, tmp_path):
    """Test configure_otel_providers with env_file_path creates new settings."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    env_file = tmp_path / ".env"
    env_file.write_text("ENABLE_INSTRUMENTATION=true\n")

    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers(
            env_file_path=str(env_file),
            enable_sensitive_data=True,
            vs_code_extension_port=None,
        )

    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.enable_sensitive_data is True


def test_configure_otel_providers_with_env_file_and_vs_code_port(monkeypatch, tmp_path):
    """Test configure_otel_providers with env_file_path and vs_code_extension_port."""
    import importlib

    monkeypatch.setenv("ENABLE_INSTRUMENTATION", "false")
    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    observability = importlib.import_module("agent_framework.observability")
    importlib.reload(observability)

    env_file = tmp_path / ".env"
    env_file.write_text("ENABLE_INSTRUMENTATION=true\n")

    with patch.object(observability.OBSERVABILITY_SETTINGS, "_configure"):
        observability.configure_otel_providers(
            env_file_path=str(env_file),
            env_file_encoding="utf-8",
            vs_code_extension_port=4317,
        )

    assert observability.OBSERVABILITY_SETTINGS.enable_instrumentation is True
    assert observability.OBSERVABILITY_SETTINGS.vs_code_extension_port == 4317


def test_get_exporters_from_env_with_env_file_path(monkeypatch, tmp_path):
    """Test _get_exporters_from_env loads dotenv when env_file_path is provided."""
    from agent_framework.observability import _get_exporters_from_env

    for key in [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ]:
        monkeypatch.delenv(key, raising=False)

    # Create a .env file with no OTEL endpoints so it returns empty
    env_file = tmp_path / ".env"
    env_file.write_text("SOME_VAR=value\n")

    exporters = _get_exporters_from_env(env_file_path=str(env_file))
    assert exporters == []


def test_create_resource_with_env_file_path(monkeypatch, tmp_path):
    """Test create_resource loads dotenv when env_file_path is provided."""
    from agent_framework.observability import create_resource

    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    monkeypatch.delenv("OTEL_SERVICE_VERSION", raising=False)
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text("OTEL_SERVICE_NAME=my_test_service\n")

    resource = create_resource(env_file_path=str(env_file))
    assert resource.attributes.get("service.name") == "my_test_service"


def test_get_meter_typeerror_fallback():
    """Test get_meter falls back when TypeError is raised (old OTel versions)."""
    from unittest.mock import patch as mock_patch

    from agent_framework.observability import get_meter

    call_count = 0

    def mock_get_meter(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if "attributes" in kwargs:
            raise TypeError("unexpected keyword argument 'attributes'")
        from opentelemetry import metrics

        return metrics.get_meter_provider().get_meter(*args, **{k: v for k, v in kwargs.items() if k != "attributes"})

    with mock_patch("agent_framework.observability.metrics.get_meter", side_effect=mock_get_meter):
        meter = get_meter(name="test", attributes={"key": "val"})
        assert meter is not None
        assert call_count == 2


# region Agent token usage aggregation


@tool(name="get_weather", description="Get weather for a city", approval_mode="never_require")
def _get_weather(city: str) -> str:
    """Get weather for a city."""
    return "Sunny, 72°F"


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_agent_invoke_span_aggregates_usage_across_tool_calls(span_exporter: InMemorySpanExporter):
    """The invoke_agent span should sum token usage from all chat completions in the function invocation loop."""
    from tests.core.conftest import MockBaseChatClient

    class _InstrumentedAgent(AgentTelemetryLayer, RawAgent):
        pass

    client = MockBaseChatClient()
    client.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_1", name="get_weather", arguments='{"city": "Seattle"}')
                ],
            ),
            usage_details=UsageDetails(
                input_token_count=2239,
                output_token_count=192,
                cache_read_input_token_count=100,
                reasoning_output_token_count=25,
            ),
        ),
        ChatResponse(
            messages=Message(role="assistant", contents=["The weather in Seattle is sunny."]),
            usage_details=UsageDetails(
                input_token_count=2569,
                output_token_count=99,
                cache_read_input_token_count=200,
                reasoning_output_token_count=0,
            ),
        ),
    ]

    agent = _InstrumentedAgent(client=client, name="test_agent", id="test_agent_id")

    span_exporter.clear()
    await agent.run(
        messages="What is the weather in Seattle?",
        options={"tools": [_get_weather], "tool_choice": "auto"},
    )

    spans = span_exporter.get_finished_spans()

    invoke_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(invoke_spans) == 1
    agent_span = invoke_spans[0]

    chat_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.CHAT_COMPLETION_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(chat_spans) == 2

    chat_0_attrs = chat_spans[0].attributes
    chat_1_attrs = chat_spans[1].attributes
    agent_attrs = agent_span.attributes
    assert chat_0_attrs is not None
    assert chat_1_attrs is not None
    assert agent_attrs is not None

    # Individual chat spans retain their own usage
    assert chat_0_attrs.get(OtelAttr.INPUT_TOKENS) == 2239
    assert chat_0_attrs.get(OtelAttr.OUTPUT_TOKENS) == 192
    assert chat_0_attrs.get(OtelAttr.CACHE_READ_INPUT_TOKENS) == 100
    assert chat_0_attrs.get(OtelAttr.REASONING_OUTPUT_TOKENS) == 25
    assert chat_1_attrs.get(OtelAttr.INPUT_TOKENS) == 2569
    assert chat_1_attrs.get(OtelAttr.OUTPUT_TOKENS) == 99
    assert chat_1_attrs.get(OtelAttr.CACHE_READ_INPUT_TOKENS) == 200
    assert chat_1_attrs.get(OtelAttr.REASONING_OUTPUT_TOKENS) == 0

    # The invoke_agent span must report the aggregate across all LLM round-trips
    assert agent_attrs.get(OtelAttr.INPUT_TOKENS) == 2239 + 2569
    assert agent_attrs.get(OtelAttr.OUTPUT_TOKENS) == 192 + 99
    assert agent_attrs.get(OtelAttr.CACHE_READ_INPUT_TOKENS) == 100 + 200
    assert agent_attrs.get(OtelAttr.REASONING_OUTPUT_TOKENS) == 25


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_agent_invoke_span_usage_single_call(span_exporter: InMemorySpanExporter):
    """When only one chat completion occurs, the invoke_agent span usage equals that single call."""
    from tests.core.conftest import MockBaseChatClient

    class _InstrumentedAgent(AgentTelemetryLayer, RawAgent):
        pass

    client = MockBaseChatClient()
    client.run_responses = [
        ChatResponse(
            messages=Message(role="assistant", contents=["Hello!"]),
            usage_details=UsageDetails(input_token_count=100, output_token_count=50),
        ),
    ]

    agent = _InstrumentedAgent(client=client, name="test_agent", id="test_agent_id")

    span_exporter.clear()
    await agent.run(messages="Hi")

    spans = span_exporter.get_finished_spans()
    invoke_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(invoke_spans) == 1

    assert invoke_spans[0].attributes.get(OtelAttr.INPUT_TOKENS) == 100  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert invoke_spans[0].attributes.get(OtelAttr.OUTPUT_TOKENS) == 50  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_agent_invoke_span_aggregates_usage_on_max_iterations_exhaustion(span_exporter: InMemorySpanExporter):
    """When the function invocation loop exhausts max_iterations, the final response aggregates usage
    from all rounds."""
    from tests.core.conftest import MockBaseChatClient

    class _InstrumentedAgent(AgentTelemetryLayer, RawAgent):
        pass

    client = MockBaseChatClient(
        function_invocation_configuration={"max_iterations": 1},
    )
    client.run_responses = [
        # Iteration 0: model returns a tool call
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_1", name="get_weather", arguments='{"city": "Seattle"}')
                ],
            ),
            usage_details=UsageDetails(input_token_count=500, output_token_count=100),
        ),
        # Exhaustion path: consumed by tool_choice="none" final call (mock ignores usage)
        ChatResponse(
            messages=Message(role="assistant", contents=["placeholder"]),
            usage_details=UsageDetails(input_token_count=300, output_token_count=60),
        ),
    ]

    agent = _InstrumentedAgent(client=client, name="test_agent", id="test_agent_id")

    span_exporter.clear()
    await agent.run(
        messages="What is the weather in Seattle?",
        options={"tools": [_get_weather], "tool_choice": "auto"},
    )

    spans = span_exporter.get_finished_spans()

    invoke_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(invoke_spans) == 1
    agent_span = invoke_spans[0]

    # The invoke_agent span must aggregate usage from the in-loop call and the final exhaustion call
    assert agent_span.attributes.get(OtelAttr.INPUT_TOKENS) == 500  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert agent_span.attributes.get(OtelAttr.OUTPUT_TOKENS) == 100  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]


# region Test span nesting (parent-child relationships)


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_span_nested_under_agent_span(span_exporter: InMemorySpanExporter, stream: bool):
    """The inner chat span must be a child of the outer agent invoke span."""

    class NestedChatClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            if stream:

                async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                    yield ChatResponseUpdate(contents=[Content.from_text("Hello")], role="assistant")
                    yield ChatResponseUpdate(
                        contents=[Content.from_text(" world")], role="assistant", finish_reason="stop"
                    )

                def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                    return ChatResponse(
                        messages=[Message(role="assistant", contents=["Hello world"])],
                        response_id="resp_1",
                        usage_details=UsageDetails(input_token_count=3, output_token_count=4),
                        finish_reason="stop",
                    )

                return ResponseStream(_stream(), finalizer=_finalize)

            async def _get() -> ChatResponse:
                return ChatResponse(
                    messages=[Message(role="assistant", contents=["Hello world"])],
                    response_id="resp_1",
                    usage_details=UsageDetails(input_token_count=3, output_token_count=4),
                    finish_reason="stop",
                )

            return _get()

    agent = Agent[ChatOptions](
        client=NestedChatClient(),  # ty: ignore[invalid-argument-type]
        id="nested_agent_id",
        name="nested_agent",
        default_options={"model": "NestedModel"},
    )

    span_exporter.clear()
    if stream:
        result_stream = agent.run("Test message", stream=True)
        async for _ in result_stream:
            pass
        await result_stream.get_final_response()
    else:
        await agent.run("Test message")

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 2

    span_by_op = {s.attributes[OtelAttr.OPERATION.value]: s for s in spans}  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    agent_span = span_by_op[OtelAttr.AGENT_INVOKE_OPERATION]
    chat_span = span_by_op[OtelAttr.CHAT_COMPLETION_OPERATION]

    # Agent span has no parent (it is the root)
    assert agent_span.parent is None

    # Chat span's parent must be the agent span
    chat_parent = chat_span.parent
    agent_context = agent_span.context
    chat_context = chat_span.context
    assert chat_parent is not None
    assert agent_context is not None
    assert chat_context is not None
    assert chat_parent.span_id == agent_context.span_id
    assert chat_parent.trace_id == agent_context.trace_id

    # Both spans must share the same trace
    assert chat_context.trace_id == agent_context.trace_id


@pytest.mark.parametrize("stream", [False, True])
async def test_function_call_spans_nested_under_agent_span(span_exporter: InMemorySpanExporter, stream: bool):
    """All inner spans (chat completions and execute_tool) must be children of the agent span."""
    from agent_framework import Content
    from agent_framework._tools import FunctionInvocationLayer

    @tool(name="get_weather", description="Get the weather for a location")
    def get_weather(location: str) -> str:
        return f"The weather in {location} is sunny."

    class NestedToolChatClient(FunctionInvocationLayer, ChatTelemetryLayer, BaseChatClient[Any]):
        def __init__(self) -> None:
            super().__init__()
            self.call_count = 0

        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            self.call_count += 1
            is_first = self.call_count == 1

            if stream:

                async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                    if is_first:
                        yield ChatResponseUpdate(
                            contents=[
                                Content.from_function_call(
                                    call_id="call_123",
                                    name="get_weather",
                                    arguments='{"location": "Seattle"}',
                                )
                            ],
                            role="assistant",
                        )
                    else:
                        yield ChatResponseUpdate(
                            contents=[Content.from_text("The weather in Seattle is sunny!")],
                            role="assistant",
                            finish_reason="stop",
                        )

                def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                    return ChatResponse.from_updates(updates)

                return ResponseStream(_stream(), finalizer=_finalize)

            async def _get() -> ChatResponse:
                if is_first:
                    return ChatResponse(
                        messages=[
                            Message(
                                role="assistant",
                                contents=[
                                    Content.from_function_call(
                                        call_id="call_123",
                                        name="get_weather",
                                        arguments='{"location": "Seattle"}',
                                    )
                                ],
                            )
                        ],
                    )
                return ChatResponse(
                    messages=[Message(role="assistant", contents=["The weather in Seattle is sunny!"])],
                    finish_reason="stop",
                )

            return _get()

    agent = Agent[ChatOptions](
        client=NestedToolChatClient(),  # ty: ignore[invalid-argument-type]
        id="tool_agent_id",
        name="tool_agent",
        default_options={"model": "ToolModel", "tools": [get_weather], "tool_choice": "auto"},
    )

    span_exporter.clear()
    if stream:
        result_stream = agent.run("What's the weather in Seattle?", stream=True)
        async for _ in result_stream:
            pass
        await result_stream.get_final_response()
    else:
        await agent.run("What's the weather in Seattle?")

    spans = span_exporter.get_finished_spans()

    invoke_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    chat_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.CHAT_COMPLETION_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    tool_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.TOOL_EXECUTION_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]

    assert len(invoke_spans) == 1, f"Expected 1 invoke_agent span, got {len(invoke_spans)}"
    assert len(chat_spans) == 2, f"Expected 2 chat spans, got {len(chat_spans)}"
    assert len(tool_spans) == 1, f"Expected 1 execute_tool span, got {len(tool_spans)}"

    agent_span = invoke_spans[0]
    assert agent_span.parent is None

    # All inner spans must be parented under the agent invoke span
    agent_context = agent_span.context
    assert agent_context is not None
    for inner in (*chat_spans, *tool_spans):
        inner_parent = inner.parent
        inner_context = inner.context
        assert inner_parent is not None, f"Span {inner.name} has no parent"
        assert inner_context is not None
        assert inner_parent.span_id == agent_context.span_id, (
            f"Span {inner.name} parent={inner_parent.span_id} != agent={agent_context.span_id}"
        )
        assert inner_context.trace_id == agent_context.trace_id


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_parallel_function_call_spans_nested_under_agent_span(span_exporter: InMemorySpanExporter):
    """Parallel execute_tool spans should preserve the active agent span context."""
    from agent_framework._tools import FunctionInvocationLayer

    @tool(name="first_tool", description="First parallel tool", approval_mode="never_require")
    async def first_tool() -> str:
        await asyncio.sleep(0)
        return "first"

    @tool(name="second_tool", description="Second parallel tool", approval_mode="never_require")
    async def second_tool() -> str:
        await asyncio.sleep(0)
        return "second"

    class ParallelToolChatClient(FunctionInvocationLayer, ChatTelemetryLayer, BaseChatClient[Any]):
        def __init__(self) -> None:
            super().__init__()
            self.call_count = 0

        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(
            self, *, messages: Sequence[Message], stream: bool, options: Mapping[str, Any], **kwargs: Any
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            del stream, messages, options, kwargs
            self.call_count += 1
            if self.call_count == 1:

                async def _get_tool_calls() -> ChatResponse:
                    return ChatResponse(
                        messages=[
                            Message(
                                role="assistant",
                                contents=[
                                    Content.from_function_call(
                                        call_id="call_first",
                                        name="first_tool",
                                        arguments="{}",
                                    ),
                                    Content.from_function_call(
                                        call_id="call_second",
                                        name="second_tool",
                                        arguments="{}",
                                    ),
                                ],
                            )
                        ],
                    )

                return _get_tool_calls()

            async def _get_final() -> ChatResponse:
                return ChatResponse(
                    messages=[Message(role="assistant", contents=["Both tools completed."])],
                    finish_reason="stop",
                )

            return _get_final()

    agent = Agent[ChatOptions](
        client=ParallelToolChatClient(),  # ty: ignore[invalid-argument-type]
        id="parallel_tool_agent_id",
        name="parallel_tool_agent",
        default_options={"model": "ToolModel", "tools": [first_tool, second_tool], "tool_choice": "auto"},
    )

    span_exporter.clear()
    await agent.run("Call both tools.")

    spans = span_exporter.get_finished_spans()
    invoke_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    tool_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.TOOL_EXECUTION_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]

    assert len(invoke_spans) == 1
    assert len(tool_spans) == 2
    assert {s.attributes.get(OtelAttr.TOOL_NAME.value) for s in tool_spans} == {"first_tool", "second_tool"}  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]

    agent_span = invoke_spans[0]
    agent_context = agent_span.context
    assert agent_context is not None
    for tool_span in tool_spans:
        tool_parent = tool_span.parent
        tool_context = tool_span.context
        assert tool_parent is not None, f"Span {tool_span.name} has no parent"
        assert tool_context is not None
        assert tool_parent.span_id == agent_context.span_id
        assert tool_context.trace_id == agent_context.trace_id


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_span_nested_under_explicit_outer_span(
    span_exporter: InMemorySpanExporter, mock_chat_client, stream: bool
):
    """Chat telemetry spans (including streaming) must inherit a user-provided outer span as parent."""
    from agent_framework.observability import get_tracer

    client = mock_chat_client()
    span_exporter.clear()

    tracer = get_tracer()
    with tracer.start_as_current_span("outer") as outer_span:
        outer_ctx = outer_span.get_span_context()
        if stream:
            stream_obj = client.get_response(
                stream=True, messages=[Message(role="user", contents=["Test"])], options={"model": "Test"}
            )
            async for _ in stream_obj:
                pass
            await stream_obj.get_final_response()
        else:
            await client.get_response(messages=[Message(role="user", contents=["Test"])], options={"model": "Test"})

    spans = span_exporter.get_finished_spans()
    chat_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.CHAT_COMPLETION_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(chat_spans) == 1
    chat_span = chat_spans[0]

    chat_parent = chat_span.parent
    chat_context = chat_span.context
    assert chat_parent is not None
    assert chat_context is not None
    assert chat_parent.span_id == outer_ctx.span_id
    assert chat_context.trace_id == outer_ctx.trace_id


@pytest.mark.parametrize("stream", [False, True])
async def test_http_span_nested_under_chat_span(span_exporter: InMemorySpanExporter, stream: bool):
    """A span created inside ``_inner_get_response`` (e.g. an HTTP client call to the LLM provider)
    must be parented under the chat completion span.

    This validates that the chat span context is active while the inner client implementation
    runs, both for non-streaming responses and while streaming updates are being pulled.
    """
    from agent_framework.observability import get_tracer

    tracer = get_tracer()

    class HttpEmittingClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            if stream:

                async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                    # Simulate an HTTP request to the model provider while producing the stream.
                    with tracer.start_as_current_span("HTTP POST"):
                        pass
                    yield ChatResponseUpdate(contents=[Content.from_text("hi")], role="assistant", finish_reason="stop")

                def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                    return ChatResponse.from_updates(updates)

                return ResponseStream(_stream(), finalizer=_finalize)

            async def _get() -> ChatResponse:
                # Simulate an HTTP request to the model provider during the call.
                with tracer.start_as_current_span("HTTP POST"):
                    pass
                return ChatResponse(
                    messages=[Message(role="assistant", contents=["done"])],
                    usage_details=UsageDetails(input_token_count=1, output_token_count=1),
                )

            return _get()

    span_exporter.clear()
    client = HttpEmittingClient()
    if stream:
        result_stream = client.get_response(
            stream=True, messages=[Message(role="user", contents=["Test"])], options={"model": "Test"}
        )
        async for _ in result_stream:
            pass
        await result_stream.get_final_response()
    else:
        await client.get_response(messages=[Message(role="user", contents=["Test"])], options={"model": "Test"})

    spans = span_exporter.get_finished_spans()
    chat_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.CHAT_COMPLETION_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    http_spans = [s for s in spans if s.name == "HTTP POST"]
    assert len(chat_spans) == 1
    assert len(http_spans) == 1

    chat_span = chat_spans[0]
    http_span = http_spans[0]

    http_parent = http_span.parent
    http_context = http_span.context
    chat_context = chat_span.context
    assert http_parent is not None
    assert http_context is not None
    assert chat_context is not None
    assert http_parent.span_id == chat_context.span_id
    assert http_context.trace_id == chat_context.trace_id


# region Test ResponseStream.with_pull_context_manager


async def test_with_pull_context_manager_enters_and_exits_per_pull():
    """The registered factory is entered and exited symmetrically around each iterator pull."""
    import contextlib

    events: list[str] = []

    @contextlib.contextmanager
    def cm():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    async def src() -> AsyncIterable[int]:
        yield 1
        yield 2

    stream: ResponseStream[int, list[int]] = ResponseStream(src(), finalizer=lambda updates: list(updates))
    stream.with_pull_context_manager(cm)

    pulled = [u async for u in stream]

    assert pulled == [1, 2]
    # Enter/exit must be balanced and there must be at least one pair per yielded update.
    assert events.count("enter") == events.count("exit")
    assert events.count("enter") >= 2
    # Verify symmetric ordering (no overlapping pairs).
    for i in range(0, len(events), 2):
        assert events[i] == "enter"
        assert events[i + 1] == "exit"


async def test_with_pull_context_manager_exits_on_iteration_error():
    """The pull context is exited even when the underlying stream raises mid-iteration."""
    import contextlib

    events: list[str] = []

    @contextlib.contextmanager
    def cm():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    async def src() -> AsyncIterable[int]:
        yield 1
        raise RuntimeError("boom")

    stream: ResponseStream[int, list[int]] = ResponseStream(src(), finalizer=lambda updates: list(updates))
    stream.with_pull_context_manager(cm)

    with pytest.raises(RuntimeError, match="boom"):
        async for _ in stream:
            pass

    # Enter/exit balanced even on the failing pull.
    assert events.count("enter") == events.count("exit")
    assert events.count("enter") >= 2


async def test_with_pull_context_manager_wraps_stream_resolution_via_await():
    """Awaiting a ``from_awaitable`` stream resolves the inner stream under the pull contexts."""
    import contextlib

    events: list[str] = []

    @contextlib.contextmanager
    def cm():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    async def inner() -> AsyncIterable[int]:
        yield 1

    async def make_stream() -> ResponseStream[int, list[int]]:
        # Record that we resolve while a pull context is active.
        events.append("resolving")
        return ResponseStream(inner(), finalizer=lambda updates: list(updates))

    stream: ResponseStream[int, list[int]] = ResponseStream.from_awaitable(make_stream())
    stream.with_pull_context_manager(cm)

    await stream  # Triggers _resolve_stream_with_pull_contexts via __await__

    assert "resolving" in events
    resolve_index = events.index("resolving")
    assert events[resolve_index - 1] == "enter"  # Pull context active during resolution


async def test_with_pull_context_manager_wraps_stream_resolution_via_get_final_response():
    """``get_final_response`` resolves the inner stream under the pull contexts (no prior iteration)."""
    import contextlib

    events: list[str] = []

    @contextlib.contextmanager
    def cm():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    async def inner() -> AsyncIterable[int]:
        yield 1

    async def make_stream() -> ResponseStream[int, list[int]]:
        # Record that we resolve while a pull context is active.
        events.append("resolving")
        return ResponseStream(inner(), finalizer=lambda updates: list(updates))

    stream: ResponseStream[int, list[int]] = ResponseStream.from_awaitable(make_stream())
    stream.with_pull_context_manager(cm)

    # Drive get_final_response() directly, without any prior `async for` or `await stream`.
    final = await stream.get_final_response()

    assert final == [1]
    assert "resolving" in events
    resolve_index = events.index("resolving")
    assert events[resolve_index - 1] == "enter"  # Pull context active during resolution


# region Test streaming telemetry error paths


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_streaming_super_failure_closes_span(span_exporter: InMemorySpanExporter, enable_sensitive_data):
    """If the underlying client raises synchronously when constructing the stream, the chat
    span is ended and the exception is recorded (no span leak)."""

    class FailingClient(ChatTelemetryLayer, BaseChatClient[Any]):
        def service_url(self):
            return "https://test.example.com"

        def _inner_get_response(  # pyrefly: ignore[bad-override]
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,  # type: ignore[override]
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            raise RuntimeError("inner failed")

    span_exporter.clear()
    client = FailingClient()
    with pytest.raises(RuntimeError, match="inner failed"):
        client.get_response(stream=True, messages=[Message(role="user", contents=["Test"])], options={"model": "Test"})

    spans = span_exporter.get_finished_spans()
    chat_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.CHAT_COMPLETION_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(chat_spans) == 1
    assert chat_spans[0].status.status_code == StatusCode.ERROR


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_streaming_execute_failure_closes_span_and_resets_contextvars(
    span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """If ``execute()`` raises synchronously during streaming agent invocation, the agent span is
    ended, the exception is recorded, and the telemetry contextvars are reset."""
    from agent_framework.observability import (
        INNER_ACCUMULATED_USAGE,
        INNER_RESPONSE_TELEMETRY_CAPTURED_FIELDS,
    )

    class _FailingExecuteAgent:
        AGENT_PROVIDER_NAME = "test_provider"

        def __init__(self):
            self._id = "failing_execute"
            self._name = "Failing Execute"
            self._description = "Agent whose stream call raises synchronously"
            self._default_options: dict[str, Any] = {}

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        def run(self, messages=None, *, stream: bool = False, session=None, **kwargs):
            if stream:
                raise RuntimeError("execute failed")
            raise NotImplementedError

    class FailingExecuteAgent(AgentTelemetryLayer, _FailingExecuteAgent):  # type: ignore[misc]  # ty: ignore[incompatible-method-override]
        pass

    # Sentinel values to detect that contextvars were reset to their pre-call state.
    sentinel_fields: set[str] = set()
    sentinel_usage: dict[str, Any] = {}
    fields_token = INNER_RESPONSE_TELEMETRY_CAPTURED_FIELDS.set(sentinel_fields)
    usage_token = INNER_ACCUMULATED_USAGE.set(sentinel_usage)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    try:
        agent = FailingExecuteAgent()
        span_exporter.clear()
        with pytest.raises(RuntimeError, match="execute failed"):
            agent.run(messages="Hello", stream=True)

        # Contextvars must be back to the sentinel values registered before the call.
        assert INNER_RESPONSE_TELEMETRY_CAPTURED_FIELDS.get() is sentinel_fields
        assert INNER_ACCUMULATED_USAGE.get() is sentinel_usage
    finally:
        INNER_ACCUMULATED_USAGE.reset(usage_token)
        INNER_RESPONSE_TELEMETRY_CAPTURED_FIELDS.reset(fields_token)

    spans = span_exporter.get_finished_spans()
    agent_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(agent_spans) == 1
    assert agent_spans[0].status.status_code == StatusCode.ERROR


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_run_contextvars_safe_when_awaited_in_different_context(
    span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """``run()`` is a sync method that returns an awaitable; the telemetry contextvar set and reset
    must happen in the same execution context so the returned coroutine can be awaited in a different
    context.

    Regression for background agents (``BackgroundAgentsProvider``), which do
    ``asyncio.create_task(agent.run(...))``: ``run()`` executes synchronously in the parent context
    while the returned coroutine is awaited in a fresh copied context. If the contextvar token were
    created eagerly in the parent context but reset inside the coroutine, this raised
    ``ValueError: <Token ...> was created in a different Context``.
    """

    class _SimpleAgent:
        AGENT_PROVIDER_NAME = "test_provider"

        def __init__(self):
            self._id = "simple"
            self._name = "Simple"
            self._description = "Agent that returns a response without raising"
            self._default_options: dict[str, Any] = {}

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        def run(self, messages=None, *, stream: bool = False, session=None, **kwargs):
            async def _inner() -> AgentResponse:
                return AgentResponse(messages=[Message(role="assistant", contents=["hi"])])

            return _inner()

    class SimpleAgent(AgentTelemetryLayer, _SimpleAgent):  # type: ignore[misc]  # ty: ignore[incompatible-method-override]
        pass

    agent = SimpleAgent()
    span_exporter.clear()

    # Mimic BackgroundAgentsProvider: invoke run() synchronously in this context, then await the
    # returned coroutine inside a separate task (a different/copied context).
    awaitable = agent.run(messages="Hello", stream=False)

    async def _runner(aw):
        return await aw

    result = await asyncio.create_task(_runner(awaitable))
    assert isinstance(result, AgentResponse)

    spans = span_exporter.get_finished_spans()
    agent_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(agent_spans) == 1
    assert agent_spans[0].status.status_code != StatusCode.ERROR


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_run_error_path_contextvars_safe_when_awaited_in_different_context(
    span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Error-path variant: the coroutine returned by ``run()`` raises, and is awaited in a different
    context via ``asyncio.create_task``. The telemetry contextvars are set and reset inside the
    coroutine (its ``finally``), so the reset on the exception path must not raise
    ``ValueError: <Token ...> was created in a different Context``; the original error must surface.
    """

    class _FailingRunAgent:
        AGENT_PROVIDER_NAME = "test_provider"

        def __init__(self):
            self._id = "failing_run"
            self._name = "Failing Run"
            self._description = "Agent whose run coroutine raises"
            self._default_options: dict[str, Any] = {}

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        def run(self, messages=None, *, stream: bool = False, session=None, **kwargs):
            async def _inner() -> AgentResponse:
                raise RuntimeError("run failed")

            return _inner()

    class FailingRunAgent(AgentTelemetryLayer, _FailingRunAgent):  # type: ignore[misc]  # ty: ignore[incompatible-method-override]
        pass

    agent = FailingRunAgent()
    span_exporter.clear()

    awaitable = agent.run(messages="Hello", stream=False)

    async def _runner(aw):
        return await aw

    # The original RuntimeError must propagate unchanged — not a cross-context ValueError from the
    # contextvar reset in the coroutine's finally block.
    with pytest.raises(RuntimeError, match="run failed"):
        await asyncio.create_task(_runner(awaitable))

    spans = span_exporter.get_finished_spans()
    agent_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(agent_spans) == 1
    assert agent_spans[0].status.status_code == StatusCode.ERROR


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_streaming_contextvars_safe_when_consumed_in_different_context(
    span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """``run(stream=True)`` returns a ``ResponseStream`` synchronously, but its cleanup hooks (which
    reset the telemetry contextvars) run when the stream is *consumed* — possibly in a different
    context (e.g. ``stream = agent.run(stream=True)`` then ``await asyncio.create_task(consume(stream))``).

    The contextvars are therefore set lazily on the first pull, in the consuming context, so the set
    and the reset both run there. Otherwise this raised
    ``ValueError: <Token ...> was created in a different Context``.
    """
    from agent_framework import AgentResponseUpdate

    class _StreamingAgent:
        AGENT_PROVIDER_NAME = "test_provider"

        def __init__(self):
            self._id = "streaming_xctx"
            self._name = "Streaming XCtx"
            self._description = "Streaming agent for cross-context consumption"
            self._default_options: dict[str, Any] = {}

        @property
        def id(self):
            return self._id

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._description

        @property
        def default_options(self):
            return self._default_options

        def run(self, messages=None, *, stream: bool = False, session=None, **kwargs):
            if stream:

                async def _stream():
                    yield AgentResponseUpdate(contents=[Content.from_text("Hello ")], role="assistant")
                    yield AgentResponseUpdate(contents=[Content.from_text("World")], role="assistant")

                return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)
            raise NotImplementedError

    class StreamingAgent(AgentTelemetryLayer, _StreamingAgent):  # type: ignore[misc]  # ty: ignore[incompatible-method-override]
        pass

    agent = StreamingAgent()
    span_exporter.clear()

    # Create the stream synchronously in this context, then consume it inside a separate task (a
    # different/copied context) — mirroring how a caller might hand the stream off to be drained.
    stream = agent.run(messages="Hello", stream=True)

    async def _consume(s):
        collected = []
        async for update in s:
            collected.append(update)
        await s.get_final_response()
        return collected

    updates = await asyncio.create_task(_consume(stream))
    assert len(updates) == 2

    spans = span_exporter.get_finished_spans()
    agent_spans = [s for s in spans if s.attributes.get(OtelAttr.OPERATION.value) == OtelAttr.AGENT_INVOKE_OPERATION]  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert len(agent_spans) == 1
    assert agent_spans[0].status.status_code != StatusCode.ERROR


#
# When ``ENABLE_INSTRUMENTATION`` is on (the default) but no OpenTelemetry
# tracer provider has been configured, the global provider is the
# ``ProxyTracerProvider`` which returns non-recording spans. The telemetry
# layers gate sensitive-data serialization on
# ``span.is_recording()`` so that we don't pay the JSON-serialization cost
# when the span is going to be dropped anyway. The tests below verify that
# behavior by patching ``get_tracer`` to return a ``NoOpTracer``.


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_capture_messages_skipped_when_span_not_recording(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Heavy message serialization is skipped when no provider is configured (non-streaming)."""
    from opentelemetry.trace import NoOpTracer

    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]
    span_exporter.clear()

    with (
        patch("agent_framework.observability.get_tracer", return_value=NoOpTracer()),
        patch("agent_framework.observability._capture_message_events_v1_36") as mock_capture_v1_36,
        patch(
            "agent_framework.observability._capture_message_span_attributes_latest_experimental"
        ) as mock_capture_experimental,
        patch("agent_framework.observability._capture_response") as mock_capture_response,
    ):
        response = await client.get_response(messages=messages, options={"model": "Test"})

    assert response is not None
    # Sensitive-data serialization must be skipped because span.is_recording() is False.
    assert mock_capture_v1_36.call_count == 0
    assert mock_capture_experimental.call_count == 0
    # _capture_response still runs so that metric histograms continue to record.
    assert mock_capture_response.call_count == 1


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_streaming_capture_messages_skipped_when_span_not_recording(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Heavy message serialization is skipped when no provider is configured (streaming)."""
    from opentelemetry.trace import NoOpTracer

    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]
    span_exporter.clear()

    with (
        patch("agent_framework.observability.get_tracer", return_value=NoOpTracer()),
        patch("agent_framework.observability._capture_message_events_v1_36") as mock_capture_v1_36,
        patch(
            "agent_framework.observability._capture_message_span_attributes_latest_experimental"
        ) as mock_capture_experimental,
        patch("agent_framework.observability._capture_response") as mock_capture_response,
    ):
        updates: list[ChatResponseUpdate] = []
        stream = client.get_response(messages=messages, stream=True, options={"model": "Test"})
        async for update in stream:
            updates.append(update)
        await stream.get_final_response()

    assert len(updates) == 2
    assert mock_capture_v1_36.call_count == 0
    assert mock_capture_experimental.call_count == 0
    assert mock_capture_response.call_count == 1


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_capture_messages_skipped_when_span_not_recording(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Agent heavy serialization is skipped when no provider is configured (non-streaming)."""
    from opentelemetry.trace import NoOpTracer

    agent = mock_chat_agent()
    span_exporter.clear()

    with (
        patch("agent_framework.observability.get_tracer", return_value=NoOpTracer()),
        patch("agent_framework.observability._capture_message_span_attributes_latest_experimental") as mock_capture,
        patch("agent_framework.observability._capture_response") as mock_capture_response,
    ):
        response = await agent.run("Test message")

    assert response is not None
    assert mock_capture.call_count == 0
    assert mock_capture_response.call_count == 1


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_agent_streaming_capture_messages_skipped_when_span_not_recording(
    mock_chat_agent, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Agent heavy serialization is skipped when no provider is configured (streaming)."""
    from opentelemetry.trace import NoOpTracer

    agent = mock_chat_agent()
    span_exporter.clear()

    with (
        patch("agent_framework.observability.get_tracer", return_value=NoOpTracer()),
        patch("agent_framework.observability._capture_message_span_attributes_latest_experimental") as mock_capture,
        patch("agent_framework.observability._capture_response") as mock_capture_response,
    ):
        updates: list[Any] = []
        stream = agent.run("Test message", stream=True)
        async for update in stream:
            updates.append(update)
        await stream.get_final_response()

    assert len(updates) == 2
    assert mock_capture.call_count == 0
    assert mock_capture_response.call_count == 1


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_chat_capture_messages_called_when_span_recording(
    mock_chat_client, span_exporter: InMemorySpanExporter, enable_sensitive_data
):
    """Sanity check: with a real recording provider, sensitive-data capture still runs."""
    client = mock_chat_client()
    messages = [Message(role="user", contents=["Test"])]
    span_exporter.clear()

    with (
        patch("agent_framework.observability._capture_message_events_v1_36") as mock_capture_v1_36,
        patch(
            "agent_framework.observability._capture_message_span_attributes_latest_experimental"
        ) as mock_capture_experimental,
        patch("agent_framework.observability._capture_response") as mock_capture_response,
    ):
        response = await client.get_response(messages=messages, options={"model": "Test"})

    assert response is not None
    # Each representation is captured once for input and once for output messages.
    assert mock_capture_v1_36.call_count == 2
    assert mock_capture_experimental.call_count == 2
    assert mock_capture_response.call_count == 1
