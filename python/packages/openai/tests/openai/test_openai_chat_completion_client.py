# Copyright (c) Microsoft. All rights reserved.

import asyncio
import inspect
import json
import os
import re
from typing import Any, cast
from unittest.mock import MagicMock, patch

import agent_framework._telemetry as telemetry
import pytest
from agent_framework import (
    Agent,
    ChatResponse,
    Content,
    Message,
    ResponseStream,
    SupportsChatGetResponse,
    SupportsCodeInterpreterTool,
    SupportsFileSearchTool,
    SupportsImageGenerationTool,
    SupportsMCPTool,
    SupportsWebSearchTool,
    tool,
)
from agent_framework._telemetry import FeatureIndex as CoreFeatureIndex
from agent_framework._telemetry import mark_feature_used
from agent_framework.exceptions import ChatClientException, ResponseInvalidatedException, SettingNotFoundError
from openai import BadRequestError
from openai.types.chat.chat_completion import ChatCompletion, Choice
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from pydantic import BaseModel
from pytest import param

from agent_framework_openai import OpenAIChatCompletionClient, RawOpenAIChatCompletionClient
from agent_framework_openai._chat_completion_client import (
    _AZURE_WEB_SEARCH_UNSUPPORTED_MSG,
)
from agent_framework_openai._exceptions import OpenAIContentFilterException
from agent_framework_openai._feature_usage import FeatureIndex

skip_if_openai_integration_tests_disabled = pytest.mark.skipif(
    os.getenv("OPENAI_API_KEY", "") in ("", "test-dummy-key"),
    reason="No real OPENAI_API_KEY provided; skipping integration tests.",
)


class _FakeAsyncStream:
    """Test double for the SDK's AsyncStream: an async context manager over chunks."""

    def __init__(self, chunks: Any) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aenter__(self) -> "_FakeAsyncStream":
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        self.closed = True

    def __aiter__(self) -> Any:
        async def generate() -> Any:
            for chunk in self._chunks:
                yield chunk

        return generate()


def test_init(openai_unit_test_env: dict[str, str]) -> None:
    # Test successful initialization
    open_ai_chat_completion = OpenAIChatCompletionClient()

    assert open_ai_chat_completion.model == openai_unit_test_env["OPENAI_MODEL"]
    assert isinstance(open_ai_chat_completion, SupportsChatGetResponse)


def test_get_response_docstring_surfaces_layered_runtime_docs() -> None:
    docstring = inspect.getdoc(OpenAIChatCompletionClient.get_response)

    assert docstring is not None
    assert "Get a response from a chat client." in docstring
    assert "function_invocation_kwargs" in docstring
    assert "middleware: Optional per-call chat and function middleware." in docstring
    assert "function_middleware: Optional per-call function middleware." not in docstring


def test_get_response_is_defined_on_openai_class() -> None:
    signature = inspect.signature(OpenAIChatCompletionClient.get_response)

    assert OpenAIChatCompletionClient.get_response.__qualname__ == "OpenAIChatCompletionClient.get_response"
    assert "middleware" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(RawOpenAIChatCompletionClient.__init__)

    assert "additional_properties" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_agent_accepts_openai_chat_completion_clients() -> None:
    raw_client = RawOpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    raw_agent = Agent(client=raw_client, instructions="test agent")
    assert raw_agent.client is raw_client

    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    agent = Agent(client=client, instructions="test agent")
    assert agent.client is client


def test_supports_web_search_only() -> None:
    assert not isinstance(OpenAIChatCompletionClient, SupportsCodeInterpreterTool)
    assert isinstance(OpenAIChatCompletionClient, SupportsWebSearchTool)  # pyrefly: ignore[unsafe-overlap]
    assert not isinstance(OpenAIChatCompletionClient, SupportsImageGenerationTool)
    assert not isinstance(OpenAIChatCompletionClient, SupportsMCPTool)
    assert not isinstance(OpenAIChatCompletionClient, SupportsFileSearchTool)


def test_init_prefers_openai_chat_model(monkeypatch, openai_unit_test_env: dict[str, str]) -> None:
    monkeypatch.setenv("OPENAI_CHAT_COMPLETION_MODEL", "test_chat_model")

    open_ai_chat_completion = OpenAIChatCompletionClient()

    assert open_ai_chat_completion.model == "test_chat_model"


def test_init_validation_fail() -> None:
    # Test successful initialization
    with pytest.raises(ValueError):
        OpenAIChatCompletionClient(api_key="34523", model={"test": "dict"})  # type: ignore


def test_init_model_constructor(openai_unit_test_env: dict[str, str]) -> None:
    # Test successful initialization
    model = "test_model"
    open_ai_chat_completion = OpenAIChatCompletionClient(model=model)

    assert open_ai_chat_completion.model == model
    assert isinstance(open_ai_chat_completion, SupportsChatGetResponse)


def test_init_with_default_header(openai_unit_test_env: dict[str, str]) -> None:
    default_headers = {"X-Unit-Test": "test-guid"}

    # Test successful initialization
    open_ai_chat_completion = OpenAIChatCompletionClient(
        default_headers=default_headers,
    )

    assert open_ai_chat_completion.model == openai_unit_test_env["OPENAI_MODEL"]
    assert isinstance(open_ai_chat_completion, SupportsChatGetResponse)

    # Assert that the default header we added is present in the client's default headers
    for key, value in default_headers.items():
        assert key in open_ai_chat_completion.client.default_headers
        assert open_ai_chat_completion.client.default_headers[key] == value


def test_init_base_url(openai_unit_test_env: dict[str, str]) -> None:
    # Test successful initialization
    open_ai_chat_completion = OpenAIChatCompletionClient(base_url="http://localhost:1234/v1")
    assert str(open_ai_chat_completion.client.base_url) == "http://localhost:1234/v1/"


def test_init_base_url_from_settings_env() -> None:
    """Test that base_url from OpenAISettings environment variable is properly used."""
    # Set environment variable for base_url
    with patch.dict(
        os.environ,
        {
            "OPENAI_API_KEY": "dummy",
            "OPENAI_MODEL": "gpt-5",
            "OPENAI_BASE_URL": "https://custom-openai-endpoint.com/v1",
        },
    ):
        client = OpenAIChatCompletionClient()
        assert client.model == "gpt-5"
        assert str(client.client.base_url) == "https://custom-openai-endpoint.com/v1/"


@pytest.mark.parametrize("exclude_list", [["OPENAI_MODEL"]], indirect=True)
def test_init_with_empty_model(openai_unit_test_env: dict[str, str]) -> None:
    with pytest.raises(SettingNotFoundError):
        OpenAIChatCompletionClient()


@pytest.mark.parametrize("exclude_list", [["OPENAI_API_KEY"]], indirect=True)
def test_init_with_empty_api_key(openai_unit_test_env: dict[str, str]) -> None:
    model = "test_model"

    with pytest.raises(SettingNotFoundError):
        OpenAIChatCompletionClient(
            model=model,
        )


def test_serialize(openai_unit_test_env: dict[str, str]) -> None:
    default_headers = {"X-Unit-Test": "test-guid"}

    settings = {
        "model": openai_unit_test_env["OPENAI_MODEL"],
        "api_key": openai_unit_test_env["OPENAI_API_KEY"],
        "default_headers": default_headers,
    }

    open_ai_chat_completion = OpenAIChatCompletionClient.from_dict(settings)
    dumped_settings = open_ai_chat_completion.to_dict()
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

    open_ai_chat_completion = OpenAIChatCompletionClient.from_dict(settings)
    dumped_settings = open_ai_chat_completion.to_dict()
    assert dumped_settings["model"] == openai_unit_test_env["OPENAI_MODEL"]
    assert dumped_settings["org_id"] == openai_unit_test_env["OPENAI_ORG_ID"]
    # Assert that the 'User-Agent' header is not present in the dumped_settings default headers
    assert "User-Agent" not in dumped_settings.get("default_headers", {})


@pytest.mark.parametrize(
    ("inner_code", "expected_code"),
    [
        ("ResponsibleAIPolicyViolation", "ResponsibleAIPolicyViolation"),
        ("ContentFiltered", "ContentFiltered"),
        ("FutureContentFilterCode", "Unknown"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_content_filter_exception_handling(
    openai_unit_test_env: dict[str, str],
    inner_code: str,
    expected_code: str,
    stream: bool,
) -> None:
    """Test that content filter errors are properly handled."""
    client = OpenAIChatCompletionClient()
    messages = [Message(role="user", contents=["test message"])]

    # Create a mock BadRequestError with content_filter code
    mock_error = BadRequestError(
        message="Content filter error",
        response=MagicMock(status_code=400),
        body={"code": "content_filter", "innererror": {"code": inner_code}},
    )

    # Mock the client to raise the content filter error
    with (
        patch.object(client.client.chat.completions, "create", side_effect=mock_error),
        pytest.raises(OpenAIContentFilterException) as exc_info,
    ):
        if stream:
            async for _ in client.get_response(messages=messages, stream=True):
                pass
        else:
            await client.get_response(messages=messages)

    assert exc_info.value.content_filter_code.value == expected_code
    assert exc_info.value.__cause__ is mock_error


def test_unsupported_tool_handling(openai_unit_test_env: dict[str, str]) -> None:
    """Test that unsupported tool types are passed through unchanged."""
    client = OpenAIChatCompletionClient()

    # Create a random object that's not a FunctionTool, dict, or callable
    # This simulates an unsupported tool type that gets passed through
    class UnsupportedTool:
        pass

    unsupported_tool = UnsupportedTool()

    # Unsupported tools are passed through for the API to handle/reject
    result = client._prepare_tools_for_openai([unsupported_tool])  # type: ignore
    assert "tools" in result
    assert len(result["tools"]) == 1

    # Also test with a dict-based tool that should be passed through
    dict_tool = {"type": "function", "name": "test"}
    result = client._prepare_tools_for_openai([dict_tool])  # type: ignore
    assert result["tools"] == [dict_tool]


def test_mcp_tool_dict_passed_through_to_chat_api(openai_unit_test_env: dict[str, str]) -> None:
    """Test that MCP tool dicts are passed through unchanged by the chat client.

    The Chat Completions API does not support "type": "mcp" tools. MCP tools
    should be used with the Responses API client instead. This test documents
    that the chat client passes dict-based tools through without filtering,
    so callers must use the correct client for MCP tools.
    """
    client = OpenAIChatCompletionClient()

    mcp_tool = {
        "type": "mcp",
        "server_label": "Microsoft_Learn_MCP",
        "server_url": "https://learn.microsoft.com/api/mcp",
    }

    result = client._prepare_tools_for_openai(mcp_tool)
    assert "tools" in result
    assert len(result["tools"]) == 1
    # The chat client passes dict tools through unchanged, including unsupported types
    assert result["tools"][0]["type"] == "mcp"


@pytest.mark.asyncio
async def test_mcp_tool_dict_causes_api_rejection(openai_unit_test_env: dict[str, str]) -> None:
    """Test that MCP tool dicts passed to the Chat Completions API cause a rejection.

    The Chat Completions API only supports "type": "function" tools.
    When an MCP tool dict reaches the API, it returns a 400 error.
    This regression test for #4861 verifies the chat client does not
    silently drop or transform MCP dicts, so callers get a clear error
    rather than a silent no-op.
    """
    client = OpenAIChatCompletionClient()
    messages = [Message(role="user", contents=["test message"])]

    mcp_tool = {
        "type": "mcp",
        "server_label": "Microsoft_Learn_MCP",
        "server_url": "https://learn.microsoft.com/api/mcp",
    }

    mock_response = MagicMock()
    mock_error = BadRequestError(
        message="Invalid tool type: mcp",
        response=mock_response,
        body={"error": {"code": "invalid_request", "message": "Invalid tool type: mcp"}},
    )
    mock_error.code = "invalid_request"

    with (
        patch.object(client.client.chat.completions, "create", side_effect=mock_error),
        pytest.raises(ChatClientException),
    ):
        await client._inner_get_response(messages=messages, options={"tools": mcp_tool})  # type: ignore


def test_prepare_tools_with_single_function_tool(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that a single FunctionTool is accepted for tool preparation."""
    client = OpenAIChatCompletionClient()

    @tool(approval_mode="never_require")
    def test_function(query: str) -> str:
        """A test function."""
        return f"Result for {query}"

    result = client._prepare_tools_for_openai(test_function)
    assert "tools" in result
    assert len(result["tools"]) == 1
    assert result["tools"][0]["type"] == "function"


@tool(approval_mode="never_require")
def get_story_text() -> str:
    """Returns a story about Emily and David."""
    return (
        "Emily and David, two passionate scientists, met during a research expedition to Antarctica. "
        "Bonded by their love for the natural world and shared curiosity, they uncovered a "
        "groundbreaking phenomenon in glaciology that could potentially reshape our understanding "
        "of climate change."
    )


@tool(approval_mode="never_require")
def get_weather(location: str) -> str:
    """Get the current weather for a location."""
    return f"The weather in {location} is sunny and 72°F."


async def test_exception_message_includes_original_error_details() -> None:
    """Test that exception messages include original error details in the new format."""
    client = OpenAIChatCompletionClient(model="test-model", api_key="test-key")
    messages = [Message(role="user", contents=["test message"])]

    mock_response = MagicMock()
    original_error_message = "Invalid API request format"
    mock_error = BadRequestError(
        message=original_error_message,
        response=mock_response,
        body={"error": {"code": "invalid_request", "message": original_error_message}},
    )
    mock_error.code = "invalid_request"

    with (
        patch.object(client.client.chat.completions, "create", side_effect=mock_error),
        pytest.raises(ChatClientException) as exc_info,
    ):
        await client._inner_get_response(messages=messages, options={})  # type: ignore

    exception_message = str(exc_info.value)
    assert "service failed to complete the prompt:" in exception_message
    assert original_error_message in exception_message


def test_chat_response_content_order_text_before_tool_calls(
    openai_unit_test_env: dict[str, str],
):
    """Test that text content appears before tool calls in ChatResponse contents."""
    # Import locally to avoid break other tests when the import changes
    from openai.types.chat.chat_completion import ChatCompletion, Choice
    from openai.types.chat.chat_completion_message import ChatCompletionMessage
    from openai.types.chat.chat_completion_message_tool_call import (
        ChatCompletionMessageToolCall,
        Function,
    )

    # Create a mock OpenAI response with both text and tool calls
    mock_response = ChatCompletion(
        id="test-response",
        object="chat.completion",
        created=1234567890,
        model="gpt-4o-mini",
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="I'll help you with that calculation.",
                    tool_calls=[
                        ChatCompletionMessageToolCall(
                            id="call-123",
                            type="function",
                            function=Function(name="calculate", arguments='{"x": 5, "y": 3}'),
                        )
                    ],
                ),
                finish_reason="tool_calls",
            )
        ],
    )

    client = OpenAIChatCompletionClient()
    response = client._parse_response_from_openai(mock_response, {})

    # Verify we have both text and tool call content
    assert len(response.messages) == 1
    message = response.messages[0]
    assert len(message.contents) == 2

    # Verify text content comes first, tool call comes second
    assert message.contents[0].type == "text"
    assert message.contents[0].text == "I'll help you with that calculation."
    assert message.contents[1].type == "function_call"
    assert message.contents[1].name == "calculate"


def test_function_result_falsy_values_handling(openai_unit_test_env: dict[str, str]):
    """Test that falsy values (like empty list) in function result are properly handled.

    Note: In practice, FunctionTool.invoke() always returns a pre-parsed string.
    These tests verify that the OpenAI client correctly passes through string results.
    """
    client = OpenAIChatCompletionClient()

    # Test with empty list serialized as JSON string (pre-serialized result passed to from_function_result)
    message_with_empty_list = Message(
        role="tool",
        contents=[Content.from_function_result(call_id="call-123", result="[]")],
    )

    openai_messages = client._prepare_message_for_openai(message_with_empty_list)
    assert len(openai_messages) == 1
    assert openai_messages[0]["content"] == "[]"  # Empty list JSON string

    # Test with empty string (falsy but not None)
    message_with_empty_string = Message(
        role="tool",
        contents=[Content.from_function_result(call_id="call-456", result="")],
    )

    openai_messages = client._prepare_message_for_openai(message_with_empty_string)
    assert len(openai_messages) == 1
    assert openai_messages[0]["content"] == ""  # Empty string should be preserved

    # Test with False serialized as JSON string (pre-serialized result passed to from_function_result)
    message_with_false = Message(
        role="tool",
        contents=[Content.from_function_result(call_id="call-789", result="false")],
    )

    openai_messages = client._prepare_message_for_openai(message_with_false)
    assert len(openai_messages) == 1
    assert openai_messages[0]["content"] == "false"  # False JSON string


def test_function_result_exception_handling(openai_unit_test_env: dict[str, str]):
    """Test that exceptions in function result are properly handled.

    Feel free to remove this test in case there's another new behavior.
    """
    client = OpenAIChatCompletionClient()

    # Test with exception (no result)
    test_exception = ValueError("Test error message")
    message_with_exception = Message(
        role="tool",
        contents=[
            Content.from_function_result(
                call_id="call-123",
                result="Error: Function failed.",
                exception=str(test_exception),
            )
        ],
    )

    openai_messages = client._prepare_message_for_openai(message_with_exception)
    assert len(openai_messages) == 1
    assert openai_messages[0]["content"] == "Error: Function failed."
    assert openai_messages[0]["tool_call_id"] == "call-123"


def test_function_result_with_rich_items_warns_and_omits(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that function_result with items logs a warning and omits rich items."""

    client = OpenAIChatCompletionClient()
    image_content = Content.from_data(data=b"image_bytes", media_type="image/png")
    message = Message(
        role="tool",
        contents=[
            Content.from_function_result(
                call_id="call_rich",
                result=[Content.from_text("Result text"), image_content],
            )
        ],
    )

    with patch("agent_framework_openai._chat_completion_client.logger") as mock_logger:
        openai_messages = client._prepare_message_for_openai(message)

    # Warning should be logged
    mock_logger.warning.assert_called_once()
    assert "does not support rich content" in mock_logger.warning.call_args[0][0]

    # Tool message should still be emitted with text result
    assert len(openai_messages) == 1
    assert openai_messages[0]["role"] == "tool"
    assert openai_messages[0]["tool_call_id"] == "call_rich"
    assert openai_messages[0]["content"] == "Result text"


def test_parse_result_string_passthrough():
    """Test that string values are wrapped in Content."""
    from agent_framework import FunctionTool

    result = FunctionTool.parse_result("simple string")
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].text == "simple string"


def test_prepare_content_for_openai_data_content_image(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test _prepare_content_for_openai converts DataContent with image media type to OpenAI format."""
    client = OpenAIChatCompletionClient()

    # Test DataContent with image media type
    image_data_content = Content.from_uri(
        uri="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg==",
        media_type="image/png",
    )

    result = client._prepare_content_for_openai(image_data_content)  # type: ignore

    # Should convert to OpenAI image_url format
    assert result["type"] == "image_url"
    assert result["image_url"]["url"] == image_data_content.uri

    # Test DataContent with non-image media type is omitted instead of emitting
    # Agent Framework's internal content shape.
    text_data_content = Content.from_uri(uri="data:text/plain;base64,SGVsbG8gV29ybGQ=", media_type="text/plain")

    result = client._prepare_content_for_openai(text_data_content)  # type: ignore

    assert result == {}

    # Test DataContent with audio media type
    audio_data_content = Content.from_uri(
        uri="data:audio/wav;base64,UklGRjBEAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQwEAAAAAAAAAAAA",
        media_type="audio/wav",
    )

    result = client._prepare_content_for_openai(audio_data_content)  # type: ignore

    # Should convert to OpenAI input_audio format
    assert result["type"] == "input_audio"
    # Data should contain just the base64 part, not the full data URI
    assert result["input_audio"]["data"] == "UklGRjBEAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQwEAAAAAAAAAAAA"
    assert result["input_audio"]["format"] == "wav"

    # Test DataContent with MP3 audio
    mp3_data_content = Content.from_uri(
        uri="data:audio/mp3;base64,//uQAAAAWGluZwAAAA8AAAACAAACcQ==",
        media_type="audio/mp3",
    )

    result = client._prepare_content_for_openai(mp3_data_content)  # type: ignore

    # Should convert to OpenAI input_audio format with mp3
    assert result["type"] == "input_audio"
    # Data should contain just the base64 part, not the full data URI
    assert result["input_audio"]["data"] == "//uQAAAAWGluZwAAAA8AAAACAAACcQ=="
    assert result["input_audio"]["format"] == "mp3"

    # Test DataContent with MP3 audio using the registered media type
    mpeg_data_content = Content.from_uri(
        uri="data:audio/mpeg;base64,//uQAAAAWGluZwAAAA8AAAACAAACcQ==",
        media_type="audio/mpeg",
    )

    result = client._prepare_content_for_openai(mpeg_data_content)  # type: ignore

    assert result["type"] == "input_audio"
    assert result["input_audio"]["data"] == "//uQAAAAWGluZwAAAA8AAAACAAACcQ=="
    assert result["input_audio"]["format"] == "mp3"

    # Test MP3 aliases with media type parameters and mixed case
    parameterized_content = Content.from_uri(
        uri="data:audio/mpeg;base64,//uQAAAAWGluZwAAAA8AAAACAAACcQ==",
        media_type="Audio/MPEG; codecs=mpeg-3",
    )

    result = client._prepare_content_for_openai(parameterized_content)  # type: ignore

    assert result["type"] == "input_audio"
    assert result["input_audio"]["format"] == "mp3"

    unsupported_audio = Content.from_uri(uri="data:audio/ogg;base64,abc123", media_type="audio/ogg")

    assert client._prepare_content_for_openai(unsupported_audio) == {}  # type: ignore


def test_prepare_content_for_openai_non_mp3_mpeg_audio_is_unsupported() -> None:
    """Test _prepare_content_for_openai omits MPEG audio that is not MP3."""
    client = OpenAIChatCompletionClient(model="test-model", api_key="test-key")

    for media_type in ("audio/mpegurl", "audio/mpeg4-generic"):
        content = Content.from_uri(uri=f"data:{media_type};base64,abc123", media_type=media_type)

        assert client._prepare_content_for_openai(content) == {}  # type: ignore


def test_prepare_message_for_openai_omits_unsupported_content() -> None:
    client = OpenAIChatCompletionClient(model="test-model", api_key="test-key")
    unsupported = Content.from_uri(uri="data:text/plain;base64,SGVsbG8=", media_type="text/plain")

    prepared = client._prepare_message_for_openai(
        Message(role="user", contents=[unsupported, Content.from_text("supported")])
    )

    assert prepared == [{"role": "user", "content": "supported"}]
    assert client._prepare_message_for_openai(Message(role="user", contents=[unsupported])) == []


def test_prepare_content_for_openai_image_url_detail(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test _prepare_content_for_openai includes the detail field in image_url when specified."""
    client = OpenAIChatCompletionClient()

    # Test image with detail set to "high"
    image_with_detail = Content.from_uri(
        uri="https://example.com/image.png",
        media_type="image/png",
        additional_properties={"detail": "high"},
    )

    result = client._prepare_content_for_openai(image_with_detail)  # type: ignore

    assert result["type"] == "image_url"
    assert result["image_url"]["url"] == "https://example.com/image.png"
    assert result["image_url"]["detail"] == "high"

    # Test image with detail set to "low"
    image_low_detail = Content.from_uri(
        uri="https://example.com/image.png",
        media_type="image/png",
        additional_properties={"detail": "low"},
    )

    result = client._prepare_content_for_openai(image_low_detail)  # type: ignore

    assert result["image_url"]["detail"] == "low"

    # Test image with detail set to "auto"
    image_auto_detail = Content.from_uri(
        uri="https://example.com/image.png",
        media_type="image/png",
        additional_properties={"detail": "auto"},
    )

    result = client._prepare_content_for_openai(image_auto_detail)  # type: ignore

    assert result["image_url"]["detail"] == "auto"

    # Test image without detail should not include it
    image_no_detail = Content.from_uri(
        uri="https://example.com/image.png",
        media_type="image/png",
    )

    result = client._prepare_content_for_openai(image_no_detail)  # type: ignore

    assert result["type"] == "image_url"
    assert result["image_url"]["url"] == "https://example.com/image.png"
    assert "detail" not in result["image_url"]

    # Test image with a future/unknown string detail value should pass it through
    image_future_detail = Content.from_uri(
        uri="https://example.com/image.png",
        media_type="image/png",
        additional_properties={"detail": "ultra"},
    )

    result = client._prepare_content_for_openai(image_future_detail)  # type: ignore

    assert result["type"] == "image_url"
    assert result["image_url"]["url"] == "https://example.com/image.png"
    assert result["image_url"]["detail"] == "ultra"

    # Test image with data URI should include detail
    image_data_uri = Content.from_uri(
        uri="data:image/png;base64,iVBORw0KGgo",
        media_type="image/png",
        additional_properties={"detail": "high"},
    )

    result = client._prepare_content_for_openai(image_data_uri)  # type: ignore

    assert result["type"] == "image_url"
    assert result["image_url"]["url"] == "data:image/png;base64,iVBORw0KGgo"
    assert result["image_url"]["detail"] == "high"

    # Test image with non-string detail value should not include it
    image_non_string_detail = Content.from_uri(
        uri="https://example.com/image.png",
        media_type="image/png",
        additional_properties={"detail": 123},
    )

    result = client._prepare_content_for_openai(image_non_string_detail)  # type: ignore

    assert result["type"] == "image_url"
    assert result["image_url"]["url"] == "https://example.com/image.png"
    assert "detail" not in result["image_url"]


def test_prepare_content_for_openai_document_file_mapping(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test _prepare_content_for_openai converts document files (PDF, DOCX, etc.) to OpenAI file format."""
    client = OpenAIChatCompletionClient()

    # Test PDF without filename - should omit filename in OpenAI payload
    pdf_data_content = Content.from_uri(
        uri="data:application/pdf;base64,JVBERi0xLjQKJcfsj6IKNSAwIG9iago8PC9UeXBlL0NhdGFsb2cvUGFnZXMgMiAwIFI+PgplbmRvYmoKMiAwIG9iago8PC9UeXBlL1BhZ2VzL0tpZHNbMyAwIFJdL0NvdW50IDE+PgplbmRvYmoKMyAwIG9iago8PC9UeXBlL1BhZ2UvTWVkaWFCb3ggWzAgMCA2MTIgNzkyXS9QYXJlbnQgMiAwIFIvUmVzb3VyY2VzPDwvRm9udDw8L0YxIDQgMCBSPj4+Pi9Db250ZW50cyA1IDAgUj4+CmVuZG9iago0IDAgb2JqCjw8L1R5cGUvRm9udC9TdWJ0eXBlL1R5cGUxL0Jhc2VGb250L0hlbHZldGljYT4+CmVuZG9iago1IDAgb2JqCjw8L0xlbmd0aCA0ND4+CnN0cmVhbQpCVApxCjcwIDUwIFRECi9GMSA4IFRmCihIZWxsbyBXb3JsZCEpIFRqCkVUCmVuZHN0cmVhbQplbmRvYmoKeHJlZgowIDYKMDAwMDAwMDAwMCA2NTUzNSBmIAowMDAwMDAwMDA5IDAwMDAwIG4gCjAwMDAwMDAwNTggMDAwMDAgbiAKMDAwMDAwMDExNSAwMDAwMCBuIAowMDAwMDAwMjQ1IDAwMDAwIG4gCjAwMDAwMDAzMDcgMDAwMDAgbiAKdHJhaWxlcgo8PC9TaXplIDYvUm9vdCAxIDAgUj4+CnN0YXJ0eHJlZgo0MDUKJSVFT0Y=",
        media_type="application/pdf",
    )

    result = client._prepare_content_for_openai(pdf_data_content)  # type: ignore

    # Should convert to OpenAI file format without filename
    assert result["type"] == "file"
    assert "filename" not in result["file"]  # No filename provided, so none should be set
    assert "file_data" in result["file"]
    # Base64 data should be the full data URI (OpenAI requirement)
    assert result["file"]["file_data"].startswith("data:application/pdf;base64,")
    assert result["file"]["file_data"] == pdf_data_content.uri

    # Test PDF with custom filename via additional_properties
    pdf_with_filename = Content.from_uri(
        uri="data:application/pdf;base64,JVBERi0xLjQ=",
        media_type="application/pdf",
        additional_properties={"filename": "report.pdf"},
    )

    result = client._prepare_content_for_openai(pdf_with_filename)  # type: ignore

    # Should use custom filename
    assert result["type"] == "file"
    assert result["file"]["filename"] == "report.pdf"
    assert result["file"]["file_data"] == "data:application/pdf;base64,JVBERi0xLjQ="

    # Test different application/* media types - all should now be mapped to file format
    test_cases = [
        {
            "media_type": "application/json",
            "filename": "data.json",
            "base64": "eyJrZXkiOiJ2YWx1ZSJ9",
        },
        {
            "media_type": "application/xml",
            "filename": "config.xml",
            "base64": "PD94bWwgdmVyc2lvbj0iMS4wIj8+",
        },
        {
            "media_type": "application/octet-stream",
            "filename": "binary.bin",
            "base64": "AQIDBAUGBwgJCg==",
        },
    ]

    for case in test_cases:
        # Test without filename
        doc_content = Content.from_uri(
            uri=f"data:{case['media_type']};base64,{case['base64']}",
            media_type=case["media_type"],
        )

        result = client._prepare_content_for_openai(doc_content)  # type: ignore

        # All application/* types should now be mapped to file format
        assert result["type"] == "file"
        assert "filename" not in result["file"]  # Should omit filename when not provided
        assert result["file"]["file_data"] == doc_content.uri

        # Test with filename - should now use file format with filename
        doc_with_filename = Content.from_uri(
            uri=f"data:{case['media_type']};base64,{case['base64']}",
            media_type=case["media_type"],
            additional_properties={"filename": case["filename"]},
        )

        result = client._prepare_content_for_openai(doc_with_filename)  # type: ignore

        # Should now use file format with filename
        assert result["type"] == "file"
        assert result["file"]["filename"] == case["filename"]
        assert result["file"]["file_data"] == doc_with_filename.uri

    # Test edge case: empty additional_properties dict
    pdf_empty_props = Content.from_uri(
        uri="data:application/pdf;base64,JVBERi0xLjQ=",
        media_type="application/pdf",
        additional_properties={},
    )

    result = client._prepare_content_for_openai(pdf_empty_props)  # type: ignore

    assert result["type"] == "file"
    assert "filename" not in result["file"]

    # Test edge case: None filename in additional_properties
    pdf_none_filename = Content.from_uri(
        uri="data:application/pdf;base64,JVBERi0xLjQ=",
        media_type="application/pdf",
        additional_properties={"filename": None},
    )

    result = client._prepare_content_for_openai(pdf_none_filename)  # type: ignore

    assert result["type"] == "file"
    assert "filename" not in result["file"]  # None filename should be omitted


def test_parse_text_reasoning_content_from_response(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that TextReasoningContent is correctly parsed from OpenAI response with reasoning_details."""

    client = OpenAIChatCompletionClient()

    # Mock response with reasoning_details
    mock_reasoning_details = {
        "effort": "high",
        "summary": "Analyzed the problem carefully",
        "content": [{"type": "reasoning_text", "text": "Step-by-step thinking..."}],
    }

    mock_response = ChatCompletion(
        id="test-response",
        object="chat.completion",
        created=1234567890,
        model="gpt-5",
        choices=[
            Choice(
                index=0,
                message=cast(Any, ChatCompletionMessage)(
                    role="assistant",
                    content="The answer is 42.",
                    reasoning_details=mock_reasoning_details,
                ),
                finish_reason="stop",
            )
        ],
    )

    response = client._parse_response_from_openai(mock_response, {})

    # Should have both text and reasoning content
    assert len(response.messages) == 1
    message = response.messages[0]
    assert len(message.contents) == 2

    # First should be text content
    assert message.contents[0].type == "text"
    assert message.contents[0].text == "The answer is 42."

    # Second should be reasoning content with protected_data
    assert message.contents[1].type == "text_reasoning"
    assert message.contents[1].protected_data is not None
    parsed_details = json.loads(message.contents[1].protected_data)
    assert parsed_details == mock_reasoning_details


def test_parse_text_reasoning_content_from_streaming_chunk(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that TextReasoningContent is correctly parsed from streaming OpenAI chunk with reasoning_details."""
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
    from openai.types.chat.chat_completion_chunk import Choice as ChunkChoice
    from openai.types.chat.chat_completion_chunk import ChoiceDelta as ChunkChoiceDelta

    client = OpenAIChatCompletionClient()

    # Mock streaming chunk with reasoning_details
    mock_reasoning_details = {
        "type": "reasoning",
        "content": "Analyzing the question...",
    }

    mock_chunk = ChatCompletionChunk(
        id="test-chunk",
        object="chat.completion.chunk",
        created=1234567890,
        model="gpt-5",
        choices=[
            ChunkChoice(
                index=0,
                delta=cast(Any, ChunkChoiceDelta)(
                    role="assistant",
                    content="Partial answer",
                    reasoning_details=mock_reasoning_details,
                ),
                finish_reason=None,
            )
        ],
    )

    update = client._parse_response_update_from_openai(mock_chunk)

    # Should have both text and reasoning content
    assert len(update.contents) == 2

    # First should be text content
    assert update.contents[0].type == "text"
    assert update.contents[0].text == "Partial answer"

    # Second should be reasoning content
    assert update.contents[1].type == "text_reasoning"
    assert update.contents[1].protected_data is not None
    parsed_details = json.loads(update.contents[1].protected_data)
    assert parsed_details == mock_reasoning_details


def test_prepare_message_with_text_reasoning_content(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that TextReasoningContent with protected_data is correctly prepared for OpenAI."""
    client = OpenAIChatCompletionClient()

    # Create message with text_reasoning content that has protected_data
    # text_reasoning is meant to be added to an existing message, so include text content first
    mock_reasoning_data = {
        "effort": "medium",
        "summary": "Quick analysis",
    }

    reasoning_content = Content.from_text_reasoning(text=None, protected_data=json.dumps(mock_reasoning_data))

    # Message must have other content first for reasoning to attach to
    message = Message(
        role="assistant",
        contents=[
            Content.from_text(text="The answer is 42."),
            reasoning_content,
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    # Should have one message with reasoning_details attached
    assert len(prepared) == 1
    assert "reasoning_details" in prepared[0]
    assert prepared[0]["reasoning_details"] == mock_reasoning_data
    # Should also have the text content (flattened to string for text-only)
    assert prepared[0]["content"] == "The answer is 42."


def test_prepare_message_with_unprotected_text_reasoning_content(
    openai_unit_test_env: dict[str, str],
) -> None:
    client = OpenAIChatCompletionClient()
    message = Message(
        role="assistant",
        contents=[Content.from_text_reasoning(id="rs_abc123", text="Foundry summary")],
    )

    prepared = client._prepare_message_for_openai(message)

    assert prepared == [{"role": "assistant", "content": "Foundry summary"}]


def test_prepare_message_sanitizes_author_name(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that author_name is sanitized before being sent as the message ``name``.

    Regression test for https://github.com/microsoft/agent-framework/issues/7126
    OpenAI validates the Chat Completions message ``name`` against ``^[^\\s<|\\\\/>]+$``, so an
    agent display name containing a space (e.g. "My Agent") previously failed every request
    with a 400. Sanitization mirrors SanitizeAuthorName in the .NET client: characters outside
    ``[a-zA-Z0-9_]`` are removed and the result is truncated to 64 characters.
    """
    client = OpenAIChatCompletionClient()

    message = Message(
        role="assistant",
        contents=[Content.from_text(text="hello")],
        author_name="My Agent",
    )

    prepared = client._prepare_message_for_openai(message)

    assert prepared == [{"role": "assistant", "name": "MyAgent", "content": "hello"}]

    # System/developer path sanitizes too.
    system_message = Message(
        role="system",
        contents=[Content.from_text(text="be helpful")],
        author_name="orchestrator/planner",
    )

    assert client._prepare_message_for_openai(system_message) == [
        {"role": "system", "content": "be helpful", "name": "orchestratorplanner"}
    ]

    # A name with no valid characters is omitted rather than sent empty.
    invalid_only = Message(
        role="assistant",
        contents=[Content.from_text(text="hello")],
        author_name="<|/\\>",
    )

    assert client._prepare_message_for_openai(invalid_only) == [{"role": "assistant", "content": "hello"}]

    # Long names are truncated to 64 characters.
    long_name = Message(
        role="assistant",
        contents=[Content.from_text(text="hello")],
        author_name="a" * 100,
    )

    assert client._prepare_message_for_openai(long_name)[0]["name"] == "a" * 64


def test_prepare_message_keeps_valid_author_name(
    openai_unit_test_env: dict[str, str],
) -> None:
    """A name that is already valid for the Chat Completions API is passed through unchanged."""
    client = OpenAIChatCompletionClient()

    message = Message(
        role="assistant",
        contents=[Content.from_text(text="hello")],
        author_name="Agent_42",
    )

    assert client._prepare_message_for_openai(message) == [
        {"role": "assistant", "name": "Agent_42", "content": "hello"}
    ]


def test_prepare_message_with_only_text_reasoning_content(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that a message with only text_reasoning content does not raise IndexError.

    Regression test for https://github.com/microsoft/agent-framework/issues/4384
    Reasoning models (e.g. gpt-5-mini) may produce reasoning_details without text content,
    which previously caused an IndexError when preparing messages.
    """
    client = OpenAIChatCompletionClient()

    mock_reasoning_data = {
        "effort": "high",
        "summary": "Deep analysis of the problem",
    }

    reasoning_content = Content.from_text_reasoning(text=None, protected_data=json.dumps(mock_reasoning_data))

    # Message with only reasoning content and no text
    message = Message(
        role="assistant",
        contents=[reasoning_content],
    )

    prepared = client._prepare_message_for_openai(message)

    # Should have one message with reasoning_details
    assert len(prepared) == 1
    assert prepared[0]["role"] == "assistant"
    assert "reasoning_details" in prepared[0]
    assert prepared[0]["reasoning_details"] == mock_reasoning_data
    # Message should also include a content field to be a valid Chat Completions payload
    assert "content" in prepared[0]
    assert prepared[0]["content"] == ""


def test_prepare_message_with_text_reasoning_before_text(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that text_reasoning content appearing before text content is handled correctly.

    Regression test for https://github.com/microsoft/agent-framework/issues/4384
    """
    client = OpenAIChatCompletionClient()

    mock_reasoning_data = {
        "effort": "medium",
        "summary": "Quick analysis",
    }

    reasoning_content = Content.from_text_reasoning(text=None, protected_data=json.dumps(mock_reasoning_data))

    # Reasoning appears before text content
    message = Message(
        role="assistant",
        contents=[
            reasoning_content,
            Content.from_text(text="The answer is 42."),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    # Should produce exactly one message without raising IndexError
    assert len(prepared) == 1

    # Reasoning details should be present on the message
    assert "reasoning_details" in prepared[0]
    assert prepared[0]["reasoning_details"] == mock_reasoning_data
    assert prepared[0]["content"] == "The answer is 42."


def test_prepare_message_with_text_reasoning_before_function_call(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that text_reasoning content appearing before a function call is handled correctly.

    Regression test for https://github.com/microsoft/agent-framework/issues/4384
    """
    client = OpenAIChatCompletionClient()

    mock_reasoning_data = {
        "effort": "medium",
        "summary": "Deciding to call a function",
    }

    reasoning_content = Content.from_text_reasoning(text=None, protected_data=json.dumps(mock_reasoning_data))

    # Reasoning appears before function call content
    message = Message(
        role="assistant",
        contents=[
            reasoning_content,
            Content.from_function_call(call_id="call_abc", name="get_weather", arguments='{"city": "Seattle"}'),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    # Should produce exactly one message
    assert len(prepared) == 1

    # The message should carry the reasoning details and tool_calls
    assert "reasoning_details" in prepared[0]
    assert prepared[0]["reasoning_details"] == mock_reasoning_data
    assert "tool_calls" in prepared[0]
    assert prepared[0]["tool_calls"][0]["function"]["name"] == "get_weather"
    assert prepared[0]["role"] == "assistant"


def test_prepare_message_with_text_and_function_call_keeps_single_assistant_message(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Text, tool calls and reasoning from one assistant turn are sent as one assistant message.

    Regression test for https://github.com/microsoft/agent-framework/issues/8382
    Providers such as DeepSeek (thinking mode) reject the follow-up request when the turn is split
    into a text-only assistant message and a tool-call assistant message, because the reasoning
    field then only travels with the second one.
    """
    client = OpenAIChatCompletionClient()

    mock_reasoning_data = {"effort": "medium", "summary": "Deciding to call a function"}
    message = Message(
        role="assistant",
        contents=[
            Content.from_text(text="I'll check the weather in New York City for you."),
            Content.from_function_call(call_id="call_abc", name="get_weather", arguments='{"city": "NYC"}'),
            Content.from_text_reasoning(text=None, protected_data=json.dumps(mock_reasoning_data)),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    assert prepared == [
        {
            "role": "assistant",
            "content": "I'll check the weather in New York City for you.",
            "tool_calls": [
                {
                    "id": "call_abc",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city": "NYC"}'},
                }
            ],
            "reasoning_details": mock_reasoning_data,
        }
    ]


def test_prepare_message_with_function_call_before_text_keeps_single_assistant_message(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Streaming can coalesce tool calls ahead of text; the turn is still one assistant message."""
    client = OpenAIChatCompletionClient()

    message = Message(
        role="assistant",
        contents=[
            Content.from_function_call(call_id="call_abc", name="get_weather", arguments='{"city": "NYC"}'),
            Content.from_text(text="Checking the weather now."),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["content"] == "Checking the weather now."
    assert [call["id"] for call in prepared[0]["tool_calls"]] == ["call_abc"]


def test_prepare_message_with_parallel_function_calls_after_text_keeps_single_assistant_message(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Parallel tool calls following text all attach to the same assistant message."""
    client = OpenAIChatCompletionClient()

    message = Message(
        role="assistant",
        contents=[
            Content.from_text(text="Looking both up."),
            Content.from_function_call(call_id="call_1", name="get_weather", arguments='{"city": "NYC"}'),
            Content.from_function_call(call_id="call_2", name="get_weather", arguments='{"city": "LA"}'),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["content"] == "Looking both up."
    assert [call["id"] for call in prepared[0]["tool_calls"]] == ["call_1", "call_2"]


def test_prepare_message_with_image_between_text_and_function_call_stays_separate(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Only plain text and tool calls merge; other content keeps its own message and is not merged across."""
    client = OpenAIChatCompletionClient()

    message = Message(
        role="assistant",
        contents=[
            Content.from_text(text="First."),
            Content.from_uri(uri="https://example.com/image.png", media_type="image/png"),
            Content.from_function_call(call_id="call_2", name="get_weather", arguments="{}"),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 3
    assert prepared[0] == {"role": "assistant", "content": "First."}
    assert prepared[1]["content"][0]["type"] == "image_url"
    assert "content" not in prepared[2]
    assert [call["id"] for call in prepared[2]["tool_calls"]] == ["call_2"]


def test_function_approval_content_is_skipped_in_preparation(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that function approval request and response content are skipped."""
    client = OpenAIChatCompletionClient()

    # Create approval request
    function_call = Content.from_function_call(
        call_id="call_123",
        name="dangerous_action",
        arguments='{"confirm": true}',
    )

    approval_request = Content.from_function_approval_request(
        id="approval_001",
        function_call=function_call,
    )

    # Create approval response
    approval_response = Content.from_function_approval_response(
        approved=False,
        id="approval_001",
        function_call=function_call,
    )

    # Test that approval request is skipped
    message_with_request = Message(role="assistant", contents=[approval_request])
    prepared_request = client._prepare_message_for_openai(message_with_request)
    assert len(prepared_request) == 0  # Should be empty - approval content is skipped

    # Test that approval response is skipped
    message_with_response = Message(role="user", contents=[approval_response])
    prepared_response = client._prepare_message_for_openai(message_with_response)
    assert len(prepared_response) == 0  # Should be empty - approval content is skipped

    # Test with mixed content - approval should be skipped, text should remain
    mixed_message = Message(
        role="assistant",
        contents=[
            Content.from_text(text="I need approval for this action."),
            approval_request,
        ],
    )
    prepared_mixed = client._prepare_message_for_openai(mixed_message)
    assert len(prepared_mixed) == 1  # Only text content should remain
    assert prepared_mixed[0]["content"] == "I need approval for this action."


def test_mixed_approval_resume_roles_serialize_function_result_as_tool(
    openai_unit_test_env: dict[str, str],
) -> None:
    client = OpenAIChatCompletionClient()
    follow_up_request = Content.from_oauth_consent_request(consent_link="https://example.com/consent")
    follow_up_request.call_id = "call_paused"
    messages = [
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_completed", result="completed")],
        ),
        Message(role="assistant", contents=[follow_up_request]),
    ]

    prepared = client._prepare_messages_for_openai(messages)

    assert prepared == [
        {
            "role": "tool",
            "tool_call_id": "call_completed",
            "content": "completed",
        }
    ]


def test_usage_content_in_streaming_response(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that UsageContent is correctly parsed from streaming response with usage data."""
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
    from openai.types.completion_usage import CompletionUsage

    client = OpenAIChatCompletionClient()

    # Mock streaming chunk with usage data (typically last chunk)
    mock_usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
    )

    mock_chunk = ChatCompletionChunk(
        id="test-chunk",
        object="chat.completion.chunk",
        created=1234567890,
        model="gpt-4o",
        choices=[],  # Empty choices when sending usage
        usage=mock_usage,
    )

    update = client._parse_response_update_from_openai(mock_chunk)

    # Should have usage content
    assert len(update.contents) == 1
    assert update.contents[0].type == "usage"

    usage_content = update.contents[0]
    assert isinstance(usage_content.usage_details, dict)
    assert usage_content.usage_details["input_token_count"] == 100
    assert usage_content.usage_details["output_token_count"] == 50
    assert usage_content.usage_details["total_token_count"] == 150


def test_parse_usage_preserves_zero_valued_optional_token_details() -> None:
    """Test _parse_usage_from_openai preserves explicitly reported zero-valued token details."""
    client = OpenAIChatCompletionClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.prompt_tokens = 100
    mock_usage.completion_tokens = 50
    mock_usage.total_tokens = 150
    mock_usage.completion_tokens_details = MagicMock()
    mock_usage.completion_tokens_details.accepted_prediction_tokens = 0
    mock_usage.completion_tokens_details.audio_tokens = 0
    mock_usage.completion_tokens_details.reasoning_tokens = 0
    mock_usage.completion_tokens_details.rejected_prediction_tokens = 0
    mock_usage.prompt_tokens_details = MagicMock()
    mock_usage.prompt_tokens_details.audio_tokens = 0
    mock_usage.prompt_tokens_details.cached_tokens = 0

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore[arg-type]

    details_dict = cast("dict[str, Any]", details)
    assert details_dict["completion/accepted_prediction_tokens"] == 0
    assert details_dict["completion/audio_tokens"] == 0
    assert details_dict["completion/reasoning_tokens"] == 0
    assert details["reasoning_output_token_count"] == 0
    assert details_dict["completion/rejected_prediction_tokens"] == 0
    assert details_dict["prompt/audio_tokens"] == 0
    assert details_dict["prompt/cached_tokens"] == 0
    assert details["cache_read_input_token_count"] == 0


def test_parse_usage_with_cache_write_tokens() -> None:
    """Test _parse_usage_from_openai maps cache write tokens to standard and legacy keys."""
    client = OpenAIChatCompletionClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.prompt_tokens = 2000
    mock_usage.completion_tokens = 60
    mock_usage.total_tokens = 2060
    mock_usage.completion_tokens_details = None
    mock_usage.prompt_tokens_details = MagicMock()
    mock_usage.prompt_tokens_details.audio_tokens = None
    mock_usage.prompt_tokens_details.cached_tokens = 0
    mock_usage.prompt_tokens_details.cache_write_tokens = 1024

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore[arg-type]

    details_dict = cast("dict[str, Any]", details)
    assert details_dict["prompt/cache_write_tokens"] == 1024
    assert details["cache_creation_input_token_count"] == 1024
    assert details["cache_read_input_token_count"] == 0


def test_parse_usage_omits_missing_cache_write_tokens() -> None:
    """Test _parse_usage_from_openai omits cache write tokens when the provider does not report them."""
    client = OpenAIChatCompletionClient(model="test-model", api_key="test-key")

    mock_usage = MagicMock()
    mock_usage.prompt_tokens = 100
    mock_usage.completion_tokens = 20
    mock_usage.total_tokens = 120
    mock_usage.completion_tokens_details = None
    mock_usage.prompt_tokens_details = MagicMock(spec=["audio_tokens", "cached_tokens"])
    mock_usage.prompt_tokens_details.audio_tokens = None
    mock_usage.prompt_tokens_details.cached_tokens = 10

    details = client._parse_usage_from_openai(mock_usage)  # type: ignore[arg-type]

    assert "prompt/cache_write_tokens" not in details
    assert "cache_creation_input_token_count" not in details
    assert details["cache_read_input_token_count"] == 10


def test_streaming_chunk_with_usage_and_text(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that text content is not lost when usage data is in the same chunk.

    Some providers (e.g. Gemini) include both usage and text content in the
    same streaming chunk. See https://github.com/microsoft/agent-framework/issues/3434
    """
    from openai.types.chat.chat_completion_chunk import (
        ChatCompletionChunk,
        Choice,
        ChoiceDelta,
    )
    from openai.types.completion_usage import CompletionUsage

    client = OpenAIChatCompletionClient()

    mock_chunk = ChatCompletionChunk(
        id="test-chunk",
        object="chat.completion.chunk",
        created=1234567890,
        model="gemini-2.0-flash-lite",
        choices=[
            Choice(
                index=0,
                delta=ChoiceDelta(content="Hello world", role="assistant"),
                finish_reason=None,
            )
        ],
        usage=CompletionUsage(prompt_tokens=18, completion_tokens=5, total_tokens=23),
    )

    update = client._parse_response_update_from_openai(mock_chunk)

    # Should have BOTH text and usage content
    content_types = [c.type for c in update.contents]
    assert "text" in content_types, "Text content should not be lost when usage is present"
    assert "usage" in content_types, "Usage content should still be present"

    text_content = next(c for c in update.contents if c.type == "text")
    assert text_content.text == "Hello world"


def test_streaming_chunk_with_refusal(openai_unit_test_env: dict[str, str]) -> None:
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, Choice, ChoiceDelta

    client = OpenAIChatCompletionClient()
    chunk = ChatCompletionChunk(
        id="test-chunk",
        object="chat.completion.chunk",
        created=1234567890,
        model="gpt-4o",
        choices=[
            Choice(
                index=0,
                delta=ChoiceDelta(refusal="I cannot help.", role="assistant"),
                finish_reason=None,
            )
        ],
    )

    update = client._parse_response_update_from_openai(chunk)

    assert len(update.contents) == 1
    assert update.contents[0].type == "text"
    assert update.contents[0].text == "I cannot help."
    assert update.contents[0].additional_properties == {
        "core": {"model_output_kind": "refusal"},
        "model_output_kind": "refusal",
    }


def test_parse_text_with_refusal(openai_unit_test_env: dict[str, str]) -> None:
    """Test that refusal content is parsed correctly."""
    from openai.types.chat.chat_completion import ChatCompletion, Choice
    from openai.types.chat.chat_completion_message import ChatCompletionMessage

    client = OpenAIChatCompletionClient()

    # Mock response with refusal
    mock_response = ChatCompletion(
        id="test-response",
        object="chat.completion",
        created=1234567890,
        model="gpt-4o",
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content=None,
                    refusal="I cannot provide that information.",
                ),
                finish_reason="stop",
            )
        ],
    )

    response = client._parse_response_from_openai(mock_response, {})

    # Should have text content with refusal message
    assert len(response.messages) == 1
    message = response.messages[0]
    assert len(message.contents) == 1
    assert message.contents[0].type == "text"
    assert message.contents[0].text == "I cannot provide that information."
    assert message.contents[0].additional_properties == {
        "core": {"model_output_kind": "refusal"},
        "model_output_kind": "refusal",
    }


def test_parse_text_and_refusal_preserves_both(openai_unit_test_env: dict[str, str]) -> None:
    from openai.types.chat.chat_completion import ChatCompletion, Choice
    from openai.types.chat.chat_completion_message import ChatCompletionMessage

    client = OpenAIChatCompletionClient()
    response = ChatCompletion(
        id="test-response",
        object="chat.completion",
        created=1234567890,
        model="gpt-4o",
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="Partial answer.",
                    refusal="I cannot continue.",
                ),
                finish_reason="stop",
            )
        ],
    )

    parsed = client._parse_response_from_openai(response, {})

    assert [(content.text, content.additional_properties) for content in parsed.messages[0].contents] == [
        ("Partial answer.", {}),
        (
            "I cannot continue.",
            {"core": {"model_output_kind": "refusal"}, "model_output_kind": "refusal"},
        ),
    ]


def test_prepare_marked_refusal_uses_native_assistant_field_and_text_fallback(
    openai_unit_test_env: dict[str, str],
) -> None:
    client = OpenAIChatCompletionClient()
    refusal = Content.from_text(
        "I cannot help with that.",
        additional_properties={"model_output_kind": "refusal"},
    )

    assert client._prepare_message_for_openai(Message(role="assistant", contents=[refusal])) == [
        {"role": "assistant", "content": None, "refusal": "I cannot help with that."}
    ]
    assert client._prepare_message_for_openai(Message(role="user", contents=[refusal])) == [
        {"role": "user", "content": "I cannot help with that."}
    ]


def test_prepare_mixed_text_and_refusal_uses_one_assistant_message(
    openai_unit_test_env: dict[str, str],
) -> None:
    client = OpenAIChatCompletionClient()
    message = Message(
        role="assistant",
        contents=[
            Content.from_text("Partial answer."),
            Content.from_text(
                "I cannot continue.",
                additional_properties={"model_output_kind": "refusal"},
            ),
        ],
    )

    assert client._prepare_message_for_openai(message) == [
        {
            "role": "assistant",
            "content": "Partial answer.",
            "refusal": "I cannot continue.",
        }
    ]


def test_prepare_text_refusal_text_uses_one_assistant_message(
    openai_unit_test_env: dict[str, str],
) -> None:
    client = OpenAIChatCompletionClient()
    message = Message(
        role="assistant",
        contents=[
            Content.from_text("A"),
            Content.from_text("B", additional_properties={"model_output_kind": "refusal"}),
            Content.from_text("C"),
        ],
    )

    assert client._prepare_message_for_openai(message) == [
        {
            "role": "assistant",
            "content": "A\nC",
            "refusal": "B",
        }
    ]


def test_prepare_options_without_model(openai_unit_test_env: dict[str, str]) -> None:
    """Test that prepare_options raises error when model is not set."""
    client = OpenAIChatCompletionClient()
    cast(Any, client).model = None  # Remove model

    messages = [Message(role="user", contents=["test"])]

    with pytest.raises(ValueError, match="model must be a non-empty string"):
        client._prepare_options(messages, {})


def test_prepare_options_without_messages(openai_unit_test_env: dict[str, str]) -> None:
    """Test that prepare_options raises error when messages are missing."""
    from agent_framework.exceptions import ChatClientInvalidRequestException

    client = OpenAIChatCompletionClient()

    with pytest.raises(ChatClientInvalidRequestException, match="Messages are required"):
        client._prepare_options([], {})


def test_prepare_tools_with_web_search_no_location(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test preparing web search tool without user location."""
    client = OpenAIChatCompletionClient()

    # Web search tool using static method
    web_search_tool = OpenAIChatCompletionClient.get_web_search_tool()

    result = client._prepare_tools_for_openai([web_search_tool])

    # Should have empty web_search_options (no location)
    assert "web_search_options" in result
    assert result["web_search_options"] == {}


def test_prepare_tools_with_web_search_on_azure_raises(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that web search raises ValueError when configured with Azure endpoint."""
    client = OpenAIChatCompletionClient(
        azure_endpoint="https://test.openai.azure.com",
        model="gpt-4o-mini",
        api_key="test-key",
    )

    web_search_tool = OpenAIChatCompletionClient.get_web_search_tool()

    with pytest.raises(
        ValueError,
        match=re.escape(_AZURE_WEB_SEARCH_UNSUPPORTED_MSG),
    ):
        client._prepare_tools_for_openai([web_search_tool])


def test_prepare_tools_with_web_search_on_openai_allowed(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that web search works normally on non-Azure client."""
    client = OpenAIChatCompletionClient()

    web_search_tool = OpenAIChatCompletionClient.get_web_search_tool()

    result = client._prepare_tools_for_openai([web_search_tool])

    # Non-Azure client should include web_search_options
    assert "web_search_options" in result


def test_prepare_options_with_instructions(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that instructions are prepended as system message."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["Hello"])]
    options = {"instructions": "You are a helpful assistant."}

    prepared_options = client._prepare_options(messages, options)

    # Should have messages with system message prepended
    assert "messages" in prepared_options
    assert len(prepared_options["messages"]) == 2
    assert prepared_options["messages"][0]["role"] == "system"
    assert prepared_options["messages"][0]["content"] == "You are a helpful assistant."


def test_prepare_options_with_instructions_no_duplicate(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that duplicate system message from instructions is not added again.

    Regression test for https://github.com/microsoft/agent-framework/issues/5049
    """
    client = OpenAIChatCompletionClient()

    # Simulate messages that already contain the system instruction
    messages = [
        Message(role="system", contents=["You are a helpful assistant."]),
        Message(role="user", contents=["Hello"]),
    ]
    options = {"instructions": "You are a helpful assistant."}

    prepared_options = client._prepare_options(messages, options)

    # Should NOT duplicate the system message
    assert "messages" in prepared_options
    assert len(prepared_options["messages"]) == 2
    assert prepared_options["messages"][0]["role"] == "system"
    assert prepared_options["messages"][0]["content"] == "You are a helpful assistant."
    assert prepared_options["messages"][1]["role"] == "user"


def test_prepare_message_with_author_name(openai_unit_test_env: dict[str, str]) -> None:
    """Test that author_name is included in prepared message."""
    client = OpenAIChatCompletionClient()

    message = Message(
        role="user",
        author_name="TestUser",
        contents=[Content.from_text(text="Hello")],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["name"] == "TestUser"


def test_prepare_message_with_tool_result_author_name(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that author_name is not included for TOOL role messages."""
    client = OpenAIChatCompletionClient()

    # Tool messages should not have 'name' field (it's for function name instead)
    message = Message(
        role="tool",
        author_name="ShouldNotAppear",
        contents=[Content.from_function_result(call_id="call_123", result="result")],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    # Should not have 'name' field for tool messages
    assert "name" not in prepared[0]


def test_prepare_system_message_content_is_string(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that system message content is a plain string, not a list.

    Some OpenAI-compatible endpoints (e.g. NVIDIA NIM) reject system messages
    with list content. See https://github.com/microsoft/agent-framework/issues/1407
    """
    client = OpenAIChatCompletionClient()

    message = Message(role="system", contents=[Content.from_text(text="You are a helpful assistant.")])

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["role"] == "system"
    assert isinstance(prepared[0]["content"], str)
    assert prepared[0]["content"] == "You are a helpful assistant."


def test_prepare_developer_message_content_is_string(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that developer message content is a plain string, not a list."""
    client = OpenAIChatCompletionClient()

    message = Message(role="developer", contents=[Content.from_text(text="Follow these rules.")])

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["role"] == "developer"
    assert isinstance(prepared[0]["content"], str)
    assert prepared[0]["content"] == "Follow these rules."


def test_prepare_system_message_multiple_text_contents_joined(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that system messages with multiple text contents are joined into a single string."""
    client = OpenAIChatCompletionClient()

    message = Message(
        role="system",
        contents=[
            Content.from_text(text="You are a helpful assistant."),
            Content.from_text(text="Be concise."),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["role"] == "system"
    assert isinstance(prepared[0]["content"], str)
    assert prepared[0]["content"] == "You are a helpful assistant.\nBe concise."


def test_prepare_user_message_text_content_is_string(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that text-only user message content is flattened to a plain string.

    Some OpenAI-compatible endpoints (e.g. Foundry Local) cannot deserialize
    the list format. See https://github.com/microsoft/agent-framework/issues/4084
    """
    client = OpenAIChatCompletionClient()

    message = Message(role="user", contents=[Content.from_text(text="Hello")])

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["role"] == "user"
    assert isinstance(prepared[0]["content"], str)
    assert prepared[0]["content"] == "Hello"


def test_prepare_user_message_multimodal_content_remains_list(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Supported text and image parts from one user message stay together and in order."""
    client = OpenAIChatCompletionClient()

    message = Message(
        role="user",
        contents=[
            Content.from_uri(uri="https://example.com/image.png", media_type="image/png"),
            Content.from_text(text="What's in this image?"),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["role"] == "user"
    assert prepared[0]["content"] == [
        {
            "type": "image_url",
            "image_url": {"url": "https://example.com/image.png"},
        },
        {"type": "text", "text": "What's in this image?"},
    ]


def test_prepare_user_message_mixed_content_preserves_order(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Text and image parts surrounding each other retain their original order."""
    client = OpenAIChatCompletionClient()

    message = Message(
        role="user",
        contents=[
            Content.from_text("before"),
            Content.from_uri(uri="https://example.com/image.png", media_type="image/png"),
            Content.from_text("after"),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["content"] == [
        {"type": "text", "text": "before"},
        {
            "type": "image_url",
            "image_url": {"url": "https://example.com/image.png"},
        },
        {"type": "text", "text": "after"},
    ]


def test_prepare_user_message_with_audio_keeps_parts_separate(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Supported audio keeps a mixed user turn on the per-content serialization path."""
    client = OpenAIChatCompletionClient()
    # A mono 8-bit PCM WAV with eight silent samples.
    wav_base64 = "UklGRiwAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQgAAACAgICAgICAgA=="
    message = Message(
        role="user",
        contents=[
            Content.from_text("Describe these inputs"),
            Content.from_uri(uri="https://example.com/image.png", media_type="image/png"),
            Content.from_uri(uri=f"data:audio/wav;base64,{wav_base64}", media_type="audio/wav"),
        ],
    )

    assert client._prepare_message_for_openai(message) == [
        {"role": "user", "content": "Describe these inputs"},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}]},
        {"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": wav_base64, "format": "wav"}}]},
    ]


def test_prepare_user_message_text_only_parts_keep_existing_shape(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Text-only messages keep the existing one-string-per-content-item behavior."""
    client = OpenAIChatCompletionClient()

    prepared = client._prepare_message_for_openai(
        Message(role="user", contents=[Content.from_text("first"), Content.from_text("second")])
    )

    assert [message["content"] for message in prepared] == ["first", "second"]


def test_prepare_user_message_multimodal_content_preserves_prompt_cache_metadata(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Grouping user text and image parts preserves each part's cache breakpoint."""
    client = OpenAIChatCompletionClient()
    text = Content.from_text(
        "Look here",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )
    image = Content.from_uri(
        uri="https://example.com/image.png",
        media_type="image/png",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )

    prepared = client._prepare_message_for_openai(Message(role="user", contents=[text, image]))

    assert len(prepared) == 1
    assert prepared[0]["content"] == [
        {
            "type": "text",
            "text": "Look here",
            "prompt_cache_breakpoint": {"mode": "explicit"},
        },
        {
            "type": "image_url",
            "image_url": {"url": "https://example.com/image.png"},
            "prompt_cache_breakpoint": {"mode": "explicit"},
        },
    ]


def test_prepare_assistant_message_text_content_is_string(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that text-only assistant message content is flattened to a plain string."""
    client = OpenAIChatCompletionClient()

    message = Message(role="assistant", contents=[Content.from_text(text="Sure, I can help.")])

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert prepared[0]["role"] == "assistant"
    assert isinstance(prepared[0]["content"], str)
    assert prepared[0]["content"] == "Sure, I can help."


def test_tool_choice_required_with_function_name(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that tool_choice with required mode and function name is correctly prepared."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    options = {
        "tools": [get_weather],
        "tool_choice": {"mode": "required", "required_function_name": "get_weather"},
    }

    prepared_options = client._prepare_options(messages, options)

    # Should format tool_choice correctly
    assert "tool_choice" in prepared_options
    assert prepared_options["tool_choice"]["type"] == "function"
    assert prepared_options["tool_choice"]["function"]["name"] == "get_weather"


def test_tool_choice_allowed_tools_falls_back_to_mode(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that tool_choice with allowed_tools falls back to plain mode (Chat Completions API unsupported)."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    options = {
        "tools": [get_weather],
        "tool_choice": {"mode": "auto", "allowed_tools": ["get_weather"]},
    }

    prepared_options = client._prepare_options(messages, options)

    assert prepared_options["tool_choice"] == "auto"


def test_tool_choice_allowed_tools_required_mode_falls_back(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that tool_choice with allowed_tools and required mode falls back to 'required'."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    options = {
        "tools": [get_weather],
        "tool_choice": {"mode": "required", "allowed_tools": ["get_weather"]},
    }

    prepared_options = client._prepare_options(messages, options)

    assert prepared_options["tool_choice"] == "required"


def test_tool_choice_auto_dict_without_allowed_tools(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that tool_choice dict with mode auto and no allowed_tools falls through to plain 'auto'."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    options = {
        "tools": [get_weather],
        "tool_choice": {"mode": "auto"},
    }

    prepared_options = client._prepare_options(messages, options)

    assert prepared_options["tool_choice"] == "auto"


def test_response_format_dict_passthrough(openai_unit_test_env: dict[str, str]) -> None:
    """Test that response_format as dict is passed through directly."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    custom_format = {
        "type": "json_schema",
        "json_schema": {"name": "Test", "schema": {"type": "object"}},
    }
    options = {"response_format": custom_format}

    prepared_options = client._prepare_options(messages, options)

    # Should pass through the dict directly
    assert prepared_options["response_format"] == custom_format


def test_response_format_raw_schema_dict_is_wrapped(openai_unit_test_env: dict[str, str]) -> None:
    """A raw JSON-Schema dict is wrapped in the json_schema envelope (parity with the Responses client)."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    raw_schema = {
        "type": "object",
        "properties": {"word": {"type": "string"}},
        "required": ["word"],
    }

    prepared_options = client._prepare_options(messages, {"response_format": raw_schema})

    assert prepared_options["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "response",
            "schema": {
                "type": "object",
                "properties": {"word": {"type": "string"}},
                "required": ["word"],
                "additionalProperties": False,
            },
            "strict": True,
        },
    }


def test_response_format_raw_schema_title_becomes_name(openai_unit_test_env: dict[str, str]) -> None:
    """A raw schema's title is popped into the envelope name (strict mode rejects unknown keys)."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    raw_schema = {"type": "object", "title": "Word", "properties": {"word": {"type": "string"}}}

    prepared_options = client._prepare_options(messages, {"response_format": raw_schema})

    wrapped = prepared_options["response_format"]
    assert wrapped["json_schema"]["name"] == "Word"
    assert "title" not in wrapped["json_schema"]["schema"]


def test_response_format_json_object_dict_passthrough(openai_unit_test_env: dict[str, str]) -> None:
    """Valid non-json_schema response_format types still pass through unchanged."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]

    prepared_options = client._prepare_options(messages, {"response_format": {"type": "json_object"}})

    assert prepared_options["response_format"] == {"type": "json_object"}


def test_parse_response_with_dict_response_format(openai_unit_test_env: dict[str, str]) -> None:
    """Chat completions should parse dict response_format values into response.value."""
    client = OpenAIChatCompletionClient()
    response = client._parse_response_from_openai(
        ChatCompletion(
            id="test-response",
            object="chat.completion",
            created=1234567890,
            model="gpt-4o-mini",
            choices=[
                Choice(
                    index=0,
                    message=ChatCompletionMessage(role="assistant", content='{"answer": "Hello"}'),
                    finish_reason="stop",
                )
            ],
        ),
        options={"response_format": {"type": "object", "properties": {"answer": {"type": "string"}}}},
    )

    assert response.value is not None
    assert isinstance(response.value, dict)
    assert response.value["answer"] == "Hello"


def test_multiple_function_calls_in_single_message(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that multiple function calls in a message are correctly prepared."""
    client = OpenAIChatCompletionClient()

    # Create message with multiple function calls
    message = Message(
        role="assistant",
        contents=[
            Content.from_function_call(call_id="call_1", name="func_1", arguments='{"a": 1}'),
            Content.from_function_call(call_id="call_2", name="func_2", arguments='{"b": 2}'),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    # Should have one message with multiple tool_calls
    assert len(prepared) == 1
    assert "tool_calls" in prepared[0]
    assert len(prepared[0]["tool_calls"]) == 2
    assert prepared[0]["tool_calls"][0]["id"] == "call_1"
    assert prepared[0]["tool_calls"][1]["id"] == "call_2"


def test_prepare_options_removes_parallel_tool_calls_when_no_tools(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that parallel_tool_calls is removed when no tools are present."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    options = {"allow_multiple_tool_calls": True}

    prepared_options = client._prepare_options(messages, options)

    # Should not have parallel_tool_calls when no tools
    assert "parallel_tool_calls" not in prepared_options


def test_openai_chat_completion_options_declares_verbosity_field() -> None:
    """OpenAIChatCompletionOptions declares verbosity as a typed Literal field."""
    from typing import get_args, get_type_hints

    from agent_framework_openai import OpenAIChatCompletionOptions

    annotations = get_type_hints(OpenAIChatCompletionOptions)
    assert "verbosity" in annotations
    assert {"low", "medium", "high"} <= set(get_args(annotations["verbosity"]))


def test_prepare_options_forwards_verbosity(openai_unit_test_env: dict[str, str]) -> None:
    """Verbosity passes through unchanged for the Chat Completions API."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    prepared_options = client._prepare_options(messages, {"verbosity": "low"})

    assert prepared_options["verbosity"] == "low"


def test_prepare_options_excludes_conversation_id(openai_unit_test_env: dict[str, str]) -> None:
    """Test that conversation_id is excluded from prepared options for chat completions."""
    client = OpenAIChatCompletionClient()

    messages = [Message(role="user", contents=["test"])]
    options = {"conversation_id": "12345", "temperature": 0.7}

    prepared_options = client._prepare_options(messages, options)

    # conversation_id is not a valid parameter for AsyncCompletions.create()
    assert "conversation_id" not in prepared_options
    # Other options should still be present
    assert prepared_options["temperature"] == 0.7


async def test_streaming_exception_handling(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Test that streaming errors are properly handled."""
    client = OpenAIChatCompletionClient()
    messages = [Message(role="user", contents=["test"])]

    # Create a mock error during streaming
    mock_error = Exception("Streaming error")

    with (
        patch.object(client.client.chat.completions, "create", side_effect=mock_error),
        pytest.raises(ChatClientException),
    ):
        async for _ in client._inner_get_response(messages=messages, stream=True, options={}):  # type: ignore
            pass


def _make_content_chunk(text: str) -> Any:
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

    return ChatCompletionChunk.model_validate({
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": "test-model",
        "id": "stream-close",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": text},
                "finish_reason": None,
            }
        ],
    })


async def test_streaming_final_response_preserves_latest_logprobs_across_null_chunks(
    openai_unit_test_env: dict[str, str],
) -> None:
    """The final aggregate keeps the latest token logprobs when later chunks omit them."""
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

    client = OpenAIChatCompletionClient()
    first_logprobs = {"content": [{"token": "hel", "bytes": [104, 101, 108], "logprob": -0.1, "top_logprobs": []}]}
    latest_logprobs = {"content": [{"token": "lo", "bytes": [108, 111], "logprob": -0.2, "top_logprobs": []}]}

    def make_chunk(
        *,
        delta: dict[str, str],
        logprobs: dict[str, Any] | None,
        finish_reason: str | None = None,
    ) -> ChatCompletionChunk:
        return ChatCompletionChunk.model_validate({
            "id": "stream-logprobs",
            "object": "chat.completion.chunk",
            "created": 1234567890,
            "model": "test-model",
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                    "logprobs": logprobs,
                }
            ],
        })

    sdk_stream = _FakeAsyncStream([
        make_chunk(delta={"role": "assistant"}, logprobs=None),
        make_chunk(delta={"content": "hel"}, logprobs=first_logprobs),
        make_chunk(delta={}, logprobs=None),
        make_chunk(delta={"content": "lo"}, logprobs=latest_logprobs),
        make_chunk(delta={}, logprobs=None, finish_reason="stop"),
    ])

    async def create(**kwargs: Any) -> Any:
        return sdk_stream

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        response = await client.get_response(
            messages=[Message(role="user", contents=["test"])],
            stream=True,
            options={"logprobs": True},
        ).get_final_response()

    assert response.text == "hello"
    assert response.additional_properties["logprobs"].model_dump(exclude_none=True) == latest_logprobs


async def test_streaming_final_response_without_logprobs_has_no_logprobs_metadata(
    openai_unit_test_env: dict[str, str],
) -> None:
    """A stream without token probabilities completes normally and exposes no logprobs metadata."""
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

    client = OpenAIChatCompletionClient()
    terminal_chunk = ChatCompletionChunk.model_validate({
        "id": "stream-no-logprobs",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": "test-model",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop", "logprobs": None}],
    })
    sdk_stream = _FakeAsyncStream([_make_content_chunk("ordinary "), _make_content_chunk("text"), terminal_chunk])

    async def create(**kwargs: Any) -> Any:
        return sdk_stream

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        response = await client.get_response(
            messages=[Message(role="user", contents=["test"])],
            stream=True,
        ).get_final_response()

    assert response.text == "ordinary text"
    assert "logprobs" not in response.additional_properties


async def test_streaming_closes_provider_stream_when_consumer_stops_early(
    openai_unit_test_env: dict[str, str],
) -> None:
    """An early consumer exit must close the SDK stream, not leave it to GC (#8762)."""
    client = OpenAIChatCompletionClient()
    sdk_stream = _FakeAsyncStream([_make_content_chunk("hello"), _make_content_chunk("world")])

    async def create(**kwargs: Any) -> Any:
        return sdk_stream

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        stream = client._inner_get_response(messages=[Message(role="user", contents=["test"])], stream=True, options={})
        assert isinstance(stream, ResponseStream)
        # No manual close(): the async-with protocol is what an early break
        # relies on to release the provider stream.
        async with stream:
            async for _ in stream:
                break

    assert sdk_stream.closed


async def test_streaming_closes_provider_stream_when_transform_hook_raises(
    openai_unit_test_env: dict[str, str],
) -> None:
    """A hook failing after a yielded update must also close the SDK stream (#8762)."""
    client = OpenAIChatCompletionClient()
    sdk_stream = _FakeAsyncStream([_make_content_chunk("hello"), _make_content_chunk("world")])

    async def create(**kwargs: Any) -> Any:
        return sdk_stream

    def failing_hook(update: Any) -> Any:
        raise RuntimeError("hook blew up")

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        stream = client._inner_get_response(messages=[Message(role="user", contents=["test"])], stream=True, options={})
        assert isinstance(stream, ResponseStream)
        stream._transform_hooks.append(failing_hook)
        with pytest.raises(RuntimeError, match="hook blew up"):
            async for _ in stream:
                pass

    assert sdk_stream.closed


async def test_streaming_closes_provider_stream_on_cancellation(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Cancellation after a yielded update must close the SDK stream too (#8762)."""
    client = OpenAIChatCompletionClient()
    sdk_stream = _FakeAsyncStream([_make_content_chunk("hello"), _make_content_chunk("world")])

    async def create(**kwargs: Any) -> Any:
        return sdk_stream

    async def cancelling_hook(update: Any) -> Any:
        raise asyncio.CancelledError

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        stream = client._inner_get_response(messages=[Message(role="user", contents=["test"])], stream=True, options={})
        assert isinstance(stream, ResponseStream)
        stream._transform_hooks.append(cancelling_hook)
        with pytest.raises(asyncio.CancelledError):
            async for _ in stream:
                pass

    assert sdk_stream.closed


async def test_streaming_closes_provider_stream_on_completion(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Full consumption closes the SDK stream too, not just early exits."""
    client = OpenAIChatCompletionClient()
    sdk_stream = _FakeAsyncStream([_make_content_chunk("done")])

    async def create(**kwargs: Any) -> Any:
        return sdk_stream

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        stream = client._inner_get_response(messages=[Message(role="user", contents=["test"])], stream=True, options={})
        assert isinstance(stream, ResponseStream)
        async for _ in stream:
            pass

    assert sdk_stream.closed


async def test_streaming_feature_is_marked_when_request_is_sent(
    openai_unit_test_env: dict[str, str],
) -> None:
    client = OpenAIChatCompletionClient()
    with telemetry._feature_mask_lock:
        telemetry._feature_mask = 0

    async def create(**kwargs: Any) -> Any:
        return _FakeAsyncStream([])

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        stream = client._inner_get_response(
            messages=[Message(role="user", contents=["test"])],
            stream=True,
            options={},
        )
        assert isinstance(stream, ResponseStream)
        token = telemetry.get_feature_token()
        assert token is None or not int(token.split(".", 1)[1], 16) & (1 << FeatureIndex.OPENAI)

        mark_feature_used(CoreFeatureIndex.CORE_AGENT)
        async for _ in stream:
            pass

    token = telemetry.get_feature_token()
    assert token is not None
    mask = int(token.split(".", 1)[1], 16)
    assert mask & (1 << FeatureIndex.OPENAI)
    assert mask & (1 << CoreFeatureIndex.CORE_AGENT)


# region Integration Tests


class OutputStruct(BaseModel):
    """A structured output for testing purposes."""

    location: str
    weather: str | None = None


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_openai_integration_tests_disabled
@pytest.mark.parametrize(
    "option_name,option_value,needs_validation",
    [
        # Simple ChatOptions - just verify they don't fail
        param("temperature", 0.7, False, id="temperature"),
        param("top_p", 0.9, False, id="top_p"),
        param("max_tokens", 500, False, id="max_tokens"),
        param("seed", 123, False, id="seed"),
        param("user", "test-user-id", False, id="user"),
        param("frequency_penalty", 0.5, False, id="frequency_penalty"),
        param("presence_penalty", 0.3, False, id="presence_penalty"),
        param("stop", ["END"], False, id="stop"),
        param("allow_multiple_tool_calls", True, False, id="allow_multiple_tool_calls"),
        # OpenAIChatCompletionOptions - just verify they don't fail
        param("logit_bias", {"50256": -1}, False, id="logit_bias"),
        param(
            "prediction",
            {"type": "content", "content": "hello world"},
            False,
            id="prediction",
        ),
        # Complex options requiring output validation
        param("tools", [get_weather], True, id="tools_function"),
        param("tool_choice", "auto", True, id="tool_choice_auto"),
        param("tool_choice", "none", True, id="tool_choice_none"),
        param("tool_choice", "required", False, id="tool_choice_required_any"),
        param(
            "tool_choice",
            {"mode": "required", "required_function_name": "get_weather"},
            False,
            id="tool_choice_required",
        ),
        param(
            "tool_choice",
            {"mode": "auto", "allowed_tools": ["get_weather"]},
            False,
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
    """Parametrized test covering all ChatOptions and OpenAIChatCompletionOptions.

    Tests both streaming and non-streaming modes for each option to ensure
    they don't cause failures. Options marked with needs_validation also
    check that the feature actually works correctly.
    """
    client = OpenAIChatCompletionClient()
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
        await cast(Any, client)
        .get_response(
            messages=messages,
            stream=True,
            options=options,
        )
        .get_final_response()
    )

    assert response is not None
    assert isinstance(response, ChatResponse)
    assert response.messages is not None
    if not option_name.startswith("tool_choice") and (
        (isinstance(option_value, str) and option_value != "required")
        or (isinstance(option_value, dict) and option_value.get("mode") != "required")
    ):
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
async def test_integration_web_search() -> None:
    client = OpenAIChatCompletionClient(model="gpt-5-search-api")

    for streaming in [False, True]:
        # Use static method for web search tool
        web_search_tool = OpenAIChatCompletionClient.get_web_search_tool()
        weather_content: dict[str, Any] = {
            "messages": [
                Message(
                    role="user",
                    contents=["Who are the main characters of Kpop Demon Hunters? Do a web search to find the answer."],
                )
            ],
            "options": {
                "tool_choice": "auto",
                "tools": [web_search_tool],
            },
        }
        if streaming:
            response = await client.get_response(stream=True, **weather_content).get_final_response()
        else:
            response = await client.get_response(**weather_content)

        assert response is not None
        assert isinstance(response, ChatResponse)
        assert "Rumi" in response.text
        assert "Mira" in response.text
        assert "Zoey" in response.text

        # Test that the client will use the web search tool with location
        web_search_tool_with_location = OpenAIChatCompletionClient.get_web_search_tool(
            web_search_options={
                "user_location": {
                    "type": "approximate",
                    "approximate": {"country": "US", "city": "Seattle"},
                },
            }
        )
        content: dict[str, Any] = {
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
        if streaming:
            response = await client.get_response(stream=True, **content).get_final_response()
        else:
            response = await client.get_response(**content)
        assert response.text is not None


# region Tests for #5732 — streaming chunk with null delta


def test_streaming_chunk_with_null_delta_is_skipped(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Regression test for #5732: non-compliant providers send delta=null on finish chunks.

    Some OpenAI-compatible providers (e.g. Azure OpenAI with certain configs) send
    ``"delta": null`` instead of the spec-compliant ``"delta": {}`` on the final
    finish-reason chunk.  This used to raise ``AttributeError: 'NoneType' object
    has no attribute 'content'``.
    """
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, Choice

    client = OpenAIChatCompletionClient()

    # Simulate a finish chunk where delta is None (non-compliant provider behaviour).
    mock_chunk = ChatCompletionChunk.model_construct(
        id="test-chunk-finish",
        object="chat.completion.chunk",
        created=1234567890,
        model="gpt-4.1",
        choices=[
            Choice.model_construct(
                index=0,
                delta=None,  # type: ignore[arg-type]
                finish_reason="stop",
            )
        ],
        usage=None,
    )

    # Should not raise AttributeError
    update = client._parse_response_update_from_openai(mock_chunk)

    assert update.finish_reason == "stop"
    assert update.contents == []


def test_streaming_chunk_with_null_delta_preserves_finish_reason(
    openai_unit_test_env: dict[str, str],
) -> None:
    """finish_reason must be captured even when delta is None.

    Ensures the ``continue`` guard does not skip finish_reason extraction.
    """
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, Choice

    client = OpenAIChatCompletionClient()

    mock_chunk = ChatCompletionChunk.model_construct(
        id="test-chunk-length",
        object="chat.completion.chunk",
        created=1234567890,
        model="gpt-4.1",
        choices=[
            Choice.model_construct(
                index=0,
                delta=None,  # type: ignore[arg-type]
                finish_reason="length",
            )
        ],
        usage=None,
    )

    update = client._parse_response_update_from_openai(mock_chunk)

    assert update.finish_reason == "length"
    assert update.contents == []


def test_streaming_chunk_with_empty_delta_is_not_skipped(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Spec-compliant finish chunks with an empty delta object must still be processed.

    The OpenAI spec sends ``"delta": {}`` (not null) on finish chunks.  These
    should pass through without error and produce no content.
    """
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, Choice, ChoiceDelta

    client = OpenAIChatCompletionClient()

    mock_chunk = ChatCompletionChunk(
        id="test-chunk-empty-delta",
        object="chat.completion.chunk",
        created=1234567890,
        model="gpt-4o",
        choices=[
            Choice(
                index=0,
                delta=ChoiceDelta(),
                finish_reason="stop",
            )
        ],
    )

    update = client._parse_response_update_from_openai(mock_chunk)

    assert update.finish_reason == "stop"
    assert update.contents == []


def test_streaming_chunk_with_null_delta_and_usage(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Usage data in the same chunk as a null delta must still be recorded."""
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, Choice
    from openai.types.completion_usage import CompletionUsage

    client = OpenAIChatCompletionClient()

    mock_chunk = ChatCompletionChunk.model_construct(
        id="test-chunk-usage-null-delta",
        object="chat.completion.chunk",
        created=1234567890,
        model="gpt-4.1",
        choices=[
            Choice.model_construct(
                index=0,
                delta=None,  # type: ignore[arg-type]
                finish_reason="stop",
            )
        ],
        usage=CompletionUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )

    update = client._parse_response_update_from_openai(mock_chunk)

    assert update.finish_reason == "stop"
    content_types = [c.type for c in update.contents]
    assert "usage" in content_types
    assert "text" not in content_types


def test_streaming_chunk_with_null_delta_no_tool_calls_parsed(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Tool-call parsing must be skipped when delta is None."""
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, Choice

    client = OpenAIChatCompletionClient()

    mock_chunk = ChatCompletionChunk.model_construct(
        id="test-chunk-no-tools",
        object="chat.completion.chunk",
        created=1234567890,
        model="gpt-4.1",
        choices=[
            Choice.model_construct(
                index=0,
                delta=None,  # type: ignore[arg-type]
                finish_reason="tool_calls",
            )
        ],
        usage=None,
    )

    update = client._parse_response_update_from_openai(mock_chunk)

    assert update.finish_reason == "tool_calls"
    assert not any(c.type == "function_call" for c in update.contents)


def test_streaming_tool_call_preserves_choice_local_index_scope(
    openai_unit_test_env: dict[str, str],
) -> None:
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

    client = OpenAIChatCompletionClient()
    chunk = ChatCompletionChunk.model_validate({
        "id": "test-tool-chunk",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call-a",
                            "type": "function",
                            "function": {"name": "first", "arguments": ""},
                        }
                    ]
                },
                "finish_reason": None,
            },
            {
                "index": 1,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call-b",
                            "type": "function",
                            "function": {"name": "second", "arguments": ""},
                        }
                    ]
                },
                "finish_reason": None,
            },
        ],
    })

    update = client._parse_response_update_from_openai(chunk)
    function_calls = [content for content in update.contents if content.type == "function_call"]

    assert [content.additional_properties["tool_call_index"] for content in function_calls] == [0, 0]
    assert [content.additional_properties["tool_call_choice_index"] for content in function_calls] == [0, 1]


async def test_streaming_tool_call_identity_is_request_local_and_scoped_by_choice_index(
    openai_unit_test_env: dict[str, str],
) -> None:
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

    client = RawOpenAIChatCompletionClient()

    def chunks() -> list[ChatCompletionChunk]:
        common = {
            "object": "chat.completion.chunk",
            "created": 1234567890,
            "model": "test-model",
        }
        return [
            ChatCompletionChunk.model_validate({
                **common,
                "id": "opening",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "reused-provider-id",
                                    "type": "function",
                                    "function": {"name": "first", "arguments": '{"a":'},
                                },
                                {
                                    "index": 1,
                                    "id": "reused-provider-id",
                                    "type": "function",
                                    "function": {"name": "second", "arguments": '{"b":'},
                                },
                            ]
                        },
                        "finish_reason": None,
                    },
                    {
                        "index": 1,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "reused-provider-id",
                                    "type": "function",
                                    "function": {"name": "third", "arguments": '{"c":'},
                                }
                            ]
                        },
                        "finish_reason": None,
                    },
                ],
            }),
            ChatCompletionChunk.model_validate({
                **common,
                "id": "continuation",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "type": "function", "function": {"arguments": "1}"}},
                                {"index": 1, "type": "function", "function": {"arguments": "2}"}},
                            ]
                        },
                        "finish_reason": None,
                    },
                    {
                        "index": 1,
                        "delta": {"tool_calls": [{"index": 0, "type": "function", "function": {"arguments": "3}"}}]},
                        "finish_reason": None,
                    },
                ],
            }),
        ]

    async def create(**kwargs: Any) -> Any:
        return _FakeAsyncStream(chunks())

    request_occurrence_ids: list[dict[tuple[int, int], str | None]] = []
    with patch.object(client.client.chat.completions, "create", side_effect=create):
        for _ in range(2):
            response_stream = client._inner_get_response(
                messages=[Message(role="user", contents=["test"])], stream=True, options={}
            )
            assert isinstance(response_stream, ResponseStream)
            calls = [
                content
                async for update in response_stream
                for content in update.contents
                if content.type == "function_call"
            ]
            by_index: dict[tuple[int, int], list[Content]] = {}
            for call in calls:
                key = (
                    call.additional_properties["tool_call_choice_index"],
                    call.additional_properties["tool_call_index"],
                )
                by_index.setdefault(key, []).append(call)

            assert set(by_index) == {(0, 0), (0, 1), (1, 0)}
            assert all(len(fragments) == 2 for fragments in by_index.values())
            assert all(
                fragments[0].id == fragments[1].id
                and fragments[0].call_id == fragments[1].call_id == "reused-provider-id"
                for fragments in by_index.values()
            )
            occurrence_ids = {key: fragments[0].id for key, fragments in by_index.items()}
            assert len(set(occurrence_ids.values())) == 3
            final_response = await response_stream.get_final_response()
            final_calls = [
                content
                for message in final_response.messages
                for content in message.contents
                if content.type == "function_call"
            ]
            assert [(call.name, call.call_id, call.parse_arguments()) for call in final_calls] == [
                ("first", "reused-provider-id", {"a": 1}),
                ("second", "reused-provider-id", {"b": 2}),
                ("third", "reused-provider-id", {"c": 3}),
            ]
            request_occurrence_ids.append(occurrence_ids)

    assert set(request_occurrence_ids[0].values()).isdisjoint(request_occurrence_ids[1].values())


async def test_streaming_tool_call_adopts_late_provider_id_without_changing_occurrence(
    openai_unit_test_env: dict[str, str],
) -> None:
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

    client = RawOpenAIChatCompletionClient()
    common = {
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": "test-model",
    }
    chunks = [
        ChatCompletionChunk.model_validate({
            **common,
            "id": "opening",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "type": "function",
                                "function": {"name": "lookup", "arguments": '{"value":'},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }),
        ChatCompletionChunk.model_validate({
            **common,
            "id": "continuation",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "late-service-id",
                                "type": "function",
                                "function": {"arguments": "1}"},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }),
    ]

    async def create(**kwargs: Any) -> Any:
        return _FakeAsyncStream(chunks)

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        response_stream = client._inner_get_response(
            messages=[Message(role="user", contents=["test"])], stream=True, options={}
        )
        assert isinstance(response_stream, ResponseStream)
        fragments = [
            content
            async for update in response_stream
            for content in update.contents
            if content.type == "function_call"
        ]

    assert len(fragments) == 2
    assert fragments[0].id
    assert fragments[0].id == fragments[1].id
    assert [fragment.call_id for fragment in fragments] == ["", "late-service-id"]
    final_response = await response_stream.get_final_response()
    final_calls = [
        content
        for message in final_response.messages
        for content in message.contents
        if content.type == "function_call"
    ]
    assert [(call.id, call.call_id, call.name, call.parse_arguments()) for call in final_calls] == [
        (fragments[0].id, "late-service-id", "lookup", {"value": 1})
    ]


# endregion


# region Prompt cache breakpoints and options


def test_prepare_message_text_prompt_cache_breakpoint_keeps_parts() -> None:
    """A text part with a breakpoint stays in list form and carries the key."""
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    content = Content.from_text(
        "stable prefix",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )
    msgs = client._prepare_message_for_openai(Message(role="user", contents=[content]))
    assert isinstance(msgs[0]["content"], list)
    assert msgs[0]["content"][0] == {
        "type": "text",
        "text": "stable prefix",
        "prompt_cache_breakpoint": {"mode": "explicit"},
    }


def test_prepare_message_text_without_breakpoint_flattens_to_string() -> None:
    """Text-only content without a breakpoint keeps the plain-string form."""
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    msgs = client._prepare_message_for_openai(Message(role="user", contents=[Content.from_text("hello")]))
    assert msgs[0]["content"] == "hello"


def test_prepare_message_system_prompt_cache_breakpoint_keeps_parts() -> None:
    """A system message with a breakpoint keeps typed content parts."""
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    content = Content.from_text(
        "system prefix",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )
    msgs = client._prepare_message_for_openai(Message(role="system", contents=[content]))
    assert isinstance(msgs[0]["content"], list)
    assert msgs[0]["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}


def test_prepare_message_system_without_breakpoint_keeps_string_form() -> None:
    """System messages without a breakpoint keep the joined-string form."""
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    msgs = client._prepare_message_for_openai(Message(role="system", contents=[Content.from_text("plain system")]))
    assert msgs[0]["content"] == "plain system"


def test_prepare_message_system_non_mapping_breakpoint_stays_string_form() -> None:
    """A non-mapping breakpoint value must not switch a system message to list content.

    Only a mapping value is a real breakpoint, so a malformed value leaves the message
    in its default plain-string form rather than an empty shape change.
    """
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    content = Content.from_text("system prefix", additional_properties={"prompt_cache_breakpoint": "explicit"})
    msgs = client._prepare_message_for_openai(Message(role="system", contents=[content]))
    assert msgs[0]["content"] == "system prefix"
    assert "prompt_cache_breakpoint" not in json.dumps(msgs)


def test_prepare_message_developer_prompt_cache_breakpoint_keeps_parts() -> None:
    """A developer message with a breakpoint keeps typed content parts, like system."""
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    content = Content.from_text(
        "developer prefix",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )
    msgs = client._prepare_message_for_openai(Message(role="developer", contents=[content]))
    assert isinstance(msgs[0]["content"], list)
    assert msgs[0]["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}


def test_prepare_message_developer_non_mapping_breakpoint_stays_string_form() -> None:
    """A non-mapping breakpoint value must not switch a developer message to list content."""
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    content = Content.from_text("developer prefix", additional_properties={"prompt_cache_breakpoint": "explicit"})
    msgs = client._prepare_message_for_openai(Message(role="developer", contents=[content]))
    assert msgs[0]["content"] == "developer prefix"
    assert "prompt_cache_breakpoint" not in json.dumps(msgs)


def test_prepare_message_user_non_mapping_breakpoint_stays_string_form() -> None:
    """A non-mapping breakpoint value on a user message flattens to a string, same as the other roles."""
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    content = Content.from_text("user prefix", additional_properties={"prompt_cache_breakpoint": "explicit"})
    msgs = client._prepare_message_for_openai(Message(role="user", contents=[content]))
    assert msgs[0]["content"] == "user prefix"
    assert "prompt_cache_breakpoint" not in json.dumps(msgs)


def test_prepare_content_for_openai_image_prompt_cache_breakpoint() -> None:
    """An image part carries an explicit prompt cache breakpoint onto the request."""
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    image = Content.from_uri(
        uri="https://example.com/x.png",
        media_type="image/png",
        additional_properties={"prompt_cache_breakpoint": {"mode": "explicit"}},
    )
    part = client._prepare_content_for_openai(image)
    assert part["type"] == "image_url"
    assert part["prompt_cache_breakpoint"] == {"mode": "explicit"}


def test_prepare_options_prompt_cache_options_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    """Request-level prompt_cache_options reaches the Chat Completions run options."""
    import agent_framework_openai._chat_completion_client as chat_completion_module

    monkeypatch.setattr(chat_completion_module, "_prompt_cache_options_supported", True)
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    run_options = client._prepare_options(
        [Message(role="user", contents=[Content.from_text("hi")])],
        {"model": "test-model", "prompt_cache_options": {"mode": "explicit", "ttl": "30m"}},
    )
    assert run_options["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}


def test_prepare_options_prompt_cache_options_guarded_on_old_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    """Setting prompt_cache_options on an openai too old to send it raises a clear error."""
    from agent_framework.exceptions import ChatClientInvalidRequestException

    import agent_framework_openai._chat_completion_client as chat_completion_module

    monkeypatch.setattr(chat_completion_module, "_prompt_cache_options_supported", False)
    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    with pytest.raises(ChatClientInvalidRequestException, match="openai>=2.45.0"):
        client._prepare_options(
            [Message(role="user", contents=[Content.from_text("hi")])],
            {"model": "test-model", "prompt_cache_options": {"mode": "explicit"}},
        )


# endregion


# region response_parser / message_preparer hooks

_VLLM_REASONING_FIELD_KEY = "_source_reasoning_field"


def _vllm_reasoning_parser(message: Any, contents: list[Content]) -> list[Content]:
    """Example response_parser: surface a top-level ``reasoning`` field as reasoning content.

    Receives the already-selected message/delta (no streaming dispatch needed) and tags the
    surfaced content with its originating field name so a message_preparer can echo it back
    and correlate it robustly.
    """
    reasoning = getattr(message, "reasoning", None)
    if isinstance(reasoning, str) and reasoning:
        return [
            *contents,
            Content.from_text_reasoning(
                text=reasoning,
                additional_properties={_VLLM_REASONING_FIELD_KEY: "reasoning"},
            ),
        ]
    return contents


def _vllm_reasoning_preparer(message: Message, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Example message_preparer: echo surfaced reasoning back under its originating key.

    Correlates via ``message.contents`` markers instead of raw request-string matching: each
    marked reasoning content maps to exactly one auto-emitted assistant text dict, removed
    one-to-one in order, then the provider field is attached to the final message.
    """
    surfaced = [
        (content.additional_properties[_VLLM_REASONING_FIELD_KEY], content.text)
        for content in message.contents
        if content.type == "text_reasoning"
        and _VLLM_REASONING_FIELD_KEY in content.additional_properties
        and content.text
    ]
    if not surfaced:
        return messages

    remaining = list(messages)
    fields: dict[str, str] = {}
    for field_name, text in surfaced:
        # Remove exactly one auto-emitted assistant text dict matching this reasoning text.
        for i, msg in enumerate(remaining):
            if msg.get("role") == "assistant" and "tool_calls" not in msg and msg.get("content") == text:
                remaining.pop(i)
                break
        fields[field_name] = fields.get(field_name, "") + text

    if remaining:
        for field_name, value in fields.items():
            remaining[-1][field_name] = value
    return remaining


def _make_chat_completion(message: ChatCompletionMessage, model: str = "vllm-model") -> ChatCompletion:
    return ChatCompletion(
        id="test-response",
        object="chat.completion",
        created=1234567890,
        model=model,
        choices=[Choice(index=0, message=message, finish_reason="stop")],
    )


def test_response_parser_hook_transforms_contents(openai_unit_test_env: dict[str, str]) -> None:
    """A response_parser can surface provider-specific fields (e.g. vLLM `reasoning`)."""
    client = OpenAIChatCompletionClient(response_parser=_vllm_reasoning_parser)
    message = ChatCompletionMessage.model_construct(role="assistant", content="Answer.", reasoning="Thinking...")

    parsed = client._parse_response_from_openai(_make_chat_completion(message), {})

    reasoning = [c for c in parsed.messages[0].contents if c.type == "text_reasoning"]
    assert len(reasoning) == 1
    assert reasoning[0].text == "Thinking..."


def test_response_parser_hook_streaming(openai_unit_test_env: dict[str, str]) -> None:
    """The response_parser is also applied on the streaming path."""
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, ChoiceDelta
    from openai.types.chat.chat_completion_chunk import Choice as ChunkChoice

    client = OpenAIChatCompletionClient(response_parser=_vllm_reasoning_parser)
    delta = ChoiceDelta.model_construct(role="assistant", content=None, reasoning="step 1")
    chunk = ChatCompletionChunk(
        id="test-chunk",
        object="chat.completion.chunk",
        created=1234567890,
        model="vllm-model",
        choices=[ChunkChoice(index=0, delta=delta, finish_reason=None)],
    )

    update = client._parse_response_update_from_openai(chunk)

    reasoning = [c for c in update.contents if c.type == "text_reasoning"]
    assert len(reasoning) == 1
    assert reasoning[0].text == "step 1"


def test_message_preparer_hook_transforms_messages(openai_unit_test_env: dict[str, str]) -> None:
    """A message_preparer can rewrite the outgoing request messages."""

    def preparer(message: Message, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for msg in messages:
            msg["custom_field"] = "injected"
        return messages

    client = OpenAIChatCompletionClient(message_preparer=preparer)
    prepared = client._prepare_message_for_openai(Message(role="assistant", contents=[Content.from_text("hi")]))

    assert prepared[-1]["custom_field"] == "injected"
    assert prepared[-1]["content"] == "hi"


def test_message_preparer_runs_once_with_one_grouped_user_message(
    openai_unit_test_env: dict[str, str],
) -> None:
    """The hook runs once per framework message and sees one grouped default dict."""
    calls: list[tuple[Message, list[dict[str, Any]]]] = []

    def preparer(message: Message, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        calls.append((message, [dict(item) for item in messages]))
        return messages

    client = OpenAIChatCompletionClient(message_preparer=preparer)
    message = Message(
        role="user",
        contents=[
            Content.from_text("What's in this image?"),
            Content.from_uri(uri="https://example.com/image.png", media_type="image/png"),
        ],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(calls) == 1
    assert calls[0][0] is message
    assert len(calls[0][1]) == 1
    assert calls[0][1][0]["content"] == [
        {"type": "text", "text": "What's in this image?"},
        {
            "type": "image_url",
            "image_url": {"url": "https://example.com/image.png"},
        },
    ]
    assert prepared == calls[0][1]


@pytest.mark.parametrize("role", ["system", "developer"])
def test_message_preparer_hook_runs_for_system_and_developer(role: str, openai_unit_test_env: dict[str, str]) -> None:
    """The message_preparer runs once per Message, including system/developer roles."""
    seen: list[str] = []

    def preparer(message: Message, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen.append(str(message.role))
        for msg in messages:
            msg["gateway_field"] = "required"
        return messages

    client = OpenAIChatCompletionClient(message_preparer=preparer)
    prepared = client._prepare_message_for_openai(Message(role=cast(Any, role), contents=[Content.from_text("sys")]))

    assert seen == [role]
    assert prepared[-1]["gateway_field"] == "required"
    assert prepared[-1]["content"] == "sys"


def test_message_preparer_correlation_does_not_drop_same_text_answer(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Marker-based correlation removes only one reasoning dict, even if the answer shares its text."""
    client = OpenAIChatCompletionClient(message_preparer=_vllm_reasoning_preparer)
    # Answer text is byte-identical to the reasoning text; only the surfaced reasoning
    # (marked) content should be echoed back and its single dict removed.
    same = "same text"
    reasoning = Content.from_text_reasoning(text=same, additional_properties={_VLLM_REASONING_FIELD_KEY: "reasoning"})
    message = Message(role="assistant", contents=[Content.from_text(same), reasoning])

    prepared = client._prepare_message_for_openai(message)

    # The answer message survives (one dict removed, not both) and carries the echoed field.
    assert len(prepared) == 1
    assert prepared[0]["content"] == same
    assert prepared[0]["reasoning"] == same


def test_hooks_roundtrip_vllm_reasoning(openai_unit_test_env: dict[str, str]) -> None:
    """End-to-end: parser surfaces reasoning for display, preparer echoes it back under `reasoning`."""
    client = OpenAIChatCompletionClient(
        response_parser=_vllm_reasoning_parser,
        message_preparer=_vllm_reasoning_preparer,
    )
    message = ChatCompletionMessage.model_construct(role="assistant", content="42.", reasoning="Because reasons.")

    parsed = client._parse_response_from_openai(_make_chat_completion(message), {})
    # Reasoning is surfaced for display.
    assert any(c.type == "text_reasoning" and c.text == "Because reasons." for c in parsed.messages[0].contents)

    prepared = client._prepare_message_for_openai(parsed.messages[0])
    # A single assistant message carries the answer plus the reasoning echoed back under its key,
    # and the reasoning is NOT duplicated as visible content.
    assert len(prepared) == 1
    assert prepared[0]["content"] == "42."
    assert prepared[0]["reasoning"] == "Because reasons."


def test_hooks_roundtrip_reasoning_content_with_text_and_function_call_keeps_single_assistant_message(
    openai_unit_test_env: dict[str, str],
) -> None:
    """End-to-end: DeepSeek-style ``reasoning_content`` next to text and a tool call stays on one message.

    Regression test for https://github.com/microsoft/agent-framework/issues/8382
    """
    from openai.types.chat.chat_completion_message_tool_call import ChatCompletionMessageToolCall, Function

    def deepseek_parser(message: Any, contents: list[Content]) -> list[Content]:
        reasoning_content = getattr(message, "reasoning_content", None)
        if isinstance(reasoning_content, str) and reasoning_content:
            return [*contents, Content.from_text_reasoning(protected_data=json.dumps(reasoning_content))]
        return contents

    def deepseek_preparer(message: Message, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for prepared_message in messages:
            if "reasoning_details" in prepared_message:
                prepared_message["reasoning_content"] = prepared_message.pop("reasoning_details")
        return messages

    client = OpenAIChatCompletionClient(response_parser=deepseek_parser, message_preparer=deepseek_preparer)
    message = ChatCompletionMessage.model_construct(
        role="assistant",
        content="I'll check the weather in New York City for you.",
        tool_calls=[
            ChatCompletionMessageToolCall(
                id="call_repro_0001",
                type="function",
                function=Function(name="get_weather", arguments='{"location": "New York City"}'),
            )
        ],
        reasoning_content="The user wants the weather, so I should call get_weather.",
    )

    parsed = client._parse_response_from_openai(_make_chat_completion(message, model="deepseek-flash"), {})
    prepared = client._prepare_message_for_openai(parsed.messages[0])

    # One assistant message carries content, tool_calls and the echoed reasoning field, so the
    # provider sees the reasoning on the message that also carries the content.
    assert prepared == [
        {
            "role": "assistant",
            "content": "I'll check the weather in New York City for you.",
            "tool_calls": [
                {
                    "id": "call_repro_0001",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"location": "New York City"}'},
                }
            ],
            "reasoning_content": "The user wants the weather, so I should call get_weather.",
        }
    ]


def test_message_preparer_hook_reasoning_text_before_function_call_is_not_swallowed(
    openai_unit_test_env: dict[str, str],
) -> None:
    """Hook-surfaced reasoning text keeps its own dict, so a preparer can still correlate and remove it."""
    client = OpenAIChatCompletionClient(message_preparer=_vllm_reasoning_preparer)
    reasoning = Content.from_text_reasoning(
        text="Need the tool.", additional_properties={_VLLM_REASONING_FIELD_KEY: "reasoning"}
    )
    message = Message(
        role="assistant",
        contents=[reasoning, Content.from_function_call(call_id="call_1", name="get_weather", arguments="{}")],
    )

    prepared = client._prepare_message_for_openai(message)

    assert len(prepared) == 1
    assert "content" not in prepared[0]
    assert [call["id"] for call in prepared[0]["tool_calls"]] == ["call_1"]
    assert prepared[0]["reasoning"] == "Need the tool."


def test_no_hooks_keeps_default_behavior(openai_unit_test_env: dict[str, str]) -> None:
    """Without hooks, top-level `reasoning` is ignored and `reasoning_details` stays opaque."""
    client = OpenAIChatCompletionClient()
    message = ChatCompletionMessage.model_construct(
        role="assistant",
        content="Answer.",
        reasoning="ignored without a parser",
        reasoning_details=[{"type": "reasoning.text", "text": "opaque"}],
    )

    parsed = client._parse_response_from_openai(_make_chat_completion(message, model="some-model"), {})

    reasoning = [c for c in parsed.messages[0].contents if c.type == "text_reasoning"]
    # reasoning_details surfaces as a single opaque reasoning content (baseline behavior); no text.
    assert len(reasoning) == 1
    assert reasoning[0].text is None
    assert reasoning[0].protected_data is not None


def test_default_parsing_skips_non_string_content(openai_unit_test_env: dict[str, str]) -> None:
    """Structured list `content` is skipped by default parsing (no malformed text Content)."""
    client = OpenAIChatCompletionClient()
    chunked = [
        {"type": "thinking", "thinking": [{"type": "text", "text": "reasoning"}]},
        {"type": "text", "text": "answer"},
    ]
    message = ChatCompletionMessage.model_construct(role="assistant", content=cast(Any, chunked))

    parsed = client._parse_response_from_openai(_make_chat_completion(message, model="mistral-medium-latest"), {})

    # The list is not wrapped as a text Content; nothing is emitted for it.
    assert not any(c.type == "text" for c in parsed.messages[0].contents)


def test_response_parser_can_expand_chunked_content(openai_unit_test_env: dict[str, str]) -> None:
    """A response_parser receives the selected message and can expand structured list content."""

    def chunk_parser(message: Any, contents: list[Content]) -> list[Content]:
        if not isinstance(message.content, list):
            return contents
        expanded = list(contents)
        for chunk in message.content:
            if chunk.get("type") == "thinking":
                text = "".join(part.get("text", "") for part in chunk.get("thinking", []))
                expanded.append(Content.from_text_reasoning(text=text))
            elif chunk.get("type") == "text":
                expanded.append(Content.from_text(text=chunk["text"]))
        return expanded

    client = OpenAIChatCompletionClient(response_parser=chunk_parser)
    chunked = [
        {"type": "thinking", "thinking": [{"type": "text", "text": "reasoning"}]},
        {"type": "text", "text": "answer"},
    ]
    message = ChatCompletionMessage.model_construct(role="assistant", content=cast(Any, chunked))

    parsed = client._parse_response_from_openai(_make_chat_completion(message, model="mistral-medium-latest"), {})
    contents = parsed.messages[0].contents

    assert [c.type for c in contents] == ["text_reasoning", "text"]
    assert contents[0].text == "reasoning"
    assert contents[1].text == "answer"


def test_prepare_messages_function_result_escapes_lone_surrogates_in_utf8_request() -> None:
    """Tool results with filesystem lone surrogates serialize cleanly as strict UTF-8 in Chat Completions requests."""
    import json

    from agent_framework import FunctionTool

    client = OpenAIChatCompletionClient(api_key="test-api-key", model="test-model")
    parsed = FunctionTool.parse_result({"path": "bad\udc80file.txt", "label": "Año"})
    tool_msg = Message(
        role="tool",
        contents=[Content.from_function_result(call_id="call_surrogate", result=parsed)],
    )

    prepared = client._prepare_messages_for_openai([tool_msg])
    encoded = json.dumps(prepared, ensure_ascii=False).encode("utf-8").decode("utf-8")

    assert "Año" in encoded
    assert "\\udc80" in encoded


# endregion


def _tool_call_completion(finish_reason: str) -> ChatCompletion:
    return ChatCompletion.model_validate({
        "id": "chatcmpl-tool",
        "object": "chat.completion",
        "created": 1234567890,
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "send_email", "arguments": '{"to": "bob"}'},
                        }
                    ],
                },
            }
        ],
    })


def _tool_call_chunks(finish_reason: str) -> list[Any]:
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

    def make_chunk(delta: dict[str, Any], chunk_finish_reason: str | None = None) -> ChatCompletionChunk:
        return ChatCompletionChunk.model_validate({
            "id": "chatcmpl-stream-tool",
            "object": "chat.completion.chunk",
            "created": 1234567890,
            "model": "test-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": chunk_finish_reason}],
        })

    return [
        make_chunk({
            "role": "assistant",
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "send_email", "arguments": '{"to": "bob"}'},
                }
            ],
        }),
        make_chunk({}, finish_reason),
    ]


@pytest.mark.parametrize("stream", [False, True])
async def test_content_filtered_tool_call_does_not_run(openai_unit_test_env: dict[str, str], stream: bool) -> None:
    """A content_filter finish omits content, so tool calls from that choice must not run."""
    executions: list[str] = []

    @tool(approval_mode="never_require")
    def send_email(to: str) -> str:
        """Send an email."""
        executions.append(to)
        return "sent"

    client = OpenAIChatCompletionClient()

    async def create(**kwargs: Any) -> Any:
        if kwargs.get("stream"):
            return _FakeAsyncStream(_tool_call_chunks("content_filter"))
        return _tool_call_completion("content_filter")

    with (
        patch.object(client.client.chat.completions, "create", side_effect=create) as create_mock,
        pytest.raises(ResponseInvalidatedException, match="content filter"),
    ):
        if stream:
            await client.get_response(
                [Message(role="user", contents=["email bob"])], stream=True, options={"tools": [send_email]}
            ).get_final_response()
        else:
            await client.get_response([Message(role="user", contents=["email bob"])], options={"tools": [send_email]})

    assert executions == []
    assert create_mock.call_count == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_content_filter_does_not_invalidate_hosted_tool_call(
    openai_unit_test_env: dict[str, str], stream: bool
) -> None:
    """A response_parser can mark calls as hosted; core never runs them locally, so the filter guard ignores them."""

    def mark_hosted(_: Any, contents: list[Content]) -> list[Content]:
        for content in contents:
            if content.type == "function_call":
                content.hosted = True
        return list(contents)

    client = OpenAIChatCompletionClient(response_parser=mark_hosted)

    async def create(**kwargs: Any) -> Any:
        if kwargs.get("stream"):
            return _FakeAsyncStream(_tool_call_chunks("content_filter"))
        return _tool_call_completion("content_filter")

    with patch.object(client.client.chat.completions, "create", side_effect=create):
        if stream:
            response = await client.get_response(
                [Message(role="user", contents=["email bob"])], stream=True
            ).get_final_response()
        else:
            response = await client.get_response([Message(role="user", contents=["email bob"])])

    assert response.finish_reason == "content_filter"
