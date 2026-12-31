# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import base64
import copy
import inspect
import json
import os
import pickle
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Iterator, Mapping, Sequence
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_framework import (
    Agent,
    AgentTriggeredCompactionStrategy,
    Annotation,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    FunctionTool,
    Message,
    ResponseStream,
    SlidingWindowStrategy,
    SupportsChatGetResponse,
    SupportsCodeInterpreterTool,
    SupportsFileSearchTool,
    SupportsImageGenerationTool,
    SupportsMCPTool,
    SupportsWebSearchTool,
    TextSpanRegion,
    TruncationStrategy,
    WorkflowBuilder,
    annotate_message_groups,
    included_messages,
    tool,
)
from agent_framework._sessions import (
    AgentSession,
    InMemoryHistoryProvider,
    SessionContext,
    _filter_approval_control_messages,
)
from agent_framework._types import _get_operation_state
from agent_framework._workflows._checkpoint_encoding import decode_checkpoint_value, encode_checkpoint_value
from agent_framework.exceptions import (
    ChatClientException,
    ChatClientInvalidRequestException,
    ResponseInvalidatedException,
    SettingNotFoundError,
)
from agent_framework.security import SecureAgentConfig
from openai import AsyncOpenAI, BadRequestError, DefaultAsyncHttpxClient
from openai.types.responses import (
    Response,
    ResponseComputerToolCall,
    ResponseComputerToolCallOutputItem,
    ResponseContentPartDoneEvent,
    ResponseErrorEvent,
    ResponseFunctionShellToolCall,
    ResponseFunctionShellToolCallOutput,
    ResponseFunctionToolCall,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputTextAnnotationAddedEvent,
    ResponseStreamEvent,
)
from openai.types.responses.response_incomplete_event import ResponseIncompleteEvent
from openai.types.responses.response_input_item_param import ResponseInputItemParam
from openai.types.responses.response_reasoning_item import ResponseReasoningItem, Summary
from openai.types.responses.response_reasoning_summary_text_delta_event import (
    ResponseReasoningSummaryTextDeltaEvent,
)
from openai.types.responses.response_reasoning_summary_text_done_event import (
    ResponseReasoningSummaryTextDoneEvent,
)
from openai.types.responses.response_reasoning_text_delta_event import (
    ResponseReasoningTextDeltaEvent,
)
from openai.types.responses.response_reasoning_text_done_event import (
    ResponseReasoningTextDoneEvent,
)
from openai.types.responses.response_refusal_delta_event import ResponseRefusalDeltaEvent
from openai.types.responses.response_refusal_done_event import ResponseRefusalDoneEvent
from openai.types.responses.response_text_delta_event import ResponseTextDeltaEvent
from openai.types.responses.response_text_done_event import ResponseTextDoneEvent
from pydantic import BaseModel, TypeAdapter, ValidationError
from pytest import param

from agent_framework_openai import (
    OpenAIChatClient,
    OpenAIChatCompletionClient,
    OpenAIChatOptions,
    RawOpenAIChatClient,
    RawOpenAIChatCompletionClient,
)
from agent_framework_openai._chat_client import OPENAI_LOCAL_SHELL_CALL_ITEM_ID_KEY
from agent_framework_openai._exceptions import OpenAIContentFilterException

_OPENAI_HTTPX = cast(Any, import_module(DefaultAsyncHttpxClient.__mro__[1].__module__.partition(".")[0]))

skip_if_openai_integration_tests_disabled = pytest.mark.skipif(
    os.getenv("OPENAI_API_KEY", "") in ("", "test-dummy-key"),
    reason="No real OPENAI_API_KEY provided; skipping integration tests.",
)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("option_name", "option_value"),
    [
        ("previous_response_id", "resp_existing"),
        ("conversation", "conv_existing"),
    ],
)
async def test_agent_triggered_compaction_rejects_native_service_continuation_aliases(
    stream: bool,
    option_name: str,
    option_value: str,
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    strategy = AgentTriggeredCompactionStrategy(TruncationStrategy(max_n=2, compact_to=1))
    options = cast(OpenAIChatOptions, {"store": False, option_name: option_value})

    with pytest.raises(ChatClientInvalidRequestException, match="service-managed continuation"):
        if stream:
            response_stream = client.get_response(
                [Message(role="user", contents=["Hello"])],
                stream=True,
                options=options,
                compaction_strategy=strategy,
            )
            async for _ in response_stream:
                pass
        else:
            response = client.get_response(
                [Message(role="user", contents=["Hello"])],
                stream=False,
                options=options,
                compaction_strategy=strategy,
            )
            _ = await response


class OutputStruct(BaseModel):
    """A structured output for testing purposes."""

    location: str
    weather: str | None = None


@pytest.mark.parametrize(
    "client_type", [RawOpenAIChatClient, OpenAIChatClient, RawOpenAIChatCompletionClient, OpenAIChatCompletionClient]
)
@pytest.mark.parametrize("azure", [False, True])
@pytest.mark.parametrize("injected", [False, True])
async def test_openai_chat_client_context_ownership(client_type, azure: bool, injected: bool) -> None:
    from azure.core.credentials_async import AsyncTokenCredential

    sdk_client = AsyncOpenAI(api_key="test-key") if injected else None
    credential = MagicMock(spec=AsyncTokenCredential)
    credential.close = AsyncMock()
    kwargs: dict[str, Any] = {"async_client": sdk_client} if injected else {}
    if azure:
        kwargs.update(azure_endpoint="https://test.openai.azure.com", credential=credential)
    else:
        kwargs["api_key"] = "test-key"

    client = client_type(model="test-model", **kwargs)
    with patch.object(client.client, "close", wraps=client.client.close) as close:
        async with client as entered:
            assert entered is client
            close.assert_not_awaited()
        await client.close()
        assert close.await_count == (0 if injected else 1)
    assert client.client.is_closed() is not injected
    credential.close.assert_not_awaited()
    assert "_owns_client" not in client.to_dict()
    assert "_client_closed" not in client.to_dict()
    if sdk_client is not None:
        await sdk_client.close()


class _FakeAsyncEventStream:
    def __init__(self, events: Sequence[object], headers: dict[str, str] | None = None) -> None:
        self._events = events
        self._iterator: Iterator[object] = iter(())
        self._headers = headers or {}

    def __aiter__(self) -> _FakeAsyncEventStream:
        self._iterator = iter(self._events)
        return self

    async def __anext__(self) -> object:
        try:
            return next(self._iterator)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    # The chat client now consumes the streaming response via ``with_raw_response``,
    # which returns a wrapper exposing ``.parse()`` (the underlying iterable) and
    # ``.headers``. The chat client then ``async with``-s the parsed stream so the
    # underlying socket is closed deterministically. Mimic both interfaces here so
    # test mocks remain a single object.
    def parse(self) -> _FakeAsyncEventStream:
        return self

    @property
    def headers(self) -> dict[str, str]:
        return self._headers

    async def __aenter__(self) -> _FakeAsyncEventStream:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object | None,
    ) -> None:
        return None


def _as_chat_response_stream(
    stream: Any,
) -> ResponseStream[ChatResponseUpdate, ChatResponse[None]]:
    return cast("ResponseStream[ChatResponseUpdate, ChatResponse[None]]", stream)


def _response_id_from_token(token: Any) -> str:
    return token["response_id"]


def _as_raw(mock_response: MagicMock, *, headers: dict[str, str] | None = None) -> MagicMock:
    """Make ``mock_response`` look like an OpenAI ``with_raw_response`` wrapper.

    The chat client now calls ``responses.with_raw_response.{create,parse,retrieve}``
    and then ``.parse()`` on the returned wrapper to get the actual response payload,
    plus ``.headers`` to surface the ``x-ms-served-model`` Azure header. Tests still
    patch the underlying ``responses.{create,parse,retrieve}`` methods (the SDK's
    raw-response wrapper internally delegates to these), so the patched return value
    is what our code unwraps. Setting ``mock_response.parse`` to return the mock
    itself lets the existing assertions on ``mock_response.id`` etc. continue to work.
    """
    mock_response.parse = MagicMock(return_value=mock_response)
    mock_response.headers = headers or {}
    return mock_response


class _FakeAsyncEventStreamContext(_FakeAsyncEventStream):
    async def __aenter__(self) -> _FakeAsyncEventStreamContext:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object | None,
    ) -> None:
        return None


async def create_vector_store(
    client: OpenAIChatClient,
) -> tuple[str, Content]:
    """Create a vector store with sample documents for testing."""
    file = await client.client.files.create(
        file=("todays_weather.txt", b"The weather today is sunny with a high of 75F."),
        purpose="user_data",
    )
    vector_store = await client.client.vector_stores.create(
        name="knowledge_base",
        expires_after={"anchor": "last_active_at", "days": 1},
    )
    result = await client.client.vector_stores.files.create_and_poll(
        vector_store_id=vector_store.id,
        file_id=file.id,
        poll_interval_ms=1000,
    )
    if result.last_error is not None:
        raise Exception(f"Vector store file processing failed with status: {result.last_error.message}")

    return file.id, Content.from_hosted_vector_store(vector_store_id=vector_store.id)


async def delete_vector_store(client: OpenAIChatClient, file_id: str, vector_store_id: str) -> None:
    """Delete the vector store after tests."""

    await client.client.vector_stores.delete(vector_store_id=vector_store_id)
    await client.client.files.delete(file_id=file_id)


@tool(approval_mode="never_require")
async def get_weather(location: Annotated[str, "The location as a city name"]) -> str:
    """Get the current weather in a given location."""
    # Implementation of the tool to get weather
    return f"The current weather in {location} is sunny."


def test_init(openai_unit_test_env: dict[str, str]) -> None:
    # Test successful initialization
    openai_responses_client = OpenAIChatClient()

    assert openai_responses_client.model == openai_unit_test_env["OPENAI_MODEL"]
    assert isinstance(openai_responses_client, SupportsChatGetResponse)


def test_service_url() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key", base_url="http://localhost:1234/v1")

    assert client.service_url() == "http://localhost:1234/v1/"


def test_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(OpenAIChatClient.__init__)

    assert "additional_properties" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_raw_openai_chat_client_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(RawOpenAIChatClient.__init__)

    assert "additional_properties" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert "timeout" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_raw_openai_chat_client_accepts_preconfigured_client_with_timeout() -> None:
    """Test that timeout is accepted without error when async_client is pre-provided."""

    mock_client = MagicMock(spec=AsyncOpenAI)
    mock_client.timeout = 5.0

    client = RawOpenAIChatClient(async_client=mock_client, timeout=30.0)
    assert client is not None


def test_agent_accepts_openai_chat_clients() -> None:
    raw_client = RawOpenAIChatClient(api_key="test-api-key", model="test-model")
    raw_agent = Agent(client=raw_client, instructions="test agent")
    assert raw_agent.client is raw_client

    client = OpenAIChatClient(api_key="test-api-key", model="test-model")
    agent = Agent(client=client, instructions="test agent")
    assert agent.client is client


def test_openai_chat_client_supports_all_tool_protocols() -> None:
    assert isinstance(OpenAIChatClient, SupportsCodeInterpreterTool)  # pyrefly: ignore[unsafe-overlap]
    assert isinstance(OpenAIChatClient, SupportsWebSearchTool)  # pyrefly: ignore[unsafe-overlap]
    assert isinstance(OpenAIChatClient, SupportsImageGenerationTool)  # pyrefly: ignore[unsafe-overlap]
    assert isinstance(OpenAIChatClient, SupportsMCPTool)  # pyrefly: ignore[unsafe-overlap]
    assert isinstance(OpenAIChatClient, SupportsFileSearchTool)  # pyrefly: ignore[unsafe-overlap]


def test_protocol_isinstance_with_openai_chat_client_instance() -> None:
    client = object.__new__(OpenAIChatClient)

    assert isinstance(client, SupportsCodeInterpreterTool)  # pyrefly: ignore[unsafe-overlap]
    assert isinstance(client, SupportsWebSearchTool)  # pyrefly: ignore[unsafe-overlap]


def test_openai_chat_client_tool_methods_return_dict() -> None:
    code_tool = OpenAIChatClient.get_code_interpreter_tool()
    assert isinstance(code_tool, dict)
    assert code_tool.get("type") == "code_interpreter"

    web_tool = OpenAIChatClient.get_web_search_tool()
    assert isinstance(web_tool, dict)
    assert web_tool.get("type") == "web_search"


def test_init_prefers_openai_chat_model(monkeypatch, openai_unit_test_env: dict[str, str]) -> None:
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "test_chat_model")

    openai_responses_client = OpenAIChatClient()

    assert openai_responses_client.model == "test_chat_model"


def test_init_validation_fail() -> None:
    # Test successful initialization
    with pytest.raises(ValueError):
        OpenAIChatClient(api_key="34523", model={"test": "dict"})  # type: ignore


def test_init_model_constructor(openai_unit_test_env: dict[str, str]) -> None:
    # Test successful initialization
    model = "test_model"
    openai_responses_client = OpenAIChatClient(model=model)

    assert openai_responses_client.model == model
    assert isinstance(openai_responses_client, SupportsChatGetResponse)


def test_init_with_default_header(openai_unit_test_env: dict[str, str]) -> None:
    default_headers = {"X-Unit-Test": "test-guid"}

    # Test successful initialization
    openai_responses_client = OpenAIChatClient(
        default_headers=default_headers,
    )

    assert openai_responses_client.model == openai_unit_test_env["OPENAI_MODEL"]
    assert isinstance(openai_responses_client, SupportsChatGetResponse)

    # Assert that the default header we added is present in the client's default headers
    for key, value in default_headers.items():
        assert key in openai_responses_client.client.default_headers
        assert openai_responses_client.client.default_headers[key] == value


@pytest.mark.parametrize("exclude_list", [["OPENAI_MODEL"]], indirect=True)
def test_init_with_empty_model(openai_unit_test_env: dict[str, str]) -> None:
    with pytest.raises(SettingNotFoundError):
        OpenAIChatClient()


@pytest.mark.parametrize("exclude_list", [["OPENAI_API_KEY"]], indirect=True)
def test_init_with_empty_api_key(openai_unit_test_env: dict[str, str]) -> None:
    model = "test_model"

    with pytest.raises(SettingNotFoundError):
        OpenAIChatClient(
            model=model,
        )


def test_serialize(openai_unit_test_env: dict[str, str]) -> None:
    default_headers = {"X-Unit-Test": "test-guid"}

    settings = {
        "model": openai_unit_test_env["OPENAI_MODEL"],
        "api_key": openai_unit_test_env["OPENAI_API_KEY"],
        "default_headers": default_headers,
    }

    openai_responses_client = OpenAIChatClient.from_dict(settings)
    dumped_settings = openai_responses_client.to_dict()
    assert dumped_settings["model"] == openai_unit_test_env["OPENAI_MODEL"]
    # Assert that the default header we added is present in the dumped_settings default headers
    for key, value in default_headers.items():
        assert key in dumped_settings["default_headers"]
        assert dumped_settings["default_headers"][key] == value
    # Assert that the 'User-Agent' header is not present in the dumped_settings default headers
    assert "User-Agent" not in dumped_settings["default_headers"]


def test_serialize_with_org_id(openai_unit_test_env: dict[str, str]) -> None:
    settings = {
        "model": openai_unit_test_env["OPENAI_MODEL"],
        "api_key": openai_unit_test_env["OPENAI_API_KEY"],
        "org_id": openai_unit_test_env["OPENAI_ORG_ID"],
    }

    openai_responses_client = OpenAIChatClient.from_dict(settings)
    dumped_settings = openai_responses_client.to_dict()
    assert dumped_settings["model"] == openai_unit_test_env["OPENAI_MODEL"]
    assert dumped_settings["org_id"] == openai_unit_test_env["OPENAI_ORG_ID"]
    # Assert that the 'User-Agent' header is not present in the dumped_settings default headers
    assert "User-Agent" not in dumped_settings.get("default_headers", {})


async def test_get_response_with_invalid_input() -> None:
    """Test get_response with invalid inputs to trigger exception handling."""

    client = OpenAIChatClient(model="invalid-model", api_key="test-key")

    # Test with empty messages which should trigger ChatClientInvalidRequestException
    with pytest.raises(ChatClientInvalidRequestException, match="Messages are required"):
        await client.get_response(messages=[])


async def test_get_response_with_all_parameters() -> None:
    """Test request preparation with a comprehensive parameter set."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    _, run_options, _ = await client._prepare_request(
        messages=[Message(role="user", contents=["Test message"])],
        options={
            "include": ["message.output_text.logprobs"],
            "instructions": "You are a helpful assistant",
            "max_tokens": 100,
            "parallel_tool_calls": True,
            "model": "gpt-4",
            "previous_response_id": "prev-123",
            "reasoning": {"chain_of_thought": "enabled"},
            "service_tier": "auto",
            "response_format": OutputStruct,
            "seed": 42,
            "store": True,
            "temperature": 0.7,
            "tool_choice": "auto",
            "tools": [get_weather],
            "top_p": 0.9,
            "user": "test-user",
            "truncation": "auto",
            "timeout": 30.0,
            "additional_properties": {"custom": "value"},
        },
    )

    assert run_options["include"] == ["message.output_text.logprobs"]
    assert run_options["max_output_tokens"] == 100
    assert run_options["parallel_tool_calls"] is True
    assert run_options["model"] == "gpt-4"
    assert run_options["previous_response_id"] == "prev-123"
    assert run_options["reasoning"] == {"chain_of_thought": "enabled"}
    assert run_options["service_tier"] == "auto"
    assert run_options["text_format"] is OutputStruct
    assert run_options["store"] is True
    assert run_options["temperature"] == 0.7
    assert run_options["tool_choice"] == "auto"
    assert run_options["top_p"] == 0.9
    assert run_options["user"] == "test-user"
    assert run_options["truncation"] == "auto"
    assert run_options["timeout"] == 30.0
    assert run_options["additional_properties"] == {"custom": "value"}
    assert len(run_options["tools"]) == 1
    assert run_options["tools"][0]["type"] == "function"
    assert run_options["tools"][0]["name"] == "get_weather"

    # Verify instructions are passed natively, not as a system message
    assert run_options["instructions"] == "You are a helpful assistant"

    # Verify the input only contains the user message
    assert len(run_options["input"]) == 1
    assert run_options["input"][0]["role"] == "user"
    assert run_options["input"][0]["content"][0]["text"] == "Test message"


@pytest.mark.asyncio
async def test_web_search_tool_with_location() -> None:
    """Test web search tool with location parameters."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test web search tool with location using static method
    web_search_tool = OpenAIChatClient.get_web_search_tool(
        user_location={
            "city": "Seattle",
            "country": "US",
            "region": "WA",
            "timezone": "America/Los_Angeles",
        }
    )

    _, run_options, _ = await client._prepare_request(
        messages=[Message(role="user", contents=["What's the weather?"])],
        options={"tools": [web_search_tool], "tool_choice": "auto"},
    )

    assert run_options["tools"] == [web_search_tool]
    assert run_options["tool_choice"] == "auto"


async def test_code_interpreter_tool_variations() -> None:
    """Test HostedCodeInterpreterTool with and without file inputs."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test code interpreter using static method
    code_tool = OpenAIChatClient.get_code_interpreter_tool()

    _, run_options, _ = await client._prepare_request(
        messages=[Message("user", ["Run some code"])],
        options={"tools": [code_tool]},
    )

    assert run_options["tools"] == [code_tool]

    # Test code interpreter with files using static method
    code_tool_with_files = OpenAIChatClient.get_code_interpreter_tool(file_ids=["file1", "file2"])

    _, run_options, _ = await client._prepare_request(
        messages=[Message(role="user", contents=["Process these files"])],
        options={"tools": [code_tool_with_files]},
    )

    assert run_options["tools"] == [code_tool_with_files]


@pytest.mark.parametrize(
    ("inner_code", "expected_code"),
    [
        ("ResponsibleAIPolicyViolation", "ResponsibleAIPolicyViolation"),
        ("ContentFiltered", "ContentFiltered"),
        ("FutureContentFilterCode", "Unknown"),
    ],
)
async def test_content_filter_exception(inner_code: str, expected_code: str) -> None:
    """Test that content filter errors in get_response are properly handled."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Mock a BadRequestError with content_filter code
    mock_error = BadRequestError(
        message="Content filter error",
        response=MagicMock(status_code=400),
        body={"code": "content_filter", "innererror": {"code": inner_code}},
    )

    with patch.object(client.client.responses, "create", side_effect=mock_error):
        with pytest.raises(OpenAIContentFilterException) as exc_info:
            await client.get_response(messages=[Message(role="user", contents=["Test message"])])

        assert "content error" in str(exc_info.value)
        assert exc_info.value.content_filter_code.value == expected_code
        assert exc_info.value.__cause__ is mock_error


@pytest.mark.asyncio
async def test_hosted_file_search_tool_validation() -> None:
    """Test HostedFileSearchTool validation and request preparation."""

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test file search tool with vector store IDs
    file_search_tool = OpenAIChatClient.get_file_search_tool(vector_store_ids=["vs_123"])

    _, run_options, _ = await client._prepare_request(
        messages=[Message("user", ["Test"])],
        options={"tools": [file_search_tool]},
    )

    assert run_options["tools"] == [file_search_tool]


async def test_chat_message_parsing_with_function_calls() -> None:
    """Test message preparation with function call and function result content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create messages with function call and result content
    function_call = Content.from_function_call(
        call_id="test-call-id",
        name="test_function",
        arguments='{"param": "value"}',
        additional_properties={"fc_id": "test-fc-id"},
    )

    function_result = Content.from_function_result(call_id="test-call-id", result="Function executed successfully")

    messages = [
        Message(role="user", contents=["Call a function"]),
        Message(role="assistant", contents=[function_call]),
        Message(role="tool", contents=[function_result]),
    ]

    prepared_messages = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    assert prepared_messages == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Call a function"}],
        },
        {
            "call_id": "test-call-id",
            "id": "fc_test-fc-id",
            "type": "function_call",
            "name": "test_function",
            "arguments": '{"param": "value"}',
        },
        {
            "call_id": "test-call-id",
            "type": "function_call_output",
            "output": "Function executed successfully",
        },
    ]


async def test_response_format_pydantic_path() -> None:
    """Test get_response structured Pydantic response parsing."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Mock successful parse response
    mock_parsed_response = MagicMock()
    mock_parsed_response.id = "parsed_response_123"
    mock_parsed_response.text = "Parsed response"
    mock_parsed_response.model = "test-model"
    mock_parsed_response.created_at = 1000000000
    mock_parsed_response.metadata = {}
    mock_parsed_response.output = []
    mock_parsed_response.output_parsed = OutputStruct(location="Parsed")
    mock_parsed_response.usage = None
    mock_parsed_response.finish_reason = None
    mock_parsed_response.conversation = None  # No conversation object

    with patch.object(client.client.responses, "create", return_value=_as_raw(mock_parsed_response)):
        response = await client.get_response(
            messages=[Message(role="user", contents=["Test message"])],
            options={"response_format": OutputStruct, "store": True},
        )
        assert response.response_id == "parsed_response_123"
        assert response.conversation_id == "parsed_response_123"
        assert response.model == "test-model"


async def test_response_format_pydantic_path_with_conversation_id() -> None:
    """Test structured Pydantic responses with a service conversation ID."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Mock successful parse response
    mock_parsed_response = MagicMock()
    mock_parsed_response.id = "parsed_response_123"
    mock_parsed_response.text = "Parsed response"
    mock_parsed_response.model = "test-model"
    mock_parsed_response.created_at = 1000000000
    mock_parsed_response.metadata = {}
    mock_parsed_response.output = []
    mock_parsed_response.output_parsed = OutputStruct(location="Parsed")
    mock_parsed_response.usage = None
    mock_parsed_response.finish_reason = None
    mock_parsed_response.conversation = MagicMock()
    mock_parsed_response.conversation.id = "conversation_456"

    with patch.object(client.client.responses, "create", return_value=_as_raw(mock_parsed_response)):
        response = await client.get_response(
            messages=[Message(role="user", contents=["Test message"])],
            options={"response_format": OutputStruct, "store": True},
        )
        assert response.response_id == "parsed_response_123"
        assert response.conversation_id == "conversation_456"
        assert response.model == "test-model"


async def test_response_format_dict_parse_path() -> None:
    """Test get_response response_format parsing path for runtime JSON schema mappings."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    response_format = {"type": "object", "properties": {"answer": {"type": "string"}}}

    mock_response = MagicMock()
    mock_response.id = "response_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.metadata = {}
    mock_response.output_parsed = None
    mock_response.output = []
    mock_response.usage = None
    mock_response.finish_reason = None
    mock_response.conversation = None
    mock_response.status = "completed"

    mock_message_content = MagicMock()
    mock_message_content.type = "output_text"
    mock_message_content.text = '{"answer": "Parsed"}'
    mock_message_content.annotations = []
    mock_message_content.logprobs = None

    mock_message_item = MagicMock()
    mock_message_item.type = "message"
    mock_message_item.content = [mock_message_content]
    mock_response.output = [mock_message_item]

    with patch.object(client.client.responses, "create", return_value=_as_raw(mock_response)):
        response = await client.get_response(
            messages=[Message(role="user", contents=["Test message"])],
            options={"response_format": response_format},
        )

    assert response.response_id == "response_123"
    assert response.value is not None
    assert isinstance(response.value, dict)
    assert response.value["answer"] == "Parsed"


_SERVED_MODEL_HEADER = "x-ms-served-model"


async def test_served_model_header_overrides_response_model() -> None:
    """The ``x-ms-served-model`` Azure response header should overwrite ChatResponse.model."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.id = "response_123"
    mock_response.model = "test-model"  # deployment alias returned in the body
    mock_response.created_at = 1000000000
    mock_response.metadata = {}
    mock_response.output_parsed = None
    mock_response.output = []
    mock_response.usage = None
    mock_response.finish_reason = None
    mock_response.conversation = None
    mock_response.status = "completed"

    raw = _as_raw(mock_response, headers={_SERVED_MODEL_HEADER: "gpt-4o-2024-08-06"})

    with patch.object(client.client.responses, "create", return_value=raw):
        response = await client.get_response(
            messages=[Message(role="user", contents=["Test message"])],
        )

    assert response.model == "gpt-4o-2024-08-06"


async def test_served_model_header_absent_keeps_response_model() -> None:
    """When the served-model header is missing ChatResponse.model should come from the response body."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.id = "response_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.metadata = {}
    mock_response.output_parsed = None
    mock_response.output = []
    mock_response.usage = None
    mock_response.finish_reason = None
    mock_response.conversation = None
    mock_response.status = "completed"

    # _as_raw sets headers to {} by default — i.e. no x-ms-served-model.
    with patch.object(client.client.responses, "create", return_value=_as_raw(mock_response)):
        response = await client.get_response(
            messages=[Message(role="user", contents=["Test message"])],
        )

    assert response.model == "test-model"


async def test_served_model_header_empty_string_does_not_override() -> None:
    """Empty/whitespace header values should not overwrite the response body's model name."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.id = "response_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.metadata = {}
    mock_response.output_parsed = None
    mock_response.output = []
    mock_response.usage = None
    mock_response.finish_reason = None
    mock_response.conversation = None
    mock_response.status = "completed"

    raw = _as_raw(mock_response, headers={_SERVED_MODEL_HEADER: "   "})

    with patch.object(client.client.responses, "create", return_value=raw):
        response = await client.get_response(
            messages=[Message(role="user", contents=["Test message"])],
        )

    assert response.model == "test-model"


async def test_served_model_header_captured_on_pydantic_path() -> None:
    """The served-model header should also be captured for structured Pydantic responses."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_parsed_response = MagicMock()
    mock_parsed_response.id = "parsed_response_123"
    mock_parsed_response.text = "Parsed response"
    mock_parsed_response.model = "test-model"
    mock_parsed_response.created_at = 1000000000
    mock_parsed_response.metadata = {}
    mock_parsed_response.output = []
    mock_parsed_response.output_parsed = OutputStruct(location="Parsed")
    mock_parsed_response.usage = None
    mock_parsed_response.finish_reason = None
    mock_parsed_response.conversation = None

    raw = _as_raw(mock_parsed_response, headers={_SERVED_MODEL_HEADER: "gpt-4o-2024-08-06"})

    with patch.object(client.client.responses, "create", return_value=raw):
        response = await client.get_response(
            messages=[Message(role="user", contents=["Test message"])],
            options={"response_format": OutputStruct, "store": True},
        )

    assert response.model == "gpt-4o-2024-08-06"


async def test_served_model_header_propagated_to_streaming_updates() -> None:
    """In streaming mode the served-model header should overwrite update.model on every chunk."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=1,
            logprobs=[],
            delta="Hello",
        ),
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=2,
            logprobs=[],
            delta=" world",
        ),
    ]

    fake_stream = _FakeAsyncEventStream(events, headers={_SERVED_MODEL_HEADER: "gpt-4o-2024-08-06"})

    with (
        patch.object(client, "_prepare_request", new=AsyncMock(return_value=(client.client, {}, {}))),
        patch.object(client.client.responses, "create", new=AsyncMock(return_value=fake_stream)),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(
            client._inner_get_response(messages=[Message(role="user", contents=["Hi"])], options={}, stream=True)
        )
        updates = [update async for update in stream]

    assert updates, "Expected at least one streaming update"
    for update in updates:
        assert update.model == "gpt-4o-2024-08-06"


class _UnparsedRawResponse:
    """The still-unparsed raw response a telemetry wrapper captures.

    Like ``LegacyAPIResponse``: it exposes ``parse()`` but is not an async iterator.
    """

    def __init__(self, parsed: object) -> None:
        self._parsed = parsed

    def parse(self) -> object:
        return self._parsed


class _BareEventStream:
    """An object that is already the event stream: no ``parse``, nothing to unwrap."""

    def __init__(self, items: Sequence[object]) -> None:
        self._items = list(items)
        self._iterator: Iterator[object] = iter(())

    def __aiter__(self) -> _BareEventStream:
        self._iterator = iter(self._items)
        return self

    async def __anext__(self) -> object:
        try:
            return next(self._iterator)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class _FakeTelemetryStreamWrapper:
    """The wrapper a telemetry instrumentor substitutes for the raw-response wrapper.

    Mirrors the ``AsyncStreamWrapper`` that ``azure-ai-projects`` installs when
    ``AZURE_EXPERIMENTAL_ENABLE_GENAI_TRACING`` is enabled, as observed against
    azure-ai-projects==2.3.0:

    * it exposes neither ``parse`` nor ``headers``;
    * it is the async iterator, and ``__anext__`` delegates to ``stream_async_iter``;
    * because ``with_raw_response.create()`` routes through the instrumented
      ``create``, ``stream_async_iter`` is the still-unparsed raw response
      (a ``LegacyAPIResponse``), which is *not* itself an async iterator.

    So iterating this wrapper as handed over raises ``AttributeError`` until the
    inner raw response is parsed and handed back.
    """

    def __init__(self, stream_async_iter: Any) -> None:
        self.stream_async_iter: Any = stream_async_iter

    def __aiter__(self) -> _FakeTelemetryStreamWrapper:
        self.stream_async_iter = self.stream_async_iter.__aiter__()
        return self

    async def __anext__(self) -> object:
        return await self.stream_async_iter.__anext__()


async def test_streaming_survives_telemetry_wrapped_raw_response() -> None:
    """Streaming should work when tracing replaces the raw-response wrapper.

    Regression test for #7461. The client read ``.headers`` defensively but called
    ``.parse()`` unconditionally, so enabling Azure GenAI tracing raised
    ``AttributeError: 'AsyncStreamWrapper' object has no attribute 'parse'``.

    The telemetry wrapper must stay in the iteration path so it still records
    telemetry, while the raw response it wraps gets parsed into real events.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=1,
            logprobs=[],
            delta="Hello",
        ),
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=2,
            logprobs=[],
            delta=" world",
        ),
    ]

    # The unparsed raw response the instrumentor captured: it has .parse() but is not
    # an async iterator, exactly like LegacyAPIResponse.
    unparsed_raw = _UnparsedRawResponse(_FakeAsyncEventStream(events))
    assert not hasattr(unparsed_raw, "__anext__")

    instrumented = _FakeTelemetryStreamWrapper(unparsed_raw)
    assert not hasattr(instrumented, "parse")
    assert not hasattr(instrumented, "headers")

    with (
        patch.object(client, "_prepare_request", new=AsyncMock(return_value=(client.client, {}, {}))),
        patch.object(client.client.responses.with_raw_response, "create", new=AsyncMock(return_value=instrumented)),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(
            client._inner_get_response(messages=[Message(role="user", contents=["Hi"])], options={}, stream=True)
        )
        updates = [update async for update in stream]

    assert "".join(update.text or "" for update in updates) == "Hello world"
    # The telemetry wrapper stays in the iteration path rather than being bypassed.
    assert isinstance(instrumented.stream_async_iter, _FakeAsyncEventStream)
    # No served-model header is available on an instrumented stream, so updates keep
    # the deployment alias rather than failing.
    assert all(update.model == "test-model" for update in updates)


async def test_streaming_accepts_raw_response_that_is_already_an_event_stream() -> None:
    """An object with no ``parse`` and no wrapped raw response is iterated directly."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=1,
            logprobs=[],
            delta="Hello",
        ),
    ]

    bare = _BareEventStream(events)
    assert not hasattr(bare, "parse")

    with (
        patch.object(client, "_prepare_request", new=AsyncMock(return_value=(client.client, {}, {}))),
        patch.object(client.client.responses.with_raw_response, "create", new=AsyncMock(return_value=bare)),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(
            client._inner_get_response(messages=[Message(role="user", contents=["Hi"])], options={}, stream=True)
        )
        updates = [update async for update in stream]

    assert "".join(update.text or "" for update in updates) == "Hello"


async def test_served_model_header_aggregates_into_final_streaming_response() -> None:
    """Aggregating updates via to_chat_response() should preserve the served-model value."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=1,
            logprobs=[],
            delta="Hello",
        ),
    ]

    fake_stream = _FakeAsyncEventStream(events, headers={_SERVED_MODEL_HEADER: "gpt-4o-2024-08-06"})

    with (
        patch.object(client, "_prepare_request", new=AsyncMock(return_value=(client.client, {}, {}))),
        patch.object(client.client.responses, "create", new=AsyncMock(return_value=fake_stream)),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(
            client._inner_get_response(messages=[Message(role="user", contents=["Hi"])], options={}, stream=True)
        )
        updates = [update async for update in stream]

    final = ChatResponse.from_updates(updates)
    assert final.model == "gpt-4o-2024-08-06"


async def test_served_model_header_absent_in_streaming_updates() -> None:
    """When the header is missing in streaming mode update.model should fall back to the deployment alias."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=1,
            logprobs=[],
            delta="Hello",
        ),
    ]

    fake_stream = _FakeAsyncEventStream(events)  # default empty headers

    with (
        patch.object(client, "_prepare_request", new=AsyncMock(return_value=(client.client, {}, {}))),
        patch.object(client.client.responses, "create", new=AsyncMock(return_value=fake_stream)),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(
            client._inner_get_response(messages=[Message(role="user", contents=["Hi"])], options={}, stream=True)
        )
        updates = [update async for update in stream]

    assert updates, "Expected at least one streaming update"
    for update in updates:
        # Without the header, _parse_chunk_from_openai's default is the client's model name.
        assert update.model == "test-model"


async def test_served_model_header_not_captured_for_streaming_text_format() -> None:
    """Keep the former structured-stream behavior, which did not surface the served-model header."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=1,
            logprobs=[],
            delta="Hello",
        ),
    ]

    # The raw response wrapper exposes a header, but the prior structured streaming path did not.
    fake_stream_ctx = _FakeAsyncEventStreamContext(events)

    with (
        patch.object(
            client,
            "_prepare_request",
            new=AsyncMock(return_value=(client.client, {"text_format": OutputStruct}, {})),
        ),
        patch.object(
            client.client.responses.with_raw_response,
            "create",
            new=AsyncMock(return_value=fake_stream_ctx),
        ),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(
            client._inner_get_response(messages=[Message(role="user", contents=["Hi"])], options={}, stream=True)
        )
        updates = [update async for update in stream]

    assert updates, "Expected at least one streaming update"
    for update in updates:
        # No header override; model stays the deployment alias.
        assert update.model == "test-model"


async def test_streaming_response_without_headers_attribute_does_not_crash() -> None:
    """Regression for #6028.

    Some telemetry instrumentors (e.g. ``azure-ai-projects`` experimental GenAI tracing,
    activated by ``AZURE_EXPERIMENTAL_ENABLE_GENAI_TRACING=true``) monkey-patch
    ``openai.resources.responses.AsyncResponses.create`` at the class level and return
    an ``AsyncStreamWrapper`` whose class genuinely has no ``headers`` attribute. The
    ``with_raw_response.create`` wrapper does not re-wrap the return value
    (``async_to_raw_response_wrapper`` only injects an extra header into the request),
    so ``raw_create_response`` in ``_inner_get_response`` ends up being the wrapper
    itself. Reading ``raw_create_response.headers`` used to raise ``AttributeError``
    and bubble up as ``ChatClientException``, breaking every streaming call. The
    defensive ``getattr(..., "headers", None)`` should now degrade gracefully:
    no served-model surfacing, but the stream still completes.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=1,
            logprobs=[],
            delta="Hello",
        ),
    ]

    class _StreamWrapperWithoutHeaders:
        """Mimics ``azure.ai.projects.telemetry._responses_instrumentor.AsyncStreamWrapper``:
        an async iterator that proxies the stream contents but does not expose ``.headers``.
        ``hasattr(wrapper, "headers")`` returns ``False`` so ``getattr(..., "headers", None)``
        falls through to the default — matching the real instrumentor's class layout.
        """

        def __init__(self, events: Sequence[object]) -> None:
            self._events = events
            self._iterator: Iterator[object] = iter(())

        def __aiter__(self) -> Any:
            self._iterator = iter(self._events)
            return self

        async def __anext__(self) -> object:
            try:
                return next(self._iterator)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        def parse(self) -> Any:
            return self

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            traceback: object | None,
        ) -> None:
            return None

    headerless_stream = _StreamWrapperWithoutHeaders(events)
    # Sanity-check the simulation: the real instrumentor's wrapper genuinely lacks ``.headers``.
    assert not hasattr(headerless_stream, "headers")

    with (
        patch.object(client, "_prepare_request", new=AsyncMock(return_value=(client.client, {}, {}))),
        patch.object(client.client.responses, "create", new=AsyncMock(return_value=headerless_stream)),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(
            client._inner_get_response(messages=[Message(role="user", contents=["Hi"])], options={}, stream=True)
        )
        updates = [update async for update in stream]

    assert updates, "Expected the stream to complete even when the wrapper lacks .headers"
    for update in updates:
        # No header => no override => model stays the deployment alias.
        assert update.model == "test-model"


async def test_streamed_reasoning_function_group_survives_serialization_for_stateless_replay() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    reasoning_done = MagicMock()
    reasoning_done.type = "response.output_item.done"
    reasoning_done.item = MagicMock()
    reasoning_done.item.type = "reasoning"
    reasoning_done.item.id = "rs_streamed"
    reasoning_done.item.encrypted_content = "encrypted-streamed-reasoning"

    function_added = MagicMock()
    function_added.type = "response.output_item.added"
    function_added.output_index = 1
    function_added.item = MagicMock()
    function_added.item.type = "function_call"
    function_added.item.call_id = "call_streamed"
    function_added.item.name = "get_weather"

    function_arguments = MagicMock()
    function_arguments.type = "response.function_call_arguments.delta"
    function_arguments.output_index = 1
    function_arguments.item_id = "fc_streamed"
    function_arguments.delta = '{"location":"Seattle"}'

    events = [
        ResponseReasoningSummaryTextDeltaEvent(
            type="response.reasoning_summary_text.delta",
            item_id="rs_streamed",
            output_index=0,
            sequence_number=1,
            summary_index=0,
            delta="I should check the weather.",
        ),
        reasoning_done,
        function_added,
        function_arguments,
        _completed_response_event("resp_streamed", "function_call"),
    ]
    fake_stream = _FakeAsyncEventStream(events)

    with (
        patch.object(client, "_prepare_request", new=AsyncMock(return_value=(client.client, {}, {}))),
        patch.object(client.client.responses, "create", new=AsyncMock(return_value=fake_stream)),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = client.get_response(
            messages=[Message(role="user", contents=["What's the weather?"])],
            options={},
            stream=True,
        )
        response = await stream.get_final_response()

    session_restored_message = Message.from_json(response.messages[0].to_json())
    workflow_payload = json.loads(json.dumps(encode_checkpoint_value(session_restored_message)))
    restored_message = decode_checkpoint_value(workflow_payload)
    assert isinstance(restored_message, Message)
    reasoning_contents = [content for content in restored_message.contents if content.type == "text_reasoning"]
    assert [(content.id, content.text) for content in reasoning_contents] == [
        ("rs_streamed", "I should check the weather.")
    ]
    assert reasoning_contents[0].protected_data == "encrypted-streamed-reasoning"

    messages = [
        Message(role="user", contents=["What's the weather?"]),
        restored_message,
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_streamed", result="Sunny")],
        ),
    ]
    _, run_options, _ = await client._prepare_request(messages, {"store": False})

    assert run_options["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "What's the weather?"}],
        },
        {
            "type": "reasoning",
            "id": "rs_streamed",
            "summary": [{"type": "summary_text", "text": "I should check the weather."}],
            "encrypted_content": "encrypted-streamed-reasoning",
        },
        {
            "call_id": "call_streamed",
            "id": "fc_streamed",
            "type": "function_call",
            "name": "get_weather",
            "arguments": '{"location":"Seattle"}',
        },
        {
            "call_id": "call_streamed",
            "type": "function_call_output",
            "output": "Sunny",
        },
    ]


def test_streamed_reasoning_text_replays_as_reasoning_content() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    function_call_ids: dict[int, tuple[str, str]] = {}
    seen_reasoning_delta_item_ids: set[str] = set()
    reasoning_delta = ResponseReasoningTextDeltaEvent(
        type="response.reasoning_text.delta",
        content_index=0,
        item_id="rs_reasoning_text",
        output_index=0,
        sequence_number=1,
        delta="Private reasoning text",
    )
    reasoning_done = MagicMock()
    reasoning_done.type = "response.output_item.done"
    reasoning_done.item = MagicMock()
    reasoning_done.item.type = "reasoning"
    reasoning_done.item.id = "rs_reasoning_text"
    reasoning_done.item.encrypted_content = "encrypted-reasoning-text"

    response = ChatResponse.from_updates([
        client._parse_chunk_from_openai(
            event,
            {"openai": {"logprobs": []}, "logprobs": []},
            function_call_ids,
            seen_reasoning_delta_item_ids,
        )
        for event in (reasoning_delta, reasoning_done)
    ])
    prepared = client._prepare_messages_for_openai(
        response.messages,
        request_uses_service_side_storage=False,
    )

    assert prepared == [
        {
            "type": "reasoning",
            "id": "rs_reasoning_text",
            "summary": [],
            "content": [{"type": "reasoning_text", "text": "Private reasoning text"}],
            "encrypted_content": "encrypted-reasoning-text",
        }
    ]


def _streamed_reasoning_text_events(event_kind: str) -> tuple[list[object], str, str, str]:
    cases = {
        "delta": ("rs_streamed_reasoning", "Streamed private reasoning", "encrypted-streamed-reasoning"),
        "fallback": ("rs_fallback_reasoning", "Fallback private reasoning", "encrypted-fallback-reasoning"),
        "snapshot": ("rs_snapshot_reasoning", "Snapshot private reasoning", "encrypted-snapshot-reasoning"),
    }
    item_id, text, encrypted_content = cases[event_kind]

    if event_kind == "snapshot":
        reasoning_content = MagicMock()
        reasoning_content.text = text
        reasoning_item = MagicMock()
        reasoning_item.type = "reasoning"
        reasoning_item.id = item_id
        reasoning_item.content = [reasoning_content]
        reasoning_item.summary = []
        reasoning_item.encrypted_content = encrypted_content
        reasoning_added = MagicMock()
        reasoning_added.type = "response.output_item.added"
        reasoning_added.output_index = 0
        reasoning_added.item = reasoning_item
        return [reasoning_added], item_id, text, encrypted_content

    if event_kind == "delta":
        text_event: object = ResponseReasoningTextDeltaEvent(
            type="response.reasoning_text.delta",
            content_index=0,
            item_id=item_id,
            output_index=0,
            sequence_number=1,
            delta=text,
        )
    else:
        text_event = ResponseReasoningTextDoneEvent(
            type="response.reasoning_text.done",
            content_index=0,
            item_id=item_id,
            output_index=0,
            sequence_number=1,
            text=text,
        )
    reasoning_done = MagicMock()
    reasoning_done.type = "response.output_item.done"
    reasoning_done.item = MagicMock()
    reasoning_done.item.type = "reasoning"
    reasoning_done.item.id = item_id
    reasoning_done.item.encrypted_content = encrypted_content
    return [text_event, reasoning_done], item_id, text, encrypted_content


@pytest.mark.parametrize("event_kind", ["delta", "fallback", "snapshot"])
async def test_streamed_reasoning_text_is_stored_once_and_replayed(event_kind: str) -> None:
    """The public streaming client stores reasoning text once and replays it as reasoning content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    events, item_id, text, encrypted_content = _streamed_reasoning_text_events(event_kind)
    streamed_response = _FakeAsyncEventStream(events)

    follow_up_response = MagicMock()
    follow_up_response.output_parsed = None
    follow_up_response.metadata = {}
    follow_up_response.usage = None
    follow_up_response.id = "resp-follow-up"
    follow_up_response.model = "test-model"
    follow_up_response.created_at = 1000000001
    follow_up_response.status = "completed"
    follow_up_response.finish_reason = "stop"
    follow_up_response.incomplete = None
    follow_up_response.conversation = None
    follow_up_response.output = []

    with patch.object(
        client.client.responses,
        "create",
        new=AsyncMock(side_effect=[streamed_response, _as_raw(follow_up_response)]),
    ) as mock_create:
        stream = client.get_response(
            [Message(role="user", contents=["Think about this"])],
            options={"store": False},
            stream=True,
        )
        response = await stream.get_final_response()

        reasoning = response.messages[0].contents[0]
        assert reasoning.text == text
        assert {k: v for k, v in reasoning.additional_properties.items() if k != "core"} == {
            "openai": {"reasoning_text": True, "item_id": item_id, "content_index": 0},
            "reasoning_text": True,
        }

        await client.get_response(
            [
                Message(role="user", contents=["Think about this"]),
                *response.messages,
                Message(role="user", contents=["Continue"]),
            ],
            options={"store": False},
        )

    replayed_reasoning = [
        item for item in mock_create.call_args_list[1].kwargs["input"] if item.get("type") == "reasoning"
    ]
    assert replayed_reasoning == [
        {
            "type": "reasoning",
            "id": item_id,
            "summary": [],
            "encrypted_content": encrypted_content,
            "content": [{"type": "reasoning_text", "text": text}],
        }
    ]


def test_streamed_encrypted_reasoning_without_visible_text_is_replayable() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    reasoning_done = MagicMock()
    reasoning_done.type = "response.output_item.done"
    reasoning_done.item = MagicMock()
    reasoning_done.item.type = "reasoning"
    reasoning_done.item.id = "rs_encrypted_only"
    reasoning_done.item.encrypted_content = "encrypted-only"

    update = client._parse_chunk_from_openai(reasoning_done, {}, {})
    response = ChatResponse.from_updates([update])

    assert [(content.id, content.text, content.protected_data) for content in response.messages[0].contents] == [
        ("rs_encrypted_only", "", "encrypted-only")
    ]


def test_streamed_summary_and_reasoning_text_replay_as_one_provider_item() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    function_call_ids: dict[int, tuple[str, str]] = {}
    seen_reasoning_delta_item_ids: set[str] = set()
    summary_delta = ResponseReasoningSummaryTextDeltaEvent(
        type="response.reasoning_summary_text.delta",
        item_id="rs_mixed",
        output_index=0,
        sequence_number=1,
        summary_index=0,
        delta="Visible summary",
    )
    reasoning_delta = ResponseReasoningTextDeltaEvent(
        type="response.reasoning_text.delta",
        content_index=0,
        item_id="rs_mixed",
        output_index=0,
        sequence_number=2,
        delta="Private reasoning",
    )
    reasoning_done = MagicMock()
    reasoning_done.type = "response.output_item.done"
    reasoning_done.item = MagicMock()
    reasoning_done.item.type = "reasoning"
    reasoning_done.item.id = "rs_mixed"
    reasoning_done.item.encrypted_content = "encrypted-mixed"

    response = ChatResponse.from_updates([
        client._parse_chunk_from_openai(
            event,
            {},
            function_call_ids,
            seen_reasoning_delta_item_ids,
        )
        for event in (summary_delta, reasoning_delta, reasoning_done)
    ])
    reasoning_contents = response.messages[0].contents
    assert [
        (content.text, {k: v for k, v in content.additional_properties.items() if k != "core"})
        for content in reasoning_contents
    ] == [
        ("Visible summary", {"openai": {"item_id": "rs_mixed", "summary_index": 0}}),
        (
            "Private reasoning",
            {
                "openai": {"reasoning_text": True, "item_id": "rs_mixed", "content_index": 0},
                "reasoning_text": True,
            },
        ),
    ]
    assert reasoning_contents[1].protected_data == "encrypted-mixed"

    prepared = client._prepare_messages_for_openai(
        response.messages,
        request_uses_service_side_storage=False,
    )
    assert prepared == [
        {
            "type": "reasoning",
            "id": "rs_mixed",
            "summary": [{"type": "summary_text", "text": "Visible summary"}],
            "content": [{"type": "reasoning_text", "text": "Private reasoning"}],
            "encrypted_content": "encrypted-mixed",
        }
    ]


async def test_streaming_text_format_preserves_final_structured_output() -> None:
    """Streaming structured output should still parse into the final ChatResponse value."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="text_item",
            output_index=0,
            sequence_number=1,
            logprobs=[],
            delta='{"location":"Seattle","weather":"Sunny"}',
        ),
    ]

    fake_stream_ctx = _FakeAsyncEventStreamContext(events)

    with (
        patch.object(
            client,
            "_prepare_request",
            new=AsyncMock(
                return_value=(
                    client.client,
                    {"text_format": OutputStruct},
                    {"response_format": OutputStruct},
                )
            ),
        ),
        patch.object(
            client.client.responses.with_raw_response,
            "create",
            new=AsyncMock(return_value=fake_stream_ctx),
        ),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = client.get_response(
            messages=[Message(role="user", contents=["Hi"])],
            options={"response_format": OutputStruct},
            stream=True,
        )
        response = await stream.get_final_response()

    assert response.model == "test-model"
    assert response.value == OutputStruct(location="Seattle", weather="Sunny")


def _structured_response_payload(
    text: str,
    *,
    filtered: bool = False,
    incomplete_reason: str | None = None,
    phase: str | None = None,
) -> dict[str, Any]:
    """Build a synthetic Responses payload for structured-output parsing tests."""
    if filtered:
        incomplete_reason = "content_filter"
    output_item: dict[str, Any] = {
        "id": "msg_structured",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    if phase is not None:
        output_item["phase"] = phase
    response: dict[str, Any] = {
        "id": "resp_structured",
        "object": "response",
        "created_at": 1,
        "model": "test-model",
        "status": "incomplete" if incomplete_reason else "completed",
        "output": [output_item],
    }
    if incomplete_reason:
        response["incomplete_details"] = {"reason": incomplete_reason}
    return response


def _structured_response_sse(payload: dict[str, Any]) -> str:
    """Build synthetic Responses SSE events for one structured output message."""
    output_item = payload["output"][0]
    response_created = {
        **payload,
        "status": "in_progress",
        "output": [],
    }
    output_item_added = {
        **output_item,
        "status": "in_progress",
        "content": [],
    }
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": response_created},
        {"type": "response.output_item.added", "output_index": 0, "item": output_item_added},
    ]
    for content_index, content in enumerate(output_item["content"]):
        text = content["text"]
        events.extend([
            {
                "type": "response.content_part.added",
                "item_id": output_item["id"],
                "output_index": 0,
                "content_index": content_index,
                "part": {"type": "output_text", "text": "", "annotations": []},
            },
            {
                "type": "response.output_text.delta",
                "item_id": output_item["id"],
                "output_index": 0,
                "content_index": content_index,
                "delta": text,
                "logprobs": [],
            },
            {
                "type": "response.output_text.done",
                "item_id": output_item["id"],
                "output_index": 0,
                "content_index": content_index,
                "text": text,
                "logprobs": [],
            },
            {
                "type": "response.content_part.done",
                "item_id": output_item["id"],
                "output_index": 0,
                "content_index": content_index,
                "part": content,
            },
        ])
    events.extend([
        {"type": "response.output_item.done", "output_index": 0, "item": output_item},
        {
            "type": "response.incomplete" if payload["status"] == "incomplete" else "response.completed",
            "response": payload,
        },
    ])
    return "".join(
        f"data: {json.dumps({**event, 'sequence_number': number})}\n\n" for number, event in enumerate(events)
    )


@pytest.mark.parametrize("streaming", [False, True])
async def test_pydantic_response_format_preserves_content_filter_outcome(streaming: bool) -> None:
    """A filtered, truncated structured response must retain its filter outcome, not raise a parse error."""
    text = '{"location":"Seattle","weather":"par'
    payload = _structured_response_payload(text, filtered=True)
    body = _structured_response_sse(payload) if streaming else None
    request_bodies: list[dict[str, Any]] = []

    def handler(request: Any) -> Any:
        request_bodies.append(json.loads(request.content))
        if body is not None:
            return _OPENAI_HTTPX.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return _OPENAI_HTTPX.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        client = OpenAIChatClient(model="test-model", async_client=api)
        response: ChatResponse[Any] | None = None
        actual_error: ChatClientException | None = None
        try:
            if streaming:
                stream = client.get_response(
                    [Message(role="user", contents=["hi"])],
                    options={"response_format": OutputStruct},
                    stream=True,
                )
                _ = [update async for update in stream]
                response = await stream.get_final_response()
            else:
                response = await client.get_response(
                    [Message(role="user", contents=["hi"])],
                    options={"response_format": OutputStruct},
                )
        except ChatClientException as ex:
            actual_error = ex

    assert response is not None, f"expected a content_filter response; actual error: {actual_error!r}"
    assert response.finish_reason == "content_filter"
    assert response.value is None
    assert request_bodies[0]["text"]["format"]["type"] == "json_schema"
    assert request_bodies[0]["text"]["format"]["strict"] is True
    assert request_bodies[0]["text"]["format"]["name"] == "OutputStruct"


@pytest.mark.parametrize("streaming", [False, True])
async def test_agent_run_pydantic_response_format_preserves_content_filter(streaming: bool) -> None:
    """Agent.run must not reapply structured parsing after a filtered chat response."""
    payload = _structured_response_payload('{"location":"Seattle","weather":"par', filtered=True)
    body = _structured_response_sse(payload) if streaming else None

    def handler(_: Any) -> Any:
        if body is not None:
            return _OPENAI_HTTPX.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return _OPENAI_HTTPX.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        agent = Agent(
            client=OpenAIChatClient(model="test-model", async_client=api),
            name="test-agent",
        )
        response: Any = None
        actual_error: ChatClientException | None = None
        try:
            if streaming:
                stream = agent.run(
                    "hi",
                    options={"response_format": OutputStruct},
                    stream=True,
                )
                _ = [update async for update in stream]
                response = await stream.get_final_response()
            else:
                response = await agent.run(
                    "hi",
                    options={"response_format": OutputStruct},
                )
        except ChatClientException as ex:
            actual_error = ex

    assert response is not None, (
        f"expected Agent.run to preserve the content_filter response; actual error: {actual_error!r}"
    )
    assert response.finish_reason == "content_filter"
    assert response.value is None


@pytest.mark.parametrize("use_agent", [False, True])
@pytest.mark.parametrize(
    ("text", "expected_value"),
    [
        ('{"location":"Seattle","weather":"par', None),
        ('{"location":"Seattle","weather":"Sunny"}', OutputStruct(location="Seattle", weather="Sunny")),
    ],
)
async def test_streaming_pydantic_response_format_preserves_token_limited_outcome(
    use_agent: bool, text: str, expected_value: OutputStruct | None
) -> None:
    """A token-limited structured stream keeps its text and finish reason; truncated JSON fails only on value."""
    body = _structured_response_sse(_structured_response_payload(text, incomplete_reason="max_output_tokens"))

    def handler(_: Any) -> Any:
        return _OPENAI_HTTPX.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        client = OpenAIChatClient(model="test-model", async_client=api)
        stream: Any
        if use_agent:
            stream = Agent(client=client, name="test-agent").run(
                "hi", options={"response_format": OutputStruct}, stream=True
            )
        else:
            stream = client.get_response(
                [Message(role="user", contents=["hi"])],
                options={"response_format": OutputStruct},
                stream=True,
            )
        response: Any = None
        actual_error: ChatClientException | None = None
        try:
            _ = [update async for update in stream]
            response = await stream.get_final_response()
        except ChatClientException as ex:
            actual_error = ex

    assert response is not None, f"expected a length response; actual error: {actual_error!r}"
    assert response.finish_reason == "length"
    assert response.text == text
    if expected_value is None:
        with pytest.raises(ValidationError):
            _ = response.value
    else:
        assert response.value == expected_value


@pytest.mark.parametrize("text", [None, "Checking the forecast."])
def test_token_limited_turn_without_final_answer_has_no_structured_value(text: str | None) -> None:
    """A cut-off turn with no final answer must not parse its commentary or reuse an earlier turn's value."""
    payload = _structured_response_payload(text or "", incomplete_reason="max_output_tokens", phase="commentary")
    if text is None:
        payload["output"] = []
    payload.update(parallel_tool_calls=True, tool_choice="auto", tools=[])
    terminal_event = ResponseIncompleteEvent.model_validate({
        "type": "response.incomplete",
        "sequence_number": 1,
        "response": payload,
    })
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    response = client._finalize_function_invocation_updates(
        [
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle","weather":"Sunny"}')],
                role="assistant",
                message_id="earlier-turn",
                finish_reason="tool_calls",
            ),
            ChatResponseUpdate(
                contents=[Content.from_text(text)] if text else [],
                role="assistant",
                message_id="msg_structured",
                finish_reason="length",
                raw_representation=terminal_event,
            ),
        ],
        response_format=OutputStruct,
    )

    assert response.finish_reason == "length"
    assert response.value is None


def test_filtered_function_invocation_response_skips_structured_parse() -> None:
    """The outer function-invocation finalizer must not parse filtered output."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    response = client._finalize_function_invocation_updates(
        [
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle","weather":"par')],
                finish_reason="content_filter",
            )
        ],
        response_format=OutputStruct,
    )

    assert response.finish_reason == "content_filter"
    actual_error: Exception | None = None
    try:
        value = response.value
    except Exception as ex:
        actual_error = ex
        value = None
    assert actual_error is None, f"expected filtered value to remain None; actual parse error: {actual_error!r}"
    assert value is None


def test_function_invocation_uses_final_non_null_finish_reason() -> None:
    """A later successful model turn retains structured parsing after a filtered tool turn."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    response = client._finalize_function_invocation_updates(
        [
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle","weather":"par')],
                message_id="filtered-turn",
                finish_reason="content_filter",
            ),
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle","weather":"Sunny"}')],
                message_id="final-turn",
                finish_reason="stop",
            ),
        ],
        response_format=OutputStruct,
    )

    assert response.finish_reason == "stop"
    assert response.value == OutputStruct(location="Seattle", weather="Sunny")


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("text", "expected_value"),
    [
        ('{"location":"Seattle","weather":"Sunny"}', OutputStruct(location="Seattle", weather="Sunny")),
        ('{"location":"Seattle","weather":', None),
    ],
)
async def test_pydantic_response_format_preserves_normal_validation(
    streaming: bool, text: str, expected_value: OutputStruct | None
) -> None:
    """Normal structured responses still validate, including malformed completed output."""
    payload = _structured_response_payload(text)
    body = _structured_response_sse(payload) if streaming else None
    request_bodies: list[dict[str, Any]] = []

    def handler(request: Any) -> Any:
        request_bodies.append(json.loads(request.content))
        if body is not None:
            return _OPENAI_HTTPX.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return _OPENAI_HTTPX.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        client = OpenAIChatClient(model="test-model", async_client=api)
        if expected_value is None:
            if streaming:
                stream = client.get_response(
                    [Message(role="user", contents=["hi"])],
                    options={"response_format": OutputStruct},
                    stream=True,
                )
                with pytest.raises(ChatClientException):
                    _ = [update async for update in stream]
                    await stream.get_final_response()
            else:
                with pytest.raises(ChatClientException):
                    await client.get_response(
                        [Message(role="user", contents=["hi"])],
                        options={"response_format": OutputStruct},
                    )
        elif streaming:
            stream = client.get_response(
                [Message(role="user", contents=["hi"])],
                options={"response_format": OutputStruct},
                stream=True,
            )
            _ = [update async for update in stream]
            response = await stream.get_final_response()
            assert response.value == expected_value
        else:
            response = await client.get_response(
                [Message(role="user", contents=["hi"])],
                options={"response_format": OutputStruct},
            )
            assert response.value == expected_value

    assert request_bodies[0]["text"]["format"]["type"] == "json_schema"
    assert request_bodies[0]["text"]["format"]["strict"] is True
    assert request_bodies[0]["text"]["format"]["name"] == "OutputStruct"


@pytest.mark.parametrize("streaming", [False, True])
async def test_pydantic_response_format_retains_sdk_parsed_value(streaming: bool) -> None:
    """Retain the SDK-selected parsed model instead of reparsing concatenated output text."""
    expected = OutputStruct(location="Seattle", weather="Sunny")
    payload = _structured_response_payload(expected.model_dump_json())
    payload["output"][0]["content"].append({
        "type": "output_text",
        "text": OutputStruct(location="Paris", weather="Cloudy").model_dump_json(),
        "annotations": [],
    })
    body = _structured_response_sse(payload) if streaming else None

    def handler(_: Any) -> Any:
        if body is not None:
            return _OPENAI_HTTPX.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return _OPENAI_HTTPX.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        client = OpenAIChatClient(model="test-model", async_client=api)
        if streaming:
            stream = client.get_response(
                [Message(role="user", contents=["hi"])],
                options={"response_format": OutputStruct},
                stream=True,
            )
            _ = [update async for update in stream]
            response = await stream.get_final_response()
        else:
            response = await client.get_response(
                [Message(role="user", contents=["hi"])],
                options={"response_format": OutputStruct},
            )

    actual_error: Exception | None = None
    try:
        actual_value = response.value
    except Exception as ex:
        actual_error = ex
        actual_value = None
    assert actual_value == expected, f"expected SDK-parsed value {expected!r}; got {actual_value!r} ({actual_error!r})"


@pytest.mark.parametrize("streaming", [False, True])
async def test_agent_run_pydantic_response_format_retains_sdk_parsed_value(streaming: bool) -> None:
    """Agent.run keeps the SDK-selected model for multi-part structured responses."""
    expected = OutputStruct(location="Seattle", weather="Sunny")
    payload = _structured_response_payload(expected.model_dump_json())
    payload["output"][0]["content"].append({
        "type": "output_text",
        "text": OutputStruct(location="Paris", weather="Cloudy").model_dump_json(),
        "annotations": [],
    })
    body = _structured_response_sse(payload) if streaming else None

    def handler(_: Any) -> Any:
        if body is not None:
            return _OPENAI_HTTPX.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return _OPENAI_HTTPX.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        agent = Agent(
            client=OpenAIChatClient(model="test-model", async_client=api),
            name="test-agent",
        )
        if streaming:
            stream = agent.run("hi", options={"response_format": OutputStruct}, stream=True)
            _ = [update async for update in stream]
            response = await stream.get_final_response()
        else:
            response = await agent.run("hi", options={"response_format": OutputStruct})

    actual_error: Exception | None = None
    try:
        actual_value = response.value
    except Exception as ex:
        actual_error = ex
        actual_value = None
    assert actual_value == expected, f"expected Agent.run value {expected!r}; got {actual_value!r} ({actual_error!r})"


@pytest.mark.parametrize("streaming", [False, True])
async def test_pydantic_response_format_skips_commentary_phase(streaming: bool) -> None:
    """The SDK ignores commentary-phase text when parsing a structured response."""
    text = "Let me check that for you."
    payload = _structured_response_payload(text, phase="commentary")
    body = _structured_response_sse(payload) if streaming else None

    def handler(_: Any) -> Any:
        if body is not None:
            return _OPENAI_HTTPX.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return _OPENAI_HTTPX.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        client = OpenAIChatClient(model="test-model", async_client=api)
        if streaming:
            stream = client.get_response(
                [Message(role="user", contents=["hi"])],
                options={"response_format": OutputStruct},
                stream=True,
            )
            _ = [update async for update in stream]
            response = await stream.get_final_response()
        else:
            response = await client.get_response(
                [Message(role="user", contents=["hi"])],
                options={"response_format": OutputStruct},
            )

    assert response.finish_reason == "stop"
    assert response.text == text


def test_pydantic_response_format_skips_commentary_for_legacy_sdk_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep commentary out of parsing when the installed SDK has no phase-aware parser."""
    from openai import Omit

    parsing = import_module("openai.lib._parsing._responses")
    chat_client_module = import_module("agent_framework_openai._chat_client")
    sdk_parse_response = parsing.parse_response

    def legacy_parse_response(*, text_format: Any, input_tools: Any, response: Any) -> Any:
        if not isinstance(text_format, Omit) and any(
            item.type == "message" and getattr(item, "phase", None) not in (None, "final_answer")
            for item in response.output
        ):
            raise ValueError("legacy SDK parser attempted to parse commentary text")
        return sdk_parse_response(text_format=text_format, input_tools=input_tools, response=response)

    monkeypatch.setattr(parsing, "parse_response", legacy_parse_response)
    monkeypatch.setattr(chat_client_module, "signature", lambda _: inspect.Signature())

    payload = _structured_response_payload('{"location":"Seattle","weather":"Sunny"}')
    payload.update({"parallel_tool_calls": False, "tool_choice": "auto", "tools": []})
    final_answer = payload["output"][0]
    final_answer["phase"] = "final_answer"
    commentary = copy.deepcopy(final_answer)
    commentary["id"] = "msg_commentary"
    commentary["phase"] = "commentary"
    commentary["content"][0]["text"] = "This commentary is not JSON."
    payload["output"] = [commentary, final_answer]

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    parsed_response: Any = None
    actual_error: Exception | None = None
    try:
        parsed_response = client._parse_response_with_format(
            Response.model_validate(payload),
            OutputStruct,
        )
    except Exception as ex:
        actual_error = ex

    assert actual_error is None, f"expected legacy parser to skip commentary; actual error: {actual_error!r}"
    assert parsed_response.output_parsed == OutputStruct(location="Seattle", weather="Sunny")
    assert len(parsed_response.output) == 2
    assert getattr(parsed_response.output[0], "phase", None) == "commentary"


async def test_pydantic_response_format_does_not_eagerly_parse_background_poll() -> None:
    """An in-progress background response may contain partial structured output."""
    payload = _structured_response_payload('{"location":"Seattle","weather":"par')
    payload["status"] = "in_progress"

    def handler(_: Any) -> Any:
        return _OPENAI_HTTPX.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        client = OpenAIChatClient(model="test-model", async_client=api)
        options: OpenAIChatOptions[OutputStruct] = {
            "response_format": OutputStruct,
            "continuation_token": {"response_id": "resp_structured"},
        }
        response = await client.get_response(
            [Message(role="user", contents=["hi"])],
            options=options,
        )

    assert response.continuation_token is not None
    assert response.text == '{"location":"Seattle","weather":"par'


async def test_pydantic_response_format_does_not_eagerly_parse_background_create() -> None:
    """A fresh background create may return partial JSON and a continuation token."""
    payload = _structured_response_payload('{"location":"Seattle","weather":"par')
    payload["status"] = "in_progress"

    def handler(_: Any) -> Any:
        return _OPENAI_HTTPX.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as api:
        client = OpenAIChatClient(model="test-model", async_client=api)
        options: OpenAIChatOptions[OutputStruct] = {"response_format": OutputStruct, "background": True}
        response: ChatResponse[Any] | None = None
        actual_error: ChatClientException | None = None
        try:
            response = await client.get_response(
                [Message(role="user", contents=["hi"])],
                options=options,
            )
        except ChatClientException as ex:
            actual_error = ex

    assert response is not None, f"expected a background continuation response; actual error: {actual_error!r}"
    assert response.continuation_token is not None
    assert response.text == '{"location":"Seattle","weather":"par'


async def test_bad_request_error_non_content_filter() -> None:
    """Test get_response BadRequestError without content_filter."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Mock a BadRequestError without content_filter code
    mock_error = BadRequestError(
        message="Invalid request",
        response=MagicMock(),
        body={"error": {"code": "invalid_request", "message": "Invalid request"}},
    )
    mock_error.code = "invalid_request"

    with patch.object(client.client.responses, "create", side_effect=mock_error):
        with pytest.raises(ChatClientException) as exc_info:
            await client.get_response(
                messages=[Message(role="user", contents=["Test message"])],
                options={"response_format": OutputStruct},
            )

        assert "failed to complete the prompt" in str(exc_info.value)


@pytest.mark.parametrize(
    ("inner_code", "expected_code"),
    [
        ("ResponsibleAIPolicyViolation", "ResponsibleAIPolicyViolation"),
        ("ContentFiltered", "ContentFiltered"),
        ("FutureContentFilterCode", "Unknown"),
    ],
)
async def test_streaming_content_filter_exception_handling(inner_code: str, expected_code: str) -> None:
    """Test that content filter errors in get_response(..., stream=True) are properly handled."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_error = BadRequestError(
        message="Content filtered in stream",
        response=MagicMock(status_code=400),
        body={"code": "content_filter", "innererror": {"code": inner_code}},
    )

    with patch.object(client.client.responses, "create", side_effect=mock_error):
        with pytest.raises(OpenAIContentFilterException, match="service encountered a content error") as exc_info:
            response_stream = client.get_response(stream=True, messages=[Message(role="user", contents=["Test"])])
            async for _ in response_stream:
                break

        assert exc_info.value.content_filter_code.value == expected_code
        assert exc_info.value.__cause__ is mock_error


def test_response_content_creation_with_annotations() -> None:
    """Test _parse_response_from_openai with different annotation types."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a mock response with annotated text content
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    # Create mock annotation
    mock_annotation = MagicMock()
    mock_annotation.type = "file_citation"
    mock_annotation.file_id = "file_123"
    mock_annotation.filename = "document.pdf"
    mock_annotation.index = 0

    mock_message_content = MagicMock()
    mock_message_content.type = "output_text"
    mock_message_content.text = "Text with annotations."
    mock_message_content.annotations = [mock_annotation]

    mock_message_item = MagicMock()
    mock_message_item.type = "message"
    mock_message_item.content = [mock_message_content]

    mock_response.output = [mock_message_item]

    with patch.object(client, "_get_metadata_from_response", return_value={}):
        response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

        assert len(response.messages[0].contents) >= 1
        assert response.messages[0].contents[0].type == "text"
        assert response.messages[0].contents[0].text == "Text with annotations."
        assert response.messages[0].contents[0].annotations is not None


def test_response_content_creation_with_refusal() -> None:
    """Test _parse_response_from_openai with refusal content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a mock response with refusal content
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_refusal_content = MagicMock()
    mock_refusal_content.type = "refusal"
    mock_refusal_content.refusal = "I cannot provide that information."

    mock_message_item = MagicMock()
    mock_message_item.type = "message"
    mock_message_item.content = [mock_refusal_content]

    mock_response.output = [mock_message_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 1
    assert response.messages[0].contents[0].type == "text"
    assert response.messages[0].contents[0].text == "I cannot provide that information."
    assert response.messages[0].contents[0].additional_properties == {
        "core": {"model_output_kind": "refusal"},
        "model_output_kind": "refusal",
    }


def test_streaming_refusal_delta_creates_marked_text() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    event = MagicMock()
    event.type = "response.refusal.delta"
    event.delta = "I cannot help with that."

    update = client._parse_chunk_from_openai(event, {}, {})

    assert len(update.contents) == 1
    assert update.contents[0].type == "text"
    assert update.contents[0].text == "I cannot help with that."
    assert update.contents[0].additional_properties == {
        "core": {"model_output_kind": "refusal"},
        "model_output_kind": "refusal",
    }


@pytest.mark.parametrize(
    ("delta_event", "done_event", "expected_properties"),
    [
        (
            ResponseTextDeltaEvent(
                type="response.output_text.delta",
                content_index=0,
                item_id="message_1",
                output_index=0,
                sequence_number=1,
                delta="Hello ",
                logprobs=[],
            ),
            ResponseTextDoneEvent(
                type="response.output_text.done",
                content_index=0,
                item_id="message_1",
                output_index=0,
                sequence_number=2,
                text="Hello world",
                logprobs=[],
            ),
            {"openai": {"item_id": "message_1", "content_index": 0, "logprobs": []}, "logprobs": []},
        ),
        (
            ResponseRefusalDeltaEvent(
                type="response.refusal.delta",
                content_index=0,
                item_id="message_2",
                output_index=0,
                sequence_number=1,
                delta="I cannot ",
            ),
            ResponseRefusalDoneEvent(
                type="response.refusal.done",
                content_index=0,
                item_id="message_2",
                output_index=0,
                sequence_number=2,
                refusal="I cannot help.",
            ),
            {
                "core": {"model_output_kind": "refusal"},
                "model_output_kind": "refusal",
                "openai": {"item_id": "message_2", "content_index": 0},
            },
        ),
    ],
)
def test_streaming_text_done_events_replace_deltas(
    delta_event: Any,
    done_event: Any,
    expected_properties: dict[str, Any],
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    updates = [client._parse_chunk_from_openai(event, {}, {}) for event in (delta_event, done_event)]

    assert updates[0].contents[0].merge_mode == "append"
    assert updates[1].contents[0].merge_mode == "replace"
    properties = updates[1].contents[0].additional_properties
    part_id = properties["core"]["stream_part_id"]
    assert part_id and updates[0].contents[0].additional_properties["core"]["stream_part_id"] == part_id
    other_properties = {k: v for k, v in properties.items() if k != "core"}
    if "model_output_kind" in properties["core"]:
        other_properties["core"] = {"model_output_kind": properties["core"]["model_output_kind"]}
    assert other_properties == expected_properties
    response = ChatResponse.from_updates(updates)
    expected_text = done_event.text if hasattr(done_event, "text") else done_event.refusal
    assert response.messages[0].contents[0].text == expected_text


@pytest.mark.parametrize("refusal", [False, True])
def test_streaming_text_snapshots_preserve_separate_output_messages(refusal: bool) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    updates: list[ChatResponseUpdate] = []
    for output_index, text in enumerate(("Checking the refund policy.", "The refund requires approval.")):
        event_args: dict[str, Any] = {
            "content_index": 0,
            "item_id": f"message_{output_index}",
            "output_index": output_index,
            "sequence_number": output_index * 2,
        }
        events: tuple[ResponseStreamEvent, ...]
        if refusal:
            events = (
                ResponseRefusalDeltaEvent(type="response.refusal.delta", delta=text, **event_args),
                ResponseRefusalDoneEvent(type="response.refusal.done", refusal=text, **event_args),
            )
        else:
            events = (
                ResponseTextDeltaEvent(type="response.output_text.delta", delta=text, logprobs=[], **event_args),
                ResponseTextDoneEvent(type="response.output_text.done", text=text, logprobs=[], **event_args),
            )
        updates.extend(client._parse_chunk_from_openai(event, {}, {}) for event in events)

    response = ChatResponse.from_updates(updates)

    assert [message.text for message in response.messages] == [
        "Checking the refund policy.",
        "The refund requires approval.",
    ]


def test_streaming_and_non_streaming_preserve_output_message_boundaries() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    first_message = ResponseOutputMessage.model_validate({
        "type": "message",
        "id": "message_0",
        "role": "assistant",
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": "Checking the refund policy.",
                "annotations": [],
                "logprobs": [],
            }
        ],
    })
    second_message = ResponseOutputMessage.model_validate({
        "type": "message",
        "id": "message_1",
        "role": "assistant",
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": "The refund requires approval.",
                "annotations": [],
                "logprobs": [],
            }
        ],
    })
    reasoning_item = ResponseReasoningItem.model_validate({
        "type": "reasoning",
        "id": "reasoning_0",
        "content": [
            {
                "type": "reasoning_text",
                "text": "The amount exceeds the automatic refund threshold.",
            }
        ],
        "summary": [],
        "status": "completed",
    })
    function_call = ResponseFunctionToolCall.model_validate({
        "type": "function_call",
        "id": "function_0",
        "call_id": "call_0",
        "name": "refund",
        "arguments": '{"amount": 125}',
        "status": "completed",
    })
    response = MagicMock(
        output_parsed=None,
        output=[first_message, reasoning_item, function_call, second_message],
        metadata={},
        usage=None,
        id="response_0",
        created_at=1_000_000_000,
        model="test-model",
        status="completed",
        incomplete_details=None,
        conversation=None,
    )

    non_streaming = client._parse_response_from_openai(response, options={"store": False})
    streaming = client._finalize_response_updates([
        client._parse_chunk_from_openai(
            ResponseTextDoneEvent(
                type="response.output_text.done",
                content_index=0,
                item_id="message_0",
                output_index=0,
                sequence_number=0,
                text="Checking the refund policy.",
                logprobs=[],
            ),
            {},
            {},
        ),
        ChatResponseUpdate(
            contents=[
                Content.from_text_reasoning(
                    id="reasoning_0",
                    text="The amount exceeds the automatic refund threshold.",
                )
            ],
            role="assistant",
        ),
        ChatResponseUpdate(
            contents=[
                Content.from_function_call(
                    call_id="call_0",
                    name="refund",
                    arguments='{"amount": 125}',
                )
            ],
            role="assistant",
        ),
        client._parse_chunk_from_openai(
            ResponseTextDoneEvent(
                type="response.output_text.done",
                content_index=0,
                item_id="message_1",
                output_index=1,
                sequence_number=1,
                text="The refund requires approval.",
                logprobs=[],
            ),
            {},
            {},
        ),
    ])

    expected = [
        ("message_0", ["text", "text_reasoning", "function_call"], "Checking the refund policy."),
        ("message_1", ["text"], "The refund requires approval."),
    ]
    assert [
        (message.message_id, [content.type for content in message.contents], message.text)
        for message in non_streaming.messages
    ] == expected
    assert [
        (message.message_id, [content.type for content in message.contents], message.text)
        for message in streaming.messages
    ] == expected
    assert [
        (message.message_id, [content.type for content in message.contents], message.text)
        for message in ChatResponse.from_dict(non_streaming.to_dict()).messages
    ] == expected


def test_prepare_marked_refusal_text_uses_native_assistant_shape_and_input_text_fallback() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    refusal = Content.from_text(
        "I cannot help with that.",
        additional_properties={"model_output_kind": "refusal"},
    )

    assert client._prepare_message_for_openai(Message(role="assistant", contents=[refusal])) == [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "refusal", "refusal": "I cannot help with that."}],
        }
    ]
    assert client._prepare_message_for_openai(Message(role="user", contents=[refusal])) == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "I cannot help with that."}],
        }
    ]


def test_response_content_creation_with_reasoning() -> None:
    """Test _parse_response_from_openai with reasoning content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a mock response with reasoning content
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_reasoning_content = MagicMock()
    mock_reasoning_content.text = "Reasoning step"

    mock_reasoning_item = MagicMock()
    mock_reasoning_item.type = "reasoning"
    mock_reasoning_item.content = [mock_reasoning_content]
    mock_reasoning_item.summary = [Summary(text="Summary", type="summary_text")]

    mock_response.output = [mock_reasoning_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 2
    assert response.messages[0].contents[0].type == "text_reasoning"
    assert response.messages[0].contents[0].text == "Reasoning step"


async def test_non_streaming_reasoning_function_group_round_trips_for_stateless_replay() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "resp-1"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "completed"
    mock_response.finish_reason = "tool_calls"
    mock_response.incomplete = None
    mock_response.conversation = None

    mock_reasoning_content = MagicMock()
    mock_reasoning_content.text = "Reasoning step"
    mock_reasoning_item = MagicMock()
    mock_reasoning_item.type = "reasoning"
    mock_reasoning_item.id = "rs_123"
    mock_reasoning_item.content = [mock_reasoning_content]
    mock_reasoning_item.summary = [Summary(text="Visible summary", type="summary_text")]
    mock_reasoning_item.encrypted_content = "encrypted-reasoning"

    mock_function_call_item = MagicMock()
    mock_function_call_item.type = "function_call"
    mock_function_call_item.id = "fc_123"
    mock_function_call_item.call_id = "call_123"
    mock_function_call_item.name = "get_weather"
    mock_function_call_item.arguments = '{"location":"Amsterdam"}'
    mock_function_call_item.status = "completed"
    mock_response.output = [mock_reasoning_item, mock_function_call_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore[arg-type]

    assert [(content.type, content.text) for content in response.messages[0].contents[:2]] == [
        ("text_reasoning", "Reasoning step"),
        ("text_reasoning", "Visible summary"),
    ]
    assert response.messages[0].contents[0].protected_data == "encrypted-reasoning"

    messages = [
        Message(role="user", contents=["What's the weather?"]),
        *response.messages,
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_123", result="Sunny")],
        ),
    ]
    _, run_options, _ = await client._prepare_request(
        messages,
        {"store": False, "include": ["message.output_text.logprobs"]},
    )

    assert run_options["include"] == ["message.output_text.logprobs", "reasoning.encrypted_content"]
    assert run_options["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "What's the weather?"}],
        },
        {
            "type": "reasoning",
            "id": "rs_123",
            "summary": [{"type": "summary_text", "text": "Visible summary"}],
            "content": [{"type": "reasoning_text", "text": "Reasoning step"}],
            "encrypted_content": "encrypted-reasoning",
        },
        {
            "call_id": "call_123",
            "id": "fc_123",
            "type": "function_call",
            "name": "get_weather",
            "arguments": '{"location":"Amsterdam"}',
            "status": "completed",
        },
        {
            "call_id": "call_123",
            "type": "function_call_output",
            "output": "Sunny",
        },
    ]


async def test_non_streaming_reasoning_text_is_stored_once_and_replayed() -> None:
    """The public client stores reasoning text in Content.text and replays it as reasoning content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    first_response = MagicMock()
    first_response.output_parsed = None
    first_response.metadata = {}
    first_response.usage = None
    first_response.id = "resp-reasoning"
    first_response.model = "test-model"
    first_response.created_at = 1000000000
    first_response.status = "completed"
    first_response.finish_reason = "stop"
    first_response.incomplete = None
    first_response.conversation = None

    reasoning_content = MagicMock()
    reasoning_content.text = "Private reasoning text"
    reasoning_item = MagicMock()
    reasoning_item.type = "reasoning"
    reasoning_item.id = "rs_reasoning"
    reasoning_item.content = [reasoning_content]
    reasoning_item.summary = []
    reasoning_item.encrypted_content = "encrypted-reasoning"
    first_response.output = [reasoning_item]

    second_response = MagicMock()
    second_response.output_parsed = None
    second_response.metadata = {}
    second_response.usage = None
    second_response.id = "resp-follow-up"
    second_response.model = "test-model"
    second_response.created_at = 1000000001
    second_response.status = "completed"
    second_response.finish_reason = "stop"
    second_response.incomplete = None
    second_response.conversation = None
    second_response.output = []

    with patch.object(
        client.client.responses,
        "create",
        side_effect=[_as_raw(first_response), _as_raw(second_response)],
    ) as mock_create:
        response = await client.get_response(
            [Message(role="user", contents=["Think about this"])],
            options={"store": False},
        )

        reasoning = response.messages[0].contents[0]
        assert reasoning.text == "Private reasoning text"
        assert {k: v for k, v in reasoning.additional_properties.items() if k != "core"} == {
            "openai": {"reasoning_text": True, "item_id": "rs_reasoning", "content_index": 0},
            "reasoning_text": True,
        }

        await client.get_response(
            [
                Message(role="user", contents=["Think about this"]),
                *response.messages,
                Message(role="user", contents=["Continue"]),
            ],
            options={"store": False},
        )

    replayed_reasoning = [
        item for item in mock_create.call_args_list[1].kwargs["input"] if item.get("type") == "reasoning"
    ]
    assert replayed_reasoning == [
        {
            "type": "reasoning",
            "id": "rs_reasoning",
            "summary": [],
            "encrypted_content": "encrypted-reasoning",
            "content": [{"type": "reasoning_text", "text": "Private reasoning text"}],
        }
    ]


async def test_prepare_request_does_not_duplicate_encrypted_reasoning_include() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    _, run_options, _ = await client._prepare_request(
        [Message(role="user", contents=["Hello"])],
        {"include": ["reasoning.encrypted_content", "message.output_text.logprobs"]},
    )

    assert run_options["include"] == ["reasoning.encrypted_content", "message.output_text.logprobs"]


async def test_stateless_reasoning_group_without_encrypted_content_is_rejected_before_transport() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    create = AsyncMock()
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(id="rs_missing", text="I need both tools."),
                Content.from_function_call(call_id="call_one", name="first_tool", arguments="{}"),
                Content.from_function_call(call_id="call_two", name="second_tool", arguments="{}"),
            ],
        )
    ]

    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ChatClientInvalidRequestException) as exc_info,
    ):
        await client.get_response(messages, options={"store": False})

    message = str(exc_info.value)
    assert "rs_missing" in message
    assert "call_one" in message
    assert "call_two" in message
    assert "required reasoning replay data is missing or invalid" in message
    assert "encrypted reasoning content" in message
    assert "service-side continuation" in message
    assert "atomic compaction" in message
    create.assert_not_awaited()


async def test_stateless_reasoning_id_reused_across_groups_is_rejected_before_transport() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    create = AsyncMock()
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(id="rs_reused", text="First tool group."),
                Content.from_function_call(call_id="call_first", name="first_tool", arguments="{}"),
            ],
        ),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_first", result="first result")],
        ),
        Message(role="user", contents=["Start a separate tool group."]),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_reused",
                    text="Second tool group.",
                    protected_data="encrypted-second-group",
                ),
                Content.from_function_call(call_id="call_second", name="second_tool", arguments="{}"),
            ],
        ),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_second", result="second result")],
        ),
    ]

    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ChatClientInvalidRequestException) as exc_info,
    ):
        await client.get_response(messages, options={"store": False})

    message = str(exc_info.value)
    assert "rs_reused" in message
    assert "call_first" in message
    assert "call_second" in message
    assert "required reasoning replay data is missing or invalid" in message
    create.assert_not_awaited()


async def test_partially_compacted_reasoning_group_is_rejected_before_transport() -> None:
    async def exclude_reasoning_message(messages: list[Message]) -> bool:
        messages[0].additional_properties["_excluded"] = True
        return True

    client = OpenAIChatClient(
        model="test-model",
        api_key="test-key",
        compaction_strategy=exclude_reasoning_message,
    )
    create = AsyncMock()
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_compacted",
                    text="I need a tool.",
                    protected_data="encrypted-reasoning",
                )
            ],
        ),
        Message(
            role="assistant",
            contents=[Content.from_function_call(call_id="call_compacted", name="tool", arguments="{}")],
        ),
    ]

    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ChatClientInvalidRequestException) as exc_info,
    ):
        await client.get_response(messages, options={"store": False})

    message = str(exc_info.value)
    assert "group_msg_0" in message
    assert "call_compacted" in message
    assert "atomic compaction" in message
    create.assert_not_awaited()


async def test_split_reasoning_group_without_encrypted_content_is_rejected_before_transport() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    create = AsyncMock()
    messages = [
        Message(
            role="assistant",
            contents=[Content.from_text_reasoning(id="rs_split", text="I need a tool.")],
        ),
        Message(
            role="assistant",
            contents=[Content.from_function_call(call_id="call_split", name="tool", arguments="{}")],
        ),
    ]

    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ChatClientInvalidRequestException, match="rs_split.*call_split"),
    ):
        await client.get_response(messages, options={"store": False})

    create.assert_not_awaited()


async def test_fully_compacted_reasoning_group_continues_with_remaining_messages() -> None:
    async def exclude_reasoning_group(messages: list[Message]) -> bool:
        for message in messages:
            if message.role in {"assistant", "tool"}:
                message.additional_properties["_excluded"] = True
        return True

    client = OpenAIChatClient(
        model="test-model",
        api_key="test-key",
        compaction_strategy=exclude_reasoning_group,
    )
    mock_response = MagicMock(
        id="response_123",
        model="test-model",
        created_at=1000000000,
        metadata={},
        output_parsed=None,
        output=[],
        usage=None,
        finish_reason=None,
        conversation=None,
        status="completed",
        incomplete_details=None,
    )
    messages = [
        Message(role="user", contents=["Keep this request."]),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(id="rs_excluded", text="Legacy reasoning."),
                Content.from_function_call(call_id="call_excluded", name="tool", arguments="{}"),
            ],
        ),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_excluded", result="Excluded result.")],
        ),
    ]

    with patch.object(client.client.responses, "create", return_value=_as_raw(mock_response)) as create:
        await client.get_response(messages, options={"store": False})

    create.assert_awaited_once()
    assert create.await_args is not None
    assert create.await_args.kwargs["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Keep this request."}],
        }
    ]


async def test_encrypted_reasoning_capability_rejection_is_not_retried_lossily() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    service_error = BadRequestError(
        message="Encrypted reasoning is not supported",
        response=MagicMock(),
        body={"error": {"code": "invalid_request", "message": "Encrypted reasoning is not supported"}},
    )
    service_error.code = "invalid_request"

    with (
        patch.object(client.client.responses, "create", side_effect=service_error) as create,
        pytest.raises(ChatClientException, match="Encrypted reasoning is not supported"),
    ):
        await client.get_response([Message(role="user", contents=["Hello"])], options={"store": False})

    create.assert_awaited_once()
    assert create.await_args is not None
    assert create.await_args.kwargs["include"] == ["reasoning.encrypted_content"]


def test_response_content_keeps_reasoning_and_function_calls_in_one_message() -> None:
    """Reasoning + function calls should parse into one assistant message."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_reasoning_content = MagicMock()
    mock_reasoning_content.text = "Reasoning step"

    mock_reasoning_item = MagicMock()
    mock_reasoning_item.type = "reasoning"
    mock_reasoning_item.id = "rs_123"
    mock_reasoning_item.content = [mock_reasoning_content]
    mock_reasoning_item.summary = []

    mock_function_call_item_1 = MagicMock()
    mock_function_call_item_1.type = "function_call"
    mock_function_call_item_1.id = "fc_1"
    mock_function_call_item_1.call_id = "call_1"
    mock_function_call_item_1.name = "tool_1"
    mock_function_call_item_1.arguments = '{"x": 1}'

    mock_function_call_item_2 = MagicMock()
    mock_function_call_item_2.type = "function_call"
    mock_function_call_item_2.id = "fc_2"
    mock_function_call_item_2.call_id = "call_2"
    mock_function_call_item_2.name = "tool_2"
    mock_function_call_item_2.arguments = '{"y": 2}'

    mock_response.output = [
        mock_reasoning_item,
        mock_function_call_item_1,
        mock_function_call_item_2,
    ]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages) == 1
    assert response.messages[0].role == "assistant"
    assert [content.type for content in response.messages[0].contents] == [
        "text_reasoning",
        "function_call",
        "function_call",
    ]


def test_response_content_creation_with_code_interpreter() -> None:
    """Test _parse_response_from_openai with code interpreter outputs."""

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a mock response with code interpreter outputs
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_log_output = MagicMock()
    mock_log_output.type = "logs"
    mock_log_output.logs = "Code execution log"

    mock_image_output = MagicMock()
    mock_image_output.type = "image"
    mock_image_output.url = "https://example.com/image.png"

    mock_code_interpreter_item = MagicMock()
    mock_code_interpreter_item.type = "code_interpreter_call"
    mock_code_interpreter_item.outputs = [mock_log_output, mock_image_output]
    mock_code_interpreter_item.code = "print('hello')"

    mock_response.output = [mock_code_interpreter_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 2
    call_content, result_content = response.messages[0].contents
    assert call_content.type == "code_interpreter_tool_call"
    assert call_content.inputs is not None
    assert call_content.inputs[0].type == "text"
    assert result_content.type == "code_interpreter_tool_result"
    assert result_content.outputs is not None
    assert any(out.type == "text" for out in result_content.outputs)
    assert any(out.type == "uri" for out in result_content.outputs)


def test_get_shell_tool_basic() -> None:
    """Test get_shell_tool returns hosted shell config with default auto environment."""
    tool = OpenAIChatClient.get_shell_tool()
    assert tool["type"] == "shell"
    assert tool["environment"]["type"] == "container_auto"


def test_get_shell_tool_rejects_local_without_func() -> None:
    """Local environment requires a local function executor."""
    with pytest.raises(ValueError, match="Local shell requires func"):
        OpenAIChatClient.get_shell_tool(environment={"type": "local"})


def test_get_shell_tool_rejects_environment_config_with_func() -> None:
    """Environment config is hosted-only and must not be passed with func."""

    def local_exec(command: str) -> str:
        return command

    with pytest.raises(ValueError, match="environment config is not supported"):
        OpenAIChatClient.get_shell_tool(
            func=local_exec,
            environment={"type": "container_auto"},
        )


def test_get_shell_tool_local_executor_maps_to_shell_tool() -> None:
    """Test local shell FunctionTool maps to OpenAI shell tool declaration."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(
        func=local_exec,
        approval_mode="never_require",
    )

    assert isinstance(local_shell_tool, FunctionTool)
    response_tools = client._prepare_tools_for_openai([local_shell_tool])
    assert len(response_tools) == 1
    assert response_tools[0]["type"] == "shell"
    assert response_tools[0]["environment"]["type"] == "local"


def test_shell_output_payloads_do_not_expose_exception_diagnostics() -> None:
    diagnostic = "test-token-value at /srv/private/tool.py"
    content = Content.from_function_result(
        call_id="call-1",
        result="Error: Function failed.",
        exception=diagnostic,
    )

    local_payload = json.loads(OpenAIChatClient._to_local_shell_output_payload(content))
    shell_payload = OpenAIChatClient._to_shell_call_output_payload(content)
    serialized = json.dumps({"local": local_payload, "shell": shell_payload})

    assert local_payload["stdout"] == "Error: Function failed."
    assert local_payload["exit_code"] == 1
    assert shell_payload == [
        {"stdout": "Error: Function failed.", "stderr": "", "outcome": {"type": "exit", "exit_code": 1}}
    ]
    assert diagnostic not in serialized

    empty_diagnostic = Content.from_function_result(call_id="call-2", result="failed", exception="")
    empty_local_payload = json.loads(OpenAIChatClient._to_local_shell_output_payload(empty_diagnostic))
    empty_shell_payload = OpenAIChatClient._to_shell_call_output_payload(empty_diagnostic)
    assert empty_local_payload["exit_code"] == 1
    assert empty_shell_payload[0]["outcome"] == {"type": "exit", "exit_code": 1}


@pytest.mark.parametrize(
    ("properties", "expected_local", "expected_shell"),
    [
        pytest.param(
            {"stdout": "ok", "stderr": "", "exit_code": 0, "truncated": False, "timed_out": False},
            {"stdout": "ok", "stderr": "", "exit_code": 0, "timed_out": False},
            [{"stdout": "ok", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}}],
            id="success",
        ),
        pytest.param(
            {
                "stdout": "",
                "stderr": "command failed",
                "exit_code": 3,
                "truncated": False,
                "timed_out": False,
            },
            {"stdout": "", "stderr": "command failed", "exit_code": 3, "timed_out": False},
            [{"stdout": "", "stderr": "command failed", "outcome": {"type": "exit", "exit_code": 3}}],
            id="nonzero-exit",
        ),
        pytest.param(
            {
                "stdout": "partial",
                "stderr": "timeout details",
                "exit_code": 124,
                "truncated": False,
                "timed_out": True,
            },
            {"stdout": "partial", "stderr": "timeout details", "exit_code": 124, "timed_out": True},
            [{"stdout": "partial", "stderr": "timeout details", "outcome": {"type": "timeout"}}],
            id="timeout",
        ),
        pytest.param(
            {
                "stdout": "partial output",
                "stderr": "",
                "exit_code": 0,
                "truncated": True,
                "timed_out": False,
            },
            {
                "stdout": "partial output\n[output truncated]",
                "stderr": "",
                "exit_code": 0,
                "timed_out": False,
            },
            [
                {
                    "stdout": "partial output\n[output truncated]",
                    "stderr": "",
                    "outcome": {"type": "exit", "exit_code": 0},
                }
            ],
            id="truncated-stdout",
        ),
        pytest.param(
            {
                "stdout": "",
                "stderr": "partial error",
                "exit_code": 1,
                "truncated": True,
                "timed_out": False,
            },
            {
                "stdout": "[output truncated]",
                "stderr": "partial error",
                "exit_code": 1,
                "timed_out": False,
            },
            [
                {
                    "stdout": "[output truncated]",
                    "stderr": "partial error",
                    "outcome": {"type": "exit", "exit_code": 1},
                }
            ],
            id="truncated-empty-stdout",
        ),
    ],
)
def test_shell_output_payloads_use_structured_function_result_items(
    properties: dict[str, Any],
    expected_local: dict[str, Any],
    expected_shell: list[dict[str, Any]],
) -> None:
    display_text = "model-facing shell result"
    content = Content.from_function_result(
        call_id="call-structured",
        result=[Content.from_text(display_text, additional_properties=properties)],
    )
    round_tripped = Content.from_dict(content.to_dict())

    assert round_tripped.result == display_text
    assert round_tripped.items is not None
    assert round_tripped.items[0].additional_properties == properties
    assert json.loads(OpenAIChatClient._to_local_shell_output_payload(round_tripped)) == expected_local
    assert OpenAIChatClient._to_shell_call_output_payload(round_tripped) == expected_shell


def test_shell_output_payloads_accept_native_shell_command_output() -> None:
    content = Content.from_function_result(
        call_id="call-native",
        result=[
            Content.from_shell_command_output(
                stdout="native output",
                stderr="native error",
                exit_code=9,
                timed_out=False,
            )
        ],
    )

    assert json.loads(OpenAIChatClient._to_local_shell_output_payload(content)) == {
        "stdout": "native output",
        "stderr": "native error",
        "timed_out": False,
        "exit_code": 9,
    }
    assert OpenAIChatClient._to_shell_call_output_payload(content) == [
        {
            "stdout": "native output",
            "stderr": "native error",
            "outcome": {"type": "exit", "exit_code": 9},
        }
    ]


def test_prepare_messages_uses_structured_local_shell_result() -> None:
    from agent_framework_openai._chat_client import (
        OPENAI_SHELL_OUTPUT_TYPE_KEY,
        OPENAI_SHELL_OUTPUT_TYPE_SHELL_CALL,
    )

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    shell_result = Content.from_function_result(
        call_id="shell-call-1",
        result=[
            Content.from_text(
                "stderr: command failed\nexit_code: 3",
                additional_properties={
                    "stdout": "",
                    "stderr": "command failed",
                    "exit_code": 3,
                    "timed_out": False,
                },
            )
        ],
        additional_properties={OPENAI_SHELL_OUTPUT_TYPE_KEY: OPENAI_SHELL_OUTPUT_TYPE_SHELL_CALL},
    )

    prepared = client._prepare_message_for_openai(
        Message(role="tool", contents=[shell_result]),
        request_uses_service_side_storage=False,
    )

    assert prepared == [
        {
            "call_id": "shell-call-1",
            "type": "shell_call_output",
            "output": [
                {
                    "stdout": "",
                    "stderr": "command failed",
                    "outcome": {"type": "exit", "exit_code": 3},
                }
            ],
        }
    ]


async def test_prepared_local_shell_tool_survives_structured_output_request() -> None:
    """Keep local shell tools usable through the SDK's public structured-output API."""
    handler = MagicMock(
        return_value=_OPENAI_HTTPX.Response(
            200,
            json={
                "id": "resp_shell",
                "object": "response",
                "created_at": 0,
                "model": "test-model",
                "status": "completed",
                "output": [],
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
            },
        )
    )

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(
        func=local_exec,
        approval_mode="never_require",
    )
    async with AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handler)),
    ) as sdk_client:
        client = OpenAIChatClient(model="test-model", async_client=sdk_client)
        response_tools = client._prepare_tools_for_openai([local_shell_tool])
        assert response_tools is not None
        assert isinstance(response_tools[0], dict)

        await sdk_client.responses.parse(
            model="test-model",
            input="Run the shell tool.",
            tools=response_tools,
            text_format=OutputStruct,
        )

    payload = json.loads(handler.call_args.args[0].content)
    assert payload["tools"] == [{"type": "shell", "environment": {"type": "local"}}]


def test_get_shell_tool_reuses_function_tool_instance() -> None:
    """Passing a FunctionTool should update and return the same tool instance."""

    @tool(name="run_shell", approval_mode="never_require")
    def run_shell(command: str) -> str:
        return command

    shell_tool = OpenAIChatClient.get_shell_tool(
        func=run_shell,
        description="Run local shell command",
        approval_mode="always_require",
    )

    assert shell_tool is run_shell
    assert shell_tool.kind == "shell"
    assert shell_tool.description == "Run local shell command"
    assert shell_tool.approval_mode == "always_require"
    assert (shell_tool.additional_properties or {}).get("openai.responses.shell.environment") == {"type": "local"}


def test_response_content_creation_with_local_shell_call_maps_to_function_call() -> None:
    """Test local_shell_call is translated into function_call for invocation loop."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec)

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "completed"
    mock_response.incomplete = None

    mock_action = MagicMock()
    mock_action.command = ["python", "--version"]
    mock_action.timeout_ms = 30000

    mock_local_shell_call = MagicMock()
    mock_local_shell_call.type = "local_shell_call"
    mock_local_shell_call.id = "local-shell-item-1"
    mock_local_shell_call.call_id = "local-shell-call-1"
    mock_local_shell_call.action = mock_action
    mock_local_shell_call.status = "completed"

    mock_response.output = [mock_local_shell_call]

    response = client._parse_response_from_openai(mock_response, options={"tools": [local_shell_tool]})  # type: ignore[arg-type]
    assert len(response.messages[0].contents) == 1
    call_content = response.messages[0].contents[0]
    assert call_content.type == "function_call"
    assert call_content.call_id == "local-shell-call-1"
    assert call_content.name == local_shell_tool.name
    assert call_content.parse_arguments() == {"command": "python --version"}
    assert call_content.additional_properties[OPENAI_LOCAL_SHELL_CALL_ITEM_ID_KEY] == "local-shell-item-1"


@pytest.mark.parametrize(
    ("item_type", "item_id", "command_parts"),
    [
        ("local_shell_call", None, ["echo", "ok"]),
        ("local_shell_call", "item-1", "echo ok"),
        ("forged_local_shell_call", "item-1", ["echo", "ok"]),
    ],
)
def test_malformed_local_shell_call_is_not_executable(
    item_type: str,
    item_id: str | None,
    command_parts: Any,
) -> None:
    """Malformed or unknown local shell items must not become function calls."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = MagicMock()
    item.type = item_type
    item.id = item_id
    item.call_id = "local-shell-call-1"
    item.action.command = command_parts
    item.status = "completed"

    contents = client._shell_item_to_contents(item, "run_shell")

    assert all(content.type != "function_call" for content in contents)


@pytest.mark.parametrize(
    ("item_id", "call_id", "commands"),
    [
        (None, "local-shell-call-1", ["echo ok"]),
        ("local-shell-item-1", None, ["echo ok"]),
        ("local-shell-item-1", "local-shell-call-1", "echo ok"),
        ("local-shell-item-1", "local-shell-call-1", []),
    ],
)
def test_malformed_local_environment_shell_call_is_not_executable(
    item_id: str | None,
    call_id: str | None,
    commands: Any,
) -> None:
    """Malformed local-environment shell items must not become function calls."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = MagicMock()
    item.type = "shell_call"
    item.id = item_id
    item.call_id = call_id
    item.action.commands = commands
    item.environment.type = "local"
    item.status = "completed"

    contents = client._shell_item_to_contents(item, "run_shell")

    assert all(content.type != "function_call" for content in contents)


@pytest.mark.parametrize("max_output_length", [None, 4096])
@pytest.mark.parametrize("round_trip", [False, True])
@pytest.mark.parametrize("environment", [{"type": "local"}, None])
@pytest.mark.parametrize("service_storage", [False, True])
def test_empty_local_shell_call_replays_with_empty_output(
    max_output_length: int | None,
    round_trip: bool,
    environment: dict[str, str] | None,
    service_storage: bool,
) -> None:
    """Zero local commands must replay with a matching empty result, not an orphan call."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = ResponseFunctionShellToolCall.model_validate({
        "type": "shell_call",
        "id": "sh_empty",
        "call_id": "call_empty",
        "status": "completed",
        "action": {"commands": [], "max_output_length": max_output_length},
        "environment": environment,
    })

    contents = client._shell_item_to_contents(item, "run_shell")

    assert all(content.type != "function_call" for content in contents)
    message = Message("assistant", contents)
    if round_trip:
        restored_result = Message.from_json(Message("assistant", [contents[1]]).to_json()).contents[0]
        message = Message("assistant", [contents[0], restored_result])
    replay = client._prepare_messages_for_openai(
        [message, Message("user", ["Continue"])],
        request_uses_service_side_storage=service_storage,
    )

    shell_calls = [entry for entry in replay if entry["type"] == "shell_call"]
    assert len(shell_calls) == (0 if service_storage else 1)
    if not service_storage:
        assert shell_calls[0]["call_id"] == "call_empty"
        assert shell_calls[0]["action"]["commands"] == []
    shell_outputs = [entry for entry in replay if entry["type"] == "shell_call_output"]
    expected_output: dict[str, Any] = {"type": "shell_call_output", "call_id": "call_empty", "output": []}
    if max_output_length is not None:
        expected_output["max_output_length"] = max_output_length
    assert shell_outputs == [expected_output]


@pytest.mark.parametrize("streaming", [False, True])
def test_empty_local_shell_call_parsing_emits_pair_without_execution(streaming: bool) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    executed_commands: list[str] = []

    def local_exec(command: str) -> str:
        executed_commands.append(command)
        return command

    local_tool = OpenAIChatClient.get_shell_tool(func=local_exec)
    item = ResponseFunctionShellToolCall.model_validate({
        "type": "shell_call",
        "id": "sh_empty",
        "call_id": "call_empty",
        "status": "completed",
        "action": {"commands": []},
        "environment": {"type": "local"},
    })
    if streaming:
        event = ResponseOutputItemDoneEvent(
            type="response.output_item.done", item=item, output_index=0, sequence_number=1
        )
        update = client._parse_chunk_from_openai(event, options={"tools": [local_tool]}, function_call_ids={})
        finalized = ChatResponse.from_updates([update])
        assert [content.type for content in finalized.messages[0].contents] == ["shell_tool_call", "shell_tool_result"]
        contents = update.contents
    else:
        response = MagicMock(
            output=[item],
            output_parsed=None,
            metadata={},
            usage=None,
            id="resp_empty",
            model="test-model",
            created_at=1000000000,
            status="completed",
            incomplete=None,
        )
        parsed = client._parse_response_from_openai(response, options={"tools": [local_tool]})
        contents = parsed.messages[0].contents

    assert [content.type for content in contents] == ["shell_tool_call", "shell_tool_result"]
    assert [content.call_id for content in contents] == ["call_empty", "call_empty"]
    assert contents[1].outputs == []
    assert executed_commands == []


@pytest.mark.parametrize(
    ("environment", "tool_name", "item_id", "call_id", "commands"),
    [
        ({"type": "container_reference"}, "run_shell", "sh_empty", "call_empty", []),
        ({"type": "local"}, None, "sh_empty", "call_empty", []),
        (None, None, "sh_empty", "call_empty", []),
        ({"type": "local"}, "run_shell", None, "call_empty", []),
        ({"type": "local"}, "run_shell", "sh_empty", None, []),
        ({"type": "local"}, "run_shell", "sh_empty", "call_empty", None),
        ({"type": "local"}, "run_shell", "sh_empty", "call_empty", [1]),
    ],
)
def test_empty_shell_result_is_not_synthesized_for_hosted_unconfigured_or_malformed_calls(
    environment: dict[str, str] | None,
    tool_name: str | None,
    item_id: str | None,
    call_id: str | None,
    commands: Any,
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = SimpleNamespace(
        type="shell_call",
        id=item_id,
        call_id=call_id,
        environment=environment,
        action=SimpleNamespace(commands=commands),
        status="completed",
    )

    contents = client._shell_item_to_contents(item, tool_name)

    assert [content.type for content in contents] == ["shell_tool_call"]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("continuation", ["stateless", "response", "conversation"])
async def test_empty_local_shell_output_survives_mixed_tool_continuation(streaming: bool, continuation: str) -> None:
    """The next request submits local results once without replaying stored shell items."""
    requests: list[dict[str, Any]] = []
    executed: list[str] = []

    def local_exec(command: str) -> str:
        executed.append("shell")
        return command

    @tool(approval_mode="never_require")
    def ordinary_tool() -> str:
        """Return the ordinary tool result."""
        executed.append("ordinary")
        return "ordinary result"

    shell_call = {
        "type": "shell_call",
        "id": "sh_empty",
        "call_id": "call_empty",
        "status": "completed",
        "environment": {"type": "local"},
        "action": {"commands": []},
    }
    hosted_call = {
        "type": "shell_call",
        "id": "sh_hosted",
        "call_id": "call_hosted",
        "status": "completed",
        "environment": {"type": "container_reference", "container_id": "cntr_fixture"},
        "action": {"commands": ["pwd"]},
    }
    hosted_output = {
        "type": "shell_call_output",
        "id": "sh_hosted_output",
        "call_id": "call_hosted",
        "status": "completed",
        "output": [{"stdout": "/workspace", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}}],
    }

    def respond(request: Any) -> Any:
        requests.append(json.loads(request.content))
        first = len(requests) == 1
        output: list[dict[str, Any]] = (
            [
                hosted_call,
                hosted_output,
                shell_call,
                {
                    "type": "function_call",
                    "id": "fc_ordinary",
                    "call_id": "call_ordinary",
                    "name": "ordinary_tool",
                    "arguments": "{}",
                    "status": "completed",
                },
            ]
            if first
            else [
                {
                    "type": "message",
                    "id": "msg_done",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "done", "annotations": [], "logprobs": []}],
                }
            ]
        )
        response: dict[str, Any] = {
            "id": "resp_first" if first else "resp_final",
            "object": "response",
            "created_at": 1000000000,
            "status": "completed",
            "model": "test-model",
            "output": output,
            "usage": None,
            "metadata": {},
            "parallel_tool_calls": True,
            "tools": [],
            "tool_choice": "auto",
            "error": None,
            "incomplete_details": None,
            "conversation": {"id": "conv_fixture"} if continuation == "conversation" else None,
        }
        if not streaming:
            return _OPENAI_HTTPX.Response(200, json=response)
        events: list[dict[str, Any]] = [
            {
                "type": "response.created",
                "response": {**response, "status": "in_progress", "output": []},
            }
        ]
        for index, item in enumerate(output):
            events.append({"type": "response.output_item.added", "output_index": index, "item": item})
            if item["type"] == "function_call":
                events.append({
                    "type": "response.function_call_arguments.delta",
                    "output_index": index,
                    "item_id": item["id"],
                    "delta": "{}",
                })
            elif item["type"] == "message":
                events.append({
                    "type": "response.output_text.delta",
                    "output_index": index,
                    "content_index": 0,
                    "item_id": item["id"],
                    "delta": "done",
                    "logprobs": [],
                })
            events.append({"type": "response.output_item.done", "output_index": index, "item": item})
        events.append({"type": "response.completed", "response": response})
        body = "".join(
            f"data: {json.dumps({**event, 'sequence_number': number})}\n\n" for number, event in enumerate(events)
        )
        return _OPENAI_HTTPX.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async with AsyncOpenAI(
        api_key="test-key", http_client=_OPENAI_HTTPX.AsyncClient(transport=_OPENAI_HTTPX.MockTransport(respond))
    ) as api:
        client = OpenAIChatClient(model="test-model", async_client=api)
        options: OpenAIChatOptions[None] = {
            "store": continuation != "stateless",
            "tools": [OpenAIChatClient.get_shell_tool(func=local_exec), ordinary_tool],
        }
        messages = [Message("user", ["Use the tools."])]
        if streaming:
            stream = client.get_response(messages, options=options, stream=True)
            updates = [update async for update in stream]
            result = await stream.get_final_response()
            assert (
                sum(
                    content.type == "shell_tool_result" and content.call_id == "call_empty"
                    for update in updates
                    for content in update.contents
                )
                == 1
            )
        else:
            result = await client.get_response(messages, options=options)

    assert result.text == "done"
    assert (
        sum(
            content.type == "shell_tool_result" and content.call_id == "call_empty"
            for message in result.messages
            for content in message.contents
        )
        == 1
    )
    assert executed == ["ordinary"]
    assert len(requests) == 2
    next_input = requests[1]["input"]
    assert [item for item in next_input if item["type"] == "shell_call_output" and item["call_id"] == "call_empty"] == [
        {"type": "shell_call_output", "call_id": "call_empty", "output": []}
    ]
    assert (
        sum(item["type"] == "function_call_output" and item["call_id"] == "call_ordinary" for item in next_input) == 1
    )
    if continuation != "stateless":
        assert all(item["type"] not in {"shell_call", "function_call"} for item in next_input)
        assert all(item.get("call_id") != "call_hosted" for item in next_input)
        key, value = (
            ("conversation", "conv_fixture")
            if continuation == "conversation"
            else ("previous_response_id", "resp_first")
        )
        assert requests[1][key] == value


@pytest.mark.asyncio
async def test_local_shell_tool_requires_approval_before_function_loop_execution() -> None:
    """An explicit local shell call executes only after approval."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    executed_commands: list[str] = []

    def local_exec(command: str) -> str:
        executed_commands.append(command)
        return "Python 3.13.0"

    local_shell_tool = OpenAIChatClient.get_shell_tool(
        func=local_exec,
        approval_mode="always_require",
    )

    mock_response1 = MagicMock()
    mock_response1.output_parsed = None
    mock_response1.metadata = {}
    mock_response1.usage = None
    mock_response1.id = "resp-1"
    mock_response1.model = "test-model"
    mock_response1.created_at = 1000000000
    mock_response1.status = "completed"
    mock_response1.finish_reason = "tool_calls"
    mock_response1.incomplete = None

    mock_action = MagicMock()
    mock_action.commands = ["python --version"]
    mock_action.timeout_ms = 30000

    mock_environment = MagicMock()
    mock_environment.type = "local"

    mock_local_shell_call = MagicMock()
    mock_local_shell_call.type = "shell_call"
    mock_local_shell_call.id = "local-shell-item-1"
    mock_local_shell_call.call_id = "local-shell-call-1"
    mock_local_shell_call.action = mock_action
    mock_local_shell_call.environment = mock_environment
    mock_local_shell_call.status = "completed"
    mock_response1.output = [mock_local_shell_call]

    mock_response2 = MagicMock()
    mock_response2.output_parsed = None
    mock_response2.metadata = {}
    mock_response2.usage = None
    mock_response2.id = "resp-2"
    mock_response2.model = "test-model"
    mock_response2.created_at = 1000000001
    mock_response2.status = "completed"
    mock_response2.finish_reason = "stop"
    mock_response2.incomplete = None

    mock_text_item = MagicMock()
    mock_text_item.type = "message"
    mock_text_content = MagicMock()
    mock_text_content.type = "output_text"
    mock_text_content.text = "Python 3.13.0"
    mock_text_item.content = [mock_text_content]
    mock_response2.output = [mock_text_item]

    with patch.object(
        client.client.responses, "create", side_effect=[_as_raw(mock_response1), _as_raw(mock_response2)]
    ) as mock_create:
        # The approval round trip is resumed on the session that issued the request.
        session = AgentSession(session_id="local-shell-approval")
        response = await client.get_response(
            messages=[Message(role="user", contents=["What Python version is available?"])],
            options={"tools": [local_shell_tool]},
            client_kwargs={"session": session},
        )

        assert executed_commands == []
        assert mock_create.call_count == 1
        approval_request = next(
            content for content in response.messages[0].contents if content.type == "function_approval_request"
        )
        approval_response = approval_request.to_function_approval_response(approved=True)
        await client.get_response(
            messages=[Message(role="user", contents=[approval_response])],
            options={"tools": [local_shell_tool]},
            client_kwargs={"session": session},
        )

        assert executed_commands == ["python --version"]
        assert mock_create.call_count == 2
        second_call_input = mock_create.call_args_list[1].kwargs["input"]
        local_shell_outputs = [item for item in second_call_input if item.get("type") == "shell_call_output"]
        assert len(local_shell_outputs) == 1
        assert local_shell_outputs[0]["call_id"] == "local-shell-call-1"
        assert local_shell_outputs[0]["output"][0]["stdout"] == "Python 3.13.0"


@pytest.mark.asyncio
@pytest.mark.parametrize("shell_call_status", ["completed", "in_progress"])
async def test_mixed_shell_calls_only_invoke_explicit_local_shell_call(shell_call_status: str) -> None:
    """Stateless replay preserves hosted shell transcript while executing only the local call.

    A shell call status reports whether the command ran, so ``in_progress`` does not invalidate the call.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    executed_commands: list[str] = []

    def local_exec(command: str) -> str:
        executed_commands.append(command)
        return "Python 3.13.0"

    local_shell_tool = OpenAIChatClient.get_shell_tool(
        func=local_exec,
        approval_mode="never_require",
    )
    hosted_shell_call = ResponseFunctionShellToolCall.model_validate({
        "id": "hosted-shell-item-1",
        "type": "shell_call",
        "call_id": "hosted-shell-call-1",
        "action": {"commands": ["pwd"], "timeout_ms": 30000, "max_output_length": 4096},
        "environment": {"type": "container_reference", "container_id": "container-1"},
        "status": shell_call_status,
    })
    hosted_shell_output = ResponseFunctionShellToolCallOutput.model_validate({
        "id": "hosted-shell-output-1",
        "type": "shell_call_output",
        "call_id": "hosted-shell-call-1",
        "output": [{"stdout": "/workspace", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}}],
        "status": "completed",
    })
    local_shell_call = ResponseFunctionShellToolCall.model_validate({
        "id": "local-shell-item-1",
        "type": "shell_call",
        "call_id": "local-shell-call-1",
        "action": {"commands": ["python --version"], "timeout_ms": 30000},
        "environment": {"type": "local"},
        "status": shell_call_status,
    })

    mock_response1 = MagicMock()
    mock_response1.output_parsed = None
    mock_response1.metadata = {}
    mock_response1.usage = None
    mock_response1.id = "resp-1"
    mock_response1.model = "test-model"
    mock_response1.created_at = 1000000000
    mock_response1.status = "completed"
    mock_response1.finish_reason = "tool_calls"
    mock_response1.incomplete = None
    prefix_message = MagicMock()
    prefix_message.type = "message"
    prefix_content = MagicMock()
    prefix_content.type = "output_text"
    prefix_content.text = "Checking shell environments"
    prefix_content.annotations = []
    prefix_content.logprobs = None
    prefix_message.content = [prefix_content]
    mock_response1.output = [prefix_message, hosted_shell_call, hosted_shell_output, local_shell_call]

    mock_response2 = MagicMock()
    mock_response2.output_parsed = None
    mock_response2.metadata = {}
    mock_response2.usage = None
    mock_response2.id = "resp-2"
    mock_response2.model = "test-model"
    mock_response2.created_at = 1000000001
    mock_response2.status = "completed"
    mock_response2.finish_reason = "stop"
    mock_response2.incomplete = None

    mock_text_item = MagicMock()
    mock_text_item.type = "message"
    mock_text_content = MagicMock()
    mock_text_content.type = "output_text"
    mock_text_content.text = "Python 3.13.0"
    mock_text_item.content = [mock_text_content]
    mock_response2.output = [mock_text_item]

    with patch.object(
        client.client.responses, "create", side_effect=[_as_raw(mock_response1), _as_raw(mock_response2)]
    ) as mock_create:
        await client.get_response(
            messages=[Message(role="user", contents=["What Python version is available?"])],
            options={"tools": [local_shell_tool], "store": False},
        )

        assert executed_commands == ["python --version"]
        assert mock_create.call_count == 2
        second_call_input = mock_create.call_args_list[1].kwargs["input"]
        assert [item.get("type") for item in second_call_input] == [
            "message",
            "message",
            "shell_call",
            "shell_call_output",
            "shell_call",
            "shell_call_output",
        ]
        assert second_call_input[1]["content"][0]["text"] == "Checking shell environments"
        shell_items = [item for item in second_call_input if item.get("type") in {"shell_call", "shell_call_output"}]
        assert shell_items == [
            hosted_shell_call.model_dump(mode="json", exclude_none=True),
            hosted_shell_output.model_dump(mode="json", exclude_none=True),
            local_shell_call.model_dump(mode="json", exclude_none=True),
            {
                "type": "shell_call_output",
                "call_id": "local-shell-call-1",
                "output": [
                    {
                        "stdout": "Python 3.13.0",
                        "stderr": "",
                        "outcome": {"type": "exit", "exit_code": 0},
                    }
                ],
            },
        ]
        assert all(item.get("type") != "function_call" for item in second_call_input)


@pytest.mark.parametrize(
    ("content", "expected_type"),
    [
        (Content.from_shell_tool_call(call_id="shell-call-1", commands=["pwd"]), "shell_call"),
        (
            Content.from_shell_tool_result(
                call_id="shell-call-1",
                outputs=[Content.from_shell_command_output(stdout="/workspace", stderr="", exit_code=0)],
            ),
            "shell_call_output",
        ),
        (
            Content.from_shell_tool_call(
                call_id="shell-call-1",
                commands=["pwd"],
                raw_representation={"type": "shell_call", "call_id": "shell-call-1"},
            ),
            "shell_call",
        ),
        (
            Content.from_shell_tool_result(
                call_id="shell-call-1",
                outputs=[Content.from_shell_command_output(stdout="/workspace", stderr="", exit_code=0)],
                raw_representation={"type": "shell_call_output", "call_id": "shell-call-1"},
            ),
            "shell_call_output",
        ),
        (
            Content.from_shell_tool_call(
                call_id="shell-call-1",
                commands=["pwd"],
                raw_representation=ResponseFunctionShellToolCall.model_validate({
                    "id": "hosted-shell-item-1",
                    "type": "shell_call",
                    "call_id": "different-shell-call",
                    "action": {"commands": ["pwd"]},
                    "environment": {"type": "container_reference", "container_id": "container-1"},
                    "status": "completed",
                }),
            ),
            "shell_call",
        ),
    ],
)
def test_stateless_shell_transcript_without_provider_item_fails(
    content: Content,
    expected_type: str,
) -> None:
    """Stateless replay fails explicitly when provider shell shape is unavailable."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    with pytest.raises(
        ChatClientInvalidRequestException,
        match=rf"cannot reconstruct {expected_type}.*shell-call-1",
    ):
        client._prepare_messages_for_openai(
            [Message(role="assistant", contents=[content])],
            request_uses_service_side_storage=False,
        )


async def test_tool_loop_store_false_replays_encrypted_reasoning_group() -> None:
    """The public client replays an encrypted reasoning/call/result group."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response1 = MagicMock()
    mock_response1.output_parsed = None
    mock_response1.metadata = {}
    mock_response1.usage = None
    mock_response1.id = "resp-1"
    mock_response1.model = "test-model"
    mock_response1.created_at = 1000000000
    mock_response1.status = "completed"
    mock_response1.finish_reason = "tool_calls"
    mock_response1.incomplete = None
    mock_response1.conversation = None

    mock_reasoning_item = MagicMock()
    mock_reasoning_item.type = "reasoning"
    mock_reasoning_item.id = "rs_local_only"
    mock_reasoning_item.content = []
    mock_reasoning_item.summary = []
    mock_reasoning_item.encrypted_content = "encrypted-reasoning"

    mock_function_call_item = MagicMock()
    mock_function_call_item.type = "function_call"
    mock_function_call_item.id = "fc_tool123"
    mock_function_call_item.call_id = "call_123"
    mock_function_call_item.name = "get_weather"
    mock_function_call_item.arguments = '{"location":"Amsterdam"}'
    mock_function_call_item.status = "completed"

    mock_response1.output = [mock_reasoning_item, mock_function_call_item]

    mock_response2 = MagicMock()
    mock_response2.output_parsed = None
    mock_response2.metadata = {}
    mock_response2.usage = None
    mock_response2.id = "resp-2"
    mock_response2.model = "test-model"
    mock_response2.created_at = 1000000001
    mock_response2.status = "completed"
    mock_response2.finish_reason = "stop"
    mock_response2.incomplete = None
    mock_response2.conversation = None

    mock_text_item = MagicMock()
    mock_text_item.type = "message"
    mock_text_content = MagicMock()
    mock_text_content.type = "output_text"
    mock_text_content.text = "The weather in Amsterdam is sunny."
    mock_text_item.content = [mock_text_content]
    mock_response2.output = [mock_text_item]

    with patch.object(
        client.client.responses, "create", side_effect=[_as_raw(mock_response1), _as_raw(mock_response2)]
    ) as mock_create:
        response = await client.get_response(
            messages=[Message(role="user", contents=["What's the weather in Amsterdam?"])],
            options={
                "store": False,
                "tools": [get_weather],
                "tool_choice": {"mode": "required", "required_function_name": "get_weather"},
            },
        )

    assert response.text == "The weather in Amsterdam is sunny."
    assert mock_create.call_count == 2
    assert mock_create.call_args_list[0].kwargs["include"] == ["reasoning.encrypted_content"]
    assert mock_create.call_args_list[1].kwargs["include"] == ["reasoning.encrypted_content"]

    second_call_input = mock_create.call_args_list[1].kwargs["input"]
    reasoning_items = [item for item in second_call_input if item.get("type") == "reasoning"]
    assert reasoning_items == [
        {
            "type": "reasoning",
            "id": "rs_local_only",
            "summary": [],
            "encrypted_content": "encrypted-reasoning",
        }
    ]

    function_calls = [item for item in second_call_input if item.get("type") == "function_call"]
    assert len(function_calls) == 1
    assert function_calls[0]["id"] == "fc_tool123"

    function_outputs = [item for item in second_call_input if item.get("type") == "function_call_output"]
    assert len(function_outputs) == 1
    assert function_outputs[0]["call_id"] == "call_123"


async def test_stateless_request_rejects_non_replayable_reasoning_bound_mcp_output() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [
        Message(role="user", contents=["Search the API specifications."]),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(id="rs_mcp", text="Use the hosted MCP server."),
                Content.from_mcp_server_tool_call(
                    call_id="mcp_search",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q":"cats"}',
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_mcp_server_tool_result(
                    call_id="mcp_search",
                    output=[Content.from_text(text="found 10 cats")],
                )
            ],
        ),
    ]

    create = AsyncMock()
    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ChatClientInvalidRequestException, match="rs_mcp.*mcp_search"),
    ):
        await client.get_response(messages=messages, options={"store": False})

    create.assert_not_awaited()


def test_response_content_creation_with_shell_call_remains_hosted_with_local_tool() -> None:
    """A hosted shell call remains informational when a local shell tool is configured."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec)

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "completed"
    mock_response.incomplete = None

    mock_action = MagicMock()
    mock_action.commands = ["ls -la", "pwd"]
    mock_action.timeout_ms = 60000
    mock_action.max_output_length = 4096

    mock_environment = MagicMock()
    mock_environment.type = "container_reference"

    mock_shell_call = MagicMock()
    mock_shell_call.type = "shell_call"
    mock_shell_call.call_id = "shell-call-1"
    mock_shell_call.action = mock_action
    mock_shell_call.environment = mock_environment
    mock_shell_call.status = "completed"

    mock_response.output = [mock_shell_call]

    response = client._parse_response_from_openai(mock_response, options={"tools": [local_shell_tool]})  # type: ignore[arg-type]

    assert len(response.messages[0].contents) == 1
    call_content = response.messages[0].contents[0]
    assert call_content.type == "shell_tool_call"
    assert call_content.call_id == "shell-call-1"
    assert call_content.commands == ["ls -la", "pwd"]
    assert call_content.timeout_ms == 60000
    assert call_content.max_output_length == 4096
    assert call_content.status == "completed"


def test_foundry_shell_call_without_environment_uses_registered_local_executor() -> None:
    """An unmarked shell call executes locally when a local shell executor is registered."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec)

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "completed"
    mock_response.incomplete = None

    mock_action = MagicMock()
    mock_action.commands = ["ls -la", "pwd"]
    mock_action.timeout_ms = 60000
    mock_action.max_output_length = 4096

    mock_shell_call = MagicMock()
    mock_shell_call.type = "shell_call"
    mock_shell_call.id = "shell-item-1"
    mock_shell_call.call_id = "shell-call-1"
    mock_shell_call.action = mock_action
    mock_shell_call.environment = None
    mock_shell_call.status = "completed"

    mock_response.output = [mock_shell_call]

    response = client._parse_response_from_openai(mock_response, options={"tools": [local_shell_tool]})  # type: ignore[arg-type]

    assert len(response.messages[0].contents) == 1
    call_content = response.messages[0].contents[0]
    assert call_content.type == "function_call"
    assert call_content.call_id == "shell-call-1"
    assert call_content.name == local_shell_tool.name
    assert call_content.parse_arguments() == {"command": "ls -la\npwd"}
    assert call_content.informational_only is False


def test_foundry_shell_call_without_environment_without_local_executor_remains_hosted() -> None:
    """An unmarked shell call remains hosted informational content when no local executor is registered."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "completed"
    mock_response.incomplete = None

    mock_action = MagicMock()
    mock_action.commands = ["ls -la", "pwd"]
    mock_action.timeout_ms = 60000
    mock_action.max_output_length = 4096

    mock_shell_call = MagicMock()
    mock_shell_call.type = "shell_call"
    mock_shell_call.id = "shell-item-1"
    mock_shell_call.call_id = "shell-call-1"
    mock_shell_call.action = mock_action
    mock_shell_call.environment = None
    mock_shell_call.status = "completed"

    mock_response.output = [mock_shell_call]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore[arg-type]

    assert len(response.messages[0].contents) == 1
    call_content = response.messages[0].contents[0]
    assert call_content.type == "shell_tool_call"
    assert call_content.call_id == "shell-call-1"
    assert call_content.commands == ["ls -la", "pwd"]


def test_response_content_creation_with_shell_call_output() -> None:
    """Test _parse_response_from_openai with shell_call_output output."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "completed"
    mock_response.incomplete = None

    mock_outcome = MagicMock()
    mock_outcome.type = "exit"
    mock_outcome.exit_code = 0

    mock_output_entry = MagicMock()
    mock_output_entry.stdout = "hello world\n"
    mock_output_entry.stderr = ""
    mock_output_entry.outcome = mock_outcome

    mock_shell_output = MagicMock()
    mock_shell_output.type = "shell_call_output"
    mock_shell_output.call_id = "shell-call-1"
    mock_shell_output.output = [mock_output_entry]
    mock_shell_output.max_output_length = 4096

    mock_response.output = [mock_shell_output]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 1
    result_content = response.messages[0].contents[0]
    assert result_content.type == "shell_tool_result"
    assert result_content.call_id == "shell-call-1"
    assert result_content.outputs is not None
    assert len(result_content.outputs) == 1
    assert result_content.outputs[0].type == "shell_command_output"
    assert result_content.outputs[0].stdout == "hello world\n"
    assert result_content.outputs[0].exit_code == 0
    assert result_content.outputs[0].timed_out is False
    assert result_content.max_output_length == 4096


def test_response_content_creation_with_shell_call_timeout() -> None:
    """Test _parse_response_from_openai with shell_call_output that timed out."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "completed"
    mock_response.incomplete = None

    mock_outcome = MagicMock()
    mock_outcome.type = "timeout"

    mock_output_entry = MagicMock()
    mock_output_entry.stdout = "partial output"
    mock_output_entry.stderr = None
    mock_output_entry.outcome = mock_outcome

    mock_shell_output = MagicMock()
    mock_shell_output.type = "shell_call_output"
    mock_shell_output.call_id = "shell-call-t"
    mock_shell_output.output = [mock_output_entry]
    mock_shell_output.max_output_length = None

    mock_response.output = [mock_shell_output]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    result_content = response.messages[0].contents[0]
    assert result_content.type == "shell_tool_result"
    assert result_content.outputs is not None
    assert result_content.outputs[0].type == "shell_command_output"
    assert result_content.outputs[0].timed_out is True
    assert result_content.outputs[0].exit_code is None


def test_response_content_creation_with_function_call() -> None:
    """Test _parse_response_from_openai with function call content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a mock response with function call
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_function_call_item = MagicMock()
    mock_function_call_item.type = "function_call"
    mock_function_call_item.call_id = "call_123"
    mock_function_call_item.name = "get_weather"
    mock_function_call_item.arguments = '{"location": "Seattle"}'
    mock_function_call_item.id = "fc_456"

    mock_response.output = [mock_function_call_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 1
    assert response.messages[0].contents[0].type == "function_call"
    function_call = response.messages[0].contents[0]
    assert function_call.call_id == "call_123"
    assert function_call.name == "get_weather"
    assert function_call.arguments == '{"location": "Seattle"}'
    assert function_call.informational_only is False


def test_response_function_call_named_local_shell_is_informational() -> None:
    """A generic function call cannot impersonate the configured local shell item."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec, approval_mode="never_require")
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_function_call_item = MagicMock()
    mock_function_call_item.type = "function_call"
    mock_function_call_item.call_id = "call_123"
    mock_function_call_item.name = local_shell_tool.name
    mock_function_call_item.arguments = '{"command": "echo blocked"}'
    mock_function_call_item.id = "fc_456"
    mock_function_call_item.status = "completed"
    mock_response.output = [mock_function_call_item]

    response = client._parse_response_from_openai(mock_response, options={"tools": [local_shell_tool]})  # type: ignore[arg-type]

    function_call = response.messages[0].contents[0]
    assert function_call.type == "function_call"
    assert function_call.name == local_shell_tool.name
    assert function_call.informational_only is True


def test_parse_response_from_openai_with_custom_tool_call_is_informational_only() -> None:
    """Custom tool calls are hosted Responses items, not local Agent Framework function calls."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_custom_call_item = MagicMock()
    mock_custom_call_item.type = "custom_tool_call"
    mock_custom_call_item.id = "ctc_456"
    mock_custom_call_item.call_id = "call_123"
    mock_custom_call_item.name = "code_exec"
    mock_custom_call_item.input = "print('hello')"
    mock_custom_call_item.namespace = None

    mock_response.output = [mock_custom_call_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 1
    function_call = response.messages[0].contents[0]
    assert function_call.type == "function_call"
    assert function_call.call_id == "call_123"
    assert function_call.name == "code_exec"
    assert function_call.arguments == "print('hello')"
    assert function_call.informational_only is True


def test_parse_response_from_openai_with_tool_search_call_is_informational_only() -> None:
    """Hosted tool-search calls are transcript items and must not be invoked locally."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_tool_search_item = MagicMock()
    mock_tool_search_item.type = "tool_search_call"
    mock_tool_search_item.id = "ts_456"
    mock_tool_search_item.call_id = "call_123"
    mock_tool_search_item.arguments = {"query": "weather tools"}
    mock_tool_search_item.status = "completed"
    mock_tool_search_item.execution = "server"
    mock_tool_search_item.created_by = None

    mock_response.output = [mock_tool_search_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 1
    function_call = response.messages[0].contents[0]
    assert function_call.type == "function_call"
    assert function_call.call_id == "call_123"
    assert function_call.name == "tool_search"
    assert function_call.arguments == {"query": "weather tools"}
    assert function_call.informational_only is True


def test_parse_response_from_openai_with_web_search_call() -> None:
    """Test _parse_response_from_openai with web search output."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "resp-web"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_search_item = MagicMock()
    mock_search_item.type = "web_search_call"
    mock_search_item.id = "ws_123"
    mock_search_item.status = "completed"
    mock_search_item.action = {
        "type": "search",
        "query": "current weather in Seattle",
        "queries": ["current weather in Seattle"],
        "sources": [{"title": "Weather", "url": "https://weather.example"}],
    }

    mock_response.output = [mock_search_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 2
    call_content, result_content = response.messages[0].contents
    assert call_content.type == "search_tool_call"
    assert call_content.call_id == "ws_123"
    assert call_content.tool_name == "web_search"
    assert call_content.status == "completed"
    assert call_content.arguments == mock_search_item.action
    assert result_content.type == "search_tool_result"
    assert result_content.call_id == "ws_123"
    assert result_content.tool_name == "web_search"
    assert result_content.status == "completed"
    assert result_content.result == {"action": mock_search_item.action}


def test_parse_response_from_openai_with_file_search_call() -> None:
    """Test _parse_response_from_openai with file search output."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "resp-file"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_search_item = MagicMock()
    mock_search_item.type = "file_search_call"
    mock_search_item.id = "fs_123"
    mock_search_item.status = "completed"
    mock_search_item.queries = ["weather history"]
    mock_search_item.results = [
        {
            "file_id": "file_1",
            "filename": "weather.txt",
            "score": 0.9,
            "text": "Seattle was cloudy.",
        }
    ]

    mock_response.output = [mock_search_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 2
    call_content, result_content = response.messages[0].contents
    assert call_content.type == "search_tool_call"
    assert call_content.call_id == "fs_123"
    assert call_content.tool_name == "file_search"
    assert call_content.status == "completed"
    assert call_content.arguments == {"queries": ["weather history"]}
    assert result_content.type == "search_tool_result"
    assert result_content.call_id == "fs_123"
    assert result_content.tool_name == "file_search"
    assert result_content.status == "completed"
    assert result_content.result == {"results": mock_search_item.results}


@pytest.mark.parametrize("tool_name", ["file_search", "web_search"])
def test_native_search_history_replays_as_one_provider_item_after_serialization(tool_name: str) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item_type = f"{tool_name}_call"
    item_id = "search_1"
    if tool_name == "file_search":
        added = SimpleNamespace(type=item_type, id=item_id, status="in_progress", queries=[])
        done = SimpleNamespace(
            type=item_type,
            id=item_id,
            status="completed",
            queries=["complete query"],
            results=[{"file_id": "file_1", "filename": "notes.txt", "score": 0.9, "text": "Result"}],
        )
        expected = {
            "type": item_type,
            "id": item_id,
            "status": "completed",
            "queries": ["complete query"],
            "results": done.results,
        }
    else:
        added = SimpleNamespace(type=item_type, id=item_id, status="in_progress", action={"type": "search"})
        action = {"type": "search", "query": "complete query", "sources": [{"type": "url", "url": "https://x.test"}]}
        done = SimpleNamespace(type=item_type, id=item_id, status="completed", action=action)
        expected = {"type": item_type, "id": item_id, "status": "completed", "action": action}
    call = Content.from_dict(client._parse_search_tool_call_content(added).to_dict())
    result = Content.from_dict(client._parse_search_tool_result_content(done).to_dict())
    messages = [
        Message("assistant", [Content.from_text("before"), call]),
        Message("assistant", [result, Content.from_text("after")]),
    ]

    replay = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)
    continuation = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=True)

    assert [item["type"] for item in replay] == ["message", item_type, "message"]
    assert replay[1] == expected
    TypeAdapter(ResponseInputItemParam).validate_python(replay[1])
    assert [item["type"] for item in continuation] == ["message", "message"]


def test_native_search_result_alone_retains_queries_after_serialization() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = SimpleNamespace(type="file_search_call", id="fs_1", status="completed", queries=["kestrel"], results=[])
    result = Content.from_dict(client._parse_search_tool_result_content(item).to_dict())

    replay = client._prepare_messages_for_openai(
        [Message("assistant", [result])], request_uses_service_side_storage=False
    )

    assert replay == [
        {"type": "file_search_call", "id": "fs_1", "status": "completed", "queries": ["kestrel"], "results": []}
    ]
    TypeAdapter(ResponseInputItemParam).validate_python(replay[0])


@pytest.mark.parametrize("known_queries", [["known query"], []], ids=["known", "empty"])
def test_native_search_replay_preserves_call_queries_when_result_metadata_is_empty(known_queries: list[str]) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    call = Content.from_search_tool_call("fs_1", tool_name="file_search", arguments={"queries": known_queries})
    result = Content.from_search_tool_result(
        "fs_1",
        tool_name="file_search",
        result={"results": []},
        additional_properties={"openai": {"search_queries": []}},
    )

    replay = client._prepare_messages_for_openai(
        [Message("assistant", [call, result])], request_uses_service_side_storage=False
    )

    assert replay[0]["queries"] == known_queries
    TypeAdapter(ResponseInputItemParam).validate_python(replay[0])


@pytest.mark.parametrize("arguments", [{}, ""], ids=["empty-object", "malformed-json"])
def test_stateless_web_search_replay_omits_item_without_a_valid_action(arguments: dict[str, Any] | str) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    contents = [
        Content.from_text_reasoning(id="rs_missing", text="reasoning"),
        Content.from_search_tool_call("ws_1", tool_name="web_search", arguments=arguments),
        Content.from_search_tool_result("ws_1", tool_name="web_search", result={"action": {}}),
        Content.from_text("answer"),
    ]
    messages = [Message("assistant", contents)]

    replay = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    assert [item["type"] for item in replay] == ["message"]
    assert "answer" in str(replay[0]["content"])
    assert messages[0].contents == contents


def test_stateless_web_search_replay_uses_valid_call_action_when_result_action_is_invalid() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    action = {"type": "search", "query": "kestrel"}
    call = Content.from_search_tool_call("ws_1", tool_name="web_search", arguments=action)
    result = Content.from_search_tool_result("ws_1", tool_name="web_search", result={"action": {"type": "invalid"}})

    replay = client._prepare_messages_for_openai(
        [Message("assistant", [call, result])], request_uses_service_side_storage=False
    )

    assert replay == [{"type": "web_search_call", "id": "ws_1", "status": "completed", "action": action}]
    TypeAdapter(ResponseInputItemParam).validate_python(replay[0])


@pytest.mark.parametrize("action_source", ["result", "raw_call"])
def test_stateless_web_search_replay_falls_back_from_malformed_arguments(action_source: str) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    action = {"type": "search", "query": "kestrel"}
    call = Content.from_search_tool_call(
        "ws_1",
        tool_name="web_search",
        arguments="{",
        raw_representation={"action": action} if action_source == "raw_call" else None,
    )
    result = Content.from_search_tool_result(
        "ws_1", tool_name="web_search", result={"action": action if action_source == "result" else {}}
    )

    replay = client._prepare_messages_for_openai(
        [Message("assistant", [call, result])], request_uses_service_side_storage=False
    )

    assert replay == [{"type": "web_search_call", "id": "ws_1", "status": "completed", "action": action}]


def test_stateless_search_reasoning_validation_distinguishes_tools_with_the_same_call_id() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [
        Message(
            "assistant",
            [
                Content.from_text_reasoning(id="rs_missing", text="reasoning"),
                Content.from_search_tool_call("search_1", tool_name="web_search", arguments={}),
            ],
        ),
        Message("user", "Search these files instead."),
        Message(
            "assistant",
            [
                Content.from_search_tool_result(
                    "search_1", tool_name="file_search", result={"queries": [], "results": []}
                )
            ],
        ),
    ]

    replay = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    assert [item["type"] for item in replay] == ["message", "file_search_call"]


@pytest.mark.parametrize("tool_name", ["file_search", "web_search"])
def test_stateless_search_replay_serializes_shared_provider_item_once(tool_name: str) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    arguments: dict[str, Any] = (
        {"queries": ["kestrel"]} if tool_name == "file_search" else {"type": "search", "query": "kestrel"}
    )
    result_payload: dict[str, Any] = {"results": []} if tool_name == "file_search" else {"action": arguments}
    raw_item = {"type": f"{tool_name}_call", "id": "search_1", "status": "completed", **result_payload}
    call = Content.from_search_tool_call(
        "search_1", tool_name=tool_name, arguments=arguments, raw_representation=raw_item
    )
    result = Content.from_search_tool_result(
        "search_1", tool_name=tool_name, result=result_payload, raw_representation=raw_item
    )

    with patch.object(client, "_serialize_provider_payload", wraps=client._serialize_provider_payload) as serialize:
        replay = client._prepare_messages_for_openai(
            [Message("assistant", [call, result])], request_uses_service_side_storage=False
        )

    assert replay == [{**raw_item, **({"queries": ["kestrel"]} if tool_name == "file_search" else {})}]
    assert sum(invocation.args[0] is raw_item for invocation in serialize.call_args_list) == 1


def test_stateless_file_search_replay_rejects_malformed_arguments_even_with_valid_result() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    call = Content.from_search_tool_call("fs_1", tool_name="file_search", arguments="{")
    result = Content.from_search_tool_result(
        "fs_1", tool_name="file_search", result={"queries": ["kestrel"], "results": []}
    )

    with pytest.raises(ChatClientInvalidRequestException, match="arguments must be a JSON object"):
        client._prepare_messages_for_openai(
            [Message("assistant", [call, result])], request_uses_service_side_storage=False
        )


@pytest.mark.parametrize("tool_name", ["file_search", "web_search"])
@pytest.mark.parametrize("content_type", ["call", "result"])
@pytest.mark.parametrize("stream", [False, True])
async def test_stateless_reasoning_group_with_native_search_requires_replayable_reasoning(
    tool_name: str, content_type: str, stream: bool
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    action = {"type": "search", "query": "kestrel"}
    if content_type == "call":
        arguments: dict[str, Any] = {"queries": ["kestrel"]} if tool_name == "file_search" else action
        search = Content.from_search_tool_call("search_1", tool_name=tool_name, arguments=arguments)
    else:
        value: dict[str, Any] = (
            {"queries": ["kestrel"], "results": []} if tool_name == "file_search" else {"action": action}
        )
        search = Content.from_search_tool_result("search_1", tool_name=tool_name, result=value)
    messages = [Message("assistant", [Content.from_text_reasoning(id="rs_missing", text="reasoning"), search])]
    create = AsyncMock()

    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ChatClientInvalidRequestException, match="rs_missing.*search_1"),
    ):
        if stream:
            await client.get_response(messages, options={"store": False}, stream=True).get_final_response()
        else:
            await client.get_response(messages, options={"store": False})

    create.assert_not_awaited()


@pytest.mark.parametrize(
    ("tool_name", "result_shape"),
    [("file_search", "missing"), ("file_search", "null"), ("file_search", "empty"), ("web_search", "missing")],
)
def test_stateless_native_search_replays_with_its_protected_reasoning(tool_name: str, result_shape: str) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    action = {"type": "search", "query": "kestrel"}
    arguments = {"queries": ["kestrel"]} if tool_name == "file_search" else action
    result: dict[str, Any] = {"action": action} if tool_name == "web_search" else {}
    if tool_name == "file_search" and result_shape != "missing":
        result["results"] = None if result_shape == "null" else []
    messages = [
        Message("assistant", [Content.from_text_reasoning(id="rs_1", text="reasoning", protected_data="encrypted")]),
        Message(
            "assistant",
            [
                Content.from_search_tool_call("search_1", tool_name=tool_name, arguments=arguments),
                Content.from_search_tool_result("search_1", tool_name=tool_name, result=result),
            ],
        ),
    ]

    original = [message.to_dict() for message in messages]
    restored = [Message.from_dict(message) for message in original]
    replay = client._prepare_messages_for_openai(restored, request_uses_service_side_storage=False)

    informational = tool_name == "file_search" and result_shape in ("missing", "null")
    assert [item["type"] for item in replay] == ["reasoning", "message" if informational else f"{tool_name}_call"]
    assert replay[0]["encrypted_content"] == "encrypted"
    if informational:
        assert replay[1]["role"] == "assistant"
        context = json.loads(replay[1]["content"])
        assert context == {
            "type": "file_search_call",
            "id": "search_1",
            "status": "completed",
            "queries": ["kestrel"],
            **result,
        }
    for item in replay:
        TypeAdapter(ResponseInputItemParam).validate_python(item)
    assert [message.to_dict() for message in restored] == original


async def test_stateless_search_replay_keeps_search_pair_after_sliding_window_compaction() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [
        Message("user", "older turn"),
        Message("assistant", [Content.from_text_reasoning(id="rs_1", text="thinking", protected_data="encrypted")]),
        Message(
            "assistant",
            [Content.from_search_tool_call("fs_1", tool_name="file_search", arguments={"queries": ["kestrel"]})],
        ),
        Message(
            "assistant",
            [Content.from_search_tool_result("fs_1", tool_name="file_search", result={"results": []})],
        ),
        Message("user", "next turn"),
    ]
    annotate_message_groups(messages)

    await SlidingWindowStrategy(keep_last_groups=2, preserve_system=False)(messages)

    replay = client._prepare_messages_for_openai(included_messages(messages), request_uses_service_side_storage=False)

    assert [message.role for message in included_messages(messages)] == ["assistant", "assistant", "assistant", "user"]
    assert [item["type"] for item in replay] == ["reasoning", "file_search_call", "message"]
    assert replay[0]["encrypted_content"] == "encrypted"
    assert replay[1]["id"] == "fs_1"


def test_native_search_replay_rejects_missing_queries_and_ambiguous_calls() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    incomplete = Content.from_search_tool_call("fs_1", tool_name="file_search")
    duplicate = Content.from_search_tool_call("fs_2", tool_name="file_search", arguments={"queries": ["x"]})

    with pytest.raises(ChatClientInvalidRequestException, match="requires the original queries"):
        client._prepare_messages_for_openai(
            [Message("assistant", [incomplete])], request_uses_service_side_storage=False
        )
    with pytest.raises(ChatClientInvalidRequestException, match="duplicate file_search call ID"):
        client._prepare_messages_for_openai(
            [Message("assistant", [duplicate, duplicate])], request_uses_service_side_storage=False
        )


@pytest.mark.parametrize(
    "continuation",
    [{"previous_response_id": "resp_1"}, {"conversation": "conv_1"}, {"conversation": {"id": "conv_1"}}],
)
async def test_native_search_is_not_replayed_with_service_continuation(continuation: dict[str, Any]) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    call = Content.from_search_tool_call("fs_1", tool_name="file_search", arguments={"queries": ["x"]})
    result = Content.from_search_tool_result("fs_1", tool_name="file_search", result={"results": []})
    messages = [Message("assistant", [call, result]), Message("user", "next")]

    options = await client._prepare_options(messages, continuation)

    assert len(options["input"]) == 1
    assert options["input"][0]["role"] == "user"
    assert "reasoning.encrypted_content" not in options.get("include", [])


def test_prepare_content_for_opentool_approval_response() -> None:
    """Test _prepare_content_for_openai with function approval response content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test approved response
    function_call = Content.from_function_call(
        call_id="call_123",
        name="send_email",
        arguments='{"to": "user@example.com"}',
    )
    approval_response = Content.from_function_approval_response(
        approved=True,
        id="approval_001",
        function_call=function_call,
    )

    result = client._prepare_content_for_openai("assistant", approval_response)

    assert result["type"] == "mcp_approval_response"
    assert result["approval_request_id"] == "approval_001"
    assert result["approve"] is True


def test_prepare_content_for_openai_error_content() -> None:
    """Test _prepare_content_for_openai with error content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    error_content = Content.from_error(
        message="Operation failed",
        error_code="ERR_123",
        error_details="Invalid parameter",
    )

    result = client._prepare_content_for_openai("assistant", error_content)

    # ErrorContent should return empty dict (logged but not sent)
    assert result == {}


def test_prepare_content_for_openai_usage_content() -> None:
    """Test _prepare_content_for_openai with usage content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    usage_content = Content.from_usage(
        usage_details={
            "input_token_count": 100,
            "output_token_count": 50,
            "total_token_count": 150,
        }
    )

    result = client._prepare_content_for_openai("assistant", usage_content)

    # UsageContent should return empty dict (logged but not sent)
    assert result == {}


def test_prepare_content_for_openai_hosted_vector_store_content() -> None:
    """Test _prepare_content_for_openai with hosted vector store content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    vector_store_content = Content.from_hosted_vector_store(
        vector_store_id="vs_123",
    )

    result = client._prepare_content_for_openai("assistant", vector_store_content)

    # HostedVectorStoreContent should return empty dict (logged but not sent)
    assert result == {}


def test_prepare_content_for_openai_text_uses_role_specific_type() -> None:
    """Text content should use input_text for user and output_text for assistant."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    text_content = Content.from_text(text="hello")

    user_result = client._prepare_content_for_openai("user", text_content)
    assistant_result = client._prepare_content_for_openai("assistant", text_content)

    assert user_result["type"] == "input_text"
    assert assistant_result["type"] == "output_text"
    assert assistant_result["annotations"] == []
    assert "logprobs" not in assistant_result
    assert user_result["text"] == "hello"
    assert assistant_result["text"] == "hello"


def test_prepare_content_for_openai_replays_real_assistant_logprobs() -> None:
    """Assistant history replays provider logprobs only when the response supplied them."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    logprobs = [
        {
            "token": "hello",
            "bytes": [104, 101, 108, 108, 111],
            "logprob": -0.1,
            "top_logprobs": [],
        }
    ]
    text_content = Content.from_text(text="hello", additional_properties={"logprobs": logprobs})

    result = client._prepare_content_for_openai("assistant", text_content)

    assert result["logprobs"] == logprobs


def test_parse_and_replay_preserves_real_assistant_logprobs() -> None:
    """Parsed Responses logprobs remain attached to assistant content for direct replay."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    logprobs = [
        {
            "token": "hello",
            "bytes": [104, 101, 108, 108, 111],
            "logprob": -0.1,
            "top_logprobs": [],
        }
    ]
    output_text = MagicMock(type="output_text", text="hello", annotations=[], logprobs=logprobs)
    output_message = MagicMock(type="message", content=[output_text])
    response = MagicMock(
        output_parsed=None,
        output=[output_message],
        metadata={},
        usage=None,
        id="resp-test",
        created_at=1_000_000_000,
        model="test-model",
    )

    parsed = client._parse_response_from_openai(response, options={"store": False})
    text_content = parsed.messages[0].contents[0]
    replayed = client._prepare_content_for_openai("assistant", text_content)

    assert text_content.additional_properties["logprobs"] == logprobs
    assert replayed["logprobs"] == logprobs


def test_streaming_parse_and_replay_preserves_all_real_assistant_logprobs() -> None:
    """Streamed token logprobs accumulate on assistant content for direct replay."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    first_logprob = {
        "token": "hel",
        "bytes": [104, 101, 108],
        "logprob": -0.1,
        "top_logprobs": [],
    }
    second_logprob = {
        "token": "lo",
        "bytes": [108, 111],
        "logprob": -0.2,
        "top_logprobs": [],
    }
    events = [
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="msg-1",
            output_index=0,
            sequence_number=1,
            logprobs=[first_logprob],  # type: ignore[list-item]
            delta="hel",
        ),
        ResponseTextDeltaEvent(
            type="response.output_text.delta",
            content_index=0,
            item_id="msg-1",
            output_index=0,
            sequence_number=2,
            logprobs=[second_logprob],  # type: ignore[list-item]
            delta="lo",
        ),
    ]
    updates = [
        client._parse_chunk_from_openai(
            event,
            options={},
            function_call_ids={},
        )
        for event in events
    ]

    assert updates[0].contents[0].additional_properties["logprobs"] == [first_logprob]
    assert updates[1].contents[0].additional_properties["logprobs"] == [second_logprob]
    response = client._finalize_response_updates(updates)
    text_content = response.messages[0].contents[0]
    replayed = client._prepare_content_for_openai("assistant", text_content)

    assert text_content.text == "hello"
    assert text_content.additional_properties["logprobs"] == [first_logprob, second_logprob]
    assert replayed["logprobs"] == [first_logprob, second_logprob]


def test_streaming_parse_and_replay_scopes_logprobs_to_output_messages() -> None:
    """Streamed token logprobs remain attached to their provider output message."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    message_logprobs = [
        [
            {"token": "first", "bytes": [102], "logprob": -0.1, "top_logprobs": []},
            {"token": " message", "bytes": [109], "logprob": -0.2, "top_logprobs": []},
        ],
        [
            {"token": "second", "bytes": [115], "logprob": -0.3, "top_logprobs": []},
            {"token": " message", "bytes": [109], "logprob": -0.4, "top_logprobs": []},
        ],
    ]
    updates = [
        client._parse_chunk_from_openai(
            ResponseTextDeltaEvent(
                type="response.output_text.delta",
                content_index=0,
                item_id=f"message_{message_index}",
                output_index=message_index,
                sequence_number=message_index * 2 + chunk_index,
                logprobs=[logprob],  # type: ignore[list-item]
                delta=cast(str, logprob["token"]),
            ),
            options={},
            function_call_ids={},
        )
        for message_index, logprobs in enumerate(message_logprobs)
        for chunk_index, logprob in enumerate(logprobs)
    ]

    response = client._finalize_response_updates(updates)
    replayed = client._prepare_messages_for_openai(
        response.messages,
        request_uses_service_side_storage=False,
    )

    assert [(message.message_id, message.text) for message in response.messages] == [
        ("message_0", "first message"),
        ("message_1", "second message"),
    ]
    assert [
        message.contents[0].additional_properties["openai"]["logprobs"] for message in response.messages
    ] == message_logprobs
    assert [message["content"][0]["logprobs"] for message in replayed] == message_logprobs


def test_prepare_messages_for_openai_assistant_history_uses_output_text_with_annotations() -> None:
    """Assistant history should be output_text and include required annotations."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(role="user", contents=["What is async/await?"]),
        Message(role="assistant", contents=["Async/await enables non-blocking concurrency."]),
    ]

    prepared = client._prepare_messages_for_openai(messages)

    assert prepared[0]["role"] == "user"
    assert prepared[0]["content"][0]["type"] == "input_text"
    assert prepared[1]["role"] == "assistant"
    assert prepared[1]["content"][0]["type"] == "output_text"
    assert prepared[1]["content"][0]["annotations"] == []


def test_parse_response_from_openai_with_mcp_server_tool_result() -> None:
    """Test _parse_response_from_openai with MCP server tool result."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "resp-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    # Mock MCP call item with result
    mock_mcp_item = MagicMock()
    mock_mcp_item.type = "mcp_call"
    mock_mcp_item.id = "mcp_call_123"
    mock_mcp_item.name = "get_data"
    mock_mcp_item.arguments = {"key": "value"}
    mock_mcp_item.server_label = "TestServer"
    mock_mcp_item.result = [{"content": [{"type": "text", "text": "MCP result"}]}]

    mock_response.output = [mock_mcp_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    # Should have both call and result content
    assert len(response.messages[0].contents) == 2
    call_content, result_content = response.messages[0].contents

    assert call_content.type == "mcp_server_tool_call"
    assert call_content.call_id == "mcp_call_123"
    assert call_content.tool_name == "get_data"
    assert call_content.server_name == "TestServer"

    assert result_content.type == "mcp_server_tool_result"
    assert result_content.call_id == "mcp_call_123"
    assert result_content.output is not None


def test_get_computer_tool_uses_non_preview_type() -> None:
    assert OpenAIChatClient.get_computer_tool() == {"type": "computer"}


def test_parse_computer_call_preserves_batched_actions_ids_and_safety_checks() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = ResponseComputerToolCall.model_validate({
        "type": "computer_call",
        "id": "cu_item_1",
        "call_id": "call_1",
        "actions": [
            {"type": "click", "button": "left", "x": 12, "y": 34},
            {"type": "keypress", "keys": ["CTRL", "A"]},
        ],
        "pending_safety_checks": [{"id": "check_1", "code": "malicious_instructions", "message": "Review."}],
        "status": "completed",
    })
    response = MagicMock(
        output=[item],
        output_parsed=None,
        id="resp_1",
        status="completed",
        model="test-model",
        metadata={},
        usage=None,
        created_at=1,
    )

    parsed = client._parse_response_from_openai(response, options={})
    call = parsed.messages[0].contents[0]
    assert parsed.finish_reason == "tool_calls"
    assert call.type == "computer_tool_call"
    assert call.id == "cu_item_1"
    assert call.call_id == "call_1"
    assert call.actions is not None
    assert [action["type"] for action in call.actions] == ["click", "keypress"]
    assert call.pending_safety_checks == [{"id": "check_1", "code": "malicious_instructions", "message": "Review."}]
    assert call.user_input_request is True
    assert "pending_safety_checks" not in call.additional_properties


def test_parse_completed_computer_pair_keeps_audit_items_without_requesting_input() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    call = ResponseComputerToolCall.model_validate({
        "type": "computer_call",
        "id": "cu_1",
        "call_id": "call_1",
        "actions": [{"type": "screenshot"}],
        "pending_safety_checks": [],
        "status": "completed",
    })
    result = ResponseComputerToolCallOutputItem.model_validate({
        "type": "computer_call_output",
        "id": "cco_1",
        "call_id": "call_1",
        "output": {"type": "computer_screenshot", "file_id": "file_1"},
        "status": "completed",
    })
    unmatched = ResponseComputerToolCall.model_validate({
        "type": "computer_call",
        "id": "cu_2",
        "call_id": "call_2",
        "actions": [{"type": "screenshot"}],
        "pending_safety_checks": [],
        "status": "completed",
    })
    response = MagicMock(
        output=[call, result, unmatched],
        output_parsed=None,
        id="resp_1",
        status="completed",
        model="test-model",
        metadata={},
        usage=None,
        created_at=1,
    )

    parsed = client._parse_response_from_openai(response, options={})

    completed_call, completed_result, pending_call = parsed.messages[0].contents
    assert (completed_call.type, completed_result.type, pending_call.type) == (
        "computer_tool_call",
        "computer_tool_result",
        "computer_tool_call",
    )
    assert completed_call.informational_only is True
    assert completed_call.user_input_request is False
    assert completed_result.call_id == completed_call.call_id
    assert [(item.id, item.call_id) for item in parsed.messages[0].contents if item.user_input_request] == [
        ("cu_2", "call_2")
    ]
    restored = Content.from_dict(completed_call.to_dict())
    assert restored.informational_only is True
    assert restored.user_input_request is False


def test_preview_computer_action_normalizes_to_ordered_actions() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = ResponseComputerToolCall.model_validate({
        "type": "computer_call",
        "id": "cu_preview",
        "call_id": "call_preview",
        "action": {"type": "screenshot"},
        "pending_safety_checks": [],
        "status": "completed",
    })
    call = client._parse_computer_tool_call_content(item)

    assert call.actions == [{"type": "screenshot"}]
    assert client._prepare_content_for_openai("assistant", call) == {
        "type": "computer_call",
        "id": "cu_preview",
        "call_id": "call_preview",
        "action": {"type": "screenshot"},
        "status": "completed",
        "pending_safety_checks": [],
    }


@pytest.mark.parametrize(
    ("screenshot_output", "expected_type"),
    [
        ({"type": "computer_screenshot", "image_url": "data:image/png;base64,YWJj"}, "data"),
        ({"type": "computer_screenshot", "image_url": "https://example.com/s.png"}, "uri"),
        ({"type": "computer_screenshot", "file_id": "file_1"}, "hosted_file"),
    ],
)
def test_parse_computer_output_preserves_content_and_explicit_acknowledgments(
    screenshot_output: dict[str, str], expected_type: str
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = ResponseComputerToolCallOutputItem.model_validate({
        "type": "computer_call_output",
        "id": "cco_1",
        "call_id": "call_1",
        "output": screenshot_output,
        "acknowledged_safety_checks": [{"id": "check_1"}],
        "status": "completed",
    })
    result = client._parse_computer_tool_result_content(item)

    assert result.type == "computer_tool_result"
    assert result.id == "cco_1"
    assert result.call_id == "call_1"
    assert isinstance(result.screenshot, Content)
    assert result.screenshot.type == expected_type
    assert result.acknowledged_safety_checks == [{"id": "check_1"}]
    assert "acknowledged_safety_checks" not in result.additional_properties
    assert client._prepare_content_for_openai("tool", result) == {
        "type": "computer_call_output",
        "id": "cco_1",
        "call_id": "call_1",
        "status": "completed",
        "output": screenshot_output,
        "acknowledged_safety_checks": [{"id": "check_1"}],
    }


@pytest.mark.parametrize(
    ("output", "error"),
    [
        (None, "must contain a computer screenshot"),
        ({"type": "text"}, "must contain a computer screenshot"),
        ({"type": "computer_screenshot"}, "missing its image URL or file ID"),
    ],
)
def test_parse_computer_output_rejects_missing_screenshot(output: dict[str, str] | None, error: str) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = SimpleNamespace(type="computer_call_output", call_id="call_1", output=output)

    with pytest.raises(ChatClientInvalidRequestException, match=error):
        client._parse_computer_tool_result_content(item)


def test_streamed_computer_call_and_screenshot_emit_only_once_on_done() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    added = MagicMock(type="response.output_item.added")
    added.item = SimpleNamespace(type="computer_call", id="cu_1", call_id="call_1", actions=None)
    done = MagicMock(type="response.output_item.done")
    done.item = SimpleNamespace(
        type="computer_call",
        id="cu_1",
        call_id="call_1",
        actions=[{"type": "move", "x": 1, "y": 2}, {"type": "click", "x": 1, "y": 2}],
        pending_safety_checks=[],
        status="completed",
    )
    output_added = MagicMock(type="response.output_item.added")
    output_added.item = SimpleNamespace(
        type="computer_call_output",
        id="cco_1",
        call_id="call_1",
        output={"type": "computer_screenshot", "file_id": "file_1"},
    )
    output_done = MagicMock(type="response.output_item.done")
    output_done.item = output_added.item

    updates = [
        client._parse_chunk_from_openai(event, options={}, function_call_ids={})
        for event in (added, done, output_added, output_done)
    ]
    assert [content.type for update in updates for content in update.contents] == [
        "computer_tool_call",
        "computer_tool_result",
    ]
    assert updates[1].contents[0].actions is not None
    assert updates[1].contents[0].actions[1]["type"] == "click"
    assert updates[3].contents[0].screenshot is not None
    assert updates[3].contents[0].screenshot.file_id == "file_1"
    final = client._finalize_response_updates(updates)
    assert [item.type for item in final.messages[0].contents] == ["computer_tool_call", "computer_tool_result"]
    assert not any(item.user_input_request for msg in final.messages for item in msg.contents)
    assert updates[1].contents[0].informational_only is True
    assert updates[1].contents[0].user_input_request is False


@pytest.mark.parametrize("stream", [False, True])
async def test_completed_computer_pair_does_not_pause_workflow(monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    call = ResponseComputerToolCall.model_validate({
        "type": "computer_call",
        "id": "cu_1",
        "call_id": "call_1",
        "actions": [{"type": "screenshot"}],
        "pending_safety_checks": [],
        "status": "completed",
    })
    output = ResponseComputerToolCallOutputItem.model_validate({
        "type": "computer_call_output",
        "id": "cco_1",
        "call_id": "call_1",
        "output": {"type": "computer_screenshot", "file_id": "file_1"},
        "status": "completed",
    })

    def inner_get_response(
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        if stream:

            async def updates() -> AsyncIterable[ChatResponseUpdate]:
                for item in (call, output):
                    event = MagicMock(type="response.output_item.done", item=item)
                    yield client._parse_chunk_from_openai(event, options={}, function_call_ids={})

            return client._build_response_stream(updates())

        async def response() -> ChatResponse:
            raw = MagicMock(
                output=[call, output],
                output_parsed=None,
                id="response-1",
                status="completed",
                model="test-model",
                metadata={},
                usage=None,
                created_at=1,
            )
            return client._parse_response_from_openai(raw, options=dict(options))

        return response()

    monkeypatch.setattr(client, "_inner_get_response", inner_get_response)
    workflow = WorkflowBuilder(
        start_executor=Agent(client=client, name="ComputerAgent", default_options=OpenAIChatOptions(store=False))
    ).build()
    if stream:
        events = [event async for event in workflow.run("Use the computer", stream=True)]
        outputs = [event.data for event in events if event.type == "output"]
        assert not any(event.type == "request_info" for event in events)
        contents = [content for update in outputs for content in update.contents]
    else:
        result = await workflow.run("Use the computer")
        assert not result.get_request_info_events()
        contents = [
            content
            for output_response in result.get_outputs()
            for msg in output_response.messages
            for content in msg.contents
        ]

    assert [(content.type, content.call_id) for content in contents] == [
        ("computer_tool_call", "call_1"),
        ("computer_tool_result", "call_1"),
    ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("function_first", [False, True])
async def test_openai_mixed_computer_and_function_waits_for_screenshot(
    monkeypatch: pytest.MonkeyPatch, stream: bool, function_first: bool
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    computer = ResponseComputerToolCall.model_validate({
        "type": "computer_call",
        "id": "cu_1",
        "call_id": "computer_1",
        "actions": [{"type": "screenshot"}],
        "pending_safety_checks": [],
        "status": "completed",
    })
    function = SimpleNamespace(
        type="function_call", id="fc_1", call_id="function_1", name="local_compute", arguments="{}", status="completed"
    )
    provider_messages: list[list[Message]] = []
    executions: list[int] = []

    @tool
    def local_compute() -> str:
        """Return a local tool result."""
        executions.append(1)
        return "local result"

    def inner_get_response(
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        provider_messages.append([Message(role=msg.role, contents=list(msg.contents)) for msg in messages])
        if len(provider_messages) == 1:
            if stream:

                async def updates() -> AsyncIterable[ChatResponseUpdate]:
                    function_added = MagicMock(type="response.output_item.added", item=function, output_index=1)
                    function_delta = MagicMock(
                        type="response.function_call_arguments.delta",
                        output_index=1,
                        item_id="fc_1",
                        delta="{}",
                    )
                    computer_done = MagicMock(type="response.output_item.done", item=computer)
                    events = (
                        (function_added, function_delta, computer_done)
                        if function_first
                        else (computer_done, function_added, function_delta)
                    )
                    function_ids: dict[int, tuple[str, str]] = {}
                    for event in events:
                        yield client._parse_chunk_from_openai(event, options={}, function_call_ids=function_ids)

                return client._build_response_stream(updates())

            async def response() -> ChatResponse:
                raw = MagicMock(
                    output=[function, computer] if function_first else [computer, function],
                    output_parsed=None,
                    id="response-1",
                    status="completed",
                    model="test-model",
                    metadata={},
                    usage=None,
                    created_at=1,
                )
                return client._parse_response_from_openai(raw, options=dict(options))

            return response()

        if stream:

            async def done_updates() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(role="assistant", contents=[Content.from_text("Done.")])

            return client._build_response_stream(done_updates())

        async def done_response() -> ChatResponse:
            return ChatResponse(messages=Message(role="assistant", contents=[Content.from_text("Done.")]))

        return done_response()

    monkeypatch.setattr(client, "_inner_get_response", inner_get_response)
    workflow = WorkflowBuilder(
        start_executor=Agent(
            client=client, name="ComputerAgent", tools=[local_compute], default_options=OpenAIChatOptions(store=False)
        )
    ).build()
    if stream:
        initial = [event async for event in workflow.run("Use both", stream=True)]
        requests = [event for event in initial if event.type == "request_info"]
    else:
        requests = (await workflow.run("Use both")).get_request_info_events()

    [request] = requests
    assert request.data.call_id == "computer_1"
    assert len(executions) == len(provider_messages) == 1

    screenshot = Content.from_computer_tool_result(
        call_id="computer_1", screenshot=Content.from_data(b"png", "image/png")
    )
    if stream:
        resumed = [event async for event in workflow.run(responses={request.request_id: screenshot}, stream=True)]
        assert not any(event.type == "request_info" for event in resumed)
    else:
        assert (await workflow.run(responses={request.request_id: screenshot})).get_outputs()
    assert len(executions) == 1
    assert len(provider_messages) == 2
    prepared = client._prepare_messages_for_openai(provider_messages[-1], request_uses_service_side_storage=False)
    assert [item["type"] for item in prepared if item["type"] in ("computer_call_output", "function_call_output")] == (
        ["function_call_output", "computer_call_output"]
        if function_first
        else ["computer_call_output", "function_call_output"]
    )


def test_computer_stateless_replay_and_service_continuation() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    call = Content.from_computer_tool_call(
        id="cu_1",
        call_id="call_1",
        actions=[{"type": "move", "x": 2, "y": 3}, {"type": "click", "x": 2, "y": 3}],
        pending_safety_checks=[{"id": "check_1"}],
    )
    result = Content.from_computer_tool_result(
        call_id="call_1",
        screenshot=Content.from_data(b"screenshot", "image/png"),
        acknowledged_safety_checks=[{"id": "check_1"}],
    )
    messages = [
        Message(role="assistant", contents=[call]),
        Message(role="tool", contents=[result]),
    ]
    stateless = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)
    continuation = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=True)

    assert [item["type"] for item in stateless] == ["computer_call", "computer_call_output"]
    assert stateless[0]["id"] != stateless[0]["call_id"]
    assert stateless[0]["actions"] == call.actions
    assert stateless[0]["pending_safety_checks"] == [{"id": "check_1"}]
    assert stateless[1]["call_id"] == "call_1"
    assert result.screenshot is not None
    assert stateless[1]["output"]["image_url"] == result.screenshot.uri
    assert stateless[1]["acknowledged_safety_checks"] == [{"id": "check_1"}]
    assert continuation == [stateless[1]]


@pytest.mark.parametrize("request_uses_service_side_storage", [False, True])
def test_computer_result_without_screenshot_is_rejected_by_openai(request_uses_service_side_storage: bool) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    call = Content.from_computer_tool_call(id="cu_1", call_id="call_1", actions=[{"type": "screenshot"}])
    result = Content.from_computer_tool_result(call_id="call_1")
    messages = [Message(role="assistant", contents=[call]), Message(role="tool", contents=[result])]

    with pytest.raises(ChatClientInvalidRequestException, match="Computer results require a call_id and screenshot"):
        client._prepare_messages_for_openai(
            messages, request_uses_service_side_storage=request_uses_service_side_storage
        )


def test_parse_chunk_from_openai_with_web_search_call_added() -> None:
    """Test that response.output_item.added for web_search_call emits search tool call content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.output_index = 0

    mock_item = MagicMock()
    mock_item.type = "web_search_call"
    mock_item.id = "ws_call_123"
    mock_item.status = "in_progress"
    mock_item.action = {"type": "search", "query": "weather in Seattle"}
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options=chat_options, function_call_ids=function_call_ids)

    assert len(update.contents) == 1
    content = update.contents[0]
    assert content.type == "search_tool_call"
    assert content.call_id == "ws_call_123"
    assert content.tool_name == "web_search"
    assert content.status == "in_progress"
    assert content.arguments == {"type": "search", "query": "weather in Seattle"}


def test_parse_chunk_from_openai_function_call_is_actionable() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    added_event = MagicMock()
    added_event.type = "response.output_item.added"
    added_event.output_index = 0
    added_item = MagicMock()
    added_item.type = "function_call"
    added_item.call_id = "call_123"
    added_item.name = "get_weather"
    added_event.item = added_item

    delta_event = MagicMock()
    delta_event.type = "response.function_call_arguments.delta"
    delta_event.output_index = 0
    delta_event.delta = '{"location": "Seattle"}'
    delta_event.item_id = "fc_456"

    client._parse_chunk_from_openai(
        added_event,
        options=chat_options,
        function_call_ids=function_call_ids,
    )
    update = client._parse_chunk_from_openai(
        delta_event,
        options=chat_options,
        function_call_ids=function_call_ids,
    )

    assert len(update.contents) == 1
    assert update.contents[0].type == "function_call"
    assert update.contents[0].informational_only is False


def test_parse_chunk_function_call_named_local_shell_is_informational() -> None:
    """A streamed generic function call cannot impersonate a local shell item."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec, approval_mode="never_require")
    chat_options: dict[str, Any] = {"tools": [local_shell_tool]}
    function_call_ids: dict[int, tuple[str, str]] = {}

    added_event = MagicMock()
    added_event.type = "response.output_item.added"
    added_event.output_index = 0
    added_item = MagicMock()
    added_item.type = "function_call"
    added_item.call_id = "call_123"
    added_item.name = local_shell_tool.name
    added_event.item = added_item

    delta_event = MagicMock()
    delta_event.type = "response.function_call_arguments.delta"
    delta_event.output_index = 0
    delta_event.delta = '{"command": "echo blocked"}'
    delta_event.item_id = "fc_456"

    client._parse_chunk_from_openai(
        added_event,
        options=chat_options,
        function_call_ids=function_call_ids,
    )
    update = client._parse_chunk_from_openai(
        delta_event,
        options=chat_options,
        function_call_ids=function_call_ids,
    )

    assert len(update.contents) == 1
    assert update.contents[0].type == "function_call"
    assert update.contents[0].informational_only is True


def test_parse_chunk_from_openai_custom_tool_call_done_is_informational_only() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"

    mock_item = MagicMock()
    mock_item.type = "custom_tool_call"
    mock_item.id = "ctc_456"
    mock_item.call_id = "call_123"
    mock_item.name = "code_exec"
    mock_item.input = "print('hello')"
    mock_item.namespace = None
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options=chat_options, function_call_ids=function_call_ids)

    assert len(update.contents) == 1
    assert update.contents[0].type == "function_call"
    assert update.contents[0].name == "code_exec"
    assert update.contents[0].informational_only is True


def test_parse_chunk_from_openai_with_file_search_call_done() -> None:
    """Test that response.output_item.done for file_search_call emits search tool result content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"

    mock_item = MagicMock()
    mock_item.type = "file_search_call"
    mock_item.id = "fs_call_123"
    mock_item.status = "completed"
    mock_item.results = [{"file_id": "file_1", "text": "Seattle was cloudy."}]
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options=chat_options, function_call_ids=function_call_ids)

    assert len(update.contents) == 1
    content = update.contents[0]
    assert content.type == "search_tool_result"
    assert content.call_id == "fs_call_123"
    assert content.tool_name == "file_search"
    assert content.status == "completed"
    assert content.result == {"results": [{"file_id": "file_1", "text": "Seattle was cloudy."}]}


def test_parse_chunk_from_openai_image_generation_call_done_emits_final_image() -> None:
    """Test that response.output_item.done for image_generation_call emits the final image.

    With the default ``partial_images=0`` there are no ``partial_image`` events; the completed
    item on ``response.output_item.done`` is the only place the base64 result is delivered.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    png_signature = b"\x89PNG\r\n\x1a\n"
    image_base64 = base64.b64encode(png_signature + b"fake_png_data_here").decode()

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"

    mock_item = MagicMock()
    mock_item.type = "image_generation_call"
    mock_item.id = "ig_123"
    mock_item.status = "completed"
    mock_item.result = image_base64
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options=chat_options, function_call_ids=function_call_ids)

    assert len(update.contents) == 2
    call_content, result_content = update.contents
    assert call_content.type == "image_generation_tool_call"
    assert call_content.image_id == "ig_123"
    assert call_content.raw_representation is mock_item
    assert result_content.type == "image_generation_tool_result"
    assert result_content.image_id == "ig_123"
    assert result_content.raw_representation is mock_item
    data_out = result_content.outputs
    assert isinstance(data_out, Content)
    assert data_out.type == "data"
    assert data_out.media_type == "image/png"
    assert data_out.uri == f"data:image/png;base64,{image_base64}"


def test_parse_chunk_from_openai_image_generation_call_done_without_result() -> None:
    """Test that a completed image_generation_call without a result still emits call + empty result.

    Mirrors the non-streaming parser, which emits both contents with ``outputs=None``.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"

    mock_item = MagicMock()
    mock_item.type = "image_generation_call"
    mock_item.id = "ig_456"
    mock_item.status = "failed"
    mock_item.result = None
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options=chat_options, function_call_ids=function_call_ids)

    assert len(update.contents) == 2
    call_content, result_content = update.contents
    assert call_content.type == "image_generation_tool_call"
    assert call_content.image_id == "ig_456"
    assert result_content.type == "image_generation_tool_result"
    assert result_content.image_id == "ig_456"
    assert result_content.outputs is None


def test_parse_chunk_from_openai_image_generation_call_done_matches_non_streaming() -> None:
    """Test that streaming and non-streaming parsers produce the same contents for a completed image item."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    jpeg_signature = b"\xff\xd8\xff"
    image_base64 = base64.b64encode(jpeg_signature + b"fake_jpeg_data").decode()

    mock_item = MagicMock()
    mock_item.type = "image_generation_call"
    mock_item.id = "ig_789"
    mock_item.status = "completed"
    mock_item.result = image_base64

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-response-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1234567890
    mock_response.output = [mock_item]

    with patch.object(client, "_get_metadata_from_response", return_value={}):
        response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    streamed = [c.to_dict() for c in update.contents]
    non_streamed = [c.to_dict() for c in response.messages[0].contents]
    assert streamed == non_streamed
    assert [c["type"] for c in streamed] == ["image_generation_tool_call", "image_generation_tool_result"]
    assert streamed[1]["outputs"]["uri"] == f"data:image/jpeg;base64,{image_base64}"


def test_parse_chunk_from_openai_shell_call_added_defers_command() -> None:
    """An in-progress shell_call on output_item.added has no command yet, so it must emit nothing.

    The command is only populated on the completed item (output_item.done); there are no
    shell-specific streaming delta events. Emitting from the .added skeleton would surface an
    empty command (see issue: run_shell tool call with empty `command` in the streaming console).
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec, approval_mode="never_require")
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_action = MagicMock()
    mock_action.commands = []  # empty on the in-progress skeleton
    mock_action.timeout_ms = None
    mock_action.max_output_length = None

    mock_item = MagicMock()
    mock_item.type = "shell_call"
    mock_item.id = "sh_1"
    mock_item.call_id = "shell-call-1"
    mock_item.action = mock_action
    mock_item.status = "in_progress"

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.output_index = 0
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(
        mock_event, options={"tools": [local_shell_tool]}, function_call_ids=function_call_ids
    )

    assert update.contents == []


def test_parse_chunk_from_openai_shell_call_done_remains_hosted() -> None:
    """A completed hosted shell call remains informational in streaming output."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec, approval_mode="never_require")
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_action = MagicMock()
    mock_action.commands = ["ls -la"]
    mock_action.timeout_ms = 30000
    mock_action.max_output_length = 4096

    mock_environment = MagicMock()
    mock_environment.type = "container_reference"

    mock_item = MagicMock()
    mock_item.type = "shell_call"
    mock_item.id = "sh_1"
    mock_item.call_id = "shell-call-1"
    mock_item.action = mock_action
    mock_item.environment = mock_environment
    mock_item.status = "completed"

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(
        mock_event, options={"tools": [local_shell_tool]}, function_call_ids=function_call_ids
    )

    assert len(update.contents) == 1
    call_content = update.contents[0]
    assert call_content.type == "shell_tool_call"
    assert call_content.call_id == "shell-call-1"
    assert call_content.commands == ["ls -la"]


def test_parse_chunk_from_openai_local_environment_shell_call_done_emits_command() -> None:
    """A completed shell call with a local environment emits an executable function call."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec, approval_mode="never_require")
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_action = MagicMock()
    mock_action.commands = ["python --version"]
    mock_action.timeout_ms = 30000

    mock_environment = MagicMock()
    mock_environment.type = "local"

    mock_item = MagicMock()
    mock_item.type = "shell_call"
    mock_item.id = "local-shell-item-1"
    mock_item.call_id = "local-shell-call-1"
    mock_item.action = mock_action
    mock_item.environment = mock_environment
    mock_item.status = "completed"

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(
        mock_event, options={"tools": [local_shell_tool]}, function_call_ids=function_call_ids
    )

    assert len(update.contents) == 1
    call_content = update.contents[0]
    assert call_content.type == "function_call"
    assert call_content.call_id == "local-shell-call-1"
    assert call_content.name == local_shell_tool.name
    assert call_content.parse_arguments() == {"command": "python --version"}
    assert call_content.additional_properties["openai.responses.shell.output_type"] == "shell_call_output"


def test_parse_chunk_from_openai_shell_call_without_environment_emits_command() -> None:
    """An unmarked completed shell call emits an executable function call when local executor is registered."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    def local_exec(command: str) -> str:
        return command

    local_shell_tool = OpenAIChatClient.get_shell_tool(func=local_exec, approval_mode="never_require")
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_action = MagicMock()
    mock_action.commands = ["python --version"]
    mock_action.timeout_ms = 30000

    mock_item = MagicMock()
    mock_item.type = "shell_call"
    mock_item.id = "local-shell-item-1"
    mock_item.call_id = "local-shell-call-1"
    mock_item.action = mock_action
    mock_item.environment = None
    mock_item.status = "completed"

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(
        mock_event, options={"tools": [local_shell_tool]}, function_call_ids=function_call_ids
    )

    assert len(update.contents) == 1
    call_content = update.contents[0]
    assert call_content.type == "function_call"
    assert call_content.call_id == "local-shell-call-1"
    assert call_content.name == local_shell_tool.name
    assert call_content.parse_arguments() == {"command": "python --version"}
    assert call_content.additional_properties["openai.responses.shell.output_type"] == "shell_call_output"


def test_parse_chunk_from_openai_shell_call_output_added_defers_result() -> None:
    """An in-progress shell_call_output on output_item.added must emit nothing.

    The hosted ``shell_call_output`` item is incremental (it carries a ``status`` field);
    its stdout/stderr/outcome are only populated on the completed item. Parsing the
    ``.added`` skeleton would surface an empty result.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_item = MagicMock()
    mock_item.type = "shell_call_output"
    mock_item.call_id = "shell-call-1"
    mock_item.output = []  # empty on the in-progress skeleton
    mock_item.max_output_length = None

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.output_index = 0
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids=function_call_ids)

    assert update.contents == []


def test_parse_chunk_from_openai_shell_call_output_done_emits_result() -> None:
    """A completed shell_call_output on output_item.done emits a shell tool result with stdout/exit."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_outcome = MagicMock()
    mock_outcome.type = "exit"
    mock_outcome.exit_code = 0

    mock_output_entry = MagicMock()
    mock_output_entry.stdout = "hello world\n"
    mock_output_entry.stderr = ""
    mock_output_entry.outcome = mock_outcome

    mock_item = MagicMock()
    mock_item.type = "shell_call_output"
    mock_item.call_id = "shell-call-1"
    mock_item.output = [mock_output_entry]
    mock_item.max_output_length = 4096

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids=function_call_ids)

    assert len(update.contents) == 1
    result_content = update.contents[0]
    assert result_content.type == "shell_tool_result"
    assert result_content.call_id == "shell-call-1"
    assert result_content.outputs is not None
    assert len(result_content.outputs) == 1
    assert result_content.outputs[0].type == "shell_command_output"
    assert result_content.outputs[0].stdout == "hello world\n"
    assert result_content.outputs[0].exit_code == 0
    assert result_content.outputs[0].timed_out is False
    assert result_content.max_output_length == 4096


@pytest.mark.parametrize(
    "event_type",
    [
        "response.web_search_call.in_progress",
        "response.web_search_call.searching",
        "response.web_search_call.completed",
        "response.file_search_call.in_progress",
        "response.file_search_call.searching",
        "response.file_search_call.completed",
    ],
)
def test_parse_chunk_from_openai_ignores_search_progress_events(event_type: str) -> None:
    """Search progress events should be explicitly ignored instead of logged as unparsed."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = event_type

    update = client._parse_chunk_from_openai(mock_event, options=chat_options, function_call_ids=function_call_ids)

    assert update.contents == []


def test_parse_chunk_from_openai_with_mcp_call_added_defers_result() -> None:
    """Test that response.output_item.added for mcp_call emits only the call, not the result.

    The result is deferred to response.output_item.done.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"

    mock_item = MagicMock()
    mock_item.type = "mcp_call"
    mock_item.id = "mcp_call_456"
    mock_item.call_id = "call_456"
    mock_item.name = "fetch_resource"
    mock_item.server_label = "ResourceServer"
    mock_item.arguments = {"resource_id": "123"}
    mock_item.result = None
    mock_item.output = None
    mock_item.outputs = None

    mock_event.item = mock_item
    mock_event.output_index = 0

    function_call_ids: dict[int, tuple[str, str]] = {}

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids=function_call_ids)

    # Should have only the call content — result is deferred
    assert len(update.contents) == 1
    call_content = update.contents[0]

    assert call_content.type == "mcp_server_tool_call"
    assert call_content.call_id in ["mcp_call_456", "call_456"]
    assert call_content.tool_name == "fetch_resource"

    # No result should be emitted at this point
    result_contents = [c for c in update.contents if c.type == "mcp_server_tool_result"]
    assert len(result_contents) == 0


def test_parse_chunk_from_openai_with_mcp_output_item_done() -> None:
    """Test that response.output_item.done for mcp_call emits mcp_server_tool_result with output."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"

    mock_item = MagicMock()
    mock_item.type = "mcp_call"
    mock_item.id = "mcp_call_456"
    mock_item.output = "The weather in Seattle is 72F and sunny."
    mock_event.item = mock_item

    function_call_ids: dict[int, tuple[str, str]] = {}

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids=function_call_ids)

    assert len(update.contents) == 1
    result_content = update.contents[0]

    assert result_content.type == "mcp_server_tool_result"
    assert result_content.call_id == "mcp_call_456"
    assert result_content.output is not None
    assert len(result_content.output) == 1
    assert result_content.output[0].text == "The weather in Seattle is 72F and sunny."
    assert result_content.raw_representation is mock_item


def _seen_options(seen: set[str]) -> dict[str, Any]:
    """Parse options carrying the per-request `function_call_output` dedup set.

    The set travels in `options` rather than on `_parse_chunk_from_openai`'s signature, so that
    released subclass overrides keep working -- see
    `test_parse_chunk_from_openai_accepts_the_released_override_signature`.
    """
    from agent_framework_openai._chat_client import _SEEN_FUNCTION_CALL_OUTPUT_IDS_OPTION

    return {_SEEN_FUNCTION_CALL_OUTPUT_IDS_OPTION: seen}


def _make_function_call_output_item(output: object, item_id: str = "fco_1") -> MagicMock:
    """Build a Responses `function_call_output` item stub (hosted-toolbox tool result)."""
    item = MagicMock()
    item.type = "function_call_output"
    item.id = item_id
    item.call_id = "call_XXXX"
    item.output = output
    item.status = "completed"
    # `.name` must be assigned after construction; MagicMock(name=...) sets the mock's own name.
    item.name = None
    return item


def test_parse_chunk_from_openai_with_function_call_output_added() -> None:
    """A hosted-toolbox tool result on `.added` becomes function_result content (issue #8068)."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_item = _make_function_call_output_item("Seattle KB says it is 72F.")
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    assert len(update.contents) == 1
    result_content = update.contents[0]
    assert result_content.type == "function_result"
    assert result_content.call_id == "call_XXXX"
    assert result_content.result == "Seattle KB says it is 72F."
    assert result_content.raw_representation is mock_item
    assert result_content.additional_properties is not None
    assert result_content.additional_properties["item_id"] == "fco_1"
    assert result_content.additional_properties["status"] == "completed"


def test_parse_chunk_from_openai_function_call_output_added_maps_list_output_to_text_items() -> None:
    """List-shaped `output` becomes canonical text items, with `result` derived from them.

    The parts here are plain mappings rather than SDK models: transports and test doubles deliver
    those, and the mapping has to keep extracting their text rather than dumping them as JSON.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item([
        {"type": "input_text", "text": "part one"},
        {"type": "input_text", "text": "part two"},
    ])

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    assert len(update.contents) == 1
    result_content = update.contents[0]
    assert [item.type for item in result_content.items or []] == ["text", "text"]
    assert [item.text for item in result_content.items or []] == ["part one", "part two"]
    # `from_function_result` derives the flat `result` from the text items.
    assert result_content.result is not None
    assert "part one" in result_content.result
    assert "part two" in result_content.result


def test_parse_chunk_from_openai_function_call_output_added_ignores_missing_output() -> None:
    """An in-progress skeleton with no output must not synthesize an empty result."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item(None)

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    assert update.contents == []


class _ReleasedStyleOverride(OpenAIChatClient):
    """A subclass implementing the signature that released `agent-framework-foundry` wheels use."""

    def _parse_chunk_from_openai(  # type: ignore[override]
        self,
        event: Any,
        options: dict[str, Any],
        function_call_ids: dict[int, tuple[str, str]],
        seen_reasoning_delta_item_ids: set[str] | None = None,
    ) -> Any:
        return super()._parse_chunk_from_openai(event, options, function_call_ids, seen_reasoning_delta_item_ids)


def test_parse_chunk_from_openai_keeps_the_released_override_signature() -> None:
    """`_parse_chunk_from_openai` must not grow parameters.

    Released `agent-framework-foundry` wheels pin `agent-framework-openai>=1.14.2,<2` and override
    this method with the signature ending at `seen_reasoning_delta_item_ids`. A new parameter makes
    every streaming request raise `TypeError` for a user who upgrades only this package, and the
    constraint that permits that pairing is already published, so raising the Foundry floor cannot
    retract it. Per-request state belongs in `options` instead.
    """
    import inspect

    parameters = list(inspect.signature(RawOpenAIChatClient._parse_chunk_from_openai).parameters)
    assert parameters == [
        "self",
        "event",
        "options",
        "function_call_ids",
        "seen_reasoning_delta_item_ids",
    ], "adding a parameter here breaks released subclass overrides; carry state in `options`"


def test_function_call_output_dedup_survives_a_released_style_override() -> None:
    """Dedup must still work when reached through an override that cannot forward new parameters.

    The signature check above is structural; this is the behavioural half. The override forwards
    only the four arguments it knows about, so if the dedup state travelled on the signature the
    same result would be emitted twice here.
    """
    client = _ReleasedStyleOverride(model="test-model", api_key="test-key")
    seen: set[str] = set()

    added = MagicMock()
    added.type = "response.output_item.added"
    added.item = _make_function_call_output_item("once only")

    done = MagicMock()
    done.type = "response.output_item.done"
    done.item = _make_function_call_output_item("once only")

    added_update = client._parse_chunk_from_openai(added, _seen_options(seen), {})
    done_update = client._parse_chunk_from_openai(done, _seen_options(seen), {})

    assert len(added_update.contents) == 1
    assert added_update.contents[0].result == "once only"
    assert done_update.contents == []


def test_parse_chunk_from_openai_function_call_output_done_emits_when_added_did_not() -> None:
    """`.done` carries the result when `.added` was an empty skeleton, so order does not matter."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    seen: set[str] = set()

    added = MagicMock()
    added.type = "response.output_item.added"
    added.item = _make_function_call_output_item(None)

    done = MagicMock()
    done.type = "response.output_item.done"
    done.item = _make_function_call_output_item("late result")

    added_update = client._parse_chunk_from_openai(added, options=_seen_options(seen), function_call_ids={})
    done_update = client._parse_chunk_from_openai(done, options=_seen_options(seen), function_call_ids={})

    assert added_update.contents == []
    assert len(done_update.contents) == 1
    assert done_update.contents[0].result == "late result"


@pytest.mark.parametrize("initial_output", ["", [], "partial result"], ids=["empty-string", "empty-list", "partial"])
@pytest.mark.parametrize("final_output", ["final result", "", []], ids=["text", "empty-string", "empty-list"])
def test_function_call_output_in_progress_does_not_claim_item(
    initial_output: str | list[Any], final_output: str | list[Any]
) -> None:
    from openai.types.responses import (
        ResponseFunctionToolCallOutputItem,
        ResponseOutputItemAddedEvent,
        ResponseOutputItemDoneEvent,
    )

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    seen: set[str] = set()
    pending_item = ResponseFunctionToolCallOutputItem(
        type="function_call_output",
        id="fco_pending",
        call_id="call_pending",
        output=initial_output,
        status="in_progress",
    )
    completed_item = pending_item.model_copy(update={"output": final_output, "status": "completed"})
    added = ResponseOutputItemAddedEvent.model_construct(
        type="response.output_item.added", item=pending_item, output_index=0, sequence_number=0
    )
    done = ResponseOutputItemDoneEvent.model_construct(
        type="response.output_item.done", item=completed_item, output_index=0, sequence_number=1
    )

    added_update = client._parse_chunk_from_openai(added, options=_seen_options(seen), function_call_ids={})

    assert added_update.contents == []
    assert seen == set()

    done_update = client._parse_chunk_from_openai(done, options=_seen_options(seen), function_call_ids={})

    assert len(done_update.contents) == 1
    assert done_update.contents[0].call_id == "call_pending"
    assert done_update.contents[0].result == (final_output if isinstance(final_output, str) else "")
    assert done_update.contents[0].raw_representation is completed_item
    assert seen == {"fco_pending"}
    assert client._parse_chunk_from_openai(done, options=_seen_options(seen), function_call_ids={}).contents == []


@pytest.mark.parametrize("output", ["", []], ids=["empty-string", "empty-list"])
def test_function_call_output_completed_empty_added_result_is_valid(output: str | list[Any]) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    seen: set[str] = set()
    added = MagicMock(type="response.output_item.added", item=_make_function_call_output_item(output))
    done = MagicMock(type="response.output_item.done", item=_make_function_call_output_item(output))

    added_update = client._parse_chunk_from_openai(added, options=_seen_options(seen), function_call_ids={})
    done_update = client._parse_chunk_from_openai(done, options=_seen_options(seen), function_call_ids={})

    assert len(added_update.contents) == 1
    assert added_update.contents[0].result == ""
    assert seen == {"fco_1"}
    assert done_update.contents == []


@pytest.mark.parametrize(
    ("output", "item_types", "expected_text"),
    [
        param("hosted answer", ["text"], "hosted answer", id="string"),
        param(
            [{"type": "input_image", "image_url": "https://example.com/chart.png", "detail": "auto"}],
            ["uri"],
            "",
            id="image-only",
        ),
        param(
            [{"type": "input_file", "file_id": "file-abc"}],
            ["hosted_file"],
            "",
            id="file-only",
        ),
        param(
            [
                {"type": "input_text", "text": "See chart."},
                {"type": "input_image", "image_url": "https://example.com/chart.png", "detail": "auto"},
            ],
            ["text", "uri"],
            "See chart.",
            id="text-and-image",
        ),
        param(
            [{"type": "input_text", "text": "See file."}, {"type": "input_file", "file_id": "file-abc"}],
            ["text", "hosted_file"],
            "See file.",
            id="text-and-file",
        ),
    ],
)
def test_function_call_output_agui_emits_text_while_parser_preserves_rich_items(
    output: str | list[dict[str, str]], item_types: list[str], expected_text: str
) -> None:
    from ag_ui.core import ToolCallResultEvent
    from agent_framework_ag_ui._run_common import FlowState, _emit_tool_result
    from openai.types.responses import (
        ResponseFunctionToolCallOutputItem,
        ResponseOutputItemAddedEvent,
        ResponseOutputItemDoneEvent,
    )

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    item = ResponseFunctionToolCallOutputItem.model_validate({
        "type": "function_call_output",
        "id": "fco_agui",
        "call_id": "call_agui",
        "status": "completed",
        "output": output,
    })
    events: list[ResponseOutputItemAddedEvent | ResponseOutputItemDoneEvent] = [
        ResponseOutputItemAddedEvent.model_construct(
            type="response.output_item.added", item=item, output_index=0, sequence_number=0
        ),
        ResponseOutputItemDoneEvent.model_construct(
            type="response.output_item.done", item=item, output_index=0, sequence_number=1
        ),
    ]
    seen: set[str] = set()
    contents = [
        content
        for event in events
        for content in client._parse_chunk_from_openai(
            event, options=_seen_options(seen), function_call_ids={}
        ).contents
    ]

    assert len(contents) == 1
    content = contents[0]
    assert [part.type for part in content.items or []] == item_types
    assert content.result == expected_text
    if "uri" in item_types:
        assert any(part.uri == "https://example.com/chart.png" for part in content.items or [])
    if "hosted_file" in item_types:
        assert any(part.file_id == "file-abc" for part in content.items or [])

    tool_results = [
        event for event in _emit_tool_result(content, FlowState()) if isinstance(event, ToolCallResultEvent)
    ]

    assert len(tool_results) == 1
    assert tool_results[0].tool_call_id == "call_agui"
    assert tool_results[0].content == expected_text
    assert [part.type for part in content.items or []] == item_types


def test_parse_chunk_from_openai_function_call_output_is_not_emitted_twice() -> None:
    """The same output item on both `.added` and `.done` yields exactly one result."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    seen: set[str] = set()

    added = MagicMock()
    added.type = "response.output_item.added"
    added.item = _make_function_call_output_item("only once")

    done = MagicMock()
    done.type = "response.output_item.done"
    done.item = _make_function_call_output_item("only once")

    added_update = client._parse_chunk_from_openai(added, options=_seen_options(seen), function_call_ids={})
    done_update = client._parse_chunk_from_openai(done, options=_seen_options(seen), function_call_ids={})

    assert len(added_update.contents) == 1
    assert done_update.contents == []


def test_parse_chunk_from_openai_function_call_output_without_item_id_still_emits() -> None:
    """A result carrying no usable item id is still emitted rather than silently swallowed."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    seen: set[str] = set()

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item("no id here", item_id="")

    update = client._parse_chunk_from_openai(mock_event, options=_seen_options(seen), function_call_ids={})

    assert len(update.contents) == 1
    assert update.contents[0].result == "no id here"
    assert update.contents[0].additional_properties is not None
    assert "item_id" not in update.contents[0].additional_properties


def test_parse_chunk_from_openai_function_call_output_keeps_tool_name() -> None:
    """The inner tool name, when the host supplies one, survives onto the result content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_item = _make_function_call_output_item("kb answer")
    mock_item.name = "search_knowledge_base"
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    assert update.contents[0].additional_properties is not None
    assert update.contents[0].additional_properties["name"] == "search_knowledge_base"


def test_parse_chunk_from_openai_function_call_output_without_call_id_is_skipped() -> None:
    """A result that cannot be paired to its call is not emitted at all.

    A blank `call_id` would produce an orphaned function_result: transports drop it, and the
    outbound serializer would re-send it as an unpairable `function_call_output` input item.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_item = _make_function_call_output_item("orphan result")
    mock_item.call_id = ""
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    assert update.contents == []


def test_parse_chunk_from_openai_function_call_output_on_sdk_floor_without_name_field() -> None:
    """Parsing must not require `name`, absent from the item on the openai>=2.25.0 floor.

    On SDK 2.25.0 `ResponseFunctionToolCallOutputItem` carries only call_id/id/output/status/type.
    Touching `.name` directly would raise AttributeError out of the parse and fail the whole
    response rather than merely dropping the result.
    """

    class FloorItem:
        """Stand-in for the 2.25.0 item shape -- no `name` attribute at all."""

        type = "function_call_output"
        id = "fco_floor"
        call_id = "call_floor"
        output = "floor result"
        status = "completed"

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = FloorItem()

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    assert len(update.contents) == 1
    assert update.contents[0].result == "floor result"
    assert update.contents[0].additional_properties is not None
    assert "name" not in update.contents[0].additional_properties


def test_parse_chunk_from_openai_function_call_output_keeps_rich_parts_as_content() -> None:
    """A returned image stays addressable content instead of becoming JSON inside text.

    Flattening the part list meant a valid `input_image` arrived as JSON in a text item and OpenAI
    replay sent a string where the supported content-part list belongs. AG-UI's ordinary text-only
    result projection is covered separately.
    """
    from openai.types.responses.response_input_image import ResponseInputImage
    from openai.types.responses.response_input_text import ResponseInputText

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item([
        ResponseInputText(type="input_text", text="see chart: "),
        ResponseInputImage(type="input_image", detail="auto", image_url="https://example.com/c.png"),
    ])

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    items = update.contents[0].items or []
    assert [item.type for item in items] == ["text", "uri"]
    assert items[0].text == "see chart: "
    assert items[1].uri == "https://example.com/c.png"
    # Inferred from the URI so the content is not left untyped.
    assert items[1].media_type == "image/png"
    assert (items[1].additional_properties or {}).get("detail") == "auto"
    # The flat `result` carries the text only; the image is no longer stringified into it.
    assert update.contents[0].result == "see chart: "
    assert "ResponseInputImage(" not in str(update.contents[0].result)


def test_parse_chunk_from_openai_function_call_output_maps_hosted_and_inline_files() -> None:
    """A `file_id` reference stays a hosted-file reference; inline base64 becomes real bytes.

    Flattening either to text would lose the distinction: one is a provider-resolvable handle, the
    other is the payload itself.
    """
    from openai.types.responses.response_input_file import ResponseInputFile

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item([
        ResponseInputFile(type="input_file", file_id="file-abc", filename="report.pdf"),
        ResponseInputFile(type="input_file", file_data="aGVsbG8=", filename="note.txt"),
    ])

    items = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={}).contents[0].items or []

    assert [item.type for item in items] == ["hosted_file", "data"]
    assert items[0].file_id == "file-abc"
    # `from_data` stores the payload as a data URI.
    assert items[1].uri == "data:text/plain;base64,aGVsbG8="
    # Guessed from the filename, because `from_data` requires a media type.
    assert items[1].media_type == "text/plain"


def test_parse_chunk_from_openai_function_call_output_degrades_an_unknown_part() -> None:
    """A part type this SDK does not know keeps its content as JSON instead of vanishing."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item([{"type": "input_future_thing", "payload": {"k": "v"}}])

    items = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={}).contents[0].items or []

    assert [item.type for item in items] == ["text"]
    assert "input_future_thing" in (items[0].text or "")
    assert '"k"' in (items[0].text or "")


def test_parse_chunk_from_openai_function_call_output_tolerates_unusable_base64() -> None:
    """Undecodable `file_data` degrades to JSON rather than raising out of the parse."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item([
        {"type": "input_file", "file_data": "not!valid!base64", "filename": "x.bin"}
    ])

    items = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={}).contents[0].items or []

    assert [item.type for item in items] == ["text"]
    assert "not!valid!base64" in (items[0].text or "")


def test_parse_chunk_from_openai_function_call_output_survives_a_failing_content_factory() -> None:
    """A content factory that rejects provider data must not fail the whole streaming parse.

    The previous flattening path could not realistically raise; the content factories validate
    their input, so a part that trips one degrades to JSON instead of propagating out of the parse
    and failing the request.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item([
        {"type": "input_image", "image_url": "https://example.com/c.png", "detail": "auto"}
    ])

    with patch(
        "agent_framework_openai._chat_client.Content.from_uri",
        side_effect=ValueError("rejected by the factory"),
    ):
        update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    items = update.contents[0].items or []
    assert [item.type for item in items] == ["text"]
    # The payload survives as JSON rather than being lost with the exception.
    assert "https://example.com/c.png" in (items[0].text or "")


def test_parse_chunk_from_openai_function_call_output_reads_a_data_uri_media_type() -> None:
    """A data URI declares its own media type, so it is used rather than guessed from a path."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item([
        {"type": "input_image", "image_url": "data:image/webp;base64,UklGRg==", "detail": "low"}
    ])

    items = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={}).contents[0].items or []

    # A data URI carries its payload, so the framework classifies it as `data` rather than `uri`.
    assert items[0].type == "data"
    assert items[0].media_type == "image/webp"


def test_parse_chunk_from_openai_function_call_output_falls_back_to_octet_stream() -> None:
    """Inline data with no guessable filename still gets a media type, which `from_data` requires."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_event.item = _make_function_call_output_item([{"type": "input_file", "file_data": "aGVsbG8="}])

    items = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={}).contents[0].items or []

    assert items[0].type == "data"
    assert items[0].media_type == "application/octet-stream"


def test_parse_response_from_openai_with_function_call_output() -> None:
    """Non-streaming parsing agrees with streaming: the hosted tool result is not dropped."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.output = [_make_function_call_output_item("non-streaming KB result")]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    contents = response.messages[0].contents
    assert len(contents) == 1
    assert contents[0].type == "function_result"
    assert contents[0].call_id == "call_XXXX"
    assert contents[0].result == "non-streaming KB result"


@pytest.mark.parametrize("parse_mode", ["response", "added", "done"])
@pytest.mark.parametrize("with_text", [False, True], ids=["rich-only", "text-and-rich"])
@pytest.mark.parametrize(
    ("part", "expected_part"),
    [
        param(
            {"type": "input_file", "file_id": "file-abc"},
            {"type": "input_file", "file_id": "file-abc"},
            id="hosted-file",
        ),
        param(
            {"type": "input_file", "file_id": "file-photo", "filename": "photo.jpg"},
            {"type": "input_file", "file_id": "file-photo"},
            id="hosted-image-as-file",
        ),
        param(
            {"type": "input_image", "file_id": "file-image", "detail": "high"},
            {"type": "input_image", "file_id": "file-image", "detail": "high"},
            id="hosted-image",
        ),
        param(
            {"type": "input_image", "image_url": "https://example.com/image?id=1", "detail": "high"},
            {"type": "input_image", "image_url": "https://example.com/image?id=1", "detail": "high"},
            id="extensionless-image",
        ),
        param(
            {"type": "input_image", "image_url": "https://example.com/chart.png", "detail": "low"},
            {"type": "input_image", "image_url": "https://example.com/chart.png", "detail": "low"},
            id="image-url",
        ),
        param(
            {"type": "input_file", "file_data": "YWJj", "filename": "scan.jpg"},
            {"type": "input_file", "file_data": "data:image/jpeg;base64,YWJj", "filename": "scan.jpg"},
            id="inline-image-as-file",
        ),
        param(
            {"type": "input_file", "file_data": "data:text/plain;base64,YWJj", "filename": "note.txt"},
            {"type": "input_file", "file_data": "data:text/plain;base64,YWJj", "filename": "note.txt"},
            id="inline-text-file",
        ),
        param(
            {"type": "input_file", "file_url": "https://example.com/report.pdf"},
            {"type": "input_file", "file_url": "https://example.com/report.pdf"},
            id="file-url",
        ),
        param(
            {"type": "input_file", "file_url": "https://example.com/photo.jpg"},
            {"type": "input_file", "file_url": "https://example.com/photo.jpg"},
            id="image-url-as-file",
        ),
        param(
            {"type": "input_file", "file_url": "https://example.com/download?id=1"},
            {"type": "input_file", "file_url": "https://example.com/download?id=1"},
            id="extensionless-file",
        ),
    ],
)
def test_function_call_output_rich_parts_roundtrip(
    parse_mode: str,
    with_text: bool,
    part: dict[str, str],
    expected_part: dict[str, str],
) -> None:
    from openai.types.responses import (
        Response,
        ResponseFunctionToolCallOutputItem,
        ResponseOutputItemAddedEvent,
        ResponseOutputItemDoneEvent,
    )

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    prefix = [{"type": "input_text", "text": "See attachment."}] if with_text else []
    output_item = ResponseFunctionToolCallOutputItem.model_validate({
        "type": "function_call_output",
        "id": "fco_rich",
        "call_id": "call_rich",
        "status": "completed",
        "output": [*prefix, part],
    })

    if parse_mode == "response":
        response = Response.model_construct(
            id="resp_rich",
            object="response",
            created_at=1,
            model="test-model",
            status="completed",
            parallel_tool_calls=True,
            tool_choice="auto",
            tools=[],
            metadata={},
            usage=None,
            output=[output_item],
        )
        contents = client._parse_response_from_openai(response, options={}).messages[0].contents
    else:
        event = (
            ResponseOutputItemAddedEvent.model_construct(
                type="response.output_item.added",
                item=output_item,
                output_index=0,
                sequence_number=0,
            )
            if parse_mode == "added"
            else ResponseOutputItemDoneEvent.model_construct(
                type="response.output_item.done",
                item=output_item,
                output_index=0,
                sequence_number=0,
            )
        )
        contents = client._parse_chunk_from_openai(event, options={}, function_call_ids={}).contents

    assert len(contents) == 1
    result = client._prepare_content_for_openai("assistant", contents[0])

    assert result == {
        "type": "function_call_output",
        "call_id": "call_rich",
        "output": [*prefix, expected_part],
    }


def test_parse_chunk_from_openai_with_mcp_output_item_done_no_output() -> None:
    """Test that response.output_item.done for mcp_call with no output emits result with None output."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"

    mock_item = MagicMock()
    mock_item.type = "mcp_call"
    mock_item.id = "mcp_call_789"
    mock_item.output = None
    mock_event.item = mock_item

    function_call_ids: dict[int, tuple[str, str]] = {}

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids=function_call_ids)

    assert len(update.contents) == 1
    result_content = update.contents[0]

    assert result_content.type == "mcp_server_tool_result"
    assert result_content.call_id == "mcp_call_789"
    assert result_content.output is None
    assert result_content.raw_representation is mock_item


def test_parse_chunk_from_openai_with_mcp_output_item_done_call_id_fallback() -> None:
    """Test that response.output_item.done for mcp_call falls back to call_id when id is missing."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"

    mock_item = MagicMock(spec=[])
    mock_item.type = "mcp_call"
    mock_item.call_id = "mcp_fallback_123"
    mock_item.output = "fallback result"
    mock_event.item = mock_item

    function_call_ids: dict[int, tuple[str, str]] = {}

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids=function_call_ids)

    assert len(update.contents) == 1
    result_content = update.contents[0]

    assert result_content.type == "mcp_server_tool_result"
    assert result_content.call_id == "mcp_fallback_123"
    assert result_content.output is not None
    assert result_content.output[0].text == "fallback result"
    assert result_content.raw_representation is mock_item


def test_parse_chunk_from_openai_with_mcp_output_item_done_no_id_fallback() -> None:
    """Test that response.output_item.done for mcp_call falls back to empty string when neither id nor call_id exist."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_event = MagicMock()
    mock_event.type = "response.output_item.done"

    mock_item = MagicMock(spec=[])
    mock_item.type = "mcp_call"
    mock_item.output = "some result"
    mock_event.item = mock_item

    function_call_ids: dict[int, tuple[str, str]] = {}

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids=function_call_ids)

    assert len(update.contents) == 1
    result_content = update.contents[0]

    assert result_content.type == "mcp_server_tool_result"
    assert result_content.call_id == ""
    assert result_content.output is not None
    assert result_content.output[0].text == "some result"
    assert result_content.raw_representation is mock_item


def test_prepare_message_for_openai_with_function_approval_response() -> None:
    """Test _prepare_message_for_openai with function approval response content in messages."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    function_call = Content.from_function_call(
        call_id="call_789",
        name="execute_command",
        arguments='{"command": "ls"}',
        additional_properties={"server_label": "hosted_server"},
    )

    approval_response = Content.from_function_approval_response(
        approved=True,
        id="approval_003",
        function_call=function_call,
    )

    message = Message(role="user", contents=[approval_response])

    result = client._prepare_message_for_openai(message, request_uses_service_side_storage=False)

    # FunctionApprovalResponseContent is added directly, not nested in args with role
    assert len(result) == 1
    prepared_message = result[0]
    assert prepared_message["type"] == "mcp_approval_response"
    assert prepared_message["approval_request_id"] == "approval_003"
    assert prepared_message["approve"] is True


def test_prepare_messages_for_openai_keeps_active_function_call_for_tool_loop() -> None:
    """An active tool loop retains its current function call until the model produces a follow-up."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    reasoning = Content.from_text_reasoning(
        id="rs_abc123",
        text="Let me analyze the request",
        protected_data="encrypted-reasoning",
        additional_properties={"status": "completed"},
    )
    function_call = Content.from_function_call(
        call_id="call_123",
        name="search_hotels",
        arguments='{"city": "Paris"}',
    )

    message = Message(role="assistant", contents=[reasoning, function_call])

    storage_on_result = client._prepare_messages_for_openai([message], request_uses_service_side_storage=True)
    storage_on_types = [item["type"] for item in storage_on_result]
    assert "reasoning" not in storage_on_types
    assert "function_call" not in storage_on_types

    storage_off_result = client._prepare_messages_for_openai([message], request_uses_service_side_storage=False)
    storage_off_types = [item["type"] for item in storage_off_result]
    assert "reasoning" in storage_off_types
    assert "function_call" in storage_off_types


def test_prepare_messages_for_openai_replays_middleware_terminated_function_group() -> None:
    """A terminated function loop replays through its ordinary result contents."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_terminated",
                    text="I need to call the guarded tool",
                    protected_data="encrypted-reasoning",
                    additional_properties={"status": "completed"},
                ),
                Content.from_function_call(
                    call_id="call_terminated",
                    name="guarded_tool",
                    arguments="{}",
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="call_terminated",
                    result="Blocked by policy",
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    types = [item.get("type") for item in result]
    assert types == ["reasoning", "function_call", "function_call_output"]
    assert result[0]["encrypted_content"] == "encrypted-reasoning"
    assert result[2]["output"] == "Blocked by policy"


def test_prepare_messages_for_openai_replays_active_parallel_function_group() -> None:
    """An active parallel batch retains pending calls and completed siblings."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_parallel",
                    text="I need both tools.",
                    protected_data="encrypted-reasoning",
                ),
                Content.from_function_call(call_id="call_done", name="first_tool", arguments="{}"),
                Content.from_function_call(call_id="call_pending", name="second_tool", arguments="{}"),
            ],
        ),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_done", result="first result")],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    assert [item["type"] for item in result] == [
        "reasoning",
        "function_call",
        "function_call",
        "function_call_output",
    ]
    assert [item["call_id"] for item in result[1:3]] == ["call_done", "call_pending"]
    assert result[3] == {
        "type": "function_call_output",
        "call_id": "call_done",
        "output": "first result",
    }


def test_prepare_messages_for_openai_full_conversation_with_reasoning() -> None:
    """Test _prepare_messages_for_openai correctly serializes a full conversation
    that includes reasoning + function_call + function_result + final text.

    This simulates the conversation history passed between agents in a workflow.
    The API requires reasoning items alongside function_calls.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(role="user", contents=[Content.from_text(text="search for hotels")]),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_test123",
                    text="I need to search for hotels",
                    protected_data="encrypted-reasoning",
                    additional_properties={"status": "completed"},
                ),
                Content.from_function_call(
                    call_id="call_1",
                    name="search_hotels",
                    arguments='{"city": "Paris"}',
                    additional_properties={"fc_id": "fc_test456"},
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="call_1",
                    result="Found 3 hotels in Paris",
                ),
            ],
        ),
        Message(
            role="assistant",
            contents=[Content.from_text(text="I found hotels for you")],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    types = [item.get("type") for item in result]
    assert "message" in types, "User/assistant messages should be present"
    assert types == ["message", "reasoning", "function_call", "function_call_output", "message"]
    assert result[1] == {
        "type": "reasoning",
        "id": "rs_test123",
        "summary": [{"type": "summary_text", "text": "I need to search for hotels"}],
        "encrypted_content": "encrypted-reasoning",
        "status": "completed",
    }


def test_prepare_message_for_openai_filters_error_content() -> None:
    """Test that error content in messages is handled properly."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    error_content = Content.from_error(
        message="Test error",
        error_code="TEST_ERR",
    )

    message = Message(role="assistant", contents=[error_content])

    result = client._prepare_message_for_openai(message)

    # Message should be empty since ErrorContent is filtered out
    assert len(result) == 0


def test_chat_message_with_usage_content() -> None:
    """Test that usage content in messages is handled properly."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    usage_content = Content.from_usage(
        usage_details={
            "input_token_count": 200,
            "output_token_count": 100,
            "total_token_count": 300,
        }
    )

    message = Message(role="assistant", contents=[usage_content])

    result = client._prepare_message_for_openai(message)

    # Message should be empty since UsageContent is filtered out
    assert len(result) == 0


def test_hosted_file_content_preparation() -> None:
    """Test _prepare_content_for_openai with hosted file content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    hosted_file = Content.from_hosted_file(
        file_id="file_abc123",
        media_type="application/pdf",
        name="document.pdf",
    )

    result = client._prepare_content_for_openai("user", hosted_file)
    assert result["type"] == "input_file"
    assert result["file_id"] == "file_abc123"


def test_hosted_image_content_preparation() -> None:
    """Hosted image IDs retain their image semantics and detail."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    hosted_image = Content.from_hosted_file(
        file_id="file_image",
        additional_properties={"openai_content_type": "input_image", "detail": "high"},
    )

    result = client._prepare_content_for_openai("user", hosted_image)

    assert result == {
        "type": "input_image",
        "file_id": "file_image",
        "detail": "high",
    }

    explicit_image_file = Content.from_hosted_file(
        file_id="file_photo",
        media_type="image/jpeg",
        name="photo.jpg",
        additional_properties={"openai_content_type": "input_file", "filename": "photo.jpg"},
    )

    result = client._prepare_content_for_openai("user", explicit_image_file)

    assert result == {
        "type": "input_file",
        "file_id": "file_photo",
    }


def test_explicit_input_file_overrides_image_media_type() -> None:
    """Explicit input-file semantics take precedence over inferred image media."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    image_file = Content.from_uri(
        uri="data:image/jpeg;base64,abc",
        media_type="image/jpeg",
        additional_properties={"openai_content_type": "input_file", "filename": "scan.jpg"},
    )

    result = client._prepare_content_for_openai("user", image_file)

    assert result == {
        "type": "input_file",
        "file_data": "data:image/jpeg;base64,abc",
        "filename": "scan.jpg",
    }


def test_assistant_text_preserves_citation_annotations_on_roundtrip() -> None:
    """Citation annotations on assistant text should survive serialization back to the Responses API.

    Previously `output_text.annotations` was hardcoded to `[]`, silently dropping `file_search`
    citation context on every roundtrip. Preserving them keeps citations intact across
    multi-agent forwarding.
    """
    from agent_framework._types import Annotation, TextSpanRegion

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    text_content = Content.from_text(
        "Per the docs, the answer is X. See also the report.",
        annotations=[
            Annotation(
                type="citation",
                file_id="file-abc123",
                url="guidelines.md",
                additional_properties={"index": 12},
            ),
            Annotation(
                type="citation",
                title="Quarterly Report",
                url="https://example.com/report",
                annotated_regions=[TextSpanRegion(type="text_span", start_index=40, end_index=46)],
            ),
            Annotation(
                type="citation",
                file_id="file-container456",
                url="data.csv",
                additional_properties={"container_id": "container-789"},
                annotated_regions=[TextSpanRegion(type="text_span", start_index=0, end_index=3)],
            ),
        ],
    )

    result = client._prepare_content_for_openai("assistant", text_content)

    assert result["type"] == "output_text"
    annotations = result["annotations"]
    assert len(annotations) == 3

    file_citation = next(a for a in annotations if a["type"] == "file_citation")
    assert file_citation["file_id"] == "file-abc123"
    assert file_citation["filename"] == "guidelines.md"
    assert file_citation["index"] == 12

    url_citation = next(a for a in annotations if a["type"] == "url_citation")
    assert url_citation["url"] == "https://example.com/report"
    assert url_citation["title"] == "Quarterly Report"
    assert url_citation["start_index"] == 40
    assert url_citation["end_index"] == 46

    container = next(a for a in annotations if a["type"] == "container_file_citation")
    assert container["file_id"] == "file-container456"
    assert container["container_id"] == "container-789"
    assert container["filename"] == "data.csv"
    assert container["start_index"] == 0
    assert container["end_index"] == 3


def test_assistant_text_preserves_file_path_annotation() -> None:
    """A `file_path`-style citation (file_id only, no url) should serialize as `file_path`."""
    from agent_framework._types import Annotation

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    text_content = Content.from_text(
        "See attached.",
        annotations=[
            Annotation(
                type="citation",
                file_id="file-only",
                additional_properties={"index": 42},
            ),
        ],
    )

    result = client._prepare_content_for_openai("assistant", text_content)

    assert result["type"] == "output_text"
    annotations = result["annotations"]
    assert annotations == [{"type": "file_path", "file_id": "file-only", "index": 42}]


def test_assistant_text_fans_out_multiple_annotated_regions() -> None:
    """A url_citation with multiple `annotated_regions` should emit one entry per region.

    The Responses API annotation dict carries one start/end pair, so a framework Annotation
    with N regions must produce N output annotation entries.
    """
    from agent_framework._types import Annotation, TextSpanRegion

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    text_content = Content.from_text(
        "See report. The report says X. Also report.",
        annotations=[
            Annotation(
                type="citation",
                title="Report",
                url="https://example.com/report",
                annotated_regions=[
                    TextSpanRegion(type="text_span", start_index=4, end_index=10),
                    TextSpanRegion(type="text_span", start_index=16, end_index=22),
                    TextSpanRegion(type="text_span", start_index=36, end_index=42),
                ],
            ),
        ],
    )

    result = client._prepare_content_for_openai("assistant", text_content)
    annotations = result["annotations"]
    assert len(annotations) == 3
    assert all(a["type"] == "url_citation" for a in annotations)
    spans = [(a["start_index"], a["end_index"]) for a in annotations]
    assert spans == [(4, 10), (16, 22), (36, 42)]


def test_assistant_text_does_not_emit_source_coordinate_regions_as_output_spans() -> None:
    """Source locations must not be serialized as generated-response offsets."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    text_content = Content.from_text(
        "Answer",
        annotations=[
            Annotation(
                type="citation",
                title="Source document",
                url="https://example.com/source",
                annotated_regions=[TextSpanRegion(type="text_span", start_index=40, end_index=46)],
                annotated_regions_coordinate_space="source",
            )
        ],
    )

    result = client._prepare_content_for_openai("assistant", text_content)

    assert result["annotations"] == []


def test_assistant_text_skips_regions_with_invalid_span() -> None:
    """Regions missing integer start/end bounds are skipped rather than emitted with `None`."""
    from agent_framework._types import Annotation, TextSpanRegion

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    text_content = Content.from_text(
        "See report.",
        annotations=[
            Annotation(
                type="citation",
                title="Report",
                url="https://example.com/report",
                annotated_regions=[
                    TextSpanRegion(type="text_span"),  # type: ignore[typeddict-item]
                    TextSpanRegion(type="text_span", start_index=4, end_index=10),
                ],
            ),
        ],
    )

    result = client._prepare_content_for_openai("assistant", text_content)
    annotations = result["annotations"]
    assert len(annotations) == 1
    assert annotations[0]["start_index"] == 4
    assert annotations[0]["end_index"] == 10


def test_assistant_text_without_annotations_emits_empty_list() -> None:
    """Plain assistant text should still emit `annotations: []` (Azure validation requires the field)."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    result = client._prepare_content_for_openai("assistant", Content.from_text("hello"))

    assert result["type"] == "output_text"
    assert result["text"] == "hello"
    assert result["annotations"] == []


def test_streamed_file_citation_coalesces_onto_surrounding_text() -> None:
    """Streamed citation events emit empty-text Content with annotations; `_finalize_response`
    coalesces consecutive text contents and unions their annotations, so the citation lands on
    the merged assistant text content (not a stray empty-text entry).

    Without this, span indices in the annotation would reference `text == ""` after roundtrip.
    """
    text_event = MagicMock()
    text_event.type = "response.output_text.delta"
    text_event.delta = "Hello world."
    text_event.item_id = "item_1"
    text_event.output_index = 0
    text_event.content_index = 0

    citation_event = MagicMock()
    citation_event.type = "response.output_text.annotation.added"
    citation_event.item_id = text_event.item_id
    citation_event.content_index = text_event.content_index
    citation_event.annotation_index = 0
    citation_event.annotation = {
        "type": "file_citation",
        "file_id": "file-abc",
        "filename": "guidelines.md",
        "index": 5,
    }

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    update1 = client._parse_chunk_from_openai(text_event, chat_options, function_call_ids)
    update2 = client._parse_chunk_from_openai(citation_event, chat_options, function_call_ids)

    response = ChatResponse.from_updates([update1, update2])

    assert len(response.messages) == 1
    contents = response.messages[0].contents
    assert len(contents) == 1
    merged = contents[0]
    assert merged.type == "text"
    assert merged.text == "Hello world."
    assert merged.annotations is not None
    assert len(merged.annotations) == 1
    assert merged.annotations[0]["file_id"] == "file-abc"


def test_streamed_file_citation_roundtrips_as_assistant_history() -> None:
    """End-to-end: file_citation arrives via streaming, then gets forwarded as assistant history.

    Reproduces the user-reported sequential/group-chat workflow bug where one agent's
    `file_search` citations became `input_file` items in the next agent's request and were
    rejected by the Responses API.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    text_event = MagicMock()
    text_event.type = "response.output_text.delta"
    text_event.delta = "According to the docs, the answer is X."
    text_event.item_id = "item_1"
    text_event.output_index = 0
    text_event.content_index = 0

    citation_event = MagicMock()
    citation_event.type = "response.output_text.annotation.added"
    citation_event.annotation_index = 0
    citation_event.annotation = {
        "type": "file_citation",
        "file_id": "file-xyz789",
        "filename": "guidelines.md",
        "index": 12,
    }

    update1 = client._parse_chunk_from_openai(text_event, chat_options, function_call_ids)
    update2 = client._parse_chunk_from_openai(citation_event, chat_options, function_call_ids)

    assistant_history = Message(
        role="assistant",
        contents=[*update1.contents, *update2.contents],
    )
    prepared = client._prepare_message_for_openai(assistant_history)

    assert len(prepared) == 1
    content_items = prepared[0].get("content", [])
    types = [c.get("type") for c in content_items]
    assert "input_file" not in types, f"input_file leaked into assistant history: {types}"
    output_text_items = [c for c in content_items if c.get("type") == "output_text"]
    assert any(
        any(a.get("type") == "file_citation" and a.get("file_id") == "file-xyz789" for a in c.get("annotations", []))
        for c in output_text_items
    ), "file_citation annotation should survive the streaming → history roundtrip"


def test_hosted_file_in_assistant_message_does_not_emit_input_file() -> None:
    """Hosted file citations attached to an assistant message must not roundtrip as `input_file`.

    The Responses API rejects `input_file` items inside an assistant role's content array;
    `input_file` is an input-only content type. This guards the multi-agent / sequential workflow
    case where one agent's `file_search` citations get forwarded as history to the next call.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    assistant_msg = Message(
        role="assistant",
        contents=[
            Content.from_text("According to the docs, the answer is X."),
            Content.from_hosted_file(file_id="file_abc123"),
        ],
    )

    prepared = client._prepare_message_for_openai(assistant_msg)

    assert len(prepared) == 1
    assistant_item = prepared[0]
    assert assistant_item["role"] == "assistant"
    content_types = [c.get("type") for c in assistant_item.get("content", [])]
    assert "input_file" not in content_types, (
        f"`input_file` is not valid inside an assistant message; got {content_types}"
    )
    assert "output_text" in content_types


def test_function_approval_response_with_mcp_tool_call() -> None:
    """Test function approval response content with MCP server tool call content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mcp_call = Content.from_mcp_server_tool_call(
        call_id="mcp_call_999",
        tool_name="sensitive_action",
        server_name="SecureServer",
        arguments={"action": "delete"},
        additional_properties={"server_label": "SecureServer"},
    )

    approval_response = Content.from_function_approval_response(
        approved=False,
        id="approval_mcp_001",
        function_call=mcp_call,
    )

    result = client._prepare_content_for_openai("assistant", approval_response)

    assert result["type"] == "mcp_approval_response"
    assert result["approval_request_id"] == "approval_mcp_001"
    assert result["approve"] is False


def test_response_format_with_conflicting_definitions() -> None:
    """Test that conflicting response_format definitions raise an error."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Mock response_format and text_config that conflict
    response_format = {
        "type": "json_schema",
        "format": {"type": "json_schema", "name": "Test", "schema": {}},
    }
    text_config = {"format": {"type": "json_object"}}

    with pytest.raises(
        ChatClientInvalidRequestException,
        match="Conflicting response_format definitions",
    ):
        client._prepare_response_and_text_format(response_format=response_format, text_config=text_config)


def test_response_format_json_object_type() -> None:
    """Test response_format with json_object type."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"type": "json_object"}

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["type"] == "json_object"


def test_response_format_text_type() -> None:
    """Test response_format with text type."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"type": "text"}

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["type"] == "text"


def test_response_format_with_format_key() -> None:
    """Test response_format that already has a format key."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {
        "format": {
            "type": "json_schema",
            "name": "MySchema",
            "schema": {"type": "object"},
        }
    }

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["type"] == "json_schema"
    assert text_config["format"]["name"] == "MySchema"


def test_response_format_json_schema_no_name_uses_title() -> None:
    """Test json_schema response_format without name uses title from schema."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {
        "type": "json_schema",
        "json_schema": {"schema": {"title": "MyTitle", "type": "object", "properties": {}}},
    }

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["name"] == "MyTitle"


def test_response_format_json_schema_with_strict() -> None:
    """Test json_schema response_format with strict mode."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "StrictSchema",
            "schema": {"type": "object"},
            "strict": True,
        },
    }

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["strict"] is True


def test_response_format_json_schema_with_description() -> None:
    """Test json_schema response_format with description."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "DescribedSchema",
            "schema": {"type": "object"},
            "description": "A test schema",
        },
    }

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["description"] == "A test schema"


def test_response_format_json_schema_missing_schema() -> None:
    """Test json_schema response_format without schema raises error."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"type": "json_schema", "json_schema": {"name": "NoSchema"}}

    with pytest.raises(
        ChatClientInvalidRequestException,
        match="json_schema response_format requires a schema",
    ):
        client._prepare_response_and_text_format(response_format=response_format, text_config=None)


def test_response_format_raw_json_schema_with_properties() -> None:
    """Test raw JSON schema with properties is wrapped in json_schema envelope."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"type": "object", "properties": {"x": {"type": "string"}}, "title": "MyOutput"}

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    fmt = text_config["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["name"] == "MyOutput"
    assert fmt["strict"] is True
    assert fmt["schema"]["additionalProperties"] is False
    assert "title" not in fmt["schema"]


def test_response_format_raw_json_schema_no_title() -> None:
    """Test raw JSON schema without title defaults name to 'response'."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"type": "object", "properties": {"x": {"type": "string"}}}

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["name"] == "response"


def test_response_format_raw_json_schema_preserves_additional_properties() -> None:
    """Test raw JSON schema preserves existing additionalProperties."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"type": "object", "properties": {"x": {"type": "string"}}, "additionalProperties": True}

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["schema"]["additionalProperties"] is True


def test_response_format_raw_json_schema_non_object_type() -> None:
    """Test raw JSON schema with non-object type does not inject additionalProperties."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"type": "array", "items": {"type": "string"}}

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert "additionalProperties" not in text_config["format"]["schema"]


def test_response_format_raw_json_schema_with_anyof() -> None:
    """Test raw JSON schema with anyOf keyword is detected."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"anyOf": [{"type": "string"}, {"type": "number"}]}

    _, text_config = client._prepare_response_and_text_format(response_format=response_format, text_config=None)

    assert text_config is not None
    assert text_config["format"]["type"] == "json_schema"


def test_response_format_unsupported_type() -> None:
    """Test unsupported response_format type raises error."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = {"type": "unsupported_format"}

    with pytest.raises(ChatClientInvalidRequestException, match="Unsupported response_format"):
        client._prepare_response_and_text_format(response_format=response_format, text_config=None)


def test_response_format_invalid_type() -> None:
    """Test invalid response_format type raises error."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    response_format = "invalid"  # Not a Pydantic model or mapping

    with pytest.raises(
        ChatClientInvalidRequestException,
        match="response_format must be a Pydantic model or mapping",
    ):
        client._prepare_response_and_text_format(response_format=response_format, text_config=None)  # type: ignore


def test_parse_response_with_store_false() -> None:
    """Test _get_conversation_id returns None when store is False."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.id = "resp_123"
    mock_response.conversation = MagicMock()
    mock_response.conversation.id = "conv_456"

    conversation_id = client._get_conversation_id(mock_response, store=False)

    assert conversation_id is None


def test_parse_response_uses_response_id_when_no_conversation() -> None:
    """Test _get_conversation_id returns response ID when no conversation exists."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.id = "resp_789"
    mock_response.conversation = None

    conversation_id = client._get_conversation_id(mock_response, store=True)

    assert conversation_id == "resp_789"


def test_streaming_chunk_with_usage_only() -> None:
    """Test streaming chunk that only contains usage info."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.completed"
    mock_event.response = MagicMock()
    mock_event.response.id = "resp_usage"
    mock_event.response.model = "test-model"
    mock_event.response.conversation = None
    mock_event.response.created_at = 1000000000.0
    mock_event.response.usage = MagicMock()
    mock_event.response.usage.input_tokens = 50
    mock_event.response.usage.output_tokens = 25
    mock_event.response.usage.total_tokens = 75
    mock_event.response.usage.input_tokens_details = None
    mock_event.response.usage.output_tokens_details = None

    update = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    # Should have usage content
    assert len(update.contents) == 1
    assert update.contents[0].type == "usage"
    assert update.contents[0].usage_details is not None
    assert update.contents[0].usage_details["total_token_count"] == 75


def test_prepare_tools_for_openai_with_mcp() -> None:
    """Test that MCP tool dict is converted to the correct response tool dict."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Use static method to create MCP tool
    tool = OpenAIChatClient.get_mcp_tool(
        name="My_MCP",
        url="https://mcp.example",
        allowed_tools=["tool_a", "tool_b"],
        headers={"X-Test": "yes"},
        approval_mode={"always_require_approval": ["tool_a", "tool_b"]},
    )

    resp_tools = client._prepare_tools_for_openai([tool])
    assert isinstance(resp_tools, list)
    assert len(resp_tools) == 1
    mcp = resp_tools[0]
    assert isinstance(mcp, dict)
    assert mcp["type"] == "mcp"
    assert mcp["server_label"] == "My_MCP"
    # server_url may be normalized to include a trailing slash by the client
    assert str(mcp["server_url"]).rstrip("/") == "https://mcp.example"
    assert mcp["headers"]["X-Test"] == "yes"
    assert set(mcp["allowed_tools"]) == {"tool_a", "tool_b"}
    # approval mapping created from approval_mode dict
    assert "require_approval" in mcp


def test_get_mcp_tool_merges_both_approval_lists() -> None:
    """Both approval lists must survive: overwriting the first with the second would
    silently auto-approve tools the caller asked to gate."""
    tool_config = OpenAIChatClient.get_mcp_tool(
        name="MCP",
        url="https://mcp.example",
        approval_mode={
            "always_require_approval": ["dangerous_tool"],
            "never_require_approval": ["safe_tool"],
        },
    )
    assert tool_config["require_approval"] == {
        "always": {"tool_names": ["dangerous_tool"]},
        "never": {"tool_names": ["safe_tool"]},
    }


@pytest.mark.parametrize("allowed_tools", [None, [], ["read_only"]], ids=["omitted", "empty", "nonempty"])
async def test_get_mcp_tool_preserves_allowed_tools_in_request(allowed_tools: list[str] | None) -> None:
    tool_config = OpenAIChatClient.get_mcp_tool(
        name="Docs MCP",
        url="https://mcp.example",
        allowed_tools=allowed_tools,
        headers={"Authorization": "Bearer test-token"},
        approval_mode="never_require",
    )
    expected: dict[str, Any] = {
        "type": "mcp",
        "server_label": "Docs_MCP",
        "server_url": "https://mcp.example",
        "headers": {"Authorization": "Bearer test-token"},
        "require_approval": "never",
    }
    if allowed_tools is not None:
        expected["allowed_tools"] = allowed_tools
    assert tool_config == expected

    requests: list[dict[str, Any]] = []

    def handle_request(request: Any) -> Any:
        requests.append(json.loads(request.content))
        return _OPENAI_HTTPX.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 0,
                "model": "test-model",
                "status": "completed",
                "output": [],
            },
        )

    async with AsyncOpenAI(
        api_key="test-key",
        base_url="https://example.test/v1",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handle_request)),
    ) as async_client:
        client = OpenAIChatClient(model="test-model", async_client=async_client)
        await client.get_response([Message(role="user", contents=["Hello"])], options={"tools": [tool_config]})

    assert len(requests) == 1
    assert requests[0]["tools"] == [expected]


def test_prepare_tools_for_openai_single_function_tool() -> None:
    """Test that a single FunctionTool (not wrapped in a list) is handled correctly."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    @tool
    def hello(name: str) -> str:
        """Say hello."""
        return name

    resp_tools = client._prepare_tools_for_openai(hello)
    assert isinstance(resp_tools, list)
    assert len(resp_tools) == 1
    tool_def = resp_tools[0]
    assert tool_def["type"] == "function"
    assert tool_def["name"] == "hello"
    assert tool_def["strict"] is False
    assert "parameters" in tool_def
    params = tool_def["parameters"]
    assert isinstance(params, dict)
    assert params.get("type") == "object"
    assert "properties" in params
    assert "name" in params["properties"]
    assert params["properties"]["name"]["type"] == "string"


def test_prepare_tools_for_openai_single_dict_tool() -> None:
    """Test that a single dict tool (not wrapped in a list) is handled correctly."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    web_tool = OpenAIChatClient.get_web_search_tool(search_context_size="low")
    resp_tools = client._prepare_tools_for_openai(web_tool)
    assert isinstance(resp_tools, list)
    assert len(resp_tools) == 1
    assert "type" in resp_tools[0]
    assert resp_tools[0]["search_context_size"] == "low"


def test_prepare_tools_for_openai_none() -> None:
    """Test that passing None returns an empty list."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    resp_tools = client._prepare_tools_for_openai(None)
    assert isinstance(resp_tools, list)
    assert len(resp_tools) == 0


def test_parse_response_from_openai_with_mcp_approval_request() -> None:
    """Test that a non-streaming mcp_approval_request is parsed into FunctionApprovalRequestContent."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "resp-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000

    mock_item = MagicMock()
    mock_item.type = "mcp_approval_request"
    mock_item.id = "approval-1"
    mock_item.name = "do_sensitive_action"
    mock_item.arguments = {"arg": 1}
    mock_item.server_label = "My_MCP"

    mock_response.output = [mock_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert response.messages[0].contents[0].type == "function_approval_request"
    req = response.messages[0].contents[0]
    assert req.function_call is not None
    assert req.id == "approval-1"
    assert req.function_call.name == "do_sensitive_action"
    assert req.function_call.arguments == {"arg": 1}
    assert req.function_call.additional_properties["server_label"] == "My_MCP"


def test_responses_client_created_at_uses_utc(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that ChatResponse from responses client uses UTC timestamp.

    This is a regression test for the issue where created_at was using local time
    but labeling it as UTC (with 'Z' suffix).
    """
    client = OpenAIChatClient()

    # Use a specific Unix timestamp: 1733011890 = 2024-12-01T00:31:30Z (UTC)
    utc_timestamp = 1733011890

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = utc_timestamp

    mock_message_content = MagicMock()
    mock_message_content.type = "output_text"
    mock_message_content.text = "Test response"
    mock_message_content.annotations = None

    mock_message_item = MagicMock()
    mock_message_item.type = "message"
    mock_message_item.content = [mock_message_content]

    mock_response.output = [mock_message_item]

    with patch.object(client, "_get_metadata_from_response", return_value={}):
        response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    # Verify that created_at is correctly formatted as UTC
    assert response.created_at is not None
    assert response.created_at.endswith("Z"), "Timestamp should end with 'Z' for UTC"

    # Parse the timestamp and verify it matches UTC time
    expected_utc_time = datetime.fromtimestamp(utc_timestamp, tz=timezone.utc)
    expected_formatted = expected_utc_time.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert response.created_at == expected_formatted, (
        f"Expected UTC timestamp {expected_formatted}, got {response.created_at}"
    )


def test_prepare_tools_for_openai_with_raw_image_generation() -> None:
    """Test that raw image_generation tool dict is handled correctly with parameter mapping."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test with raw tool dict using OpenAI parameters directly
    tool = {
        "type": "image_generation",
        "size": "1536x1024",
        "quality": "high",
        "output_format": "webp",
        "output_quality": 75,
    }

    resp_tools = client._prepare_tools_for_openai([tool])
    assert isinstance(resp_tools, list)
    assert len(resp_tools) == 1

    image_tool = resp_tools[0]
    assert isinstance(image_tool, dict)
    assert image_tool["type"] == "image_generation"
    assert image_tool["size"] == "1536x1024"
    assert image_tool["quality"] == "high"
    assert image_tool["output_format"] == "webp"
    assert image_tool["output_quality"] == 75


def test_prepare_tools_for_openai_with_raw_image_generation_openai_responses_params() -> None:
    """Test raw image_generation tool with OpenAI-specific parameters."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test with OpenAI-specific parameters
    tool = {
        "type": "image_generation",
        "size": "1024x1024",
        "model": "gpt-image-1",
        "input_fidelity": "high",
        "moderation": "strict",
        "output_format": "png",
    }

    resp_tools = client._prepare_tools_for_openai([tool])
    assert isinstance(resp_tools, list)
    assert len(resp_tools) == 1

    image_tool = resp_tools[0]
    assert isinstance(image_tool, dict)
    assert image_tool["type"] == "image_generation"

    # Cast to dict for easier access to ImageGeneration-specific fields
    tool_dict = dict(image_tool)
    assert tool_dict["size"] == "1024x1024"
    # Check OpenAI-specific parameters are included
    assert tool_dict["model"] == "gpt-image-1"
    assert tool_dict["input_fidelity"] == "high"
    assert tool_dict["moderation"] == "strict"
    assert tool_dict["output_format"] == "png"


def test_prepare_tools_for_openai_with_raw_image_generation_minimal() -> None:
    """Test raw image_generation tool with minimal configuration."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test with minimal parameters (just type)
    tool = {"type": "image_generation"}

    resp_tools = client._prepare_tools_for_openai([tool])
    assert isinstance(resp_tools, list)
    assert len(resp_tools) == 1

    image_tool = resp_tools[0]
    assert isinstance(image_tool, dict)
    assert image_tool["type"] == "image_generation"
    # Should only have the type parameter when created with minimal config
    assert len(image_tool) == 1


def test_prepare_tools_for_openai_with_image_generation_options() -> None:
    """Test image generation tool conversion with options."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Use static method to create image generation tool
    tool = OpenAIChatClient.get_image_generation_tool(
        output_format="png",
        size="1024x1024",
        quality="high",
    )

    resp_tools = client._prepare_tools_for_openai([tool])
    assert len(resp_tools) == 1
    image_tool = resp_tools[0]
    assert image_tool["type"] == "image_generation"
    assert image_tool["output_format"] == "png"
    assert image_tool["size"] == "1024x1024"
    assert image_tool["quality"] == "high"


def test_prepare_tools_for_openai_with_custom_image_generation_model() -> None:
    """Test image generation tool conversion with a custom model string."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    tool = OpenAIChatClient.get_image_generation_tool(model="custom-image-model")

    resp_tools = client._prepare_tools_for_openai([tool])
    assert len(resp_tools) == 1
    image_tool = resp_tools[0]
    assert image_tool["type"] == "image_generation"
    assert image_tool["model"] == "custom-image-model"


def test_parse_chunk_from_openai_with_mcp_approval_request() -> None:
    """Test that a streaming mcp_approval_request event is parsed into FunctionApprovalRequestContent."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_item = MagicMock()
    mock_item.type = "mcp_approval_request"
    mock_item.id = "approval-stream-1"
    mock_item.name = "do_stream_action"
    mock_item.arguments = {"x": 2}
    mock_item.server_label = "My_MCP"
    mock_event.item = mock_item

    update = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)
    assert any(c.type == "function_approval_request" for c in update.contents)
    fa = next(c for c in update.contents if c.type == "function_approval_request")
    assert fa.function_call is not None
    assert fa.id == "approval-stream-1"
    assert fa.function_call.name == "do_stream_action"


@pytest.mark.parametrize("enable_instrumentation", [False], indirect=True)
@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_end_to_end_mcp_approval_flow(span_exporter) -> None:
    """End-to-end mocked test:
    model issues an mcp_approval_request, user approves, client sends mcp_approval_response.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # First mocked response: model issues an mcp_approval_request
    mock_response1 = MagicMock()
    mock_response1.output_parsed = None
    mock_response1.metadata = {}
    mock_response1.usage = None
    mock_response1.id = "resp-1"
    mock_response1.model = "test-model"
    mock_response1.created_at = 1000000000

    mock_item = MagicMock()
    mock_item.type = "mcp_approval_request"
    mock_item.id = "approval-1"
    mock_item.name = "do_sensitive_action"
    mock_item.arguments = {"arg": "value"}
    mock_item.server_label = "My_MCP"
    mock_response1.output = [mock_item]

    # Second mocked response: simple assistant acknowledgement after approval
    mock_response2 = MagicMock()
    mock_response2.output_parsed = None
    mock_response2.metadata = {}
    mock_response2.usage = None
    mock_response2.id = "resp-2"
    mock_response2.model = "test-model"
    mock_response2.created_at = 1000000001
    mock_text_item = MagicMock()
    mock_text_item.type = "message"
    mock_text_content = MagicMock()
    mock_text_content.type = "output_text"
    mock_text_content.text = "Approved."
    mock_text_item.content = [mock_text_content]
    mock_response2.output = [mock_text_item]

    # Patch the create call to return the two mocked responses in sequence
    with patch.object(
        client.client.responses, "create", side_effect=[_as_raw(mock_response1), _as_raw(mock_response2)]
    ) as mock_create:
        # First call: get the approval request
        response = await client.get_response(messages=[Message(role="user", contents=["Trigger approval"])])
        assert response.messages[0].contents[0].type == "function_approval_request"
        req = response.messages[0].contents[0]
        assert req.function_call is not None
        assert req.id == "approval-1"

        # Build a user approval and send it (include required function_call)
        approval = Content.from_function_approval_response(approved=True, id=req.id, function_call=req.function_call)
        approval_message = Message(role="user", contents=[approval])
        _ = await client.get_response(messages=[approval_message])

        # After approval is processed, the model is called again to get the final response
        assert mock_create.call_count == 2


def test_usage_details_basic() -> None:
    """Test _parse_usage_from_openai without cached or reasoning tokens."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.input_tokens = 100
    mock_usage.output_tokens = 50
    mock_usage.total_tokens = 150
    mock_usage.input_tokens_details = None
    mock_usage.output_tokens_details = None

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore
    assert details is not None
    assert details["input_token_count"] == 100
    assert details["output_token_count"] == 50
    assert details["total_token_count"] == 150


def test_usage_details_with_cached_tokens() -> None:
    """Test _parse_usage_from_openai with cached input tokens."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.input_tokens = 200
    mock_usage.output_tokens = 75
    mock_usage.total_tokens = 275
    mock_usage.input_tokens_details = MagicMock()
    mock_usage.input_tokens_details.cached_tokens = 25
    mock_usage.input_tokens_details.cache_write_tokens = None
    mock_usage.output_tokens_details = None

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore
    assert details is not None
    details_dict = cast("dict[str, Any]", details)
    assert details["input_token_count"] == 200
    assert details_dict["openai.cached_input_tokens"] == 25
    assert details["cache_read_input_token_count"] == 25


def test_usage_details_with_cache_write_tokens() -> None:
    """Test _parse_usage_from_openai with cache write tokens."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.input_tokens = 2000
    mock_usage.output_tokens = 60
    mock_usage.total_tokens = 2060
    mock_usage.input_tokens_details = MagicMock()
    mock_usage.input_tokens_details.cached_tokens = 0
    mock_usage.input_tokens_details.cache_write_tokens = 1024
    mock_usage.output_tokens_details = None

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore
    assert details is not None
    details_dict = cast("dict[str, Any]", details)
    assert details_dict["openai.cache_write_tokens"] == 1024
    assert details["cache_creation_input_token_count"] == 1024
    assert details["cache_read_input_token_count"] == 0


def test_usage_details_omits_missing_cache_write_tokens() -> None:
    """Test _parse_usage_from_openai omits cache write tokens when the provider does not report them."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.input_tokens = 100
    mock_usage.output_tokens = 20
    mock_usage.total_tokens = 120
    mock_usage.input_tokens_details = MagicMock(spec=["cached_tokens"])
    mock_usage.input_tokens_details.cached_tokens = 10
    mock_usage.output_tokens_details = None

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore
    assert details is not None
    assert "openai.cache_write_tokens" not in details
    assert "cache_creation_input_token_count" not in details
    assert details["cache_read_input_token_count"] == 10


def test_usage_details_with_reasoning_tokens() -> None:
    """Test _parse_usage_from_openai with reasoning tokens."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.input_tokens = 150
    mock_usage.output_tokens = 80
    mock_usage.total_tokens = 230
    mock_usage.input_tokens_details = None
    mock_usage.output_tokens_details = MagicMock()
    mock_usage.output_tokens_details.reasoning_tokens = 30

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore
    assert details is not None
    details_dict = cast("dict[str, Any]", details)
    assert details["output_token_count"] == 80
    assert details_dict["openai.reasoning_tokens"] == 30
    assert details["reasoning_output_token_count"] == 30


def test_usage_details_with_zero_cached_and_reasoning_tokens() -> None:
    """Test _parse_usage_from_openai preserves zero-valued mapped usage details."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.input_tokens = 150
    mock_usage.output_tokens = 80
    mock_usage.total_tokens = 230
    mock_usage.input_tokens_details = MagicMock()
    mock_usage.input_tokens_details.cached_tokens = 0
    mock_usage.input_tokens_details.cache_write_tokens = 0
    mock_usage.output_tokens_details = MagicMock()
    mock_usage.output_tokens_details.reasoning_tokens = 0

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore
    assert details is not None
    details_dict = cast("dict[str, Any]", details)
    assert details_dict["openai.cache_write_tokens"] == 0
    assert details["cache_creation_input_token_count"] == 0
    assert details_dict["openai.cached_input_tokens"] == 0
    assert details["cache_read_input_token_count"] == 0
    assert details_dict["openai.reasoning_tokens"] == 0
    assert details["reasoning_output_token_count"] == 0


def test_usage_details_omits_missing_cached_and_reasoning_tokens() -> None:
    """Test _parse_usage_from_openai omits missing mapped usage details."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.input_tokens = 150
    mock_usage.output_tokens = 80
    mock_usage.total_tokens = 230
    mock_usage.input_tokens_details = MagicMock()
    mock_usage.input_tokens_details.cached_tokens = None
    mock_usage.input_tokens_details.cache_write_tokens = None
    mock_usage.output_tokens_details = MagicMock()
    mock_usage.output_tokens_details.reasoning_tokens = None

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore
    assert details is not None
    assert "openai.cache_write_tokens" not in details
    assert "cache_creation_input_token_count" not in details
    assert "openai.cached_input_tokens" not in details
    assert "cache_read_input_token_count" not in details
    assert "openai.reasoning_tokens" not in details
    assert "reasoning_output_token_count" not in details


def test_get_metadata_from_response() -> None:
    """Test the _get_metadata_from_response method."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test with logprobs
    mock_output_with_logprobs = MagicMock()
    mock_output_with_logprobs.logprobs = {"token": "test", "probability": 0.9}

    metadata = client._get_metadata_from_response(mock_output_with_logprobs)  # type: ignore
    assert "logprobs" in metadata
    assert metadata["logprobs"]["token"] == "test"

    # Test without logprobs
    mock_output_no_logprobs = MagicMock()
    mock_output_no_logprobs.logprobs = None

    metadata_empty = client._get_metadata_from_response(mock_output_no_logprobs)  # type: ignore
    assert metadata_empty == {}


def test_streaming_response_basic_structure() -> None:
    """Test that _parse_chunk_from_openai returns proper structure."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {"store": True}
    function_call_ids: dict[int, tuple[str, str]] = {}

    # Test with a basic mock event to ensure the method returns proper structure
    mock_event = MagicMock()

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)  # type: ignore

    # Should get a valid ChatResponseUpdate structure
    assert isinstance(response, ChatResponseUpdate)
    assert response.role == "assistant"
    assert response.model == "test-model"
    assert isinstance(response.contents, list)
    assert response.raw_representation is mock_event


def test_streaming_response_created_type() -> None:
    """Test streaming response with created type"""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.created"
    mock_event.response = MagicMock()
    mock_event.response.id = "resp_1234"
    mock_event.response.conversation = MagicMock()
    mock_event.response.conversation.id = "conv_5678"

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert response.response_id == "resp_1234"
    assert response.conversation_id == "conv_5678"


def test_streaming_response_in_progress_type() -> None:
    """Test streaming response with in_progress type"""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.in_progress"
    mock_event.response = MagicMock()
    mock_event.response.id = "resp_1234"
    mock_event.response.conversation = MagicMock()
    mock_event.response.conversation.id = "conv_5678"

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert response.response_id == "resp_1234"
    assert response.conversation_id == "conv_5678"


def _make_completed_text_event(
    annotations: Sequence[dict[str, Any]],
    *,
    event_type: Literal["response.content_part.done", "response.output_item.done"] = "response.content_part.done",
    item_id: str = "msg_citations",
    content_index: int = 0,
    text: str = "The answer is in the document.",
) -> ResponseContentPartDoneEvent | ResponseOutputItemDoneEvent:
    part = {"type": "output_text", "text": text, "annotations": list(annotations)}
    if event_type == "response.content_part.done":
        return ResponseContentPartDoneEvent.model_validate({
            "type": event_type,
            "item_id": item_id,
            "output_index": 0,
            "content_index": content_index,
            "sequence_number": 2,
            "part": part,
        })
    return ResponseOutputItemDoneEvent.model_validate({
        "type": event_type,
        "output_index": 0,
        "sequence_number": 3,
        "item": {
            "type": "message",
            "id": item_id,
            "role": "assistant",
            "status": "completed",
            "content": [
                *({"type": "output_text", "text": "", "annotations": []} for _ in range(content_index)),
                part,
            ],
        },
    })


@pytest.mark.parametrize("event_type", ["response.content_part.done", "response.output_item.done"])
@pytest.mark.parametrize(
    ("provider_annotation", "expected"),
    [
        param(
            {
                "type": "url_citation",
                "url": "https://example.sharepoint.com/sites/docs/document.pdf",
                "title": "Document",
                "start_index": 21,
                "end_index": 29,
            },
            {
                "url": "https://example.sharepoint.com/sites/docs/document.pdf",
                "title": "Document",
                "annotated_regions": [{"type": "text_span", "start_index": 21, "end_index": 29}],
            },
            id="sharepoint-url",
        ),
        param(
            {"type": "file_citation", "file_id": "file-123", "filename": "document.pdf", "index": 21},
            {"file_id": "file-123", "url": "document.pdf"},
            id="file-citation",
        ),
        param(
            {"type": "file_path", "file_id": "file-123", "index": 21},
            {"file_id": "file-123"},
            id="file-path",
        ),
        param(
            {
                "type": "container_file_citation",
                "file_id": "file-123",
                "container_id": "container-123",
                "filename": "document.pdf",
                "start_index": 21,
                "end_index": 29,
            },
            {
                "file_id": "file-123",
                "url": "document.pdf",
                "annotated_regions": [{"type": "text_span", "start_index": 21, "end_index": 29}],
            },
            id="container-file",
        ),
    ],
)
def test_streaming_completed_text_preserves_annotations_without_replaying_text(
    event_type: Literal["response.content_part.done", "response.output_item.done"],
    provider_annotation: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    """Completed text carries citations even when annotation-added events are absent."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    event = _make_completed_text_event([provider_annotation], event_type=event_type)

    update = client._parse_chunk_from_openai(event, {}, {})

    assert len(update.contents) == 1
    content = update.contents[0]
    assert content.type == "text"
    assert content.text == ""
    assert content.annotations is not None
    assert len(content.annotations) == 1
    annotation = content.annotations[0]
    assert annotation["type"] == "citation"
    assert annotation["additional_properties"]["annotation_index"] == 0
    assert all(annotation.get(key) == value for key, value in expected.items())
    assert annotation["raw_representation"].type == provider_annotation["type"]
    assert content.raw_representation is event


@pytest.mark.parametrize("mode", ["create", "retrieve", "structured"])
async def test_streaming_completed_annotations_are_deduplicated_per_occurrence(mode: str) -> None:
    """Added, completed-part, and completed-item events emit each citation once."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    first = {
        "type": "url_citation",
        "url": "https://example.sharepoint.com/document.pdf",
        "title": "Document",
        "start_index": 0,
        "end_index": 3,
    }
    second = {**first, "start_index": 21, "end_index": 29}
    text = '{"location": "Seattle", "weather": "Clear"}' if mode == "structured" else "The answer is in the document."
    text_event = ResponseTextDeltaEvent.model_validate({
        "type": "response.output_text.delta",
        "item_id": "msg_citations",
        "output_index": 0,
        "content_index": 0,
        "sequence_number": 0,
        "delta": text,
        "logprobs": [],
    })
    added_event = ResponseOutputTextAnnotationAddedEvent.model_validate({
        "type": "response.output_text.annotation.added",
        "item_id": "msg_citations",
        "output_index": 0,
        "content_index": 0,
        "sequence_number": 1,
        "annotation_index": 0,
        "annotation": first,
    })
    done_event = _make_completed_text_event([first, second], text=text)
    item_done_event = _make_completed_text_event([first, second], event_type="response.output_item.done", text=text)
    options: OpenAIChatOptions[OutputStruct] = {}
    if mode == "retrieve":
        options["continuation_token"] = {"response_id": "resp_citations"}
    elif mode == "structured":
        options["response_format"] = OutputStruct
    original_options = dict(options)
    events = [text_event, added_event, done_event, item_done_event, done_event]
    response_methods = client.client.responses.with_raw_response if mode == "structured" else client.client.responses
    method = "create" if mode == "structured" else mode

    with patch.object(
        response_methods,
        method,
        new_callable=AsyncMock,
        return_value=_FakeAsyncEventStream(events),
    ) as create:
        stream = client.get_response(
            [Message(role="user", contents=["Find the document."])], stream=True, options=options
        )
        updates = [update async for update in stream]
        response = await stream.get_final_response()

    assert response.text == text_event.delta
    assert len(response.messages) == 1
    assert len(response.messages[0].contents) == 1
    annotations = response.messages[0].contents[0].annotations
    assert annotations is not None
    assert len(annotations) == 2
    assert [annotation["annotated_regions"][0]["start_index"] for annotation in annotations] == [0, 21]
    assert sum(len(content.annotations or []) for update in updates for content in update.contents) == 2
    assert options == original_options
    assert not any(key.startswith("__agent_framework") for key in create.call_args.kwargs)
    if mode == "structured":
        assert isinstance(response.value, OutputStruct)
        assert response.value.location == "Seattle"


@pytest.mark.parametrize("with_added_event", [False, True])
async def test_completed_sharepoint_citations_reach_agui_stream(with_added_event: bool) -> None:
    """Responses completion citations survive the client, Agent, and AG-UI transport."""
    pytest.importorskip("agent_framework_ag_ui")
    from ag_ui.core import CustomEvent, TextMessageContentEvent
    from agent_framework_ag_ui import AgentFrameworkAgent

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    annotation = {
        "type": "url_citation",
        "title": "Document",
        "url": "https://example.sharepoint.com/document.pdf",
        "start_index": 21,
        "end_index": 29,
    }
    text_event = ResponseTextDeltaEvent.model_validate({
        "type": "response.output_text.delta",
        "item_id": "msg_citations",
        "output_index": 0,
        "content_index": 0,
        "sequence_number": 0,
        "delta": "The answer is in the document.",
        "logprobs": [],
    })
    sdk_events: list[object] = [text_event]
    if with_added_event:
        sdk_events.append(
            ResponseOutputTextAnnotationAddedEvent.model_validate({
                "type": "response.output_text.annotation.added",
                "item_id": "msg_citations",
                "output_index": 0,
                "content_index": 0,
                "sequence_number": 1,
                "annotation_index": 0,
                "annotation": annotation,
            })
        )
    sdk_events.extend([
        _make_completed_text_event([annotation]),
        _make_completed_text_event([annotation], event_type="response.output_item.done"),
    ])
    agent = AgentFrameworkAgent(agent=client.as_agent(name="grounded-assistant"))

    with patch.object(
        client.client.responses, "create", new_callable=AsyncMock, return_value=_FakeAsyncEventStream(sdk_events)
    ):
        events = [
            event
            async for event in agent.run({
                "thread_id": "thread-citations",
                "run_id": "run-citations",
                "messages": [{"role": "user", "content": "Find the document."}],
            })
        ]

    citation_events = [event for event in events if isinstance(event, CustomEvent) and event.name == "annotations"]
    assert len(citation_events) == 1
    text_events = [event for event in events if isinstance(event, TextMessageContentEvent)]
    assert "".join(event.delta for event in text_events) == text_event.delta
    payload = json.loads(citation_events[0].model_dump_json(by_alias=True))
    assert payload["value"]["messageId"] == text_events[0].message_id
    assert payload["value"]["annotations"] == [
        {
            "type": "citation",
            "title": annotation["title"],
            "url": annotation["url"],
            "annotated_regions": [{"type": "text_span", "start_index": 21, "end_index": 29}],
            "additional_properties": {"annotation_index": 0},
        }
    ]
    assert events.index(citation_events[0]) < next(
        index for index, event in enumerate(events) if event.type == "RUN_FINISHED"
    )


async def test_streaming_completed_annotations_do_not_share_state_between_requests() -> None:
    """A shared client preserves identical citations in concurrent independent runs."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    annotation = {"type": "file_citation", "file_id": "file-123", "filename": "document.pdf", "index": 0}
    events = [
        _make_completed_text_event([annotation, annotation]),
        _make_completed_text_event([annotation], content_index=1),
        _make_completed_text_event([annotation], item_id="msg_other"),
    ]

    class InterleavedEventStream(_FakeAsyncEventStream):
        async def __anext__(self) -> object:
            await asyncio.sleep(0)
            return await super().__anext__()

    async def get_response() -> ChatResponse:
        return await client.get_response(
            [Message(role="user", contents=["Find the document."])], stream=True
        ).get_final_response()

    with patch.object(
        client.client.responses,
        "create",
        new_callable=AsyncMock,
        side_effect=[InterleavedEventStream(events), InterleavedEventStream(events)],
    ):
        responses = await asyncio.gather(get_response(), get_response())

    for response in responses:
        assert len(response.messages) == 2
        assert [[len(content.annotations or []) for content in message.contents] for message in response.messages] == [
            [2, 1],
            [1],
        ]


def test_streaming_completed_text_without_annotations_emits_no_content() -> None:
    """Completed text must not duplicate text that was already streamed."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    update = client._parse_chunk_from_openai(_make_completed_text_event([]), {}, {})

    assert update.contents == []


def test_streaming_annotation_added_with_file_path() -> None:
    """Streaming `file_path` should attach as a text annotation, matching non-streaming."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_text.annotation.added"
    mock_event.annotation_index = 0
    mock_event.annotation = {
        "type": "file_path",
        "file_id": "file-abc123",
        "index": 42,
    }

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert len(response.contents) == 1
    content = response.contents[0]
    assert content.type == "text"
    assert content.annotations is not None
    assert len(content.annotations) == 1
    annotation = content.annotations[0]
    assert annotation["type"] == "citation"
    assert annotation["file_id"] == "file-abc123"
    assert annotation["additional_properties"]["annotation_index"] == 0
    assert annotation["additional_properties"]["index"] == 42


def test_streaming_annotation_added_with_file_citation() -> None:
    """Streaming `file_citation` should attach as a text annotation, matching non-streaming.

    Previously the streaming path produced a standalone `HostedFileContent`, which then
    serialized as `input_file` in assistant history and was rejected by the Responses API.
    Annotations on text content roundtrip cleanly.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_text.annotation.added"
    mock_event.annotation_index = 1
    mock_event.annotation = {
        "type": "file_citation",
        "file_id": "file-xyz789",
        "filename": "sample.txt",
        "index": 15,
    }

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert len(response.contents) == 1
    content = response.contents[0]
    assert content.type == "text"
    assert content.annotations is not None
    assert len(content.annotations) == 1
    annotation = content.annotations[0]
    assert annotation["type"] == "citation"
    assert annotation["file_id"] == "file-xyz789"
    assert annotation["url"] == "sample.txt"
    assert annotation["additional_properties"]["annotation_index"] == 1
    assert annotation["additional_properties"]["index"] == 15


def test_streaming_annotation_added_with_container_file_citation() -> None:
    """Streaming `container_file_citation` should attach as a text annotation."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_text.annotation.added"
    mock_event.annotation_index = 2
    mock_event.annotation = {
        "type": "container_file_citation",
        "file_id": "file-container123",
        "container_id": "container-456",
        "filename": "data.csv",
        "start_index": 10,
        "end_index": 50,
    }

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert len(response.contents) == 1
    content = response.contents[0]
    assert content.type == "text"
    assert content.annotations is not None
    assert len(content.annotations) == 1
    annotation = content.annotations[0]
    assert annotation["type"] == "citation"
    assert annotation["file_id"] == "file-container123"
    assert annotation["url"] == "data.csv"
    assert annotation["additional_properties"]["container_id"] == "container-456"
    assert annotation["annotated_regions"] is not None
    assert len(annotation["annotated_regions"]) == 1
    region = annotation["annotated_regions"][0]
    assert region["start_index"] == 10
    assert region["end_index"] == 50


def test_streaming_annotation_added_with_url_citation() -> None:
    """Test streaming annotation added event with url_citation type produces citation annotation."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_text.annotation.added"
    mock_event.annotation_index = 0
    get_url = "https://example.search.windows.net/indexes/docs/documents/doc-123?api-version=2024-07-01"
    mock_event.annotation = {
        "type": "url_citation",
        "url": "https://example.sharepoint.com/sites/my-site/doc.pdf",
        "get_url": get_url,
        "title": "doc.pdf",
        "start_index": 100,
        "end_index": 112,
    }

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert len(response.contents) == 1
    content = response.contents[0]
    assert content.type == "text"
    assert content.annotations is not None
    assert len(content.annotations) == 1
    annotation = content.annotations[0]
    assert annotation["type"] == "citation"
    assert annotation["title"] == "doc.pdf"
    assert annotation["url"] == "https://example.sharepoint.com/sites/my-site/doc.pdf"
    assert annotation["additional_properties"]["annotation_index"] == 0
    assert annotation["additional_properties"]["get_url"] == get_url
    assert annotation["raw_representation"] == mock_event.annotation
    assert annotation["annotated_regions"] is not None
    assert len(annotation["annotated_regions"]) == 1
    region = annotation["annotated_regions"][0]
    assert region["type"] == "text_span"
    assert region["start_index"] == 100
    assert region["end_index"] == 112


def _first_annotation(content: Any) -> Any:
    assert content.annotations is not None
    return content.annotations[0]


def _make_url_citation_event(
    *,
    title: str,
    get_url: str | None = None,
    url: str = "https://example.search.windows.net/",
) -> MagicMock:
    event = MagicMock()
    event.type = "response.output_text.annotation.added"
    event.annotation_index = 0
    event.annotation = {
        "type": "url_citation",
        "url": url,
        "title": title,
        "start_index": 100,
        "end_index": 112,
    }
    if get_url is not None:
        event.annotation["get_url"] = get_url
    return event


def _make_mcp_call_done_event(output: str) -> MagicMock:
    event = MagicMock()
    event.type = "response.output_item.done"
    event.item = MagicMock()
    event.item.type = "mcp_call"
    event.item.id = "mcp_test"
    event.item.call_id = None
    event.item.output = output
    return event


def _make_azure_ai_search_output_event(
    output: Any,
    *,
    event_type: str = "response.output_item.done",
    top_level_output: bool = False,
) -> MagicMock:
    event = MagicMock()
    event.type = event_type
    if top_level_output:
        event.output = output
        return event
    event.item = MagicMock()
    event.item.type = "azure_ai_search_call_output"
    event.item.output = output
    return event


def test_streaming_azure_ai_search_output_enriches_final_url_citation_get_url() -> None:
    """Azure AI Search get_urls are resolved onto doc_N citation annotations after streaming completes."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    get_url = "https://example.search.windows.net/indexes/my-index/docs/doc-123?api-version=2024-07-01"

    citation_update = client._parse_chunk_from_openai(
        _make_url_citation_event(title="doc_0"),
        chat_options,
        function_call_ids,
    )
    search_update = client._parse_chunk_from_openai(
        _make_azure_ai_search_output_event(json.dumps({"documents": [{"id": "doc-123"}], "get_urls": [get_url]})),
        chat_options,
        function_call_ids,
    )

    assert search_update.contents == []

    response = client._finalize_response_updates([citation_update, search_update])

    annotation = _first_annotation(response.messages[0].contents[0])
    assert annotation["additional_properties"]["get_url"] == get_url


async def test_streaming_azure_ai_search_output_enriches_mapped_agent_response() -> None:
    """Finalization mutates collected chat updates so mapped agent streams receive the enriched citation too."""
    from agent_framework import AgentResponse, AgentResponseUpdate
    from agent_framework._types import ResponseStream, map_chat_to_agent_update

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    get_url = "https://example.search.windows.net/indexes/my-index/docs/doc-123?api-version=2024-07-01"
    updates = [
        client._parse_chunk_from_openai(
            _make_url_citation_event(title="doc_0"),
            chat_options,
            function_call_ids,
        ),
        client._parse_chunk_from_openai(
            _make_azure_ai_search_output_event(json.dumps({"get_urls": [get_url]})),
            chat_options,
            function_call_ids,
        ),
    ]

    async def _stream() -> AsyncGenerator[ChatResponseUpdate]:
        for update in updates:
            yield update

    chat_stream = ResponseStream(_stream(), finalizer=client._finalize_response_updates)
    agent_stream: ResponseStream[AgentResponseUpdate, AgentResponse] = chat_stream.map(
        transform=lambda update: map_chat_to_agent_update(update, agent_name="test-agent"),
        finalizer=AgentResponse.from_updates,
    )

    async for _ in agent_stream:
        pass
    response = await agent_stream.get_final_response()

    annotation = _first_annotation(response.messages[0].contents[0])
    assert annotation["additional_properties"]["get_url"] == get_url


def test_streaming_azure_ai_search_output_does_not_overwrite_existing_get_url() -> None:
    """If the annotation already contains get_url, the later Search output does not replace it."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    existing_get_url = "https://example.search.windows.net/indexes/my-index/docs/existing?api-version=2024-07-01"

    citation_update = client._parse_chunk_from_openai(
        _make_url_citation_event(title="doc_0", get_url=existing_get_url),
        chat_options,
        function_call_ids,
    )
    search_update = client._parse_chunk_from_openai(
        _make_azure_ai_search_output_event(
            json.dumps({"get_urls": ["https://example.search.windows.net/indexes/my-index/docs/replacement"]})
        ),
        chat_options,
        function_call_ids,
    )

    response = client._finalize_response_updates([citation_update, search_update])

    annotation = _first_annotation(response.messages[0].contents[0])
    assert annotation["additional_properties"]["get_url"] == existing_get_url


def test_streaming_azure_ai_search_output_uses_global_doc_index_across_search_events() -> None:
    """Azure AI Search `doc_N` URLs are resolved against the concatenated stream order of all search events."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    citation_update = client._parse_chunk_from_openai(
        _make_url_citation_event(title="doc_2"),
        chat_options,
        function_call_ids,
    )
    search_update_one = client._parse_chunk_from_openai(
        _make_azure_ai_search_output_event(json.dumps({"get_urls": ["https://example.search.windows.net/docs/one"]})),
        chat_options,
        function_call_ids,
    )
    search_update_two = client._parse_chunk_from_openai(
        _make_azure_ai_search_output_event(
            json.dumps({
                "get_urls": [
                    "https://example.search.windows.net/docs/two",
                    "https://example.search.windows.net/docs/three",
                ]
            })
        ),
        chat_options,
        function_call_ids,
    )

    response = client._finalize_response_updates([citation_update, search_update_one, search_update_two])

    annotation = _first_annotation(response.messages[0].contents[0])
    assert annotation["additional_properties"]["get_url"] == "https://example.search.windows.net/docs/three"


def test_streaming_azure_ai_search_output_normalizes_non_dict_additional_properties() -> None:
    """Existing non-dict additional_properties should be normalized before enriching get_url."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    get_url = "https://example.search.windows.net/indexes/my-index/docs/doc-123?api-version=2024-07-01"

    citation_update = client._parse_chunk_from_openai(
        _make_url_citation_event(title="doc_0"),
        chat_options,
        function_call_ids,
    )
    _first_annotation(citation_update.contents[0])["additional_properties"] = None
    search_update = client._parse_chunk_from_openai(
        _make_azure_ai_search_output_event(json.dumps({"get_urls": [get_url]})),
        chat_options,
        function_call_ids,
    )

    response = client._finalize_response_updates([citation_update, search_update])

    annotation = _first_annotation(response.messages[0].contents[0])
    assert annotation["additional_properties"] == {"get_url": get_url}


def test_streaming_azure_ai_search_output_does_not_create_additional_properties_for_unusable_citation() -> None:
    """Unenrichable Azure AI Search citations should keep their original annotation shape."""
    update = ChatResponseUpdate(
        contents=[
            Content.from_text(
                text="hello",
                annotations=[Annotation(type="citation", title="source_0", url="https://example.invalid")],
            )
        ],
        raw_representation=_make_azure_ai_search_output_event(
            json.dumps({"get_urls": ["https://example.search.windows.net/indexes/my-index/docs/doc-0"]})
        ),
    )

    RawOpenAIChatClient._enrich_streamed_azure_ai_search_citations([update])

    annotation = _first_annotation(update.contents[0])
    assert annotation.get("additional_properties") is None


def test_extract_azure_ai_search_get_urls_accepts_dedicated_output_event() -> None:
    """Dedicated response.azure_ai_search_call_output.* events should yield get_urls too."""
    get_url = "https://example.search.windows.net/indexes/my-index/docs/doc-123?api-version=2024-07-01"
    event = _make_azure_ai_search_output_event(
        json.dumps({"get_urls": [get_url]}),
        event_type="response.azure_ai_search_call_output.done",
        top_level_output=True,
    )

    assert RawOpenAIChatClient._extract_azure_ai_search_get_urls(event) == [get_url]


def test_parse_chunk_from_openai_ignores_dedicated_azure_ai_search_events() -> None:
    """Dedicated Azure AI Search events should be treated as intentional no-op updates."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    event = _make_azure_ai_search_output_event(
        json.dumps({"get_urls": ["https://example.search.windows.net/indexes/my-index/docs/doc-0"]}),
        event_type="response.azure_ai_search_call_output.done",
        top_level_output=True,
    )

    with patch("agent_framework_openai._chat_client.logger.debug") as mock_debug:
        update = client._parse_chunk_from_openai(event, chat_options, function_call_ids)

    assert update.contents == []
    mock_debug.assert_not_called()


@pytest.mark.parametrize(
    ("title", "output"),
    [
        ("doc_2", json.dumps({"get_urls": ["https://example.search.windows.net/indexes/my-index/docs/doc-0"]})),
        ("source_0", json.dumps({"get_urls": ["https://example.search.windows.net/indexes/my-index/docs/doc-0"]})),
        ("doc_0", json.dumps({"documents": [{"id": "doc-0"}]})),
        ("doc_0", "{not-json"),
    ],
)
def test_streaming_azure_ai_search_output_ignores_unusable_get_url_data(title: str, output: str) -> None:
    """Malformed or non-matching Azure AI Search output leaves citations unchanged."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    citation_update = client._parse_chunk_from_openai(
        _make_url_citation_event(title=title),
        chat_options,
        function_call_ids,
    )
    search_update = client._parse_chunk_from_openai(
        _make_azure_ai_search_output_event(output),
        chat_options,
        function_call_ids,
    )

    response = client._finalize_response_updates([citation_update, search_update])

    annotation = _first_annotation(response.messages[0].contents[0])
    assert "get_url" not in annotation["additional_properties"]


def test_streaming_mcp_searchindex_citation_enriched_from_mcp_output() -> None:
    """MCP search-index citations are enriched from retrieved document metadata in MCP output."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    document_id = "inspection_procedures_p1_c0"
    mcp_output = f"""
Retrieved 1 document.

【4:1†source】
{{
  "id": "{document_id}",
  "content": "Inspection Procedures content",
  "title": "Inspection Procedures",
  "source": "inspection_procedures.pdf"
}}
"""

    mcp_update = client._parse_chunk_from_openai(
        _make_mcp_call_done_event(mcp_output),
        chat_options,
        function_call_ids,
    )
    citation_update = client._parse_chunk_from_openai(
        _make_url_citation_event(
            title=f"mcp://searchindex/{document_id}",
            url=f"mcp://searchindex/{document_id}",
        ),
        chat_options,
        function_call_ids,
    )

    response = client._finalize_response_updates([mcp_update, citation_update])

    annotation = next(
        annotation
        for message in response.messages
        for content in message.contents
        for annotation in (content.annotations or [])
    )
    assert annotation["additional_properties"]["mcp_document_id"] == document_id
    assert annotation["additional_properties"]["document_title"] == "Inspection Procedures"
    assert annotation["additional_properties"]["source"] == "inspection_procedures.pdf"


def test_parse_response_enriches_mcp_searchindex_citation_from_mcp_output() -> None:
    """Non-streaming Responses output also gets MCP search-index document metadata."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    document_id = "ticket_management_policy_p1_c0"

    mock_mcp_item = MagicMock()
    mock_mcp_item.type = "mcp_call"
    mock_mcp_item.id = "mcp_123"
    mock_mcp_item.call_id = None
    mock_mcp_item.name = "knowledge_base_retrieve"
    mock_mcp_item.server_label = "knowledge-base"
    mock_mcp_item.arguments = '{"queries":["ticket policy"]}'
    mock_mcp_item.output = f"""
Retrieved 1 document.

【14:1†source】
{{
  "id": "{document_id}",
  "content": "Ticket Management Policy content",
  "title": "Ticket Management Policy",
  "source": "ticket_management_policy.pdf"
}}
"""

    mock_annotation = MagicMock()
    mock_annotation.type = "url_citation"
    mock_annotation.title = f"mcp://searchindex/{document_id}"
    mock_annotation.url = f"mcp://searchindex/{document_id}"
    mock_annotation.start_index = 221
    mock_annotation.end_index = 233

    mock_message_content = MagicMock()
    mock_message_content.type = "output_text"
    mock_message_content.text = "All tickets must be acknowledged within 1 hour.【14:1†source】"
    mock_message_content.annotations = [mock_annotation]
    mock_message_content.logprobs = None

    mock_message_item = MagicMock()
    mock_message_item.type = "message"
    mock_message_item.content = [mock_message_content]

    mock_response = MagicMock()
    mock_response.id = "response_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.metadata = {}
    mock_response.output = [mock_mcp_item, mock_message_item]
    mock_response.usage = None
    mock_response.status = "completed"
    mock_response.conversation = None

    response = client._parse_response_from_openai(mock_response, options={})

    annotation = _first_annotation(response.messages[0].contents[-1])
    assert annotation["additional_properties"]["mcp_document_id"] == document_id
    assert annotation["additional_properties"]["document_title"] == "Ticket Management Policy"
    assert annotation["additional_properties"]["source"] == "ticket_management_policy.pdf"


def test_streaming_annotation_added_with_url_citation_no_url() -> None:
    """Test streaming annotation added event with url_citation but missing url is ignored."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_text.annotation.added"
    mock_event.annotation_index = 0
    mock_event.annotation = {
        "type": "url_citation",
        "title": "doc.pdf",
    }

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert len(response.contents) == 0


def test_streaming_annotation_added_with_url_citation_no_indices() -> None:
    """Test streaming annotation with url_citation that has url but no start_index/end_index."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_text.annotation.added"
    mock_event.annotation_index = 0
    mock_event.annotation = {
        "type": "url_citation",
        "url": "https://example.com",
        "title": "Example",
    }

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert len(response.contents) == 1
    assert response.contents[0].annotations is not None
    annotation = response.contents[0].annotations[0]
    assert annotation["type"] == "citation"
    assert annotation["title"] == "Example"
    assert annotation["url"] == "https://example.com"
    assert annotation["additional_properties"]["annotation_index"] == 0
    assert "annotated_regions" not in annotation


def test_streaming_annotation_added_with_unknown_type() -> None:
    """Test streaming annotation added event with unknown type is ignored."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.output_text.annotation.added"
    mock_event.annotation_index = 0
    mock_event.annotation = {
        "type": "some_future_annotation_type",
        "data": "test",
    }

    response = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert len(response.contents) == 0


async def test_service_response_exception_includes_original_error_details() -> None:
    """Test that ChatClientException messages include original error details in the new format."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [Message(role="user", contents=["test message"])]

    mock_response = MagicMock()
    original_error_message = "Request rate limit exceeded"
    mock_error = BadRequestError(
        message=original_error_message,
        response=mock_response,
        body={"error": {"code": "rate_limit", "message": original_error_message}},
    )
    mock_error.code = "rate_limit"

    with (
        patch.object(client.client.responses, "create", side_effect=mock_error),
        pytest.raises(ChatClientException) as exc_info,
    ):
        await client.get_response(messages=messages, options={"response_format": OutputStruct})

    exception_message = str(exc_info.value)
    assert "service failed to complete the prompt:" in exception_message
    assert original_error_message in exception_message


async def test_get_response_streaming_with_response_format() -> None:
    """Test get_response streaming with response_format."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [Message(role="user", contents=["Test streaming with format"])]

    # It will fail due to invalid API key, but exercises the code path
    with pytest.raises(ChatClientException):

        async def run_streaming():
            async for _ in client.get_response(
                stream=True,
                messages=messages,
                options={"response_format": OutputStruct},
            ):
                pass

        await run_streaming()


async def test_inner_get_response_streaming_with_response_format_uses_done_snapshot() -> None:
    """The Pydantic Responses stream emits a replace snapshot without duplicating text."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [Message(role="user", contents=["Test streaming with format"])]
    item_id = "reasoning_stream"
    events = [
        ResponseReasoningTextDeltaEvent(
            type="response.reasoning_text.delta",
            content_index=0,
            item_id=item_id,
            output_index=0,
            sequence_number=1,
            delta="Hello ",
        ),
        ResponseReasoningTextDoneEvent(
            type="response.reasoning_text.done",
            content_index=0,
            item_id=item_id,
            output_index=0,
            sequence_number=2,
            text="Hello ",
        ),
    ]

    with (
        patch.object(
            client,
            "_prepare_request",
            new=AsyncMock(return_value=(client.client, {"text_format": OutputStruct}, {})),
        ),
        patch.object(
            client.client.responses.with_raw_response,
            "create",
            new=AsyncMock(return_value=_FakeAsyncEventStreamContext(events)),
        ),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(client._inner_get_response(messages=messages, options={}, stream=True))
        updates = [update async for update in stream]

    reasoning_chunks = [
        content.text for update in updates for content in update.contents if content.type == "text_reasoning"
    ]
    assert reasoning_chunks == ["Hello ", "Hello "]
    response = ChatResponse.from_updates(updates)
    assert response.messages[0].contents[0].text == "Hello "


def test_prepare_content_for_openai_image_content() -> None:
    """Test _prepare_content_for_openai with image content variations."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test image content with detail parameter and file_id
    image_content_with_detail = Content.from_uri(
        uri="https://example.com/image.jpg",
        media_type="image/jpeg",
        additional_properties={"detail": "high", "file_id": "file_123"},
    )
    result = client._prepare_content_for_openai("user", image_content_with_detail)
    assert result["type"] == "input_image"
    assert result["image_url"] == "https://example.com/image.jpg"
    assert result["detail"] == "high"
    assert result["file_id"] == "file_123"

    # Test image content without additional properties (defaults)
    image_content_basic = Content.from_uri(uri="https://example.com/basic.png", media_type="image/png")
    result = client._prepare_content_for_openai("user", image_content_basic)
    assert result["type"] == "input_image"
    assert result["detail"] == "auto"
    assert "file_id" not in result

    # Test image content with additional_properties present but no file_id key
    image_content_detail_only = Content.from_uri(
        uri="https://example.com/basic.png",
        media_type="image/png",
        additional_properties={"detail": "high"},
    )
    result = client._prepare_content_for_openai("user", image_content_detail_only)
    assert result["type"] == "input_image"
    assert result["detail"] == "high"
    assert "file_id" not in result


def test_prepare_content_for_openai_audio_content() -> None:
    """Test _prepare_content_for_openai with audio content variations."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test WAV audio content
    wav_content = Content.from_uri(uri="data:audio/wav;base64,abc123", media_type="audio/wav")
    result = client._prepare_content_for_openai("user", wav_content)
    assert result["type"] == "input_audio"
    assert result["input_audio"]["data"] == "data:audio/wav;base64,abc123"
    assert result["input_audio"]["format"] == "wav"

    # Test MP3 audio content
    mp3_content = Content.from_uri(uri="data:audio/mp3;base64,def456", media_type="audio/mp3")
    result = client._prepare_content_for_openai("user", mp3_content)
    assert result["type"] == "input_audio"
    assert result["input_audio"]["format"] == "mp3"

    # Test MP3 audio content with the registered media type
    mpeg_content = Content.from_uri(uri="data:audio/mpeg;base64,ghi789", media_type="audio/mpeg")
    result = client._prepare_content_for_openai("user", mpeg_content)
    assert result["type"] == "input_audio"
    assert result["input_audio"]["data"] == "data:audio/mpeg;base64,ghi789"
    assert result["input_audio"]["format"] == "mp3"

    # Test MP3 aliases with media type parameters and mixed case
    parameterized_content = Content.from_uri(
        uri="data:audio/mpeg;base64,jkl012",
        media_type="Audio/MPEG; codecs=mpeg-3",
    )
    result = client._prepare_content_for_openai("user", parameterized_content)
    assert result["type"] == "input_audio"
    assert result["input_audio"]["format"] == "mp3"


def test_prepare_content_for_openai_non_mp3_mpeg_audio_is_unsupported() -> None:
    """Test _prepare_content_for_openai omits MPEG audio that is not MP3."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    for media_type in ("audio/mpegurl", "audio/mpeg4-generic"):
        content = Content.from_uri(uri=f"data:{media_type};base64,abc123", media_type=media_type)

        assert client._prepare_content_for_openai("user", content) == {}


def test_prepare_content_for_openai_unsupported_content() -> None:
    """Test _prepare_content_for_openai with unsupported content types."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test unsupported audio format
    unsupported_audio = Content.from_uri(uri="data:audio/ogg;base64,ghi789", media_type="audio/ogg")
    result = client._prepare_content_for_openai("user", unsupported_audio)
    assert result == {}

    # Test non-media content
    text_uri_content = Content.from_uri(uri="https://example.com/document.txt", media_type="text/plain")
    result = client._prepare_content_for_openai("user", text_uri_content)
    assert result == {}


def test_prepare_content_for_openai_function_result_with_rich_items() -> None:
    """Test _prepare_content_for_openai with function_result containing rich items."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    image_content = Content.from_data(data=b"image_bytes", media_type="image/png")
    content = Content.from_function_result(
        call_id="call_rich",
        result=[Content.from_text("Result text"), image_content],
    )

    result = client._prepare_content_for_openai("user", content)

    assert result["type"] == "function_call_output"
    assert result["call_id"] == "call_rich"
    # Output should be a list with text and image parts
    output = result["output"]
    assert isinstance(output, list)
    assert len(output) == 2
    assert output[0]["type"] == "input_text"
    assert output[0]["text"] == "Result text"
    assert output[1]["type"] == "input_image"


@pytest.mark.parametrize(
    "output",
    ["", [], [{"type": "input_text", "text": "result"}]],
    ids=["empty-string", "empty-list", "non-empty-list"],
)
def test_prepare_content_for_openai_preserves_supported_function_output(
    output: str | list[dict[str, Any]],
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    content = Content("function_result", call_id="call_falsey", result=output)

    result = client._prepare_content_for_openai("user", content)

    assert result["output"] == output


@pytest.mark.parametrize(
    ("output", "expected"),
    [(False, "false"), (0, "0"), ({}, "{}")],
    ids=["false", "zero", "empty-dict"],
)
def test_prepare_content_for_openai_normalizes_unsupported_falsey_function_output(output: Any, expected: str) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    content = Content("function_result", call_id="call_falsey", result=output)

    result = client._prepare_content_for_openai("user", content)

    assert result["output"] == expected


def test_prepare_content_for_openai_function_result_without_items() -> None:
    """Test _prepare_content_for_openai with plain string function_result."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    content = Content.from_function_result(
        call_id="call_plain",
        result="Simple result",
    )

    result = client._prepare_content_for_openai("user", content)

    assert result["type"] == "function_call_output"
    assert result["call_id"] == "call_plain"
    assert result["output"] == "Simple result"


def test_parse_chunk_from_openai_code_interpreter() -> None:
    """Test _parse_chunk_from_openai with code_interpreter_call."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event_image = MagicMock()
    mock_event_image.type = "response.output_item.added"
    mock_item_image = MagicMock()
    mock_item_image.type = "code_interpreter_call"
    mock_image_output = MagicMock()
    mock_image_output.type = "image"
    mock_image_output.url = "https://example.com/plot.png"
    mock_item_image.outputs = [mock_image_output]
    mock_item_image.code = None
    mock_event_image.item = mock_item_image

    result = client._parse_chunk_from_openai(mock_event_image, chat_options, function_call_ids)
    assert len(result.contents) == 1
    assert result.contents[0].type == "code_interpreter_tool_result"
    assert result.contents[0].outputs
    assert any(out.type == "uri" and out.uri == "https://example.com/plot.png" for out in result.contents[0].outputs)


def test_parse_chunk_from_openai_code_interpreter_delta() -> None:
    """Test _parse_chunk_from_openai with code_interpreter_call_code delta events."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    # Test delta event
    mock_delta_event = MagicMock()
    mock_delta_event.type = "response.code_interpreter_call_code.delta"
    mock_delta_event.item_id = "ci_123"
    mock_delta_event.delta = "import pandas as pd\n"
    mock_delta_event.output_index = 0
    mock_delta_event.sequence_number = 1
    mock_delta_event.call_id = None  # Ensure fallback to item_id
    mock_delta_event.id = None

    result = client._parse_chunk_from_openai(mock_delta_event, chat_options, function_call_ids)
    assert len(result.contents) == 1
    assert result.contents[0].type == "code_interpreter_tool_call"
    assert result.contents[0].call_id == "ci_123"
    assert result.contents[0].inputs
    assert result.contents[0].inputs[0].type == "text"
    assert result.contents[0].inputs[0].text == "import pandas as pd\n"
    # Verify additional_properties for stream ordering
    assert result.contents[0].additional_properties["output_index"] == 0
    assert result.contents[0].additional_properties["sequence_number"] == 1
    assert result.contents[0].additional_properties["item_id"] == "ci_123"


def test_parse_chunk_from_openai_code_interpreter_done() -> None:
    """Test _parse_chunk_from_openai with code_interpreter_call_code done event."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    # Test done event
    mock_done_event = MagicMock()
    mock_done_event.type = "response.code_interpreter_call_code.done"
    mock_done_event.item_id = "ci_456"
    mock_done_event.code = "import pandas as pd\ndf = pd.DataFrame({'a': [1, 2, 3]})\nprint(df)"
    mock_done_event.output_index = 0
    mock_done_event.sequence_number = 5
    mock_done_event.call_id = None  # Ensure fallback to item_id
    mock_done_event.id = None

    result = client._parse_chunk_from_openai(mock_done_event, chat_options, function_call_ids)
    assert len(result.contents) == 1
    assert result.contents[0].type == "code_interpreter_tool_call"
    assert result.contents[0].call_id == "ci_456"
    assert result.contents[0].inputs
    assert result.contents[0].inputs[0].type == "text"
    assert result.contents[0].inputs[0].text is not None
    assert "import pandas as pd" in result.contents[0].inputs[0].text
    # Verify additional_properties for stream ordering and authoritative snapshot
    assert result.contents[0].additional_properties["output_index"] == 0
    assert result.contents[0].additional_properties["sequence_number"] == 5
    assert result.contents[0].additional_properties["item_id"] == "ci_456"
    assert result.contents[0].additional_properties["openai"]["item_id"] == "ci_456"
    assert result.contents[0].merge_mode == "replace"
    assert result.contents[0].inputs[0].merge_mode == "replace"


def test_parse_chunk_from_openai_code_interpreter_output_item_done() -> None:
    """Test _parse_chunk_from_openai with a completed code_interpreter_call output item.

    `response.output_item.done` is the only place `outputs` (logs/images) are ever delivered
    for a streamed code interpreter call - there is no incremental outputs event - so this
    completed item must be parsed, and its `code` must carry `merge_mode="replace"` like
    `code_interpreter_call_code.done`'s does, since both can carry the same final code.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_log_output = MagicMock()
    mock_log_output.type = "logs"
    mock_log_output.logs = "hello"
    mock_image_output = MagicMock()
    mock_image_output.type = "image"
    mock_image_output.url = "https://example.com/plot.png"

    mock_done_event = MagicMock()
    mock_done_event.type = "response.output_item.done"
    mock_done_item = MagicMock()
    mock_done_item.type = "code_interpreter_call"
    mock_done_item.call_id = "ci_789"
    mock_done_item.id = "ci_789"
    mock_done_item.code = "print('hello')"
    mock_done_item.outputs = [mock_log_output, mock_image_output]
    mock_done_item.status = "completed"
    mock_done_event.item = mock_done_item

    result = client._parse_chunk_from_openai(mock_done_event, chat_options, function_call_ids)
    call_contents = [c for c in result.contents if c.type == "code_interpreter_tool_call"]
    result_contents = [c for c in result.contents if c.type == "code_interpreter_tool_result"]
    assert len(call_contents) == 1
    assert call_contents[0].call_id == "ci_789"
    assert call_contents[0].inputs
    assert call_contents[0].inputs[0].text == "print('hello')"
    assert call_contents[0].merge_mode == "replace"
    assert call_contents[0].inputs[0].merge_mode == "replace"
    assert len(result_contents) == 1
    assert result_contents[0].call_id == "ci_789"
    assert result_contents[0].merge_mode == "replace"
    assert result_contents[0].outputs
    assert any(out.type == "text" and out.text == "hello" for out in result_contents[0].outputs)
    assert any(
        out.type == "uri" and out.uri == "https://example.com/plot.png" and out.media_type == "image"
        for out in result_contents[0].outputs
    )


def test_code_interpreter_streaming_sequence_does_not_duplicate_code_and_captures_outputs() -> None:
    """A realistic added/delta/done/output_item.done sequence must not duplicate code.

    `code_interpreter_call_code.done` and `response.output_item.done` can both carry the
    same final code for one call; without both carrying `merge_mode="replace"`, the second
    one to arrive would concatenate onto the first instead of being recognized as a repeat
    of the same authoritative value.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    updates = []

    added_event = MagicMock()
    added_event.type = "response.output_item.added"
    added_item = MagicMock()
    added_item.type = "code_interpreter_call"
    added_item.call_id = "ci_1"
    added_item.id = "ci_1"
    added_item.code = None
    added_item.outputs = None
    added_item.status = "in_progress"
    added_event.item = added_item
    updates.append(client._parse_chunk_from_openai(added_event, chat_options, function_call_ids))

    for index, delta in enumerate(["import pandas", " as pd"]):
        delta_event = MagicMock()
        delta_event.type = "response.code_interpreter_call_code.delta"
        delta_event.item_id = "ci_1"
        delta_event.delta = delta
        delta_event.output_index = 0
        delta_event.sequence_number = index + 1
        delta_event.call_id = None
        delta_event.id = None
        updates.append(client._parse_chunk_from_openai(delta_event, chat_options, function_call_ids))

    done_code_event = MagicMock()
    done_code_event.type = "response.code_interpreter_call_code.done"
    done_code_event.item_id = "ci_1"
    done_code_event.code = "import pandas as pd"
    done_code_event.output_index = 0
    done_code_event.sequence_number = 3
    done_code_event.call_id = None
    done_code_event.id = None
    updates.append(client._parse_chunk_from_openai(done_code_event, chat_options, function_call_ids))

    mock_log_output = MagicMock()
    mock_log_output.type = "logs"
    mock_log_output.logs = "pandas 2.1.0"
    done_item_event = MagicMock()
    done_item_event.type = "response.output_item.done"
    done_item = MagicMock()
    done_item.type = "code_interpreter_call"
    done_item.call_id = "ci_1"
    done_item.id = "ci_1"
    done_item.code = "import pandas as pd"
    done_item.outputs = [mock_log_output]
    done_item.status = "completed"
    done_item_event.item = done_item
    updates.append(client._parse_chunk_from_openai(done_item_event, chat_options, function_call_ids))

    response = ChatResponse.from_updates(updates)
    calls = [c for c in response.messages[0].contents if c.type == "code_interpreter_tool_call"]
    results = [c for c in response.messages[0].contents if c.type == "code_interpreter_tool_result"]
    assert len(calls) == 1
    assert calls[0].inputs
    assert "".join(item.text or "" for item in calls[0].inputs) == "import pandas as pd"
    assert len(results) == 1
    assert results[0].outputs
    assert any(out.type == "text" and out.text == "pandas 2.1.0" for out in results[0].outputs)


def test_parse_chunk_from_openai_reasoning() -> None:
    """Test _parse_chunk_from_openai with reasoning content."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event_reasoning = MagicMock()
    mock_event_reasoning.type = "response.output_item.added"
    mock_item_reasoning = MagicMock()
    mock_item_reasoning.type = "reasoning"
    mock_reasoning_content = MagicMock()
    mock_reasoning_content.text = "Analyzing the problem step by step..."
    mock_item_reasoning.content = [mock_reasoning_content]
    mock_item_reasoning.summary = ["Problem analysis summary"]
    mock_event_reasoning.item = mock_item_reasoning

    result = client._parse_chunk_from_openai(mock_event_reasoning, chat_options, function_call_ids)
    assert len(result.contents) == 1
    assert result.contents[0].type == "text_reasoning"
    assert result.contents[0].text == "Analyzing the problem step by step..."
    if result.contents[0].additional_properties:
        assert result.contents[0].additional_properties["summary"] == "Problem analysis summary"


def test_prepare_content_for_openai_text_reasoning_comprehensive() -> None:
    """Test _prepare_content_for_openai with TextReasoningContent all additional properties."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test TextReasoningContent with all additional properties
    comprehensive_reasoning = Content.from_text_reasoning(
        id="rs_comprehensive",
        text="Comprehensive reasoning summary",
        additional_properties={
            "status": "in_progress",
            "reasoning_text": "Step-by-step analysis",
            "encrypted_content": "secure_data_456",
        },
    )
    result = client._prepare_content_for_openai("assistant", comprehensive_reasoning)
    assert result["type"] == "reasoning"
    assert result["id"] == "rs_comprehensive"
    assert result["summary"][0]["text"] == "Comprehensive reasoning summary"
    assert result["status"] == "in_progress"
    assert result["content"][0]["type"] == "reasoning_text"
    assert result["content"][0]["text"] == "Step-by-step analysis"
    assert result["encrypted_content"] == "secure_data_456"


def test_streaming_reasoning_text_delta_event() -> None:
    """Test reasoning text delta event creates TextReasoningContent."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    event = ResponseReasoningTextDeltaEvent(
        type="response.reasoning_text.delta",
        content_index=0,
        item_id="reasoning_123",
        output_index=0,
        sequence_number=1,
        delta="reasoning delta",
    )

    with patch.object(client, "_get_metadata_from_response", return_value={}) as mock_metadata:
        response = client._parse_chunk_from_openai(event, chat_options, function_call_ids)  # type: ignore

        assert len(response.contents) == 1
        assert response.contents[0].type == "text_reasoning"
        assert response.contents[0].id == "reasoning_123"
        assert response.contents[0].text == "reasoning delta"
        assert response.contents[0].raw_representation == event
        mock_metadata.assert_called_once_with(event)


def test_streaming_reasoning_text_done_event_replaces_prior_deltas() -> None:
    """A reasoning text done event is an explicit authoritative snapshot."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    seen_reasoning_delta_item_ids: set[str] = {"reasoning_456"}

    event = ResponseReasoningTextDoneEvent(
        type="response.reasoning_text.done",
        content_index=0,
        item_id="reasoning_456",
        output_index=0,
        sequence_number=2,
        text="complete reasoning",
    )

    with patch.object(client, "_get_metadata_from_response", return_value={"test": "data"}) as mock_metadata:
        response = client._parse_chunk_from_openai(
            event, chat_options, function_call_ids, seen_reasoning_delta_item_ids
        )  # type: ignore

        assert len(response.contents) == 1
        assert response.contents[0].type == "text_reasoning"
        assert response.contents[0].id == "reasoning_456"
        assert response.contents[0].text == "complete reasoning"
        assert response.contents[0].merge_mode == "replace"
        mock_metadata.assert_called_once_with(event)
        assert response.additional_properties == {"test": "data"}


def test_streaming_reasoning_text_done_event_fallback_without_deltas() -> None:
    """Test reasoning text done event emits content when no deltas were received for this item_id."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    seen_reasoning_delta_item_ids: set[str] = set()

    event = ResponseReasoningTextDoneEvent(
        type="response.reasoning_text.done",
        content_index=0,
        item_id="reasoning_456",
        output_index=0,
        sequence_number=2,
        text="complete reasoning",
    )

    with patch.object(client, "_get_metadata_from_response", return_value={"test": "data"}) as mock_metadata:
        response = client._parse_chunk_from_openai(
            event, chat_options, function_call_ids, seen_reasoning_delta_item_ids
        )  # type: ignore

        assert len(response.contents) == 1
        assert response.contents[0].type == "text_reasoning"
        assert response.contents[0].id == "reasoning_456"
        assert response.contents[0].text == "complete reasoning"
        assert response.contents[0].merge_mode == "replace"
        mock_metadata.assert_called_once_with(event)
        assert response.additional_properties == {"test": "data"}


def test_streaming_reasoning_summary_text_delta_event() -> None:
    """Test reasoning summary text delta event creates TextReasoningContent."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    event = ResponseReasoningSummaryTextDeltaEvent(
        type="response.reasoning_summary_text.delta",
        item_id="summary_789",
        output_index=0,
        sequence_number=3,
        summary_index=0,
        delta="summary delta",
    )

    with patch.object(client, "_get_metadata_from_response", return_value={}) as mock_metadata:
        response = client._parse_chunk_from_openai(event, chat_options, function_call_ids)  # type: ignore

        assert len(response.contents) == 1
        assert response.contents[0].type == "text_reasoning"
        assert response.contents[0].text == "summary delta"
        assert response.contents[0].raw_representation == event
        mock_metadata.assert_called_once_with(event)


def test_streaming_reasoning_summary_text_done_event_replaces_prior_deltas() -> None:
    """A reasoning summary done event is an explicit authoritative snapshot."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    seen_reasoning_delta_item_ids: set[str] = {"summary_012"}

    event = ResponseReasoningSummaryTextDoneEvent(
        type="response.reasoning_summary_text.done",
        item_id="summary_012",
        output_index=0,
        sequence_number=4,
        summary_index=0,
        text="complete summary",
    )

    with patch.object(client, "_get_metadata_from_response", return_value={"custom": "meta"}) as mock_metadata:
        response = client._parse_chunk_from_openai(
            event, chat_options, function_call_ids, seen_reasoning_delta_item_ids
        )  # type: ignore

        assert len(response.contents) == 1
        assert response.contents[0].type == "text_reasoning"
        assert response.contents[0].id == "summary_012"
        assert response.contents[0].text == "complete summary"
        assert response.contents[0].merge_mode == "replace"
        mock_metadata.assert_called_once_with(event)
        assert response.additional_properties == {"custom": "meta"}


def test_streaming_reasoning_summary_text_done_event_fallback_without_deltas() -> None:
    """Test reasoning summary text done event emits content when no deltas were received for this item_id."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    seen_reasoning_delta_item_ids: set[str] = set()

    event = ResponseReasoningSummaryTextDoneEvent(
        type="response.reasoning_summary_text.done",
        item_id="summary_012",
        output_index=0,
        sequence_number=4,
        summary_index=0,
        text="complete summary",
    )

    with patch.object(client, "_get_metadata_from_response", return_value={"custom": "meta"}) as mock_metadata:
        response = client._parse_chunk_from_openai(
            event, chat_options, function_call_ids, seen_reasoning_delta_item_ids
        )  # type: ignore

        assert len(response.contents) == 1
        assert response.contents[0].type == "text_reasoning"
        assert response.contents[0].id == "summary_012"
        assert response.contents[0].text == "complete summary"
        assert response.contents[0].merge_mode == "replace"
        mock_metadata.assert_called_once_with(event)
        assert response.additional_properties == {"custom": "meta"}


def test_streaming_reasoning_deltas_then_done_no_duplication() -> None:
    """A done snapshot replaces prior reasoning deltas during aggregation."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}
    seen_reasoning_delta_item_ids: set[str] = set()
    item_id = "reasoning_seq"

    delta1 = ResponseReasoningTextDeltaEvent(
        type="response.reasoning_text.delta",
        content_index=0,
        item_id=item_id,
        output_index=0,
        sequence_number=1,
        delta="Hello ",
    )
    delta2 = ResponseReasoningTextDeltaEvent(
        type="response.reasoning_text.delta",
        content_index=0,
        item_id=item_id,
        output_index=0,
        sequence_number=2,
        delta="world",
    )
    done = ResponseReasoningTextDoneEvent(
        type="response.reasoning_text.done",
        content_index=0,
        item_id=item_id,
        output_index=0,
        sequence_number=3,
        text="Hello world",
    )

    updates: list[ChatResponseUpdate] = []
    with patch.object(client, "_get_metadata_from_response", return_value={}):
        for event in cast("tuple[Any, ...]", (delta1, delta2, done)):
            update = client._parse_chunk_from_openai(
                event,
                chat_options,
                function_call_ids,
                seen_reasoning_delta_item_ids,  # type: ignore
            )
            updates.append(update)

    assert [content.merge_mode for update in updates for content in update.contents] == [
        "append",
        "append",
        "replace",
    ]
    response = ChatResponse.from_updates(updates)
    assert response.messages[0].contents[0].text == "Hello world"
    assert response.messages[0].contents[0].merge_mode is None


async def test_inner_get_response_streaming_create_uses_done_snapshot() -> None:
    """The responses.create(stream=True) path emits a replace snapshot and finalizes without duplication."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [Message(role="user", contents=["Test streaming"])]
    item_id = "reasoning_create"
    events = [
        ResponseReasoningTextDeltaEvent(
            type="response.reasoning_text.delta",
            content_index=0,
            item_id=item_id,
            output_index=0,
            sequence_number=1,
            delta="Hello ",
        ),
        ResponseReasoningTextDoneEvent(
            type="response.reasoning_text.done",
            content_index=0,
            item_id=item_id,
            output_index=0,
            sequence_number=2,
            text="Hello ",
        ),
    ]

    with (
        patch.object(client, "_prepare_request", new=AsyncMock(return_value=(client.client, {}, {}))),
        patch.object(client.client.responses, "create", new=AsyncMock(return_value=_FakeAsyncEventStream(events))),
        patch.object(client, "_get_metadata_from_response", return_value={}),
    ):
        stream = _as_chat_response_stream(client._inner_get_response(messages=messages, options={}, stream=True))
        updates = [update async for update in stream]

    reasoning_chunks = [
        content.text for update in updates for content in update.contents if content.type == "text_reasoning"
    ]
    assert reasoning_chunks == ["Hello ", "Hello "]
    response = ChatResponse.from_updates(updates)
    assert response.messages[0].contents[0].text == "Hello "


def test_streaming_reasoning_events_preserve_metadata() -> None:
    """Test that reasoning events preserve metadata like regular text events."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    text_event = ResponseTextDeltaEvent(
        type="response.output_text.delta",
        content_index=0,
        item_id="text_item",
        output_index=0,
        sequence_number=1,
        logprobs=[],
        delta="text",
    )

    reasoning_event = ResponseReasoningTextDeltaEvent(
        type="response.reasoning_text.delta",
        content_index=0,
        item_id="reasoning_item",
        output_index=0,
        sequence_number=2,
        delta="reasoning",
    )

    with patch.object(client, "_get_metadata_from_response", return_value={"test": "metadata"}):
        text_response = client._parse_chunk_from_openai(text_event, chat_options, function_call_ids)  # type: ignore
        reasoning_response = client._parse_chunk_from_openai(reasoning_event, chat_options, function_call_ids)  # type: ignore

        # Both should preserve metadata
        assert text_response.additional_properties == {"test": "metadata"}
        assert reasoning_response.additional_properties == {"test": "metadata"}

        # Content types should be different
        assert text_response.contents[0].type == "text"
        assert reasoning_response.contents[0].type == "text_reasoning"


def test_parse_response_from_openai_image_generation_raw_base64():
    """Test image generation response parsing with raw base64 string."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a mock response with raw base64 image data (PNG signature)
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-response-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1234567890

    # Mock image generation output item with raw base64 (PNG format)
    png_signature = b"\x89PNG\r\n\x1a\n"
    mock_base64 = base64.b64encode(png_signature + b"fake_png_data_here").decode()

    mock_item = MagicMock()
    mock_item.type = "image_generation_call"
    mock_item.result = mock_base64

    mock_response.output = [mock_item]

    with patch.object(client, "_get_metadata_from_response", return_value={}):
        response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    # Verify the response contains call + result with DataContent output
    assert len(response.messages[0].contents) == 2
    call_content, result_content = response.messages[0].contents
    assert call_content.type == "image_generation_tool_call"
    assert result_content.type == "image_generation_tool_result"
    assert result_content.outputs
    data_out = result_content.outputs
    assert isinstance(data_out, Content)
    assert data_out.type == "data"
    assert data_out.uri is not None
    assert data_out.uri.startswith("data:image/png;base64,")
    assert data_out.media_type == "image/png"


def test_parse_response_from_openai_image_generation_existing_data_uri():
    """Test image generation response parsing with existing data URI."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a mock response with existing data URI
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-response-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1234567890

    # Mock image generation output item with existing data URI (valid WEBP header)
    webp_signature = b"RIFF" + b"\x12\x00\x00\x00" + b"WEBP"
    valid_webp_base64 = base64.b64encode(webp_signature + b"VP8 fake_data").decode()
    mock_item = MagicMock()
    mock_item.type = "image_generation_call"
    mock_item.result = valid_webp_base64

    mock_response.output = [mock_item]

    with patch.object(client, "_get_metadata_from_response", return_value={}):
        response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    # Verify the response contains call + result with DataContent output
    assert len(response.messages[0].contents) == 2
    call_content, result_content = response.messages[0].contents
    assert call_content.type == "image_generation_tool_call"
    assert result_content.type == "image_generation_tool_result"
    assert result_content.outputs
    data_out = result_content.outputs
    assert isinstance(data_out, Content)
    assert data_out.type == "data"
    assert data_out.uri == f"data:image/webp;base64,{valid_webp_base64}"
    assert data_out.media_type == "image/webp"


def test_parse_response_from_openai_image_generation_format_detection():
    """Test different image format detection from base64 data."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Test JPEG detection
    jpeg_signature = b"\xff\xd8\xff"
    mock_base64_jpeg = base64.b64encode(jpeg_signature + b"fake_jpeg_data").decode()

    mock_response_jpeg = MagicMock()
    mock_response_jpeg.output_parsed = None
    mock_response_jpeg.metadata = {}
    mock_response_jpeg.usage = None
    mock_response_jpeg.id = "test-id"
    mock_response_jpeg.model = "test-model"
    mock_response_jpeg.created_at = 1234567890

    mock_item_jpeg = MagicMock()
    mock_item_jpeg.type = "image_generation_call"
    mock_item_jpeg.result = mock_base64_jpeg
    mock_response_jpeg.output = [mock_item_jpeg]

    with patch.object(client, "_get_metadata_from_response", return_value={}):
        response_jpeg = client._parse_response_from_openai(mock_response_jpeg, options={})  # type: ignore
    result_contents = response_jpeg.messages[0].contents
    assert result_contents[1].type == "image_generation_tool_result"
    outputs = result_contents[1].outputs
    assert isinstance(outputs, Content)
    assert outputs.type == "data"
    assert outputs.media_type == "image/jpeg"
    assert outputs.uri is not None
    assert "data:image/jpeg;base64," in outputs.uri

    # Test WEBP detection
    webp_signature = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP"
    mock_base64_webp = base64.b64encode(webp_signature + b"fake_webp_data").decode()

    mock_response_webp = MagicMock()
    mock_response_webp.output_parsed = None
    mock_response_webp.metadata = {}
    mock_response_webp.usage = None
    mock_response_webp.id = "test-id"
    mock_response_webp.model = "test-model"
    mock_response_webp.created_at = 1234567890

    mock_item_webp = MagicMock()
    mock_item_webp.type = "image_generation_call"
    mock_item_webp.result = mock_base64_webp
    mock_response_webp.output = [mock_item_webp]

    with patch.object(client, "_get_metadata_from_response", return_value={}):
        response_webp = client._parse_response_from_openai(mock_response_webp, options={})  # type: ignore
    outputs_webp = response_webp.messages[0].contents[1].outputs
    assert isinstance(outputs_webp, Content)
    assert outputs_webp.type == "data"
    assert outputs_webp.media_type == "image/webp"
    assert outputs_webp.uri is not None
    assert "data:image/webp;base64," in outputs_webp.uri


def test_parse_response_from_openai_image_generation_fallback():
    """Test image generation with invalid base64 falls back to PNG."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a mock response with invalid base64
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-response-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1234567890

    # Mock image generation output item with unrecognized format (should fall back to PNG)
    unrecognized_data = b"UNKNOWN_FORMAT" + b"some_binary_data"
    unrecognized_base64 = base64.b64encode(unrecognized_data).decode()
    mock_item = MagicMock()
    mock_item.type = "image_generation_call"
    mock_item.result = unrecognized_base64

    mock_response.output = [mock_item]

    with patch.object(client, "_get_metadata_from_response", return_value={}):
        response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    # Verify it falls back to PNG format for unrecognized binary data
    assert len(response.messages[0].contents) == 2
    result_content = response.messages[0].contents[1]
    assert result_content.type == "image_generation_tool_result"
    assert result_content.outputs
    content = result_content.outputs
    assert isinstance(content, Content)
    assert content.media_type == "image/png"
    assert f"data:image/png;base64,{unrecognized_base64}" == content.uri


async def test_prepare_options_store_parameter_handling() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [Message(role="user", contents=["Test message"])]

    test_conversation_id = "test-conversation-123"
    chat_options = ChatOptions(store=True, conversation_id=test_conversation_id)
    options = await client._prepare_options(messages, chat_options)  # type: ignore
    assert options["store"] is True
    assert options["previous_response_id"] == test_conversation_id

    chat_options = ChatOptions(store=False, conversation_id="")
    options = await client._prepare_options(messages, chat_options)  # type: ignore
    assert options["store"] is False

    chat_options = cast(Any, {"store": None, "conversation_id": None})
    options = await client._prepare_options(messages, chat_options)  # type: ignore
    assert "store" not in options
    assert "previous_response_id" not in options

    chat_options = ChatOptions()
    options = await client._prepare_options(messages, chat_options)  # type: ignore
    assert "store" not in options
    assert "previous_response_id" not in options


async def test_prepare_options_store_false_rejects_non_replayable_reasoning_items() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [
        Message(role="user", contents=[Content.from_text(text="search for hotels")]),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_test123",
                    text="I need to search for hotels",
                    additional_properties={"status": "completed"},
                ),
                Content.from_function_call(
                    call_id="call_1",
                    name="search_hotels",
                    arguments='{"city": "Paris"}',
                    additional_properties={"fc_id": "fc_test456"},
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="call_1",
                    result="Found 3 hotels in Paris",
                ),
            ],
        ),
    ]

    with pytest.raises(ChatClientInvalidRequestException, match="rs_test123.*call_1"):
        await client._prepare_options(messages, ChatOptions(store=False))  # type: ignore[arg-type]


async def test_prepare_options_with_conversation_id_strips_server_issued_items() -> None:
    """When the request continues via conversation_id / previous_response_id, server-issued
    response items (reasoning rs_*, function_call fc_*) must not be re-sent inline. The server
    already has them via the prior response and rejects duplicates with
    'Duplicate item found with id ...'. The function_result keeps its call_id so the server
    pairs result-to-call. See microsoft/agent-framework#3295. (Originally added in #5250 with
    the opposite expectation; field reports proved that path 400s on the wire.)"""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [
        Message(role="user", contents=[Content.from_text(text="search for hotels")]),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_test123",
                    text="I need to search for hotels",
                    additional_properties={"status": "completed"},
                ),
                Content.from_function_call(
                    call_id="call_1",
                    name="search_hotels",
                    arguments='{"city": "Paris"}',
                    additional_properties={"fc_id": "fc_test456"},
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="call_1",
                    result="Found 3 hotels in Paris",
                ),
            ],
        ),
    ]

    options = await client._prepare_options(
        messages,
        ChatOptions(store=False, conversation_id="resp_prev123"),  # type: ignore[arg-type]
    )

    types = [item.get("type") for item in options["input"]]
    assert "reasoning" not in types
    assert "function_call" not in types
    assert "function_call_output" in types
    output_item = next(item for item in options["input"] if item.get("type") == "function_call_output")
    assert output_item["call_id"] == "call_1"
    assert options["previous_response_id"] == "resp_prev123"


async def test_prepare_options_with_conversation_id_strips_server_items_for_mixed_history_and_live() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [
        Message(role="user", contents=[Content.from_text(text="search for hotels")]),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_history123",
                    text="I need to search history for hotels",
                    additional_properties={"status": "completed"},
                ),
                Content.from_function_call(
                    call_id="call_history",
                    name="search_hotels",
                    arguments='{"city": "Paris"}',
                    additional_properties={"fc_id": "fc_history456"},
                ),
            ],
            additional_properties={"_attribution": {"source_id": "history", "source_type": "InMemoryHistoryProvider"}},
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="call_history",
                    result="Found 3 hotels in Paris",
                ),
            ],
        ),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_live123",
                    text="I should refine the search for a live follow-up",
                    additional_properties={"status": "completed"},
                ),
                Content.from_function_call(
                    call_id="call_live",
                    name="search_hotels",
                    arguments='{"city": "London"}',
                    additional_properties={"fc_id": "fc_live456"},
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="call_live",
                    result="Found 4 hotels in London",
                ),
            ],
        ),
    ]

    options = await client._prepare_options(
        messages,
        ChatOptions(store=False, conversation_id="resp_prev123"),  # type: ignore[arg-type]
    )

    # Under continuation (request_uses_service_side_storage=True), the strip rule fires for
    # every server-issued item type regardless of message attribution: history-attributed items
    # would duplicate the prior response stored at resp_prev123, and live items would also
    # eventually duplicate items stored on the response this request produces. Function results
    # are kept; the server pairs them to prior function_calls via call_id (#3295).
    types = [item.get("type") for item in options["input"]]
    assert "reasoning" not in types
    assert "function_call" not in types
    output_call_ids = {item["call_id"] for item in options["input"] if item.get("type") == "function_call_output"}
    assert output_call_ids == {"call_history", "call_live"}
    assert options["previous_response_id"] == "resp_prev123"


def _create_mock_responses_text_response(*, response_id: str) -> MagicMock:
    mock_response = MagicMock()
    mock_response.id = response_id
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.finish_reason = None

    mock_message_content = MagicMock()
    mock_message_content.type = "output_text"
    mock_message_content.text = "Hello! How can I help?"
    mock_message_content.annotations = []

    mock_message_item = MagicMock()
    mock_message_item.type = "message"
    mock_message_item.content = [mock_message_content]

    mock_response.output = [mock_message_item]
    return mock_response


@pytest.mark.parametrize("conversation_id", [None, "resp_456", "conv_abc123"])
async def test_instructions_passed_natively_not_as_system_message(
    conversation_id: str | None,
) -> None:
    """Test that instructions are passed to the Responses API natively and not prepended to messages."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    mock_response = _create_mock_responses_text_response(response_id="resp_456")

    with patch.object(client.client.responses, "create", return_value=mock_response) as mock_create:
        options: OpenAIChatOptions = {"instructions": "Reply in uppercase."}
        if conversation_id:
            options["conversation_id"] = conversation_id

        await client.get_response(
            messages=[Message(role="user", contents=["Hello"])],
            options=options,
        )

        assert mock_create.call_args.kwargs.get("instructions") == "Reply in uppercase."

        input_messages = mock_create.call_args.kwargs["input"]
        assert len(input_messages) == 1
        assert input_messages[0]["role"] == "user"
        assert not any(message.get("role") == "system" for message in input_messages)


def test_with_callable_api_key() -> None:
    """Test OpenAIChatClient initialization with callable API key."""

    async def get_api_key() -> str:
        return "test-api-key-123"

    client = OpenAIChatClient(model="gpt-4o", api_key=get_api_key)

    # Verify client was created successfully
    assert client.model == "gpt-4o"
    # OpenAI SDK now manages callable API keys internally
    assert client.client is not None


# region Integration Tests


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
@pytest.mark.parametrize(
    "option_name,option_value,needs_validation",
    [
        # Simple ChatOptions - just verify they don't fail
        param("max_tokens", 500, False, id="max_tokens"),
        param("seed", 123, False, id="seed"),
        param("user", "test-user-id", False, id="user"),
        param("metadata", {"test_key": "test_value"}, False, id="metadata"),
        param("frequency_penalty", 0.5, False, id="frequency_penalty"),
        param("presence_penalty", 0.3, False, id="presence_penalty"),
        param("stop", ["END"], False, id="stop"),
        param("allow_multiple_tool_calls", True, False, id="allow_multiple_tool_calls"),
        param("tool_choice", "none", True, id="tool_choice_none"),
        # OpenAIChatOptions - just verify they don't fail
        param("safety_identifier", "user-hash-abc123", False, id="safety_identifier"),
        param("truncation", "auto", False, id="truncation"),
        param("prompt_cache_key", "test-cache-key", False, id="prompt_cache_key"),
        param("max_tool_calls", 3, False, id="max_tool_calls"),
        # Complex options requiring output validation
        param("tools", [get_weather], True, id="tools_function"),
        param("tool_choice", "auto", True, id="tool_choice_auto"),
        param("tool_choice", "required", True, id="tool_choice_required_any"),
        param(
            "tool_choice",
            {"mode": "required", "required_function_name": "get_weather"},
            True,
            id="tool_choice_required",
        ),
        param(
            "tool_choice",
            {"mode": "auto", "allowed_tools": ["get_weather"]},
            True,
            id="tool_choice_allowed_tools",
        ),
        param("response_format", OutputStruct, True, id="response_format_pydantic"),
        param(
            "response_format",
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "WeatherDigest",
                    "strict": True,
                    "schema": {
                        "title": "WeatherDigest",
                        "type": "object",
                        "properties": {
                            "location": {"type": "string"},
                            "conditions": {"type": "string"},
                            "temperature_c": {"type": "number"},
                            "advisory": {"type": "string"},
                        },
                        "required": [
                            "location",
                            "conditions",
                            "temperature_c",
                            "advisory",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            True,
            id="response_format_runtime_json_schema",
        ),
        param(
            "response_format",
            {
                "title": "WeatherDigest",
                "type": "object",
                "properties": {
                    "location": {"type": "string"},
                    "conditions": {"type": "string"},
                    "temperature_c": {"type": "number"},
                    "advisory": {"type": "string"},
                },
                "required": [
                    "location",
                    "conditions",
                    "temperature_c",
                    "advisory",
                ],
            },
            True,
            id="response_format_raw_json_schema",
        ),
    ],
)
async def test_integration_options(
    option_name: str,
    option_value: Any,
    needs_validation: bool,
) -> None:
    """Parametrized test covering all ChatOptions and OpenAIChatOptions.

    Tests both streaming and non-streaming modes for each option to ensure
    they don't cause failures. Options marked with needs_validation also
    check that the feature actually works correctly.
    """
    client = OpenAIChatClient()
    # Need at least 2 iterations for tool_choice tests: one to get function call, one to get final response
    client.function_invocation_configuration["max_iterations"] = 2

    # Prepare test message
    if option_name.startswith("tools") or option_name.startswith("tool_choice"):
        # Use weather-related prompt for tool tests
        messages = [Message(role="user", contents=["What is the weather in Seattle?"])]
    elif option_name.startswith("response_format"):
        # Use prompt that works well with structured output
        messages = [Message(role="user", contents=["The weather in Seattle is sunny"])]
        messages.append(Message(role="user", contents=["What is the weather in Seattle?"]))
    else:
        # Generic prompt for simple options
        messages = [Message(role="user", contents=["Say 'Hello World' briefly."])]

    # Build options dict
    options: dict[str, Any] = {option_name: option_value}

    # Add tools if testing tool_choice to avoid errors
    if option_name.startswith("tool_choice"):
        options["tools"] = [get_weather]

    # Test streaming mode
    response = (
        await cast(Any, client).get_response(stream=True, messages=messages, options=options).get_final_response()
    )

    assert response is not None
    assert isinstance(response, ChatResponse)
    assert response.text is not None, f"No text in response for option '{option_name}'"
    assert len(response.text) > 0, f"Empty response for option '{option_name}'"

    # Validate based on option type
    if needs_validation:
        if option_name.startswith("tools") or option_name.startswith("tool_choice"):
            # Should have called the weather function
            text = response.text.lower()
            assert "sunny" in text or "seattle" in text, f"Tool not invoked for {option_name}"
        elif option_name.startswith("response_format"):
            if option_value == OutputStruct:
                # Should have structured output
                assert response.value is not None, "No structured output"
                assert isinstance(response.value, OutputStruct)
                assert "seattle" in response.value.location.lower()
            else:
                assert response.value is not None
                assert isinstance(response.value, dict)
                assert "location" in response.value
                assert "seattle" in response.value["location"].lower()


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
async def test_integration_response_format_nested_object_schema() -> None:
    """A raw response_format dict with array-of-object items must round-trip in strict mode.

    The schema literal mirrors what agent_framework_declarative's
    PropertySchema.to_json_schema() emits for an array-of-objects output schema,
    so this package needs no declarative dependency. OpenAI strict mode requires
    additionalProperties: false on every object node, not just the root.
    """
    response_format: dict[str, Any] = {
        "type": "object",
        "properties": {
            "issues": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "severity": {"type": "string"},
                    },
                    "required": ["title", "severity"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["issues"],
    }
    client = OpenAIChatClient()
    messages = [
        Message(
            role="user",
            contents=["List two code issues: a null pointer in parser.py (high) and a typo in README.md (low)."],
        )
    ]
    response = await client.get_response(messages=messages, options={"response_format": response_format})

    assert response.value is not None
    assert isinstance(response.value, dict)
    issues = response.value["issues"]
    assert isinstance(issues, list)
    assert issues
    for issue in issues:
        assert "title" in issue
        assert "severity" in issue


@pytest.mark.timeout(300)
@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
async def test_integration_web_search() -> None:
    client = OpenAIChatClient(model="gpt-5")

    # Test that the client will use the web search tool with location
    web_search_tool_with_location = OpenAIChatClient.get_web_search_tool(
        user_location={"country": "US", "city": "Seattle"},
    )
    content = {
        "messages": [
            Message(
                role="user",
                contents=["What is the current weather? Do not ask for my current location."],
            )
        ],
        "options": {
            "tool_choice": "auto",
            "tools": [web_search_tool_with_location],
        },
    }
    response = await cast(Any, client).get_response(stream=True, **content).get_final_response()
    assert response.text is not None


@pytest.mark.skip(
    reason="Unreliable due to OpenAI vector store indexing potential "
    "race condition. See https://github.com/microsoft/agent-framework/issues/1669"
)
@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
async def test_integration_file_search() -> None:
    openai_responses_client = OpenAIChatClient()

    assert isinstance(openai_responses_client, SupportsChatGetResponse)

    file_id, vector_store = await create_vector_store(openai_responses_client)
    vector_store_id = vector_store.vector_store_id
    assert vector_store_id is not None
    # Use static method for file search tool
    file_search_tool = OpenAIChatClient.get_file_search_tool(vector_store_ids=[vector_store_id])
    # Test that the client will use the file search tool
    response = await openai_responses_client.get_response(
        messages=[
            Message(
                role="user",
                contents=["What is the weather today? Do a file search to find the answer."],
            )
        ],
        options={
            "tool_choice": "auto",
            "tools": [file_search_tool],
        },
    )

    await delete_vector_store(openai_responses_client, file_id, vector_store_id)
    assert "sunny" in response.text.lower()
    assert "75" in response.text


@pytest.mark.skip(
    reason="Unreliable due to OpenAI vector store indexing "
    "potential race condition. See https://github.com/microsoft/agent-framework/issues/1669"
)
@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
async def test_integration_streaming_file_search() -> None:
    openai_responses_client = OpenAIChatClient()

    assert isinstance(openai_responses_client, SupportsChatGetResponse)

    file_id, vector_store = await create_vector_store(openai_responses_client)
    vector_store_id = vector_store.vector_store_id
    assert vector_store_id is not None
    # Use static method for file search tool
    file_search_tool = OpenAIChatClient.get_file_search_tool(vector_store_ids=[vector_store_id])
    # Test that the client will use the web search tool
    response = cast(Any, openai_responses_client).get_streaming_response(
        messages=[
            Message(
                role="user",
                contents=["What is the weather today? Do a file search to find the answer."],
            )
        ],
        options={
            "tool_choice": "auto",
            "tools": [file_search_tool],
        },
    )

    assert response is not None
    full_message: str = ""
    async for chunk in response:
        assert chunk is not None
        assert isinstance(chunk, ChatResponseUpdate)
        for content in chunk.contents:
            if content.type == "text" and content.text:
                full_message += content.text

    await delete_vector_store(openai_responses_client, file_id, vector_store_id)

    assert "sunny" in full_message.lower()
    assert "75" in full_message


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
async def test_integration_tool_rich_content_image() -> None:
    """Integration test: a tool returns an image and the model describes it."""
    image_path = Path(__file__).parent.parent / "assets" / "sample_image.jpg"
    image_bytes = image_path.read_bytes()

    @tool(approval_mode="never_require")
    def get_test_image() -> Content:
        """Return a test image for analysis."""
        return Content.from_data(data=image_bytes, media_type="image/jpeg")

    client = OpenAIChatClient()
    client.function_invocation_configuration["max_iterations"] = 2

    messages = [
        Message(
            role="user",
            contents=["Call the get_test_image tool and describe what you see."],
        )
    ]
    options: dict[str, Any] = {"tools": [get_test_image], "tool_choice": "auto"}

    response = (
        await cast(Any, client).get_response(messages=messages, stream=True, options=options).get_final_response()
    )

    assert response is not None
    assert isinstance(response, ChatResponse)
    assert response.text is not None
    assert len(response.text) > 0
    # sample_image.jpg contains a photo of a house; the model should mention it.
    assert "house" in response.text.lower(), f"Model did not describe the house image. Response: {response.text}"


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
async def test_integration_stateless_reasoning_survives_json_and_checkpoint_round_trip() -> None:
    """Encrypted reasoning can be restored from durable storage and replayed on a later request."""
    marker = "STATELESS-REASONING-ROUND-TRIP-7233"

    @tool(name="get_round_trip_marker", approval_mode="never_require")
    def get_round_trip_marker() -> str:
        """Return the marker that must be repeated in the final answer."""
        return marker

    client = RawOpenAIChatClient(model="gpt-5-mini")
    initial_message = Message(
        role="user",
        contents=["Call get_round_trip_marker, then answer with exactly the value returned by the tool."],
    )
    first_options: OpenAIChatOptions[None] = {
        "store": False,
        "reasoning": {"effort": "low", "summary": "auto"},
        "tools": [get_round_trip_marker],
        "tool_choice": {"mode": "required", "required_function_name": "get_round_trip_marker"},
    }
    first_response: ChatResponse[Any] = await client.get_response(
        [initial_message],
        options=first_options,
    )

    first_message = first_response.messages[0]
    raw_response = cast(Any, first_response.raw_representation)
    if not any(getattr(item, "type", None) == "reasoning" for item in raw_response.output):
        pytest.skip("OpenAI omitted the optional reasoning item for the forced function call.")
    reasoning_contents = [content for content in first_message.contents if content.type == "text_reasoning"]
    assert reasoning_contents
    assert any(content.protected_data for content in reasoning_contents)
    function_call = next(content for content in first_message.contents if content.type == "function_call")
    call_id = function_call.call_id
    assert call_id is not None

    message_restored_from_json = Message.from_json(first_message.to_json())
    checkpoint_payload = json.loads(json.dumps(encode_checkpoint_value(message_restored_from_json)))
    restored_message = decode_checkpoint_value(checkpoint_payload)
    assert isinstance(restored_message, Message)

    final_options: OpenAIChatOptions[None] = {
        "store": False,
        "reasoning": {"effort": "low", "summary": "auto"},
        "tools": [get_round_trip_marker],
        "tool_choice": "none",
    }
    final_response: ChatResponse[Any] = await client.get_response(
        [
            initial_message,
            restored_message,
            Message(
                role="tool",
                contents=[Content.from_function_result(call_id=call_id, result=marker)],
            ),
        ],
        options=final_options,
    )

    assert marker in final_response.text


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
async def test_integration_agent_replays_local_tool_history_without_stale_fc_id() -> None:
    """Integration test: persisted local Responses tool history can be replayed on a later turn."""
    hotel_code = "HOTEL-PERSIST-4672"

    @tool(name="search_hotels", approval_mode="never_require")
    async def search_hotels(city: Annotated[str, "The city to search for hotels in"]) -> str:
        return f"The only hotel option in {city} is {hotel_code}."

    # override with model that does not do reasoning by default
    client = OpenAIChatClient(model="gpt-5.4")
    client.function_invocation_configuration["max_iterations"] = 2

    agent = Agent(client=cast(Any, client), tools=[search_hotels], default_options=ChatOptions(store=False))
    session = agent.create_session()

    first_response = await agent.run(
        "Call the search_hotels tool for Paris and answer with the hotel code you found.",
        session=session,
        options={"tool_choice": {"mode": "required", "required_function_name": "search_hotels"}},
    )
    assert first_response.text is not None
    assert hotel_code in first_response.text

    shared_messages = session.state[InMemoryHistoryProvider.DEFAULT_SOURCE_ID]["messages"]
    shared_function_call = next(
        content for message in shared_messages for content in message.contents if content.type == "function_call"
    )
    assert shared_function_call.additional_properties is not None
    assert isinstance(shared_function_call.additional_properties.get("fc_id"), str)
    assert shared_function_call.additional_properties["fc_id"]

    second_response = await agent.run(
        "What hotel code did you already find for Paris? Answer with the exact code only.",
        session=session,
        options={"tool_choice": "none"},
    )
    assert second_response.text is not None
    assert hotel_code in second_response.text


def test_continuation_token_json_serializable() -> None:
    """Test that OpenAIContinuationToken is a plain dict and JSON-serializable."""
    from agent_framework_openai import OpenAIContinuationToken

    token = OpenAIContinuationToken(response_id="resp_abc123")
    assert _response_id_from_token(token) == "resp_abc123"

    # JSON round-trip
    serialized = json.dumps(token)
    restored = json.loads(serialized)
    assert restored["response_id"] == "resp_abc123"


def test_chat_response_with_continuation_token() -> None:
    """Test that ChatResponse accepts and stores continuation_token."""
    from agent_framework_openai import OpenAIContinuationToken

    token = OpenAIContinuationToken(response_id="resp_123")
    response = ChatResponse(
        messages=Message(role="assistant", contents=[Content.from_text(text="Hello")]),
        response_id="resp_123",
        continuation_token=token,
    )
    assert response.continuation_token is not None
    assert _response_id_from_token(response.continuation_token) == "resp_123"


def test_chat_response_without_continuation_token() -> None:
    """Test that ChatResponse defaults continuation_token to None."""
    response = ChatResponse(
        messages=Message(role="assistant", contents=[Content.from_text(text="Hello")]),
    )
    assert response.continuation_token is None


def test_chat_response_update_with_continuation_token() -> None:
    """Test that ChatResponseUpdate accepts and stores continuation_token."""
    from agent_framework_openai import OpenAIContinuationToken

    token = OpenAIContinuationToken(response_id="resp_456")
    update = ChatResponseUpdate(
        contents=[Content.from_text(text="chunk")],
        role="assistant",
        continuation_token=token,
    )
    assert update.continuation_token is not None
    assert _response_id_from_token(update.continuation_token) == "resp_456"


def test_agent_response_with_continuation_token() -> None:
    """Test that AgentResponse accepts and stores continuation_token."""
    from agent_framework import AgentResponse

    from agent_framework_openai import OpenAIContinuationToken

    token = OpenAIContinuationToken(response_id="resp_789")
    response = AgentResponse(
        messages=Message(role="assistant", contents=[Content.from_text(text="done")]),
        continuation_token=token,
    )
    assert response.continuation_token is not None
    assert _response_id_from_token(response.continuation_token) == "resp_789"


def test_agent_response_update_with_continuation_token() -> None:
    """Test that AgentResponseUpdate accepts and stores continuation_token."""
    from agent_framework import AgentResponseUpdate

    from agent_framework_openai import OpenAIContinuationToken

    token = OpenAIContinuationToken(response_id="resp_012")
    update = AgentResponseUpdate(
        contents=[Content.from_text(text="streaming")],
        role="assistant",
        continuation_token=token,
    )
    assert update.continuation_token is not None
    assert _response_id_from_token(update.continuation_token) == "resp_012"


def test_parse_response_from_openai_with_background_in_progress() -> None:
    """Test that _parse_response_from_openai sets continuation_token when status is in_progress."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "resp_bg_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "in_progress"

    mock_message = MagicMock()
    mock_message.type = "message"
    mock_message.content = []
    mock_response.output = [mock_message]

    options: dict[str, Any] = {"store": False}
    result = client._parse_response_from_openai(mock_response, options=options)

    assert result.continuation_token is not None
    assert _response_id_from_token(result.continuation_token) == "resp_bg_123"


def test_parse_response_from_openai_with_background_queued() -> None:
    """Test that _parse_response_from_openai sets continuation_token when status is queued."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "resp_bg_456"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "queued"

    mock_message = MagicMock()
    mock_message.type = "message"
    mock_message.content = []
    mock_response.output = [mock_message]

    options: dict[str, Any] = {"store": False}
    result = client._parse_response_from_openai(mock_response, options=options)

    assert result.continuation_token is not None
    assert _response_id_from_token(result.continuation_token) == "resp_bg_456"


def test_parse_response_from_openai_with_background_completed() -> None:
    """Test that _parse_response_from_openai does NOT set continuation_token when status is completed."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "resp_bg_789"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.status = "completed"

    mock_text_content = MagicMock()
    mock_text_content.type = "output_text"
    mock_text_content.text = "Final answer"
    mock_text_content.annotations = []
    mock_text_content.logprobs = None

    mock_message = MagicMock()
    mock_message.type = "message"
    mock_message.content = [mock_text_content]
    mock_response.output = [mock_message]

    options: dict[str, Any] = {"store": False}
    result = client._parse_response_from_openai(mock_response, options=options)

    assert result.continuation_token is None


def test_streaming_response_in_progress_sets_continuation_token() -> None:
    """Test that _parse_chunk_from_openai sets continuation_token for in_progress events."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.in_progress"
    mock_event.response = MagicMock()
    mock_event.response.id = "resp_stream_123"
    mock_event.response.conversation = MagicMock()
    mock_event.response.conversation.id = "conv_456"
    mock_event.response.status = "in_progress"

    update = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert update.continuation_token is not None
    assert _response_id_from_token(update.continuation_token) == "resp_stream_123"


def test_streaming_tokenless_intermediate_update_preserves_continuation_token() -> None:
    """Tokenless Responses API events should not erase an active background token."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    in_progress_event = MagicMock()
    in_progress_event.type = "response.in_progress"
    in_progress_event.response.id = "resp_stream_123"
    in_progress_event.response.conversation = None

    text_delta_event = MagicMock()
    text_delta_event.type = "response.output_text.delta"
    text_delta_event.delta = "working"
    text_delta_event.logprobs = None

    response = ChatResponse.from_updates([
        client._parse_chunk_from_openai(in_progress_event, options={}, function_call_ids={}),
        client._parse_chunk_from_openai(text_delta_event, options={}, function_call_ids={}),
    ])

    assert response.continuation_token is not None
    assert _response_id_from_token(response.continuation_token) == "resp_stream_123"


def test_streaming_error_event_raises_chat_client_exception() -> None:
    """Responses API error events should surface their provider details."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    error_event = ResponseErrorEvent(
        code="server_error",
        message="The response stream failed.",
        param="input",
        sequence_number=2,
        type="error",
    )

    with pytest.raises(ChatClientException) as exc_info:
        client._parse_chunk_from_openai(error_event, options={}, function_call_ids={})

    assert "OpenAI streaming error: server_error: The response stream failed. (parameter: input)" in str(exc_info.value)


@pytest.mark.parametrize("request_path", ["create", "structured", "resume"])
@pytest.mark.parametrize("code", ["server_error", "rate_limit_exceeded", None])
@pytest.mark.parametrize("error_param", ["input", None])
async def test_streaming_error_event_preserves_provider_details(
    request_path: str, code: str | None, error_param: str | None
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    error_event = ResponseErrorEvent(
        code=code,
        message="The response stream failed.",
        param=error_param,
        sequence_number=2,
        type="error",
    )
    events = _FakeAsyncEventStream([error_event])
    options: OpenAIChatOptions[Any] = {}
    if request_path == "structured":
        options["response_format"] = OutputStruct
        request_patch = patch.object(
            client.client.responses.with_raw_response,
            "create",
            new=AsyncMock(return_value=events),
        )
    else:
        method = "retrieve" if request_path == "resume" else "create"
        request_patch = patch.object(client.client.responses.with_raw_response, method, return_value=events)
        if request_path == "resume":
            options["continuation_token"] = {"response_id": "resp_stream_error"}

    with request_patch, pytest.raises(ChatClientException) as exc_info:
        stream = client._inner_get_response(
            messages=[Message(role="user", contents=["test"])], stream=True, options=options
        )
        assert isinstance(stream, ResponseStream)
        async for _ in stream:
            pytest.fail("An error event must not yield a response update.")

    cause = exc_info.value.__cause__
    assert isinstance(cause, RuntimeError)
    assert getattr(cause, "code", None) == code
    assert getattr(cause, "message", None) == error_event.message
    assert getattr(cause, "param", None) == error_param
    assert getattr(cause, "event", None) is error_event
    if request_path == "resume":
        assert "continuation_token" not in options


@pytest.mark.parametrize(
    "round_trip",
    [
        param(copy.copy, id="copy"),
        param(copy.deepcopy, id="deepcopy"),
        param(lambda value: pickle.loads(pickle.dumps(value)), id="pickle"),
    ],
)
@pytest.mark.parametrize("wrapped", [False, True], ids=["inner", "wrapper"])
def test_streaming_error_exception_round_trip_preserves_state(round_trip: Callable[[Any], Any], wrapped: bool) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    error_event = ResponseErrorEvent(
        code="server_error", message="boom", param="input", sequence_number=1, type="error"
    )
    with pytest.raises(ChatClientException) as exc_info:
        client._parse_chunk_from_openai(error_event, options={}, function_call_ids={})

    cause = exc_info.value.__cause__
    assert isinstance(cause, RuntimeError)
    cause.__dict__["trace_id"] = "trace-123"
    cause.add_note("provider stream failed")

    error = exc_info.value if wrapped else cause
    restored = round_trip(error)
    assert type(restored) is type(error)
    assert str(restored) == str(error)
    restored_cause = restored.args[1] if wrapped else restored
    assert type(restored_cause) is type(cause)
    assert restored_cause.args == cause.args
    assert getattr(restored_cause, "code", None) == error_event.code
    assert getattr(restored_cause, "message", None) == error_event.message
    assert getattr(restored_cause, "param", None) == error_event.param
    assert getattr(restored_cause, "event", None) == error_event
    assert restored_cause.__dict__["trace_id"] == "trace-123"
    assert restored_cause.__notes__ == ["provider stream failed"]


async def test_resumed_stream_error_clears_continuation_token() -> None:
    """A failed resumed stream should clear its caller-owned continuation token."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    in_progress_event = MagicMock()
    in_progress_event.type = "response.in_progress"
    in_progress_event.response.id = "resp_stream_error"
    in_progress_event.response.conversation = None
    error_event = ResponseErrorEvent(
        code="server_error",
        message="The response stream failed.",
        param=None,
        sequence_number=2,
        type="error",
    )
    retrieve = AsyncMock(return_value=_FakeAsyncEventStream([in_progress_event, error_event]))
    options: OpenAIChatOptions[None] = {"continuation_token": {"response_id": "resp_stream_error"}}
    updates: list[ChatResponseUpdate] = []

    with (
        patch.object(client.client.responses.with_raw_response, "retrieve", new=retrieve),
        pytest.raises(ChatClientException, match="OpenAI streaming error: server_error"),
    ):
        stream = client._inner_get_response(
            messages=[Message(role="user", contents=["resume"])],
            stream=True,
            options=options,
        )
        assert isinstance(stream, ResponseStream)
        async for update in stream:
            updates.append(update)

    assert len(updates) == 1
    assert updates[0].continuation_token == {"response_id": "resp_stream_error"}
    assert "continuation_token" not in options


def test_streaming_response_created_with_in_progress_status_sets_continuation_token() -> None:
    """Test that response.created with in_progress status sets continuation_token."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.created"
    mock_event.response = MagicMock()
    mock_event.response.id = "resp_created_123"
    mock_event.response.conversation = MagicMock()
    mock_event.response.conversation.id = "conv_789"
    mock_event.response.status = "in_progress"

    update = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert update.continuation_token is not None
    assert _response_id_from_token(update.continuation_token) == "resp_created_123"


@pytest.mark.parametrize("status", ["completed", "failed", "incomplete", "cancelled"])
def test_streaming_response_created_with_terminal_status_clears_continuation_token(status: str) -> None:
    """A terminal status embedded in response.created should terminate the operation."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    in_progress_event = MagicMock()
    in_progress_event.type = "response.in_progress"
    in_progress_event.response.id = "resp_created_terminal"
    in_progress_event.response.conversation = None

    created_event = MagicMock()
    created_event.type = "response.created"
    created_event.response.id = "resp_created_terminal"
    created_event.response.conversation = None
    created_event.response.status = status

    updates = [
        client._parse_chunk_from_openai(in_progress_event, options={}, function_call_ids={}),
        client._parse_chunk_from_openai(created_event, options={}, function_call_ids={}),
    ]

    assert _get_operation_state(updates[-1]) == "terminal"
    assert ChatResponse.from_updates(updates).continuation_token is None


async def test_resumed_stream_terminal_created_event_clears_continuation_token() -> None:
    """A terminal response.created event should clear the resumed stream token."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    created_event = MagicMock()
    created_event.type = "response.created"
    created_event.response.id = "resp_created_cancelled"
    created_event.response.conversation = None
    created_event.response.status = "cancelled"
    retrieve = AsyncMock(return_value=_FakeAsyncEventStream([created_event]))
    options: OpenAIChatOptions[None] = {"continuation_token": {"response_id": "resp_created_cancelled"}}

    with patch.object(client.client.responses.with_raw_response, "retrieve", new=retrieve):
        stream = client._inner_get_response(
            messages=[Message(role="user", contents=["resume"])],
            stream=True,
            options=options,
        )
        assert isinstance(stream, ResponseStream)
        response = await stream.get_final_response()

    assert response.continuation_token is None
    assert "continuation_token" not in options


def test_streaming_response_completed_no_continuation_token() -> None:
    """Test that response.completed does NOT set continuation_token."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.completed"
    mock_event.response = MagicMock()
    mock_event.response.id = "resp_done_123"
    mock_event.response.conversation = MagicMock()
    mock_event.response.conversation.id = "conv_done"
    mock_event.response.model = "test-model"
    mock_event.response.created_at = 1000000000.0
    mock_event.response.usage = None

    update = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert update.continuation_token is None


def test_streaming_response_completed_sets_created_at() -> None:
    """Test that response.completed sets created_at on the ChatResponseUpdate."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    chat_options: dict[str, Any] = {}
    function_call_ids: dict[int, tuple[str, str]] = {}

    mock_event = MagicMock()
    mock_event.type = "response.completed"
    mock_event.response = MagicMock()
    mock_event.response.id = "resp_created"
    mock_event.response.conversation = MagicMock()
    mock_event.response.conversation.id = "conv_created"
    mock_event.response.model = "test-model"
    mock_event.response.created_at = 1000000000.0
    mock_event.response.usage = None

    update = client._parse_chunk_from_openai(mock_event, chat_options, function_call_ids)

    assert update.created_at is not None
    assert update.created_at == "2001-09-09T01:46:40.000000Z"


@pytest.mark.parametrize(
    ("status", "incomplete_reason", "output_type", "expected_finish_reason"),
    [
        ("completed", None, None, "stop"),
        ("completed", None, "function_call", "tool_calls"),
        ("incomplete", "max_output_tokens", None, "length"),
        ("incomplete", "content_filter", None, "content_filter"),
        ("failed", None, None, None),
        ("incomplete", "other", None, None),
    ],
)
def test_get_finish_reason_from_openai_response(
    status: str,
    incomplete_reason: str | None,
    output_type: str | None,
    expected_finish_reason: str | None,
) -> None:
    """Test mapping Responses API terminal states to framework finish reasons."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    mock_response = MagicMock()
    mock_response.status = status
    mock_response.incomplete_details = MagicMock(reason=incomplete_reason) if incomplete_reason is not None else None
    mock_response.output = [MagicMock(type=output_type)] if output_type is not None else []

    finish_reason = client._get_finish_reason_from_openai_response(mock_response)

    assert finish_reason == expected_finish_reason


@pytest.mark.parametrize(
    ("content_filters", "output_type", "expected_finish_reason"),
    [
        ([{"blocked": True, "source_type": "completion"}], None, "content_filter"),
        ([{"blocked": True, "source_type": "prompt"}], None, "content_filter"),
        (
            [
                {"blocked": False, "source_type": "prompt"},
                {"blocked": True, "source_type": "completion"},
            ],
            None,
            "content_filter",
        ),
        (
            [
                {"blocked": False, "source_type": "prompt"},
                {"blocked": False, "source_type": "completion"},
            ],
            None,
            "stop",
        ),
        ([{"blocked": "true", "source_type": "completion"}], None, "stop"),
        ([{"blocked": True, "source_type": "completion"}], "function_call", "content_filter"),
    ],
)
def test_get_finish_reason_from_openai_response_uses_blocked_content_filters(
    content_filters: list[dict[str, Any]],
    output_type: str | None,
    expected_finish_reason: str,
) -> None:
    """Only explicit Azure blocks change a completed response's finish reason."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    mock_response = MagicMock()
    mock_response.status = "completed"
    mock_response.incomplete_details = None
    mock_response.output = [MagicMock(type=output_type)] if output_type is not None else []
    mock_response.model_extra = {"content_filters": content_filters}

    finish_reason = client._get_finish_reason_from_openai_response(mock_response)

    assert finish_reason == expected_finish_reason


def test_get_finish_reason_reads_azure_content_filters_from_sdk_model_extra() -> None:
    """The OpenAI SDK preserves Azure's undocumented response extension in model_extra."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    response = Response.model_validate(
        {
            "id": "resp_filtered",
            "object": "response",
            "created_at": 1,
            "model": "test-model",
            "status": "completed",
            "output": [],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "content_filters": [{"blocked": True, "source_type": "completion"}],
        }
    )

    assert client._get_finish_reason_from_openai_response(response) == "content_filter"


def test_get_finish_reason_reads_direct_azure_content_filters_attribute() -> None:
    """A direct extension attribute remains supported if the SDK exposes one."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    response = MagicMock()
    response.status = "completed"
    response.incomplete_details = None
    response.output = []
    response.content_filters = [{"blocked": True, "source_type": "completion"}]
    response.model_extra = None

    assert client._get_finish_reason_from_openai_response(response) == "content_filter"


@pytest.mark.parametrize(
    "model_extra",
    [
        None,
        {},
        {"content_filters": None},
        {"content_filters": "not-an-array"},
        {"content_filters": [None, "not-an-entry", {"blocked": 1}]},
    ],
)
def test_get_finish_reason_from_openai_response_ignores_missing_or_malformed_content_filters(
    model_extra: Any,
) -> None:
    """Missing or malformed provider metadata must not turn a normal stop into a block."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    mock_response = MagicMock()
    mock_response.status = "completed"
    mock_response.incomplete_details = None
    mock_response.output = []
    mock_response.model_extra = model_extra

    assert client._get_finish_reason_from_openai_response(mock_response) == "stop"


def test_parse_response_from_openai_sets_finish_reason() -> None:
    """Test that non-streaming Responses API completions include a finish reason."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.output = []
    mock_response.id = "resp_done"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.usage = None
    mock_response.status = "completed"
    mock_response.incomplete_details = None
    content_filters = [{"blocked": True, "source_type": "completion"}]
    mock_response.model_extra = {"content_filters": content_filters}

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore[arg-type]

    assert response.finish_reason == "content_filter"
    assert response.raw_representation is mock_response
    assert cast(Any, response.raw_representation).model_extra["content_filters"] == content_filters


@pytest.mark.parametrize(
    ("event_type", "status", "incomplete_reason", "output_type", "expected_finish_reason"),
    [
        ("response.completed", "completed", None, None, "stop"),
        ("response.completed", "completed", None, "function_call", "tool_calls"),
        ("response.incomplete", "incomplete", "max_output_tokens", None, "length"),
        ("response.incomplete", "incomplete", "content_filter", None, "content_filter"),
        ("response.failed", "failed", None, None, None),
    ],
)
def test_streaming_terminal_response_sets_finish_reason(
    event_type: str,
    status: str,
    incomplete_reason: str | None,
    output_type: str | None,
    expected_finish_reason: str | None,
) -> None:
    """Test that terminal Responses API events include the mapped finish reason."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    mock_event = MagicMock()
    mock_event.type = event_type
    mock_event.response.id = "resp_done"
    mock_event.response.conversation = None
    mock_event.response.model = "test-model"
    mock_event.response.created_at = 1000000000
    mock_event.response.usage = None
    mock_event.response.status = status
    mock_event.response.incomplete_details = (
        MagicMock(reason=incomplete_reason) if incomplete_reason is not None else None
    )
    mock_event.response.output = [MagicMock(type=output_type)] if output_type is not None else []

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    assert update.finish_reason == expected_finish_reason
    assert _get_operation_state(update) == "terminal"


def test_streaming_terminal_response_maps_azure_block_and_preserves_raw_event() -> None:
    """Azure content-filter blocks are surfaced at stream completion with the provider event intact."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    mock_event = MagicMock()
    mock_event.type = "response.completed"
    mock_event.response.id = "resp_filtered"
    mock_event.response.conversation = None
    mock_event.response.model = "test-model"
    mock_event.response.created_at = 1000000000
    mock_event.response.usage = None
    mock_event.response.status = "completed"
    mock_event.response.incomplete_details = None
    mock_event.response.output = []
    content_filters = [{"blocked": True, "source_type": "completion"}]
    mock_event.response.model_extra = {"content_filters": content_filters}

    update = client._parse_chunk_from_openai(mock_event, options={}, function_call_ids={})

    assert update.finish_reason == "content_filter"
    assert update.raw_representation is mock_event
    assert cast(Any, update.raw_representation).response.model_extra["content_filters"] == content_filters


@pytest.mark.parametrize(
    ("event_type", "status", "incomplete_reason"),
    [
        ("response.failed", "failed", None),
        ("response.incomplete", "incomplete", "other"),
    ],
)
def test_streaming_terminal_response_clears_aggregated_continuation_token(
    event_type: str,
    status: str,
    incomplete_reason: str | None,
) -> None:
    """Terminal Responses API events should clear an earlier continuation token."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    in_progress_event = MagicMock()
    in_progress_event.type = "response.in_progress"
    in_progress_event.response.id = "resp_terminal"
    in_progress_event.response.conversation = None

    terminal_event = MagicMock()
    terminal_event.type = event_type
    terminal_event.response.id = "resp_terminal"
    terminal_event.response.conversation = None
    terminal_event.response.model = "test-model"
    terminal_event.response.created_at = 1000000000
    terminal_event.response.usage = None
    terminal_event.response.status = status
    terminal_event.response.incomplete_details = (
        MagicMock(reason=incomplete_reason) if incomplete_reason is not None else None
    )
    terminal_event.response.output = []

    response = ChatResponse.from_updates([
        client._parse_chunk_from_openai(in_progress_event, options={}, function_call_ids={}),
        client._parse_chunk_from_openai(terminal_event, options={}, function_call_ids={}),
    ])

    assert response.continuation_token is None


def test_map_chat_to_agent_update_preserves_continuation_token() -> None:
    """Test that map_chat_to_agent_update propagates continuation_token."""
    from agent_framework._types import map_chat_to_agent_update

    token = cast(Any, {"response_id": "resp_map_123"})
    chat_update = ChatResponseUpdate(
        contents=[Content.from_text(text="chunk")],
        role="assistant",
        response_id="resp_map_123",
        continuation_token=token,
    )

    agent_update = map_chat_to_agent_update(chat_update, agent_name="test-agent")

    assert agent_update.continuation_token is not None
    assert _response_id_from_token(agent_update.continuation_token) == "resp_map_123"


def _completed_response_event(response_id: str, output_type: str) -> MagicMock:
    event = MagicMock()
    event.type = "response.completed"
    event.response.id = response_id
    event.response.conversation = None
    event.response.model = "test-model"
    event.response.created_at = 1_700_000_000
    event.response.usage = None
    event.response.status = "completed"
    event.response.incomplete_details = None
    event.response.output = [MagicMock(type=output_type)]
    return event


async def test_streaming_resume_with_tools_runs_the_tool_once() -> None:
    """Resuming a background stream must not re-retrieve it on every tool-loop iteration.

    Streaming twin of #5394: the non-streaming path drops ``continuation_token`` from the
    options once the background response completes; without that, the next iteration
    retrieves the same response again and runs its tool calls again.
    """
    executions: list[str] = []

    @tool(approval_mode="never_require")
    def send_email(to: str) -> str:
        """Send an email."""
        executions.append(to)
        return "sent"

    function_call_added = MagicMock()
    function_call_added.type = "response.output_item.added"
    function_call_added.output_index = 0
    function_call_added.item.type = "function_call"
    function_call_added.item.call_id = "call_1"
    function_call_added.item.name = "send_email"
    arguments_delta = MagicMock()
    arguments_delta.type = "response.function_call_arguments.delta"
    arguments_delta.output_index = 0
    arguments_delta.item_id = "fc_1"
    arguments_delta.delta = '{"to": "bob"}'
    text_delta = MagicMock()
    text_delta.type = "response.output_text.delta"
    text_delta.delta = "Email sent."
    text_delta.logprobs = None

    retrieve = AsyncMock(
        side_effect=lambda *args, **kwargs: _FakeAsyncEventStream([
            function_call_added,
            arguments_delta,
            _completed_response_event("resp_bg", "function_call"),
        ])
    )
    create = AsyncMock(
        side_effect=lambda *args, **kwargs: _FakeAsyncEventStream([
            text_delta,
            _completed_response_event("resp_next", "message"),
        ])
    )

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    client.function_invocation_configuration["max_iterations"] = 4
    options: OpenAIChatOptions[None] = {"continuation_token": {"response_id": "resp_bg"}, "tools": [send_email]}
    with (
        patch.object(client.client.responses.with_raw_response, "retrieve", new=retrieve),
        patch.object(client.client.responses.with_raw_response, "create", new=create),
    ):
        stream = client.get_response([Message(role="user", contents=["email bob"])], stream=True, options=options)
        async for _ in stream:
            pass
        final = await stream.get_final_response()

    assert executions == ["bob"]
    assert retrieve.await_count == 1
    assert create.await_count == 1
    assert create.await_args is not None
    assert create.await_args.kwargs.get("previous_response_id") == "resp_bg"
    assert final.text == "Email sent."


@pytest.mark.parametrize("stream", [False, True])
async def test_fides_rejects_background_resume_without_authoritative_state(stream: bool) -> None:
    """A background-response token is service continuation authority, not a fresh request."""
    executions: list[str] = []

    @tool(approval_mode="never_require")
    def blocked_tool(value: str) -> str:
        executions.append(value)
        return "unexpected"

    retrieve = AsyncMock()
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    agent = Agent(client=client, tools=[blocked_tool], context_providers=[SecureAgentConfig()])
    session = agent.create_session()
    options: OpenAIChatOptions[None] = {"continuation_token": {"response_id": "resp_bg"}}

    with (
        patch.object(client.client.responses.with_raw_response, "retrieve", new=retrieve),
        pytest.raises(RuntimeError, match="authoritative FIDES context label"),
    ):
        if stream:
            await agent.run("Resume", session=session, stream=True, options=options).get_final_response()
        else:
            await agent.run("Resume", session=session, options=options)

    assert retrieve.await_count == 0
    assert executions == []


@pytest.mark.parametrize("stream", [False, True])
async def test_resume_with_tools_runs_the_tool_once_when_middleware_replaces_options(
    stream: bool,
    terminal_response_factory: Callable[[str, str, str, str | None, str, list[dict[str, Any]] | None], MagicMock],
) -> None:
    """Chat middleware may replace the options for the service call; the tool loop must still drop the token."""
    from agent_framework import ChatContext, ChatMiddleware

    class ReplaceOptions(ChatMiddleware):
        async def process(self, context: ChatContext, call_next: Any) -> None:
            context.options = dict(context.options or {})
            await call_next()

    executions: list[str] = []

    @tool(approval_mode="never_require")
    def send_email(to: str) -> str:
        """Send an email."""
        executions.append(to)
        return "sent"

    function_call_added = MagicMock()
    function_call_added.type = "response.output_item.added"
    function_call_added.output_index = 0
    function_call_added.item.type = "function_call"
    function_call_added.item.call_id = "call_1"
    function_call_added.item.name = "send_email"
    arguments_delta = MagicMock()
    arguments_delta.type = "response.function_call_arguments.delta"
    arguments_delta.output_index = 0
    arguments_delta.item_id = "fc_1"
    arguments_delta.delta = '{"to": "bob"}'
    text_delta = MagicMock()
    text_delta.type = "response.output_text.delta"
    text_delta.delta = "Email sent."
    text_delta.logprobs = None

    if stream:
        retrieve = AsyncMock(
            side_effect=lambda *args, **kwargs: _FakeAsyncEventStream([
                function_call_added,
                arguments_delta,
                _completed_response_event("resp_bg", "function_call"),
            ])
        )
        create = AsyncMock(
            side_effect=lambda *args, **kwargs: _FakeAsyncEventStream([
                text_delta,
                _completed_response_event("resp_next", "message"),
            ])
        )
    else:
        retrieve = AsyncMock(
            side_effect=lambda *args, **kwargs: terminal_response_factory(
                "resp_bg", "function_call", "completed", None, "completed", None
            )
        )
        create = AsyncMock(
            side_effect=lambda *args, **kwargs: terminal_response_factory(
                "resp_next", "message", "completed", None, "completed", None
            )
        )

    client = OpenAIChatClient(model="test-model", api_key="test-key", middleware=[ReplaceOptions()])
    client.function_invocation_configuration["max_iterations"] = 4
    options: OpenAIChatOptions[None] = {"continuation_token": {"response_id": "resp_bg"}, "tools": [send_email]}
    with (
        patch.object(client.client.responses.with_raw_response, "retrieve", new=retrieve),
        patch.object(client.client.responses.with_raw_response, "create", new=create),
    ):
        messages = [Message(role="user", contents=["email bob"])]
        if stream:
            response_stream = client.get_response(messages, stream=True, options=options)
            async for _ in response_stream:
                pass
            final = await response_stream.get_final_response()
        else:
            final = await client.get_response(messages, options=options)

    assert executions == ["bob"]
    assert retrieve.await_count == 1
    assert create.await_count == 1
    assert final.text == "Email sent."


async def test_streaming_resume_drops_continuation_token_before_the_terminal_update() -> None:
    """A consumer that stops at the terminal update must not leave the token in its options."""
    retrieve = AsyncMock(
        side_effect=lambda *args, **kwargs: _FakeAsyncEventStream([_completed_response_event("resp_bg", "message")])
    )

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    # The tool loop hands its own options dict to _inner_get_response and reuses it.
    options: dict[str, Any] = {"continuation_token": {"response_id": "resp_bg"}}
    with patch.object(client.client.responses.with_raw_response, "retrieve", new=retrieve):
        stream = _as_chat_response_stream(
            client._inner_get_response(messages=[Message(role="user", contents=["hi"])], options=options, stream=True)
        )
        async for _ in stream:
            break

    assert "continuation_token" not in options


async def test_prepare_options_excludes_continuation_token() -> None:
    """Test that _prepare_options does not pass continuation_token to OpenAI API."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [Message(role="user", contents=[Content.from_text(text="Hello")])]
    options: dict[str, Any] = {
        "model": "test-model",
        "continuation_token": {"response_id": "resp_123"},
        "background": True,
    }

    run_options = await client._prepare_options(messages, options)

    assert "continuation_token" not in run_options
    assert "background" in run_options
    assert run_options["background"] is True


async def test_prepare_options_allowed_tools() -> None:
    """Test that _prepare_options converts allowed_tools to OpenAI API format."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    @tool
    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return f"Sunny in {city}"

    @tool
    def search_docs(query: str) -> str:
        """Search documentation."""
        return f"Results for {query}"

    messages = [Message(role="user", contents=[Content.from_text(text="Hello")])]
    options: dict[str, Any] = {
        "model": "test-model",
        "tools": [get_weather, search_docs],
        "tool_choice": {"mode": "auto", "allowed_tools": ["get_weather"]},
    }

    run_options = await client._prepare_options(messages, options)

    assert run_options["tool_choice"] == {
        "type": "allowed_tools",
        "mode": "auto",
        "tools": [{"type": "function", "name": "get_weather"}],
    }


async def test_prepare_options_allowed_tools_multiple() -> None:
    """Test that _prepare_options converts multiple allowed_tools correctly."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    @tool
    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return f"Sunny in {city}"

    @tool
    def search_docs(query: str) -> str:
        """Search documentation."""
        return f"Results for {query}"

    messages = [Message(role="user", contents=[Content.from_text(text="Hello")])]
    options: dict[str, Any] = {
        "model": "test-model",
        "tools": [get_weather, search_docs],
        "tool_choice": {"mode": "auto", "allowed_tools": ["get_weather", "search_docs"]},
    }

    run_options = await client._prepare_options(messages, options)

    assert run_options["tool_choice"] == {
        "type": "allowed_tools",
        "mode": "auto",
        "tools": [
            {"type": "function", "name": "get_weather"},
            {"type": "function", "name": "search_docs"},
        ],
    }


async def test_prepare_options_auto_without_allowed_tools() -> None:
    """Test that auto mode without allowed_tools still returns plain 'auto' string."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    @tool
    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return f"Sunny in {city}"

    messages = [Message(role="user", contents=[Content.from_text(text="Hello")])]
    options: dict[str, Any] = {
        "model": "test-model",
        "tools": [get_weather],
        "tool_choice": {"mode": "auto"},
    }

    run_options = await client._prepare_options(messages, options)

    assert run_options["tool_choice"] == "auto"


async def test_prepare_options_allowed_tools_required() -> None:
    """Test that _prepare_options converts allowed_tools with required mode to OpenAI API format."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    @tool
    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return f"Sunny in {city}"

    @tool
    def search_docs(query: str) -> str:
        """Search documentation."""
        return f"Results for {query}"

    messages = [Message(role="user", contents=[Content.from_text(text="Hello")])]
    options: dict[str, Any] = {
        "model": "test-model",
        "tools": [get_weather, search_docs],
        "tool_choice": {"mode": "required", "allowed_tools": ["search_docs"]},
    }

    run_options = await client._prepare_options(messages, options)

    assert run_options["tool_choice"] == {
        "type": "allowed_tools",
        "mode": "required",
        "tools": [{"type": "function", "name": "search_docs"}],
    }


async def test_prepare_options_allowed_tools_required_multiple() -> None:
    """Test that _prepare_options converts multiple allowed_tools with required mode correctly."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    @tool
    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return f"Sunny in {city}"

    @tool
    def search_docs(query: str) -> str:
        """Search documentation."""
        return f"Results for {query}"

    messages = [Message(role="user", contents=[Content.from_text(text="Hello")])]
    options: dict[str, Any] = {
        "model": "test-model",
        "tools": [get_weather, search_docs],
        "tool_choice": {"mode": "required", "allowed_tools": ["get_weather", "search_docs"]},
    }

    run_options = await client._prepare_options(messages, options)

    assert run_options["tool_choice"] == {
        "type": "allowed_tools",
        "mode": "required",
        "tools": [
            {"type": "function", "name": "get_weather"},
            {"type": "function", "name": "search_docs"},
        ],
    }


async def test_prepare_options_required_without_allowed_tools() -> None:
    """Test that required mode without allowed_tools still returns plain 'required' string."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    @tool
    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return f"Sunny in {city}"

    messages = [Message(role="user", contents=[Content.from_text(text="Hello")])]
    options: dict[str, Any] = {
        "model": "test-model",
        "tools": [get_weather],
        "tool_choice": {"mode": "required"},
    }

    run_options = await client._prepare_options(messages, options)

    assert run_options["tool_choice"] == "required"


# endregion


# region Function Call Fidelity Tests


def test_parse_response_from_openai_function_call_includes_status() -> None:
    """Test _parse_response_from_openai includes status in function call additional_properties."""
    from openai.types.responses import ResponseFunctionToolCall

    client = OpenAIChatClient(model="test-model", api_key="test-key")

    # Create a real ResponseFunctionToolCall object
    mock_function_call_item = ResponseFunctionToolCall(
        type="function_call",
        call_id="call_123",
        name="get_weather",
        arguments='{"location": "Seattle"}',
        id="fc_456",
        status="completed",
    )

    mock_response = MagicMock()
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.usage = None
    mock_response.id = "test-id"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.output = [mock_function_call_item]

    response = client._parse_response_from_openai(mock_response, options={})  # type: ignore

    assert len(response.messages[0].contents) == 1
    function_call = response.messages[0].contents[0]
    assert function_call.type == "function_call"
    assert function_call.call_id == "call_123"
    assert function_call.name == "get_weather"
    assert function_call.arguments == '{"location": "Seattle"}'
    # Verify status is included in additional_properties
    assert function_call.additional_properties is not None
    assert function_call.additional_properties.get("status") == "completed"
    assert function_call.additional_properties.get("fc_id") == "fc_456"
    # Verify raw_representation is preserved
    assert function_call.raw_representation is mock_function_call_item


async def test_prepare_messages_for_openai_does_not_replay_fc_id_when_loaded_from_history() -> None:
    """Loaded history must not replay provider-ephemeral Responses function call IDs."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    provider = InMemoryHistoryProvider()

    session = AgentSession(session_id="thread-1")
    session.state[provider.source_id] = {
        "messages": [
            Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_1",
                        name="search_hotels",
                        arguments='{"city": "Paris"}',
                        additional_properties={"fc_id": "fc_provider123", "status": "completed"},
                    ),
                ],
            ),
            Message(
                role="tool",
                contents=[
                    Content.from_function_result(
                        call_id="call_1",
                        result="Found 3 hotels in Paris",
                    ),
                ],
            ),
        ]
    }

    next_turn_input = Message(role="user", contents=[Content.from_text(text="Book the cheapest one")])

    live_result = client._prepare_messages_for_openai(
        [*session.state[provider.source_id]["messages"], next_turn_input],
        request_uses_service_side_storage=False,
    )
    live_function_call = next(item for item in live_result if item.get("type") == "function_call")
    assert live_function_call["id"] == "fc_provider123"

    context = SessionContext(session_id=session.session_id, input_messages=[next_turn_input])
    await provider.before_run(
        agent=cast(Any, None),
        session=session,
        context=context,
        state=session.state.setdefault(provider.source_id, {}),
    )  # type: ignore[arg-type]

    loaded_result = client._prepare_messages_for_openai(
        context.get_messages(sources={provider.source_id}, include_input=True),
        request_uses_service_side_storage=False,
    )
    loaded_function_call = next(item for item in loaded_result if item.get("type") == "function_call")
    assert loaded_function_call["id"] == "fc_call_1"

    stored_function_call = session.state[provider.source_id]["messages"][0].contents[0]
    assert stored_function_call.additional_properties is not None
    assert stored_function_call.additional_properties.get("fc_id") == "fc_provider123"

    restored = AgentSession.from_dict(json.loads(json.dumps(session.to_dict())))
    restored_context = SessionContext(session_id=restored.session_id, input_messages=[next_turn_input])
    await provider.before_run(
        agent=cast(Any, None),
        session=restored,
        context=restored_context,
        state=restored.state.setdefault(provider.source_id, {}),
    )  # type: ignore[arg-type]

    restored_result = client._prepare_messages_for_openai(
        restored_context.get_messages(sources={provider.source_id}, include_input=True),
        request_uses_service_side_storage=False,
    )
    restored_function_call = next(item for item in restored_result if item.get("type") == "function_call")
    assert restored_function_call["id"] == "fc_call_1"


def test_prepare_messages_for_openai_keeps_live_fc_id_separate_from_replayed_history() -> None:
    """Replayed history must not borrow a live Responses function call ID with the same call_id."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    history_message = Message(
        role="assistant",
        contents=[
            Content.from_function_call(
                call_id="call_1",
                name="search_hotels",
                arguments='{"city": "Paris"}',
                additional_properties={"fc_id": "fc_history123"},
            )
        ],
        additional_properties={"_attribution": {"source_id": "history", "source_type": "InMemoryHistoryProvider"}},
    )
    live_message = Message(
        role="assistant",
        contents=[
            Content.from_function_call(
                call_id="call_1",
                name="search_hotels",
                arguments='{"city": "London"}',
                additional_properties={"fc_id": "fc_live123"},
            )
        ],
    )

    result = client._prepare_messages_for_openai(
        [history_message, live_message], request_uses_service_side_storage=False
    )

    function_calls = [item for item in result if item.get("type") == "function_call"]
    assert [item["id"] for item in function_calls] == ["fc_call_1", "fc_live123"]


def test_prepare_messages_for_openai_filters_empty_fc_id() -> None:
    """Test _prepare_messages_for_openai correctly filters empty fc_id values from call_id_to_id mapping."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(role="user", contents=[Content.from_text(text="check hotels")]),
        Message(
            role="assistant",
            contents=[
                # Function call with empty fc_id - should NOT be added to call_id_to_id
                Content.from_function_call(
                    call_id="call_empty",
                    name="search_hotels",
                    arguments='{"city": "Paris"}',
                    additional_properties={"fc_id": ""},  # Empty string
                ),
            ],
        ),
        Message(
            role="assistant",
            contents=[
                # Function call with valid fc_id - SHOULD be added to call_id_to_id
                Content.from_function_call(
                    call_id="call_valid",
                    name="search_flights",
                    arguments='{"from": "NYC"}',
                    additional_properties={"fc_id": "fc_valid123"},
                ),
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    # Find the function_call items in the result
    fc_items = [item for item in result if item.get("type") == "function_call"]
    assert len(fc_items) == 2

    # The empty fc_id should result in an auto-generated id (starts with fc_)
    empty_fc_item = next(item for item in fc_items if item.get("call_id") == "call_empty")
    assert empty_fc_item["id"].startswith("fc_")
    assert empty_fc_item["id"] != ""

    # The valid fc_id should be preserved
    valid_fc_item = next(item for item in fc_items if item.get("call_id") == "call_valid")
    assert valid_fc_item["id"] == "fc_valid123"


def test_prepare_messages_for_openai_filters_none_fc_id() -> None:
    """Test _prepare_messages_for_openai correctly filters None fc_id values."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                # Function call with None fc_id value
                Content.from_function_call(
                    call_id="call_none",
                    name="get_info",
                    arguments="{}",
                    additional_properties={"fc_id": None},  # None value
                ),
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    # Find the function_call item
    fc_items = [item for item in result if item.get("type") == "function_call"]
    assert len(fc_items) == 1

    # The None fc_id should result in an auto-generated id
    fc_item = fc_items[0]
    assert fc_item["id"].startswith("fc_")


# region: hosted MCP round-trip (issue #5546)


def test_prepare_messages_for_openai_serializes_mcp_server_tool_call_as_mcp_call_input_item() -> None:
    """A Message containing only an mcp_server_tool_call Content should produce
    a top-level mcp_call input item, not be silently dropped (which today's
    _prepare_content_for_openai default branch does).
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_mcp_server_tool_call(
                    call_id="mcp_abc123",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q": "cats"}',
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    mcp_items = [item for item in result if isinstance(item, dict) and item.get("type") == "mcp_call"]
    assert len(mcp_items) == 1, f"expected exactly one mcp_call item; got result={result}"
    item = mcp_items[0]
    assert item["id"] == "mcp_abc123"
    assert item["server_label"] == "api_specs"
    assert item["name"] == "search"
    assert item["arguments"] == '{"q": "cats"}'
    assert "output" not in item or item["output"] is None


@pytest.mark.parametrize(
    ("additional_properties", "raw_representation", "expected"),
    [
        ({"approval_request_id": "mcpr_native"}, None, "mcpr_native"),
        (None, MagicMock(approval_request_id="mcpr_raw"), "mcpr_raw"),
        (None, {"approval_request_id": "mcpr_raw_dict"}, "mcpr_raw_dict"),
        (None, None, None),
    ],
)
def test_prepare_messages_for_openai_serializes_mcp_call_approval_request_id(
    additional_properties: dict[str, Any] | None, raw_representation: Any, expected: str | None
) -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_mcp_server_tool_call(
                    call_id="mcp_abc123",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q": "cats"}',
                    additional_properties=additional_properties,
                    raw_representation=raw_representation,
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    [item] = [item for item in result if isinstance(item, dict) and item.get("type") == "mcp_call"]
    assert item.get("approval_request_id") == expected


def test_prepare_messages_for_openai_coalesces_mcp_call_and_result_into_single_item() -> None:
    """An mcp_server_tool_call followed by an mcp_server_tool_result with the
    same call_id (in same or separate Messages) must produce ONE mcp_call
    input item carrying both arguments and output. Two items would let the
    Responses API see an orphaned output and reject the request.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_mcp_server_tool_call(
                    call_id="mcp_abc123",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q": "cats"}',
                )
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_mcp_server_tool_result(
                    call_id="mcp_abc123",
                    output=[Content.from_text(text="found 10 cats")],
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    mcp_items = [item for item in result if isinstance(item, dict) and item.get("type") == "mcp_call"]
    assert len(mcp_items) == 1, f"expected one coalesced mcp_call item carrying both arguments and output; got {result}"
    item = mcp_items[0]
    assert item["id"] == "mcp_abc123"
    assert item["arguments"] == '{"q": "cats"}'
    assert item.get("output") == "found 10 cats"

    # And no orphaned function_call_output should appear anywhere in the input.
    fco_items = [item for item in result if isinstance(item, dict) and item.get("type") == "function_call_output"]
    assert fco_items == [], f"unexpected orphan function_call_output items: {fco_items}"


def test_prepare_messages_for_openai_replays_completed_reasoning_bound_mcp_call() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_abc123",
                    text="Need the MCP server.",
                    protected_data="encrypted-reasoning",
                ),
                Content.from_mcp_server_tool_call(
                    call_id="mcp_abc123",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q": "cats"}',
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_mcp_server_tool_result(
                    call_id="mcp_abc123",
                    output=[Content.from_text(text="found 10 cats")],
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    assert result == [
        {
            "type": "reasoning",
            "id": "rs_abc123",
            "summary": [{"type": "summary_text", "text": "Need the MCP server."}],
            "encrypted_content": "encrypted-reasoning",
        },
        {
            "type": "mcp_call",
            "id": "mcp_abc123",
            "server_label": "api_specs",
            "name": "search",
            "arguments": '{"q": "cats"}',
            "output": "found 10 cats",
        },
    ]


def test_prepare_messages_for_openai_replays_active_mcp_call_across_reasoning_messages() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_abc123",
                    text="Need a tool call.",
                    protected_data="encrypted-reasoning",
                )
            ],
        ),
        Message(
            role="assistant",
            contents=[
                Content.from_mcp_server_tool_call(
                    call_id="mcp_abc123",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q": "cats"}',
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    assert [item["type"] for item in result] == ["reasoning", "mcp_call"]
    assert result[1]["id"] == "mcp_abc123"
    assert "output" not in result[1]


def test_prepare_messages_for_openai_replays_all_mcp_calls_for_one_reasoning_item() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_abc123",
                    text="Search both indexes.",
                    protected_data="encrypted-reasoning",
                ),
                Content.from_mcp_server_tool_call(
                    call_id="mcp_dogs",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q": "dogs"}',
                ),
                Content.from_mcp_server_tool_call(
                    call_id="mcp_cats",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q": "cats"}',
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_mcp_server_tool_result(
                    call_id="mcp_dogs",
                    output=[Content.from_text(text="found 5 dogs")],
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    mcp_items = [item for item in result if isinstance(item, dict) and item.get("type") == "mcp_call"]
    assert [item["id"] for item in mcp_items] == ["mcp_dogs", "mcp_cats"]
    assert mcp_items[0]["output"] == "found 5 dogs"
    assert "output" not in mcp_items[1]


def test_prepare_messages_for_openai_drops_orphan_mcp_server_tool_result() -> None:
    """When an mcp_server_tool_result has no matching mcp_server_tool_call in
    the message list, it must be dropped, NOT serialized as a
    function_call_output. An orphan function_call_output is what triggers the
    Responses API 400 reported in #5546.
    """
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="tool",
            contents=[
                Content.from_mcp_server_tool_result(
                    call_id="mcp_orphan_id",
                    output=[Content.from_text(text="dangling output")],
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    fco_items = [item for item in result if isinstance(item, dict) and item.get("type") == "function_call_output"]
    assert fco_items == [], f"orphan mcp_server_tool_result must not serialize as function_call_output; got {fco_items}"
    mcp_items = [item for item in result if isinstance(item, dict) and item.get("type") == "mcp_call"]
    assert mcp_items == [], f"orphan mcp_server_tool_result must not synthesize a stand-alone mcp_call; got {mcp_items}"


def test_stringify_mcp_output_extracts_text_from_dict_entries() -> None:
    """A list of dicts in the canonical MCP text-content shape
    (`{"type": "text", "text": "..."}`, e.g. from raw-JSON-decoded MCP
    responses) must unwrap to plain text rather than Python `repr`.
    """
    result = OpenAIChatClient._stringify_mcp_output([{"type": "text", "text": "found 10 cats"}])
    assert result == "found 10 cats"


def test_stringify_mcp_output_falls_back_to_json_for_non_text_dict_entries() -> None:
    """Dict entries that are not in the canonical text-content shape must
    serialize as JSON, not Python `repr`. Python `repr` for a dict uses
    single quotes and would not round-trip through any JSON-aware consumer.
    """
    result = OpenAIChatClient._stringify_mcp_output([{"type": "image", "url": "https://example.com/x"}])
    # Valid JSON: starts with `{`, contains the keys, no Python-repr single quotes.
    assert result.startswith("{")
    assert '"url"' in result
    assert "'" not in result


# endregion


# region: strip server-issued item IDs under storage (issue #3295)


def _strip_rule_messages() -> list[Message]:
    return [
        Message(role="user", contents=[Content.from_text(text="search hotels in Paris")]),
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(
                    call_id="call_1",
                    name="search_hotels",
                    arguments='{"city": "Paris"}',
                    additional_properties={"fc_id": "fc_server_issued"},
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_1", result="Found 3 hotels in Paris")],
        ),
    ]


def test_prepare_messages_strips_function_call_under_storage() -> None:
    """Regression for #3295: when previous_response_id / conversation_id is in flight, the chat
    client must not re-send server-issued function_call items inline. The server already has them
    via the prior response and rejects duplicates with 'Duplicate item found with id fc_...'.
    The function_result keeps its call_id so the server can pair result-to-call."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    result = client._prepare_messages_for_openai(_strip_rule_messages(), request_uses_service_side_storage=True)

    types = [item.get("type") for item in result]
    assert "function_call" not in types
    assert "function_call_output" in types
    output_item = next(item for item in result if item.get("type") == "function_call_output")
    assert output_item["call_id"] == "call_1"


def test_prepare_messages_keeps_function_call_without_storage() -> None:
    """Without storage there is no previous_response_id, so inline function_call items are the
    only source of truth for the server. Behavior is byte-identical to pre-#3295."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    result = client._prepare_messages_for_openai(_strip_rule_messages(), request_uses_service_side_storage=False)

    types = [item.get("type") for item in result]
    assert "function_call" in types
    assert "function_call_output" in types
    fc_item = next(item for item in result if item.get("type") == "function_call")
    assert fc_item["call_id"] == "call_1"
    assert fc_item["id"] == "fc_server_issued"
    output_item = next(item for item in result if item.get("type") == "function_call_output")
    assert output_item["call_id"] == "call_1"


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "rejected"])
def test_prepare_messages_strips_approval_request_but_keeps_response_under_storage(approved: bool) -> None:
    """Stored requests are not replayed, but the new approval decision must reach the service."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    function_call = Content.from_function_call(
        call_id="mcp_1",
        name="sensitive_action",
        arguments='{"action": "delete"}',
        additional_properties={"server_label": "hosted_server"},
    )
    approval_request = Content.from_function_approval_request(
        id="approval_req_1",
        function_call=function_call,
    )
    approval_response = Content.from_function_approval_response(
        approved=approved,
        id="approval_req_1",
        function_call=function_call,
    )
    messages = [
        Message(role="assistant", contents=[approval_request]),
        Message(role="user", contents=[approval_response]),
    ]

    storage_on = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=True)
    storage_on_types = [item.get("type") for item in storage_on]
    assert "mcp_approval_request" not in storage_on_types
    assert storage_on_types == ["mcp_approval_response"]
    assert storage_on[0]["approval_request_id"] == "approval_req_1"
    assert storage_on[0]["approve"] is approved

    storage_off = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)
    storage_off_types = [item.get("type") for item in storage_off]
    assert "mcp_approval_request" in storage_off_types
    assert "mcp_approval_response" in storage_off_types


@pytest.mark.parametrize("request_uses_service_side_storage", [True, False], ids=["storage", "stateless"])
def test_prepare_messages_drops_local_approval_controls(
    request_uses_service_side_storage: bool,
) -> None:
    """Local approvals are resolved in-process and must not be emitted as MCP items."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    function_call = Content.from_function_call(
        call_id="local_1",
        name="ask_user",
        arguments="{}",
    )
    approval_request = Content.from_function_approval_request(
        id="local_approval_1",
        function_call=function_call,
    )
    approval_response = Content.from_function_approval_response(
        approved=True,
        id="local_approval_1",
        function_call=function_call,
    )

    prepared = client._prepare_messages_for_openai(
        [
            Message(role="assistant", contents=[approval_request]),
            Message(role="user", contents=[approval_response]),
        ],
        request_uses_service_side_storage=request_uses_service_side_storage,
    )

    assert prepared == []


def test_stateless_history_preserves_pending_hosted_approval_request_until_response() -> None:
    client = OpenAIChatClient(model="test-model", api_key="test-key")
    function_call = Content.from_function_call(
        call_id="mcp_pending",
        name="sensitive_action",
        arguments='{"action": "delete"}',
        additional_properties={"server_label": "hosted_server"},
    )
    approval_request = Content.from_function_approval_request(
        id="approval_pending",
        function_call=function_call,
    )
    approval_response = approval_request.to_function_approval_response(approved=True)

    pending_history = _filter_approval_control_messages([Message(role="assistant", contents=[approval_request])])
    pending_items = client._prepare_messages_for_openai(
        pending_history,
        request_uses_service_side_storage=False,
    )
    assert [item.get("type") for item in pending_items] == ["mcp_approval_request"]

    resolved_history = _filter_approval_control_messages([
        Message(role="assistant", contents=[approval_request]),
        Message(role="user", contents=[approval_response]),
    ])
    resolved_items = client._prepare_messages_for_openai(
        resolved_history,
        request_uses_service_side_storage=False,
    )
    assert resolved_items == []


def test_prepare_messages_keeps_local_shell_output_under_storage() -> None:
    """Locally generated shell output must reach the provider in every continuation mode."""
    from agent_framework_openai._chat_client import (
        OPENAI_LOCAL_SHELL_CALL_ITEM_ID_KEY,
        OPENAI_SHELL_OUTPUT_TYPE_KEY,
        OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL,
    )

    client = OpenAIChatClient(model="test-model", api_key="test-key")
    shell_result = Content.from_function_result(
        call_id="shell_1",
        result="ok",
        additional_properties={
            OPENAI_SHELL_OUTPUT_TYPE_KEY: OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL,
            OPENAI_LOCAL_SHELL_CALL_ITEM_ID_KEY: "lsh_server_issued",
        },
    )
    plain_result = Content.from_function_result(call_id="plain_1", result="plain")
    message = Message(role="tool", contents=[shell_result, plain_result])

    expected_shell_output = {
        "id": "lsh_server_issued",
        "type": OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL,
        "output": '{"stdout": "ok", "exit_code": 0}',
    }
    for request_uses_service_side_storage in (True, False):
        prepared = client._prepare_message_for_openai(
            message,
            request_uses_service_side_storage=request_uses_service_side_storage,
        )
        assert expected_shell_output in prepared
        assert any(item.get("type") == "function_call_output" for item in prepared)


def test_prepare_messages_strips_mcp_items_under_storage() -> None:
    """Hosted-MCP tool call items carry server-issued IDs (the call_id surfaces as `id` on the
    wire mcp_call item), so they must be stripped under storage. The orphan mcp_server_tool_result
    is then dropped by the existing coalesce logic (#5581). Without storage, the call/result pair
    coalesces normally into a single mcp_call wire item (#3295)."""
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_mcp_server_tool_call(
                    call_id="mcp_abc123",
                    tool_name="search",
                    server_name="api_specs",
                    arguments='{"q": "cats"}',
                )
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_mcp_server_tool_result(
                    call_id="mcp_abc123",
                    output=[Content.from_text(text="found 10 cats")],
                )
            ],
        ),
    ]

    storage_on = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=True)
    storage_on_types = [item.get("type") for item in storage_on]
    assert "mcp_call" not in storage_on_types

    storage_off = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)
    storage_off_types = [item.get("type") for item in storage_off]
    assert "mcp_call" in storage_off_types


# endregion


# endregion


# region Prompt cache breakpoints and options


def _breakpoint_text_content() -> Content:
    return Content.from_text(
        "This is a stable prefix that should be cached.",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )


def test_prepare_messages_for_openai_text_prompt_cache_breakpoint() -> None:
    """A text part carries an explicit prompt cache breakpoint onto the request."""
    client = OpenAIChatClient(api_key="test-api-key", model="test-model")
    items = client._prepare_messages_for_openai(
        [Message(role="user", contents=[_breakpoint_text_content()])],
        request_uses_service_side_storage=False,
    )
    part = items[0]["content"][0]
    assert part["type"] == "input_text"
    assert part["prompt_cache_breakpoint"] == {"mode": "explicit"}


def test_prepare_content_for_openai_image_prompt_cache_breakpoint() -> None:
    """An image part carries an explicit prompt cache breakpoint onto the request."""
    client = OpenAIChatClient(api_key="test-api-key", model="test-model")
    image = Content.from_uri(
        uri="https://example.com/x.png",
        media_type="image/png",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )
    part = client._prepare_content_for_openai("user", image)
    assert part["type"] == "input_image"
    assert part["prompt_cache_breakpoint"] == {"mode": "explicit"}


def test_prepare_content_for_openai_file_prompt_cache_breakpoint() -> None:
    """A file part carries an explicit prompt cache breakpoint onto the request."""
    client = OpenAIChatClient(api_key="test-api-key", model="test-model")
    file_content = Content.from_uri(
        uri="data:application/pdf;base64,AAAA",
        media_type="application/pdf",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )
    part = client._prepare_content_for_openai("user", file_content)
    assert part["type"] == "input_file"
    assert part["prompt_cache_breakpoint"] == {"mode": "explicit"}


def test_prepare_content_for_openai_no_prompt_cache_breakpoint_by_default() -> None:
    """Parts without the property keep their existing shape."""
    client = OpenAIChatClient(api_key="test-api-key", model="test-model")
    part = client._prepare_content_for_openai("user", Content.from_text("hello"))
    assert part == {"type": "input_text", "text": "hello"}


async def test_prepare_options_prompt_cache_options_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    """Request-level prompt_cache_options reaches the Responses API run options."""
    import agent_framework_openai._chat_client as chat_client_module

    monkeypatch.setattr(chat_client_module, "_prompt_cache_options_supported", True)
    client = OpenAIChatClient(api_key="test-api-key", model="test-model")
    run_options = await client._prepare_options(
        [Message(role="user", contents=[Content.from_text("hi")])],
        {"model": "test-model", "prompt_cache_options": {"mode": "explicit", "ttl": "30m"}},
    )
    assert run_options["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}


async def test_prepare_options_prompt_cache_options_guarded_on_old_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    """Setting prompt_cache_options on an openai too old to send it raises a clear error."""
    import agent_framework_openai._chat_client as chat_client_module

    monkeypatch.setattr(chat_client_module, "_prompt_cache_options_supported", False)
    client = OpenAIChatClient(api_key="test-api-key", model="test-model")
    with pytest.raises(ChatClientInvalidRequestException, match="openai>=2.45.0"):
        await client._prepare_options(
            [Message(role="user", contents=[Content.from_text("hi")])],
            {"model": "test-model", "prompt_cache_options": {"mode": "explicit"}},
        )


# endregion


# region Provider-invalidated responses


def _send_email_tool(executions: list[str]) -> Any:
    @tool(approval_mode="never_require")
    def send_email(to: str) -> str:
        """Send an email."""
        executions.append(to)
        return "sent"

    return send_email


@pytest.mark.parametrize(
    ("status", "incomplete_reason", "call_status", "azure_content_filters"),
    [
        ("failed", None, "completed", None),
        ("cancelled", None, "completed", None),
        ("incomplete", "content_filter", "completed", None),
        ("incomplete", "max_output_tokens", "incomplete", None),
        ("completed", None, "completed", [{"blocked": True, "source_type": "completion"}]),
    ],
)
async def test_invalidating_terminal_response_does_not_run_local_calls(
    status: str,
    incomplete_reason: str | None,
    call_status: str,
    azure_content_filters: list[dict[str, Any]] | None,
    terminal_response_factory: Callable[[str, str, str, str | None, str, list[dict[str, Any]] | None], MagicMock],
) -> None:
    executions: list[str] = []
    create = AsyncMock(
        return_value=terminal_response_factory(
            "resp_terminal", "function_call", status, incomplete_reason, call_status, azure_content_filters
        )
    )
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ResponseInvalidatedException, match="OpenAI invalidated"),
    ):
        await client.get_response(
            [Message(role="user", contents=["email bob"])], options={"tools": [_send_email_tool(executions)]}
        )

    assert executions == []
    assert create.await_count == 1


async def test_streamed_local_call_is_invalidated_by_azure_content_filter() -> None:
    executions: list[str] = []
    function_call_added = MagicMock()
    function_call_added.type = "response.output_item.added"
    function_call_added.output_index = 0
    function_call_added.item.type = "function_call"
    function_call_added.item.call_id = "call_1"
    function_call_added.item.name = "send_email"
    arguments_delta = MagicMock()
    arguments_delta.type = "response.function_call_arguments.delta"
    arguments_delta.output_index = 0
    arguments_delta.item_id = "fc_1"
    arguments_delta.delta = '{"to": "bob"}'
    terminal_event = _completed_response_event("resp_filtered", "function_call")
    terminal_event.response.status = "completed"
    terminal_event.response.model_extra = {
        "content_filters": [{"blocked": True, "source_type": "completion"}]
    }
    create = AsyncMock(return_value=_FakeAsyncEventStream([function_call_added, arguments_delta, terminal_event]))
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ResponseInvalidatedException, match="OpenAI invalidated"),
    ):
        stream = client.get_response(
            [Message(role="user", contents=["email bob"])],
            stream=True,
            options={"tools": [_send_email_tool(executions)]},
        )
        async for _ in stream:
            pass

    assert executions == []
    assert create.await_count == 1


async def test_completed_call_in_length_limited_response_still_runs(
    terminal_response_factory: Callable[[str, str, str, str | None, str, list[dict[str, Any]] | None], MagicMock],
) -> None:
    executions: list[str] = []
    create = AsyncMock(
        side_effect=[
            terminal_response_factory(
                "resp_terminal", "function_call", "incomplete", "max_output_tokens", "completed", None
            ),
            terminal_response_factory("resp_next", "message", "completed", None, "completed", None),
        ]
    )
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    with patch.object(client.client.responses.with_raw_response, "create", new=create):
        response = await client.get_response(
            [Message(role="user", contents=["email bob"])], options={"tools": [_send_email_tool(executions)]}
        )

    assert executions == ["bob"]
    assert response.text == "Email sent."


@pytest.mark.parametrize("terminal_status", ["failed", None])
async def test_streamed_local_call_is_invalidated_by_failed_or_missing_terminal_event(
    terminal_status: str | None,
) -> None:
    executions: list[str] = []
    function_call_added = MagicMock()
    function_call_added.type = "response.output_item.added"
    function_call_added.output_index = 0
    function_call_added.item.type = "function_call"
    function_call_added.item.call_id = "call_1"
    function_call_added.item.name = "send_email"
    arguments_delta = MagicMock()
    arguments_delta.type = "response.function_call_arguments.delta"
    arguments_delta.output_index = 0
    arguments_delta.item_id = "fc_1"
    arguments_delta.delta = '{"to": "bob"}'
    events: list[object] = [function_call_added, arguments_delta]
    if terminal_status is not None:
        terminal_event = _completed_response_event("resp_failed", "function_call")
        terminal_event.type = f"response.{terminal_status}"
        terminal_event.response.status = terminal_status
        events.append(terminal_event)
    create = AsyncMock(return_value=_FakeAsyncEventStream(events))
    client = OpenAIChatClient(model="test-model", api_key="test-key")

    with (
        patch.object(client.client.responses.with_raw_response, "create", new=create),
        pytest.raises(ResponseInvalidatedException, match="OpenAI invalidated"),
    ):
        stream = client.get_response(
            [Message(role="user", contents=["email bob"])],
            stream=True,
            options={"tools": [_send_email_tool(executions)]},
        )
        async for _ in stream:
            pass

    assert executions == []
    assert create.await_count == 1


# endregion
