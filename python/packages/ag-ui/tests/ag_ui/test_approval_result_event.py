# Copyright (c) Microsoft. All rights reserved.

"""Public event-stream tests for approval result projection."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from ag_ui.core import CustomEvent, RunFinishedEvent, TextMessageContentEvent, ToolCallResultEvent
from agent_framework import (
    AgentResponseUpdate,
    Content,
    FunctionInvocationContext,
    FunctionTool,
    Message,
    function_middleware,
)
from agent_framework.exceptions import UserInputRequiredException
from approval_resume_helpers import (  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]
    approval_status,
    approved_resume,
    in_run_agent,
)
from conftest import StubAgent  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

from agent_framework_ag_ui._agent import AgentConfig
from agent_framework_ag_ui._agent_run import run_agent_stream
from agent_framework_ag_ui._approval_lifecycle import ApprovalExecutionOwner, ApprovalStatus
from agent_framework_ag_ui._approval_state import InMemoryAGUIApprovalStateStore, approval_state_thread_id


def _weather_tool(executions: list[str]) -> FunctionTool:
    def get_weather(city: str) -> str:
        executions.append(city)
        return f"Sunny in {city}"

    return FunctionTool(
        name="get_weather",
        description="Get the weather for a city",
        func=get_weather,
        approval_mode="always_require",
    )


async def _run_resume(
    *,
    thread_id: str,
    calls: list[tuple[str, str]],
    decisions: list[tuple[str, bool]],
    executions: list[str],
) -> list[Any]:
    tool = _weather_tool(executions)
    agent = StubAgent(
        updates=[AgentResponseUpdate(contents=[Content.from_text(text="Done.")], role="assistant")],
        default_options={"tools": [tool]},
    )
    store = InMemoryAGUIApprovalStateStore()
    approval_thread_id = approval_state_thread_id(scope=None, thread_id=thread_id)
    for call_id, city in calls:
        store.register(
            owner=ApprovalExecutionOwner.LOCAL,
            thread_ids=[approval_thread_id],
            name="get_weather",
            arguments=json.dumps({"city": city}, sort_keys=True, separators=(",", ":")),
            request_id=call_id,
            interrupt_id=call_id,
        )

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Check the weather"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": json.dumps({"city": city})},
                }
                for call_id, city in calls
            ],
        },
    ]
    events: list[Any] = []
    async for event in run_agent_stream(
        {
            "thread_id": thread_id,
            "run_id": "resume-run",
            "messages": messages,
            "resume": [
                {"interruptId": call_id, "status": "resolved", "payload": {"accepted": accepted}}
                for call_id, accepted in decisions
            ],
        },
        agent,
        AgentConfig(),
        approval_state_store=store,
    ):
        events.append(event)
    return events


async def _run_custom_approval(
    tool: FunctionTool,
    *,
    function_invocation_kwargs: dict[str, Any] | None = None,
    default_additional_function_arguments: dict[str, Any] | None = None,
) -> tuple[list[Any], StubAgent]:
    agent = StubAgent(
        updates=[AgentResponseUpdate(contents=[Content.from_text(text="Done.")], role="assistant")],
        default_options={
            "tools": [tool],
            "additional_function_arguments": default_additional_function_arguments,
        },
    )
    store = InMemoryAGUIApprovalStateStore()
    approval_thread_id = approval_state_thread_id(scope=None, thread_id="thread-custom")
    store.register(
        owner=ApprovalExecutionOwner.LOCAL,
        thread_ids=[approval_thread_id],
        name=tool.name,
        arguments="{}",
        request_id="approval-custom",
        interrupt_id="call-custom",
    )
    events = [
        event
        async for event in run_agent_stream(
            {
                "thread_id": "thread-custom",
                "run_id": "resume-custom",
                "messages": [{"role": "user", "content": "Continue"}],
                "resume": [{"interruptId": "call-custom", "status": "resolved", "payload": {"approved": True}}],
            },
            agent,
            AgentConfig(),
            approval_state_store=store,
            function_invocation_kwargs=function_invocation_kwargs,
        )
    ]
    return events, agent


async def test_approved_call_emits_one_live_result_under_original_identity() -> None:
    executions: list[str] = []

    events = await _run_resume(
        thread_id="thread-approved",
        calls=[("call-weather", "Seattle")],
        decisions=[("call-weather", True)],
        executions=executions,
    )

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    assert executions == ["Seattle"]
    assert [(event.tool_call_id, event.content) for event in results] == [("call-weather", "Sunny in Seattle")]


async def test_approved_call_merges_function_invocation_kwargs_with_agent_defaults() -> None:
    """Static approval execution uses normal runtime/default precedence without run-kwarg leakage."""
    observed_kwargs: list[dict[str, Any]] = []

    def inspect_context(context: FunctionInvocationContext) -> str:
        observed_kwargs.append(dict(context.kwargs))
        return "inspected"

    events, _ = await _run_custom_approval(
        FunctionTool(name="inspect_context", description="Inspect context", func=inspect_context),
        function_invocation_kwargs={"runtime_only": "runtime", "shared": "runtime"},
        default_additional_function_arguments={"default_only": "default", "shared": "default"},
    )

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    assert observed_kwargs[0] == {
        "default_only": "default",
        "runtime_only": "runtime",
        "session": observed_kwargs[0]["session"],
        "shared": "default",
    }
    assert [(event.tool_call_id, event.content) for event in results] == [("call-custom", "inspected")]


async def test_rejected_call_does_not_execute_or_emit_live_result() -> None:
    executions: list[str] = []

    events = await _run_resume(
        thread_id="thread-rejected",
        calls=[("call-weather", "Seattle")],
        decisions=[("call-weather", False)],
        executions=executions,
    )

    assert executions == []
    assert not [event for event in events if getattr(event, "type", None) == "TOOL_CALL_RESULT"]


async def test_resolve_approval_responses_treats_non_boolean_decision_as_rejection() -> None:
    """A malformed decision completes the pending call as an explicit rejection."""
    executions: list[str] = []

    def guarded_write(value: str) -> str:
        executions.append(value)
        return f"wrote:{value}"

    tool = FunctionTool(name="guarded_write", description="Write", func=guarded_write)
    function_call = Content.from_function_call(
        call_id="call-bool",
        name="guarded_write",
        arguments={"value": "safe"},
    )
    response = Content.from_function_approval_response(
        approved=True,
        id="approval-bool",
        function_call=function_call,
    )
    response.approved = "true"  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    store = InMemoryAGUIApprovalStateStore()
    approval_thread_id = approval_state_thread_id(scope=None, thread_id="thread-bool")
    store.set_tool_approval_state(
        approval_thread_id,
        {"collected_approval_responses": [response]},
    )
    agent = StubAgent(
        updates=[AgentResponseUpdate(contents=[Content.from_text(text="Done.")], role="assistant")],
        default_options={"tools": [tool]},
    )

    events = [
        event
        async for event in run_agent_stream(
            {
                "thread_id": "thread-bool",
                "run_id": "run-bool",
                "messages": [{"role": "user", "content": "Continue"}],
            },
            agent,
            AgentConfig(),
            approval_state_store=store,
        )
    ]

    occurrence = store.lifecycle.occurrence_for_alias(
        thread_id=approval_thread_id,
        interrupt_id="approval-bool",
    )
    rejection_results = [
        content
        for message in agent.messages_received
        for content in message.contents
        if content.type == "function_result" and content.call_id == "call-bool"
    ]
    assert executions == []
    assert occurrence is not None
    assert occurrence.status is ApprovalStatus.REJECTED
    assert [(result.call_id, result.result) for result in rejection_results] == [
        ("call-bool", "Error: Tool call invocation was rejected by user.")
    ]
    assert not [event for event in events if getattr(event, "type", None) == "TOOL_CALL_RESULT"]


async def test_mixed_batch_preserves_approved_result_identity_and_order() -> None:
    executions: list[str] = []

    events = await _run_resume(
        thread_id="thread-mixed",
        calls=[("call-seattle", "Seattle"), ("call-portland", "Portland")],
        decisions=[("call-seattle", True), ("call-portland", False)],
        executions=executions,
    )

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    assert executions == ["Seattle"]
    assert [(event.tool_call_id, event.content) for event in results] == [("call-seattle", "Sunny in Seattle")]


@pytest.mark.parametrize("oauth", [False, True], ids=["user-input", "oauth"])
async def test_approval_follow_up_group_preserves_terminal_result_contract(oauth: bool) -> None:
    """OAuth has a paired terminal result; other follow-up input remains pending."""
    prompts = (
        [
            Content.from_oauth_consent_request(consent_link="https://example.com/first"),
            Content.from_oauth_consent_request(consent_link="https://example.com/second"),
        ]
        if oauth
        else [Content("text", text="Please provide more input.", user_input_request=True)]
    )

    def request_consent() -> str:
        raise UserInputRequiredException(contents=prompts)

    events, agent = await _run_custom_approval(
        FunctionTool(name="request_consent", description="Request consent", func=request_consent)
    )

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    if oauth:
        assert len(results) == 1
        assert results[0].tool_call_id == "call-custom"
        assert "OAuth consent is required" in results[0].content
        assert "https://" not in results[0].content
    else:
        assert not results
    requests = [
        content
        for message in agent.messages_received
        for content in message.contents
        if isinstance(content, Content) and content.user_input_request
    ]
    assert [(request.type, request.consent_link, request.text) for request in requests] == [
        (prompt.type, prompt.consent_link, prompt.text) for prompt in prompts
    ]


@pytest.mark.parametrize(
    ("pause", "owner", "settles"),
    [
        pytest.param("oauth", ApprovalExecutionOwner.LOCAL, True, id="oauth"),
        pytest.param("oauth", ApprovalExecutionOwner.DEFERRED, True, id="oauth-deferred-owner"),
        pytest.param("user-input", ApprovalExecutionOwner.LOCAL, False, id="user-input"),
        pytest.param("no-details", ApprovalExecutionOwner.LOCAL, True, id="no-details"),
    ],
)
async def test_in_run_approval_follow_up_settles_only_with_terminal_result(
    pause: str, owner: ApprovalExecutionOwner, settles: bool
) -> None:
    """A core Agent settles an approved call exactly when the loop pairs a terminal result with its pause."""
    consent_links = ["https://example.com/first", "https://example.com/second"]
    prompts_by_pause: dict[str, list[Content]] = {
        "oauth": [Content.from_oauth_consent_request(consent_link=link) for link in consent_links],
        "user-input": [Content("text", text="Please provide more input.", user_input_request=True)],
        "no-details": [],
    }
    prompts = prompts_by_pause[pause]

    def request_input() -> str:
        raise UserInputRequiredException(contents=prompts)

    model_requests: list[list[Message]] = []
    agent = in_run_agent(
        FunctionTool(name="request_input", description="Request input", func=request_input),
        model_requests=model_requests,
    )
    stream, store = approved_resume(agent, {"call-pause": "request_input"}, owner=owner)

    events = [event async for event in stream]

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    assert isinstance(events[-1], RunFinishedEvent)
    assert [event.tool_call_id for event in results] == (["call-pause"] if settles else [])
    assert approval_status(store, "call-pause") is (ApprovalStatus.SETTLED if settles else ApprovalStatus.PENDING)
    if pause == "oauth":
        assert "OAuth consent is required" in results[0].content
        assert "https://" not in results[0].content
        assert [
            event.value["consent_link"]
            for event in events
            if isinstance(event, CustomEvent) and event.name == "oauth_consent_request"
        ] == consent_links
        assert not model_requests


async def test_in_run_oauth_consent_preserves_approved_sibling_result() -> None:
    """An OAuth pause keeps the result of an approved sibling call in the same resume."""
    executions: list[str] = []

    def request_consent() -> str:
        raise UserInputRequiredException(
            contents=[Content.from_oauth_consent_request(consent_link="https://example.com/consent")]
        )

    def get_weather() -> str:
        executions.append("weather")
        return "Sunny"

    agent = in_run_agent(
        FunctionTool(name="request_consent", description="Request consent", func=request_consent),
        FunctionTool(name="get_weather", description="Get the weather", func=get_weather),
    )
    stream, store = approved_resume(agent, {"call-consent": "request_consent", "call-weather": "get_weather"})

    events = [event async for event in stream]

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    assert sorted(event.tool_call_id for event in results) == ["call-consent", "call-weather"]
    assert [event.content for event in results if event.tool_call_id == "call-weather"] == ["Sunny"]
    assert executions == ["weather"]
    assert approval_status(store, "call-consent") is ApprovalStatus.SETTLED
    assert approval_status(store, "call-weather") is ApprovalStatus.SETTLED


async def test_in_run_pause_settles_with_result_from_outer_function_middleware() -> None:
    """A result that outer function middleware substitutes for a pause settles the approved call."""

    def request_input() -> str:
        raise UserInputRequiredException(
            contents=[Content("text", text="Please provide more input.", user_input_request=True)]
        )

    @function_middleware
    async def resolve_pause(context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
        try:
            await call_next()
        except UserInputRequiredException:
            context.result = "resolved by policy"

    agent = in_run_agent(
        FunctionTool(name="request_input", description="Request input", func=request_input),
        middleware=[resolve_pause],
    )
    stream, store = approved_resume(agent, {"call-pause": "request_input"})

    events = [event async for event in stream]

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    assert [(event.tool_call_id, event.content) for event in results] == [("call-pause", "resolved by policy")]
    assert approval_status(store, "call-pause") is ApprovalStatus.SETTLED


async def test_in_run_pause_returns_to_pending_when_stream_closes_early() -> None:
    """A pause without a terminal result stays retryable when the client stops reading the run."""

    def request_input() -> str:
        raise UserInputRequiredException(
            contents=[Content("text", text="Please provide more input.", user_input_request=True)]
        )

    agent = in_run_agent(FunctionTool(name="request_input", description="Request input", func=request_input))
    stream, store = approved_resume(agent, {"call-pause": "request_input"})

    closed_after_pause = False
    async for event in stream:
        if isinstance(event, TextMessageContentEvent):
            closed_after_pause = True
            break
    await stream.aclose()

    assert closed_after_pause
    assert approval_status(store, "call-pause") is ApprovalStatus.PENDING


async def test_approval_execution_failure_emits_one_terminal_error_result() -> None:
    """An approved tool failure produces one deterministic terminal result."""

    def fail() -> str:
        raise RuntimeError("secret failure detail")

    events, _ = await _run_custom_approval(FunctionTool(name="fail", description="Fail", func=fail))

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    assert [(event.tool_call_id, event.content) for event in results] == [("call-custom", "Error: Function failed.")]


async def test_no_approval_path_emits_no_approval_specific_duplicate_result() -> None:
    """An ordinary provider tool result is projected once without approval bookkeeping."""
    agent = StubAgent(
        updates=[
            AgentResponseUpdate(
                contents=[Content.from_function_result(call_id="call-ordinary", result="ordinary result")],
                role="tool",
            )
        ]
    )

    events = [
        event
        async for event in run_agent_stream(
            {
                "thread_id": "thread-ordinary",
                "run_id": "run-ordinary",
                "messages": [{"role": "user", "content": "Run it"}],
            },
            agent,
            AgentConfig(),
        )
    ]

    results = [event for event in events if isinstance(event, ToolCallResultEvent)]
    assert [(event.tool_call_id, event.content) for event in results] == [("call-ordinary", "ordinary result")]
