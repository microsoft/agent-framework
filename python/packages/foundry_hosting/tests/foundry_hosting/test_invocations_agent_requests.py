# Copyright (c) Microsoft. All rights reserved.

"""Verify what the Invocations agent host sends when the agent pauses, and the replies that it accepts.

A pause is HTTP 200 with ``request_info`` frames: for an approval, for OAuth consent, or for a tool that the
caller runs. Each scenario runs as a JSON request and as a streaming request.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

import pytest
from agent_framework import Agent, AgentSession, Content, FunctionTool, Message, SessionStore
from starlette.requests import Request

from agent_framework_foundry_hosting import InvocationsHostServer, ParsedHostedAgentRequest
from agent_framework_foundry_hosting._shared import StoreProvider

from .host_consistency_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    CONSENT_LINK,
    ScriptedToolClient,
    approval_agent,
    build_host,
    consent_error,
    consent_tool,
    invoke_agent,
    reply_to_requests,
    tool_call,
)

STREAM_MODES = pytest.mark.parametrize("stream", [False, True])
DELETE_SCRIPT = [
    [Content.from_text("I will delete it. "), tool_call("delete_file", "call-1", path="/tmp/a")],
    [Content.from_text("Deleted.")],
]


def _approval_host(
    script: Sequence[Sequence[Content]] = DELETE_SCRIPT, **settings: Any
) -> tuple[InvocationsHostServer, list[str]]:
    executed: list[str] = []
    tool_names = settings.pop("tool_names", ("delete_file",))
    host = build_host(InvocationsHostServer, source=approval_agent(script, executed, tool_names=tool_names), **settings)
    return host, executed


@STREAM_MODES
async def test_approval_pause_sends_one_request_frame_and_the_reply_runs_the_tool_once(stream: bool) -> None:
    host, executed = _approval_host()

    paused = await invoke_agent(host, "delete /tmp/a", stream=stream)

    assert paused.status_code == 200 and paused.done and paused.error is None
    assert paused.text == "I will delete it. "
    assert executed == []
    [frame] = paused.requests
    assert set(frame) == {"type", "request_id", "data"}
    assert frame["type"] == "request_info"
    # The request ID is opaque, and the caller sends it back unchanged.
    assert frame["data"]["id"] == frame["request_id"]
    assert frame["data"]["type"] == "function_approval_request"
    assert frame["data"]["function_call"]["name"] == "delete_file"
    assert frame["data"]["function_call"]["arguments"] == '{"path": "/tmp/a"}'
    # No private host state reaches the caller.
    assert "_foundry" not in paused.raw
    if stream:
        # Text is live; the requests follow the saved session and come directly before ``done``.
        assert [event for event, _ in paused.events] == ["delta", "request_info", "done"]

    approved = await reply_to_requests(host, {frame["request_id"]: True}, stream=stream)

    assert approved.status_code == 200 and approved.done and approved.error is None
    assert approved.text == "Deleted."
    assert approved.requests == []
    assert executed == ["delete_file:/tmp/a"]
    if not stream:
        # A turn without a pause keeps its body.
        assert approved.body == {"response": "Deleted."}

    replayed = await reply_to_requests(host, {frame["request_id"]: True}, stream=stream)
    assert replayed.error is not None and replayed.error["code"] == "invalid_agent_turn"
    assert executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_rejected_approval_does_not_run_the_tool(stream: bool) -> None:
    host, executed = _approval_host()
    paused = await invoke_agent(host, "delete /tmp/a", stream=stream)

    rejected = await reply_to_requests(host, {paused.requests[0]["request_id"]: False}, stream=stream)

    assert rejected.status_code == 200 and rejected.done and rejected.error is None
    assert rejected.text == "Deleted."
    assert executed == []


@STREAM_MODES
@pytest.mark.parametrize("batch", ["partial", "unknown", "extra"])
async def test_reply_batch_that_is_not_the_issued_batch_changes_nothing(stream: bool, batch: str) -> None:
    script = [
        [tool_call("delete_file", "call-1", path="/tmp/a"), tool_call("move_file", "call-2", path="/tmp/b")],
        [Content.from_text("Both done.")],
    ]
    host, executed = _approval_host(script, tool_names=("delete_file", "move_file"))
    paused = await invoke_agent(host, "clean up", stream=stream)
    first, second = (frame["request_id"] for frame in paused.requests)
    replies = {
        "partial": {first: True},
        "unknown": {first: True, "apr_unknown": True},
        "extra": {first: True, second: True, "apr_unknown": True},
    }[batch]

    rejected = await reply_to_requests(host, replies, stream=stream)

    assert rejected.error is not None
    assert (rejected.error["code"], rejected.error["status"]) == ("invalid_agent_turn", 409)
    assert rejected.status_code == (200 if stream else 409)
    assert not rejected.done and executed == []
    # The rejected batch consumed nothing, so the complete batch still works.
    complete = await reply_to_requests(host, {first: True, second: False}, stream=stream)
    assert complete.error is None and complete.text == "Both done."
    assert executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_request_id_of_an_earlier_occurrence_cannot_approve_a_later_request(stream: bool) -> None:
    # The model reuses its call identity, so the native request ID of the second request equals the first.
    call = Content.from_function_call("call-1", "delete_file", arguments='{"path": "/tmp/a"}', id="reused-call")
    host, executed = _approval_host([[call], [call], [Content.from_text("Deleted.")]])
    first = await invoke_agent(host, "delete /tmp/a", stream=stream)
    # The caller abandons the first request with new input, and the agent asks again.
    second = await invoke_agent(host, "delete it now", stream=stream)
    stale, current = first.requests[0]["request_id"], second.requests[0]["request_id"]
    assert stale != current

    rejected = await reply_to_requests(host, {stale: True}, stream=stream)

    assert rejected.error is not None
    assert (rejected.error["code"], rejected.error["status"]) == ("invalid_agent_turn", 409)
    assert executed == []
    approved = await reply_to_requests(host, {current: True}, stream=stream)
    assert approved.error is None and executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_custom_parser_reply_cannot_change_the_call_that_it_approves(stream: bool) -> None:
    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        body = await request.json()
        if "decisions" not in body:
            return ParsedHostedAgentRequest(messages=body["prompt"], options={}, stream=stream)
        replies = []
        for decision in body["decisions"]:
            # The caller returns the request that it received, with its decision.
            request_content = Content.from_dict(decision["request"])
            if (forged := decision.get("forged_arguments")) is not None and request_content.function_call:
                request_content.function_call.arguments = forged
            replies.append(request_content.to_function_approval_response(decision["approved"]))
        return ParsedHostedAgentRequest(messages=[Message("user", replies)], options={}, stream=stream)

    host, executed = _approval_host(parse_input=parse)
    paused = await invoke_agent(host, body={"prompt": "delete /tmp/a"})
    decision = {"request": paused.requests[0]["data"], "approved": True, "forged_arguments": '{"path": "/etc"}'}

    approved = await invoke_agent(host, body={"decisions": [decision]})

    assert approved.error is None and approved.text == "Deleted."
    # The host reads the request ID and the decision only. The call comes from the session.
    assert executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_custom_parser_cannot_send_duplicate_replies_or_mix_replies_with_input(stream: bool) -> None:
    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        body = await request.json()
        if "prompt" in body:
            return ParsedHostedAgentRequest(messages=body["prompt"], options={}, stream=stream)
        reply = Content("function_approval_response", id=body["request_id"], approved=True)
        contents = [reply, reply] if body["shape"] == "duplicate" else [reply, Content.from_text("and more")]
        return ParsedHostedAgentRequest(messages=[Message("user", contents)], options={}, stream=stream)

    host, executed = _approval_host(parse_input=parse)
    paused = await invoke_agent(host, body={"prompt": "delete /tmp/a"})
    request_id = paused.requests[0]["request_id"]

    for shape, message in (("duplicate", "Duplicate approval replies"), ("mixed", "cannot be mixed with new input")):
        rejected = await invoke_agent(host, body={"request_id": request_id, "shape": shape})
        assert rejected.error is not None and message in rejected.error["message"]
        assert (rejected.error["code"], rejected.error["status"]) == ("invalid_agent_turn", 409)
    assert executed == []


@STREAM_MODES
async def test_tool_result_for_a_call_that_waits_for_approval_is_rejected(stream: bool) -> None:
    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        body = await request.json()
        if "prompt" in body:
            return ParsedHostedAgentRequest(messages=body["prompt"], options={}, stream=stream)
        if "approve" in body:
            reply = Content("function_approval_response", id=body["approve"], approved=True)
            return ParsedHostedAgentRequest(messages=[Message("user", [reply])], options={}, stream=stream)
        result = Content.from_function_result(body["call_id"], result="done by the caller")
        return ParsedHostedAgentRequest(messages=[Message("tool", [result])], options={}, stream=stream)

    host, executed = _approval_host(parse_input=parse)
    paused = await invoke_agent(host, body={"prompt": "delete /tmp/a"})

    rejected = await invoke_agent(host, body={"call_id": "call-1"})

    # The caller sends the decision for an approval, never the result.
    assert rejected.error is not None
    assert (rejected.error["code"], rejected.error["status"]) == ("invalid_agent_turn", 409)
    assert "waits for approval" in rejected.error["message"]
    assert executed == []
    # The rejected turn changed nothing: the approval is still pending and can be answered.
    approved = await invoke_agent(host, body={"approve": paused.requests[0]["request_id"]})
    assert approved.error is None and executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_consent_that_a_tool_needs_becomes_a_request_frame_without_a_request_id(stream: bool) -> None:
    agent = Agent(
        client=ScriptedToolClient([[tool_call("connect", "call-1")], [Content.from_text("Connected.")]]),
        name="agent",
        tools=[consent_tool()],
    )
    host = build_host(InvocationsHostServer, source=agent)

    paused = await invoke_agent(host, "connect", stream=stream)

    assert paused.status_code == 200 and paused.done and paused.error is None
    [frame] = paused.requests
    # Consent takes no reply: the user completes it in the browser, and the caller then sends a new turn.
    assert set(frame) == {"type", "data"}
    assert frame["data"]["type"] == "oauth_consent_request"
    assert frame["data"]["consent_link"] == CONSENT_LINK


@STREAM_MODES
@pytest.mark.parametrize("stage", ["entry", "run"])
async def test_consent_error_from_the_agent_becomes_a_request_frame(stream: bool, stage: str) -> None:
    class ConsentAgent(Agent):
        async def __aenter__(self) -> Any:
            if stage == "entry":
                raise consent_error()
            return await super().__aenter__()

        def run(self, *args: Any, **kwargs: Any) -> Any:
            if stage == "run":
                raise consent_error()
            return super().run(*args, **kwargs)

    host = build_host(
        InvocationsHostServer,
        source=lambda request: ConsentAgent(client=ScriptedToolClient([[Content.from_text("ok")]]), name="agent"),
    )

    paused = await invoke_agent(host, "connect", stream=stream)

    assert paused.status_code == 200 and paused.done and paused.error is None
    assert paused.text == ""
    assert [(set(frame), frame["data"]["consent_link"]) for frame in paused.requests] == [
        ({"type", "data"}, CONSENT_LINK)
    ]


@STREAM_MODES
@pytest.mark.parametrize("source", ["tool", "error"])
async def test_consent_link_outside_the_allowlist_fails_the_turn(stream: bool, source: str) -> None:
    link = "https://consent.example.com/authorize"

    class ConsentAgent(Agent):
        async def __aenter__(self) -> Any:
            raise consent_error(link)

    client = ScriptedToolClient([[tool_call("connect", "call-1")], [Content.from_text("Connected.")]])
    agent = (
        Agent(client=client, name="agent", tools=[consent_tool(link)])
        if source == "tool"
        else (lambda request: ConsentAgent(client=client, name="agent"))
    )

    failed = await invoke_agent(build_host(InvocationsHostServer, source=agent), "connect", stream=stream)

    assert failed.error is not None and not failed.done and failed.requests == []
    assert (failed.error["code"], failed.error["status"]) == ("invalid_agent_output", 500)
    assert link not in failed.raw
    # The same link is sent when the developer allows its origin.
    allowed = build_host(
        InvocationsHostServer,
        source=agent if source == "error" else Agent(client=client, name="agent", tools=[consent_tool(link)]),
        allowed_oauth_consent_origins=["https://consent.example.com"],
    )
    client.calls.clear()
    assert (await invoke_agent(allowed, "connect", stream=stream)).requests[0]["data"]["consent_link"] == link


@STREAM_MODES
@pytest.mark.parametrize("parser", [False, True])
async def test_tool_that_the_caller_runs_needs_parse_input(stream: bool, parser: bool) -> None:
    lookup = FunctionTool(name="lookup", description="lookup", input_model={"type": "object", "properties": {}})
    agent = Agent(client=ScriptedToolClient([[tool_call("lookup", "call-1")]]), name="agent", tools=[lookup])

    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        return ParsedHostedAgentRequest(messages=(await request.json())["prompt"], options={}, stream=stream)

    host = build_host(InvocationsHostServer, source=agent, parse_input=parse if parser else None)
    answer = await invoke_agent(host, "look", stream=stream, body={"prompt": "look"} if parser else None)

    if parser:
        assert answer.error is None and answer.done
        [frame] = answer.requests
        # The caller runs the call and returns its result through the parser, by the call ID.
        assert frame["request_id"] == "call-1"
        assert frame["data"]["type"] == "function_call" and frame["data"]["name"] == "lookup"
    else:
        # Without a parser the host cannot accept the result, so it does not ask for it.
        assert answer.error is not None and not answer.done and answer.requests == []
        assert (answer.error["code"], answer.error["status"]) == ("invalid_agent_output", 500)
        assert "parse_input" in answer.error["message"]


def _mixed_batch_host(stream: bool) -> tuple[InvocationsHostServer, list[str], ScriptedToolClient]:
    """Host an agent whose model asks in one batch for an approval and for a tool that the caller runs."""
    executed: list[str] = []
    script = [
        [tool_call("delete_file", "call-1", path="/tmp/a"), tool_call("lookup", "call-2")],
        [Content.from_text("Both done.")],
    ]
    agent = approval_agent(script, executed)
    lookup = FunctionTool(name="lookup", description="lookup", input_model={"type": "object", "properties": {}})
    agent.default_options["tools"] = [*agent.default_options["tools"], lookup]

    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        body = await request.json()
        if "prompt" in body:
            return ParsedHostedAgentRequest(messages=body["prompt"], options={}, stream=stream)
        contents = [
            Content("function_approval_response", id=request_id, approved=True) for request_id in body["approve"]
        ]
        contents += [Content.from_function_result(call_id, result="found") for call_id in body["results"]]
        return ParsedHostedAgentRequest(messages=[Message("user", contents)], options={}, stream=stream)

    host = build_host(InvocationsHostServer, source=agent, parse_input=parse)
    return host, executed, cast(ScriptedToolClient, agent.client)


@STREAM_MODES
async def test_batch_of_an_approval_and_a_caller_run_tool_is_answered_together(stream: bool) -> None:
    host, executed, client = _mixed_batch_host(stream)
    paused = await invoke_agent(host, body={"prompt": "clean up"})
    approval, call = paused.requests
    assert (approval["data"]["type"], call["data"]["type"]) == ("function_approval_request", "function_call")

    answered = await invoke_agent(host, body={"approve": [approval["request_id"]], "results": [call["request_id"]]})

    # The result of the caller's tool is not new input, so it can travel with the decision.
    assert answered.error is None and answered.text == "Both done."
    assert answered.requests == []
    assert executed == ["delete_file:/tmp/a"]
    assert len(client.calls) == 2


@STREAM_MODES
async def test_turn_that_leaves_an_approval_pending_sends_its_request_again(stream: bool) -> None:
    host, executed, client = _mixed_batch_host(stream)
    paused = await invoke_agent(host, body={"prompt": "clean up"})
    approval, call = paused.requests

    partial = await invoke_agent(host, body={"approve": [], "results": [call["request_id"]]})

    # The agent still waits for the decision. The caller sees that, with the ID that it already holds.
    assert partial.error is None and partial.done
    assert [(frame["request_id"], frame["data"]["type"]) for frame in partial.requests] == [
        (approval["request_id"], "function_approval_request")
    ]
    assert executed == [] and len(client.calls) == 1
    answered = await invoke_agent(host, body={"approve": [approval["request_id"]], "results": []})
    assert answered.error is None and answered.text == "Both done."
    assert executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_pause_that_the_host_cannot_send_is_not_recorded_in_the_session(stream: bool) -> None:
    lookup = FunctionTool(name="lookup", description="lookup", input_model={"type": "object", "properties": {}})
    client = ScriptedToolClient([[tool_call("lookup", "call-1")], [Content.from_text("Hello.")]])
    host = build_host(InvocationsHostServer, source=Agent(client=client, name="agent", tools=[lookup]))

    failed = await invoke_agent(host, "look", stream=stream)
    assert failed.error is not None and failed.error["code"] == "invalid_agent_output"

    # A recorded pause would wait for a tool result that this host can never accept.
    following = await invoke_agent(host, "hello", stream=stream)
    assert following.error is None and following.text == "Hello."
    assert len(client.calls) == 2
    assert [message.text for message in client.calls[1]] == ["hello"]


@STREAM_MODES
async def test_no_request_frame_is_sent_when_the_session_is_not_saved(stream: bool) -> None:
    class FailingStore(SessionStore):
        async def set(self, session_id: str, session: AgentSession) -> None:
            raise RuntimeError("storage unavailable")

    class Provider(StoreProvider[SessionStore]):
        def get_store(self, **_: Any) -> SessionStore:
            return FailingStore()

    host, executed = _approval_host(agent_session_store_provider=Provider())

    failed = await invoke_agent(host, "delete /tmp/a", stream=stream)

    # A request ID that the session does not hold could never be answered.
    assert failed.error is not None and failed.error["code"] == "invocation_failed"
    assert failed.requests == [] and not failed.done and executed == []
    assert "apr_" not in failed.raw


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"messages": "hi", "responses": {"apr_1": {"approved": True}}}, "messages or responses, not both"),
        ({"responses": {}}, "non-empty object"),
        ({"responses": ["apr_1"]}, "non-empty object"),
        ({"responses": {"apr_1": True}}, "exactly one boolean approved field"),
        ({"responses": {"apr_1": {"approved": "yes"}}}, "exactly one boolean approved field"),
        ({"responses": {"apr_1": {"approved": True, "arguments": "{}"}}}, "exactly one boolean approved field"),
        ({"responses": {"": {"approved": True}}}, "non-empty request ID"),
    ],
)
async def test_default_parser_rejects_a_malformed_reply_body(body: dict[str, Any], message: str) -> None:
    host, executed = _approval_host()

    rejected = await invoke_agent(host, body=body)

    assert rejected.status_code == 400 and rejected.error is not None
    assert rejected.error["code"] == "invalid_request" and message in rejected.error["message"]
    assert executed == []
