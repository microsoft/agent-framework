# Copyright (c) Microsoft. All rights reserved.

import asyncio
import base64
import contextlib
import json
import pickle
import warnings
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Sequence
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from typing import Any, Literal, cast

import pytest
from pydantic import BaseModel, Field, ValidationError
from pytest import fixture, mark, raises

from agent_framework import (
    Agent,
    AgentResponse,
    AgentResponseUpdate,
    Annotation,
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    ComputerSafetyCheck,
    Content,
    ContextProvider,
    FunctionInvocationLayer,
    FunctionTool,
    InMemoryHistoryProvider,
    Message,
    ResponseStream,
    TextSpanRegion,
    ToolMode,
    UsageDetails,
    agent_middleware,
    detect_media_type_from_base64,
    get_namespaced_value,
    merge_additional_properties,
    merge_chat_options,
    tool,
    with_namespaced_value,
)
from agent_framework._compaction import (
    GROUP_ANNOTATION_KEY,
    GROUP_HAS_REASONING_KEY,
    GROUP_ID_KEY,
    GROUP_TOKEN_COUNT_KEY,
)
from agent_framework._harness._loop_budget import _tokens  # pyright: ignore[reportPrivateUsage]
from agent_framework._types import (
    _MODEL_OUTPUT_KIND_KEY,
    _append_instructions,
    _CumulativeUsageProjector,
    _get_annotation_text_span_regions,
    _get_data_bytes,
    _get_data_bytes_as_str,
    _get_operation_state,
    _parse_content_list,
    _parse_structured_response_value,
    _process_update,
    _set_operation_state,
    _validate_uri,
    add_usage_details,
    map_chat_to_agent_update,
    validate_tool_mode,
)
from agent_framework.exceptions import AdditionItemMismatch, ContentError


@fixture
def ai_tool() -> FunctionTool:
    """Returns a generic FunctionTool."""

    @tool
    def generic_tool(name: str) -> str:
        """A generic tool that echoes the name."""
        return f"Hello, {name}"

    return generic_tool


@fixture
def tool_tool() -> FunctionTool:
    """Returns a executable FunctionTool."""

    @tool
    def simple_function(x: int, y: int) -> int:
        """A simple function that adds two numbers."""
        return x + y

    return simple_function


# region TextContent


def test_text_content_positional():
    """Test the TextContent class to ensure it initializes correctly and inherits from Content."""
    # Create an instance of TextContent
    content = Content.from_text(
        "Hello, world!", raw_representation="Hello, world!", additional_properties={"version": 1}
    )

    # Check the type and content
    assert content.type == "text"
    assert content.text == "Hello, world!"
    assert content.raw_representation == "Hello, world!"
    assert content.additional_properties["version"] == 1
    # Ensure the instance is of type BaseContent
    assert isinstance(content, Content)
    # Note: No longer using Pydantic validation, so type assignment should work
    content.type = "text"  # This should work fine now


def test_text_content_keyword():
    """Test the TextContent class to ensure it initializes correctly and inherits from Content."""
    # Create an instance of TextContent
    content = Content.from_text(
        text="Hello, world!", raw_representation="Hello, world!", additional_properties={"version": 1}
    )

    # Check the type and content
    assert content.type == "text"
    assert content.text == "Hello, world!"
    assert content.raw_representation == "Hello, world!"
    assert content.additional_properties["version"] == 1
    # Ensure the instance is of type BaseContent
    assert isinstance(content, Content)
    # Note: No longer using Pydantic validation, so type assignment should work
    content.type = "text"  # This should work fine now


def test_marked_refusal_text_is_visible_and_serializable() -> None:
    content = Content.from_text(
        "I cannot help with that.",
        additional_properties={"model_output_kind": "refusal"},
        raw_representation={"type": "refusal"},
    )
    message = Message("assistant", [content])
    chat_update = ChatResponseUpdate(contents=[content])
    agent_update = AgentResponseUpdate(contents=[content])

    assert content.type == "text"
    assert str(content) == "I cannot help with that."
    assert message.text == "I cannot help with that."
    assert chat_update.text == "I cannot help with that."
    assert agent_update.text == "I cannot help with that."
    assert content.to_dict() == {
        "type": "text",
        "text": "I cannot help with that.",
        "additional_properties": {"model_output_kind": "refusal"},
    }
    assert Content.from_dict(content.to_dict()) == Content.from_text(
        "I cannot help with that.",
        additional_properties={"model_output_kind": "refusal"},
    )


def test_marked_refusal_text_is_excluded_from_structured_output() -> None:
    response = ChatResponse(
        messages=[
            Message(
                "assistant",
                [
                    Content.from_text(
                        '{"should_not": "parse"}',
                        additional_properties={"model_output_kind": "refusal"},
                    )
                ],
            )
        ],
        response_format={"type": "object"},
    )

    assert response.text == '{"should_not": "parse"}'
    assert response.value is None


def test_namespaced_refusal_text_is_excluded_from_structured_output() -> None:
    response = ChatResponse(
        messages=[
            Message(
                "assistant",
                [
                    Content.from_text(
                        '{"should_not": "parse"}',
                        additional_properties={"core": {"model_output_kind": "refusal"}},
                    )
                ],
            )
        ],
        response_format={"type": "object"},
    )

    assert response.text == '{"should_not": "parse"}'
    assert response.value is None


@pytest.mark.parametrize("response_type", [ChatResponse, AgentResponse])
def test_final_marked_refusal_does_not_fall_back_to_earlier_structured_output(response_type: type) -> None:
    response = response_type(
        messages=[
            Message("assistant", [Content.from_text('{"result": "stale"}')]),
            Message(
                "assistant",
                [
                    Content.from_text(
                        "I cannot provide a result.",
                        additional_properties={"model_output_kind": "refusal"},
                    )
                ],
            ),
        ],
        response_format={"type": "object"},
    )

    assert response.value is None


def test_mixed_final_message_with_refusal_has_no_structured_output() -> None:
    response = ChatResponse(
        messages=[
            Message(
                "assistant",
                [
                    Content.from_text('{"result": "partial"}'),
                    Content.from_text(
                        "I cannot continue.",
                        additional_properties={"model_output_kind": "refusal"},
                    ),
                ],
            )
        ],
        response_format={"type": "object"},
    )

    assert response.value is None


# region DataContent


def test_data_content_bytes():
    """Test the DataContent class to ensure it initializes correctly."""
    # Create an instance of DataContent
    content = Content.from_data(
        data=b"test", media_type="application/octet-stream", additional_properties={"version": 1}
    )

    # Check the type and content
    assert content.type == "data"
    assert content.uri == "data:application/octet-stream;base64,dGVzdA=="
    assert content.media_type.startswith("application/") is True  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert content.media_type.startswith("image/") is False  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert content.additional_properties["version"] == 1

    # Ensure the instance is of type BaseContent
    assert isinstance(content, Content)


def test_data_content_uri():
    """Test the Content.from_uri class to ensure it initializes correctly with a URI."""
    # Create an instance of Content.from_uri with a URI and explicit media_type
    content = Content.from_uri(
        uri="data:application/octet-stream;base64,dGVzdA==",
        media_type="application/octet-stream",
        additional_properties={"version": 1},
    )

    # Check the type and content
    assert content.type == "data"
    assert content.uri == "data:application/octet-stream;base64,dGVzdA=="
    # media_type must be explicitly provided
    assert content.media_type == "application/octet-stream"
    assert content.media_type.startswith("application/") is True
    assert content.additional_properties["version"] == 1

    # Ensure the instance is of type BaseContent
    assert isinstance(content, Content)


def test_data_content_invalid():
    """Test the DataContent class to ensure it raises an error for invalid initialization."""
    with pytest.raises(ContentError):
        Content.from_uri(uri="invalid_uri", media_type="text/plain")


def test_data_content_empty():
    """Test the DataContent class to ensure it raises an error for empty data."""
    data = Content.from_data(data=b"", media_type="application/octet-stream")
    assert data.uri == "data:application/octet-stream;base64,"
    assert data.media_type == "application/octet-stream"


def test_data_content_detect_image_format_from_base64():
    """Test the detect_image_format_from_base64 static method."""
    # Test each supported format
    png_data = b"\x89PNG\r\n\x1a\n" + b"fake_data"
    assert detect_media_type_from_base64(data_bytes=png_data) == "image/png"
    assert detect_media_type_from_base64(data_str=base64.b64encode(png_data).decode()) == "image/png"

    jpeg_data = b"\xff\xd8\xff\xe0" + b"fake_data"
    assert detect_media_type_from_base64(data_bytes=jpeg_data) == "image/jpeg"
    assert detect_media_type_from_base64(data_str=base64.b64encode(jpeg_data).decode()) == "image/jpeg"

    webp_data = b"RIFF" + b"1234" + b"WEBP" + b"fake_data"
    assert detect_media_type_from_base64(data_str=base64.b64encode(webp_data).decode()) == "image/webp"
    gif_data = b"GIF89a" + b"fake_data"
    assert detect_media_type_from_base64(data_str=base64.b64encode(gif_data).decode()) == "image/gif"

    # Test fallback behavior
    unknown_data = b"UNKNOWN_FORMAT"
    assert detect_media_type_from_base64(data_str=base64.b64encode(unknown_data).decode()) is None
    assert (
        detect_media_type_from_base64(
            data_uri=f"data:application/octet-stream;base64,{base64.b64encode(unknown_data).decode()}"
        )
        is None
    )
    assert detect_media_type_from_base64(data_bytes=unknown_data) is None
    # Test error handling
    with pytest.raises(ValueError, match="Invalid base64 data provided."):
        detect_media_type_from_base64(data_str="invalid_base64!")


@mark.parametrize(
    "call",
    [
        partial(detect_media_type_from_base64),
        partial(detect_media_type_from_base64, data_bytes=b"data", data_str="data"),
        partial(detect_media_type_from_base64, data_bytes=b"data", data_uri="data:application/octet-stream;base64,AAA"),
        partial(detect_media_type_from_base64, data_str="data", data_uri="data:application/octet-stream;base64,AAA"),
        partial(
            detect_media_type_from_base64,
            data_bytes=b"data",
            data_str="data",
            data_uri="data:application/octet-stream;base64,AAA",
        ),
    ],
)
def test_detect_media_type_from_base64_requires_exactly_one_source(call: Callable[[], Any]):
    """Every combination other than a single source must be rejected, never silently resolved."""
    with raises(ValueError, match="Provide exactly one of data_bytes, data_str, or data_uri."):
        call()


def test_detect_media_type_from_base64_rejects_data_str_alongside_data_uri():
    """A data URI must not overwrite a caller-supplied base64 string and hide its error."""
    png_data = b"\x89PNG\r\n\x1a\n" + b"fake_data"
    data_uri = f"data:application/octet-stream;base64,{base64.b64encode(png_data).decode()}"

    with raises(ValueError, match="Provide exactly one of data_bytes, data_str, or data_uri."):
        detect_media_type_from_base64(data_str="invalid_base64!", data_uri=data_uri)


@mark.parametrize(
    ("data_uri", "error_message"),
    [
        ("data:text/plain,hello", "Data URI must use base64 encoding."),
        ("data:image/png;base64", "Invalid data URI format."),
        ("not-a-data-uri", "Invalid data URI format."),
    ],
)
def test_detect_media_type_from_base64_rejects_malformed_data_uri(data_uri: str, error_message: str):
    """Test malformed data URI inputs raise the documented ValueError."""
    with raises(ValueError, match=error_message):
        detect_media_type_from_base64(data_uri=data_uri)


def test_data_content_create_data_uri_from_base64():
    """Test the create_data_uri_from_base64 class method."""
    # Test with PNG data
    png_data = b"\x89PNG\r\n\x1a\n" + b"fake_data"
    content = Content.from_data(png_data, media_type=detect_media_type_from_base64(data_bytes=png_data))  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    assert content.uri == f"data:image/png;base64,{base64.b64encode(png_data).decode()}"
    assert content.media_type == "image/png"

    # Test with different format
    jpeg_data = b"\xff\xd8\xff\xe0" + b"fake_data"
    jpeg_base64 = base64.b64encode(jpeg_data).decode()
    content = Content.from_data(jpeg_data, media_type=detect_media_type_from_base64(data_bytes=jpeg_data))  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    assert content.uri == f"data:image/jpeg;base64,{jpeg_base64}"
    assert content.media_type == "image/jpeg"


# region UriContent


def test_uri_content():
    """Test the UriContent class to ensure it initializes correctly."""
    content = Content.from_uri(uri="http://example.com", media_type="image/jpg", additional_properties={"version": 1})

    # Check the type and content
    assert content.type == "uri"
    assert content.uri == "http://example.com"
    assert content.media_type == "image/jpg"
    assert content.media_type.startswith("image/") is True
    assert content.media_type.startswith("application/") is False
    assert content.additional_properties["version"] == 1
    assert isinstance(content, Content)


# region: HostedFileContent


def test_hosted_file_content():
    """Test the HostedFileContent class to ensure it initializes correctly."""
    content = Content.from_hosted_file(file_id="file-123", additional_properties={"version": 1})

    # Check the type and content
    assert content.type == "hosted_file"
    assert content.file_id == "file-123"
    assert content.additional_properties["version"] == 1
    assert isinstance(content, Content)


def test_hosted_file_content_minimal():
    """Test the HostedFileContent class with minimal parameters."""
    content = Content.from_hosted_file(file_id="file-456")

    # Check the type and content
    assert content.type == "hosted_file"
    assert content.file_id == "file-456"
    assert content.additional_properties == {}
    assert content.raw_representation is None
    assert isinstance(content, Content)


def test_hosted_file_content_optional_fields():
    """HostedFileContent should capture optional media type and name."""
    content = Content.from_hosted_file(file_id="file-789", media_type="image/png", name="plot.png")

    assert content.media_type == "image/png"
    assert content.name == "plot.png"
    assert content.media_type.startswith("image/")
    assert content.media_type.startswith("application/") is False


# region: CodeInterpreter content


def test_code_interpreter_tool_call_content_parses_inputs():
    call = Content.from_code_interpreter_tool_call(
        call_id="call-1",
        inputs=[Content.from_text(text="print('hi')")],
    )

    assert call.type == "code_interpreter_tool_call"
    assert call.call_id == "call-1"
    assert call.inputs and call.inputs[0].type == "text"
    assert call.inputs[0].text == "print('hi')"


def test_code_interpreter_tool_call_stream_concatenates_prefix_deltas() -> None:
    """Genuine deltas must concatenate even when one text is a prefix of the other (#8955)."""
    updates = [
        ChatResponseUpdate(
            contents=[Content.from_code_interpreter_tool_call(call_id="ci_1", inputs=[Content.from_text(text="(")])]
        ),
        ChatResponseUpdate(
            contents=[Content.from_code_interpreter_tool_call(call_id="ci_1", inputs=[Content.from_text(text="()")])]
        ),
    ]
    resp = ChatResponse.from_updates(updates)
    joined = "".join(i.text or "" for i in resp.messages[0].contents[0].inputs or [])
    assert joined == "(()"


def test_code_interpreter_tool_call_stream_concatenates_indent_prefix_deltas() -> None:
    deltas = ["    ", "    print(i)\n"]
    updates = [
        ChatResponseUpdate(
            contents=[Content.from_code_interpreter_tool_call(call_id="ci_1", inputs=[Content.from_text(text=d)])]
        )
        for d in deltas
    ]
    resp = ChatResponse.from_updates(updates)
    joined = "".join(i.text or "" for i in resp.messages[0].contents[0].inputs or [])
    assert joined == "        print(i)\n"


def test_code_interpreter_tool_call_stream_done_replaces_accumulated_deltas() -> None:
    """An explicit replace snapshot is authoritative over prior deltas."""
    updates = [
        ChatResponseUpdate(
            contents=[
                Content.from_code_interpreter_tool_call(call_id="ci_1", inputs=[Content.from_text(text="import os\n")])
            ]
        ),
        ChatResponseUpdate(
            contents=[
                Content.from_code_interpreter_tool_call(
                    call_id="ci_1",
                    inputs=[Content.from_text(text="import os\nimport sys")],
                    merge_mode="replace",
                )
            ]
        ),
    ]
    resp = ChatResponse.from_updates(updates)
    joined = "".join(i.text or "" for i in resp.messages[0].contents[0].inputs or [])
    assert joined == "import os\nimport sys"


def test_code_interpreter_tool_result_empty_outputs_then_text() -> None:
    """Initial empty outputs=[] must not IndexError when a text chunk arrives."""
    updates = [
        ChatResponseUpdate(contents=[Content.from_code_interpreter_tool_result(call_id="ci_1", outputs=[])]),
        ChatResponseUpdate(
            contents=[
                Content.from_code_interpreter_tool_result(
                    call_id="ci_1",
                    outputs=[Content.from_text(text="ok")],
                )
            ]
        ),
    ]
    resp = ChatResponse.from_updates(updates)
    outputs = resp.messages[0].contents[0].outputs or []
    assert "".join(o.text or "" for o in outputs if o.type == "text") == "ok"


def test_code_interpreter_tool_result_content_outputs():
    result = Content.from_code_interpreter_tool_result(
        call_id="call-2",
        outputs=[
            Content.from_text(text="log output"),
            Content.from_uri(uri="https://example.com/file.png", media_type="image/png"),
        ],
    )

    assert result.type == "code_interpreter_tool_result"
    assert result.call_id == "call-2"
    assert result.outputs is not None
    assert result.outputs[0].type == "text"
    assert result.outputs[1].type == "uri"


def test_code_interpreter_tool_result_replace_snapshot() -> None:
    first = Content.from_code_interpreter_tool_result(
        call_id="ci_1",
        outputs=[Content.from_text("delta")],
        status="in_progress",
        additional_properties={"openai": {"left": 1, "item_id": "old"}},
    )
    replacement = Content.from_code_interpreter_tool_result(
        call_id="ci_1",
        outputs=[Content.from_text("snapshot", merge_mode="replace")],
        status="completed",
        merge_mode="replace",
        additional_properties={"openai": {"right": 2, "item_id": "new"}},
    )

    result = first + replacement
    assert [item.text for item in result.outputs or []] == ["snapshot"]
    assert result.status == "completed"
    assert result.additional_properties["openai"] == {"left": 1, "right": 2, "item_id": "new"}


def test_finalized_response_clears_merge_modes_recursively() -> None:
    response = ChatResponse.from_updates([
        ChatResponseUpdate(
            contents=[
                Content.from_code_interpreter_tool_call(
                    call_id="ci_1",
                    inputs=[Content.from_text("print('ok')", merge_mode="replace")],
                    merge_mode="replace",
                )
            ]
        )
    ])

    content = response.messages[0].contents[0]
    assert content.merge_mode is None
    assert content.inputs is not None
    assert content.inputs[0].merge_mode is None


# region: Image generation content


def test_image_generation_tool_contents():
    call = Content.from_image_generation_tool_call(image_id="img-1")
    outputs = [Content.from_data(data=b"1234", media_type="image/png")]
    result = Content.from_image_generation_tool_result(image_id="img-1", outputs=outputs)

    assert call.type == "image_generation_tool_call"
    assert call.image_id == "img-1"
    assert result.type == "image_generation_tool_result"
    assert result.image_id == "img-1"
    assert result.outputs and result.outputs[0].type == "data"


# region: MCP server tool content


def test_mcp_server_tool_call_and_result():
    call = Content.from_mcp_server_tool_call(call_id="c-1", tool_name="tool", server_name="server", arguments={"x": 1})
    assert call.type == "mcp_server_tool_call"
    assert call.arguments == {"x": 1}
    assert call.informational_only is True

    result = Content.from_mcp_server_tool_result(call_id="c-1", output=[{"type": "text", "text": "done"}])
    assert result.type == "mcp_server_tool_result"
    assert result.output

    # Empty call_id is allowed, validation happens elsewhere
    call2 = Content.from_mcp_server_tool_call(call_id="", tool_name="tool", server_name="server")
    assert call2.call_id == ""


def test_mcp_server_tool_call_is_always_informational_only():
    direct = Content("mcp_server_tool_call", call_id="c-1", tool_name="tool", informational_only=False)
    assert direct.informational_only is True

    serialized = direct.to_dict()
    assert "informational_only" not in serialized

    restored = Content.from_dict({**serialized, "informational_only": False})
    assert restored.informational_only is True


# region: Shell tool content


def test_shell_tool_call_content_creation():
    call = Content.from_shell_tool_call(
        call_id="shell-1",
        commands=["ls -la", "pwd"],
        timeout_ms=60000,
        max_output_length=4096,
        status="completed",
    )

    assert call.type == "shell_tool_call"
    assert call.call_id == "shell-1"
    assert call.commands == ["ls -la", "pwd"]
    assert call.timeout_ms == 60000
    assert call.max_output_length == 4096
    assert call.status == "completed"


def test_shell_tool_call_content_minimal():
    call = Content.from_shell_tool_call(call_id="shell-2")

    assert call.type == "shell_tool_call"
    assert call.call_id == "shell-2"
    assert call.commands is None
    assert call.timeout_ms is None
    assert call.max_output_length is None
    assert call.status is None


def test_shell_tool_result_content_creation():
    result = Content.from_shell_tool_result(
        call_id="shell-1",
        outputs=[
            Content.from_shell_command_output(stdout="hello world\n", stderr=None, exit_code=0, timed_out=False),
            Content.from_shell_command_output(stderr="error msg", exit_code=1, timed_out=False),
        ],
        max_output_length=4096,
    )

    assert result.type == "shell_tool_result"
    assert result.call_id == "shell-1"
    assert result.outputs is not None
    assert len(result.outputs) == 2
    assert result.outputs[0].type == "shell_command_output"
    assert result.outputs[0].stdout == "hello world\n"
    assert result.outputs[0].exit_code == 0
    assert result.outputs[0].timed_out is False
    assert result.outputs[1].type == "shell_command_output"
    assert result.outputs[1].stderr == "error msg"
    assert result.outputs[1].exit_code == 1
    assert result.max_output_length == 4096


def test_shell_tool_result_with_timeout():
    result = Content.from_shell_tool_result(
        call_id="shell-t",
        outputs=[Content.from_shell_command_output(stdout="partial", timed_out=True)],
    )

    assert result.type == "shell_tool_result"
    assert result.outputs is not None
    assert result.outputs[0].timed_out is True
    assert result.outputs[0].exit_code is None


def test_shell_command_output_content_creation():
    output = Content.from_shell_command_output(
        stdout="hello\n",
        stderr="warn\n",
        exit_code=0,
        timed_out=False,
    )

    assert output.type == "shell_command_output"
    assert output.stdout == "hello\n"
    assert output.stderr == "warn\n"
    assert output.exit_code == 0
    assert output.timed_out is False


def test_shell_content_serialization_roundtrip():
    call = Content.from_shell_tool_call(
        call_id="shell-r",
        commands=["echo hello"],
        timeout_ms=30000,
        status="completed",
    )
    call_dict = call.to_dict()
    restored_call = Content.from_dict(call_dict)
    assert restored_call.type == "shell_tool_call"
    assert restored_call.call_id == "shell-r"
    assert restored_call.commands == ["echo hello"]
    assert restored_call.timeout_ms == 30000
    assert restored_call.status == "completed"

    result = Content.from_shell_tool_result(
        call_id="shell-r",
        outputs=[Content.from_shell_command_output(stdout="hello\n", exit_code=0, timed_out=False)],
        max_output_length=4096,
    )
    result_dict = result.to_dict()
    restored_result = Content.from_dict(result_dict)
    assert restored_result.type == "shell_tool_result"
    assert restored_result.call_id == "shell-r"
    assert restored_result.outputs is not None
    assert len(restored_result.outputs) == 1
    assert restored_result.outputs[0].type == "shell_command_output"
    assert restored_result.outputs[0].stdout == "hello\n"
    assert restored_result.outputs[0].exit_code == 0
    assert restored_result.max_output_length == 4096


# region: Computer tool content


def test_computer_tool_call_preserves_actions_and_pending_checks():
    checks: list[ComputerSafetyCheck] = [
        {"id": "check-1", "code": "malicious_instructions", "message": "Review this page before continuing."}
    ]
    call = Content.from_computer_tool_call(
        id="cu_1",
        call_id="call_1",
        actions=[{"type": "click", "x": 12, "y": 30}, {"type": "keypress", "keys": ["CTRL", "A"]}],
        pending_safety_checks=checks,
        status="completed",
    )

    assert call.user_input_request is True
    assert call.actions == [{"type": "click", "x": 12, "y": 30}, {"type": "keypress", "keys": ["CTRL", "A"]}]
    assert call.pending_safety_checks == checks
    assert call.acknowledged_safety_checks is None
    assert "pending_safety_checks" not in call.additional_properties
    restored = Content.from_dict(json.loads(json.dumps(call.to_dict())))
    assert restored == call
    assert AgentResponse(messages=[Message(role="assistant", contents=[call])]).user_input_requests == [call]
    assert AgentResponseUpdate(contents=[call]).user_input_requests == [call]


@pytest.mark.parametrize(
    "screenshot",
    [
        Content.from_data(b"png", "image/png"),
        Content.from_uri("https://example.com/screen.png", media_type="image/png"),
        Content.from_hosted_file(file_id="file_1"),
    ],
)
def test_computer_tool_result_preserves_screenshot_content(screenshot: Content):
    result = Content.from_computer_tool_result(
        call_id="call_1",
        screenshot=screenshot,
        acknowledged_safety_checks=[{"id": "check-1"}],
    )

    assert result.screenshot is screenshot
    assert result.acknowledged_safety_checks == [{"id": "check-1"}]
    assert "acknowledged_safety_checks" not in result.additional_properties
    restored = Content.from_dict(json.loads(json.dumps(result.to_dict())))
    assert isinstance(restored.screenshot, Content)
    assert restored == result


def test_computer_tool_result_without_screenshot_round_trips():
    result = Content.from_computer_tool_result(
        call_id="call_1",
        acknowledged_safety_checks=[{"id": "check-1"}],
    )

    assert result.screenshot is None
    assert "screenshot" not in result.to_dict()
    assert Content.from_dict(json.loads(json.dumps(result.to_dict()))) == result


def test_computer_tool_result_does_not_acknowledge_checks_by_default():
    result = Content.from_computer_tool_result(call_id="call_1", screenshot=Content.from_data(b"png", "image/png"))
    assert result.acknowledged_safety_checks is None
    assert "acknowledged_safety_checks" not in result.to_dict()


def test_computer_tool_requires_valid_call_and_screenshot():
    with pytest.raises(ValueError, match="at least one action"):
        Content.from_computer_tool_call(id="cu_1", call_id="call_1", actions=[])
    with pytest.raises(ValueError, match="screenshot"):
        Content.from_computer_tool_result(call_id="call_1", screenshot=Content.from_text("not an image"))


# region: HostedVectorStoreContent


def test_hosted_vector_store_content():
    """Test the HostedVectorStoreContent class to ensure it initializes correctly."""
    content = Content.from_hosted_vector_store(vector_store_id="vs-789", additional_properties={"version": 1})

    # Check the type and content
    assert content.type == "hosted_vector_store"
    assert content.vector_store_id == "vs-789"
    assert content.additional_properties["version"] == 1

    # Ensure the instance is of type BaseContent
    assert isinstance(content, Content)
    assert content.type == "hosted_vector_store"
    assert isinstance(content, Content)


def test_hosted_vector_store_content_minimal():
    """Test the HostedVectorStoreContent class with minimal parameters."""
    content = Content.from_hosted_vector_store(vector_store_id="vs-101112")

    # Check the type and content
    assert content.type == "hosted_vector_store"
    assert content.vector_store_id == "vs-101112"
    assert content.additional_properties == {}
    assert content.raw_representation is None


# region FunctionCallContent


def test_function_call_content():
    """Test the FunctionCallContent class to ensure it initializes correctly."""
    content = Content.from_function_call(call_id="1", name="example_function", arguments={"param1": "value1"})

    # Check the type and content
    assert content.type == "function_call"
    assert content.name == "example_function"
    assert content.arguments == {"param1": "value1"}
    assert content.informational_only is False

    # Ensure the instance is of type BaseContent
    assert isinstance(content, Content)


def test_content_merge_mode_validation_and_serialization() -> None:
    content = Content.from_text("snapshot", merge_mode="replace")

    assert content.to_dict()["merge_mode"] == "replace"
    assert Content.from_dict(content.to_dict()).merge_mode == "replace"

    with pytest.raises(ValueError, match="Invalid merge mode"):
        Content("text", merge_mode=cast(Any, "invalid"))
    with pytest.raises(ValueError, match="does not support merge_mode"):
        Content("function_result", call_id="call", result="done", merge_mode="append")


def test_function_call_hosted_serialization_and_legacy_inference() -> None:
    local = Content.from_function_call(call_id="local", name="f")
    assert local.hosted is False
    assert local.to_dict()["hosted"] is False

    described_local = Content.from_function_call(call_id="described-local", name="f", server_name="provider")
    restored_described_local = Content.from_dict(described_local.to_dict())
    assert restored_described_local.hosted is False
    assert restored_described_local.server_name == "provider"

    hosted = Content.from_function_call(
        call_id="hosted",
        name="f",
        hosted=True,
        server_name="provider",
        additional_properties={"server_label": "provider"},
    )
    restored = Content.from_dict(hosted.to_dict())
    assert restored.hosted is True
    assert restored.server_name == "provider"

    with pytest.warns(FutureWarning, match="legacy.*server_label"):
        legacy = Content.from_dict({
            "type": "function_call",
            "call_id": "legacy",
            "name": "f",
            "additional_properties": {"server_label": "provider"},
        })
    assert legacy.hosted is True
    assert legacy.server_name == "provider"

    with pytest.raises(ValueError, match="hosted must be true or false"):
        Content.from_dict({
            "type": "function_call",
            "call_id": "invalid",
            "name": "f",
            "hosted": "yes",
        })
    with pytest.raises(ValueError, match="hosted must be true or false"):
        Content.from_dict({
            "type": "function_call",
            "call_id": "invalid-null",
            "name": "f",
            "hosted": None,
        })
    with pytest.raises(ValueError, match="conflicts"):
        Content.from_function_call(
            call_id="conflict",
            name="f",
            hosted=True,
            server_name="one",
            additional_properties={"server_label": "two"},
        )


def test_function_call_legacy_hosted_inference_when_unpickling() -> None:
    content = Content.from_function_call(call_id="legacy", name="f")
    state = content.__getstate__()
    state.pop("hosted")
    state["server_name"] = None
    state["additional_properties"] = {"server_label": "provider"}

    restored = Content.__new__(Content)
    with pytest.warns(FutureWarning, match="legacy.*server_label"):
        restored.__setstate__(state)

    assert restored.hosted is True
    assert restored.server_name == "provider"
    assert pickle.loads(pickle.dumps(restored)).hosted is True


def test_function_call_content_informational_only_serialization():
    content = Content.from_function_call(
        call_id="1",
        name="example_function",
        arguments={"param1": "value1"},
        informational_only=True,
    )

    assert content.informational_only is True
    assert content.to_dict()["informational_only"] is True
    assert Content.from_dict(content.to_dict()).informational_only is True
    assert "informational_only" not in Content.from_function_call(call_id="1", name="f").to_dict()
    assert "informational_only" not in Content.from_text("hello").to_dict(exclude_none=False)


def test_function_call_content_parse_arguments():
    c1 = Content.from_function_call(call_id="1", name="f", arguments='{"a": 1, "b": 2}')
    assert c1.parse_arguments() == {"a": 1, "b": 2}
    c2 = Content.from_function_call(call_id="1", name="f", arguments="not json")
    assert c2.parse_arguments() == {"raw": "not json"}
    c3 = Content.from_function_call(call_id="1", name="f", arguments={"x": None})
    assert c3.parse_arguments() == {"x": None}


def test_function_call_content_add_merging_and_errors():
    # str + str concatenation
    a = Content.from_function_call(call_id="1", name="f", arguments="abc")
    b = Content.from_function_call(call_id="1", name="f", arguments="def")
    c = a + b
    assert isinstance(c.arguments, str) and c.arguments == "abcdef"

    # dict + dict merge
    a = Content.from_function_call(call_id="1", name="f", arguments={"x": 1})
    b = Content.from_function_call(call_id="1", name="f", arguments={"y": 2})
    c = a + b
    assert c.arguments == {"x": 1, "y": 2}

    # informational_only is preserved across streamed chunks
    a = Content.from_function_call(call_id="1", name="f", arguments='{"x":', informational_only=True)
    b = Content.from_function_call(call_id="1", name="f", arguments="1}")
    c = a + b
    assert c.informational_only is True

    # control metadata is preserved when a metadata-only update follows argument chunks
    metadata = Content.from_function_call(call_id="1", name="f", arguments=None)
    metadata.id = "1"
    metadata.user_input_request = True
    c = c + metadata
    assert c.arguments == '{"x":1}'
    assert c.id == "1"
    assert c.user_input_request is True

    # incompatible argument types
    a = Content.from_function_call(call_id="1", name="f", arguments="abc")
    b = Content.from_function_call(call_id="1", name="f", arguments={"y": 2})
    with raises(TypeError):
        _ = a + b

    # incompatible call ids
    a = Content.from_function_call(call_id="1", name="f", arguments="abc")
    b = Content.from_function_call(call_id="2", name="f", arguments="def")

    with raises(ContentError):
        _ = a + b

    # incompatible occurrence ids
    a = Content.from_function_call(call_id="1", name="f", arguments="abc", id="occurrence-a")
    b = Content.from_function_call(call_id="1", name="f", arguments="def", id="occurrence-b")
    with raises(AdditionItemMismatch, match="different ids"):
        _ = a + b

    # name merging: when the first chunk has no name (e.g. a streaming delta where
    # the function name arrives later), the merged content must keep the name from
    # whichever side provides it, regardless of order.
    # A nameless delta is constructed via Content(...) directly (the factory
    # from_function_call requires name: str); this mirrors how a streaming
    # function-call delta with no name yet is represented.
    a = Content("function_call", call_id="1", name=None, arguments='{"a":')
    b = Content.from_function_call(call_id="1", name="get_weather", arguments="1}")
    assert (a + b).name == "get_weather"
    assert (b + a).name == "get_weather"
    # both sides missing a name stays None
    a = Content("function_call", call_id="1", name=None, arguments="")
    b = Content("function_call", call_id="1", name=None, arguments="")
    assert (a + b).name is None

    # Hosted routing is fail-safe across fragments, and the descriptive boundary is retained.
    a = Content.from_function_call(call_id="1", name="f", arguments="", hosted=False)
    b = Content.from_function_call(
        call_id="1",
        name="f",
        arguments="{}",
        hosted=True,
        server_name="provider",
    )
    c = a + b
    assert c.hosted is True
    assert c.server_name == "provider"

    # A complete snapshot replaces streamed arguments while retaining stable identity.
    a = Content.from_function_call(call_id="1", name="f", arguments='{"x":', id="occurrence")
    b = Content.from_function_call(
        call_id="1",
        name="f",
        arguments='{"x": 1}',
        id="occurrence",
        merge_mode="replace",
    )
    c = a + b
    assert c.arguments == '{"x": 1}'
    assert c.id == "occurrence"

    # A complete snapshot replaces the semantic name while retaining fail-safe hosted routing.
    a = Content.from_function_call(
        call_id="1",
        name="old_tool",
        arguments="{}",
        id="occurrence",
        hosted=True,
    )
    b = Content.from_function_call(
        call_id="1",
        name="new_tool",
        arguments="{}",
        id="occurrence",
        merge_mode="replace",
    )
    c = a + b
    assert c.name == "new_tool"
    assert c.hosted is True


# region FunctionResultContent


def test_function_result_content():
    """Test the FunctionResultContent class to ensure it initializes correctly."""
    content = Content.from_function_result(call_id="1", result={"param1": "value1"})

    # Check the type and content
    assert content.type == "function_result"
    # Dict results are stringified and stored as text items
    assert "param1" in content.result
    assert "value1" in content.result
    assert content.items is not None
    assert len(content.items) == 1
    assert content.items[0].type == "text"

    # Ensure the instance is of type BaseContent
    assert isinstance(content, Content)


def test_function_result_occurrence_identity_and_status_roundtrip() -> None:
    content = Content.from_function_result(
        call_id="provider-call",
        id="occurrence",
        result="done",
        status="completed",
    )

    restored = Content.from_dict(content.to_dict())
    assert restored.call_id == "provider-call"
    assert restored.id == "occurrence"
    assert restored.status == "completed"


# region UsageDetails


def test_usage_details():
    usage = UsageDetails(input_token_count=5, output_token_count=10, total_token_count=15)
    assert usage["input_token_count"] == 5
    assert usage["output_token_count"] == 10
    assert usage["total_token_count"] == 15


def test_usage_details_addition():
    usage1 = UsageDetails(  # type: ignore[typeddict-unknown-key]
        input_token_count=5,
        output_token_count=10,
        total_token_count=15,
        test1=10,
        test2=20,
    )
    usage2 = UsageDetails(  # type: ignore[typeddict-unknown-key]
        input_token_count=3,
        output_token_count=6,
        total_token_count=9,
        test1=10,
        test3=30,
    )

    combined_usage = add_usage_details(usage1, usage2)
    assert combined_usage["input_token_count"] == 8
    assert combined_usage["output_token_count"] == 16
    assert combined_usage["total_token_count"] == 24
    assert combined_usage["test1"] == 20  # type: ignore[typeddict-item]
    assert combined_usage["test2"] == 20  # type: ignore[typeddict-item]
    assert combined_usage["test3"] == 30  # type: ignore[typeddict-item]


def test_usage_details_fail():
    # TypedDict doesn't validate types at runtime, so this test no longer applies
    # Creating UsageDetails with wrong types won't raise ValueError
    usage = cast(
        UsageDetails,
        {"input_token_count": 5, "output_token_count": 10, "total_token_count": 15, "wrong_type": "42.923"},
    )
    assert usage["wrong_type"] == "42.923"  # type: ignore[typeddict-item]


def test_usage_details_additional_counts():
    usage = UsageDetails(input_token_count=5, output_token_count=10, total_token_count=15, **{"test": 1})  # type: ignore[call-arg, typeddict-unknown-key]
    assert usage.get("test") == 1


def test_usage_details_add_with_none_and_type_errors():
    u = UsageDetails(input_token_count=1)
    # add_usage_details with None returns the non-None value
    v = add_usage_details(u, None)
    assert v == u
    # add_usage_details with None on left
    v2 = add_usage_details(None, u)
    assert v2 == u
    # TypedDict doesn't support + operator, use add_usage_details


def test_usage_details_add_skips_non_int():
    u1 = cast(UsageDetails, {"input_token_count": 10, "other": "test", "flag": True})
    u2 = cast(UsageDetails, {"input_token_count": 10, "another": "test", "flag": 5})
    u3 = add_usage_details(u1, u2)
    assert len(u3.keys()) == 1
    assert "input_token_count" in u3
    assert u3["input_token_count"] == 20
    assert "flag" not in u3


def test_usage_details_add_with_none_returns_copy():
    u = UsageDetails(input_token_count=1)
    v1 = add_usage_details(u, None)
    v2 = add_usage_details(None, u)
    assert v1 == u
    assert v1 is not u
    assert v2 == u
    assert v2 is not u


def test_usage_details_add_with_none_filters_booleans_and_non_ints():
    payload = cast(UsageDetails, {"input_token_count": 5, "flag": True, "text": "skip_me"})
    v1 = add_usage_details(payload, None)
    v2 = add_usage_details(None, payload)
    assert v1 == {"input_token_count": 5}
    assert v1 is not payload
    assert "flag" not in v1
    assert "text" not in v1
    assert v2 == {"input_token_count": 5}
    assert v2 is not payload
    assert "flag" not in v2
    assert "text" not in v2


def test_usage_details_add_both_none_returns_empty():
    result = add_usage_details(None, None)
    assert result == {}
    assert isinstance(result, dict)


# region UserInputRequest and Response


def test_function_approval_request_and_response_creation():
    """Test creating a FunctionApprovalRequestContent and producing a response."""
    fc = Content.from_function_call(call_id="call-1", name="do_something", arguments={"a": 1})
    req = Content.from_function_approval_request(id="req-1", function_call=fc)

    assert req.type == "function_approval_request"
    assert req.function_call == fc
    assert req.id == "req-1"
    assert isinstance(req, Content)

    resp = req.to_function_approval_response(True)

    assert isinstance(resp, Content)
    assert resp.type == "function_approval_response"
    assert resp.approved is True
    assert resp.function_call == fc
    assert resp.id == "req-1"


def test_function_approval_serialization_roundtrip():
    fc = Content.from_function_call(call_id="c2", name="f", arguments='{"x":1}')
    req = Content.from_function_approval_request(id="id-2", function_call=fc, additional_properties={"meta": 1})

    dumped = req.to_dict()
    loaded = Content.from_dict(dumped)

    # Test that the basic properties match
    assert loaded.id == req.id
    assert loaded.additional_properties == req.additional_properties
    assert loaded.function_call.call_id == req.function_call.call_id  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert loaded.function_call.name == req.function_call.name  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert loaded.function_call.arguments == req.function_call.arguments  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]

    # Skip the BaseModel validation test since we're no longer using Pydantic
    # The Content union will need to be handled differently when we fully migrate


def test_function_call_occurrence_id_roundtrips_without_regeneration():
    function_call = Content.from_function_call(
        call_id="provider-call",
        name="f",
        arguments={"x": 1},
        id="af-call-existing",
    )

    restored = Content.from_dict(function_call.to_dict())

    assert restored.id == "af-call-existing"
    assert restored.call_id == "provider-call"


def test_local_function_approval_request_warns_for_legacy_occurrence_identity() -> None:
    function_call = Content.from_function_call(
        call_id="provider-call",
        name="f",
        id="af-call-occurrence",
    )

    with pytest.warns(FutureWarning, match="id differs from function_call.id.*legacy"):
        request = Content.from_function_approval_request(id="provider-call", function_call=function_call)

    assert request.id == "provider-call"
    assert request.function_call is function_call


def test_hosted_function_approval_request_allows_provider_request_identity_without_warning() -> None:
    function_call = Content.from_function_call(
        call_id="provider-call",
        name="hosted",
        id="af-call-occurrence",
        hosted=True,
        server_name="provider",
        additional_properties={"server_label": "provider"},
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        request = Content.from_function_approval_request(
            id="provider-approval-request",
            function_call=function_call,
        )

    assert request.id == "provider-approval-request"
    assert caught == []


def test_legacy_function_call_deserialization_does_not_generate_an_occurrence_id():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        restored = Content.from_dict({
            "type": "function_call",
            "call_id": "legacy-call",
            "name": "f",
            "arguments": {},
        })

    assert restored.id is None
    assert caught == []


def test_function_approval_request_function_call_none_guard():
    """Test that accessing function_call attributes is safe when function_call is None."""
    # Construct a Content with type "function_approval_request" but no function_call.
    # This verifies the None-guard pattern used in samples to prevent AttributeError.
    content = Content("function_approval_request", id="req-none")
    assert content.function_call is None

    # A proper approval request always has function_call set
    fc = Content.from_function_call(call_id="call-1", name="do_something", arguments={"a": 1})
    req = Content.from_function_approval_request(id="req-1", function_call=fc)
    assert req.function_call is not None
    assert req.function_call.name == "do_something"
    assert req.function_call.arguments == {"a": 1}


def test_function_approval_accepts_mcp_call():
    """Ensure FunctionApprovalRequestContent supports MCP server tool calls."""
    mcp_call = Content.from_mcp_server_tool_call(
        call_id="c-mcp", tool_name="tool", server_name="srv", arguments={"x": 1}
    )
    req = Content.from_function_approval_request(id="req-mcp", function_call=mcp_call)

    assert isinstance(req.function_call, Content)
    assert req.function_call.call_id == "c-mcp"
    assert req.function_call.informational_only is True


# region BaseContent Serialization


@mark.parametrize(
    "args",
    [
        {"type": "text", "text": "Hello, world!"},
        {"type": "uri", "uri": "http://example.com", "media_type": "text/html"},
        {"type": "function_call", "call_id": "1", "name": "example_function", "arguments": {}},
        {"type": "function_result", "call_id": "1", "result": {}},
        {"type": "file", "file_id": "file-123"},
        {"type": "vector_store", "vector_store_id": "vs-789"},
    ],
)
def test_ai_content_serialization(args: dict):
    content = Content(**args)
    serialized = content.to_dict()
    deserialized = Content.from_dict(serialized)
    assert content == deserialized


# region Message


def test_chat_message_text():
    """Test the Message class to ensure it initializes correctly with text content."""
    # Create a Message with a role and text content
    message = Message(role="user", contents=["Hello, how are you?"])

    # Check the type and content
    assert message.role == "user"
    assert len(message.contents) == 1
    assert message.contents[0].type == "text"
    assert message.contents[0].text == "Hello, how are you?"
    assert message.text == "Hello, how are you?"

    # Ensure the instance is of type BaseContent
    assert isinstance(message.contents[0], Content)


@pytest.mark.parametrize(
    "message",
    [Message("user", "Hello, how are you?"), Message(role="user", contents="Hello, how are you?")],
    ids=["positional", "keyword"],
)
def test_chat_message_with_single_string_contents(message: Message) -> None:
    """A bare string is one text content, not a sequence of single-character contents."""
    assert len(message.contents) == 1
    assert message.contents[0].type == "text"
    assert message.text == "Hello, how are you?"


def test_chat_message_with_empty_string_contents() -> None:
    message = Message("user", "")

    assert len(message.contents) == 1
    assert message.text == ""


def test_chat_message_contents():
    """Test the Message class to ensure it initializes correctly with contents."""
    # Create a Message with a role and multiple contents
    content1 = Content.from_text("Hello, how are you?")
    content2 = Content.from_text("I'm fine, thank you!")
    message = Message(role="user", contents=[content1, content2])

    # Check the type and content
    assert message.role == "user"
    assert len(message.contents) == 2
    assert message.contents[0].type == "text"
    assert message.contents[1].type == "text"
    assert message.contents[0].text == "Hello, how are you?"
    assert message.contents[1].text == "I'm fine, thank you!"
    assert message.text == "Hello, how are you? I'm fine, thank you!"


def test_chat_message_with_chatrole_instance():
    m = Message(role="user", contents=["hi"])
    assert m.role == "user"
    assert m.text == "hi"


# region ChatResponse


def test_chat_response():
    """Test the ChatResponse class to ensure it initializes correctly with a message."""
    # Create a Message
    message = Message(role="assistant", contents=["I'm doing well, thank you!"])

    # Create a ChatResponse with the message
    response = ChatResponse(messages=message)

    # Check the type and content
    assert response.messages[0].role == "assistant"
    assert response.messages[0].text == "I'm doing well, thank you!"
    assert isinstance(response.messages[0], Message)
    # __str__ returns text
    assert str(response) == response.text


def test_chat_response_accepts_model_alias() -> None:
    """Test ChatResponse accepts model and exposes it through model alias."""
    response = ChatResponse(messages=Message(role="assistant", contents=["Hello"]), model="claude-test")

    assert response.model == "claude-test"
    assert response.model == "claude-test"


class OutputModel(BaseModel):
    response: str


def test_chat_response_with_format():
    """Test the ChatResponse class to ensure it initializes correctly with a message."""
    # Create a Message
    message = Message(role="assistant", contents=['{"response": "Hello"}'])

    # Create a ChatResponse with the message
    response = ChatResponse(messages=message, response_format=OutputModel)

    # Check the type and content
    assert response.messages[0].role == "assistant"
    assert response.messages[0].text == '{"response": "Hello"}'
    assert isinstance(response.messages[0], Message)
    assert response.text == '{"response": "Hello"}'
    assert response.value is not None
    assert response.value.response == "Hello"


def test_chat_response_with_format_init():
    """Test the ChatResponse class to ensure it initializes correctly with a message."""
    # Create a Message
    message = Message(role="assistant", contents=['{"response": "Hello"}'])

    # Create a ChatResponse with the message
    response = ChatResponse(messages=message, response_format=OutputModel)

    # Check the type and content
    assert response.messages[0].role == "assistant"
    assert response.messages[0].text == '{"response": "Hello"}'
    assert isinstance(response.messages[0], Message)
    assert response.text == '{"response": "Hello"}'
    assert response.value is not None
    assert response.value.response == "Hello"


def test_chat_response_with_mapping_response_format() -> None:
    """ChatResponse.value should parse JSON when response_format is a mapping."""
    message = Message(role="assistant", contents=['{"response": "Hello"}'])
    response = ChatResponse(
        messages=message,
        response_format={"type": "object", "properties": {"response": {"type": "string"}}},
    )

    assert response.value is not None
    assert isinstance(response.value, dict)
    assert response.value["response"] == "Hello"


def test_chat_response_value_parses_split_structured_text_without_changing_message_text() -> None:
    """ChatResponse.value should not use Message.text spacing between structured output chunks."""
    message = Message(role="assistant", contents=[Content.from_text('{ "respon'), Content.from_text('se": "Hello" }')])
    response = ChatResponse(messages=message, response_format=OutputModel)

    assert message.text == '{ "respon se": "Hello" }'
    assert response.text == '{ "respon se": "Hello" }'
    assert response.value is not None
    assert response.value.response == "Hello"


def test_chat_response_value_parses_final_message_with_response_format() -> None:
    """ChatResponse.value should ignore intermediate messages when parsing structured output."""
    response = ChatResponse(
        messages=[
            Message(role="assistant", contents=['{"skill_name": "building-permit-compliance"}']),
            Message(role="assistant", contents=['{"response": "Hello"}']),
        ],
        response_format=OutputModel,
    )

    assert response.text == '{"skill_name": "building-permit-compliance"}\n{"response": "Hello"}'
    assert response.value is not None
    assert response.value.response == "Hello"


def test_agent_response_value_parses_split_structured_text_without_changing_message_text() -> None:
    """AgentResponse.value should not use Message.text spacing between structured output chunks."""
    message = Message(role="assistant", contents=[Content.from_text('{"response": "Hel'), Content.from_text('lo"}')])
    response = AgentResponse(messages=message, response_format=OutputModel)

    assert message.text == '{"response": "Hel lo"}'
    assert response.text == '{"response": "Hel lo"}'
    assert response.value is not None
    assert response.value.response == "Hello"


def test_agent_response_value_parses_final_message_with_response_format() -> None:
    """AgentResponse.value should ignore intermediate messages when parsing structured output."""
    response = AgentResponse(
        messages=[
            Message(role="assistant", contents=['{"skill_name": "building-permit-compliance"}']),
            Message(role="assistant", contents=['{"response": "Hello"}']),
        ],
        response_format=OutputModel,
    )

    assert response.text == '{"skill_name": "building-permit-compliance"}\n{"response": "Hello"}'
    assert response.value is not None
    assert response.value.response == "Hello"


def test_chat_response_value_handles_text_content_without_text() -> None:
    """ChatResponse.value should ignore text content with no text value."""
    message = Message(role="assistant", contents=[Content.from_dict({"type": "text"})])
    response = ChatResponse(messages=message, response_format=OutputModel)

    assert response.value is None


def test_agent_response_mapping_value_parses_final_message() -> None:
    """AgentResponse.value should parse the final message for JSON schema mappings."""
    response = AgentResponse(
        messages=[
            Message(role="assistant", contents=['{"skill_name": "building-permit-compliance"}']),
            Message(role="assistant", contents=['{"response": "Hello"}']),
        ],
        response_format={"type": "object", "properties": {"response": {"type": "string"}}},
    )

    assert response.value is not None
    assert isinstance(response.value, dict)
    assert response.value["response"] == "Hello"


def test_chat_response_value_ignores_trailing_non_assistant_message() -> None:
    """ChatResponse.value should parse the final assistant message when later tool output exists."""
    response = ChatResponse(
        messages=[
            Message(role="assistant", contents=['{"response": "Hello"}']),
            Message(role="tool", contents=["tool output is not structured JSON"]),
        ],
        response_format=OutputModel,
    )

    assert response.value is not None
    assert response.value.response == "Hello"


def test_agent_response_value_ignores_trailing_non_assistant_message() -> None:
    """AgentResponse.value should parse the final assistant message when later tool output exists."""
    response = AgentResponse(
        messages=[
            Message(role="assistant", contents=['{"response": "Hello"}']),
            Message(role="tool", contents=["tool output is not structured JSON"]),
        ],
        response_format=OutputModel,
    )

    assert response.value is not None
    assert response.value.response == "Hello"


def test_parse_structured_response_value_empty_text_with_pydantic_model() -> None:
    """Empty text should return None instead of raising when response_format is a Pydantic model."""
    result = _parse_structured_response_value("", OutputModel)
    assert result is None


def test_parse_structured_response_value_empty_text_with_mapping() -> None:
    """Empty text should return None instead of raising when response_format is a mapping."""
    result = _parse_structured_response_value("", {"type": "object"})
    assert result is None


def test_chat_response_value_with_empty_text_and_response_format() -> None:
    """ChatResponse.value should return None when text is empty and response_format is set."""
    message = Message(role="assistant", contents=[""])
    response = ChatResponse(messages=message, response_format=OutputModel)
    assert response.value is None


def test_agent_response_value_with_empty_text_and_response_format() -> None:
    """AgentResponse.value should return None when text is empty and response_format is set."""
    message = Message(role="assistant", contents=[""])
    response = AgentResponse(messages=message, response_format=OutputModel)
    assert response.value is None


def test_chat_response_value_raises_on_invalid_schema():
    """Test that value property raises ValidationError with field constraint details."""

    class StrictSchema(BaseModel):
        id: Literal[5]
        name: str = Field(min_length=10)
        score: int = Field(gt=0, le=100)

    message = Message(role="assistant", contents=['{"id": 1, "name": "test", "score": -5}'])
    response = ChatResponse(messages=message, response_format=StrictSchema)

    with raises(ValidationError) as exc_info:
        _ = response.value

    errors = exc_info.value.errors()
    error_fields = {e["loc"][0] for e in errors}
    assert "id" in error_fields, "Expected 'id' Literal constraint error"
    assert "name" in error_fields, "Expected 'name' min_length constraint error"
    assert "score" in error_fields, "Expected 'score' gt constraint error"


def test_agent_response_value_raises_on_invalid_schema():
    """Test that AgentResponse.value property raises ValidationError with field constraint details."""

    class StrictSchema(BaseModel):
        id: Literal[5]
        name: str = Field(min_length=10)
        score: int = Field(gt=0, le=100)

    message = Message(role="assistant", contents=['{"id": 1, "name": "test", "score": -5}'])
    response = AgentResponse(messages=message, response_format=StrictSchema)

    with raises(ValidationError) as exc_info:
        _ = response.value

    errors = exc_info.value.errors()
    error_fields = {e["loc"][0] for e in errors}
    assert "id" in error_fields, "Expected 'id' Literal constraint error"
    assert "name" in error_fields, "Expected 'name' min_length constraint error"
    assert "score" in error_fields, "Expected 'score' gt constraint error"


# region ChatResponseUpdate


def test_chat_response_update():
    """Test the ChatResponseUpdate class to ensure it initializes correctly with a message."""
    # Create a Message
    message = Content.from_text(text="I'm doing well, thank you!")

    # Create a ChatResponseUpdate with the message
    response_update = ChatResponseUpdate(contents=[message])

    # Check the type and content
    assert response_update.contents[0].text == "I'm doing well, thank you!"
    assert response_update.contents[0].type == "text"
    assert response_update.text == "I'm doing well, thank you!"


def test_chat_response_update_accepts_model_alias() -> None:
    """Test ChatResponseUpdate accepts model and exposes it through model alias."""
    response_update = ChatResponseUpdate(contents=[Content.from_text("Hello")], model="claude-test")

    assert response_update.model == "claude-test"
    assert response_update.model == "claude-test"


def test_chat_response_updates_to_chat_response_one():
    """Test converting ChatResponseUpdate to ChatResponse."""
    # Create a Message
    message1 = Content.from_text("I'm doing well, ")
    message2 = Content.from_text("thank you!")

    # Create a ChatResponseUpdate with the message
    response_updates = [
        ChatResponseUpdate(contents=[message1], message_id="1"),
        ChatResponseUpdate(contents=[message2], message_id="1"),
    ]

    # Convert to ChatResponse
    chat_response = ChatResponse.from_updates(response_updates)

    # Check the type and content
    assert len(chat_response.messages) == 1
    assert chat_response.text == "I'm doing well, thank you!"
    assert isinstance(chat_response.messages[0], Message)
    assert len(chat_response.messages[0].contents) == 1
    assert chat_response.messages[0].message_id == "1"


def test_chat_response_updates_to_chat_response_two():
    """Test converting ChatResponseUpdate to ChatResponse."""
    # Create a Message
    message1 = Content.from_text("I'm doing well, ")
    message2 = Content.from_text("thank you!")

    # Create a ChatResponseUpdate with the message
    response_updates = [
        ChatResponseUpdate(contents=[message1], message_id="1"),
        ChatResponseUpdate(contents=[message2], message_id="2"),
    ]

    # Convert to ChatResponse
    chat_response = ChatResponse.from_updates(response_updates)

    # Check the type and content
    assert len(chat_response.messages) == 2
    assert chat_response.text == "I'm doing well, \nthank you!"
    assert isinstance(chat_response.messages[0], Message)
    assert chat_response.messages[0].message_id == "1"
    assert isinstance(chat_response.messages[1], Message)
    assert chat_response.messages[1].message_id == "2"


@mark.parametrize(
    ("response_type", "update_type"),
    [(ChatResponse, ChatResponseUpdate), (AgentResponse, AgentResponseUpdate)],
)
def test_response_update_replace_replaces_logical_message_contents(response_type: Any, update_type: Any) -> None:
    updates = [
        update_type(
            contents=[
                Content.from_text("old"),
                Content.from_uri("https://example.com/old"),
            ],
            role="assistant",
            message_id="message-1",
        ),
        update_type(
            contents=[
                Content.from_uri("https://example.com/new"),
                Content.from_data(b"new", media_type="application/octet-stream"),
            ],
            role="assistant",
            message_id="message-1",
            merge_mode="replace",
        ),
    ]

    response = response_type.from_updates(updates)

    assert len(response.messages) == 1
    assert [content.type for content in response.messages[0].contents] == ["uri", "data"]
    assert updates[1].to_dict()["merge_mode"] == "replace"
    assert update_type.from_dict(updates[1].to_dict()).merge_mode == "replace"


@mark.parametrize("update_type", [ChatResponseUpdate, AgentResponseUpdate])
def test_response_update_rejects_invalid_merge_mode(update_type: Any) -> None:
    with raises(ValueError, match="Invalid merge mode"):
        update_type(merge_mode=cast(Any, "invalid"))


def test_chat_response_updates_to_chat_response_multiple():
    """Test converting ChatResponseUpdate to ChatResponse."""
    # Create a Message
    message1 = Content.from_text("I'm doing well, ")
    message2 = Content.from_text("thank you!")

    # Create a ChatResponseUpdate with the message
    response_updates = [
        ChatResponseUpdate(contents=[message1], message_id="1"),
        ChatResponseUpdate(contents=[Content.from_text_reasoning(text="Additional context")], message_id="1"),
        ChatResponseUpdate(contents=[message2], message_id="1"),
    ]

    # Convert to ChatResponse
    chat_response = ChatResponse.from_updates(response_updates)

    # Check the type and content
    assert len(chat_response.messages) == 1
    assert chat_response.text == "I'm doing well,  thank you!"
    assert isinstance(chat_response.messages[0], Message)
    assert len(chat_response.messages[0].contents) == 3
    assert chat_response.messages[0].message_id == "1"


def test_chat_response_updates_to_chat_response_multiple_multiple():
    """Test converting ChatResponseUpdate to ChatResponse."""
    # Create a Message
    message1 = Content.from_text("I'm doing well, ", raw_representation="I'm doing well, ")
    message2 = Content.from_text("thank you!")

    # Create a ChatResponseUpdate with the message
    response_updates = [
        ChatResponseUpdate(contents=[message1], message_id="1"),
        ChatResponseUpdate(contents=[message2], message_id="1"),
        ChatResponseUpdate(contents=[Content.from_text_reasoning(text="Additional context")], message_id="1"),
        ChatResponseUpdate(contents=[Content.from_text(text="More context")], message_id="1"),
        ChatResponseUpdate(contents=[Content.from_text("Final part")], message_id="1"),
    ]

    # Convert to ChatResponse
    chat_response = ChatResponse.from_updates(response_updates)

    # Check the type and content
    assert len(chat_response.messages) == 1
    assert isinstance(chat_response.messages[0], Message)
    assert chat_response.messages[0].message_id == "1"
    assert chat_response.messages[0].contents[0].raw_representation is None

    assert len(chat_response.messages[0].contents) == 3
    assert chat_response.messages[0].contents[0].type == "text"
    assert chat_response.messages[0].contents[0].text == "I'm doing well, thank you!"
    assert chat_response.messages[0].contents[1].type == "text_reasoning"
    assert chat_response.messages[0].contents[1].text == "Additional context"
    assert chat_response.messages[0].contents[2].type == "text"
    assert chat_response.messages[0].contents[2].text == "More contextFinal part"

    assert chat_response.text == "I'm doing well, thank you! More contextFinal part"


async def test_chat_response_from_async_generator():
    async def gen() -> AsyncIterable[ChatResponseUpdate]:
        yield ChatResponseUpdate(contents=[Content.from_text("Hello")], message_id="1")
        yield ChatResponseUpdate(contents=[Content.from_text(" world")], message_id="1")

    resp = await ChatResponse.from_update_generator(gen())
    assert resp.text == "Hello world"


async def test_chat_response_from_async_generator_output_format():
    async def gen() -> AsyncIterable[ChatResponseUpdate]:
        yield ChatResponseUpdate(contents=[Content.from_text('{ "respon')], message_id="1")
        yield ChatResponseUpdate(contents=[Content.from_text('se": "Hello" }')], message_id="1")

    resp = await ChatResponse.from_update_generator(gen(), output_format_type=OutputModel)
    assert resp.text == '{ "response": "Hello" }'
    assert resp.value is not None
    assert resp.value.response == "Hello"


async def test_chat_response_from_async_generator_output_format_in_method():
    async def gen() -> AsyncIterable[ChatResponseUpdate]:
        yield ChatResponseUpdate(contents=[Content.from_text('{ "respon')], message_id="1")
        yield ChatResponseUpdate(contents=[Content.from_text('se": "Hello" }')], message_id="1")

    resp = await ChatResponse.from_update_generator(gen(), output_format_type=OutputModel)
    assert resp.text == '{ "response": "Hello" }'
    assert resp.value is not None
    assert resp.value.response == "Hello"


async def test_chat_response_from_async_generator_mapping_response_format() -> None:
    async def gen() -> AsyncIterable[ChatResponseUpdate]:
        yield ChatResponseUpdate(contents=[Content.from_text('{ "respon')], message_id="1")
        yield ChatResponseUpdate(contents=[Content.from_text('se": "Hello" }')], message_id="1")

    resp = await ChatResponse.from_update_generator(
        gen(),
        output_format_type={"type": "object", "properties": {"response": {"type": "string"}}},
    )

    assert resp.text == '{ "response": "Hello" }'
    assert resp.value is not None
    assert isinstance(resp.value, dict)
    assert resp.value["response"] == "Hello"


def test_chat_response_from_streaming_updates_parses_final_assistant_message() -> None:
    """Combined streaming updates should parse the final assistant message, not trailing tool output."""
    updates = [
        ChatResponseUpdate(
            role="assistant",
            message_id="skill-message",
            contents=[Content.from_text('{"skill_name": "building-permit-compliance"}')],
        ),
        ChatResponseUpdate(
            role="assistant",
            message_id="final-message",
            contents=[Content.from_text('{"respon')],
        ),
        ChatResponseUpdate(
            message_id="final-message",
            contents=[Content.from_text('se": "Hello"}')],
        ),
        ChatResponseUpdate(
            role="tool",
            message_id="tool-message",
            contents=[Content.from_text("tool output is not structured JSON")],
        ),
    ]

    response = ChatResponse.from_updates(updates, output_format_type=OutputModel)

    assert [message.role for message in response.messages] == ["assistant", "assistant", "tool"]
    assert response.value is not None
    assert response.value.response == "Hello"


def test_chat_response_to_updates_carries_response_level_fields() -> None:
    response = ChatResponse(
        messages=[
            Message(role="assistant", contents=[Content.from_text("first")], message_id="m1"),
            Message(role="tool", contents=[Content.from_text("second")], message_id="m2"),
        ],
        response_id="resp-1",
        conversation_id="conv-1",
        model="model-1",
        created_at="2024-01-01T00:00:00Z",
        finish_reason="stop",
        continuation_token=cast(Any, {"token": "token-1"}),
        usage_details=UsageDetails(input_token_count=3, output_token_count=5),
        additional_properties={"custom": "value"},
    )

    round_tripped = ChatResponse.from_updates(response.to_updates())

    assert round_tripped.response_id == "resp-1"
    assert round_tripped.conversation_id == "conv-1"
    assert round_tripped.model == "model-1"
    assert round_tripped.created_at == response.created_at
    assert round_tripped.finish_reason == "stop"
    assert round_tripped.continuation_token == {"token": "token-1"}
    assert round_tripped.additional_properties["custom"] == "value"
    assert round_tripped.usage_details is not None
    assert round_tripped.usage_details["input_token_count"] == 3
    assert round_tripped.usage_details["output_token_count"] == 5
    assert [message.role for message in round_tripped.messages] == ["assistant", "tool"]
    assert round_tripped.text == response.text


def test_chat_response_to_updates_without_messages_still_carries_fields() -> None:
    response = ChatResponse(messages=[], response_id="resp-1", model="model-1", finish_reason="stop")

    updates = response.to_updates()

    assert len(updates) == 1
    assert updates[0].response_id == "resp-1"
    assert updates[0].model == "model-1"
    assert updates[0].finish_reason == "stop"


# region ToolMode


def test_chat_tool_mode():
    """Test the ToolMode class to ensure it initializes correctly."""
    # Create instances of ToolMode
    auto_mode: ToolMode = {"mode": "auto"}
    required_any: ToolMode = {"mode": "required"}
    required_mode: ToolMode = {"mode": "required", "required_function_name": "example_function"}
    none_mode: ToolMode = {"mode": "none"}
    allowed_mode: ToolMode = {"mode": "auto", "allowed_tools": ["get_weather", "search_docs"]}

    # Check the type and content
    assert auto_mode["mode"] == "auto"
    assert "required_function_name" not in auto_mode
    assert "allowed_tools" not in auto_mode
    assert required_any["mode"] == "required"
    assert "required_function_name" not in required_any
    assert required_mode["mode"] == "required"
    assert required_mode["required_function_name"] == "example_function"
    assert none_mode["mode"] == "none"
    assert "required_function_name" not in none_mode
    assert allowed_mode["mode"] == "auto"
    assert allowed_mode["allowed_tools"] == ["get_weather", "search_docs"]

    # equality of dicts
    assert {"mode": "required", "required_function_name": "example_function"} == {
        "mode": "required",
        "required_function_name": "example_function",
    }


def test_chat_tool_mode_from_dict():
    """Test creating ToolMode from a dictionary."""
    mode: ToolMode = {"mode": "required", "required_function_name": "example_function"}

    # Check the type and content
    assert mode["mode"] == "required"
    assert mode["required_function_name"] == "example_function"


# region ChatOptions


def test_chat_options_init() -> None:
    """Test that ChatOptions can be created as a TypedDict."""
    options: ChatOptions = {}
    assert options.get("model") is None

    # With values
    options_with_model: ChatOptions = {"model": "gpt-4o", "temperature": 0.7}
    assert options_with_model.get("model") == "gpt-4o"
    assert options_with_model.get("temperature") == 0.7


def test_chat_options_tool_choice_validation():
    """Test validate_tool_mode utility function."""
    # Valid string values
    assert validate_tool_mode("auto") == {"mode": "auto"}
    assert validate_tool_mode("required") == {"mode": "required"}
    assert validate_tool_mode("none") == {"mode": "none"}

    # Valid ToolMode dict values
    assert validate_tool_mode({"mode": "auto"}) == {"mode": "auto"}
    assert validate_tool_mode({"mode": "required"}) == {"mode": "required"}
    assert validate_tool_mode({"mode": "required", "required_function_name": "example_function"}) == {
        "mode": "required",
        "required_function_name": "example_function",
    }
    assert validate_tool_mode({"mode": "none"}) == {"mode": "none"}

    # None should remain unset
    assert validate_tool_mode(None) is None

    with raises(ContentError):
        validate_tool_mode("invalid_mode")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    with raises(ContentError):
        validate_tool_mode({"mode": "invalid_mode"})  # type: ignore[arg-type, typeddict-item]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    with raises(ContentError):
        validate_tool_mode({"mode": "auto", "required_function_name": "should_not_be_here"})

    # Valid allowed_tools
    assert validate_tool_mode({"mode": "auto", "allowed_tools": ["get_weather"]}) == {
        "mode": "auto",
        "allowed_tools": ["get_weather"],
    }
    assert validate_tool_mode({"mode": "auto", "allowed_tools": ["get_weather", "search_docs"]}) == {
        "mode": "auto",
        "allowed_tools": ["get_weather", "search_docs"],
    }

    # allowed_tools valid with required mode
    assert validate_tool_mode({"mode": "required", "allowed_tools": ["get_weather"]}) == {
        "mode": "required",
        "allowed_tools": ["get_weather"],
    }

    # allowed_tools invalid with none mode
    with raises(ContentError):
        validate_tool_mode({"mode": "none", "allowed_tools": ["get_weather"]})

    # allowed_tools must be a non-string sequence of strings
    with raises(ContentError):
        validate_tool_mode({"mode": "auto", "allowed_tools": "get_weather"})  # type: ignore[arg-type, typeddict-item]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    with raises(ContentError):
        validate_tool_mode({"mode": "auto", "allowed_tools": 123})  # type: ignore[arg-type, typeddict-item]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    with raises(ContentError):
        validate_tool_mode({"mode": "auto", "allowed_tools": ["get_weather", 123]})  # type: ignore[arg-type, list-item]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    # Empty list is valid (caller explicitly allows no tools)
    assert validate_tool_mode({"mode": "auto", "allowed_tools": []}) == {
        "mode": "auto",
        "allowed_tools": [],
    }

    # Tuple is normalized to list
    result = validate_tool_mode({"mode": "auto", "allowed_tools": ("get_weather",)})  # type: ignore[arg-type, typeddict-item]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert result is not None
    assert result["allowed_tools"] == ["get_weather"]


def test_chat_options_merge(tool_tool, ai_tool) -> None:
    """Test merge_chat_options utility function."""
    options1: ChatOptions = {
        "model": "gpt-4o",
        "tools": [tool_tool],
        "logit_bias": {"x": 1},
        "metadata": {"a": "b"},
    }
    options2: ChatOptions = {"model": "gpt-4.1", "tools": [ai_tool]}
    assert options1 != options2

    # Merge options - override takes precedence for non-collection fields
    options3 = merge_chat_options(options1, options2)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    assert options3.get("model") == "gpt-4.1"
    assert options3.get("tools") == [tool_tool, ai_tool]  # tools are combined
    assert options3.get("logit_bias") == {"x": 1}  # base value preserved
    assert options3.get("metadata") == {"a": "b"}  # base value preserved


def test_append_instructions_combines_plain_strings() -> None:
    """String instructions are concatenated with a newline."""
    assert _append_instructions("Base.", "Added.") == "Base.\nAdded."


def test_append_instructions_returns_the_populated_side_when_one_is_empty() -> None:
    """An empty base or addition leaves the other side untouched."""
    blocks = [{"type": "text", "text": "Base."}]

    assert _append_instructions(None, "Added.") == "Added."
    assert _append_instructions("Base.", None) == "Base."
    assert _append_instructions([], "Added.") == "Added."
    assert _append_instructions(blocks, "") == blocks


def test_append_instructions_preserves_structured_instructions() -> None:
    """A structured base is extended element-wise instead of being coerced to a string."""
    blocks = [
        {"type": "text", "text": "Stable.", "block_options": {"pinned": True}},
        {"type": "text", "text": "Dynamic."},
    ]

    combined = _append_instructions(blocks, "Added.")

    # The leading blocks must stay unchanged for providers that treat them as a stable prefix.
    assert combined == [*blocks, "Added."]
    assert blocks == [
        {"type": "text", "text": "Stable.", "block_options": {"pinned": True}},
        {"type": "text", "text": "Dynamic."},
    ]


def test_append_instructions_promotes_a_string_base_when_the_addition_is_structured() -> None:
    """A string base becomes the first element when structured instructions are appended."""
    assert _append_instructions("Base.", [{"type": "text", "text": "Added."}]) == [
        "Base.",
        {"type": "text", "text": "Added."},
    ]


def test_append_instructions_treats_a_single_mapping_as_one_element() -> None:
    """A lone structured block is appended whole, not iterated into its keys."""
    block = {"type": "text", "text": "Stable.", "block_options": {"pinned": True}}

    assert _append_instructions(block, "Added.") == [block, "Added."]
    assert _append_instructions("Base.", block) == ["Base.", block]


def test_chat_options_merge_preserves_structured_instructions() -> None:
    """merge_chat_options must not stringify provider-native structured instructions."""
    blocks = [{"type": "text", "text": "Stable.", "block_options": {"pinned": True}}]
    base: ChatOptions = {"instructions": blocks}  # type: ignore[typeddict-item]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    override: ChatOptions = {"instructions": "Added."}

    merged = merge_chat_options(base, override)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    assert merged.get("instructions") == [*blocks, "Added."]


def test_chat_options_and_tool_choice_override() -> None:
    """Test that tool_choice from other takes precedence in ChatOptions merge."""
    # Agent-level defaults to "auto"
    agent_options: ChatOptions = {"model": "gpt-4o", "tool_choice": "auto"}
    # Run-level specifies "required"
    run_options: ChatOptions = {"tool_choice": "required"}

    merged = merge_chat_options(agent_options, run_options)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    # Run-level should override agent-level
    assert merged.get("tool_choice") == "required"
    assert merged.get("model") == "gpt-4o"  # Other fields preserved


def test_chat_options_and_tool_choice_none_in_other_uses_self() -> None:
    """Test that when other.tool_choice is None, self.tool_choice is used."""
    agent_options: ChatOptions = {"tool_choice": "auto"}
    run_options: ChatOptions = {"model": "gpt-4.1"}  # tool_choice is None

    merged = merge_chat_options(agent_options, run_options)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    # Should keep agent-level tool_choice since run-level is None
    assert merged.get("tool_choice") == "auto"
    assert merged.get("model") == "gpt-4.1"


def test_chat_options_and_tool_choice_with_tool_mode() -> None:
    """Test ChatOptions merge with ToolMode objects."""
    agent_options: ChatOptions = {"tool_choice": "auto"}
    run_options: ChatOptions = {"tool_choice": "required"}

    merged = merge_chat_options(agent_options, run_options)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    assert merged.get("tool_choice") == "required"
    assert merged.get("tool_choice") == "required"


def test_chat_options_and_tool_choice_required_specific_function() -> None:
    """Test ChatOptions merge with required specific function."""
    agent_options: ChatOptions = {"tool_choice": "auto"}
    run_options: ChatOptions = {"tool_choice": {"mode": "required", "required_function_name": "get_weather"}}

    merged = merge_chat_options(agent_options, run_options)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    tool_choice = merged.get("tool_choice")
    assert isinstance(tool_choice, dict)
    assert tool_choice == {"mode": "required", "required_function_name": "get_weather"}
    assert tool_choice["required_function_name"] == "get_weather"  # pyrefly: ignore[unsupported-operation]


# region Agent Response Fixtures


@fixture
def chat_message() -> Message:
    return Message(role="user", contents=["Hello"])


@fixture
def text_content() -> Content:
    return Content.from_text(text="Test content")


@fixture
def agent_response(chat_message: Message) -> AgentResponse:
    return AgentResponse(messages=chat_message)


@fixture
def agent_response_update(text_content: Content) -> AgentResponseUpdate:
    return AgentResponseUpdate(role="assistant", contents=[text_content])


# region AgentResponse


def test_agent_run_response_init_single_message(chat_message: Message) -> None:
    response = AgentResponse(messages=chat_message)
    assert response.messages == [chat_message]


def test_agent_run_response_init_list_messages(chat_message: Message) -> None:
    response = AgentResponse(messages=[chat_message, chat_message])
    assert len(response.messages) == 2
    assert response.messages[0] == chat_message


def test_agent_run_response_init_none_messages() -> None:
    response = AgentResponse()
    assert response.messages == []


def test_agent_run_response_text_property(chat_message: Message) -> None:
    response = AgentResponse(messages=[chat_message, chat_message])
    assert response.text == "Hello\nHello"


def test_agent_run_response_text_separates_messages_around_tool_calls() -> None:
    # A preamble before a tool call and the final answer are separate messages and must not run together
    response = AgentResponse(
        messages=[
            Message("assistant", [Content.from_text("Let me check."), Content.from_function_call("c1", "get_weather")]),
            Message("tool", [Content.from_function_result("c1", result="sunny")]),
            Message("assistant", ["It is sunny."]),
        ]
    )
    assert response.text == "Let me check.\nIt is sunny."


def test_agent_run_response_text_property_empty() -> None:
    response = AgentResponse()
    assert response.text == ""


def test_agent_run_response_from_updates(agent_response_update: AgentResponseUpdate) -> None:
    updates = [agent_response_update, agent_response_update]
    response = AgentResponse.from_updates(updates)
    assert len(response.messages) > 0
    assert response.text == "Test contentTest content"


@mark.parametrize(
    ("response_type", "update_type"),
    [(ChatResponse, ChatResponseUpdate), (AgentResponse, AgentResponseUpdate)],
)
def test_response_only_update_does_not_create_message(response_type: Any, update_type: Any) -> None:
    response = response_type()
    raw = object()
    update = update_type(
        response_id="response-1",
        created_at="2026-10-21T00:00:00Z",
        finish_reason="stop",
        additional_properties={"provider": {"key": "value"}},
        continuation_token={"token": "next"},
        raw_representation=raw,
    )
    _set_operation_state(update, "in_progress")
    if isinstance(update, ChatResponseUpdate):
        update.conversation_id = "conversation-1"
        update.model = "model-1"
    else:
        update.agent_id = "agent-1"

    _process_update(response, update)

    assert response.messages == []
    assert response.response_id == "response-1"
    assert response.created_at == update.created_at
    assert response.finish_reason == "stop"
    assert response.additional_properties == {"provider": {"key": "value"}}
    assert response.continuation_token == {"token": "next"}
    assert response.raw_representation == [raw]
    assert _get_operation_state(response) == "in_progress"
    if isinstance(response, ChatResponse):
        assert response.conversation_id == "conversation-1"
        assert response.model == "model-1"
    else:
        assert response.agent_id == "agent-1"

    terminal = update_type()
    _set_operation_state(terminal, "terminal")
    _process_update(response, terminal)
    assert response.messages == []
    assert response.continuation_token is None
    assert _get_operation_state(response) == "terminal"


@mark.parametrize(
    ("response_type", "update_type"),
    [(ChatResponse, ChatResponseUpdate), (AgentResponse, AgentResponseUpdate)],
)
@mark.parametrize("with_content", [False, True])
@mark.parametrize("from_generator", [False, True])
async def test_response_only_updates_preserve_reconstructed_messages(
    response_type: Any, update_type: Any, with_content: bool, from_generator: bool
) -> None:
    updates = [update_type(additional_properties={"provider": {"before": True}})]
    if with_content:
        updates.extend([
            update_type(contents=[Content.from_text("Hello ")], role="assistant", message_id="m1"),
            update_type(additional_properties={"provider": {"between": True}}),
            update_type(contents=[Content.from_text("world")], message_id="m1"),
        ])
    updates.append(update_type(additional_properties={"provider": {"after": True}}, finish_reason="stop"))

    async def generate() -> AsyncIterator[Any]:
        for update in updates:
            yield update

    if from_generator:
        response = await response_type.from_update_generator(generate())
    else:
        response = response_type.from_updates(updates)

    assert response.additional_properties == {
        "provider": {"before": True, "after": True, **({"between": True} if with_content else {})}
    }
    assert response.finish_reason == "stop"
    assert len(response.messages) == int(with_content)
    if with_content:
        assert response.messages[0].text == "Hello world"
        assert response.messages[0].role == "assistant"
        assert response.messages[0].message_id == "m1"


@mark.parametrize(
    ("response_type", "update_type"),
    [(ChatResponse, ChatResponseUpdate), (AgentResponse, AgentResponseUpdate)],
)
@mark.parametrize("header", [{"role": "tool"}, {"author_name": "writer"}, {"message_id": "m1"}])
def test_empty_message_header_is_preserved(response_type: Any, update_type: Any, header: dict[str, str]) -> None:
    response = response_type()
    _process_update(response, update_type(**header))
    assert len(response.messages) == 1
    for key, value in header.items():
        assert getattr(response.messages[0], key) == value


@mark.parametrize(
    ("response_type", "update_type"),
    [(ChatResponse, ChatResponseUpdate), (AgentResponse, AgentResponseUpdate)],
)
def test_empty_replacement_still_clears_message(response_type: Any, update_type: Any) -> None:
    response = response_type(messages=[Message("assistant", ["old"], message_id="m1")])
    _process_update(response, update_type(merge_mode="replace"))
    assert len(response.messages) == 1
    assert response.messages[0].contents == []
    assert response.messages[0].message_id == "m1"
    assert (
        response_type.from_updates([
            update_type(contents=[Content.from_text("old")], message_id="m1"),
            update_type(merge_mode="replace"),
        ]).messages
        == []
    )


@pytest.mark.parametrize(
    ("response_type", "update_type"),
    [(ChatResponse, ChatResponseUpdate), (AgentResponse, AgentResponseUpdate)],
    ids=["chat", "agent"],
)
def test_from_updates_starts_new_message_when_author_changes(response_type: Any, update_type: Any) -> None:
    """Test that updates from different authors without message ids are not merged into one message."""
    response = response_type.from_updates([
        update_type(contents=[Content.from_text("Draft ")], role="assistant", author_name="writer"),
        update_type(contents=[Content.from_text("text.")], role="assistant"),
        update_type(contents=[Content.from_text("Looks good.")], role="assistant", author_name="reviewer"),
    ])

    assert [(message.author_name, message.text) for message in response.messages] == [
        ("writer", "Draft text."),
        ("reviewer", "Looks good."),
    ]


def test_from_updates_keeps_one_message_when_author_is_first_set() -> None:
    """Test that a message without an author takes the author of a later update instead of splitting."""
    response = AgentResponse.from_updates([
        AgentResponseUpdate(contents=[Content.from_text("Hello ")], role="assistant"),
        AgentResponseUpdate(contents=[Content.from_text("world")], role="assistant", author_name="writer"),
    ])

    assert [(message.author_name, message.text) for message in response.messages] == [("writer", "Hello world")]


def test_from_updates_starts_new_message_for_interleaved_authors() -> None:
    """Test that interleaved updates from two authors keep each run of updates with its author."""
    response = AgentResponse.from_updates([
        AgentResponseUpdate(contents=[Content.from_text("A1")], role="assistant", author_name="alpha"),
        AgentResponseUpdate(contents=[Content.from_text("B1")], role="assistant", author_name="beta"),
        AgentResponseUpdate(contents=[Content.from_text("A2")], role="assistant", author_name="alpha"),
    ])

    assert [(message.author_name, message.text) for message in response.messages] == [
        ("alpha", "A1"),
        ("beta", "B1"),
        ("alpha", "A2"),
    ]


def test_from_updates_starts_new_message_for_authors_sharing_a_message_id() -> None:
    """Test that a different author starts a new message even when the message id is the same."""
    response = AgentResponse.from_updates([
        AgentResponseUpdate(contents=[Content.from_text("Hi")], role="assistant", author_name="alpha", message_id="m1"),
        AgentResponseUpdate(contents=[Content.from_text("Yo")], role="assistant", author_name="beta", message_id="m1"),
    ])

    assert [(message.author_name, message.message_id, message.text) for message in response.messages] == [
        ("alpha", "m1", "Hi"),
        ("beta", "m1", "Yo"),
    ]


def test_agent_run_response_from_updates_uses_last_non_none_agent_id() -> None:
    response = AgentResponse.from_updates([
        AgentResponseUpdate(agent_id="first-agent"),
        AgentResponseUpdate(agent_id="source-agent"),
        AgentResponseUpdate(agent_id=None),
    ])

    assert response.agent_id == "source-agent"


def test_agent_run_response_to_updates_carries_response_level_fields() -> None:
    response = AgentResponse(
        messages=[
            Message(role="assistant", contents=[Content.from_text("first")], message_id="m1"),
            Message(role="tool", contents=[Content.from_text("second")], message_id="m2"),
        ],
        response_id="resp-1",
        agent_id="agent-1",
        created_at="2024-01-01T00:00:00Z",
        finish_reason="stop",
        continuation_token=cast(Any, {"token": "token-1"}),
        usage_details=UsageDetails(input_token_count=3, output_token_count=5),
        additional_properties={"custom": "value"},
    )

    round_tripped = AgentResponse.from_updates(response.to_updates())

    assert round_tripped.response_id == "resp-1"
    assert round_tripped.agent_id == "agent-1"
    assert round_tripped.created_at == response.created_at
    assert round_tripped.finish_reason == "stop"
    assert round_tripped.continuation_token == {"token": "token-1"}
    assert round_tripped.additional_properties["custom"] == "value"
    assert round_tripped.usage_details is not None
    assert round_tripped.usage_details["input_token_count"] == 3
    assert round_tripped.usage_details["output_token_count"] == 5
    assert [message.role for message in round_tripped.messages] == ["assistant", "tool"]
    assert round_tripped.text == response.text


def test_agent_run_response_to_updates_without_messages_still_carries_fields() -> None:
    response = AgentResponse(messages=[], response_id="resp-1", agent_id="agent-1", finish_reason="stop")

    updates = response.to_updates()

    assert len(updates) == 1
    assert updates[0].response_id == "resp-1"
    assert updates[0].agent_id == "agent-1"
    assert updates[0].finish_reason == "stop"


def test_agent_run_response_str_method(chat_message: Message) -> None:
    response = AgentResponse(messages=chat_message)
    assert str(response) == "Hello"


# region AgentResponseUpdate


def test_agent_run_response_update_init_content_list(text_content: Content) -> None:
    update = AgentResponseUpdate(contents=[text_content, text_content])
    assert len(update.contents) == 2
    assert update.contents[0] == text_content


def test_agent_run_response_update_init_none_content() -> None:
    update = AgentResponseUpdate()
    assert update.contents == []


def test_agent_run_response_update_text_property(text_content: Content) -> None:
    update = AgentResponseUpdate(contents=[text_content, text_content])
    assert update.text == "Test contentTest content"


def test_agent_run_response_update_text_property_empty() -> None:
    update = AgentResponseUpdate()
    assert update.text == ""


def test_agent_run_response_update_str_method(text_content: Content) -> None:
    update = AgentResponseUpdate(contents=[text_content])
    assert str(update) == "Test content"


def test_agent_run_response_update_created_at() -> None:
    """Test that AgentResponseUpdate properly handles created_at timestamps."""
    # Test with a properly formatted UTC timestamp
    utc_timestamp = "2024-12-01T00:31:30.000000Z"
    update = AgentResponseUpdate(
        contents=[Content.from_text(text="test")],
        role="assistant",
        created_at=utc_timestamp,
    )
    assert update.created_at == utc_timestamp
    assert update.created_at.endswith("Z"), "Timestamp should end with 'Z' for UTC"

    # Verify that we can generate a proper UTC timestamp
    now_utc = datetime.now(tz=timezone.utc)
    formatted_utc = now_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    update_with_now = AgentResponseUpdate(
        contents=[Content.from_text(text="test")],
        role="assistant",
        created_at=formatted_utc,
    )
    assert update_with_now.created_at == formatted_utc
    assert update_with_now.created_at is not None
    assert update_with_now.created_at.endswith("Z")


def test_agent_run_response_created_at() -> None:
    """Test that AgentResponse properly handles created_at timestamps."""
    # Test with a properly formatted UTC timestamp
    utc_timestamp = "2024-12-01T00:31:30.000000Z"
    response = AgentResponse(
        messages=[Message(role="assistant", contents=["Hello"])],
        created_at=utc_timestamp,
    )
    assert response.created_at == utc_timestamp
    assert response.created_at.endswith("Z"), "Timestamp should end with 'Z' for UTC"

    # Verify that we can generate a proper UTC timestamp
    now_utc = datetime.now(tz=timezone.utc)
    formatted_utc = now_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    response_with_now = AgentResponse(
        messages=[Message(role="assistant", contents=["Hello"])],
        created_at=formatted_utc,
    )
    assert response_with_now.created_at == formatted_utc
    assert response_with_now.created_at is not None
    assert response_with_now.created_at.endswith("Z")


# region ErrorContent


def test_error_content_str():
    e1 = Content.from_error(message="Oops", error_code="E1")
    assert str(e1) == "Error E1: Oops"
    e2 = Content.from_error(message="Oops")
    assert str(e2) == "Oops"
    e3 = Content.from_error()
    assert str(e3) == "Unknown error"


# region Annotation


def test_annotations_models_and_roundtrip():
    span = TextSpanRegion(type="text_span", start_index=0, end_index=5)
    cit = Annotation(
        type="citation", title="Doc", url="http://example.com", snippet="Snippet", annotated_regions=[span]
    )

    # Attach to content
    content = Content.from_text(text="hello", additional_properties={"v": 1})
    content.annotations = [cit]

    dumped = content.to_dict()
    loaded = Content.from_dict(dumped)
    assert isinstance(loaded.annotations, list)
    assert len(loaded.annotations) == 1
    # After migration from Pydantic, annotations are now TypedDicts (dicts at runtime)
    assert isinstance(loaded.annotations[0], dict)
    # Check the annotation properties
    loaded_cit = loaded.annotations[0]
    assert loaded_cit["type"] == "citation"
    assert loaded_cit["title"] == "Doc"
    assert loaded_cit["url"] == "http://example.com"
    assert loaded_cit["snippet"] == "Snippet"
    # Check the annotated_regions
    assert isinstance(loaded_cit["annotated_regions"], list)
    assert len(loaded_cit["annotated_regions"]) == 1
    assert isinstance(loaded_cit["annotated_regions"][0], dict)
    assert loaded_cit["annotated_regions"][0]["type"] == "text_span"
    assert loaded_cit["annotated_regions"][0]["start_index"] == 0
    assert loaded_cit["annotated_regions"][0]["end_index"] == 5


def test_function_call_merge_in_process_update_and_usage_aggregation():
    # Two function call chunks with same call_id should merge
    u1 = ChatResponseUpdate(
        contents=[Content.from_function_call(call_id="c1", name="f", arguments="{")], message_id="m"
    )
    u2 = ChatResponseUpdate(
        contents=[Content.from_function_call(call_id="c1", name="f", arguments="}")], message_id="m"
    )
    # plus usage
    u3 = ChatResponseUpdate(contents=[Content.from_usage(UsageDetails(input_token_count=1, output_token_count=2))])

    resp = ChatResponse.from_updates([u1, u2, u3])
    assert len(resp.messages) == 1
    last_contents = resp.messages[0].contents
    assert any(c.type == "function_call" for c in last_contents)
    fcs = [c for c in last_contents if c.type == "function_call"]
    assert len(fcs) == 1
    assert fcs[0].arguments == "{}"
    assert resp.usage_details is not None
    assert resp.usage_details["input_token_count"] == 1
    assert resp.usage_details["output_token_count"] == 2


def test_function_call_incompatible_ids_are_not_merged():
    u1 = ChatResponseUpdate(contents=[Content.from_function_call(call_id="a", name="f", arguments="x")], message_id="m")
    u2 = ChatResponseUpdate(contents=[Content.from_function_call(call_id="b", name="f", arguments="y")], message_id="m")

    resp = ChatResponse.from_updates([u1, u2])
    fcs = [c for c in resp.messages[0].contents if c.type == "function_call"]
    assert len(fcs) == 2


def test_function_call_interleaved_parallel_streaming_merges_by_call_id():
    """Argument deltas for two parallel tool calls can interleave; each must land on its own call.

    This mirrors how the OpenAI Responses API streams parallel tool calls: every
    ``response.function_call_arguments.delta`` event is tagged with the call's real
    call_id (tracked per output_index), but deltas for different calls are not
    guaranteed to arrive grouped together. Before this fix, only the trailing
    content item was ever considered a merge target, so an out-of-turn delta for an
    earlier call_id was appended as a stray duplicate instead of being folded into
    its call, leaving both calls with incomplete, unparsable arguments.
    """
    updates = [
        ChatResponseUpdate(contents=[Content.from_function_call(call_id="call_1", name="get_weather", arguments="")]),
        ChatResponseUpdate(contents=[Content.from_function_call(call_id="call_2", name="get_time", arguments="")]),
        ChatResponseUpdate(
            contents=[Content.from_function_call(call_id="call_1", name="get_weather", arguments='{"location":')]
        ),
        ChatResponseUpdate(
            contents=[Content.from_function_call(call_id="call_2", name="get_time", arguments='{"timezone":')]
        ),
        ChatResponseUpdate(
            contents=[Content.from_function_call(call_id="call_1", name="get_weather", arguments='"NYC"}')]
        ),
        ChatResponseUpdate(
            contents=[Content.from_function_call(call_id="call_2", name="get_time", arguments='"EST"}')]
        ),
    ]

    resp = ChatResponse.from_updates(updates)
    assert len(resp.messages) == 1
    fcs = [c for c in resp.messages[0].contents if c.type == "function_call"]
    assert len(fcs) == 2

    by_call_id = {c.call_id: c for c in fcs}
    assert by_call_id["call_1"].arguments == '{"location":"NYC"}'
    assert by_call_id["call_2"].arguments == '{"timezone":"EST"}'


def test_function_call_merge_falls_back_to_trailing_item_without_call_id():
    """Continuation deltas some providers never re-stamp with a call_id still merge.

    Not every provider repeats the call_id on every streamed chunk (e.g. the OpenAI
    Chat Completions API only sends it on the first delta for a tool call), so the
    fallback of merging into the trailing function_call item must still hold for the
    single-call-in-flight case.
    """
    updates = [
        ChatResponseUpdate(contents=[Content.from_function_call(call_id="call_1", name="f", arguments="{")]),
        ChatResponseUpdate(contents=[Content.from_function_call(call_id="", name="", arguments="}")]),
    ]

    resp = ChatResponse.from_updates(updates)
    fcs = [c for c in resp.messages[0].contents if c.type == "function_call"]
    assert len(fcs) == 1
    assert fcs[0].call_id == "call_1"
    assert fcs[0].arguments == "{}"


def test_function_call_reused_call_id_does_not_absorb_untagged_chunk():
    """A reused call_id must not let an untagged chunk merge into an already-identified call.

    The Chat Completions client stamps a stable occurrence ``id`` on every function-call
    chunk it emits, precisely so a provider reusing a ``call_id`` (or a client that only
    tags the first chunk) can't be confused with an unrelated call. If a later, untagged
    chunk happens to carry the same ``call_id`` as a call that already has an occurrence
    id, it must not be assumed to be that call's continuation - it should be treated as
    a new, separate call instead of corrupting the finished one's arguments.
    """
    updates = [
        ChatResponseUpdate(
            contents=[Content.from_function_call(id="af-call-1", call_id="call_1", name="get_weather", arguments="{}")]
        ),
        # No `id` and a reused call_id: an unrelated call, not a continuation.
        ChatResponseUpdate(contents=[Content.from_function_call(call_id="call_1", name="get_time", arguments="{}")]),
    ]

    resp = ChatResponse.from_updates(updates)
    fcs = [c for c in resp.messages[0].contents if c.type == "function_call"]
    assert len(fcs) == 2
    assert fcs[0].name == "get_weather"
    assert fcs[0].arguments == "{}"
    assert fcs[1].name == "get_time"
    assert fcs[1].arguments == "{}"


def test_function_call_tagged_chunk_does_not_absorb_into_untagged_trailing_call():
    """A tagged chunk with no matching in-progress call must not merge into an untagged one.

    Content.__add__ only rejects a merge when *both* sides carry a call_id and they
    differ, so an untagged trailing item (call_id falsy) would otherwise silently
    accept a chunk tagged with a brand-new call_id, adopting that id and
    concatenating unrelated arguments. The trailing-item fallback must be reserved
    for chunks that carry no call_id at all.
    """
    untagged = Content("function_call", call_id=None, name="a", arguments="partial-a")
    resp = ChatResponse.from_updates([
        ChatResponseUpdate(contents=[untagged]),
        ChatResponseUpdate(contents=[Content.from_function_call(call_id="call_new", name="b", arguments="{}")]),
    ])

    fcs = [c for c in resp.messages[0].contents if c.type == "function_call"]
    assert len(fcs) == 2
    assert fcs[0].call_id is None
    assert fcs[0].arguments == "partial-a"
    assert fcs[1].call_id == "call_new"
    assert fcs[1].arguments == "{}"


# region Role & FinishReason basics


def test_chat_role_str_and_repr():
    # Role is now a NewType of str, so it's just a plain string
    assert "user" == "user"
    assert repr("user") == "'user'"


def test_chat_finish_reason_constants():
    # FinishReason is now a NewType of str, so it's just a plain string
    assert "stop" == "stop"


def test_response_update_propagates_fields_and_metadata():
    upd = ChatResponseUpdate(
        contents=[Content.from_text("hello")],
        role="assistant",
        author_name="bot",
        response_id="rid",
        message_id="mid",
        conversation_id="cid",
        model="model-x",
        created_at="t0",
        finish_reason="stop",
        additional_properties={"k": "v"},
    )
    resp = ChatResponse.from_updates([upd])
    assert resp.response_id == "rid"
    assert resp.created_at == "t0"
    assert resp.conversation_id == "cid"
    assert resp.model == "model-x"
    assert resp.finish_reason == "stop"
    assert resp.additional_properties and resp.additional_properties["k"] == "v"
    assert resp.messages[0].role == "assistant"
    assert resp.messages[0].author_name == "bot"
    assert resp.messages[0].message_id == "mid"


def test_text_coalescing_routes_late_updates_by_opaque_part_id() -> None:
    parts: list[tuple[str, str, Literal["append", "replace"]]] = [
        ("a", "Fir", "append"),
        ("b", "Second", "append"),
        ("a", "First", "replace"),
    ]
    response = ChatResponse.from_updates([
        ChatResponseUpdate(
            contents=[Content.from_text(text, merge_mode=mode, additional_properties={"core": {"stream_part_id": key}})]
        )
        for key, text, mode in parts
    ])

    assert [content.text for content in response.messages[0].contents] == ["First", "Second"]


def test_text_coalescing_preserves_first_serializable_properties():
    t1 = Content.from_text("A", raw_representation={"r": 1}, additional_properties={"p": 1})
    t2 = Content.from_text("B")
    upd1 = ChatResponseUpdate(contents=[t1], message_id="x")
    upd2 = ChatResponseUpdate(contents=[t2], message_id="x")
    resp = ChatResponse.from_updates([upd1, upd2])
    # After coalescing there should be a single TextContent with merged text and serializable props from first.
    items = [c for c in resp.messages[0].contents if c.type == "text"]
    assert len(items) >= 1
    assert items[0].text == "AB"
    assert items[0].raw_representation is None
    assert items[0].additional_properties == {"p": 1}


def test_function_call_content_parse_numeric_or_list():
    c_num = Content.from_function_call(call_id="1", name="f", arguments="123")
    assert c_num.parse_arguments() == {"raw": 123}
    c_list = Content.from_function_call(call_id="1", name="f", arguments="[1,2]")
    assert c_list.parse_arguments() == {"raw": [1, 2]}


def test_chat_tool_mode_eq_with_string():
    assert {"mode": "auto"} == {"mode": "auto"}


# region AgentResponse


@fixture
def agent_run_response_async() -> AgentResponse:
    return AgentResponse(messages=[Message(role="user", contents=["Hello"])])


async def test_agent_run_response_from_async_generator():
    async def gen():
        yield AgentResponseUpdate(contents=[Content.from_text("A")])
        yield AgentResponseUpdate(contents=[Content.from_text("B")])

    r = await AgentResponse.from_update_generator(gen())
    assert r.text == "AB"


# region Additional Coverage Tests for Serialization and Arithmetic Methods


def test_text_content_add_offsets_right_content_coordinate_annotations() -> None:
    left = Content.from_text(
        "Rome; ",
        annotations=[
            {
                "type": "citation",
                "title": "left",
                "annotated_regions": [{"type": "text_span", "start_index": 1, "end_index": 3}],
            }
        ],
    )
    right = Content.from_text(
        "Oslo",
        annotations=[
            {
                "type": "citation",
                "title": "default-local",
                "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 4}],
            },
            {
                "type": "citation",
                "title": "explicit-local",
                "annotated_regions_coordinate_space": "content",
                "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 4}],
            },
            {
                "type": "citation",
                "title": "source",
                "annotated_regions_coordinate_space": "source",
                "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 4}],
            },
        ],
    )

    combined = left + right

    assert combined.text == "Rome; Oslo"
    assert combined.annotations is not None
    spans = {annotation["title"]: annotation["annotated_regions"][0] for annotation in combined.annotations}
    assert spans["left"] == {"type": "text_span", "start_index": 1, "end_index": 3}
    assert spans["default-local"] == {"type": "text_span", "start_index": 6, "end_index": 10}
    assert spans["explicit-local"] == {"type": "text_span", "start_index": 6, "end_index": 10}
    assert spans["source"] == {"type": "text_span", "start_index": 0, "end_index": 4}
    assert combined.text[spans["default-local"]["start_index"] : spans["default-local"]["end_index"]] == "Oslo"
    assert right.annotations is not None
    assert right.annotations[0]["annotated_regions"][0]["start_index"] == 0


def test_text_content_add_does_not_offset_replacement_annotations() -> None:
    left = Content.from_text("discarded text")
    right = Content.from_text(
        "Oslo",
        merge_mode="replace",
        annotations=[
            {
                "type": "citation",
                "title": "Oslo",
                "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 4}],
            }
        ],
    )

    combined = left + right

    assert combined.text == "Oslo"
    assert combined.annotations is not None
    assert combined.annotations[0]["annotated_regions"][0] == {
        "type": "text_span",
        "start_index": 0,
        "end_index": 4,
    }


def test_text_content_add_does_not_offset_non_text_or_invalid_regions() -> None:
    regions: list[Any] = [
        {"type": "other_span", "start_index": 0, "end_index": 4},
        {"type": "text_span", "start_index": -1, "end_index": 2},
        {"type": "text_span", "start_index": 4, "end_index": 3},
        {"type": "text_span", "start_index": False, "end_index": True},
        {"type": "text_span", "start_index": 0.5, "end_index": 2.5},
    ]
    left = Content.from_text("Rome; ")
    right = Content.from_text(
        "Oslo",
        annotations=cast(
            Any,
            [
                {
                    "type": "citation",
                    "title": "malformed spans",
                    "annotated_regions_coordinate_space": "content",
                    "annotated_regions": regions,
                }
            ],
        ),
    )

    combined = left + right

    assert combined.annotations is not None
    assert combined.annotations[0]["annotated_regions"] == regions


@pytest.mark.parametrize(("right_text", "start", "end"), [("Oslo", 0, 5), ("", 1, 3), ("", 0, 0)])
def test_text_content_add_does_not_offset_spans_without_right_text_to_annotate(
    right_text: str, start: int, end: int
) -> None:
    right = Content.from_text(
        right_text,
        annotations=[
            {
                "type": "citation",
                "annotated_regions": [{"type": "text_span", "start_index": start, "end_index": end}],
            }
        ],
    )

    combined = Content.from_text("Rome; ") + right

    assert combined.text == "Rome; " + right_text
    assert combined.annotations is not None
    assert combined.annotations[0]["annotated_regions"][0] == {
        "type": "text_span",
        "start_index": start,
        "end_index": end,
    }


def test_streaming_text_annotations_keep_accumulated_content_coordinates() -> None:
    right_chunk = Content.from_text(
        "Python docs",
        annotations=[
            {
                "type": "citation",
                "title": "Python",
                "annotated_regions": [{"type": "text_span", "start_index": 4, "end_index": 10}],
            }
        ],
    )
    response = ChatResponse.from_updates([
        ChatResponseUpdate(contents=[Content.from_text("See ")]),
        ChatResponseUpdate(contents=[right_chunk]),
    ])
    combined = response.messages[0].contents[0]

    assert combined.text == "See Python docs"
    assert combined.annotations is not None
    span = combined.annotations[0]["annotated_regions"][0]
    assert (span["start_index"], span["end_index"]) == (4, 10)
    assert combined.text[span["start_index"] : span["end_index"]] == "Python"


def test_text_content_add_comprehensive_coverage():
    """Test TextContent __add__ method with various combinations to improve coverage."""

    # Test with None raw_representation
    t1 = Content.from_text("Hello", raw_representation=None, annotations=None)
    t2 = Content.from_text(" World", raw_representation=None, annotations=None)
    result = t1 + t2
    assert result.text == "Hello World"
    assert result.raw_representation is None
    assert result.annotations is None

    # Test first has raw_representation, second has None
    t1 = Content.from_text("Hello", raw_representation="raw1", annotations=None)
    t2 = Content.from_text(" World", raw_representation=None, annotations=None)
    result = t1 + t2
    assert result.text == "Hello World"
    assert result.raw_representation == "raw1"

    # Test first has None, second has raw_representation
    t1 = Content.from_text("Hello", raw_representation=None, annotations=None)
    t2 = Content.from_text(" World", raw_representation="raw2", annotations=None)
    result = t1 + t2
    assert result.text == "Hello World"
    assert result.raw_representation == "raw2"

    # Test both have raw_representation (non-list)
    t1 = Content.from_text("Hello", raw_representation="raw1", annotations=None)
    t2 = Content.from_text(" World", raw_representation="raw2", annotations=None)
    result = t1 + t2
    assert result.text == "Hello World"
    assert result.raw_representation == ["raw1", "raw2"]

    # Test first has list raw_representation, second has single
    t1 = Content.from_text("Hello", raw_representation=["raw1", "raw2"], annotations=None)
    t2 = Content.from_text(" World", raw_representation="raw3", annotations=None)
    result = t1 + t2
    assert result.text == "Hello World"
    assert result.raw_representation == ["raw1", "raw2", "raw3"]

    # Test both have list raw_representation
    t1 = Content.from_text("Hello", raw_representation=["raw1", "raw2"], annotations=None)
    t2 = Content.from_text(" World", raw_representation=["raw3", "raw4"], annotations=None)
    result = t1 + t2
    assert result.text == "Hello World"
    assert result.raw_representation == ["raw1", "raw2", "raw3", "raw4"]

    # Test first has single raw_representation, second has list
    t1 = Content.from_text("Hello", raw_representation="raw1", annotations=None)
    t2 = Content.from_text(" World", raw_representation=["raw2", "raw3"], annotations=None)
    result = t1 + t2
    assert result.text == "Hello World"
    assert result.raw_representation == ["raw1", "raw2", "raw3"]


def test_namespaced_additional_properties_helpers_copy_and_merge_one_level() -> None:
    source: dict[str, Any] = {
        "openai": {"item_id": "item-1"},
        "application": {"left": 1},
    }
    content = Content.from_text("hello", additional_properties=source)
    source["openai"]["item_id"] = "mutated"

    assert get_namespaced_value(content.additional_properties, "openai", "item_id") == "item-1"
    assert get_namespaced_value(content.additional_properties, "missing", "key", "fallback") == "fallback"

    updated = with_namespaced_value(content.additional_properties, "openai", "status", "completed")
    assert updated["openai"] == {"item_id": "item-1", "status": "completed"}
    assert content.additional_properties["openai"] == {"item_id": "item-1"}

    existing_wins = merge_additional_properties(
        {"openai": {"item_id": "old", "left": 1}, "flat": "old"},
        {"openai": {"item_id": "new", "right": 2}, "flat": "new"},
        incoming_wins=False,
    )
    assert existing_wins == {
        "openai": {"item_id": "old", "left": 1, "right": 2},
        "flat": "old",
    }

    incoming_wins = merge_additional_properties(
        {"openai": {"item_id": "old", "left": 1}, "flat": "old"},
        {"openai": {"item_id": "new", "right": 2}, "flat": "new"},
    )
    assert incoming_wins == {
        "openai": {"item_id": "new", "left": 1, "right": 2},
        "flat": "new",
    }


def test_text_content_merge_modes_and_metadata_winner() -> None:
    first = Content.from_text(
        "delta",
        merge_mode="append",
        additional_properties={"openai": {"item_id": "old", "left": 1}},
    )
    replacement = Content.from_text(
        "snapshot",
        merge_mode="replace",
        additional_properties={"openai": {"item_id": "new", "right": 2}},
    )

    result = first + replacement
    assert result.text == "snapshot"
    assert result.merge_mode == "replace"
    assert result.additional_properties["openai"] == {"item_id": "old", "left": 1, "right": 2}


def test_text_content_iadd_coverage():
    """Test TextContent += operator for better coverage."""

    t1 = Content.from_text("Hello", raw_representation="raw1", additional_properties={"key1": "val1"})
    t2 = Content.from_text(" World", raw_representation="raw2", additional_properties={"key2": "val2"})

    t1 += t2

    # Content doesn't implement __iadd__, so += creates a new object via __add__
    assert t1.text == "Hello World"
    assert t1.raw_representation == ["raw1", "raw2"]
    assert t1.additional_properties == {"key1": "val1", "key2": "val2"}


def test_text_content_add_handles_missing_text() -> None:
    """A text content may carry no text at all; adding one must not raise.

    `text` is optional on a text content -- `Content.from_dict({"type": "text"})`
    produces one, and a provider can stream a text part that carries only
    annotations or metadata. Concatenating the raw attributes raised
    `TypeError: can only concatenate str (not "NoneType") to str`.
    """
    with_text = Content("text", text="Hello")
    without_text = Content("text")

    assert (with_text + without_text).text == "Hello"
    assert (without_text + with_text).text == "Hello"


def test_text_content_without_text_stores_empty_string() -> None:
    """A text content built without text stores "" so every consumer can treat it as a string."""
    assert Content("text").text == ""
    assert Content("text", text=None).text == ""
    assert Content.from_dict({"type": "text"}).text == ""
    assert (Content("text") + Content("text")).text == ""

    # Other content types keep None for a missing text.
    assert Content("text_reasoning").text is None


def test_message_and_response_text_with_text_content_missing_text() -> None:
    """The public `.text` accessors join content text directly and must not raise."""
    message = Message(role="assistant", contents=[Content("text")])
    assert message.text == ""

    response = ChatResponse(messages=[Message(role="assistant", contents=[Content("text")])])
    assert response.text == ""

    update = ChatResponseUpdate(role="assistant", contents=[Content("text")])
    assert update.text == ""


def test_chat_response_from_updates_coalesces_text_update_without_text() -> None:
    """The reachable path: coalescing a stream that contains a text part with no delta.

    `_coalesce_text_content` merges consecutive text contents with `+`, so one
    such part used to abort the whole response. The identical stream built from
    `text_reasoning` parts already worked, which is the asymmetry being fixed.
    """

    def updates(content_type: Literal["text", "text_reasoning"]) -> list[ChatResponseUpdate]:
        return [
            ChatResponseUpdate(role="assistant", contents=[Content(content_type, text="Hello ")]),
            ChatResponseUpdate(role="assistant", contents=[Content(content_type)]),
            ChatResponseUpdate(role="assistant", contents=[Content(content_type, text="world")]),
        ]

    content_types: tuple[Literal["text", "text_reasoning"], ...] = ("text", "text_reasoning")
    for content_type in content_types:
        response = ChatResponse.from_updates(updates(content_type))
        assert [content.text for content in response.messages[0].contents] == ["Hello world"]


def test_text_reasoning_content_add_coverage():
    """Test TextReasoningContent __add__ method for better coverage."""

    t1 = Content.from_text_reasoning(text="Thinking 1")
    t2 = Content.from_text_reasoning(text=" Thinking 2")

    result = t1 + t2
    assert result.text == "Thinking 1 Thinking 2"


def test_text_reasoning_replace_resets_semantic_payload() -> None:
    first = Content.from_text_reasoning(text="delta", protected_data="old", status="in_progress")
    replacement = Content.from_text_reasoning(
        text="snapshot",
        protected_data="new",
        status="completed",
        merge_mode="replace",
    )

    result = first + replacement
    assert result.text == "snapshot"
    assert result.protected_data == "new"
    assert result.status == "completed"


def test_text_reasoning_content_iadd_coverage():
    """Test TextReasoningContent += operator for better coverage."""

    t1 = Content.from_text_reasoning(text="Thinking 1")
    t2 = Content.from_text_reasoning(text=" Thinking 2")

    t1 += t2

    # Content doesn't implement __iadd__, so += creates a new object via __add__
    assert t1.text == "Thinking 1 Thinking 2"


def test_text_reasoning_content_add_preserves_id():
    """Test that coalescing text_reasoning Content preserves the id field."""

    t1 = Content.from_text_reasoning(id="rs_abc123", text="Thinking part 1")
    t2 = Content.from_text_reasoning(id="rs_abc123", text=" part 2")

    result = t1 + t2
    assert result.text == "Thinking part 1 part 2"
    assert result.id == "rs_abc123"


def test_text_reasoning_content_add_id_fallback_to_other():
    """Test that coalescing falls back to other's id when self has no id."""

    t1 = Content.from_text_reasoning(text="Thinking part 1")
    t2 = Content.from_text_reasoning(id="rs_abc123", text=" part 2")

    result = t1 + t2
    assert result.id == "rs_abc123"


def test_text_reasoning_content_add_preserves_id_with_encrypted_content():
    """Test that id and encrypted_content both survive coalescing for round-trip."""

    t1 = Content.from_text_reasoning(
        id="rs_abc123",
        text="Thinking",
        additional_properties={"encrypted_content": "enc_blob_data"},
    )
    t2 = Content.from_text_reasoning(id="rs_abc123", text=" more")

    result = t1 + t2
    assert result.text == "Thinking more"
    assert result.id == "rs_abc123"
    assert result.additional_properties.get("encrypted_content") == "enc_blob_data"


def test_text_reasoning_content_add_conflicting_ids_raises():
    """Test that coalescing text_reasoning Content with different ids raises AdditionItemMismatch."""

    t1 = Content.from_text_reasoning(id="rs_abc123", text="Thinking part 1")
    t2 = Content.from_text_reasoning(id="rs_xyz789", text=" part 2")

    with pytest.raises(AdditionItemMismatch, match="different ids"):
        _ = t1 + t2


def test_text_reasoning_content_add_preserves_empty_text_with_signature():
    """Empty thinking text plus a signature delta must keep text="" (not None).

    Regression for microsoft/agent-framework#8168: collapsing "" to None makes a
    real empty signed Anthropic thinking block look like an orphan signature.
    """

    empty_thinking = Content.from_text_reasoning(text="")
    signature_only = Content.from_text_reasoning(text=None, protected_data="synthetic-signature")

    result = empty_thinking + signature_only
    assert result.text == ""
    assert result.protected_data == "synthetic-signature"

    both_none = Content.from_text_reasoning(text=None) + Content.from_text_reasoning(
        text=None, protected_data="orphan-sig"
    )
    assert both_none.text is None
    assert both_none.protected_data == "orphan-sig"


def test_text_reasoning_content_add_neither_has_id():
    """Test that coalescing text_reasoning Content when neither has an id results in None id."""

    t1 = Content.from_text_reasoning(text="Thinking part 1")
    t2 = Content.from_text_reasoning(text=" part 2")

    result = t1 + t2
    assert result.text == "Thinking part 1 part 2"
    assert result.id is None


def test_coalesce_text_reasoning_with_different_ids():
    """Test that _coalesce_text_content keeps separate text_reasoning items when IDs differ.

    Regression test: streaming responses can produce multiple text_reasoning
    segments with distinct IDs. These must not be merged into one.
    """
    from agent_framework._types import _coalesce_text_content

    contents = [
        Content.from_text_reasoning(id="rs_aaa", text="Thinking A1"),
        Content.from_text_reasoning(id="rs_aaa", text=" A2"),
        Content.from_text_reasoning(id="rs_bbb", text="Thinking B1"),
        Content.from_text_reasoning(id="rs_bbb", text=" B2"),
    ]

    _coalesce_text_content(contents, "text_reasoning")

    assert len(contents) == 2
    assert contents[0].id == "rs_aaa"
    assert contents[0].text == "Thinking A1 A2"
    assert contents[1].id == "rs_bbb"
    assert contents[1].text == "Thinking B1 B2"


def _reference_coalesce(contents: list[Content], type_str: Literal["text", "text_reasoning"]) -> None:
    """The pre-fix fold, kept as the equivalence oracle: deepcopy the run head, then += the rest."""
    if not contents:
        return
    coalesced: list[Content] = []
    acc: Content | None = None
    for content in contents:
        if content.type == type_str:
            if acc is None:
                acc = deepcopy(content)
            elif type_str == "text" and acc.additional_properties.get(
                _MODEL_OUTPUT_KIND_KEY
            ) != content.additional_properties.get(_MODEL_OUTPUT_KIND_KEY):
                coalesced.append(acc)
                acc = deepcopy(content)
            else:
                try:
                    acc += content
                except AdditionItemMismatch:
                    coalesced.append(acc)
                    acc = deepcopy(content)
        else:
            if acc:
                coalesced.append(acc)
            acc = None
            coalesced.append(content)
    if acc:
        coalesced.append(acc)
    contents.clear()
    contents.extend(coalesced)


@pytest.mark.parametrize("type_str", ["text", "text_reasoning"])
def test_coalesce_matches_repeated_add(type_str: Literal["text", "text_reasoning"]) -> None:
    """The one-pass fold must reproduce the repeated-+= result on a mixed stream."""
    from agent_framework._types import _coalesce_text_content

    def make(i: int, **kwargs: Any) -> Content:
        if type_str == "text":
            return Content.from_text(f"chunk{i} ", **kwargs)
        return Content.from_text_reasoning(text=f"chunk{i} ", **kwargs)

    streams = [
        # plain run
        [make(i) for i in range(5)],
        # run with props, annotations and raw representations of mixed shapes
        [
            make(0, additional_properties={"a": 1}, raw_representation={"n": 0}),
            make(1, additional_properties={"a": 2, "b": 1}, raw_representation=[{"n": 1}]),
            make(2),
            make(3, raw_representation={"n": 3}),
        ],
        # annotations on the head, on a later chunk, and on both
        [
            make(0, annotations=[{"type": "citation", "url": "https://a"}]),
            make(1),
            make(2, annotations=[{"type": "citation", "url": "https://b"}]),
        ],
        [make(0), make(1, annotations=[{"type": "citation", "url": "https://b"}]), make(2)],
        # split by an unrelated content type, then resume
        [make(0), Content.from_data(b"\x00", media_type="application/octet-stream"), make(1), make(2)],
        # single chunk stays a plain copy
        [make(0, raw_representation={"n": 0})],
    ]
    if type_str == "text":
        marker = {_MODEL_OUTPUT_KIND_KEY: "refusal"}
        streams.append([make(0), make(1, additional_properties=marker), make(2, additional_properties=marker), make(3)])
    else:
        streams.append([make(0, id="rs_a"), make(1, id="rs_a"), make(2, id="rs_b"), make(3)])
        streams.append([
            make(0, additional_properties={"reasoning_text": True}),
            make(1),
            make(2, additional_properties={"reasoning_text": True}),
        ])

    for stream in streams:
        # Shallow copies: deepcopy would strip raw_representation up front and make
        # the explicit raw comparison below vacuous.
        expected = [copy(c) for c in stream]
        _reference_coalesce(expected, type_str)
        actual = list(stream)
        _coalesce_text_content(actual, type_str)
        assert actual == expected, type_str
        # Content.__eq__ excludes raw_representation, so compare it explicitly.
        assert [c.raw_representation for c in actual] == [c.raw_representation for c in expected], type_str


def test_coalesce_fold_does_not_readd_chunks() -> None:
    """Aggregating n chunks must not invoke Content.__add__ per chunk (the old O(n^2) path)."""
    from agent_framework._types import _coalesce_text_content

    calls = 0
    original_add = Content.__add__

    def counting_add(self: Content, other: Content) -> Content:
        nonlocal calls
        calls += 1
        return original_add(self, other)

    contents = [Content.from_text(f"c{i} ", raw_representation={"i": i}) for i in range(2000)]
    try:
        Content.__add__ = counting_add  # type: ignore[method-assign]
        _coalesce_text_content(contents, "text")
    finally:
        Content.__add__ = original_add  # type: ignore[method-assign]

    assert calls == 0
    assert len(contents) == 1
    assert contents[0].text == "".join(f"c{i} " for i in range(2000))
    # The run head's raw representation is dropped by the fold's deepcopy semantics;
    # the remaining 1999 entries flatten in order.
    assert contents[0].raw_representation == [{"i": i} for i in range(1, 2000)]


def test_coalesce_text_reasoning_one_pass_semantics() -> None:
    """text_reasoning specifics: id from the first tagged chunk, protected_data from the last non-null."""
    from agent_framework._types import _coalesce_text_content

    contents = [
        Content.from_text_reasoning(id="rs_a", text="t1", protected_data="sig1"),
        Content.from_text_reasoning(text="t2"),
        Content.from_text_reasoning(text=None, protected_data="sig2"),
    ]
    _coalesce_text_content(contents, "text_reasoning")
    assert len(contents) == 1
    assert contents[0].id == "rs_a"
    assert contents[0].text == "t1t2"
    assert contents[0].protected_data == "sig2"

    # a fully text-less run keeps text=None rather than ""
    none_run = [Content.from_text_reasoning(text=None), Content.from_text_reasoning(text=None)]
    _coalesce_text_content(none_run, "text_reasoning")
    assert len(none_run) == 1
    assert none_run[0].text is None


def test_coalesce_text_reasoning_empty_id_matches_repeated_add() -> None:
    """An empty-string id survives the fold exactly like repeated += (``None or ""`` yields ``""``)."""
    from agent_framework._types import _coalesce_text_content

    contents = [Content.from_text_reasoning(text="a"), Content.from_text_reasoning(id="", text="b")]
    _coalesce_text_content(contents, "text_reasoning")
    assert len(contents) == 1
    assert contents[0].id == ""


def test_coalesce_detaches_run_head_nested_values() -> None:
    """Mutating the source head's nested values after the fold must not leak into the aggregate."""
    from agent_framework._types import _coalesce_text_content

    head = Content.from_text(
        "h ",
        additional_properties={"k": {"nested": 1}},
        annotations=[{"type": "citation", "url": "https://a"}],
    )
    contents = [head, Content.from_text("t")]
    _coalesce_text_content(contents, "text")
    props = head.additional_properties
    annotations = head.annotations
    assert props is not None and annotations is not None
    props["k"]["nested"] = 99
    annotations[0]["url"] = "https://mutated"
    folded_props = contents[0].additional_properties
    folded_annotations = contents[0].annotations
    assert folded_props is not None and folded_annotations is not None
    assert folded_props["k"]["nested"] == 1
    assert folded_annotations[0]["url"] == "https://a"


@pytest.mark.parametrize("type_str", ["text", "text_reasoning"])
def test_coalesce_matches_repeated_add_fuzz(type_str: Literal["text", "text_reasoning"]) -> None:
    """Seeded random streams: the one-pass fold must match repeated += exactly.

    The oracle folds through the live ``__add__``, so any future drift between
    the add-path and the one-pass fold fails here.
    """
    import random

    from agent_framework._types import _coalesce_text_content

    rng = random.Random(20261002)

    def rand_chunk() -> Content:
        kwargs: dict[str, Any] = {}
        if rng.random() < 0.5:
            props: dict[str, Any] = {rng.choice(["a", "b"]): rng.randint(0, 3)}
            if type_str == "text" and rng.random() < 0.2:
                props[_MODEL_OUTPUT_KIND_KEY] = rng.choice(["refusal", "regular"])
            if type_str == "text_reasoning" and rng.random() < 0.3:
                props["reasoning_text"] = True
            kwargs["additional_properties"] = props
        if rng.random() < 0.3:
            annotation: Annotation = {"type": "citation", "url": f"https://x/{rng.randint(0, 9)}"}
            kwargs["annotations"] = [annotation]
        if rng.random() < 0.4:
            kwargs["raw_representation"] = (
                {"n": rng.randint(0, 5)} if rng.random() < 0.5 else [{"n": rng.randint(0, 5)}]
            )
        if type_str == "text":
            return Content.from_text(rng.choice(["", "x", "y "]), **kwargs)
        return Content.from_text_reasoning(
            id=rng.choice([None, "", "rs_a", "rs_b"]), text=rng.choice([None, "", "t "]), **kwargs
        )

    for _ in range(300):
        stream = [rand_chunk() for _ in range(rng.randint(0, 8))]
        if stream and rng.random() < 0.3:
            stream.insert(rng.randrange(len(stream)), Content.from_data(b"\x00", media_type="application/octet-stream"))
        expected = [copy(c) for c in stream]
        _reference_coalesce(expected, type_str)
        actual = list(stream)
        _coalesce_text_content(actual, type_str)
        assert actual == expected
        assert [c.raw_representation for c in actual] == [c.raw_representation for c in expected]


def test_agent_response_from_updates_preserves_refusal_marker() -> None:
    marker = {"model_output_kind": "refusal"}
    response = AgentResponse.from_updates([
        AgentResponseUpdate(
            contents=[Content.from_text("I cannot ", additional_properties=marker)],
            role="assistant",
        ),
        AgentResponseUpdate(
            contents=[Content.from_text("help.", additional_properties=marker)],
            role="assistant",
        ),
    ])

    assert len(response.messages[0].contents) == 1
    assert response.messages[0].contents[0].type == "text"
    assert response.messages[0].contents[0].text == "I cannot help."
    assert response.messages[0].contents[0].additional_properties == marker
    assert response.text == "I cannot help."


def test_canonical_reasoning_marker_preserves_summary_boundary() -> None:
    response = AgentResponse.from_updates([
        AgentResponseUpdate(
            contents=[
                Content.from_text_reasoning(
                    text="summary",
                    additional_properties={"openai": {"reasoning_text": True}},
                )
            ],
            role="assistant",
        ),
        AgentResponseUpdate(
            contents=[Content.from_text_reasoning(text="private reasoning")],
            role="assistant",
        ),
    ])

    assert [content.text for content in response.messages[0].contents] == ["summary", "private reasoning"]


@pytest.mark.parametrize(
    ("updates", "expected"),
    [
        (
            [
                Content.from_text("Partial answer."),
                Content.from_text(
                    "I cannot continue.",
                    additional_properties={"model_output_kind": "refusal"},
                ),
            ],
            [
                ("Partial answer.", {}),
                ("I cannot continue.", {"model_output_kind": "refusal"}),
            ],
        ),
        (
            [
                Content.from_text(
                    "I cannot continue.",
                    additional_properties={"model_output_kind": "refusal"},
                ),
                Content.from_text("Additional context."),
            ],
            [
                ("I cannot continue.", {"model_output_kind": "refusal"}),
                ("Additional context.", {}),
            ],
        ),
    ],
)
def test_response_coalescing_preserves_model_output_kind_boundaries(
    updates: list[Content],
    expected: list[tuple[str, dict[str, str]]],
) -> None:
    response = AgentResponse.from_updates([
        AgentResponseUpdate(contents=[content], role="assistant") for content in updates
    ])

    assert [(content.text, content.additional_properties) for content in response.messages[0].contents] == expected


def test_comprehensive_to_dict_exclude_options():
    """Test to_dict methods with various exclude options for better coverage."""

    # Test TextContent with exclude_none
    text_content = Content.from_text("Hello", raw_representation=None, additional_properties={"prop": "val"})
    text_dict = text_content.to_dict(exclude_none=True)
    assert "raw_representation" not in text_dict
    assert text_dict["additional_properties"]["prop"] == "val"

    # Test with custom exclude set
    text_dict_exclude = text_content.to_dict(exclude={"additional_properties"})
    assert "additional_properties" not in text_dict_exclude
    assert "text" in text_dict_exclude

    # Test UsageDetails - it's a TypedDict now, not a class with to_dict
    usage = UsageDetails(input_token_count=5, custom_count=10)  # type: ignore[typeddict-unknown-key]
    assert usage["input_token_count"] == 5
    assert usage["custom_count"] == 10  # type: ignore[typeddict-item]

    # Test UsageDetails exclude_none behavior isn't applicable to TypedDict
    # TypedDict doesn't have a to_dict method


def test_usage_details_iadd_edge_cases():
    """Test UsageDetails addition with edge cases for better coverage."""
    # Test with None values
    u1 = UsageDetails(input_token_count=None, output_token_count=5, custom1=10)  # type: ignore[typeddict-unknown-key]
    u2 = UsageDetails(input_token_count=3, output_token_count=None, custom2=20)  # type: ignore[typeddict-unknown-key]

    result = add_usage_details(u1, u2)
    assert result["input_token_count"] == 3
    assert result["output_token_count"] == 5
    assert result.get("custom1") == 10
    assert result.get("custom2") == 20

    # Test merging additional counts
    u3 = UsageDetails(input_token_count=1, shared_count=5)  # type: ignore[typeddict-unknown-key]
    u4 = UsageDetails(input_token_count=2, shared_count=15)  # type: ignore[typeddict-unknown-key]

    result2 = add_usage_details(u3, u4)
    assert result2["input_token_count"] == 3
    assert result2.get("shared_count") == 20


def test_chat_message_from_dict_with_mixed_content():
    """Test Message from_dict with mixed content types for better coverage."""

    message_data = {
        "role": "assistant",
        "contents": [
            {"type": "text", "text": "Hello"},
            {"type": "function_call", "call_id": "call1", "name": "func", "arguments": {"arg": "val"}},
            {"type": "function_result", "call_id": "call1", "result": "success"},
        ],
    }

    message = Message.from_dict(message_data)
    assert len(message.contents) == 3  # Unknown type is ignored
    assert message.contents[0].type == "text"
    assert message.contents[1].type == "function_call"
    assert message.contents[2].type == "function_result"

    # Test round-trip
    message_dict = message.to_dict()
    assert len(message_dict["contents"]) == 3


def test_text_content_add_type_error():
    """Test TextContent __add__ raises TypeError for incompatible types."""
    t1 = Content.from_text("Hello")

    with raises(TypeError, match="Incompatible type"):
        t1 + "not a TextContent"  # type: ignore[operator]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[unsupported-operator]


def test_comprehensive_serialization_methods():
    """Test from_dict and to_dict methods for various content types."""

    # Test TextContent with all fields
    text_data = {
        "type": "text",
        "text": "Hello world",
        "raw_representation": {"key": "value"},
        "additional_properties": {"prop": "val"},
        "annotations": None,
    }
    text_content = Content.from_dict(text_data)
    assert text_content.text == "Hello world"
    assert text_content.raw_representation == {"key": "value"}
    assert text_content.additional_properties == {"prop": "val"}

    # Test round-trip
    text_dict = text_content.to_dict()
    assert text_dict["text"] == "Hello world"
    assert text_dict["additional_properties"] == {"prop": "val"}
    # Note: raw_representation is always excluded from to_dict() output

    # Test with exclude_none
    text_dict_no_none = text_content.to_dict(exclude_none=True)
    assert "annotations" not in text_dict_no_none

    # Test FunctionResultContent
    result_data = {
        "type": "function_result",
        "call_id": "call123",
        "result": "success",
        "additional_properties": {"meta": "data"},
    }
    result_content = Content.from_dict(result_data)
    assert result_content.call_id == "call123"
    assert result_content.result == "success"


def test_chat_message_complex_content_serialization():
    """Test Message serialization with various content types."""

    # Create a message with multiple content types
    contents = [
        Content.from_text("Hello"),
        Content.from_function_call(call_id="call1", name="func", arguments={"arg": "val"}),
        Content.from_function_result(call_id="call1", result="success"),
    ]

    message = Message(role="assistant", contents=contents)

    # Test to_dict
    message_dict = message.to_dict()
    assert len(message_dict["contents"]) == 3
    assert message_dict["contents"][0]["type"] == "text"
    assert message_dict["contents"][1]["type"] == "function_call"
    assert message_dict["contents"][2]["type"] == "function_result"

    # Test from_dict round-trip
    reconstructed = Message.from_dict(message_dict)
    assert len(reconstructed.contents) == 3
    assert reconstructed.contents[0].type == "text"
    assert reconstructed.contents[1].type == "function_call"
    assert reconstructed.contents[2].type == "function_result"


def test_message_roundtrip_preserves_compaction_annotation_dict() -> None:
    message = Message(
        role="assistant",
        contents=[Content.from_text("Hello")],
        additional_properties={
            GROUP_ANNOTATION_KEY: {
                "id": "group_1",
                "kind": "assistant_text",
                "index": 1,
                "has_reasoning": False,
                "token_count": 42,
            }
        },
    )

    restored = Message.from_dict(message.to_dict())
    annotation = restored.additional_properties.get(GROUP_ANNOTATION_KEY)

    assert isinstance(annotation, dict)
    assert annotation[GROUP_ID_KEY] == "group_1"
    assert annotation[GROUP_TOKEN_COUNT_KEY] == 42


def test_content_roundtrip_preserves_compaction_annotation_dict() -> None:
    content = Content.from_text(
        text="Hello",
        additional_properties={
            GROUP_ANNOTATION_KEY: {
                "id": "group_2",
                "kind": "assistant_text",
                "index": 2,
                "has_reasoning": False,
                "token_count": None,
            }
        },
    )

    restored = Content.from_dict(content.to_dict())
    annotation = restored.additional_properties.get(GROUP_ANNOTATION_KEY)

    assert isinstance(annotation, dict)
    assert annotation[GROUP_ID_KEY] == "group_2"
    assert annotation[GROUP_TOKEN_COUNT_KEY] is None


def test_content_from_dict_data_keeps_annotations_and_metadata() -> None:
    """The `data` + `media_type` branch must not lose what every other type keeps.

    `from_dict` pops `annotations`, `additional_properties` and `raw_representation`
    before dispatching, then returns early for a data content. `from_data` accepts
    all three, but they were not being passed, so they were silently dropped -- and
    this runs inside `Message.from_dict` and `ChatResponse.from_dict`.
    """
    content = Content.from_dict({
        "type": "data",
        "data": b"hello",
        "media_type": "text/plain",
        "annotations": [{"type": "citation", "title": "t"}],
        "additional_properties": {"origin": "upload"},
        "raw_representation": "provider-blob",
    })

    assert content.type == "data"
    assert content.uri == "data:text/plain;base64,aGVsbG8="
    assert content.annotations == [{"type": "citation", "title": "t"}]
    assert content.additional_properties == {"origin": "upload"}
    assert content.raw_representation == "provider-blob"


def test_content_from_dict_data_matches_other_types_on_metadata() -> None:
    """Same mapping shape, two content types, same treatment of the extra fields."""
    common = {
        "additional_properties": {"origin": "upload"},
        "raw_representation": "provider-blob",
    }
    data_content = Content.from_dict({
        "type": "data",
        "data": b"hello",
        "media_type": "text/plain",
        **common,
    })
    uri_content = Content.from_dict({
        "type": "uri",
        "uri": "https://example.com/x.png",
        "media_type": "image/png",
        **common,
    })

    assert data_content.additional_properties == uri_content.additional_properties
    assert data_content.raw_representation == uri_content.raw_representation


def test_message_from_dict_keeps_data_content_metadata() -> None:
    """Through the reachable path: rebuilding a message from its mapping."""
    message = Message.from_dict({
        "role": "user",
        "contents": [
            {
                "type": "data",
                "data": b"hello",
                "media_type": "text/plain",
                "additional_properties": {"origin": "upload"},
            }
        ],
    })

    assert message.contents[0].additional_properties == {"origin": "upload"}


def test_content_from_dict_via_json() -> None:
    """Test Content.from_dict with data parsed from a JSON string."""
    data = json.loads(json.dumps({"type": "text", "text": "Hello world"}))
    content = Content.from_dict(data)
    assert content.type == "text"
    assert content.text == "Hello world"


def test_content_from_dict_roundtrip_via_json() -> None:
    """Test Content.from_dict roundtrip via to_dict and json.dumps."""
    original = Content.from_function_call(call_id="call1", name="my_func", arguments={"key": "value"})
    data = json.loads(json.dumps(original.to_dict()))
    restored = Content.from_dict(data)
    assert restored.type == "function_call"
    assert restored.call_id == "call1"
    assert restored.name == "my_func"
    assert restored.arguments == {"key": "value"}


def test_content_to_dict_exclude_none() -> None:
    """Test Content.to_dict excludes None fields by default."""
    content = Content.from_text("Hello")
    d = content.to_dict()
    parsed = json.loads(json.dumps(d))
    assert "uri" not in parsed

    d_with_none = content.to_dict(exclude_none=False)
    parsed_with_none = json.loads(json.dumps(d_with_none))
    assert "uri" in parsed_with_none
    assert parsed_with_none["uri"] is None


def test_content_to_dict_exclude_fields() -> None:
    """Test Content.to_dict with explicit field exclusion."""
    content = Content.from_text("Hello")
    d = content.to_dict(exclude={"text"})
    parsed = json.loads(json.dumps(d))
    assert "text" not in parsed
    assert parsed["type"] == "text"


def test_function_result_exception_is_internal_by_default() -> None:
    diagnostic = "test-token-value at /srv/private/tool.py"
    content = Content.from_function_result(
        call_id="call-1",
        result="Error: Function failed.",
        exception=diagnostic,
    )

    assert content.exception == diagnostic
    assert content.to_dict()["exception"] == "FunctionInvocationError"
    assert content.to_dict(exclude_none=False)["exception"] == "FunctionInvocationError"
    response = AgentResponse(messages=[Message(role="tool", contents=[content])])
    serialized = json.dumps(response.to_dict())
    assert diagnostic not in serialized
    assert "FunctionInvocationError" in serialized

    restored = Content.from_dict(content.to_dict())
    assert restored.exception == "FunctionInvocationError"
    assert restored != Content.from_function_result(
        call_id="call-1",
        result="Error: Function failed.",
        exception="different diagnostic",
    )

    empty_diagnostic = Content.from_function_result(call_id="call-2", exception="")
    assert empty_diagnostic.to_dict()["exception"] == "FunctionInvocationError"


def test_content_equality_compares_nested_raw_exception_diagnostics() -> None:
    first = Content(
        "function_result",
        call_id="outer",
        items=[Content.from_function_result(call_id="inner", exception="diagnostic-a")],
    )
    second = Content(
        "function_result",
        call_id="outer",
        items=[Content.from_function_result(call_id="inner", exception="diagnostic-b")],
    )

    assert first != second


def test_chat_response_roundtrip_preserves_compaction_annotation_dict() -> None:
    response = ChatResponse(
        messages=[
            Message(
                role="assistant",
                contents=[Content.from_text("Hello")],
                additional_properties={
                    GROUP_ANNOTATION_KEY: {
                        "id": "group_3",
                        "kind": "assistant_text",
                        "index": 3,
                        "has_reasoning": True,
                        "token_count": 15,
                    }
                },
            )
        ]
    )

    restored = ChatResponse.from_dict(response.to_dict())
    annotation = restored.messages[0].additional_properties.get(GROUP_ANNOTATION_KEY)

    assert isinstance(annotation, dict)
    assert annotation[GROUP_ID_KEY] == "group_3"
    assert annotation[GROUP_HAS_REASONING_KEY] is True


def test_usage_content_serialization_with_details():
    """Test UsageContent from_dict and to_dict with UsageDetails conversion."""

    # Test from_dict with details as dict
    usage_data = {
        "type": "usage",
        "usage_details": {
            "type": "usage_details",
            "input_token_count": 10,
            "output_token_count": 20,
            "total_token_count": 30,
            "custom_count": 5,
        },
    }
    usage_content = Content(**usage_data)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert isinstance(usage_content.usage_details, dict)
    assert usage_content.usage_details["input_token_count"] == 10
    assert usage_content.usage_details["custom_count"] == 5  # type: ignore[typeddict-item]  # Custom fields go directly in UsageDetails

    # Test to_dict with UsageDetails object
    usage_dict = usage_content.to_dict()
    assert isinstance(usage_dict["usage_details"], dict)
    assert usage_dict["usage_details"]["input_token_count"] == 10


def test_function_approval_response_content_serialization():
    """Test FunctionApprovalResponseContent from_dict and to_dict with function_call conversion."""

    # Test from_dict with function_call as dict
    response_data = {
        "type": "function_approval_response",
        "id": "response123",
        "approved": True,
        "function_call": {
            "type": "function_call",
            "call_id": "call123",
            "name": "test_func",
            "arguments": {"param": "value"},
        },
    }
    response_content = Content.from_dict(response_data)
    assert response_content.function_call.type == "function_call"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert response_content.function_call.call_id == "call123"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]

    # Test to_dict with FunctionCallContent object
    response_dict = response_content.to_dict()
    assert isinstance(response_dict["function_call"], dict)
    assert response_dict["function_call"]["call_id"] == "call123"


@pytest.mark.parametrize("approved", ["false", "no", 1, "0", 0, None])
def test_function_approval_response_deserialization_rejects_non_boolean_decisions(approved: Any) -> None:
    """Serialized non-boolean approval decisions must fail closed."""
    response = Content.from_dict({
        "type": "function_approval_response",
        "id": "response123",
        "approved": approved,
        "function_call": {
            "type": "function_call",
            "call_id": "call123",
            "name": "test_func",
            "arguments": {},
        },
    })

    assert response.approved is False


def test_chat_response_complex_serialization():
    """Test ChatResponse from_dict and to_dict with complex nested objects."""

    # Test from_dict with messages, finish_reason, and usage_details as dicts
    response_data = {
        "messages": [
            {"role": "user", "contents": [{"type": "text", "text": "Hello"}]},
            {"role": "assistant", "contents": [{"type": "text", "text": "Hi there"}]},
        ],
        "finish_reason": "stop",
        "usage_details": {
            "type": "usage_details",
            "input_token_count": 5,
            "output_token_count": 8,
            "total_token_count": 13,
        },
        "model": "gpt-4",  # Test alias handling
    }

    response = ChatResponse.from_dict(response_data)
    assert len(response.messages) == 2
    assert isinstance(response.messages[0], Message)
    assert isinstance(response.finish_reason, str)  # FinishReason is now a NewType of str
    assert isinstance(response.usage_details, dict)
    assert response.model == "gpt-4"  # Should be stored as model

    # Test to_dict with complex objects
    response_dict = response.to_dict()
    assert len(response_dict["messages"]) == 2
    assert isinstance(response_dict["messages"][0], dict)
    assert isinstance(response_dict["finish_reason"], str)  # FinishReason serializes to string
    assert isinstance(response_dict["usage_details"], dict)
    assert response_dict["model"] == "gpt-4"  # Should serialize as model


def test_chat_response_update_all_content_types():
    """Test ChatResponseUpdate from_dict with all supported content types."""

    update_data = {
        "contents": [
            {"type": "text", "text": "Hello"},
            {"type": "data", "data": b"base64data", "media_type": "text/plain"},
            {"type": "uri", "uri": "http://example.com", "media_type": "text/html"},
            {"type": "error", "message": "An error occurred"},
            {"type": "function_call", "call_id": "call1", "name": "func", "arguments": {}},
            {"type": "function_result", "call_id": "call1", "result": "success"},
            {"type": "usage", "usage_details": {"input_token_count": 1}},
            {"type": "hosted_file", "file_id": "file123"},
            {"type": "hosted_vector_store", "vector_store_id": "vs123"},
            {
                "type": "function_approval_request",
                "id": "req1",
                "function_call": {"type": "function_call", "call_id": "call1", "name": "func", "arguments": {}},
            },
            {
                "type": "function_approval_response",
                "id": "resp1",
                "approved": True,
                "function_call": {"type": "function_call", "call_id": "call1", "name": "func", "arguments": {}},
            },
            {"type": "text_reasoning", "text": "reasoning"},
        ]
    }

    update = ChatResponseUpdate.from_dict(update_data)
    assert len(update.contents) == 12  # unknown_type is skipped with warning
    assert update.contents[0].type == "text"
    assert update.contents[1].type == "data"
    assert update.contents[2].type == "uri"
    assert update.contents[3].type == "error"
    assert update.contents[4].type == "function_call"
    assert update.contents[5].type == "function_result"
    assert update.contents[6].type == "usage"
    assert update.contents[7].type == "hosted_file"
    assert update.contents[8].type == "hosted_vector_store"
    assert update.contents[9].type == "function_approval_request"
    assert update.contents[10].type == "function_approval_response"
    assert update.contents[11].type == "text_reasoning"


def test_agent_run_response_complex_serialization():
    """Test AgentResponse from_dict and to_dict with messages and usage_details."""

    response_data = {
        "messages": [
            {"role": "user", "contents": [{"type": "text", "text": "Hello"}]},
            {"role": "assistant", "contents": [{"type": "text", "text": "Hi"}]},
        ],
        "usage_details": {
            "type": "usage_details",
            "input_token_count": 3,
            "output_token_count": 2,
            "total_token_count": 5,
        },
    }

    response = AgentResponse.from_dict(response_data)
    assert len(response.messages) == 2
    assert isinstance(response.messages[0], Message)
    assert isinstance(response.usage_details, dict)

    # Test to_dict
    response_dict = response.to_dict()
    assert len(response_dict["messages"]) == 2
    assert isinstance(response_dict["messages"][0], dict)
    assert isinstance(response_dict["usage_details"], dict)


def test_agent_run_response_update_all_content_types():
    """Test AgentResponseUpdate from_dict with all content types and role handling."""

    update_data = {
        "contents": [
            {"type": "text", "text": "Hello"},
            {"type": "data", "data": b"base64data", "media_type": "text/plain"},
            {"type": "uri", "uri": "http://example.com", "media_type": "text/html"},
            {"type": "error", "message": "An error occurred"},
            {"type": "function_call", "call_id": "call1", "name": "func", "arguments": {}},
            {"type": "function_result", "call_id": "call1", "result": "success"},
            {"type": "usage", "usage_details": {"input_token_count": 1}},
            {"type": "hosted_file", "file_id": "file123"},
            {"type": "hosted_vector_store", "vector_store_id": "vs123"},
            {
                "type": "function_approval_request",
                "id": "req1",
                "function_call": {"type": "function_call", "call_id": "call1", "name": "func", "arguments": {}},
            },
            {
                "type": "function_approval_response",
                "id": "resp1",
                "approved": True,
                "function_call": {"type": "function_call", "call_id": "call1", "name": "func", "arguments": {}},
            },
            {"type": "text_reasoning", "text": "reasoning"},
        ],
        "role": "assistant",  # Test role as dict
    }

    update = AgentResponseUpdate.from_dict(update_data)
    assert len(update.contents) == 12  # unknown_type is logged and ignored
    assert isinstance(update.role, str)  # Role is now a NewType of str
    assert update.role == "assistant"

    # Test to_dict with role conversion
    update_dict = update.to_dict()
    assert len(update_dict["contents"]) == 12  # unknown_type was ignored during from_dict
    assert isinstance(update_dict["role"], str)  # Role serializes to string

    # Test role as string conversion
    update_data_str_role = update_data.copy()
    update_data_str_role["role"] = "user"
    update_str = AgentResponseUpdate.from_dict(update_data_str_role)
    assert isinstance(update_str.role, str)  # Role is now a NewType of str
    assert update_str.role == "user"


# region DeepCopy


class _NonCopyableRaw:
    """Simulates an LLM SDK response object that cannot be deep-copied (e.g., proto/gRPC)."""

    def __deepcopy__(self, memo: dict) -> Any:
        raise TypeError("Cannot deepcopy this object")


def test_content_deepcopy_discards_raw_representation(caplog: pytest.LogCaptureFixture) -> None:
    """Test that deepcopy of Content discards raw_representation and logs at debug level."""
    import copy

    raw = _NonCopyableRaw()
    content = Content.from_text("hello", raw_representation=raw)

    with caplog.at_level("DEBUG", logger="agent_framework"):
        cloned = copy.deepcopy(content)

    assert cloned.text == "hello"
    assert cloned.raw_representation is None
    assert cloned.additional_properties is not content.additional_properties
    assert caplog.messages == ["Discarding field 'raw_representation' while deep-copying Content."]


def test_content_pickle_discards_nested_annotation_raw_representation() -> None:
    """Pickle should omit provider objects stored on annotations."""
    import pickle

    raw = object()
    annotation: Annotation = {"type": "citation", "url": "https://example.com", "raw_representation": raw}
    content = Content.from_text("hello", annotations=[annotation])

    restored = pickle.loads(pickle.dumps(content))

    assert restored.annotations == [{"type": "citation", "url": "https://example.com"}]


def test_content_shallow_copy_preserves_raw_representation() -> None:
    """Shallow copies of Content retain provider runtime fields."""
    import copy

    raw = _NonCopyableRaw()
    cloned = copy.copy(Content.from_text("hello", raw_representation=raw))

    assert cloned.raw_representation is raw


def test_message_shallow_copy_preserves_runtime_references_and_extra_attributes() -> None:
    raw = _NonCopyableRaw()
    message = Message("assistant", ["hello"], raw_representation=raw)
    vars(message)["extra"] = object()

    cloned = copy(message)

    assert cloned.contents is message.contents
    assert cloned.additional_properties is message.additional_properties
    assert cloned.raw_representation is raw
    assert vars(cloned)["extra"] is vars(message)["extra"]
    cloned.author_name = "copy"
    assert message.author_name is None


def test_message_shallow_copy_preserves_subclass_slots_and_copy_override() -> None:
    class ProviderMessage(Message):
        __slots__ = ("provider_data",)
        provider_data: object

        def __copy__(self) -> Message:
            cloned = super().__copy__()
            cloned.author_name = "provider"
            return cloned

    message = ProviderMessage("assistant", ["hello"])
    message.provider_data = object()

    cloned = copy(message)

    assert isinstance(cloned, ProviderMessage)
    assert cloned.provider_data is message.provider_data
    assert cloned.text == "hello"
    assert cloned.author_name == "provider"
    assert message.author_name is None


def test_message_deepcopy_preserves_raw_representation():
    """Test that deepcopy of Message keeps raw_representation by reference."""
    import copy

    raw = _NonCopyableRaw()
    msg = Message("assistant", ["hello"], raw_representation=raw)

    cloned = copy.deepcopy(msg)

    assert cloned.text == "hello"
    assert cloned.raw_representation is raw
    assert cloned.contents is not msg.contents


def test_agent_response_deepcopy_preserves_raw_representation():
    """Test that deepcopy of AgentResponse keeps raw_representation by reference."""
    import copy

    raw = _NonCopyableRaw()
    response = AgentResponse(
        messages=[Message("assistant", ["test"])],
        raw_representation=raw,
    )

    cloned = copy.deepcopy(response)

    assert cloned.text == "test"
    assert cloned.raw_representation is raw
    assert cloned.messages is not response.messages


def test_chat_response_deepcopy_preserves_raw_representation():
    """Test that deepcopy of ChatResponse keeps raw_representation by reference."""
    import copy

    raw = _NonCopyableRaw()
    response = ChatResponse(
        messages=[Message("assistant", ["test"])],
        raw_representation=raw,
    )

    cloned = copy.deepcopy(response)

    assert cloned.text == "test"
    assert cloned.raw_representation is raw
    assert cloned.messages is not response.messages


def test_chat_response_update_deepcopy_preserves_raw_representation():
    """Test that deepcopy of ChatResponseUpdate keeps raw_representation by reference."""
    import copy

    raw = _NonCopyableRaw()
    update = ChatResponseUpdate(
        contents=[Content.from_text("hello")],
        role="assistant",
        raw_representation=raw,
    )

    cloned = copy.deepcopy(update)

    assert cloned.text == "hello"
    assert cloned.raw_representation is raw
    assert cloned.contents is not update.contents


def test_agent_response_update_deepcopy_preserves_raw_representation():
    """Test that deepcopy of AgentResponseUpdate keeps raw_representation by reference."""
    import copy

    raw = _NonCopyableRaw()
    update = AgentResponseUpdate(
        contents=[Content.from_text("hello")],
        role="assistant",
        raw_representation=raw,
    )

    cloned = copy.deepcopy(update)

    assert cloned.text == "hello"
    assert cloned.raw_representation is raw
    assert cloned.contents is not update.contents


def test_nested_deepcopy_preserves_raw_representation():
    """Test that deepcopy of an AgentResponse with nested Message raw_representations works."""
    import copy

    raw_msg = _NonCopyableRaw()
    raw_response = _NonCopyableRaw()
    response = AgentResponse(
        messages=[Message("assistant", ["hello"], raw_representation=raw_msg)],
        raw_representation=raw_response,
    )

    cloned = copy.deepcopy(response)

    assert cloned.raw_representation is raw_response
    assert cloned.messages[0].raw_representation is raw_msg
    assert cloned.messages is not response.messages
    assert cloned.text == "hello"


def test_content_deepcopy_does_not_log_for_empty_shallow_copy_fields(caplog: pytest.LogCaptureFixture) -> None:
    """Test that empty shallow-copy fields do not emit discard logs."""
    import copy

    content = Content.from_text("hello")
    content.additional_properties["key"] = "value"

    with caplog.at_level("DEBUG", logger="agent_framework"):
        cloned = copy.deepcopy(content)

    assert cloned.raw_representation is None
    assert cloned.additional_properties is not content.additional_properties
    assert cloned.additional_properties == {"key": "value"}
    assert caplog.messages == []


def test_chat_response_deepcopy_deep_copies_additional_properties():
    """Test that ChatResponse deepcopy deep-copies additional_properties despite it being in DEFAULT_EXCLUDE."""
    import copy

    response = ChatResponse(
        messages=[Message("assistant", ["test"])],
        additional_properties={"key": [1, 2, 3]},
    )

    cloned = copy.deepcopy(response)

    # additional_properties is in DEFAULT_EXCLUDE for serialization but not in _SHALLOW_COPY_FIELDS,
    # so it should be deep-copied (independent copy)
    assert cloned.additional_properties is not response.additional_properties
    assert cloned.additional_properties == {"key": [1, 2, 3]}


# endregion


# region Serialization


@mark.parametrize(
    "content_class,init_kwargs",
    [
        pytest.param(
            Content,
            {
                "type": "text",
                "text": "Hello world",
                "raw_representation": "raw",
            },
            id="text_content",
        ),
        pytest.param(
            Content,
            {
                "type": "text_reasoning",
                "text": "Reasoning text",
                "raw_representation": "raw",
            },
            id="text_reasoning_content",
        ),
        pytest.param(
            Content,
            {
                "type": "data",
                "uri": "data:text/plain;base64,dGVzdCBkYXRh",
            },
            id="data_content_with_uri",
        ),
        pytest.param(
            Content,
            {
                "type": "data",
                "data": b"test data",
                "media_type": "text/plain",
            },
            id="data_content_with_bytes",
        ),
        pytest.param(
            Content,
            {
                "type": "uri",
                "uri": "http://example.com",
                "media_type": "text/html",
            },
            id="uri_content",
        ),
        pytest.param(
            Content,
            {"type": "hosted_file", "file_id": "file-123"},
            id="hosted_file_content",
        ),
        pytest.param(
            Content,
            {
                "type": "hosted_vector_store",
                "vector_store_id": "vs-789",
            },
            id="hosted_vector_store_content",
        ),
        pytest.param(
            Content,
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "test_func",
                "arguments": {"arg": "val"},
            },
            id="function_call_content",
        ),
        pytest.param(
            Content,
            {
                "type": "function_result",
                "call_id": "call-1",
                "result": "success",
            },
            id="function_result_content",
        ),
        pytest.param(
            Content,
            {
                "type": "error",
                "message": "Error occurred",
                "error_code": "E001",
            },
            id="error_content",
        ),
        pytest.param(
            Content,
            {
                "type": "usage",
                "usage_details": {
                    "type": "usage_details",
                    "input_token_count": 10,
                    "output_token_count": 20,
                    "reasoning_tokens": 5,
                },
            },
            id="usage_content",
        ),
        pytest.param(
            Content,
            {
                "type": "function_approval_request",
                "id": "req-1",
                "function_call": {"type": "function_call", "call_id": "call-1", "name": "test_func", "arguments": {}},
            },
            id="function_approval_request",
        ),
        pytest.param(
            Content,
            {
                "type": "function_approval_response",
                "id": "resp-1",
                "approved": True,
                "function_call": {"type": "function_call", "call_id": "call-1", "name": "test_func", "arguments": {}},
            },
            id="function_approval_response",
        ),
        pytest.param(
            Message,
            {
                "role": "\1",
                "contents": [
                    {"type": "text", "text": "Hello"},
                    {"type": "function_call", "call_id": "call-1", "name": "test_func", "arguments": {}},
                ],
                "message_id": "msg-123",
                "author_name": "User",
            },
            id="chat_message",
        ),
        pytest.param(
            ChatResponse,
            {
                "type": "chat_response",
                "messages": [
                    {
                        "type": "message",
                        "role": "\1",
                        "contents": [{"type": "text", "text": "Hello"}],
                    },
                    {
                        "type": "message",
                        "role": "\1",
                        "contents": [{"type": "text", "text": "Hi there"}],
                    },
                ],
                "finish_reason": "\1",
                "usage_details": {
                    "type": "usage_details",
                    "input_token_count": 10,
                    "output_token_count": 20,
                    "total_token_count": 30,
                },
                "response_id": "resp-123",
                "model": "gpt-4",
            },
            id="chat_response",
        ),
        pytest.param(
            ChatResponseUpdate,
            {
                "contents": [
                    {"type": "text", "text": "Hello"},
                    {"type": "function_call", "call_id": "call-1", "name": "test_func", "arguments": {}},
                ],
                "role": "\1",
                "finish_reason": "\1",
                "message_id": "msg-123",
                "response_id": "resp-123",
            },
            id="chat_response_update",
        ),
        pytest.param(
            AgentResponse,
            {
                "messages": [
                    {
                        "role": "\1",
                        "contents": [{"type": "text", "text": "Question"}],
                    },
                    {
                        "role": "\1",
                        "contents": [{"type": "text", "text": "Answer"}],
                    },
                ],
                "response_id": "run-123",
                "usage_details": {
                    "type": "usage_details",
                    "input_token_count": 5,
                    "output_token_count": 3,
                    "total_token_count": 8,
                },
            },
            id="agent_response",
        ),
        pytest.param(
            AgentResponseUpdate,
            {
                "contents": [
                    {"type": "text", "text": "Streaming"},
                    {"type": "function_call", "call_id": "call-1", "name": "test_func", "arguments": {}},
                ],
                "role": "\1",
                "message_id": "msg-123",
                "response_id": "run-123",
                "author_name": "Agent",
            },
            id="agent_response_update",
        ),
    ],
)
def test_content_roundtrip_serialization(content_class: type[Content], init_kwargs: dict[str, Any]):
    """Test to_dict/from_dict roundtrip for all content types."""
    # Create instance using from_dict to handle nested dict-to-object conversions
    content = content_class.from_dict(init_kwargs)

    # Serialize to dict
    content_dict = content.to_dict()

    # Verify type key is in serialized dict
    assert "type" in content_dict
    if hasattr(content, "type"):
        assert content_dict["type"] == content.type  # type: ignore[attr-defined]

    # Deserialize from dict
    reconstructed = content_class.from_dict(content_dict)

    # Verify type
    assert isinstance(reconstructed, content_class)
    # Check type attribute dynamically
    if hasattr(content, "type"):
        assert reconstructed.type == content.type  # type: ignore[attr-defined]

    # Verify key attributes (excluding raw_representation which is not serialized)
    for key, value in init_kwargs.items():
        if key == "type":
            continue
        if key == "raw_representation":
            # raw_representation is intentionally excluded from serialization
            continue

        # Special handling for DataContent created with 'data' parameter
        if hasattr(content, "type") and content.type == "data" and key == "data":
            # DataContent converts 'data' to 'uri', so we skip checking 'data' attribute
            # Instead we verify that uri and media_type are set correctly
            assert hasattr(reconstructed, "uri")
            assert hasattr(reconstructed, "media_type")
            assert reconstructed.media_type == init_kwargs.get("media_type")
            # Verify the uri contains the encoded data
            assert reconstructed.uri.startswith(f"data:{init_kwargs.get('media_type')};base64,")  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
            continue

        reconstructed_value = getattr(reconstructed, key)

        # Special handling for nested SerializationMixin objects
        if hasattr(value, "to_dict"):
            # Compare the serialized forms
            assert reconstructed_value.to_dict() == value.to_dict()
        # Special handling for lists that may contain dicts converted to objects
        elif isinstance(value, list) and value and isinstance(reconstructed_value, list):
            # Check if this is a list of objects that were created from dicts
            if isinstance(value[0], dict) and hasattr(reconstructed_value[0], "to_dict"):
                # Compare each item by serializing the reconstructed object
                assert len(reconstructed_value) == len(value)
                for orig_dict, recon_obj in zip(value, reconstructed_value):
                    recon_dict = recon_obj.to_dict()  # ty: ignore[missing-attribute]
                    # Compare all keys from original dict (reconstructed may have extra default fields)
                    for k, v in orig_dict.items():  # ty: ignore[missing-attribute]
                        assert k in recon_dict, f"Key '{k}' missing from reconstructed dict"
                        # For nested lists, recursively compare
                        if isinstance(v, list) and v and isinstance(v[0], dict):
                            assert len(recon_dict[k]) == len(v)
                            for orig_item, recon_item in zip(v, recon_dict[k]):
                                # Compare essential keys, ignoring fields like additional_properties
                                for item_key, item_val in orig_item.items():  # ty: ignore[missing-attribute]
                                    assert item_key in recon_item
                                    assert recon_item[item_key] == item_val
                        else:
                            assert recon_dict[k] == v, f"Value mismatch for key '{k}'"
            else:
                assert reconstructed_value == value
        # Special handling for dicts that get converted to objects (like UsageDetails, FunctionCallContent)
        elif isinstance(value, dict) and hasattr(reconstructed_value, "to_dict"):
            # Compare the dict with the serialized form of the object
            reconstructed_dict = reconstructed_value.to_dict()
            # Verify all keys from the original dict are in the reconstructed dict
            for k, v in value.items():
                assert k in reconstructed_dict, f"Key '{k}' missing from reconstructed dict"
                assert reconstructed_dict[k] == v, f"Value mismatch for key '{k}'"
        else:
            assert reconstructed_value == value


def test_text_content_with_annotations_serialization():
    """Test TextContent with multiple annotations roundtrip serialization."""
    # Create multiple regions
    region1 = TextSpanRegion(type="text_span", start_index=0, end_index=5)
    region2 = TextSpanRegion(type="text_span", start_index=6, end_index=11)

    # Create multiple citations
    citation1 = Annotation(type="citation", title="Citation 1", url="http://example.com/1", annotated_regions=[region1])

    citation2 = Annotation(
        type="citation",
        title="Citation 2",
        url="http://example.com/2",
        annotated_regions=[region2],
        annotated_regions_coordinate_space="source",
    )

    # Create TextContent with multiple annotations
    content = Content.from_text(text="Hello world", annotations=[citation1, citation2])

    # Serialize
    content_dict = content.to_dict()

    # Verify we have 2 annotations
    assert len(content_dict["annotations"]) == 2
    assert content_dict["annotations"][0]["title"] == "Citation 1"
    assert content_dict["annotations"][1]["title"] == "Citation 2"
    assert content_dict["annotations"][1]["annotated_regions_coordinate_space"] == "source"

    # Deserialize
    reconstructed = Content.from_dict(content_dict)

    # Verify reconstruction
    assert len(reconstructed.annotations) == 2  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert reconstructed.annotations is not None
    # Annotation are TypedDicts (dicts at runtime)
    assert all(isinstance(ann, dict) for ann in reconstructed.annotations)  # type: ignore[union-attr]  # pyrefly: ignore[not-iterable]
    assert reconstructed.annotations[0]["title"] == "Citation 1"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]
    assert reconstructed.annotations[1]["title"] == "Citation 2"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]
    assert reconstructed.annotations[1]["annotated_regions_coordinate_space"] == "source"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]
    assert all(isinstance(ann["annotated_regions"][0], dict) for ann in reconstructed.annotations)  # type: ignore[union-attr]  # pyrefly: ignore[not-iterable]


def test_get_annotation_text_span_regions_filters_coordinate_space_and_invalid_regions() -> None:
    annotation = cast(
        Annotation,
        {
            "type": "citation",
            "annotated_regions_coordinate_space": "source",
            "annotated_regions": [
                {"type": "text_span", "start_index": 2, "end_index": 7},
                {"type": "text_span", "start_index": True, "end_index": 7},
                {"type": "text_span", "start_index": -1, "end_index": 7},
                {"type": "text_span", "start_index": 8, "end_index": 7},
                {"type": "source_block", "start_index": 0, "end_index": 1},
                None,
            ],
        },
    )

    assert _get_annotation_text_span_regions(annotation) == []
    assert _get_annotation_text_span_regions(annotation, coordinate_space="source") == [
        {"type": "text_span", "start_index": 2, "end_index": 7}
    ]


# region FunctionTool.parse_result with Pydantic models


class WeatherResult(BaseModel):
    """A Pydantic model for testing."""

    temperature: float
    condition: str


class NestedModel(BaseModel):
    """A Pydantic model with nested structure."""

    name: str
    weather: WeatherResult


def test_parse_result_pydantic_model():
    """Test that Pydantic BaseModel subclasses are properly serialized using model_dump()."""
    result = WeatherResult(temperature=22.5, condition="sunny")
    parsed = FunctionTool.parse_result(result)

    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].type == "text"
    assert '"temperature": 22.5' in parsed[0].text or '"temperature":22.5' in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert '"condition": "sunny"' in parsed[0].text or '"condition":"sunny"' in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


def test_parse_result_pydantic_model_in_list():
    """Test that lists containing Pydantic models are properly serialized."""
    results = [
        WeatherResult(temperature=20.0, condition="cloudy"),
        WeatherResult(temperature=25.0, condition="sunny"),
    ]
    parsed = FunctionTool.parse_result(results)

    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].type == "text"
    assert parsed[0].text.startswith("[")  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert "cloudy" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "sunny" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


def test_parse_result_pydantic_model_in_tuple():
    """Test that tuples containing Pydantic models serialize like lists."""
    model = WeatherResult(temperature=22.5, condition="sunny")

    tuple_result = FunctionTool.parse_result((model,))
    list_result = FunctionTool.parse_result([model])

    tuple_text = tuple_result[0].text
    list_text = list_result[0].text
    assert isinstance(tuple_text, str)
    assert isinstance(list_text, str)
    assert json.loads(tuple_text) == [model.model_dump()]
    assert json.loads(tuple_text) == json.loads(list_text)


def test_parse_result_nested_tuple_of_pydantic_models():
    """Test that tuples nested in lists and dictionaries are recursively serialized."""
    model = WeatherResult(temperature=18.0, condition="rainy")

    list_result = FunctionTool.parse_result([(model,)])
    dict_result = FunctionTool.parse_result({"models": (model,)})

    list_text = list_result[0].text
    dict_text = dict_result[0].text
    assert isinstance(list_text, str)
    assert isinstance(dict_text, str)
    assert json.loads(list_text) == [[model.model_dump()]]
    assert json.loads(dict_text) == {"models": [model.model_dump()]}


def test_parse_result_pydantic_model_in_dict():
    """Test that dicts containing Pydantic models are properly serialized."""
    results = {
        "current": WeatherResult(temperature=22.0, condition="partly cloudy"),
        "forecast": WeatherResult(temperature=24.0, condition="sunny"),
    }
    parsed = FunctionTool.parse_result(results)

    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].type == "text"
    assert "current" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "forecast" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "partly cloudy" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "sunny" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


def test_parse_result_nested_pydantic_model():
    """Test that nested Pydantic models are properly serialized."""
    result = NestedModel(name="Seattle", weather=WeatherResult(temperature=18.0, condition="rainy"))
    parsed = FunctionTool.parse_result(result)

    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].type == "text"
    assert "Seattle" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "rainy" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert "18.0" in parsed[0].text or "18" in parsed[0].text  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


def test_parse_result_pydantic_model_uses_json_mode():
    """Enum and datetime fields are serialized the way Pydantic writes them to JSON."""
    from enum import Enum

    class Status(Enum):
        OPEN = "open"

    class Ticket(BaseModel):
        status: Status
        created: datetime

    parsed = FunctionTool.parse_result(Ticket(status=Status.OPEN, created=datetime(2024, 1, 1, 12)))

    assert json.loads(parsed[0].text) == {"status": "open", "created": "2024-01-01T12:00:00"}  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]


class _UnknownValue:
    """A value Pydantic JSON mode doesn't know how to encode."""

    def __str__(self) -> str:
        return "unknown-1"


@fixture(params=["model_dump", "to_jsonable_python"])
def pydantic_json_dump(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run a test with model_dump(fallback=str) and with the path for Pydantic versions without it."""
    from agent_framework import _tools

    if request.param == "model_dump" and not _tools._MODEL_DUMP_HAS_FALLBACK:
        pytest.skip("model_dump has no fallback parameter on this Pydantic version")
    monkeypatch.setattr(_tools, "_MODEL_DUMP_HAS_FALLBACK", request.param == "model_dump")


def _parse_result_json(result: Any) -> Any:
    text = FunctionTool.parse_result(result)[0].text
    assert text is not None
    return json.loads(text)


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_pydantic_model_with_arbitrary_type():
    """Only the value Pydantic cannot serialize to JSON becomes str; the rest stays in JSON mode."""
    from pydantic import field_serializer

    class Result(BaseModel):
        model_config = {"arbitrary_types_allowed": True}

        handle: _UnknownValue
        created: datetime
        token: str
        api_key: str = Field(exclude=True)

        @field_serializer("token", when_used="json")
        def _redact(self, value: str) -> str:
            return "***"

    result = Result(handle=_UnknownValue(), created=datetime(2024, 1, 1, 12), token="secret", api_key="key")

    assert _parse_result_json(result) == {"handle": "unknown-1", "created": "2024-01-01T12:00:00", "token": "***"}


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_pydantic_model_serializer_output_is_kept():
    """A wrapping model serializer keeps its structure when a field needs the str fallback."""
    from pydantic import model_serializer

    class Result(BaseModel):
        model_config = {"arbitrary_types_allowed": True}

        count: int
        handle: _UnknownValue

        @model_serializer(mode="wrap")
        def _wrap(self, handler: Any) -> dict[str, Any]:
            return {"payload": handler(self)}

    assert _parse_result_json(Result(count=1, handle=_UnknownValue())) == {
        "payload": {"count": 1, "handle": "unknown-1"}
    }


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_nested_pydantic_computed_field_uses_original_values():
    """A nested computed field reads the original value, not its str() fallback."""
    from pydantic import computed_field

    class Inner(BaseModel):
        model_config = {"arbitrary_types_allowed": True}

        handle: _UnknownValue

        @computed_field  # type: ignore[prop-decorator]
        @property
        def handle_type(self) -> str:
            return type(self.handle).__name__

    class Outer(BaseModel):
        inner: Inner

    assert _parse_result_json(Outer(inner=Inner(handle=_UnknownValue()))) == {
        "inner": {"handle": "unknown-1", "handle_type": "_UnknownValue"}
    }


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_pydantic_bytes_field_serializer_gets_original_bytes():
    """A bytes field serializer receives the original bytes when a sibling needs the str fallback."""
    from pydantic import field_serializer

    class Result(BaseModel):
        model_config = {"arbitrary_types_allowed": True}

        raw: bytes
        handle: _UnknownValue

        @field_serializer("raw")
        def _hex(self, value: bytes) -> str:
            return value.hex()

    assert _parse_result_json(Result(raw=b"\x01\xff", handle=_UnknownValue())) == {
        "raw": "01ff",
        "handle": "unknown-1",
    }


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_pydantic_excluded_cyclic_field_is_not_visited():
    """Excluded fields, including one holding a reference cycle, stay out of the tool result."""

    class Result(BaseModel):
        model_config = {"arbitrary_types_allowed": True}

        handle: _UnknownValue
        cache: Any = Field(default=None, exclude=True)
        api_key: str = Field(exclude=True)

    result = Result(handle=_UnknownValue(), api_key="key")
    result.cache = result

    assert _parse_result_json(result) == {"handle": "unknown-1"}


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_nested_pydantic_dataclass_keeps_exclusions():
    """A nested Pydantic dataclass keeps its exclusions; only the unknown value becomes str."""
    from pydantic.dataclasses import dataclass as pydantic_dataclass

    @pydantic_dataclass(config={"arbitrary_types_allowed": True})
    class Inner:
        handle: _UnknownValue
        api_key: str = Field(default="key", exclude=True)

    class Outer(BaseModel):
        model_config = {"arbitrary_types_allowed": True}

        inner: Inner

    assert _parse_result_json(Outer(inner=Inner(handle=_UnknownValue()))) == {"inner": {"handle": "unknown-1"}}


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_pydantic_declared_field_types_are_kept():
    """A subclass in a field declared as its base keeps its subclass-only fields out."""

    class Public(BaseModel):
        model_config = {"arbitrary_types_allowed": True}

        handle: _UnknownValue

    class Secret(Public):
        api_key: str

    class Envelope(BaseModel):
        item: Public
        items: list[Public]
        by_name: dict[str, Public]

    secret = Secret(handle=_UnknownValue(), api_key="key")
    expected_item = {"handle": "unknown-1"}

    assert _parse_result_json(Envelope(item=secret, items=[secret], by_name={"a": secret})) == {
        "item": expected_item,
        "items": [expected_item],
        "by_name": {"a": expected_item},
    }


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_pydantic_model_with_non_utf8_bytes_is_replaced():
    """A model with bytes that aren't valid UTF-8 is replaced by a placeholder, so nothing in it leaks."""
    from pydantic import field_serializer

    class Inner(BaseModel):
        data: bytes
        token: str
        api_key: str = Field(exclude=True)

        @field_serializer("token", when_used="json")
        def _redact(self, value: str) -> str:
            return "***"

    class Outer(BaseModel):
        inner: Inner

    inner = Inner(data=b"\xff\xfe", token="secret", api_key="key")
    placeholder = "[Outer could not be serialized as JSON]"

    assert FunctionTool.parse_result(Outer(inner=inner))[0].text == placeholder
    assert _parse_result_json([Outer(inner=inner), {"ok": 1}]) == [placeholder, {"ok": 1}]


@mark.usefixtures("pydantic_json_dump")
def test_parse_result_pydantic_model_with_reference_cycle_is_replaced():
    """A model with a reference cycle in a serialized field is replaced by a placeholder."""

    class Node(BaseModel):
        name: str
        next: Any = None
        api_key: str = Field(default="key", exclude=True)

    node = Node(name="a")
    node.next = node

    assert FunctionTool.parse_result(node)[0].text == "[Node could not be serialized as JSON]"


# region FunctionTool.parse_result with MCP TextContent-like objects


def test_parse_result_text_content_single():
    """Test that objects with text attribute (like MCP TextContent) are properly handled."""

    @dataclass
    class MockTextContent:
        text: str

    result = [MockTextContent("Hello from MCP tool!")]
    parsed = FunctionTool.parse_result(result)

    # Non-Content list items are serialized via _make_dumpable
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].type == "text"


def test_parse_result_text_content_multiple():
    """Test that multiple TextContent-like objects are serialized correctly."""

    @dataclass
    class MockTextContent:
        text: str

    result = [MockTextContent("First result"), MockTextContent("Second result")]
    parsed = FunctionTool.parse_result(result)

    # Non-Content list items are serialized via _make_dumpable
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].type == "text"


def test_parse_result_text_content_with_non_string_text():
    """Test that objects with non-string text attribute are not treated as TextContent."""

    class BadTextContent:
        def __init__(self):
            self.text = 12345  # Not a string!

    result = [BadTextContent()]
    parsed = FunctionTool.parse_result(result)

    # Should not extract text since it's not a string, will serialize the object
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].type == "text"


def test_parse_result_none_returns_empty_string():
    """Test that None returns a list with empty text Content."""
    parsed = FunctionTool.parse_result(None)
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].type == "text"
    assert parsed[0].text == ""


def test_parse_result_string_passthrough():
    """Test that strings are wrapped in Content."""
    parsed = FunctionTool.parse_result("hello world")
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0].text == "hello world"

    parsed2 = FunctionTool.parse_result('{"key": "value"}')
    assert isinstance(parsed2, list)
    assert len(parsed2) == 1
    assert parsed2[0].text == '{"key": "value"}'


def test_parse_result_content_object():
    """Test that text Content objects are wrapped in a list."""
    content = Content.from_text("hello")
    result = FunctionTool.parse_result(content)
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "hello"


def test_parse_result_list_of_content():
    """Test that list[Content] with text-only items is returned as list[Content]."""
    contents = [Content.from_text("hello"), Content.from_text("world")]
    result = FunctionTool.parse_result(contents)
    assert isinstance(result, list)
    assert len(result) == 2
    assert result[0].text == "hello"
    assert result[1].text == "world"


def test_parse_result_single_image_content():
    """Test that a single image Content is preserved as list[Content]."""
    image_content = Content.from_data(data=b"fake_png_bytes", media_type="image/png")
    result = FunctionTool.parse_result(image_content)
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "data"
    assert result[0].media_type == "image/png"


def test_parse_result_single_text_content():
    """Test that a single text Content returns a list with one text Content."""
    text_content = Content.from_text("just text")
    result = FunctionTool.parse_result(text_content)
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "just text"


def test_parse_result_mixed_content_list():
    """Test that list with text and image Content is preserved."""
    contents = [
        Content.from_text("Chart rendered."),
        Content.from_data(data=b"image_bytes", media_type="image/png"),
    ]
    result = FunctionTool.parse_result(contents)
    assert isinstance(result, list)
    assert len(result) == 2
    assert result[0].type == "text"
    assert result[1].type == "data"


def test_parse_result_tuple_of_content_preserves_order_and_uri():
    """Test that tuples of Content preserve their original items and metadata."""
    text_content = Content.from_text("Analysis complete")
    uri_content = Content.from_uri("https://example.com/chart.png", media_type="image/png")

    result = FunctionTool.parse_result((text_content, uri_content))

    assert result == [text_content, uri_content]
    assert result[0] is text_content
    assert result[1] is uri_content
    assert result[1].uri == "https://example.com/chart.png"
    assert result[1].media_type == "image/png"


def test_parse_result_tuple_preserves_content_and_serializes_other_values():
    """Test that tuples with Content follow the list handling semantics."""
    text_content = Content.from_text("Analysis complete")

    result = FunctionTool.parse_result((text_content, {"status": "ok"}))

    assert result[0] is text_content
    assert result[0].text == "Analysis complete"
    assert result[1].text == '{"status": "ok"}'


def test_parse_result_empty_tuple_serializes_as_empty_list():
    """Test that an empty tuple serializes to an empty JSON array."""
    result = FunctionTool.parse_result(())

    assert len(result) == 1
    text = result[0].text
    assert isinstance(text, str)
    assert json.loads(text) == []


def test_from_function_result_with_content_list():
    """Test Content.from_function_result stores all items uniformly."""
    content_list = [
        Content.from_text("Chart rendered."),
        Content.from_data(data=b"image_bytes", media_type="image/png"),
    ]
    result = Content.from_function_result(call_id="test-123", result=content_list)
    assert result.type == "function_result"
    assert result.call_id == "test-123"
    assert result.result == "Chart rendered."
    assert result.items is not None
    assert len(result.items) == 2
    assert result.items[0].type == "text"
    assert result.items[0].text == "Chart rendered."
    assert result.items[1].type == "data"
    assert result.items[1].media_type == "image/png"


def test_from_function_result_with_string():
    """Test Content.from_function_result with plain string result."""
    result = Content.from_function_result(call_id="test-123", result="just text")
    assert result.type == "function_result"
    assert result.call_id == "test-123"
    assert result.result == "just text"
    assert result.items is not None
    assert len(result.items) == 1
    assert result.items[0].type == "text"
    assert result.items[0].text == "just text"


def test_content_from_function_result_items_in_to_dict():
    """Test that items are included in to_dict serialization."""
    content_list = [
        Content.from_text("done"),
        Content.from_data(data=b"png_data", media_type="image/png"),
    ]
    result = Content.from_function_result(
        call_id="call-1",
        result=content_list,
    )
    d = result.to_dict()
    assert "items" in d
    assert len(d["items"]) == 2
    assert d["items"][0]["type"] == "text"
    assert d["items"][1]["type"] == "data"


def test_from_function_result_with_only_rich_content_list():
    """Test Content.from_function_result with only image items and no text."""
    content_list = [
        Content.from_data(data=b"image_bytes", media_type="image/png"),
    ]
    result = Content.from_function_result(call_id="test-456", result=content_list)
    assert result.type == "function_result"
    assert result.result == ""
    assert result.items is not None
    assert len(result.items) == 1
    assert result.items[0].type == "data"


def test_function_result_items_roundtrip_via_dict():
    """Test that items survive a to_dict/from_dict round-trip as Content objects."""
    content_list = [
        Content.from_text("done"),
        Content.from_data(data=b"png_data", media_type="image/png"),
    ]
    original = Content.from_function_result(call_id="call-rt", result=content_list)
    restored = Content.from_dict(original.to_dict())
    assert restored.items is not None
    assert len(restored.items) == 2
    assert isinstance(restored.items[0], Content)
    assert restored.items[0].type == "text"
    assert restored.items[0].text == "done"
    assert isinstance(restored.items[1], Content)
    assert restored.items[1].type == "data"


@pytest.mark.parametrize("serialization", ["dict", "dict_with_none", "json"])
def test_tool_result_nested_content_roundtrips(serialization: str):
    """Test that nested Content in image generation and MCP server tool results survives a round trip."""
    image = Content.from_uri("data:image/png;base64,iVBORw0KGgo=")
    output = [
        Content.from_text("42", annotations=[{"type": "citation", "url": "https://example.com/source"}]),
        Content.from_uri("https://example.com/report.pdf", media_type="application/pdf"),
        Content.from_hosted_file("file_1"),
        Content.from_function_result(call_id="call_1", result=[Content.from_text("done")]),
    ]
    message = Message(
        "assistant",
        [
            Content.from_image_generation_tool_result(image_id="ig_1", outputs=image),
            Content.from_mcp_server_tool_result("mcp_1", output=output),
        ],
    )

    if serialization == "dict":
        restored = Message.from_dict(message.to_dict())
    elif serialization == "dict_with_none":
        restored = Message.from_dict(message.to_dict(exclude_none=False))
    else:
        restored = Message.from_json(message.to_json())
    restored_image, restored_mcp = restored.contents

    assert isinstance(restored_image.outputs, Content)
    assert restored_image.outputs == image
    assert restored_mcp.output is not None
    assert all(isinstance(item, Content) for item in restored_mcp.output)
    assert restored_mcp.output == output


@pytest.mark.parametrize(
    "tool_json",
    [
        {"type": "text", "value": 1},
        {"type": "text", "text": "x"},
        {"type": "data", "data": "AAAA", "media_type": "image/png"},
        {"type": "text", "text": "x", "annotations": {"audience": ["user"]}},
        {"type": "text", "function_call": {"a": 1}},
    ],
    ids=["unknown_field", "text_shape", "data_with_str_data", "mcp_annotations", "invalid_nested_content"],
)
def test_tool_result_json_with_content_type_name_roundtrips(tool_json: dict[str, Any]):
    """Test that tool JSON whose type is a content type name is kept as it is in a round trip."""
    mcp_result = Content.from_mcp_server_tool_result("mcp_1", output=[Content.from_text("42"), tool_json])
    image_result = Content.from_image_generation_tool_result(image_id="ig_1", outputs=tool_json)

    restored_mcp = Content.from_dict(mcp_result.to_dict())
    restored_image = Content.from_dict(image_result.to_dict())

    assert restored_mcp.output == [Content.from_text("42"), tool_json]
    assert isinstance(restored_mcp.output[1], dict)
    assert restored_image.outputs == tool_json
    assert restored_mcp.to_dict()["output"][1] == tool_json
    assert restored_image.to_dict()["outputs"] == tool_json


def test_tool_result_plain_outputs_roundtrip_via_dict():
    """Test that output values that are not serialized Content stay unchanged in a round trip."""
    output = ["plain", {"type": "object", "value": 1}, {"type": ["x"]}, {"answer": 42}]
    mcp_result = Content.from_mcp_server_tool_result("mcp_1", output=output)
    image_result = Content.from_image_generation_tool_result(
        image_id="ig_1", outputs={"url": "https://example.com/a.png"}
    )

    assert Content.from_dict(mcp_result.to_dict()).output == output
    assert Content.from_dict(image_result.to_dict()).outputs == {"url": "https://example.com/a.png"}


def test_from_function_result_with_non_content_list():
    """Test Content.from_function_result with a list of non-Content objects falls back to str."""
    result = Content.from_function_result(call_id="test-789", result=["hello", "world"])
    assert result.type == "function_result"
    assert result.result == "['hello', 'world']"
    assert result.items is not None
    assert len(result.items) == 1
    assert result.items[0].type == "text"


# endregion


# region Test Content._add_usage_content


def test_content_add_usage_content():
    """Test adding two usage content instances combines their usage details."""
    usage1 = Content(
        type="usage",
        usage_details={"input_token_count": 100, "output_token_count": 50},
        raw_representation="raw1",
    )
    usage2 = Content(
        type="usage",
        usage_details={"input_token_count": 200, "output_token_count": 100},
        raw_representation="raw2",
    )

    result = usage1 + usage2

    assert result.type == "usage"
    assert result.usage_details["input_token_count"] == 300  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert result.usage_details["output_token_count"] == 150  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    # Raw representations should be combined
    assert isinstance(result.raw_representation, list)
    assert "raw1" in result.raw_representation
    assert "raw2" in result.raw_representation


def test_content_replace_usage_content():
    usage1 = Content.from_usage(
        {"input_token_count": 100, "output_token_count": 50},
        merge_mode="append",
    )
    usage2 = Content.from_usage(
        {"input_token_count": 20, "output_token_count": 10},
        merge_mode="replace",
    )

    result = usage1 + usage2

    assert result.usage_details == {"input_token_count": 20, "output_token_count": 10}
    assert result.merge_mode == "replace"


def test_response_usage_replace_snapshot() -> None:
    response = ChatResponse.from_updates([
        ChatResponseUpdate(contents=[Content.from_usage({"input_token_count": 100}, merge_mode="append")]),
        ChatResponseUpdate(contents=[Content.from_usage({"input_token_count": 20}, merge_mode="replace")]),
    ])

    assert response.usage_details == {"input_token_count": 20}


def test_cumulative_usage_projector_replace_and_append_mixed_stream() -> None:
    projector = _CumulativeUsageProjector()

    first = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 10}, merge_mode="replace"),
            ]
        )
    )
    projector.complete_inner_stream()

    replace = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 20}, merge_mode="replace"),
            ]
        )
    )
    append = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 3}, merge_mode="append"),
            ]
        )
    )

    assert first.contents[0].usage_details == {"input_token_count": 10}
    assert replace.contents[0].usage_details == {"input_token_count": 30}
    assert append.contents[0].merge_mode == "replace"
    assert append.contents[0].usage_details == {"input_token_count": 33}

    projector.complete_inner_stream()

    next_replace = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 7}, merge_mode="replace"),
            ]
        )
    )
    assert next_replace.contents[0].usage_details == {"input_token_count": 40}


def test_cumulative_usage_projector_append_then_replace_preserves_replace_snapshot() -> None:
    projector = _CumulativeUsageProjector()

    projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 10}, merge_mode="replace"),
            ]
        )
    )
    projector.complete_inner_stream()

    append = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 5}, merge_mode="append"),
            ]
        )
    )
    replace = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 20}, merge_mode="replace"),
            ]
        )
    )

    assert append.contents[0].merge_mode == "replace"
    assert append.contents[0].usage_details == {"input_token_count": 15}
    assert replace.contents[0].usage_details == {"input_token_count": 30}


def test_cumulative_usage_projector_append_only_completion_then_replace() -> None:
    projector = _CumulativeUsageProjector()

    append = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 5}, merge_mode="append"),
            ]
        )
    )
    assert append.contents[0].merge_mode == "append"
    assert append.contents[0].usage_details == {"input_token_count": 5}
    projector.complete_inner_stream()

    replace = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage({"input_token_count": 20}, merge_mode="replace"),
            ]
        )
    )
    assert replace.contents[0].usage_details == {"input_token_count": 25}


@pytest.mark.parametrize(
    ("first_total", "second_total", "second_merge_mode"),
    [(None, None, "append"), (None, 22, "append"), (11, None, "append"), (11, None, "replace")],
)
def test_cumulative_usage_projector_preserves_unreported_totals(
    first_total: int | None, second_total: int | None, second_merge_mode: Literal["append", "replace"]
) -> None:
    projector = _CumulativeUsageProjector()
    first = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage(
                    {"input_token_count": 10, "output_token_count": 1, "total_token_count": first_total},
                    merge_mode="append",
                ),
            ]
        )
    )
    projector.complete_inner_stream()

    second = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage(
                    {"input_token_count": 20, "output_token_count": 2, "total_token_count": second_total},
                    merge_mode=second_merge_mode,
                ),
            ]
        )
    )
    response = ChatResponse.from_updates([first, second])

    assert second.contents[0].merge_mode == "replace"
    assert response.usage_details is not None
    assert response.usage_details == {
        "input_token_count": 30,
        "output_token_count": 3,
        "total_token_count": None,
    }
    usage = {
        "input_token_count": response.usage_details.get("input_token_count"),
        "output_token_count": response.usage_details.get("output_token_count"),
        "total_token_count": response.usage_details.get("total_token_count"),
    }
    assert _tokens(usage) == 33


def test_cumulative_usage_projector_preserves_unknown_total_after_replace_append() -> None:
    projector = _CumulativeUsageProjector()
    first = projector.project(
        ChatResponseUpdate(
            contents=[Content.from_usage({"input_token_count": 10, "output_token_count": 1, "total_token_count": 11})]
        )
    )
    projector.complete_inner_stream()

    replacement = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage(
                    {"input_token_count": 20, "output_token_count": 2, "total_token_count": 22},
                    merge_mode="replace",
                ),
            ]
        )
    )
    append = projector.project(
        ChatResponseUpdate(
            contents=[
                Content.from_usage(
                    {"input_token_count": 1, "output_token_count": 1, "total_token_count": None},
                    merge_mode="append",
                ),
            ]
        )
    )
    response = ChatResponse.from_updates([first, replacement, append])

    assert replacement.contents[0].usage_details == {
        "input_token_count": 30,
        "output_token_count": 3,
        "total_token_count": 33,
    }
    assert append.contents[0].merge_mode == "replace"
    assert append.contents[0].usage_details == {
        "input_token_count": 31,
        "output_token_count": 4,
        "total_token_count": None,
    }
    assert response.usage_details == append.contents[0].usage_details
    assert response.usage_details is not None
    usage = {
        "input_token_count": response.usage_details.get("input_token_count"),
        "output_token_count": response.usage_details.get("output_token_count"),
        "total_token_count": response.usage_details.get("total_token_count"),
    }
    assert _tokens(usage) == 35


def test_response_metadata_merges_namespaces_with_incoming_values_winning() -> None:
    response = ChatResponse.from_updates([
        ChatResponseUpdate(
            contents=[Content.from_text("one")],
            additional_properties={"openai": {"item_id": "old", "left": 1}},
        ),
        ChatResponseUpdate(
            contents=[Content.from_text("two")],
            additional_properties={"openai": {"item_id": "new", "right": 2}},
        ),
    ])

    assert response.additional_properties["openai"] == {"item_id": "new", "left": 1, "right": 2}


def test_content_add_usage_content_with_none_raw_representation():
    """Test adding usage content when one has None raw_representation."""
    usage1 = Content(
        type="usage",
        usage_details={"input_token_count": 100},
        raw_representation=None,
    )
    usage2 = Content(
        type="usage",
        usage_details={"output_token_count": 50},
        raw_representation="raw2",
    )

    result = usage1 + usage2

    assert result.raw_representation == "raw2"


def test_content_add_usage_content_non_integer_values():
    """Test adding usage content with non-integer values."""
    usage1 = Content(
        type="usage",
        usage_details=cast(UsageDetails, {"model": "gpt-4", "count": 10}),
    )
    usage2 = Content(
        type="usage",
        usage_details=cast(UsageDetails, {"model": "gpt-3.5", "count": 20}),
    )

    result = usage1 + usage2

    # Non-integer "model" should take first non-None value
    assert result.usage_details is not None
    assert "model" not in result.usage_details  # type: ignore[operator]  # pyrefly: ignore[not-iterable]
    # Integer "count" should be summed
    assert result.usage_details["count"] == 30  # type: ignore[index, typeddict-item]  # pyrefly: ignore[unsupported-operation]


# endregion


# region Test Content.has_top_level_media_type


def test_content_has_top_level_media_type():
    """Test has_top_level_media_type returns correct boolean."""
    image = Content(type="uri", uri="https://example.com/image.png", media_type="image/png")

    assert image.has_top_level_media_type("image") is True
    assert image.has_top_level_media_type("IMAGE") is True  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]  # Case insensitive
    assert image.has_top_level_media_type("audio") is False


def test_content_has_top_level_media_type_no_slash():
    """Test has_top_level_media_type when media_type has no slash."""
    content = Content(type="data", media_type="text")

    assert content.has_top_level_media_type("text") is True


def test_content_has_top_level_media_type_raises_without_media_type():
    """Test has_top_level_media_type raises ContentError when no media_type."""
    content = Content(type="text", text="hello")

    with raises(ContentError, match="no media_type found"):
        content.has_top_level_media_type("text")


# endregion


# region Test Content.parse_arguments


def test_content_parse_arguments_none():
    """Test parse_arguments returns None when arguments is None."""
    content = Content(type="function_call", call_id="1", name="test", arguments=None)

    assert content.parse_arguments() is None


def test_content_parse_arguments_empty_string():
    """Test parse_arguments returns empty dict for empty string."""
    content = Content(type="function_call", call_id="1", name="test", arguments="")

    assert content.parse_arguments() == {}


def test_content_parse_arguments_valid_json():
    """Test parse_arguments parses valid JSON string."""
    content = Content(type="function_call", call_id="1", name="test", arguments='{"key": "value"}')

    result = content.parse_arguments()
    assert result == {"key": "value"}


def test_content_parse_arguments_non_dict_json():
    """Test parse_arguments wraps non-dict JSON in 'raw' key."""
    content = Content(type="function_call", call_id="1", name="test", arguments='"just a string"')

    result = content.parse_arguments()
    # The JSON is parsed, and if it's not a dict, wrapped in 'raw'
    assert result == {"raw": "just a string"}


def test_content_parse_arguments_invalid_json():
    """Test parse_arguments wraps invalid JSON in 'raw' key."""
    content = Content(type="function_call", call_id="1", name="test", arguments="not json at all")

    result = content.parse_arguments()
    assert result == {"raw": "not json at all"}


def test_content_parse_arguments_dict_passthrough():
    """Test parse_arguments passes through dict arguments."""
    args = {"key": "value", "num": 42}
    content = Content(type="function_call", call_id="1", name="test", arguments=args)

    result = content.parse_arguments()
    assert result == args


# endregion


# region Test _get_data_bytes_as_str


def test_get_data_bytes_as_str_non_data_uri():
    """Test _get_data_bytes_as_str returns None for non-data URIs."""
    content = Content(type="uri", uri="https://example.com/image.png")
    assert _get_data_bytes_as_str(content) is None


def test_get_data_bytes_as_str_no_base64():
    """Test _get_data_bytes_as_str raises for non-base64 data URI."""
    content = Content(type="uri", uri="data:text/plain,hello")
    with raises(ContentError, match="base64 encoding"):
        _get_data_bytes_as_str(content)


def test_get_data_bytes_as_str_valid():
    """Test _get_data_bytes_as_str extracts base64 data."""
    data = base64.b64encode(b"hello").decode()
    content = Content(type="uri", uri=f"data:text/plain;base64,{data}")
    result = _get_data_bytes_as_str(content)
    assert result == data


# endregion


# region Test _get_data_bytes


def test_get_data_bytes_decodes_base64():
    """Test _get_data_bytes decodes base64 data correctly."""
    original = b"hello world"
    data = base64.b64encode(original).decode()
    content = Content(type="uri", uri=f"data:text/plain;base64,{data}")

    result = _get_data_bytes(content)
    assert result == original


def test_get_data_bytes_invalid_base64():
    """Test _get_data_bytes raises for invalid base64."""
    content = Content(type="uri", uri="data:text/plain;base64,!!invalid!!")
    with raises(ContentError, match="Failed to decode"):
        _get_data_bytes(content)


# endregion


# region Test _parse_content_list


def test_parse_content_list_with_content_objects():
    """Test _parse_content_list passes through Content objects."""
    content = Content(type="text", text="hello")
    result = _parse_content_list([content])

    assert len(result) == 1
    assert result[0] is content


def test_parse_content_list_with_dicts():
    """Test _parse_content_list converts dicts to Content."""
    result = _parse_content_list([{"type": "text", "text": "hello"}])

    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "hello"


def test_parse_content_list_with_single_string():
    """Test _parse_content_list treats a bare string as one text item, not one per character."""
    result = _parse_content_list("hello")

    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "hello"


def test_parse_content_list_with_mixed_content_and_dict():
    """Test _parse_content_list handles a mix of Content objects and dicts."""
    content = Content(type="text", text="hello")
    # Pass a mix of Content object and dict
    result = _parse_content_list([content, {"type": "text", "text": "world"}])

    assert len(result) == 2
    assert result[0].text == "hello"
    assert result[1].text == "world"


# endregion


# region Test _validate_uri


def test_validate_uri_known_scheme():
    """Test _validate_uri accepts known URI schemes."""
    result = _validate_uri("https://example.com/file.txt", "text/plain")
    assert result.get("uri") == "https://example.com/file.txt"


def test_validate_uri_data_uri():
    """Test _validate_uri handles data URIs."""
    data = base64.b64encode(b"test").decode()
    uri = f"data:text/plain;base64,{data}"
    result = _validate_uri(uri, None)
    assert "uri" in result


# endregion


# region ResponseStream


async def _generate_updates(count: int = 5) -> AsyncIterable[ChatResponseUpdate]:
    """Helper to generate test updates."""
    for i in range(count):
        yield ChatResponseUpdate(contents=[Content.from_text(f"update_{i}")], role="assistant")


def _combine_updates(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
    """Helper finalizer that combines updates into a response."""
    return ChatResponse.from_updates(updates)


class TestResponseStreamBasicIteration:
    """Tests for basic ResponseStream iteration."""

    async def test_iterate_collects_updates(self) -> None:
        """Iterating through stream collects all updates."""
        stream = ResponseStream(_generate_updates(3), finalizer=_combine_updates)

        collected: list[str] = []
        async for update in stream:
            collected.append(update.text or "")

        assert collected == ["update_0", "update_1", "update_2"]
        assert len(stream.updates) == 3

    async def test_stream_consumed_after_iteration(self) -> None:
        """Stream is marked consumed after full iteration."""
        stream = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        async for _ in stream:
            pass

        assert stream._consumed is True

    async def test_get_final_response_after_iteration(self) -> None:
        """Can get final response after iterating."""
        stream = ResponseStream(_generate_updates(3), finalizer=_combine_updates)

        async for _ in stream:
            pass

        final = await stream.get_final_response()
        assert final.text == "update_0update_1update_2"

    async def test_get_final_response_without_iteration(self) -> None:
        """get_final_response auto-iterates if not consumed."""
        stream = ResponseStream(_generate_updates(3), finalizer=_combine_updates)

        final = await stream.get_final_response()

        assert final.text == "update_0update_1update_2"
        assert stream._consumed is True

    async def test_updates_property_returns_collected(self) -> None:
        """updates property returns collected updates."""
        stream = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        async for _ in stream:
            pass

        assert len(stream.updates) == 2
        assert stream.updates[0].text == "update_0"
        assert stream.updates[1].text == "update_1"

    async def test_pull_context_added_by_factory_applies_to_current_pull(self) -> None:
        """A pull context registered by the first factory wraps the same iterator pull."""
        events: list[str] = []

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            events.append("pull")
            yield ChatResponseUpdate(contents=[Content.from_text("update")], role="assistant")

        @contextlib.contextmanager
        def added_context() -> Any:
            events.append("added_enter")
            try:
                yield
            finally:
                events.append("added_exit")

        @contextlib.contextmanager
        def initial_context() -> Any:
            events.append("initial_enter")
            stream.with_pull_context_manager(added_context)
            try:
                yield
            finally:
                events.append("initial_exit")

        stream = ResponseStream(updates(), finalizer=_combine_updates).with_pull_context_manager(initial_context)

        await anext(stream)
        await stream.close()

        assert events == ["initial_enter", "added_enter", "pull", "added_exit", "initial_exit"]

    async def test_auto_finalize_on_iteration_completion(self) -> None:
        """Stream auto-finalizes when async iteration completes."""
        stream = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        async for _ in stream:
            pass

        assert stream._finalized is True
        assert stream._final_result is not None
        assert stream._final_result.text == "update_0update_1"

    async def test_auto_finalize_runs_result_hooks(self) -> None:
        """Result hooks run automatically when iteration completes."""
        hook_called = {"value": False}

        def tracking_hook(response: ChatResponse) -> ChatResponse:
            hook_called["value"] = True
            response.additional_properties["auto_finalized"] = True
            return response

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            result_hooks=[tracking_hook],  # ty: ignore[invalid-argument-type]
        )

        async for _ in stream:
            pass

        assert hook_called["value"] is True
        final = await stream.get_final_response()
        assert final.additional_properties["auto_finalized"] is True

    async def test_get_final_response_idempotent_after_auto_finalize(self) -> None:
        """get_final_response returns cached result after auto-finalization."""
        call_count = {"value": 0}

        def counting_finalizer(updates: list[ChatResponseUpdate]) -> ChatResponse:
            call_count["value"] += 1
            return _combine_updates(updates)

        stream = ResponseStream(_generate_updates(2), finalizer=counting_finalizer)  # type: ignore[arg-type, var-annotated]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        async for _ in stream:
            pass

        final1 = await stream.get_final_response()
        final2 = await stream.get_final_response()

        assert call_count["value"] == 1
        assert final1.text == final2.text


class TestResponseStreamTransformHooks:
    """Tests for transform hooks (per-update processing)."""

    async def test_transform_hook_called_for_each_update(self) -> None:
        """Transform hook is called for each update during iteration."""
        call_count = {"value": 0}

        def counting_hook(update: ChatResponseUpdate) -> None:
            call_count["value"] += 1

        stream = ResponseStream(
            _generate_updates(3),
            finalizer=_combine_updates,
            transform_hooks=[counting_hook],  # ty: ignore[invalid-argument-type]
        )

        await stream.get_final_response()

        assert call_count["value"] == 3

    async def test_transform_hook_can_modify_update(self) -> None:
        """Transform hook can modify the update."""

        def uppercase_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            return ChatResponseUpdate(
                contents=[Content.from_text((update.text or "").upper())],
                role=cast(Any, update.role),
            )

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            transform_hooks=[uppercase_hook],  # ty: ignore[invalid-argument-type]
        )

        collected: list[str] = []
        async for update in stream:
            collected.append(update.text or "")  # ty: ignore[missing-attribute]

        assert collected == ["UPDATE_0", "UPDATE_1"]

    async def test_multiple_transform_hooks_chained(self) -> None:
        """Multiple transform hooks are called in order."""
        order: list[str] = []

        def hook_a(update: ChatResponseUpdate) -> ChatResponseUpdate:
            order.append("a")
            return update

        def hook_b(update: ChatResponseUpdate) -> ChatResponseUpdate:
            order.append("b")
            return update

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            transform_hooks=[hook_a, hook_b],  # ty: ignore[invalid-argument-type]
        )

        async for _ in stream:
            pass

        assert order == ["a", "b", "a", "b"]

    async def test_transform_hook_returning_none_keeps_previous(self) -> None:
        """Transform hook returning None keeps the previous value."""

        def none_hook(update: ChatResponseUpdate) -> None:
            return None

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            transform_hooks=[none_hook],  # ty: ignore[invalid-argument-type]
        )

        collected: list[str] = []
        async for update in stream:
            collected.append(update.text or "")  # ty: ignore[missing-attribute]

        assert collected == ["update_0", "update_1"]

    async def test_with_transform_hook_fluent_api(self) -> None:
        """with_transform_hook adds hook via fluent API."""
        call_count = {"value": 0}

        def counting_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            call_count["value"] += 1
            return update

        stream = ResponseStream(_generate_updates(3), finalizer=_combine_updates).with_transform_hook(counting_hook)

        async for _ in stream:
            pass

        assert call_count["value"] == 3

    async def test_async_transform_hook(self) -> None:
        """Async transform hooks are awaited."""

        async def async_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            return ChatResponseUpdate(
                contents=[Content.from_text(f"async_{update.text}")],
                role=cast(Any, update.role),
            )

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            transform_hooks=[async_hook],  # ty: ignore[invalid-argument-type]
        )

        collected: list[str] = []
        async for update in stream:
            collected.append(update.text or "")  # ty: ignore[missing-attribute]

        assert collected == ["async_update_0", "async_update_1"]

    async def test_transform_added_while_async_transform_waits_applies_to_current_update(self) -> None:
        """A transform registered during an awaited transform applies before the current update is released."""
        transform_started = asyncio.Event()
        release_transform = asyncio.Event()

        async def waiting_transform(update: ChatResponseUpdate) -> ChatResponseUpdate:
            transform_started.set()
            await release_transform.wait()
            return update

        def uppercase_transform(update: ChatResponseUpdate) -> ChatResponseUpdate:
            return ChatResponseUpdate(
                contents=[Content.from_text((update.text or "").upper())],
                role=cast(Any, update.role),
            )

        stream = ResponseStream(_generate_updates(1), finalizer=_combine_updates).with_transform_hook(waiting_transform)
        pending_update = asyncio.create_task(anext(stream))

        await transform_started.wait()
        stream.with_transform_hook(uppercase_transform)
        release_transform.set()

        assert (await pending_update).text == "UPDATE_0"


class _FailingCloseIterator:
    def __init__(
        self,
        failure: BaseException | None,
        close_error: BaseException | None,
        *,
        close_waiting: asyncio.Event | None = None,
    ) -> None:
        self._failure = failure
        self._close_error = close_error
        self._close_waiting = close_waiting
        self._yielded = False
        self.close_calls = 0

    def __aiter__(self) -> AsyncIterator[str]:
        return self

    async def __anext__(self) -> str:
        if not self._yielded:
            self._yielded = True
            return "first"
        if self._failure is not None:
            raise self._failure
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.close_calls += 1
        if self._close_waiting is not None and self.close_calls == 1:
            self._close_waiting.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)
        if self._close_error is not None:
            raise self._close_error


class TestResponseStreamCleanupHooks:
    """Tests for cleanup hooks (after stream consumption, before finalizer)."""

    @pytest.mark.parametrize("wrapped", [False, True])
    @pytest.mark.parametrize("finalize_while_pulling", [False, True])
    async def test_failed_concurrent_close_allows_finalization(
        self, wrapped: bool, finalize_while_pulling: bool
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        events: list[str] = []

        async def updates() -> AsyncIterable[str]:
            try:
                started.set()
                await release.wait()
                yield "first"
                yield "second"
            finally:
                events.append("iterator")

        stream: ResponseStream[str, str] = ResponseStream(
            updates(), finalizer="".join, cleanup_hooks=[lambda: events.append("inner")]
        )
        if wrapped:
            stream = stream.map(str.upper, "".join).with_cleanup_hook(lambda: events.append("outer"))
        pull = asyncio.create_task(anext(stream))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            with pytest.raises(RuntimeError, match="already running"):
                await stream.close()
            assert events == []

            if finalize_while_pulling:
                with pytest.raises(RuntimeError, match="already running"):
                    await stream.get_final_response()
                assert not pull.done()
                assert events == []

            release.set()
            assert await asyncio.wait_for(pull, timeout=5) == ("FIRST" if wrapped else "first")
            expected = "FIRSTSECOND" if wrapped else "firstsecond"
            assert await stream.get_final_response() == expected
            assert await stream.get_final_response() == expected
            assert events == (["iterator", "inner", "outer"] if wrapped else ["iterator", "inner"])
        finally:
            release.set()
            if not pull.done():
                pull.cancel()
            await asyncio.gather(pull, return_exceptions=True)
            await stream.close()

    @pytest.mark.parametrize("error_type", [OSError, RuntimeError])
    async def test_terminal_close_error_does_not_replay_pending_updates(self, error_type: type[Exception]) -> None:
        events: list[str] = []
        failure = error_type("teardown failed")

        async def updates() -> AsyncIterable[str]:
            try:
                yield "input"
            finally:
                events.append("iterator")
                raise failure

        source: ResponseStream[str, str] = ResponseStream(updates(), finalizer="".join)
        stream = source.flat_map(lambda _: ["first", "second"], "".join)
        stream.with_transform_hook(lambda item: events.append(item))
        stream.with_cleanup_hook(lambda: events.append("cleanup"))

        assert await anext(stream) == "first"
        with pytest.raises(error_type) as exc_info:
            await stream.close()
        assert exc_info.value is failure
        assert events == ["first", "iterator", "cleanup"]

        assert await stream.get_final_response() == "first"
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        await stream.close()
        assert events == ["first", "iterator", "cleanup"]

    async def test_close_closes_iterator_and_runs_cleanup_once(self) -> None:
        """Closing a partially consumed stream releases its iterator and cleanup hooks."""
        events: list[str] = []

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            try:
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text("second")], role="assistant")
            finally:
                events.append("iterator")

        stream: ResponseStream[ChatResponseUpdate, Sequence[ChatResponseUpdate]] = ResponseStream(
            updates(), cleanup_hooks=[lambda: events.append("cleanup")]
        )
        await anext(stream)

        await stream.close()
        await stream.close()

        assert events == ["iterator", "cleanup"]

    async def test_close_closes_wrapped_stream(self) -> None:
        """Closing a wrapper releases the concrete inner stream."""
        events: list[str] = []

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            try:
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text("second")], role="assistant")
            finally:
                events.append("iterator")

        inner: ResponseStream[ChatResponseUpdate, Sequence[ChatResponseUpdate]] = ResponseStream(
            updates(), cleanup_hooks=[lambda: events.append("inner")]
        )
        outer = inner.map(lambda update: update, _combine_updates).with_cleanup_hook(lambda: events.append("outer"))
        await anext(outer)

        await outer.close()

        assert events == ["iterator", "inner", "outer"]

    async def test_async_with_break_closes_iterator(self) -> None:
        """Breaking out of `async with stream:` releases the iterator without a manual close."""
        events: list[str] = []

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            try:
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text("second")], role="assistant")
            finally:
                events.append("iterator")

        stream: ResponseStream[ChatResponseUpdate, Sequence[ChatResponseUpdate]] = ResponseStream(
            updates(), cleanup_hooks=[lambda: events.append("cleanup")]
        )

        async with stream:
            async for _ in stream:
                break

        assert events == ["iterator", "cleanup"]

    async def test_transform_hook_error_closes_iterator(self) -> None:
        """A hook that fails after a yielded update releases the suspended iterator."""
        events: list[str] = []

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            try:
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text("second")], role="assistant")
            finally:
                events.append("iterator")

        def failing_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            raise RuntimeError("hook blew up")

        stream: ResponseStream[ChatResponseUpdate, Sequence[ChatResponseUpdate]] = ResponseStream(
            updates(),
            transform_hooks=[failing_hook],  # ty: ignore[invalid-argument-type]
        )

        with pytest.raises(RuntimeError, match="hook blew up"):
            async for _ in stream:
                pass

        assert events == ["iterator"]

    async def test_cancellation_closes_iterator(self) -> None:
        """Cancelling the consumer mid-iteration releases the suspended iterator."""
        events: list[str] = []
        provider_suspended = asyncio.Event()

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            try:
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant")
                provider_suspended.set()
                await asyncio.sleep(60)
                yield ChatResponseUpdate(contents=[Content.from_text("second")], role="assistant")
            finally:
                events.append("iterator")

        stream: ResponseStream[ChatResponseUpdate, Sequence[ChatResponseUpdate]] = ResponseStream(
            updates(), cleanup_hooks=[lambda: events.append("cleanup")]
        )

        async def consume() -> None:
            async for _ in stream:
                pass

        task = asyncio.create_task(consume())
        await provider_suspended.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert events == ["iterator", "cleanup"]

    async def test_cancelled_error_from_hook_closes_iterator(self) -> None:
        """A hook raising CancelledError after a yielded update still closes the iterator."""
        events: list[str] = []

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            try:
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text("second")], role="assistant")
            finally:
                events.append("iterator")

        async def cancelling_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            raise asyncio.CancelledError

        stream: ResponseStream[ChatResponseUpdate, Sequence[ChatResponseUpdate]] = ResponseStream(
            updates(),
            transform_hooks=[cancelling_hook],  # ty: ignore[invalid-argument-type]
            cleanup_hooks=[lambda: events.append("cleanup")],
        )

        with pytest.raises(asyncio.CancelledError):
            async for _ in stream:
                pass

        # Error path runs cleanup before close() releases the iterator.
        assert events == ["cleanup", "iterator"]

    async def test_cancelled_error_from_map_transform_closes_inner_stream(self) -> None:
        """A cancelled async map transform releases the wrapped provider iterator."""
        events: list[str] = []

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            try:
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text("second")], role="assistant")
            finally:
                events.append("iterator")

        async def cancelling_transform(update: ChatResponseUpdate) -> ChatResponseUpdate:
            raise asyncio.CancelledError

        inner: ResponseStream[ChatResponseUpdate, Sequence[ChatResponseUpdate]] = ResponseStream(updates())
        outer = inner.map(cancelling_transform, _combine_updates)

        with pytest.raises(asyncio.CancelledError):
            async for _ in outer:
                pass

        assert events == ["iterator"]

    @pytest.mark.parametrize("buffered", [False, True])
    @pytest.mark.parametrize("failure", [RuntimeError("hook failed"), asyncio.CancelledError()])
    async def test_outer_stream_error_skips_after_run_with_agent_middleware(
        self, span_exporter: Any, failure: BaseException, buffered: bool
    ) -> None:
        """An error in a middleware-wrapped agent stream reaches the inner stream, so after_run does not fire."""

        class StreamingClient(FunctionInvocationLayer, BaseChatClient):
            def _inner_get_response(self, *, messages: Any, stream: bool, options: Any, **kwargs: Any) -> Any:
                async def updates() -> AsyncIterable[ChatResponseUpdate]:
                    for i in range(3):
                        yield ChatResponseUpdate(contents=[Content.from_text(f"part{i} ")], role="assistant")

                return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

        class RecordingProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__("recorder")
                self.after_run_calls = 0

            async def after_run(self, *, agent: Any, session: Any, context: Any, state: Any) -> None:
                self.after_run_calls += 1

        @agent_middleware
        async def passthrough(context: Any, call_next: Any) -> None:
            await call_next()

        def failing_hook(update: AgentResponseUpdate) -> AgentResponseUpdate:
            raise failure

        recorder = RecordingProvider()
        history = InMemoryHistoryProvider()
        agent = Agent(client=StreamingClient(), context_providers=[history, recorder], middleware=[passthrough])
        session = agent.create_session()

        stream = agent.run("hi", stream=True, session=session).with_transform_hook(failing_hook)
        if buffered:
            stream = stream.buffer_updates()
        with pytest.raises(type(failure)):
            async for _ in stream:
                pass

        assert recorder.after_run_calls == 0
        assert await history.get_messages(session.session_id, state=session.state.get(history.source_id, {})) == []

    async def test_cleanup_hook_called_after_iteration(self) -> None:
        """Cleanup hook is called after iteration completes."""
        cleanup_called = {"value": False}

        def cleanup_hook() -> None:
            cleanup_called["value"] = True

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            cleanup_hooks=[cleanup_hook],
        )

        async for _ in stream:
            pass

        assert cleanup_called["value"] is True

    async def test_cleanup_hook_called_only_once(self) -> None:
        """Cleanup hook is called only once even if get_final_response called."""
        call_count = {"value": 0}

        def cleanup_hook() -> None:
            call_count["value"] += 1

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            cleanup_hooks=[cleanup_hook],
        )

        async for _ in stream:
            pass
        await stream.get_final_response()

        assert call_count["value"] == 1

    async def test_multiple_cleanup_hooks(self) -> None:
        """Multiple cleanup hooks are called in order."""
        order: list[str] = []

        def hook_a() -> None:
            order.append("a")

        def hook_b() -> None:
            order.append("b")

        stream = ResponseStream(
            _generate_updates(1),
            finalizer=_combine_updates,
            cleanup_hooks=[hook_a, hook_b],
        )

        async for _ in stream:
            pass

        assert order == ["a", "b"]

    async def test_with_cleanup_hook_fluent_api(self) -> None:
        """with_cleanup_hook adds hook via fluent API."""
        cleanup_called = {"value": False}

        def cleanup_hook() -> None:
            cleanup_called["value"] = True

        stream = ResponseStream(_generate_updates(2), finalizer=_combine_updates).with_cleanup_hook(cleanup_hook)

        async for _ in stream:
            pass

        assert cleanup_called["value"] is True

    async def test_async_cleanup_hook(self) -> None:
        """Async cleanup hooks are awaited."""
        cleanup_called = {"value": False}

        async def async_cleanup() -> None:
            cleanup_called["value"] = True

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            cleanup_hooks=[async_cleanup],
        )

        async for _ in stream:
            pass

        assert cleanup_called["value"] is True

    async def test_transform_hook_raising_runs_cleanup(self) -> None:
        """Cleanup hook is called when a transform hook raises mid-stream."""
        cleanup_called = {"value": False}

        def cleanup_hook() -> None:
            cleanup_called["value"] = True

        def failing_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            raise RuntimeError("hook error")

        stream = ResponseStream(
            _generate_updates(1),
            finalizer=_combine_updates,
            transform_hooks=[failing_hook],  # type: ignore[arg-type]
            cleanup_hooks=[cleanup_hook],
        )

        with pytest.raises(RuntimeError, match="hook error"):
            async for _ in stream:
                pass

        assert cleanup_called["value"] is True

    async def test_mapper_raising_runs_cleanup(self) -> None:
        """Cleanup hook on a mapped stream is called when the mapper raises mid-stream."""
        cleanup_called = {"value": False}

        def cleanup_hook() -> None:
            cleanup_called["value"] = True

        def failing_mapper(update: ChatResponseUpdate) -> ChatResponseUpdate:
            raise ValueError("mapper error")

        inner = ResponseStream(_generate_updates(1), finalizer=_combine_updates)
        outer = inner.map(failing_mapper, _combine_updates).with_cleanup_hook(cleanup_hook)

        with pytest.raises(ValueError, match="mapper error"):
            async for _ in outer:
                pass

        assert cleanup_called["value"] is True

    @pytest.mark.parametrize("stream_updates", [True, False], ids=["live", "buffered"])
    @pytest.mark.parametrize("cleanup_kind", ["iterator", "hook"])
    @pytest.mark.parametrize("failure_kind", ["runtime", "cancelled"])
    async def test_primary_error_survives_cleanup_failure(
        self,
        stream_updates: bool,
        cleanup_kind: Literal["iterator", "hook"],
        failure_kind: Literal["runtime", "cancelled"],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        failure = RuntimeError("operation failed") if failure_kind == "runtime" else asyncio.CancelledError("cancelled")
        cleanup_error = OSError("cleanup failed")
        source = _FailingCloseIterator(failure, cleanup_error if cleanup_kind == "iterator" else None)
        cleanup_calls = 0

        async def cleanup() -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1
            await asyncio.sleep(0)
            if cleanup_kind == "hook":
                raise cleanup_error

        stream: ResponseStream[str, str] = ResponseStream(
            source,
            finalizer=lambda values: "".join(values),
            cleanup_hooks=[cleanup],
            stream_updates=stream_updates,
        )
        with pytest.raises(type(failure)) as error:
            async for _ in stream:
                pass

        assert error.value is failure
        assert source.close_calls >= 1
        assert cleanup_calls == 1
        assert any(record.exc_info is not None for record in caplog.records)
        if not stream_updates:
            close_calls = source.close_calls
            with pytest.raises(type(failure)) as repeated_error:
                await anext(stream)
            assert repeated_error.value is failure
            assert source.close_calls == close_calls
            assert cleanup_calls == 1

    @pytest.mark.parametrize("failure_kind", ["runtime", "cancelled"])
    async def test_context_body_error_survives_close_failure(
        self, failure_kind: Literal["runtime", "cancelled"]
    ) -> None:
        failure = RuntimeError("body failed") if failure_kind == "runtime" else asyncio.CancelledError("body cancelled")
        source = _FailingCloseIterator(None, OSError("close failed"))
        stream: ResponseStream[str, str] = ResponseStream(source, finalizer=lambda values: "".join(values))

        with pytest.raises(type(failure)) as error:
            async with stream:
                assert await anext(stream) == "first"
                raise failure

        assert error.value is failure
        assert source.close_calls == 1

    @pytest.mark.parametrize("release_kind", ["close", "context", "complete", "buffered_complete"])
    @pytest.mark.parametrize("cleanup_kind", ["iterator", "hook"])
    async def test_cleanup_failure_without_body_error_is_reported(
        self,
        release_kind: Literal["close", "context", "complete", "buffered_complete"],
        cleanup_kind: Literal["iterator", "hook"],
    ) -> None:
        cleanup_error = OSError("cleanup failed")
        source = _FailingCloseIterator(None, cleanup_error if cleanup_kind == "iterator" else None)
        cleanup_calls = 0

        async def cleanup() -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1
            if cleanup_kind == "hook":
                raise cleanup_error

        stream: ResponseStream[str, str] = ResponseStream(
            source,
            finalizer=lambda values: "".join(values),
            cleanup_hooks=[cleanup],
            stream_updates=release_kind != "buffered_complete",
        )
        with pytest.raises(OSError) as error:
            if release_kind == "close":
                await anext(stream)
                await stream.close()
            else:
                async with stream:
                    if release_kind == "context":
                        await anext(stream)
                    else:
                        async for _ in stream:
                            pass

        assert error.value is cleanup_error
        assert source.close_calls >= 1
        assert cleanup_calls == 1

    @pytest.mark.parametrize("stream_updates", [True, False], ids=["live", "buffered"])
    async def test_finalizer_error_survives_close_failure(self, stream_updates: bool) -> None:
        failure = ValueError("finalizer failed")
        source = _FailingCloseIterator(None, OSError("close failed"))

        def finalize(values: Sequence[str]) -> str:
            raise failure

        stream: ResponseStream[str, str] = ResponseStream(source, finalizer=finalize, stream_updates=stream_updates)
        with pytest.raises(ValueError) as error:
            async with stream:
                async for _ in stream:
                    pass

        assert error.value is failure
        assert source.close_calls >= 1

    @pytest.mark.parametrize("stream_updates", [True, False], ids=["live", "buffered"])
    @pytest.mark.parametrize("cleanup_fails", [False, True], ids=["cleanup-success", "cleanup-failure"])
    async def test_new_cancellation_during_error_cleanup_propagates(
        self, stream_updates: bool, cleanup_fails: bool
    ) -> None:
        cleanup_waiting = asyncio.Event()
        source = _FailingCloseIterator(RuntimeError("operation failed"), None, close_waiting=cleanup_waiting)
        cleanup_calls = 0

        def cleanup() -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1
            if cleanup_fails:
                raise OSError("cleanup hook failed")

        stream: ResponseStream[str, str] = ResponseStream(
            source,
            finalizer=lambda values: "".join(values),
            cleanup_hooks=[cleanup],
            stream_updates=stream_updates,
        )
        if stream_updates:
            await anext(stream)
        task = asyncio.create_task(anext(stream))
        try:
            await asyncio.wait_for(cleanup_waiting.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled()
            assert cleanup_calls == 1
            if not stream_updates:
                close_calls = source.close_calls
                with pytest.raises(asyncio.CancelledError):
                    await anext(stream)
                assert source.close_calls == close_calls
                assert cleanup_calls == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.parametrize("failure_kind", ["runtime", "cancelled"])
    async def test_iterator_close_error_survives_cleanup_hook_failure(
        self, failure_kind: Literal["runtime", "cancelled"]
    ) -> None:
        failure = OSError("iterator close failed") if failure_kind == "runtime" else asyncio.CancelledError("cancelled")
        source = _FailingCloseIterator(None, failure)
        cleanup_calls = 0

        def cleanup() -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1
            raise ValueError("cleanup hook failed")

        stream: ResponseStream[str, str] = ResponseStream(
            source, finalizer=lambda values: "".join(values), cleanup_hooks=[cleanup]
        )
        await anext(stream)
        with pytest.raises(type(failure)) as error:
            await stream.close()

        assert error.value is failure
        assert source.close_calls == 1
        assert cleanup_calls == 1

    async def test_buffered_error_hook_failure_does_not_skip_cleanup(self) -> None:
        failure = ValueError("release failed")
        source = _FailingCloseIterator(None, OSError("close failed"))

        def fail_release() -> None:
            raise failure

        def fail_error_hook(error: BaseException) -> None:
            assert error is failure
            raise RuntimeError("error hook failed")

        stream: ResponseStream[str, str] = ResponseStream(
            source, finalizer=lambda values: "".join(values), stream_updates=False
        )
        stream._with_release_hook(fail_release)._with_release_error_hook(fail_error_hook)

        with pytest.raises(ValueError) as error:
            await anext(stream)

        assert error.value is failure
        assert source.close_calls == 1
        assert stream.updates == []


class TestResponseStreamResultHooks:
    """Tests for result hooks (after finalizer)."""

    async def test_result_hook_called_after_finalizer(self) -> None:
        """Result hook is called after finalizer produces result."""

        def add_metadata(response: ChatResponse) -> ChatResponse:
            response.additional_properties["processed"] = True
            return response

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            result_hooks=[add_metadata],  # ty: ignore[invalid-argument-type]
        )

        final = await stream.get_final_response()

        assert final.additional_properties["processed"] is True  # ty: ignore[missing-attribute]

    async def test_result_hook_can_transform_result(self) -> None:
        """Result hook can transform the final result."""

        def wrap_text(response: ChatResponse) -> ChatResponse:
            return ChatResponse(messages=Message("assistant", [f"[{response.text}]"]))

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            result_hooks=[wrap_text],  # ty: ignore[invalid-argument-type]
        )

        final = await stream.get_final_response()

        assert final.text == "[update_0update_1]"  # ty: ignore[missing-attribute]

    async def test_multiple_result_hooks_chained(self) -> None:
        """Multiple result hooks are called in order."""

        def add_prefix(response: ChatResponse) -> ChatResponse:
            return ChatResponse(messages=Message("assistant", [f"prefix_{response.text}"]))

        def add_suffix(response: ChatResponse) -> ChatResponse:
            return ChatResponse(messages=Message("assistant", [f"{response.text}_suffix"]))

        stream = ResponseStream(
            _generate_updates(1),
            finalizer=_combine_updates,
            result_hooks=[add_prefix, add_suffix],  # ty: ignore[invalid-argument-type]
        )

        final = await stream.get_final_response()

        assert final.text == "prefix_update_0_suffix"  # ty: ignore[missing-attribute]

    async def test_result_hook_returning_none_keeps_previous(self) -> None:
        """Result hook returning None keeps the previous value."""
        hook_called = {"value": False}

        def none_hook(response: ChatResponse) -> None:
            hook_called["value"] = True
            return

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            result_hooks=[none_hook],  # ty: ignore[invalid-argument-type]
        )

        final = await stream.get_final_response()

        assert hook_called["value"] is True
        assert final.text == "update_0update_1"

    async def test_with_result_hook_fluent_api(self) -> None:
        """with_result_hook adds hook via fluent API."""

        def add_metadata(response: ChatResponse) -> ChatResponse:
            response.additional_properties["via_fluent"] = True
            return response

        stream = ResponseStream(_generate_updates(2), finalizer=_combine_updates).with_result_hook(add_metadata)

        final = await stream.get_final_response()

        assert final.additional_properties["via_fluent"] is True

    async def test_async_result_hook(self) -> None:
        """Async result hooks are awaited."""

        async def async_hook(response: ChatResponse) -> ChatResponse:
            return ChatResponse(messages=Message("assistant", [f"async_{response.text}"]))

        stream = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            result_hooks=[async_hook],  # ty: ignore[invalid-argument-type]
        )

        final = await stream.get_final_response()

        assert final.text == "async_update_0update_1"  # ty: ignore[missing-attribute]


class TestResponseStreamGatesAndBuffering:
    """Tests for blocking gates and buffered update release."""

    def test_constructor_rejects_conflicting_or_invalid_pipeline_configuration(self) -> None:
        """Constructor aliases and gate phases fail explicitly when ambiguous."""

        async def updates() -> AsyncIterable[str]:
            yield "a"

        with pytest.raises(ValueError, match="transform_hooks and update_transforms"):
            ResponseStream(
                updates(),
                transform_hooks=[str.upper],
                update_transforms=[str.lower],
            )
        with pytest.raises(ValueError, match="result_hooks and result_transforms"):
            ResponseStream(
                updates(),
                result_hooks=[lambda value: value],
                result_transforms=[lambda value: value],
            )
        with pytest.raises(ValueError, match="result_to_updates"):
            ResponseStream(updates(), result_to_updates=list)
        with pytest.raises(ValueError, match="Unknown update_gates"):
            ResponseStream(
                updates(),
                update_gates=cast(Any, {"invalid": []}),
            )

    async def test_constructor_runs_multiple_gates_around_transforms(self) -> None:
        """Constructor configuration preserves phase and registration order."""
        order: list[str] = []

        async def updates() -> AsyncIterable[str]:
            yield "a"

        def update_gate(name: str) -> Callable[[str], None]:
            def gate(value: str) -> None:
                order.append(f"{name}({value})")

            return gate

        def result_gate(name: str) -> Callable[[str], None]:
            def gate(value: str) -> None:
                order.append(f"{name}({value})")

            return gate

        def update_transform(value: str) -> str:
            order.append(f"update_transform({value})")
            return value + "!"

        def finalizer(values: Sequence[str]) -> str:
            order.append("finalizer")
            return "".join(values)

        def result_transform(value: str) -> str:
            order.append(f"result_transform({value})")
            return value + "?"

        stream = ResponseStream[str, str](
            updates(),
            finalizer=finalizer,
            update_gates=cast(
                Any,
                {
                    "before_transform": [update_gate("update_before_1"), update_gate("update_before_2")],
                    "after_transform": [update_gate("update_after")],
                },
            ),
            result_gates=cast(
                Any,
                {
                    "before_transform": [result_gate("result_before")],
                    "after_transform": [result_gate("result_after")],
                },
            ),
            update_transforms=[update_transform],
            result_transforms=[result_transform],
        )

        assert [update async for update in stream] == ["a!"]
        assert await stream.get_final_response() == "a?"
        assert order == [
            "update_before_1(a)",
            "update_before_2(a)",
            "update_transform(a)",
            "update_after(a!)",
            "finalizer",
            "result_before(a)",
            "result_transform(a)",
            "result_after(a?)",
        ]

    async def test_gate_returning_content_is_rejected(self) -> None:
        """Gates block by raising and cannot replace content."""

        async def updates() -> AsyncIterable[str]:
            yield "a"

        stream: ResponseStream[str, Sequence[str]] = ResponseStream(
            updates(),
            update_gates=cast(Any, {"before_transform": [lambda value: value]}),
        )

        with pytest.raises(TypeError, match="must return None or raise"):
            await anext(stream)
        assert stream.updates == []

    async def test_async_update_and_result_gates_are_awaited(self) -> None:
        """Async gates run at both content levels."""
        seen: list[str] = []

        async def updates() -> AsyncIterable[str]:
            yield "a"

        async def update_gate(value: str) -> None:
            await asyncio.sleep(0)
            seen.append(f"update:{value}")

        async def result_gate(value: str) -> None:
            await asyncio.sleep(0)
            seen.append(f"result:{value}")

        stream = (
            ResponseStream[str, str](updates(), finalizer=lambda values: "".join(values))
            .with_update_gate(update_gate)
            .with_result_gate(result_gate)
        )

        assert [update async for update in stream] == ["a"]
        assert await stream.get_final_response() == "a"
        assert seen == ["update:a", "result:a"]

    async def test_live_after_update_gate_does_not_expose_blocked_update(self) -> None:
        """An update rejected after transformation is not reported as released."""

        async def updates() -> AsyncIterable[str]:
            yield "a"

        def block(_: str) -> None:
            raise ValueError("blocked update")

        stream: ResponseStream[str, Sequence[str]] = ResponseStream(
            updates(),
            update_transforms=[str.upper],
            update_gates=cast(Any, {"after_transform": [block]}),
        )

        with pytest.raises(ValueError, match="blocked update"):
            await anext(stream)
        assert stream.updates == []

    async def test_buffered_after_update_gate_failure_releases_and_exposes_nothing(self) -> None:
        """Buffered update gates validate every release update before any becomes visible."""
        cleanup_calls = 0

        async def updates() -> AsyncIterable[str]:
            yield "a"
            yield "b"

        def block_second(value: str) -> None:
            if value == "B":
                raise ValueError("blocked update")

        def cleanup() -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1

        stream: ResponseStream[str, str] = ResponseStream(
            updates(),
            finalizer=lambda values: "".join(values),
            update_transforms=[str.upper],
            update_gates=cast(Any, {"after_transform": [block_second]}),
            cleanup_hooks=[cleanup],
            stream_updates=False,
        )

        released: list[str] = []
        with pytest.raises(ValueError, match="blocked update"):
            async for update in stream:
                released.append(update)

        assert released == []
        assert stream.updates == []
        assert cleanup_calls == 1

    async def test_buffered_result_replacement_rederives_release_updates(self) -> None:
        """A buffered result replacement becomes the authoritative released representation."""
        seen_before: list[str] = []
        seen_after: list[str] = []
        gated_updates: list[str] = []

        async def updates() -> AsyncIterable[str]:
            yield "a"
            yield "b"

        def result_to_updates(value: str) -> Sequence[str]:
            return list(value)

        stream: ResponseStream[str, str] = ResponseStream(
            updates(),
            finalizer=lambda values: "".join(values),
            update_gates=cast(Any, {"after_transform": [lambda value: gated_updates.append(value)]}),
            update_transforms=[lambda value: value + "!"],
            result_gates=cast(
                Any,
                {
                    "before_transform": [lambda value: seen_before.append(value)],
                    "after_transform": [lambda value: seen_after.append(value)],
                },
            ),
            result_transforms=[lambda _: "XY"],
            stream_updates=False,
            result_to_updates=result_to_updates,
        )

        assert [update async for update in stream] == ["X", "Y"]
        assert await stream.get_final_response() == "XY"
        assert stream.updates == ["X", "Y"]
        assert seen_before == ["ab"]
        assert seen_after == ["XY"]
        assert gated_updates == ["a!", "b!", "X", "Y"]

    async def test_buffered_converter_preserves_unchanged_updates(self) -> None:
        """A configured converter is not used when no transform replaces content."""
        converter_calls = 0
        original = ChatResponseUpdate(
            contents=[Content.from_text("a")],
            role="assistant",
            continuation_token={},
            additional_properties={"provider": "metadata"},
        )

        async def updates() -> AsyncIterable[ChatResponseUpdate]:
            yield original

        def result_to_updates(_: ChatResponse) -> Sequence[ChatResponseUpdate]:
            nonlocal converter_calls
            converter_calls += 1
            return [ChatResponseUpdate(contents=[Content.from_text("rebuilt")], role="assistant")]

        stream = ResponseStream(
            updates(),
            finalizer=ChatResponse.from_updates,
            stream_updates=False,
            result_to_updates=result_to_updates,
        )

        released = [update async for update in stream]
        assert released == [original]
        assert released[0] is original
        assert released[0].continuation_token == {}
        assert released[0].additional_properties == {"provider": "metadata"}
        assert converter_calls == 0

    async def test_buffered_result_replacement_requires_result_to_updates(self) -> None:
        """Buffered replacement cannot silently replay stale updates."""

        async def updates() -> AsyncIterable[str]:
            yield "a"

        stream: ResponseStream[str, str] = ResponseStream(
            updates(),
            finalizer=lambda values: "".join(values),
            result_transforms=[lambda _: "replacement"],
            stream_updates=False,
        )

        with pytest.raises(RuntimeError, match="result_to_updates"):
            await anext(stream)
        assert stream.updates == []

    async def test_buffered_result_gate_failure_runs_cleanup_and_releases_nothing(self) -> None:
        """Result gates remain fail-closed after source cleanup."""
        cleanup_calls = 0

        async def updates() -> AsyncIterable[str]:
            yield "a"

        def block(_: str) -> None:
            raise ValueError("blocked result")

        def cleanup() -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1

        stream: ResponseStream[str, str] = ResponseStream(
            updates(),
            finalizer=lambda values: "".join(values),
            result_gates=cast(Any, {"after_transform": [block]}),
            cleanup_hooks=[cleanup],
            stream_updates=False,
        )

        with pytest.raises(ValueError, match="blocked result"):
            await stream.get_final_response()
        assert stream.updates == []
        assert cleanup_calls == 1

    async def test_buffered_cancellation_is_terminal(self) -> None:
        """Cancellation closes the source, runs cleanup once, and cannot be retried."""
        source_waiting = asyncio.Event()
        source_closed = False
        cleanup_calls = 0

        async def updates() -> AsyncIterable[str]:
            nonlocal source_closed
            try:
                yield "a"
                source_waiting.set()
                await asyncio.Event().wait()
            finally:
                source_closed = True

        def cleanup() -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1

        stream: ResponseStream[str, str] = ResponseStream(
            updates(),
            finalizer=lambda values: "".join(values),
            cleanup_hooks=[cleanup],
            stream_updates=False,
        )

        pull = asyncio.create_task(anext(stream))
        await source_waiting.wait()
        pull.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pull

        assert stream._buffered_candidate_updates == ["a"]
        assert stream.updates == []
        assert source_closed is True
        assert cleanup_calls == 1
        with pytest.raises(asyncio.CancelledError):
            await anext(stream)

    async def test_live_result_replacement_does_not_rewrite_emitted_updates(self) -> None:
        """Live streaming retains already-emitted updates while replacing the final result."""

        async def updates() -> AsyncIterable[str]:
            yield "a"
            yield "b"

        stream: ResponseStream[str, str] = ResponseStream(
            updates(),
            finalizer=lambda values: "".join(values),
            result_transforms=[lambda _: "XY"],
        )

        assert [update async for update in stream] == ["a", "b"]
        assert await stream.get_final_response() == "XY"
        assert stream.updates == ["a", "b"]

    async def test_buffering_helpers_freeze_content_configuration_on_first_pull(self) -> None:
        """Fluent helpers configure an existing stream until buffered consumption starts."""

        async def updates() -> AsyncIterable[str]:
            yield "a"

        stream: ResponseStream[str, str] = (
            ResponseStream(updates(), finalizer=lambda values: "".join(values))
            .with_update_gate(lambda _: None, phase="before_transform")
            .with_update_transform(str.upper)
            .with_result_gate(lambda _: None)
            .buffer_updates()
        )

        assert await anext(stream) == "A"
        with pytest.raises(RuntimeError, match="sealed"):
            stream.with_result_transform(lambda value: value)
        with pytest.raises(RuntimeError, match="consumption has started"):
            stream.with_update_gate(lambda _: None)

    async def test_ordinary_stream_still_allows_late_transform_hooks(self) -> None:
        """Streams without gates or buffering retain their established late-hook behavior."""

        async def updates() -> AsyncIterable[str]:
            yield "a"
            yield "b"

        stream: ResponseStream[str, Sequence[str]] = ResponseStream(updates())

        assert await anext(stream) == "a"
        stream.with_transform_hook(str.upper)
        assert await anext(stream) == "B"

    async def test_buffered_map_preserves_inner_result_hooks(self) -> None:
        """Buffered mapped streams still finalize their inner stream exactly once."""
        inner_result_calls = 0

        def inner_result_hook(response: ChatResponse) -> ChatResponse:
            nonlocal inner_result_calls
            inner_result_calls += 1
            return response

        inner = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            result_hooks=[inner_result_hook],
        )
        outer = inner.map(lambda update: update, _combine_updates).buffer_updates()

        assert [update.text async for update in outer] == ["update_0", "update_1"]
        assert (await outer.get_final_response()).text == "update_0update_1"
        assert inner_result_calls == 1

    async def test_buffered_flat_map_replays_every_outer_update(self) -> None:
        """Buffered flat-map streams retain zero-to-many outer update behavior."""
        inner = ResponseStream(_generate_updates(2), finalizer=_combine_updates)
        outer = inner.flat_map(lambda update: [update, update], _combine_updates).buffer_updates()

        assert [update.text async for update in outer] == [
            "update_0",
            "update_0",
            "update_1",
            "update_1",
        ]
        assert (await outer.get_final_response()).text == "update_0update_0update_1update_1"

    async def test_buffered_from_awaitable_resolves_source_once(self) -> None:
        """Buffered wrappers do not await an inner stream factory more than once."""
        resolutions = 0

        async def create_stream() -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            nonlocal resolutions
            resolutions += 1
            return ResponseStream(_generate_updates(1), finalizer=_combine_updates)

        stream = ResponseStream.from_awaitable(create_stream()).buffer_updates()

        assert (await stream.get_final_response()).text == "update_0"
        assert resolutions == 1


class TestResponseStreamFinalizer:
    """Tests for the finalizer."""

    async def test_finalizer_receives_all_updates(self) -> None:
        """Finalizer receives all collected updates."""
        received_updates: list[ChatResponseUpdate] = []

        def capturing_finalizer(updates: list[ChatResponseUpdate]) -> ChatResponse:
            received_updates.extend(updates)
            return ChatResponse(messages=Message("assistant", ["done"]))

        stream = ResponseStream(_generate_updates(3), finalizer=capturing_finalizer)  # type: ignore[arg-type, var-annotated]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        await stream.get_final_response()

        assert len(received_updates) == 3
        assert received_updates[0].text == "update_0"
        assert received_updates[2].text == "update_2"

    async def test_no_finalizer_returns_updates(self) -> None:
        """get_final_response returns collected updates if no finalizer configured."""
        stream: ResponseStream[ChatResponseUpdate, Sequence[ChatResponseUpdate]] = ResponseStream(_generate_updates(2))

        final = await stream.get_final_response()

        assert len(final) == 2
        assert final[0].text == "update_0"
        assert final[1].text == "update_1"

    async def test_async_finalizer(self) -> None:
        """Async finalizer is awaited."""

        async def async_finalizer(updates: list[ChatResponseUpdate]) -> ChatResponse:
            text = "".join(u.text or "" for u in updates)
            return ChatResponse(messages=Message("assistant", [f"async_{text}"]))

        stream = ResponseStream(_generate_updates(2), finalizer=async_finalizer)  # type: ignore[arg-type, var-annotated]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        final = await stream.get_final_response()

        assert final.text == "async_update_0update_1"  # ty: ignore[missing-attribute]

    async def test_finalized_only_once(self) -> None:
        """Finalizer is only called once even with multiple get_final_response calls."""
        call_count = {"value": 0}

        def counting_finalizer(updates: list[ChatResponseUpdate]) -> ChatResponse:
            call_count["value"] += 1
            return ChatResponse(messages=Message("assistant", ["done"]))

        stream = ResponseStream(_generate_updates(2), finalizer=counting_finalizer)  # type: ignore[arg-type, var-annotated]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        await stream.get_final_response()
        await stream.get_final_response()

        assert call_count["value"] == 1


class TestResponseStreamMapAndWithFinalizer:
    """Tests for ResponseStream.map() and .with_finalizer() functionality."""

    async def test_map_delegates_iteration(self) -> None:
        """Mapped stream delegates iteration to inner stream."""
        inner = ResponseStream(_generate_updates(3), finalizer=_combine_updates)

        outer = inner.map(lambda u: u, _combine_updates)

        collected: list[str] = []
        async for update in outer:
            collected.append(update.text or "")

        assert collected == ["update_0", "update_1", "update_2"]
        assert inner._consumed is True

    async def test_map_transforms_updates(self) -> None:
        """map() transforms each update."""
        inner = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        def add_prefix(update: ChatResponseUpdate) -> ChatResponseUpdate:
            return ChatResponseUpdate(
                contents=[Content.from_text(f"mapped_{update.text}")],
                role=cast(Any, update.role),
            )

        outer = inner.map(add_prefix, _combine_updates)

        collected: list[str] = []
        async for update in outer:
            collected.append(update.text or "")

        assert collected == ["mapped_update_0", "mapped_update_1"]

    async def test_map_requires_finalizer(self) -> None:
        """map() requires a finalizer since inner's won't work with new type."""
        inner = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        # map() now requires a finalizer parameter
        outer = inner.map(lambda u: u, _combine_updates)

        final = await outer.get_final_response()
        assert final.text == "update_0update_1"

    async def test_map_calls_inner_result_hooks(self) -> None:
        """map() calls inner's result hooks when get_final_response() is called."""
        inner_result_hook_called = {"value": False}

        def inner_result_hook(response: ChatResponse) -> ChatResponse:
            inner_result_hook_called["value"] = True
            return ChatResponse(messages=Message("assistant", [f"hooked_{response.text}"]))

        inner = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            result_hooks=[inner_result_hook],  # ty: ignore[invalid-argument-type]
        )
        outer = inner.map(lambda u: u, _combine_updates)

        await outer.get_final_response()

        # Inner's result_hooks ARE called when get_final_response() is invoked
        assert inner_result_hook_called["value"] is True

    async def test_with_finalizer_calls_inner_finalizer(self) -> None:
        """with_finalizer() still calls inner's finalizer first."""
        inner_finalizer_called = {"value": False}

        def inner_finalizer(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
            inner_finalizer_called["value"] = True
            return ChatResponse(messages=Message("assistant", ["inner_result"]))

        inner = ResponseStream(
            _generate_updates(2),
            finalizer=inner_finalizer,
        )
        outer = inner.with_finalizer(_combine_updates)

        final = await outer.get_final_response()

        # Inner's finalizer IS called first
        assert inner_finalizer_called["value"] is True
        # But the outer result is from outer's finalizer (working on outer's updates)
        assert final.text == "update_0update_1"

    async def test_with_finalizer_plus_result_hooks(self) -> None:
        """with_finalizer() works with result hooks."""
        inner = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        def outer_hook(response: ChatResponse) -> ChatResponse:
            return ChatResponse(messages=Message("assistant", [f"outer_{response.text}"]))

        outer = inner.with_finalizer(_combine_updates).with_result_hook(outer_hook)

        final = await outer.get_final_response()

        assert final.text == "outer_update_0update_1"

    async def test_map_with_finalizer(self) -> None:
        """map() takes a finalizer and transforms updates."""
        inner = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        def add_prefix(update: ChatResponseUpdate) -> ChatResponseUpdate:
            return ChatResponseUpdate(
                contents=[Content.from_text(f"mapped_{update.text}")],
                role=cast(Any, update.role),
            )

        outer = inner.map(add_prefix, _combine_updates)

        collected: list[str] = []
        async for update in outer:
            collected.append(update.text or "")

        assert collected == ["mapped_update_0", "mapped_update_1"]

        final = await outer.get_final_response()
        assert final.text == "mapped_update_0mapped_update_1"

    async def test_flat_map_expands_updates(self) -> None:
        """flat_map() can transform one update into many updates."""
        inner = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        def expand(update: ChatResponseUpdate) -> list[ChatResponseUpdate]:
            return [
                ChatResponseUpdate(contents=[Content.from_text(update.text)], role=cast(Any, update.role)),
                ChatResponseUpdate(contents=[Content.from_text(f"{update.text}_extra")], role=cast(Any, update.role)),
            ]

        outer = inner.flat_map(expand, _combine_updates)

        collected: list[str] = []
        async for update in outer:
            collected.append(update.text or "")

        assert collected == ["update_0", "update_0_extra", "update_1", "update_1_extra"]

        final = await outer.get_final_response()
        assert final.text == "update_0update_0_extraupdate_1update_1_extra"

    async def test_flat_map_skips_empty_mappings(self) -> None:
        """flat_map() supports zero-output transforms."""
        inner = ResponseStream(_generate_updates(3), finalizer=_combine_updates)

        def keep_odd(update: ChatResponseUpdate) -> list[ChatResponseUpdate]:
            return [update] if update.text == "update_1" else []

        outer = inner.flat_map(keep_odd, _combine_updates)

        collected = [update.text async for update in outer]
        assert collected == ["update_1"]

        final = await outer.get_final_response()
        assert final.text == "update_1"

    async def test_flat_map_calls_inner_result_hooks(self) -> None:
        """flat_map() preserves inner result hooks."""
        inner_result_hook_called = {"value": False}

        def inner_result_hook(response: ChatResponse) -> ChatResponse:
            inner_result_hook_called["value"] = True
            return response

        inner = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            result_hooks=[inner_result_hook],  # ty: ignore[invalid-argument-type]
        )
        outer = inner.flat_map(lambda u: [u], _combine_updates)

        await outer.get_final_response()

        assert inner_result_hook_called["value"] is True

    async def test_outer_transform_hooks_independent(self) -> None:
        """Outer stream has its own independent transform hooks."""
        inner_hook_calls = {"value": 0}
        outer_hook_calls = {"value": 0}

        def inner_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            inner_hook_calls["value"] += 1
            return update

        def outer_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            outer_hook_calls["value"] += 1
            return update

        inner = ResponseStream(
            _generate_updates(2),
            finalizer=_combine_updates,
            transform_hooks=[inner_hook],  # ty: ignore[invalid-argument-type]
        )
        outer = inner.map(lambda u: u, _combine_updates).with_transform_hook(outer_hook)

        async for _ in outer:
            pass

        assert inner_hook_calls["value"] == 2
        assert outer_hook_calls["value"] == 2

    async def test_preserves_single_consumption(self) -> None:
        """Inner stream is only consumed once."""
        consumption_count = {"value": 0}

        async def counting_generator() -> AsyncIterable[ChatResponseUpdate]:
            consumption_count["value"] += 1
            for i in range(2):
                yield ChatResponseUpdate(contents=[Content.from_text(f"u{i}")], role="assistant")

        inner = ResponseStream(counting_generator(), finalizer=_combine_updates)
        outer = inner.map(lambda u: u, _combine_updates)

        async for _ in outer:
            pass
        await outer.get_final_response()

        assert consumption_count["value"] == 1

    async def test_async_map_transform(self) -> None:
        """map() supports async transform function."""
        inner = ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        async def async_map(update: ChatResponseUpdate) -> ChatResponseUpdate:
            return ChatResponseUpdate(
                contents=[Content.from_text(f"async_{update.text}")],
                role=cast(Any, update.role),
            )

        outer = inner.map(async_map, _combine_updates)

        collected: list[str] = []
        async for update in outer:
            collected.append(update.text or "")

        assert collected == ["async_update_0", "async_update_1"]

    @pytest.mark.parametrize("source_kind", ["coroutine", "task", "future"])
    async def test_from_awaitable(self, source_kind: str) -> None:
        """from_awaitable() wraps an awaitable ResponseStream."""

        async def get_stream() -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            return ResponseStream(_generate_updates(2), finalizer=_combine_updates)

        source: Awaitable[ResponseStream[ChatResponseUpdate, ChatResponse]]
        if source_kind == "task":
            source = asyncio.create_task(get_stream())
        elif source_kind == "future":
            source = asyncio.get_running_loop().create_future()
            source.set_result(await get_stream())
        else:
            source = get_stream()
        outer = ResponseStream.from_awaitable(source)

        collected: list[str] = []
        async for update in outer:
            collected.append(update.text or "")

        assert collected == ["update_0", "update_1"]

        final = await outer.get_final_response()
        assert final.text == "update_0update_1"


class TestResponseStreamExecutionOrder:
    """Tests verifying the correct execution order of hooks."""

    async def test_execution_order_iteration_then_finalize(self) -> None:
        """Verify execution order: transform -> cleanup -> finalizer -> result."""
        order: list[str] = []

        def transform_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            order.append(f"transform_{update.text}")
            return update

        def cleanup_hook() -> None:
            order.append("cleanup")

        def finalizer(updates: list[ChatResponseUpdate]) -> ChatResponse:
            order.append("finalizer")
            return ChatResponse(messages=Message("assistant", ["done"]))

        def result_hook(response: ChatResponse) -> ChatResponse:
            order.append("result")
            return response

        stream = ResponseStream(  # type: ignore[var-annotated]
            _generate_updates(2),
            finalizer=finalizer,  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
            transform_hooks=[transform_hook],  # ty: ignore[invalid-argument-type]
            cleanup_hooks=[cleanup_hook],
            result_hooks=[result_hook],  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )

        async for _ in stream:
            pass
        await stream.get_final_response()

        assert order == [
            "transform_update_0",
            "transform_update_1",
            "cleanup",
            "finalizer",
            "result",
        ]

    async def test_cleanup_runs_before_finalizer_on_direct_finalize(self) -> None:
        """Cleanup hooks run before finalizer even when not iterating manually."""
        order: list[str] = []

        def cleanup_hook() -> None:
            order.append("cleanup")

        def finalizer(updates: list[ChatResponseUpdate]) -> ChatResponse:
            order.append("finalizer")
            return ChatResponse(messages=Message("assistant", ["done"]))

        stream = ResponseStream(  # type: ignore[var-annotated]
            _generate_updates(2),
            finalizer=finalizer,  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
            cleanup_hooks=[cleanup_hook],
        )

        await stream.get_final_response()

        assert order == ["cleanup", "finalizer"]


class TestResponseStreamAwaitableSource:
    """Tests for ResponseStream with awaitable stream sources."""

    @pytest.mark.parametrize("source_kind", ["coroutine", "task", "future"])
    async def test_awaitable_stream_source(self, source_kind: str) -> None:
        """ResponseStream can accept an awaitable that resolves to an async iterable."""

        async def get_stream() -> AsyncIterable[ChatResponseUpdate]:
            return _generate_updates(2)

        source: Awaitable[AsyncIterable[ChatResponseUpdate]]
        if source_kind == "task":
            source = asyncio.create_task(get_stream())
        elif source_kind == "future":
            source = asyncio.get_running_loop().create_future()
            source.set_result(await get_stream())
        else:
            source = get_stream()
        stream = ResponseStream(source, finalizer=_combine_updates)

        collected: list[str] = []
        async for update in stream:
            collected.append(update.text or "")

        assert collected == ["update_0", "update_1"]

    async def test_await_stream(self) -> None:
        """ResponseStream can be awaited to resolve stream source."""

        async def get_stream() -> AsyncIterable[ChatResponseUpdate]:
            return _generate_updates(2)

        stream = await ResponseStream(get_stream(), finalizer=_combine_updates)

        collected: list[str] = []
        async for update in stream:
            collected.append(update.text or "")

        assert collected == ["update_0", "update_1"]


class TestResponseStreamEdgeCases:
    """Tests for edge cases and error handling."""

    async def test_empty_stream(self) -> None:
        """Empty stream produces empty result."""

        async def empty_gen() -> AsyncIterable[ChatResponseUpdate]:
            return
            yield  # type: ignore[misc]  # Make it a generator

        stream = ResponseStream(empty_gen(), finalizer=_combine_updates)

        final = await stream.get_final_response()

        assert final.text == ""
        assert len(stream.updates) == 0

    async def test_hooks_not_called_on_empty_stream_iteration(self) -> None:
        """Transform hooks not called when stream is empty."""
        hook_calls = {"value": 0}

        def transform_hook(update: ChatResponseUpdate) -> ChatResponseUpdate:
            hook_calls["value"] += 1
            return update

        async def empty_gen() -> AsyncIterable[ChatResponseUpdate]:
            return
            yield  # type: ignore[misc]

        stream = ResponseStream(
            empty_gen(),
            finalizer=_combine_updates,
            transform_hooks=[transform_hook],  # ty: ignore[invalid-argument-type]
        )

        async for _ in stream:
            pass

        assert hook_calls["value"] == 0

    async def test_cleanup_called_even_on_empty_stream(self) -> None:
        """Cleanup hooks are called even when stream is empty."""
        cleanup_called = {"value": False}

        def cleanup_hook() -> None:
            cleanup_called["value"] = True

        async def empty_gen() -> AsyncIterable[ChatResponseUpdate]:
            return
            yield  # type: ignore[misc]

        stream = ResponseStream(
            empty_gen(),
            finalizer=_combine_updates,
            cleanup_hooks=[cleanup_hook],
        )

        async for _ in stream:
            pass

        assert cleanup_called["value"] is True

    async def test_all_constructor_parameters(self) -> None:
        """All constructor parameters work together."""
        events: list[str] = []

        def transform(u: ChatResponseUpdate) -> ChatResponseUpdate:
            events.append("transform")
            return u

        def cleanup() -> None:
            events.append("cleanup")

        def finalizer(updates: list[ChatResponseUpdate]) -> ChatResponse:
            events.append("finalizer")
            return ChatResponse(messages=Message("assistant", ["done"]))

        def result(r: ChatResponse) -> ChatResponse:
            events.append("result")
            return r

        stream = ResponseStream(  # type: ignore[var-annotated]
            _generate_updates(1),
            finalizer=finalizer,  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
            transform_hooks=[transform],  # ty: ignore[invalid-argument-type]
            cleanup_hooks=[cleanup],
            result_hooks=[result],  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )

        await stream.get_final_response()

        assert events == ["transform", "cleanup", "finalizer", "result"]


# endregion


# region OAuth Consent Content


def test_oauth_consent_request_creation():
    """Test Content.from_oauth_consent_request creates the correct content."""
    content = Content.from_oauth_consent_request(
        consent_link="https://login.microsoftonline.com/common/oauth2/authorize?client_id=abc",
    )
    assert content.type == "oauth_consent_request"
    assert content.consent_link == "https://login.microsoftonline.com/common/oauth2/authorize?client_id=abc"
    assert content.user_input_request is True


def test_oauth_consent_request_serialization_roundtrip():
    """Test that oauth_consent_request content serializes and includes consent_link."""
    content = Content.from_oauth_consent_request(
        consent_link="https://login.microsoftonline.com/consent",
    )
    d = content.to_dict()
    assert d["type"] == "oauth_consent_request"
    assert d["consent_link"] == "https://login.microsoftonline.com/consent"
    assert d["user_input_request"] is True


# endregion


# region prepend_instructions_to_messages tests


def test_prepend_instructions_basic():
    """Test that instructions are prepended as system message."""
    from agent_framework._types import prepend_instructions_to_messages

    messages = [Message("user", ["Hello"])]
    result = prepend_instructions_to_messages(messages, "You are helpful.")
    assert len(result) == 2
    assert result[0].role == "system"
    assert result[0].text == "You are helpful."
    assert result[1].role == "user"


def test_prepend_instructions_none():
    """Test that None instructions returns messages unchanged."""
    from agent_framework._types import prepend_instructions_to_messages

    messages = [Message("user", ["Hello"])]
    result = prepend_instructions_to_messages(messages, None)
    assert result is messages


def test_prepend_instructions_skips_duplicate():
    """Test that duplicate system instructions are not prepended again."""
    from agent_framework._types import prepend_instructions_to_messages

    messages = [
        Message("system", ["You are helpful."]),
        Message("user", ["Hello"]),
    ]
    result = prepend_instructions_to_messages(messages, "You are helpful.")
    assert len(result) == 2
    assert result[0].role == "system"
    assert result[0].text == "You are helpful."
    assert result[1].role == "user"


def test_prepend_instructions_skips_duplicate_list():
    """Test deduplication with a list of instructions."""
    from agent_framework._types import prepend_instructions_to_messages

    messages = [
        Message("system", ["First instruction"]),
        Message("system", ["Second instruction"]),
        Message("user", ["Hello"]),
    ]
    result = prepend_instructions_to_messages(messages, ["First instruction", "Second instruction"])
    assert len(result) == 3
    assert result[0].text == "First instruction"
    assert result[1].text == "Second instruction"
    assert result[2].text == "Hello"


def test_prepend_instructions_adds_when_different():
    """Test that different instructions are still prepended."""
    from agent_framework._types import prepend_instructions_to_messages

    messages = [
        Message("system", ["Old instruction"]),
        Message("user", ["Hello"]),
    ]
    result = prepend_instructions_to_messages(messages, "New instruction")
    assert len(result) == 3
    assert result[0].role == "system"
    assert result[0].text == "New instruction"
    assert result[1].text == "Old instruction"
    assert result[2].text == "Hello"


def test_prepend_instructions_custom_role():
    """Test prepending with a custom role."""
    from agent_framework._types import prepend_instructions_to_messages

    messages = [Message("user", ["Hello"])]
    result = prepend_instructions_to_messages(messages, "Be concise.", role="developer")
    assert len(result) == 2
    assert result[0].role == "developer"


def test_prepend_instructions_partial_dedup_preserves_order():
    """Test that partially deduplicated instructions keep their relative order.

    When only a prefix of the instructions is already present as leading
    messages, the remaining instructions must still appear in their original
    order after the matched prefix, not inverted in front of it.
    """
    from agent_framework._types import prepend_instructions_to_messages

    messages = [
        Message("system", ["First instruction"]),
        Message("user", ["Hello"]),
    ]
    result = prepend_instructions_to_messages(messages, ["First instruction", "Second instruction"])

    assert [message.text for message in result] == [
        "First instruction",
        "Second instruction",
        "Hello",
    ]
    assert result[0] is messages[0]
    assert result[2] is messages[1]


def test_prepend_instructions_partial_dedup_no_match_keeps_prefix_behavior():
    """Test that a non-matching leading message still yields a plain prepend."""
    from agent_framework._types import prepend_instructions_to_messages

    messages = [
        Message("system", ["Different instruction"]),
        Message("user", ["Hello"]),
    ]
    result = prepend_instructions_to_messages(messages, ["First instruction", "Second instruction"])

    assert [message.text for message in result] == [
        "First instruction",
        "Second instruction",
        "Different instruction",
        "Hello",
    ]


# endregion


# region finish_reason


def test_agent_response_init_with_finish_reason() -> None:
    """Test that AgentResponse correctly initializes and stores finish_reason."""
    response = AgentResponse(
        messages=[Message("assistant", [Content.from_text("test")])],
        finish_reason="stop",
    )
    assert response.finish_reason == "stop"


def test_agent_response_update_init_with_finish_reason() -> None:
    """Test that AgentResponseUpdate correctly initializes and stores finish_reason."""
    update = AgentResponseUpdate(
        contents=[Content.from_text("test")],
        role="assistant",
        finish_reason="stop",
    )
    assert update.finish_reason == "stop"


def test_map_chat_to_agent_update_forwards_finish_reason() -> None:
    """Test that mapping a ChatResponseUpdate with finish_reason forwards it."""
    chat_update = ChatResponseUpdate(
        contents=[Content.from_text("test")],
        finish_reason="length",
        merge_mode="replace",
    )
    agent_update = map_chat_to_agent_update(chat_update, agent_name="test_agent")

    assert agent_update.finish_reason == "length"
    assert agent_update.author_name == "test_agent"
    assert agent_update.merge_mode == "replace"


def test_process_update_propagates_finish_reason_to_agent_response() -> None:
    """Test that _process_update correctly updates an AgentResponse from an AgentResponseUpdate."""
    response = AgentResponse(messages=[Message("assistant", [Content.from_text("test")])])
    update = AgentResponseUpdate(
        contents=[Content.from_text("more text")],
        role="assistant",
        finish_reason="stop",
    )

    # Process the update
    _process_update(response, update)

    assert response.finish_reason == "stop"


def test_process_update_does_not_overwrite_with_none() -> None:
    """Test that _process_update does not overwrite an existing finish_reason with None."""
    response = AgentResponse(
        messages=[Message("assistant", [Content.from_text("test")])],
        finish_reason="length",
    )
    update = AgentResponseUpdate(
        contents=[Content.from_text("more text")],
        role="assistant",
        finish_reason=None,
    )

    # Process the update
    _process_update(response, update)

    assert response.finish_reason == "length"


def test_agent_response_serialization_includes_finish_reason() -> None:
    """Test that AgentResponse serializes correctly, including finish_reason."""
    response = AgentResponse(
        messages=[Message("assistant", [Content.from_text("test")])],
        response_id="test_123",
        finish_reason="stop",
    )

    # Serialize using the framework's API and verify finish_reason is included.
    data = response.to_dict()
    assert "finish_reason" in data
    assert data["finish_reason"] == "stop"


def test_agent_response_update_serialization_includes_finish_reason() -> None:
    """Test that AgentResponseUpdate serializes correctly, including finish_reason."""
    update = AgentResponseUpdate(
        contents=[Content.from_text("test")],
        role="assistant",
        response_id="test_456",
        finish_reason="tool_calls",
    )

    data = update.to_dict()
    assert "finish_reason" in data
    assert data["finish_reason"] == "tool_calls"


def test_agent_response_model_survives_updates_and_serialization() -> None:
    updates = [
        AgentResponseUpdate(model="first-model", contents=[Content.from_text("first")]),
        AgentResponseUpdate(model="final-model", contents=[Content.from_text("final")]),
        AgentResponseUpdate(),
    ]
    response = AgentResponse.from_updates([AgentResponseUpdate.from_json(update.to_json()) for update in updates])
    restored = AgentResponse.from_json(response.to_json())

    assert restored.model == "final-model"
    assert AgentResponse.from_updates(restored.to_updates()).model == "final-model"
    assert "model" not in AgentResponse().to_dict()


def test_chat_response_preserves_continuation_token_for_explicitly_in_progress_updates() -> None:
    """Chat response aggregation should preserve an in-progress continuation token."""
    token_update = ChatResponseUpdate(
        contents=[Content.from_text(text="working")],
        response_id="resp_1",
        model="gpt-5",
        continuation_token=cast(Any, {"response_id": "resp_1"}),
    )
    tokenless_update = ChatResponseUpdate(contents=[Content.from_text(text="...still working")])
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(tokenless_update, "in_progress")

    aggregated = ChatResponse.from_updates([token_update, tokenless_update])

    assert aggregated.continuation_token == {"response_id": "resp_1"}


def test_chat_response_update_serialization_preserves_in_progress_continuation_token() -> None:
    """Serialized in-progress chat updates should retain an active continuation token."""
    token_update = ChatResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    tokenless_update = ChatResponseUpdate(contents=[Content.from_text(text="...still working")])
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(tokenless_update, "in_progress")

    serialized_updates = json.dumps([token_update.to_dict(), tokenless_update.to_dict()])
    restored_updates = [ChatResponseUpdate.from_dict(update_data) for update_data in json.loads(serialized_updates)]

    assert ChatResponse.from_updates(restored_updates).continuation_token == {"response_id": "resp_1"}


def test_chat_response_update_serialization_preserves_terminal_state() -> None:
    """Serialized terminal chat updates should retain terminal operation state."""
    token_update = ChatResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    terminal_update = ChatResponseUpdate()
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(terminal_update, "terminal")

    serialized_updates = json.dumps([token_update.to_dict(), terminal_update.to_dict()])
    restored_updates = [ChatResponseUpdate.from_dict(update_data) for update_data in json.loads(serialized_updates)]

    assert _get_operation_state(restored_updates[0]) == "in_progress"
    assert _get_operation_state(restored_updates[1]) == "terminal"
    assert ChatResponse.from_updates(restored_updates).continuation_token is None


def test_chat_response_terminal_update_clears_continuation_token() -> None:
    """An explicitly terminal chat response should clear its continuation token."""
    token_update = ChatResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    terminal_update = ChatResponseUpdate()
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(terminal_update, "terminal")

    aggregated = ChatResponse.from_updates([token_update, terminal_update])

    assert aggregated.continuation_token is None


def test_chat_response_legacy_tokenless_update_clears_continuation_token() -> None:
    """Providers without explicit operation state should retain legacy token overwrite behavior."""
    events = [
        ChatResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"})),
        ChatResponseUpdate(finish_reason="stop"),
    ]

    aggregated = ChatResponse.from_updates(events)

    assert aggregated.continuation_token is None
    assert aggregated.finish_reason == "stop"


def test_agent_response_legacy_tokenless_update_clears_continuation_token() -> None:
    """Legacy agent providers should retain token overwrite behavior."""
    aggregated = AgentResponse.from_updates([
        AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"})),
        AgentResponseUpdate(finish_reason="stop"),
    ])

    assert aggregated.continuation_token is None
    assert aggregated.finish_reason == "stop"


def test_agent_response_update_preserves_continuation_token() -> None:
    """Agent response aggregation should preserve an in-progress continuation token."""
    token_update = AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    tokenless_update = AgentResponseUpdate(contents=[Content.from_text(text="...still working")])
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(tokenless_update, "in_progress")

    aggregated = AgentResponse.from_updates([token_update, tokenless_update])

    assert aggregated.continuation_token == {"response_id": "resp_1"}


def test_agent_response_update_serialization_preserves_in_progress_continuation_token() -> None:
    """Serialized in-progress agent updates should retain an active continuation token."""
    token_update = AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    tokenless_update = AgentResponseUpdate(contents=[Content.from_text(text="...still working")])
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(tokenless_update, "in_progress")

    serialized_updates = json.dumps([token_update.to_dict(), tokenless_update.to_dict()])
    restored_updates = [AgentResponseUpdate.from_dict(update_data) for update_data in json.loads(serialized_updates)]

    assert AgentResponse.from_updates(restored_updates).continuation_token == {"response_id": "resp_1"}


def test_agent_response_update_serialization_preserves_terminal_state() -> None:
    """Serialized terminal agent updates should retain terminal operation state."""
    token_update = AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    terminal_update = AgentResponseUpdate()
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(terminal_update, "terminal")

    serialized_updates = json.dumps([token_update.to_dict(), terminal_update.to_dict()])
    restored_updates = [AgentResponseUpdate.from_dict(update_data) for update_data in json.loads(serialized_updates)]

    assert _get_operation_state(restored_updates[0]) == "in_progress"
    assert _get_operation_state(restored_updates[1]) == "terminal"
    assert AgentResponse.from_updates(restored_updates).continuation_token is None


def test_agent_response_terminal_update_clears_continuation_token() -> None:
    """An explicitly terminal agent response should clear its continuation token."""
    token_update = AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    terminal_update = AgentResponseUpdate()
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(terminal_update, "terminal")

    aggregated = AgentResponse.from_updates([token_update, terminal_update])

    assert aggregated.continuation_token is None


def test_map_chat_to_agent_update_preserves_terminal_signal() -> None:
    """Chat-to-agent update conversion should preserve terminality."""
    chat_update = ChatResponseUpdate()
    _set_operation_state(chat_update, "terminal")
    update = map_chat_to_agent_update(chat_update, agent_name=None)

    assert (
        AgentResponse.from_updates([
            AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"})),
            update,
        ]).continuation_token
        is None
    )


@pytest.mark.parametrize(
    "value",
    [
        ChatResponse(),
        AgentResponse(),
    ],
)
def test_response_serialization_omits_private_operation_state(
    value: ChatResponse | AgentResponse,
) -> None:
    """Internal operation state should not change the public serialized shape."""
    _set_operation_state(value, "terminal")

    assert "_operation_state" not in value.to_dict()


@pytest.mark.parametrize("value", [ChatResponseUpdate(), AgentResponseUpdate()])
def test_update_serialization_includes_explicit_operation_state(
    value: ChatResponseUpdate | AgentResponseUpdate,
) -> None:
    """Update serialization should preserve explicitly set internal operation state."""
    _set_operation_state(value, "terminal")

    assert value.to_dict()["_operation_state"] == "terminal"


def test_chat_response_round_trip_preserves_terminal_operation_state() -> None:
    """Chat response buffering should preserve terminality."""
    token_update = ChatResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    terminal_update = ChatResponseUpdate()
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(terminal_update, "terminal")
    response = ChatResponse.from_updates([token_update, terminal_update])

    round_tripped_updates = response.to_updates()
    legacy_token_update = ChatResponseUpdate(continuation_token=cast(Any, {"response_id": "stale"}))
    round_tripped = ChatResponse.from_updates([legacy_token_update, *round_tripped_updates])

    assert round_tripped.continuation_token is None


def test_agent_response_round_trip_preserves_terminal_operation_state() -> None:
    """Agent response buffering should preserve terminality."""
    token_update = AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    terminal_update = AgentResponseUpdate()
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(terminal_update, "terminal")
    response = AgentResponse.from_updates([token_update, terminal_update])

    round_tripped_updates = response.to_updates()
    legacy_token_update = AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "stale"}))
    round_tripped = AgentResponse.from_updates([legacy_token_update, *round_tripped_updates])

    assert round_tripped.continuation_token is None


async def test_buffered_chat_response_replacement_preserves_terminal_operation_state() -> None:
    """Buffered chat conversion should retain terminality on rebuilt updates."""
    token_update = ChatResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    terminal_update = ChatResponseUpdate()
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(terminal_update, "terminal")

    async def updates() -> AsyncIterable[ChatResponseUpdate]:
        yield token_update
        yield terminal_update

    stream = ResponseStream(
        updates(),
        finalizer=ChatResponse.from_updates,
        result_transforms=[lambda response: response],
        stream_updates=False,
        result_to_updates=ChatResponse.to_updates,
    )

    released = [update async for update in stream]
    stale_token_update = ChatResponseUpdate(continuation_token=cast(Any, {"response_id": "stale"}))

    assert ChatResponse.from_updates([stale_token_update, *released]).continuation_token is None


async def test_buffered_agent_response_replacement_preserves_terminal_operation_state() -> None:
    """Buffered agent conversion should retain terminality on rebuilt updates."""
    token_update = AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "resp_1"}))
    terminal_update = AgentResponseUpdate()
    _set_operation_state(token_update, "in_progress")
    _set_operation_state(terminal_update, "terminal")

    async def updates() -> AsyncIterable[AgentResponseUpdate]:
        yield token_update
        yield terminal_update

    stream = ResponseStream(
        updates(),
        finalizer=AgentResponse.from_updates,
        result_transforms=[lambda response: response],
        stream_updates=False,
        result_to_updates=AgentResponse.to_updates,
    )

    released = [update async for update in stream]
    stale_token_update = AgentResponseUpdate(continuation_token=cast(Any, {"response_id": "stale"}))

    assert AgentResponse.from_updates([stale_token_update, *released]).continuation_token is None


# endregion


def test_merge_chat_options_single_mapping_tool_is_not_spread_into_keys():
    """A single tool given as a mapping is one tool, on either side of the merge."""

    @tool
    def my_tool() -> None:
        pass

    hosted = {"type": "web_search", "name": "ws"}

    merged = merge_chat_options({"tools": [my_tool]}, {"tools": hosted})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert merged["tools"] == [my_tool, hosted]

    merged = merge_chat_options({"tools": hosted}, {"tools": [my_tool]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert merged["tools"] == [hosted, my_tool]


def test_merge_chat_options_same_plain_callable_on_both_sides():
    """The same undecorated function on both sides is merged into one tool."""

    def my_func() -> None:
        pass

    merged = merge_chat_options({"tools": [my_func]}, {"tools": [my_func]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert [t.name for t in merged["tools"]] == ["my_func"]


def test_merge_chat_options_same_bound_method_on_both_sides():
    """A bound method on both sides is one tool, although each `obj.method` access is a new object."""

    class Weather:
        def forecast(self) -> str:
            return "sunny"

    weather = Weather()
    merged = merge_chat_options({"tools": [weather.forecast]}, {"tools": [weather.forecast]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert [t.name for t in merged["tools"]] == ["forecast"]


def test_merge_chat_options_keeps_distinct_tool_with_same_name():
    """A different tool that shares a base tool's name is not dropped by the merge."""

    @tool(name="lookup")
    def base_lookup() -> str:
        return "base"

    @tool(name="lookup")
    def override_lookup() -> str:
        return "override"

    merged = merge_chat_options({"tools": [base_lookup]}, {"tools": [override_lookup]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert merged["tools"] == [base_lookup, override_lookup]


def test_merge_chat_options_keeps_tools_that_wrap_the_same_function():
    """Two decorated tools over one function are different tools and both kept."""

    def lookup() -> str:
        return "result"

    tool_a = tool(name="a")(lookup)
    tool_b = tool(name="b")(lookup)

    merged = merge_chat_options({"tools": [tool_a]}, {"tools": [tool_b]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert merged["tools"] == [tool_a, tool_b]

    merged = merge_chat_options({"tools": [lookup]}, {"tools": [tool_a]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert [t.name for t in merged["tools"]] == ["lookup", "a"]


def test_merge_chat_options_keeps_pydantic_provider_tool_whole():
    """A Pydantic provider-native tool spec is one tool, not spread into its fields."""

    class ProviderTool(BaseModel):
        type: str = "code_interpreter"
        container: str = "auto"

    @tool
    def my_tool() -> None:
        pass

    provider_tool = ProviderTool()

    merged = merge_chat_options({"tools": [my_tool]}, {"tools": [provider_tool]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert merged["tools"] == [my_tool, provider_tool]

    merged = merge_chat_options({"tools": [provider_tool]}, {"tools": [my_tool]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert merged["tools"] == [provider_tool, my_tool]

    # A single, unwrapped provider tool on either side.
    merged = merge_chat_options({"tools": [my_tool]}, {"tools": provider_tool})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert merged["tools"] == [my_tool, provider_tool]

    merged = merge_chat_options({"tools": provider_tool}, {"tools": [my_tool]})  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
    assert merged["tools"] == [provider_tool, my_tool]


def test_get_data_bytes_as_str_ignores_base64_marker_inside_the_payload():
    """A ';base64,' sequence inside the payload is data, not the encoding marker."""
    content = Content.from_uri(uri="data:text/plain,a;base64,QUJD")
    with raises(ContentError, match="base64 encoding"):
        _get_data_bytes_as_str(content)


def test_data_uri_readers_agree_on_the_base64_marker():
    """Validation, media type detection and payload extraction share one reading of a data URI."""
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()
    uri = f"data:image/png;charset=utf-8;base64,{png_b64}"
    content = Content.from_uri(uri=uri)
    assert content.media_type == "image/png"
    assert _get_data_bytes_as_str(content) == png_b64
    assert detect_media_type_from_base64(data_uri=uri) == "image/png"
    payload_marker = f"data:image/png,x;base64,{png_b64}"
    with pytest.raises(ValueError, match="Data URI must use base64 encoding."):
        detect_media_type_from_base64(data_uri=payload_marker)


def test_agent_response_value_validates_by_alias_only() -> None:
    """Structured output is validated with aliases only, matching the schema sent to providers."""
    from pydantic import VERSION, ConfigDict

    if tuple(int(part) for part in VERSION.split(".")[:2]) < (2, 11):
        pytest.skip("validate_by_alias/validate_by_name require pydantic 2.11")

    class Aliased(BaseModel):
        model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)
        item_count: int = Field(alias="itemCount")

    response = AgentResponse(
        messages=[Message(role="assistant", contents=['{"itemCount": 3}'])],
        response_format=Aliased,
    )

    assert response.value is not None
    assert response.value.item_count == 3


def test_agent_response_value_accepts_field_names_when_model_allows_it() -> None:
    """A model configured to validate by field name keeps accepting name-keyed output."""
    from pydantic import ConfigDict

    class Named(BaseModel):
        model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)
        item_count: int = Field(alias="itemCount")

    for text in ('{"item_count": 3}', '{"itemCount": 3}'):
        response = AgentResponse(
            messages=[Message(role="assistant", contents=[text])],
            response_format=Named,
        )
        assert response.value is not None
        assert response.value.item_count == 3


def test_agent_response_value_raises_original_error_for_invalid_output() -> None:
    class Strict(BaseModel):
        count: int

    response = AgentResponse(
        messages=[Message(role="assistant", contents=['{"count": "x"}'])],
        response_format=Strict,
    )
    with pytest.raises(ValidationError):
        _ = response.value


def test_agent_response_value_keeps_provider_value_for_defaulted_aliased_field() -> None:
    """A defaulted aliased field must not silently fall back to its default for alias-keyed output."""
    from pydantic import VERSION, ConfigDict

    if tuple(int(part) for part in VERSION.split(".")[:2]) < (2, 11):
        pytest.skip("validate_by_alias/validate_by_name require pydantic 2.11")

    class Defaulted(BaseModel):
        model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)
        item_count: int = Field(default=0, alias="itemCount")

    response = AgentResponse(
        messages=[Message(role="assistant", contents=['{"itemCount": 3}'])],
        response_format=Defaulted,
    )

    assert response.value is not None
    assert response.value.item_count == 3
