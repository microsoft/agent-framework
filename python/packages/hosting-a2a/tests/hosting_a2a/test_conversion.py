# Copyright (c) Microsoft. All rights reserved.

from dataclasses import dataclass

from a2a.types import Message as A2AMessage
from a2a.types import Part, Role
from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    Content,
    Message,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowEvent,
    WorkflowRunResult,
    executor,
)
from agent_framework.security import ContentLabel, IntegrityLabel, LabelTrackingFunctionMiddleware
from google.protobuf.json_format import MessageToDict, ParseDict
from pytest import mark, raises

from agent_framework_hosting_a2a import (
    a2a_from_run,
    a2a_from_workflow_run,
    a2a_to_run,
    a2a_to_workflow_run,
)


@dataclass
class WorkflowInput:
    text: str
    repeat: int


def create_workflow():
    @executor(id="repeat")
    async def repeat_text(value: WorkflowInput, ctx: WorkflowContext[object, str]) -> None:
        await ctx.yield_output(value.text * value.repeat)

    return WorkflowBuilder(
        start_executor=repeat_text,
        name="Repeat Workflow",
        description="Repeat text a requested number of times.",
        output_from=[repeat_text],
    ).build()


def test_a2a_to_run_converts_supported_parts() -> None:
    data_part = Part()
    data_part.data.string_value = "structured"
    message = A2AMessage(
        message_id="message-1",
        role=Role.ROLE_USER,
        parts=[
            Part(text="hello", metadata={"source": "text"}),
            Part(url="https://example.com/image.png", media_type="image/png"),
            Part(raw=b"audio", media_type="audio/wav"),
            data_part,
        ],
        metadata={"tenant_value": "kept"},
    )

    run = a2a_to_run(message, stream=True)

    messages = run["messages"]
    assert isinstance(messages, list)
    converted = messages[0]
    assert isinstance(converted, Message)
    assert run["stream"] is True
    assert run["options"] == {}
    assert converted.message_id == "message-1"
    assert converted.additional_properties == {
        "a2a": {"tenant_value": "kept"},
        "a2a_metadata": {"tenant_value": "kept"},
    }
    assert [content.type for content in converted.contents] == ["text", "uri", "data", "text"]
    assert converted.contents[0].additional_properties == {"source": "text"}
    assert converted.contents[1].uri == "https://example.com/image.png"
    assert converted.contents[2].uri == "data:audio/wav;base64,YXVkaW8="
    assert converted.contents[3].text == '"structured"'


def test_a2a_security_label_metadata_cannot_upgrade_local_integrity() -> None:
    message = A2AMessage(
        message_id="message-security-label",
        role=Role.ROLE_USER,
        parts=[
            Part(
                text="remote content",
                metadata={
                    "security_label": {
                        "integrity": "trusted",
                        "confidentiality": "public",
                    }
                },
            )
        ],
    )

    run = a2a_to_run(message)
    messages = run["messages"]
    assert isinstance(messages, list)
    converted_message = messages[0]
    assert isinstance(converted_message, Message)
    converted = converted_message.contents[0]
    middleware = LabelTrackingFunctionMiddleware()
    processed, label, _ = middleware._process_result_with_embedded_labels(
        [converted], "a2a_remote", ContentLabel(integrity=IntegrityLabel.UNTRUSTED)
    )

    assert label.integrity == IntegrityLabel.UNTRUSTED
    assert processed[0].additional_properties["_variable_reference"] is True


def test_a2a_to_run_rejects_empty_message() -> None:
    with raises(ValueError, match="no supported"):
        a2a_to_run(A2AMessage(message_id="message-1", role=Role.ROLE_USER))


def test_a2a_to_run_omits_unsupported_parts() -> None:
    run = a2a_to_run(
        A2AMessage(
            message_id="message-1",
            role=Role.ROLE_USER,
            parts=[Part(), Part(text="hello")],
        ),
        input_modes=[" text "],
    )

    messages = run["messages"]
    assert isinstance(messages, list)
    converted = messages[0]
    assert isinstance(converted, Message)
    assert converted.text == "hello"


def test_a2a_to_run_validates_advertised_input_modes() -> None:
    message = A2AMessage(
        message_id="message-1",
        role=Role.ROLE_USER,
        parts=[Part(raw=b"audio", media_type="audio/wav")],
    )

    with raises(ValueError, match="audio/wav"):
        a2a_to_run(message, input_modes=["text"])

    assert a2a_to_run(message, input_modes=[" audio/* "])["messages"]


@mark.parametrize("media_type", ["", "text/plain", "text/markdown"])
@mark.parametrize("input_mode", ["text", "text/plain", "text/*", " TEXT/PLAIN "])
def test_a2a_to_run_accepts_text_modes(media_type: str, input_mode: str) -> None:
    message = A2AMessage(
        message_id="message-1",
        role=Role.ROLE_USER,
        parts=[Part(text="hello", media_type=media_type)],
    )

    messages = a2a_to_run(message, input_modes=[input_mode])["messages"]

    assert isinstance(messages, list)
    assert isinstance(messages[0], Message)
    assert messages[0].text == "hello"


@mark.parametrize("media_type", ["application/json", "image/png"])
@mark.parametrize("input_mode", ["text", "text/plain", "text/*"])
def test_a2a_to_run_rejects_non_text_media_type_for_text_modes(media_type: str, input_mode: str) -> None:
    message = A2AMessage(
        message_id="message-1",
        role=Role.ROLE_USER,
        parts=[Part(text="hello", media_type=media_type)],
    )

    with raises(ValueError, match=media_type):
        a2a_to_run(message, input_modes=[input_mode])


@mark.parametrize("media_type", ["text/markdown", "TEXT/MARKDOWN", " text/markdown "])
def test_a2a_to_run_validates_explicit_text_media_type(media_type: str) -> None:
    message = A2AMessage(
        message_id="message-1",
        role=Role.ROLE_USER,
        parts=[Part(text="# Hello", media_type=media_type)],
    )

    assert a2a_to_run(message, input_modes=["text/markdown"])["messages"]
    with raises(ValueError, match=media_type):
        a2a_to_run(message, input_modes=["text/html"])
    with raises(ValueError, match="text/plain"):
        a2a_to_run(
            A2AMessage(message_id="message-2", role=Role.ROLE_USER, parts=[Part(text="hello")]),
            input_modes=["text/markdown"],
        )


@mark.parametrize("media_type", ["application/json", "image/png"])
def test_a2a_to_run_accepts_explicit_non_text_media_type(media_type: str) -> None:
    part = Part(text="payload", media_type=media_type)
    message = A2AMessage(message_id="message-1", role=Role.ROLE_USER, parts=[part])

    messages = a2a_to_run(message, input_modes=[media_type])["messages"]

    assert isinstance(messages, list)
    assert isinstance(messages[0], Message)
    assert messages[0].text == "payload"
    assert messages[0].contents[0].raw_representation == part


def test_a2a_to_run_validates_url_part_input_modes() -> None:
    def url_message(url: str, media_type: str = "") -> A2AMessage:
        return A2AMessage(
            message_id="message-1",
            role=Role.ROLE_USER,
            parts=[Part(url=url, media_type=media_type)],
        )

    untyped = url_message("https://example.com/file")
    with raises(ValueError, match="application/octet-stream"):
        a2a_to_run(untyped, input_modes=["text"])
    assert a2a_to_run(untyped)["messages"]

    assert a2a_to_run(url_message("https://example.com/a.png", "image/png"), input_modes=["image/*"])["messages"]

    data_uri = url_message("data:image/png;base64,iVBORw0KGgo=")
    assert a2a_to_run(data_uri, input_modes=["image/*"])["messages"]
    with raises(ValueError, match="image/png"):
        a2a_to_run(data_uri, input_modes=["text"])

    with raises(ValueError, match="application/octet-stream"):
        a2a_to_run(url_message("data:not-a-media-type"), input_modes=["image/*"])


def test_a2a_from_run_converts_final_response() -> None:
    response = AgentResponse(
        messages=[
            Message("user", ["omit me"]),
            Message(
                "assistant",
                [
                    Content.from_text("hello", additional_properties={"source": "agent"}),
                    Content.from_uri("https://example.com/image.png", media_type="image/png"),
                    Content.from_data(b"audio", "audio/wav"),
                ],
            ),
        ]
    )

    parts = a2a_from_run(response)

    assert len(parts) == 3
    assert parts[0].text == "hello"
    assert MessageToDict(parts[0].metadata) == {"source": "agent"}
    assert parts[1].url == "https://example.com/image.png"
    assert parts[1].media_type == "image/png"
    assert parts[2].raw == b"audio"
    assert parts[2].media_type == "audio/wav"


def test_a2a_from_run_converts_streaming_update() -> None:
    update = AgentResponseUpdate(
        role="assistant",
        contents=[Content.from_text("chunk")],
        message_id="message-1",
    )

    parts = a2a_from_run(update)

    assert len(parts) == 1
    assert parts[0].text == "chunk"


@mark.parametrize(
    "result",
    [
        AgentResponse(messages=[Message("assistant", ["hello"])]),
        Message("assistant", ["hello"]),
        AgentResponseUpdate(role="assistant", contents=[Content.from_text("hello")]),
    ],
)
@mark.parametrize(
    "output_modes",
    [["text"], ["text/plain"], ["text/*"], [" TEXT/PLAIN "], ["application/json", "text/plain"]],
)
def test_a2a_from_run_emits_text_for_text_modes(result, output_modes: list[str]) -> None:
    parts = a2a_from_run(result, output_modes=output_modes)

    assert len(parts) == 1
    assert parts[0].WhichOneof("content") == "text"
    assert parts[0].text == "hello"


def test_a2a_from_run_preserves_empty_text_part() -> None:
    parts = a2a_from_run(Message("assistant", [Content.from_text("")]))

    assert len(parts) == 1
    assert parts[0].WhichOneof("content") == "text"
    assert parts[0].text == ""


def test_a2a_from_run_omits_unsupported_content() -> None:
    parts = a2a_from_run(
        Message(
            "assistant",
            [
                Content(type="function_call", call_id="call-1", name="get_weather", arguments="{}"),
                Content.from_function_result(
                    call_id="call-1",
                    result="Error: Function failed.",
                    exception="test-token-value at /srv/private/tool.py",
                ),
                Content.from_text("hello"),
            ],
        )
    )

    assert len(parts) == 1
    assert parts[0].text == "hello"
    assert "test-token-value" not in str([MessageToDict(part) for part in parts])


def test_a2a_from_run_omits_user_messages() -> None:
    assert a2a_from_run(AgentResponse(messages=[Message("user", ["omit me"])])) == []


def test_a2a_from_run_validates_advertised_output_modes() -> None:
    result = Message(
        "assistant",
        [Content.from_uri("https://example.com/image.png", media_type="image/png")],
    )

    with raises(ValueError, match="image/png"):
        a2a_from_run(result, output_modes=["text"])

    assert a2a_from_run(result, output_modes=["image/*"])[0].url == "https://example.com/image.png"


def test_a2a_from_run_parses_json_text_for_json_output_mode() -> None:
    parts = a2a_from_run(
        Message("assistant", ['{"answer":42}']),
        output_modes=["application/json"],
    )

    assert MessageToDict(parts[0].data) == {"answer": 42.0}

    with raises(ValueError, match="not valid JSON"):
        a2a_from_run(Message("assistant", ["not json"]), output_modes=["application/json"])


@mark.parametrize("output_mode", ["application/octet-stream", "text/markdown", "application/x-custom"])
def test_a2a_from_run_rejects_unsupported_text_conversion(output_mode: str) -> None:
    with raises(ValueError, match="cannot be converted"):
        a2a_from_run(Message("assistant", ["hello"]), output_modes=[output_mode])


def test_a2a_from_run_rejects_invalid_data_uri() -> None:
    content = Content("data", uri="not-a-data-uri", media_type="application/octet-stream")

    with raises(ValueError, match="base64 data URI"):
        a2a_from_run(Message("assistant", [content]))


def test_a2a_from_run_rejects_invalid_base64_data() -> None:
    content = Content(
        "data",
        uri="data:application/octet-stream;base64,not valid base64",
        media_type="application/octet-stream",
    )

    with raises(ValueError, match="invalid base64"):
        a2a_from_run(Message("assistant", [content]))


def test_a2a_to_workflow_run_validates_structured_input() -> None:
    data_part = Part()
    ParseDict({"text": "go", "repeat": 2}, data_part.data)

    value = a2a_to_workflow_run(
        A2AMessage(message_id="message-1", role=Role.ROLE_USER, parts=[Part(), data_part]),
        create_workflow(),
        input_modes=["application/json"],
    )

    assert value == WorkflowInput(text="go", repeat=2)


def test_a2a_to_workflow_run_rejects_invalid_structured_input() -> None:
    data_part = Part()
    ParseDict({"text": "go", "repeat": "not_a_number"}, data_part.data)

    with raises(ValueError, match="repeat"):
        a2a_to_workflow_run(
            A2AMessage(message_id="message-1", role=Role.ROLE_USER, parts=[data_part]),
            create_workflow(),
        )


@mark.parametrize("input_mode", ["text", "text/plain", "text/*"])
def test_a2a_to_workflow_run_supports_text_and_binary_inputs(input_mode: str) -> None:
    @executor(id="text")
    async def text_input(value: str, ctx: WorkflowContext[object, str]) -> None:
        await ctx.yield_output(value)

    @executor(id="binary")
    async def binary_input(value: bytes, ctx: WorkflowContext[object, bytes]) -> None:
        await ctx.yield_output(value)

    text_workflow = WorkflowBuilder(start_executor=text_input, output_from=[text_input]).build()
    binary_workflow = WorkflowBuilder(start_executor=binary_input, output_from=[binary_input]).build()

    assert (
        a2a_to_workflow_run(
            A2AMessage(message_id="text", role=Role.ROLE_USER, parts=[Part(text="hello")]),
            text_workflow,
            input_modes=[input_mode],
        )
        == "hello"
    )
    assert (
        a2a_to_workflow_run(
            A2AMessage(message_id="binary", role=Role.ROLE_USER, parts=[Part(raw=b"data")]),
            binary_workflow,
        )
        == b"data"
    )


def test_a2a_to_workflow_run_requires_one_compatible_part() -> None:
    @executor(id="text")
    async def text_input(value: str, ctx: WorkflowContext[object, str]) -> None:
        await ctx.yield_output(value)

    with raises(ValueError, match="exactly one compatible"):
        a2a_to_workflow_run(
            A2AMessage(
                message_id="message-1",
                role=Role.ROLE_USER,
                parts=[Part(text="one"), Part(text="two")],
            ),
            WorkflowBuilder(start_executor=text_input, output_from=[text_input]).build(),
        )


def test_a2a_from_workflow_run_converts_public_outputs() -> None:
    result = WorkflowRunResult([
        WorkflowEvent("output", "hello", executor_id="text"),
        WorkflowEvent("output", b"data", executor_id="binary"),
        WorkflowEvent("output", {"count": 2}, executor_id="structured"),
        WorkflowEvent(
            "output",
            AgentResponse(messages=[Message("assistant", ["from agent"])]),
            executor_id="agent",
        ),
    ])

    parts = a2a_from_workflow_run(result)

    assert parts[0].text == "hello"
    assert parts[1].raw == b"data"
    assert parts[1].media_type == "application/octet-stream"
    assert MessageToDict(parts[2].data) == {"count": 2.0}
    assert parts[3].text == "from agent"


@mark.parametrize("output_mode", ["text", "text/plain", "text/*"])
def test_a2a_from_workflow_run_serializes_structured_output_for_text_mode(output_mode: str) -> None:
    result = WorkflowRunResult([WorkflowEvent("output", {"count": 2}, executor_id="structured")])

    text_parts = a2a_from_workflow_run(result, output_modes=[output_mode])
    json_parts = a2a_from_workflow_run(result, output_modes=["application/json"])

    assert text_parts[0].text == '{"count":2}'
    assert MessageToDict(json_parts[0].data) == {"count": 2.0}


@mark.parametrize("output_modes", [["text/plain"], ["text/*"], ["text/plain", "application/json"]])
def test_a2a_from_workflow_run_emits_text_for_text_modes(output_modes: list[str]) -> None:
    result = WorkflowRunResult([WorkflowEvent("output", "hello", executor_id="text")])

    parts = a2a_from_workflow_run(result, output_modes=output_modes)

    assert len(parts) == 1
    assert parts[0].WhichOneof("content") == "text"
    assert parts[0].text == "hello"


def test_a2a_from_workflow_run_rejects_pending_input() -> None:
    result = WorkflowRunResult([
        WorkflowEvent.request_info(
            request_id="approval",
            source_executor_id="review",
            request_data={"question": "Approve?"},
            response_type=bool,
        )
    ])

    with raises(ValueError, match="requires external input"):
        a2a_from_workflow_run(result)
