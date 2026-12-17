# Copyright (c) Microsoft. All rights reserved.

import json
from typing import Literal

import pytest
from agent_framework import AgentResponse, Content, Message
from mcp import types
from mcp.shared.exceptions import MCPError
from pytest import mark, raises

from agent_framework_hosting_mcp import mcp_from_run, mcp_to_run


def test_mcp_to_run_converts_selected_argument() -> None:
    arguments = {
        "prompt": "hello",
        "temperature": 0.2,
        "max_tokens": 100,
        "tenant": "example",
    }

    run = mcp_to_run(
        arguments,
        argument_name="prompt",
        chat_option_arguments=("temperature", "max_tokens", "top_p"),
    )

    messages = run["messages"]
    assert isinstance(messages, list)
    converted = messages[0]
    assert isinstance(converted, Message)
    assert converted.text == "hello"
    assert converted.raw_representation == arguments
    assert run["stream"] is False
    assert run["options"] == {"temperature": 0.2, "max_tokens": 100}


def test_mcp_to_run_rejects_missing_argument() -> None:
    with raises(MCPError, match="'task' string"):
        mcp_to_run({})


def test_mcp_to_run_rejects_non_string_argument() -> None:
    with raises(MCPError, match="'task' must be a string"):
        mcp_to_run({"task": 42})


def test_mcp_from_run_converts_final_response() -> None:
    response = AgentResponse(
        messages=[
            Message("user", ["omit me"]),
            Message(
                "assistant",
                [
                    Content.from_text("hello", additional_properties={"source": "agent"}),
                    Content.from_uri("https://example.com/image.png", media_type="image/png"),
                    Content.from_data(b"image", "image/png", additional_properties={"source": "image"}),
                    Content.from_data(b"audio", "audio/wav"),
                    Content.from_data(b"bytes", "application/octet-stream"),
                ],
            ),
        ]
    )

    blocks = mcp_from_run(response)

    assert len(blocks) == 5
    assert isinstance(blocks[0], types.TextContent)
    assert blocks[0].text == "hello"
    assert blocks[0].meta == {"source": "agent"}
    assert isinstance(blocks[1], types.ResourceLink)
    assert str(blocks[1].uri) == "https://example.com/image.png"
    assert blocks[1].name == "image.png"
    assert isinstance(blocks[2], types.ImageContent)
    assert blocks[2].data == "aW1hZ2U="
    assert blocks[2].mime_type == "image/png"
    assert blocks[2].meta == {"source": "image"}
    assert isinstance(blocks[3], types.AudioContent)
    assert blocks[3].data == "YXVkaW8="
    assert blocks[3].mime_type == "audio/wav"
    assert isinstance(blocks[4], types.EmbeddedResource)
    assert isinstance(blocks[4].resource, types.BlobResourceContents)
    assert str(blocks[4].resource.uri) == "af://binary"
    assert blocks[4].resource.blob == "Ynl0ZXM="


def test_mcp_from_run_uses_app_owned_binary_resource_uri() -> None:
    blocks = mcp_from_run(
        Message(
            "assistant",
            [
                Content.from_data(
                    b"document",
                    "application/pdf",
                    additional_properties={"uri": "af://documents/report"},
                )
            ],
        )
    )

    assert len(blocks) == 1
    assert isinstance(blocks[0], types.EmbeddedResource)
    assert str(blocks[0].resource.uri) == "af://documents/report"


def test_mcp_from_run_preserves_empty_text() -> None:
    blocks = mcp_from_run(Message("assistant", [Content.from_text("")]))

    assert len(blocks) == 1
    assert isinstance(blocks[0], types.TextContent)
    assert blocks[0].text == ""


def test_mcp_from_run_omits_content_not_supported_in_tool_results() -> None:
    blocks = mcp_from_run(
        Message(
            "assistant",
            [
                Content.from_function_call(call_id="call-1", name="get_weather", arguments="{}"),
                Content.from_function_result(
                    call_id="call-1",
                    result="Error: Function failed.",
                    exception="test-token-value at /srv/private/tool.py",
                ),
                Content.from_text("hello"),
            ],
        )
    )

    assert len(blocks) == 1
    assert isinstance(blocks[0], types.TextContent)
    payload = json.dumps([block.model_dump(mode="json", by_alias=True) for block in blocks])

    assert "test-token-value" not in payload


def test_mcp_from_run_omits_user_messages() -> None:
    assert mcp_from_run(AgentResponse(messages=[Message("user", ["omit me"])])) == []


@pytest.mark.parametrize(
    "request_type", ["function_approval_request", "function_call", "oauth_consent_request", "text"]
)
@pytest.mark.parametrize("include_text", [False, True])
@pytest.mark.parametrize("as_response", [False, True])
def test_mcp_from_run_rejects_user_input_requests(
    request_type: Literal["function_approval_request", "function_call", "oauth_consent_request", "text"],
    include_text: bool,
    as_response: bool,
) -> None:
    request = Content(request_type, user_input_request=True, text="Input required" if request_type == "text" else None)
    if request_type == "function_approval_request":
        function_call = Content.from_function_call(call_id="call-1", id="call-1", name="gated", arguments="{}")
        request = Content.from_function_approval_request(id="call-1", function_call=function_call)
    elif request_type == "oauth_consent_request":
        request = Content.from_oauth_consent_request("https://example.com/consent")
    contents = [Content.from_text("Waiting for input"), request] if include_text else [request]
    message = Message("assistant", contents)
    result = AgentResponse(messages=[message]) if as_response else message

    with raises(ValueError, match="requires external input"):
        mcp_from_run(result)


@pytest.mark.parametrize("role", ["user", "tool"])
def test_mcp_from_run_rejects_user_input_requests_before_role_filtering(role: str) -> None:
    message = Message(role, [Content.from_oauth_consent_request("https://example.com/consent")])

    with raises(ValueError, match="requires external input"):
        mcp_from_run(message)


def test_mcp_from_run_rejects_invalid_data_uri() -> None:
    content = Content("data", uri="not-a-data-uri", media_type="application/octet-stream")

    with raises(ValueError, match="base64 data URI"):
        mcp_from_run(Message("assistant", [content]))


def test_mcp_from_run_rejects_invalid_base64_data() -> None:
    content = Content(
        "data",
        uri="data:application/octet-stream;base64,not valid base64",
        media_type="application/octet-stream",
    )

    with raises(ValueError, match="invalid base64"):
        mcp_from_run(Message("assistant", [content]))


@mark.parametrize("media_type", ["image/png", "audio/wav", "application/octet-stream"])
@mark.parametrize("payload", ["+/8=", "%2B%2F8%3D", "+%2F8="])
def test_mcp_from_run_percent_encoded_data_uri(media_type: str, payload: str) -> None:
    uri = f"data:{media_type};name=keep%2Fraw;base64,{payload}"
    content = Content.from_uri(uri, additional_properties={"source": "binary", "uri": "af://documents/data"})
    blocks = mcp_from_run(Message("assistant", [content]))
    assert len(blocks) == 1
    block = blocks[0]
    if isinstance(block, types.EmbeddedResource):
        assert isinstance(block.resource, types.BlobResourceContents)
        assert block.resource.blob == "+/8="
        assert str(block.resource.uri) == "af://documents/data"
        assert block.resource.mime_type == media_type
    else:
        assert isinstance(block, (types.ImageContent, types.AudioContent))
        assert block.data == "+/8="
        assert block.mime_type == media_type
    assert block.meta == {"source": "binary", "uri": "af://documents/data"}
    assert content.uri == uri


@mark.parametrize("payload", ["%252B%252F8%253D", "+/8=\n"])
def test_mcp_from_run_rejects_invalid_encoded_payload(payload: str) -> None:
    content = Content.from_uri(f"data:image/png;base64,{payload}")
    with raises(ValueError, match="invalid base64"):
        mcp_from_run(Message("assistant", [content]))
