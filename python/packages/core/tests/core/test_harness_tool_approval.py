# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import json
import logging
import warnings
from collections.abc import Awaitable, Callable, MutableSequence
from contextlib import nullcontext
from datetime import timedelta
from enum import Enum
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import create_model

from agent_framework import (
    DEFAULT_TOOL_APPROVAL_SOURCE_ID,
    Agent,
    AgentContext,
    AgentMiddleware,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    ContextProvider,
    FileHistoryProvider,
    FunctionInvocationContext,
    FunctionMiddleware,
    FunctionTool,
    InMemoryHistoryProvider,
    Message,
    ResponseStream,
    SessionContext,
    SupportsAgentRun,
    ToolApprovalMiddleware,
    ToolApprovalRule,
    ToolApprovalState,
    create_always_approve_tool_response,
    create_always_approve_tool_with_arguments_response,
    tool,
)
from agent_framework._feature_stage import ExperimentalWarning
from agent_framework._types import _get_operation_state, _set_operation_state
from agent_framework.security import (
    PRINCIPAL_METADATA_KEY,
    ConfidentialityLabel,
    ContentLabel,
    IntegrityLabel,
    LabelTrackingFunctionMiddleware,
    PolicyEnforcementFunctionMiddleware,
)

from .conftest import MockBaseChatClient


def _approval_requests(messages: list[Message]) -> list[Content]:
    return [
        content for message in messages for content in message.contents if content.type == "function_approval_request"
    ]


def _function_call(request: Content) -> Content:
    assert request.function_call is not None
    return request.function_call


def test_tool_approval_rule_preserves_tool_name_whitespace() -> None:
    """Tool approval rules must preserve the exact approved tool identity."""
    rule = ToolApprovalRule("run_shell ")

    assert rule.tool_name == "run_shell "
    assert ToolApprovalRule.from_dict(rule.to_dict()).tool_name == "run_shell "


class _MarkUntrusted(FunctionMiddleware):
    async def process(
        self,
        context: FunctionInvocationContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        context.metadata["context_label"] = ContentLabel(integrity=IntegrityLabel.UNTRUSTED)
        await call_next()


async def test_manual_fides_no_session_does_not_make_approval_authoritative(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Run-local FIDES state must not make ordinary no-session approval authoritative."""
    calls: list[str] = []

    @tool(name="approved_tool", approval_mode="always_require")
    def approved_tool() -> str:
        calls.append("approved")
        return "approved"

    @tool(name="safe_tool")
    def safe_tool() -> str:
        calls.append("safe")
        return "safe"

    agent = Agent(
        client=chat_client_base,
        tools=[approved_tool, safe_tool],
        middleware=[LabelTrackingFunctionMiddleware(), PolicyEnforcementFunctionMiddleware()],
    )
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="approved-call",
                        name="approved_tool",
                        arguments="{}",
                        id="approved-occurrence",
                    ),
                    Content.from_function_call(
                        call_id="safe-call",
                        name="safe_tool",
                        arguments="{}",
                        id="safe-occurrence",
                    ),
                ],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["done"])),
    ]

    first = await agent.run("request approval")
    assert {request.id for request in first.user_input_requests} == {
        "approved-occurrence",
        "safe-occurrence",
    }
    resumed = await agent.run(
        Message(
            role="user",
            contents=[request.to_function_approval_response(True) for request in first.user_input_requests],
        )
    )

    assert calls == []
    assert [(message.role, [content.type for content in message.contents]) for message in resumed.messages] == [
        ("assistant", ["text"]),
    ]


async def test_sessionless_approval_resume_with_context_provider_is_not_authoritative(
    chat_client_base: MockBaseChatClient,
) -> None:
    """A framework-created context-provider session must not become approval authority."""
    calls: list[str] = []

    class NoOpContextProvider(ContextProvider):
        pass

    @tool(name="approved_tool", approval_mode="always_require")
    def approved_tool() -> str:
        calls.append("approved")
        return "approved"

    agent = Agent(
        client=chat_client_base,
        tools=[approved_tool],
        context_providers=[NoOpContextProvider("context")],
    )
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="approved-call",
                        name="approved_tool",
                        arguments="{}",
                        id="approved-occurrence",
                    )
                ],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["done"])),
    ]

    first = await agent.run("request approval")
    approval_request = first.user_input_requests[0]
    resumed = await agent.run([
        Message(role="user", contents=["request approval"]),
        *first.messages,
        Message(role="user", contents=[approval_request.to_function_approval_response(True)]),
    ])

    assert calls == []
    assert [(message.role, [content.type for content in message.contents]) for message in resumed.messages] == [
        ("assistant", ["text"]),
    ]


async def test_framework_created_session_becomes_authoritative_when_reused_by_caller(
    chat_client_base: MockBaseChatClient,
) -> None:
    """A retained framework session must fail closed when later supplied explicitly."""
    calls: list[int] = []
    retained_sessions: list[AgentSession] = []

    class RetainingContextProvider(ContextProvider):
        async def before_run(
            self,
            *,
            agent: SupportsAgentRun,
            session: AgentSession,
            context: SessionContext,
            state: dict[str, Any],
        ) -> None:
            del agent, context, state
            retained_sessions.append(session)

    @tool(name="approved_tool", approval_mode="always_require")
    def approved_tool(value: int) -> str:
        calls.append(value)
        return "approved"

    agent = Agent(
        client=chat_client_base,
        tools=[approved_tool],
        context_providers=[RetainingContextProvider("context")],
    )
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="approved-call",
                        name="approved_tool",
                        arguments={"value": 1},
                        id="approved-occurrence",
                    )
                ],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["done"])),
    ]

    first = await agent.run("request approval")
    assert calls == []
    assert "tool_approval" not in retained_sessions[0].state
    approval_request = first.user_input_requests[0]
    original_call = _function_call(approval_request)
    assert original_call.call_id is not None
    assert original_call.name is not None
    assert approval_request.id is not None
    tampered_call = Content.from_function_call(
        call_id=original_call.call_id,
        name=original_call.name,
        arguments={"value": 999},
        id=original_call.id,
    )
    tampered_response = Content.from_function_approval_response(
        approved=True,
        id=approval_request.id,
        function_call=tampered_call,
    )

    await agent.run(
        [
            Message(role="user", contents=["request approval"]),
            *first.messages,
            Message(role="user", contents=[tampered_response]),
        ],
        session=retained_sessions[0],
    )

    assert calls == []
    assert retained_sessions[1] is retained_sessions[0]


class _StringApprovalValue(str, Enum):
    ALPHA = "alpha"


class _IntApprovalValue(int, Enum):
    ONE = 1


@pytest.mark.parametrize("max_iterations", [3], indirect=True)
async def test_manual_fides_no_session_uses_isolated_run_scope(
    chat_client_base: MockBaseChatClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual FIDES middleware shares one run scope without leaking it to a later run."""
    monkeypatch.setattr(
        "agent_framework.security.uuid.uuid4",
        lambda: UUID("01234567-89ab-cdef-0123-456789abcdef"),
    )
    hidden_id = "var_0123456789abcdef"
    received: list[str] = []
    run_sessions: list[AgentSession | None] = []

    @tool(name="untrusted_source", additional_properties={"source_integrity": "untrusted"})
    def untrusted_source(ctx: FunctionInvocationContext) -> str:
        run_sessions.append(ctx.session)
        return "hidden payload"

    @tool(
        name="forward_sink",
        additional_properties={"accepts_untrusted": True, "source_integrity": "trusted"},
    )
    def forward_sink(value: str, ctx: FunctionInvocationContext) -> str:
        run_sessions.append(ctx.session)
        received.append(value)
        return "sent"

    tracker = LabelTrackingFunctionMiddleware()
    policy = PolicyEnforcementFunctionMiddleware()
    agent = Agent(
        client=chat_client_base,
        tools=[untrusted_source, forward_sink],
        middleware=[tracker, policy],
    )
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="source-call",
                        name="untrusted_source",
                        arguments="{}",
                    )
                ],
            )
        ),
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="forward-same-run",
                        name="forward_sink",
                        arguments={"value": f"[{hidden_id}]"},
                    )
                ],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["first done"])),
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="forward-next-run",
                        name="forward_sink",
                        arguments={"value": f"[{hidden_id}]"},
                    )
                ],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["second done"])),
    ]

    first = await agent.run("first run")
    second = await agent.run("second run")

    assert first.text == "first done"
    assert second.text == "second done"
    assert received == ["hidden payload", f"[{hidden_id}]"]
    assert run_sessions[0] is not None
    assert run_sessions[0] is run_sessions[1]
    assert run_sessions[2] is not None
    assert run_sessions[2] is not run_sessions[0]
    assert tracker.list_variables() == []


@pytest.mark.parametrize(
    ("enum_type", "wire_value", "expected"),
    [
        pytest.param(_StringApprovalValue, "alpha", _StringApprovalValue.ALPHA, id="string-enum"),
        pytest.param(_IntApprovalValue, 1, _IntApprovalValue.ONE, id="int-enum"),
    ],
)
@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_policy_approval_resume_supports_enum_arguments(
    chat_client_base: MockBaseChatClient,
    monkeypatch: pytest.MonkeyPatch,
    enum_type: type[Enum],
    wire_value: str | int,
    expected: Enum,
    streaming: bool,
) -> None:
    """Strict approval binding accepts Pydantic-validated string and integer enums."""
    input_model = create_model("PolicyEnumArguments", value=(enum_type, ...))
    received: list[Enum] = []

    def guarded_enum(value: Enum) -> str:
        received.append(value)
        return "approved enum"

    guarded_tool = FunctionTool(
        func=guarded_enum,
        name="guarded_enum",
        description="Use one enum value",
        input_model=input_model,
    )
    policy = PolicyEnforcementFunctionMiddleware(approval_on_violation=True)
    agent = Agent(
        client=chat_client_base,
        tools=[guarded_tool],
        middleware=[_MarkUntrusted(), policy],
        context_providers=[InMemoryHistoryProvider()],
    )
    session = AgentSession(session_id=f"enum-policy-{enum_type.__name__}-{streaming}")
    function_call = Content.from_function_call(
        call_id="enum-call",
        name="guarded_enum",
        arguments={"value": wire_value},
        id="enum-occurrence",
    )
    captured_model_calls: list[list[Message]] = []

    if streaming:
        original_stream = chat_client_base._get_streaming_response

        def capture_stream(
            *,
            messages: MutableSequence[Message],
            options: dict[str, Any],
            **kwargs: Any,
        ) -> Any:
            captured_model_calls.append([Message.from_dict(message.to_dict()) for message in messages])
            return original_stream(messages=messages, options=options, **kwargs)

        monkeypatch.setattr(chat_client_base, "_get_streaming_response", capture_stream)
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=[function_call])],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])],
        ]
        first_stream = agent.run("run enum", stream=True, session=session)
        first_updates = [update async for update in first_stream]
        first_response = await first_stream.get_final_response()
        assert [content.type for update in first_updates for content in update.contents] == [
            "function_call",
            "function_approval_request",
        ]
    else:
        original_response = chat_client_base._get_non_streaming_response

        async def capture_response(
            *,
            messages: MutableSequence[Message],
            options: dict[str, Any],
            **kwargs: Any,
        ) -> ChatResponse:
            captured_model_calls.append([Message.from_dict(message.to_dict()) for message in messages])
            return await original_response(messages=messages, options=options, **kwargs)

        monkeypatch.setattr(chat_client_base, "_get_non_streaming_response", capture_response)
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=[function_call])),
            ChatResponse(messages=Message(role="assistant", contents=["done"])),
        ]
        first_response = await agent.run("run enum", session=session)

    assert received == []
    request = first_response.user_input_requests[0]
    assert request.id == "enum-occurrence"

    if streaming:
        resumed_stream = agent.run(request.to_function_approval_response(True), stream=True, session=session)
        resumed_updates = [update async for update in resumed_stream]
        resumed = await resumed_stream.get_final_response()
        assert [
            (update.role, [content.type for content in update.contents])
            for update in resumed_updates
            if update.contents
        ] == [
            ("tool", ["function_result"]),
            ("assistant", ["text"]),
        ]
    else:
        resumed = await agent.run(request.to_function_approval_response(True), session=session)

    assert received == [expected]
    assert [(message.role, [content.type for content in message.contents]) for message in resumed.messages] == [
        ("tool", ["function_result"]),
        ("assistant", ["text"]),
    ]
    result = resumed.messages[0].contents[0]
    assert result.call_id == "enum-call"
    model_contents = [content for message in captured_model_calls[-1] for content in message.contents]
    model_calls = [content for content in model_contents if content.type == "function_call"]
    model_results = [content for content in model_contents if content.type == "function_result"]
    assert [content.call_id for content in model_calls] == ["enum-call"]
    assert [content.call_id for content in model_results] == ["enum-call"]
    assert not any(content.type.startswith("function_approval_") for content in model_contents)


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_changed_hidden_snapshot_requires_visible_second_approval(
    chat_client_base: MockBaseChatClient,
    monkeypatch: pytest.MonkeyPatch,
    streaming: bool,
) -> None:
    """A changed resolved snapshot surfaces a persisted replacement before executing once."""
    received: list[str] = []

    @tool(name="guarded_sink")
    def guarded_sink(value: str) -> str:
        received.append(value)
        return "approved hidden value"

    tracker = LabelTrackingFunctionMiddleware()
    policy = PolicyEnforcementFunctionMiddleware(approval_on_violation=True)
    session = AgentSession(session_id=f"changed-hidden-{streaming}")
    variable_id = tracker.get_variable_store(session).store(
        "original",
        ContentLabel(integrity=IntegrityLabel.UNTRUSTED),
    )
    agent = Agent(
        client=chat_client_base,
        tools=[guarded_sink],
        middleware=[tracker, policy],
        context_providers=[InMemoryHistoryProvider()],
    )
    function_call = Content.from_function_call(
        call_id="hidden-call",
        name="guarded_sink",
        arguments={"value": f"[{variable_id}]"},
        id="hidden-occurrence",
    )
    captured_model_calls: list[list[Message]] = []

    if streaming:
        original_stream = chat_client_base._get_streaming_response

        def capture_stream(
            *,
            messages: MutableSequence[Message],
            options: dict[str, Any],
            **kwargs: Any,
        ) -> Any:
            captured_model_calls.append([Message.from_dict(message.to_dict()) for message in messages])
            return original_stream(messages=messages, options=options, **kwargs)

        monkeypatch.setattr(chat_client_base, "_get_streaming_response", capture_stream)
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=[function_call])],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("ignored stale replay")])],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("later")])],
        ]
        first_stream = agent.run("run hidden", stream=True, session=session)
        _ = [update async for update in first_stream]
        first = await first_stream.get_final_response()
    else:
        original_response = chat_client_base._get_non_streaming_response

        async def capture_response(
            *,
            messages: MutableSequence[Message],
            options: dict[str, Any],
            **kwargs: Any,
        ) -> ChatResponse:
            captured_model_calls.append([Message.from_dict(message.to_dict()) for message in messages])
            return await original_response(messages=messages, options=options, **kwargs)

        monkeypatch.setattr(chat_client_base, "_get_non_streaming_response", capture_response)
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=[function_call])),
            ChatResponse(messages=Message(role="assistant", contents=["ignored stale replay"])),
            ChatResponse(messages=Message(role="assistant", contents=["done"])),
            ChatResponse(messages=Message(role="assistant", contents=["later"])),
        ]
        first = await agent.run("run hidden", session=session)

    original_request = first.user_input_requests[0]
    security_state = session.state["__agent_framework_fides_security__"]
    security_state["variables"][variable_id]["content"] = json.dumps("changed")

    if streaming:
        stale_stream = agent.run(
            original_request.to_function_approval_response(True),
            stream=True,
            session=session,
        )
        stale_updates = [update async for update in stale_stream]
        stale = await stale_stream.get_final_response()
        assert [
            (update.role, [content.type for content in update.contents]) for update in stale_updates if update.contents
        ] == [
            ("assistant", ["function_approval_request"]),
        ]
    else:
        stale = await agent.run(original_request.to_function_approval_response(True), session=session)

    assert received == []
    assert chat_client_base.call_count == 1
    replacement = stale.user_input_requests[0]
    assert replacement.id != original_request.id
    assert replacement.function_call is not None
    assert original_request.function_call is not None
    assert replacement.function_call.id == original_request.function_call.id
    assert replacement.function_call.call_id == original_request.function_call.call_id
    pending = session.state["tool_approval"]["pending_approval_requests"]
    assert [snapshot["id"] for snapshot in pending] == [replacement.id]

    if streaming:
        replay_stream = agent.run(
            original_request.to_function_approval_response(True),
            stream=True,
            session=session,
        )
        _ = [update async for update in replay_stream]
        await replay_stream.get_final_response()
    else:
        await agent.run(original_request.to_function_approval_response(True), session=session)

    assert received == []
    assert [snapshot["id"] for snapshot in session.state["tool_approval"]["pending_approval_requests"]] == [
        replacement.id
    ]

    if streaming:
        approved_stream = agent.run(
            replacement.to_function_approval_response(True),
            stream=True,
            session=session,
        )
        approved_updates = [update async for update in approved_stream]
        approved = await approved_stream.get_final_response()
        assert [
            (update.role, [content.type for content in update.contents])
            for update in approved_updates
            if update.contents
        ] == [
            ("tool", ["function_result"]),
            ("assistant", ["text"]),
        ]
    else:
        approved = await agent.run(replacement.to_function_approval_response(True), session=session)

    assert received == ["changed"]
    assert chat_client_base.call_count == 3
    assert [(message.role, [content.type for content in message.contents]) for message in approved.messages] == [
        ("tool", ["function_result"]),
        ("assistant", ["text"]),
    ]
    model_contents = [content for message in captured_model_calls[-1] for content in message.contents]
    assert [content.type for content in model_contents].count("function_call") == 1
    assert [content.type for content in model_contents].count("function_result") == 1
    assert not any(content.type.startswith("function_approval_") for content in model_contents)


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_principal_change_requires_visible_second_approval(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
) -> None:
    """A principal change persists one replacement request before execution."""
    received: list[str] = []

    def principals(user_id: str) -> list[dict[str, str]]:
        return [{"tenant_id": "tenant-a", "user_id": user_id}]

    @tool(
        name="identity_sink",
        additional_properties={
            "max_allowed_confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: principals("user-c"),
        },
    )
    def identity_sink(value: str) -> str:
        received.append(value)
        return "sent"

    tracker = LabelTrackingFunctionMiddleware()
    policy = PolicyEnforcementFunctionMiddleware(approval_on_violation=True)
    session = AgentSession(session_id=f"principal-change-{streaming}")
    tracker._scope_for_session(session).context_label = ContentLabel(
        confidentiality=ConfidentialityLabel.USER_IDENTITY,
        metadata={PRINCIPAL_METADATA_KEY: principals("user-a")},
    )
    agent = Agent(
        client=chat_client_base,
        tools=[identity_sink],
        middleware=[tracker, policy],
        context_providers=[InMemoryHistoryProvider()],
    )
    function_call = Content.from_function_call(
        call_id="principal-call",
        name="identity_sink",
        arguments={"value": "payload"},
        id="principal-occurrence",
    )

    if streaming:
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=[function_call])],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])],
        ]
        first_stream = agent.run("send identity data", stream=True, session=session)
        _ = [update async for update in first_stream]
        first = await first_stream.get_final_response()
    else:
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=[function_call])),
            ChatResponse(messages=Message(role="assistant", contents=["done"])),
        ]
        first = await agent.run("send identity data", session=session)

    original_request = first.user_input_requests[0]
    tracker._scope_for_session(session).context_label = ContentLabel(
        confidentiality=ConfidentialityLabel.USER_IDENTITY,
        metadata={PRINCIPAL_METADATA_KEY: principals("user-b")},
    )

    if streaming:
        stale_stream = agent.run(
            original_request.to_function_approval_response(True),
            stream=True,
            session=session,
        )
        stale_updates = [update async for update in stale_stream]
        stale = await stale_stream.get_final_response()
        assert [
            (update.role, [content.type for content in update.contents]) for update in stale_updates if update.contents
        ] == [
            ("assistant", ["function_approval_request"]),
        ]
    else:
        stale = await agent.run(original_request.to_function_approval_response(True), session=session)

    assert received == []
    assert chat_client_base.call_count == 1
    replacement = stale.user_input_requests[0]
    assert replacement.id != original_request.id
    assert replacement.function_call is not None
    assert original_request.function_call is not None
    assert replacement.function_call.id == original_request.function_call.id
    pending = session.state["tool_approval"]["pending_approval_requests"]
    assert [snapshot["id"] for snapshot in pending] == [replacement.id]

    if streaming:
        approved_stream = agent.run(
            replacement.to_function_approval_response(True),
            stream=True,
            session=session,
        )
        approved_updates = [update async for update in approved_stream]
        approved = await approved_stream.get_final_response()
        assert [
            (update.role, [content.type for content in update.contents])
            for update in approved_updates
            if update.contents
        ] == [
            ("tool", ["function_result"]),
            ("assistant", ["text"]),
        ]
    else:
        approved = await agent.run(replacement.to_function_approval_response(True), session=session)

    assert received == ["payload"]
    assert chat_client_base.call_count == 2
    assert [(message.role, [content.type for content in message.contents]) for message in approved.messages] == [
        ("tool", ["function_result"]),
        ("assistant", ["text"]),
    ]


async def test_replacement_approval_preserves_unanswered_reused_call_id_sibling(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Replacing one approval must not discard an unanswered sibling occurrence."""
    calls = 0

    @tool(name="guarded_sink")
    def guarded_sink(value: str) -> str:
        nonlocal calls
        calls += 1
        return value

    tracker = LabelTrackingFunctionMiddleware()
    policy = PolicyEnforcementFunctionMiddleware(approval_on_violation=True)
    session = AgentSession(session_id="replacement-sibling")
    first_variable = tracker.get_variable_store(session).store(
        "first",
        ContentLabel(integrity=IntegrityLabel.UNTRUSTED),
    )
    second_variable = tracker.get_variable_store(session).store(
        "second",
        ContentLabel(integrity=IntegrityLabel.UNTRUSTED),
    )
    agent = Agent(
        client=chat_client_base,
        tools=[guarded_sink],
        middleware=[tracker, policy],
        context_providers=[InMemoryHistoryProvider()],
    )
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="reused-call",
                        name="guarded_sink",
                        arguments={"value": f"[{first_variable}]"},
                        id="first-occurrence",
                    ),
                    Content.from_function_call(
                        call_id="reused-call",
                        name="guarded_sink",
                        arguments={"value": f"[{second_variable}]"},
                        id="second-occurrence",
                    ),
                ],
            )
        )
    ]

    first = await agent.run("run both", session=session)
    first_request = next(request for request in first.user_input_requests if request.id == "first-occurrence")
    second_request = next(request for request in first.user_input_requests if request.id == "second-occurrence")
    security_state = session.state["__agent_framework_fides_security__"]
    security_state["variables"][first_variable]["content"] = json.dumps("changed")

    resumed = await agent.run(first_request.to_function_approval_response(True), session=session)

    assert calls == 0
    replacement = next(
        request
        for request in resumed.user_input_requests
        if request.function_call is not None and request.function_call.id == "first-occurrence"
    )
    assert replacement.id != first_request.id
    assert second_request in resumed.user_input_requests
    pending_ids = {snapshot["id"] for snapshot in session.state["tool_approval"]["pending_approval_requests"]}
    assert pending_ids == {replacement.id, second_request.id}


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_dynamic_policy_approval_partitions_safe_sibling_result_roles(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
) -> None:
    """A safe sibling result remains tool-role when dynamic policy asks for approval."""
    safe_calls = 0
    guarded_values: list[str] = []

    @tool(name="safe_tool", additional_properties={"source_integrity": "trusted"})
    def safe_tool() -> str:
        nonlocal safe_calls
        safe_calls += 1
        return "safe result"

    @tool(name="guarded_sink", additional_properties={"source_integrity": "trusted"})
    def guarded_sink(value: str) -> str:
        guarded_values.append(value)
        return "guarded result"

    tracker = LabelTrackingFunctionMiddleware()
    policy = PolicyEnforcementFunctionMiddleware(approval_on_violation=True)
    session = AgentSession(session_id=f"mixed-policy-{streaming}")
    variable_id = tracker.get_variable_store(session).store(
        "hidden payload",
        ContentLabel(integrity=IntegrityLabel.UNTRUSTED),
    )
    agent = Agent(
        client=chat_client_base,
        tools=[safe_tool, guarded_sink],
        middleware=[tracker, policy],
        context_providers=[InMemoryHistoryProvider()],
    )
    calls = [
        Content.from_function_call(call_id="safe-call", name="safe_tool", arguments="{}", id="safe-occurrence"),
        Content.from_function_call(
            call_id="guarded-call",
            name="guarded_sink",
            arguments={"value": f"[{variable_id}]"},
            id="guarded-occurrence",
        ),
    ]

    if streaming:
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=calls)],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])],
        ]
        first_stream = agent.run("run mixed", stream=True, session=session)
        first_updates = [update async for update in first_stream]
        first = await first_stream.get_final_response()
        generated_updates = [
            (update.role, [content.type for content in update.contents])
            for update in first_updates
            if any(content.type in {"function_result", "function_approval_request"} for content in update.contents)
        ]
        assert generated_updates == [
            ("tool", ["function_result"]),
            ("assistant", ["function_approval_request"]),
        ]
    else:
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=calls)),
            ChatResponse(messages=Message(role="assistant", contents=["done"])),
        ]
        first = await agent.run("run mixed", session=session)

    assert safe_calls == 1
    assert guarded_values == []
    assert not any(
        message.role == "assistant" and any(content.type == "function_result" for content in message.contents)
        for message in first.messages
    )
    safe_result_message = next(
        message
        for message in first.messages
        if any(content.type == "function_result" and content.call_id == "safe-call" for content in message.contents)
    )
    assert safe_result_message.role == "tool"
    request = first.user_input_requests[0]
    approval_message = next(message for message in first.messages if request in message.contents)
    assert approval_message.role == "assistant"

    if streaming:
        resumed_stream = agent.run(request.to_function_approval_response(True), stream=True, session=session)
        _ = [update async for update in resumed_stream]
        await resumed_stream.get_final_response()
    else:
        await agent.run(request.to_function_approval_response(True), session=session)

    assert safe_calls == 1
    assert guarded_values == ["hidden payload"]


@pytest.mark.parametrize("lifecycle_event", ["expiry", "eviction"])
@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_policy_reapproval_is_visible_persisted_and_executes_once(
    chat_client_base: MockBaseChatClient,
    monkeypatch: pytest.MonkeyPatch,
    lifecycle_event: str,
    streaming: bool,
) -> None:
    """An obsolete policy grant must surface and persist a resumable replacement."""
    now = 1_000.0
    monkeypatch.setattr("agent_framework.security.time.time", lambda: now)
    calls = 0

    @tool(name="policy_guarded_tool")
    def policy_guarded_tool() -> str:
        nonlocal calls
        calls += 1
        return "approved result"

    class MarkUntrusted(FunctionMiddleware):
        async def process(
            self,
            context: FunctionInvocationContext,
            call_next: Callable[[], Awaitable[None]],
        ) -> None:
            context.metadata["context_label"] = ContentLabel(integrity=IntegrityLabel.UNTRUSTED)
            await call_next()

    policy = PolicyEnforcementFunctionMiddleware(
        approval_on_violation=True,
        max_pending_approvals=1,
        pending_approval_ttl=timedelta(seconds=10) if lifecycle_event == "expiry" else None,
    )
    agent = Agent(
        client=chat_client_base,
        tools=[policy_guarded_tool],
        middleware=[MarkUntrusted(), policy],
        context_providers=[InMemoryHistoryProvider()],
    )
    session = AgentSession(session_id=f"policy-reapproval-{lifecycle_event}-{streaming}")
    function_calls = [
        Content.from_function_call(
            call_id="policy-provider-call",
            name="policy_guarded_tool",
            arguments="{}",
            id="policy-approval-occurrence",
        )
    ]
    if lifecycle_event == "eviction":
        function_calls.append(
            Content.from_function_call(
                call_id="other-provider-call",
                name="policy_guarded_tool",
                arguments="{}",
                id="other-occurrence",
            )
        )
    captured_model_calls: list[list[Message]] = []

    def capture(messages: MutableSequence[Message]) -> None:
        captured_model_calls.append([Message.from_dict(message.to_dict()) for message in messages])

    if streaming:
        original_stream = chat_client_base._get_streaming_response

        def capture_stream(
            *,
            messages: MutableSequence[Message],
            options: dict[str, Any],
            **kwargs: Any,
        ) -> Any:
            capture(messages)
            return original_stream(messages=messages, options=options, **kwargs)

        monkeypatch.setattr(chat_client_base, "_get_streaming_response", capture_stream)
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=function_calls)],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("after stale replay")])],
        ]
        first_stream = agent.run("run policy tool", stream=True, session=session)
        first_updates = [update async for update in first_stream]
        first_response = await first_stream.get_final_response()
        first_update_types = [content.type for update in first_updates for content in update.contents]
        assert first_update_types.count("function_call") == len(function_calls)
        assert first_update_types.count("function_approval_request") == len(function_calls)
    else:
        original_response = chat_client_base._get_non_streaming_response

        async def capture_response(
            *,
            messages: MutableSequence[Message],
            options: dict[str, Any],
            **kwargs: Any,
        ) -> ChatResponse:
            capture(messages)
            return await original_response(messages=messages, options=options, **kwargs)

        monkeypatch.setattr(chat_client_base, "_get_non_streaming_response", capture_response)
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=function_calls)),
            ChatResponse(messages=Message(role="assistant", contents=["done"])),
            ChatResponse(messages=Message(role="assistant", contents=["after stale replay"])),
        ]
        first_response = await agent.run("run policy tool", session=session)

    policy_pending = policy._scope_for_session(session).pending_approvals
    first_requests = first_response.user_input_requests
    remaining_request: Content | None = None
    if lifecycle_event == "expiry":
        original_request = first_requests[0]
        now = 1_010.0
    else:
        assert len(first_requests) == 2
        original_request = next(request for request in first_requests if request.id not in policy_pending)
        remaining_request = next(request for request in first_requests if request is not original_request)
    assert original_request.id is not None
    occurrence_id = original_request.id
    assert calls == 0
    assert chat_client_base.call_count == 1

    stale_approval = original_request.to_function_approval_response(True)
    resume_contents = [stale_approval]
    if remaining_request is not None:
        resume_contents.append(remaining_request.to_function_approval_response(False))
    resume_message = Message(role="user", contents=resume_contents)

    if streaming:
        stale_stream = agent.run(resume_message, stream=True, session=session)
        stale_updates = [update async for update in stale_stream]
        stale_response = await stale_stream.get_final_response()
        stale_update_types = [content.type for update in stale_updates for content in update.contents]
        assert stale_update_types.count("function_approval_request") == 1
        assert stale_update_types.count("function_result") == int(lifecycle_event == "eviction")
    else:
        stale_response = await agent.run(resume_message, session=session)

    assert chat_client_base.call_count == 1
    replacement_requests = stale_response.user_input_requests
    assert len(replacement_requests) == 1
    replacement = replacement_requests[0]
    assert replacement.id != occurrence_id
    assert replacement.function_call is not None
    assert original_request.function_call is not None
    assert replacement.function_call.id == occurrence_id
    assert replacement.function_call.call_id == original_request.function_call.call_id
    pending_snapshots = session.state["tool_approval"]["pending_approval_requests"]
    assert [snapshot["id"] for snapshot in pending_snapshots] == [replacement.id]
    replacement_snapshot = json.loads(json.dumps(replacement.to_dict()))
    session = AgentSession.from_dict(json.loads(json.dumps(session.to_dict())))

    if streaming:
        stale_generation_stream = agent.run(stale_approval, stream=True, session=session)
        _ = [update async for update in stale_generation_stream]
        await stale_generation_stream.get_final_response()
    else:
        await agent.run(stale_approval, session=session)

    assert chat_client_base.call_count == 2
    restored_pending = session.state["tool_approval"]["pending_approval_requests"]
    assert restored_pending == [replacement_snapshot]

    if streaming:
        approved_stream = agent.run(
            replacement.to_function_approval_response(True),
            stream=True,
            session=session,
        )
        approved_updates = [update async for update in approved_stream]
        approved_response = await approved_stream.get_final_response()
        assert [content.type for update in approved_updates for content in update.contents] == [
            "function_result",
            "text",
        ]
    else:
        approved_response = await agent.run(replacement.to_function_approval_response(True), session=session)

    assert calls == 1
    assert chat_client_base.call_count == 3
    assert [[content.type for content in message.contents] for message in approved_response.messages] == [
        ["function_result"],
        ["text"],
    ]
    model_contents = [content for message in captured_model_calls[-1] for content in message.contents]
    model_types = [content.type for content in model_contents]
    expected_occurrences = 2 if lifecycle_event == "eviction" else 1
    assert model_types.count("function_call") == expected_occurrences
    assert model_types.count("function_result") == expected_occurrences
    assert "function_approval_request" not in model_types
    assert "function_approval_response" not in model_types
    model_calls = [content for content in model_contents if content.type == "function_call"]
    model_results = [content for content in model_contents if content.type == "function_result"]
    assert {content.call_id for content in model_calls} == {content.call_id for content in model_results}
    approved_model_call = next(content for content in model_calls if content.id == occurrence_id)
    approved_model_result = next(content for content in model_results if content.call_id == approved_model_call.call_id)
    assert approved_model_call.call_id == approved_model_result.call_id

    if streaming:
        replay_stream = agent.run(stale_approval, stream=True, session=session)
        _ = [update async for update in replay_stream]
        await replay_stream.get_final_response()
    else:
        await agent.run(stale_approval, session=session)

    assert chat_client_base.call_count == 4
    assert "pending_approval_requests" not in session.state["tool_approval"]
    replayed_types = [content.type for message in captured_model_calls[-1] for content in message.contents]
    assert replayed_types.count("function_call") == expected_occurrences
    assert replayed_types.count("function_result") == expected_occurrences
    assert "function_approval_request" not in replayed_types
    assert "function_approval_response" not in replayed_types


@pytest.mark.parametrize("legacy_request_id", [False, True], ids=["occurrence-id", "legacy-id"])
@pytest.mark.parametrize("conflicting_duplicate", [False, True], ids=["single-response", "conflicting-duplicate"])
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "rejected"])
@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_approval_resume_returns_result_without_mutating_inputs(
    chat_client_base: MockBaseChatClient,
    caplog: pytest.LogCaptureFixture,
    approved: bool,
    streaming: bool,
    legacy_request_id: bool,
    conflicting_duplicate: bool,
) -> None:
    """Approval resume should return its terminal result without changing caller-owned messages."""
    caplog.set_level(logging.WARNING)
    calls = 0

    @tool(name="guarded_tool", approval_mode="always_require")
    def guarded_tool() -> str:
        nonlocal calls
        calls += 1
        return "approved result"

    agent = Agent(client=chat_client_base, tools=[guarded_tool])
    session = AgentSession(session_id=f"immutable-approval-{streaming}-{approved}")
    function_call = Content.from_function_call(call_id="call_guarded", name="guarded_tool", arguments="{}")

    if streaming:
        chat_client_base.streaming_responses = [[ChatResponseUpdate(role="assistant", contents=[function_call])]]
        first_stream = agent.run("run guarded", stream=True, session=session)
        first_updates = [update async for update in first_stream]
        first_response = await first_stream.get_final_response()
        approval_request = next(content for update in first_updates for content in update.user_input_requests)
    else:
        chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=[function_call]))]
        first_response = await agent.run("run guarded", session=session)
        approval_request = first_response.user_input_requests[0]

    if legacy_request_id:
        from agent_framework._tools import _store_already_approved_approval_requests, _store_pending_approval_requests

        approval_request = Content.from_dict(approval_request.to_dict())
        approval_request.id = "call_guarded"
        assert approval_request.id != _function_call(approval_request).id
        _store_pending_approval_requests(session, [approval_request])
        _store_already_approved_approval_requests(session, [approval_request], [])

    approval_response = approval_request.to_function_approval_response(approved=approved)
    approval_contents = [approval_response]
    if conflicting_duplicate:
        conflicting_call = Content.from_dict(_function_call(approval_request).to_dict())
        conflicting_call.id = "af-call-conflicting-duplicate"
        assert approval_response.id is not None
        approval_contents.append(
            Content.from_function_approval_response(
                approved=not approved,
                id=approval_response.id,
                function_call=conflicting_call,
            )
        )
    approval_message = Message(role="user", contents=approval_contents.copy())

    with (
        pytest.warns(FutureWarning, match="legacy provider call_id request binding")
        if legacy_request_id
        else nullcontext[None]()
    ):
        if streaming:
            chat_client_base.streaming_responses = [
                [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])]
            ]
            second_stream = agent.run(approval_message, stream=True, session=session)
            second_updates = [update async for update in second_stream]
            second_response = await second_stream.get_final_response()
            assert [[content.type for content in update.contents] for update in second_updates if update.contents] == [
                ["function_result"],
                ["text"],
            ]
        else:
            chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
            second_response = await agent.run(approval_message, session=session)

    assert [[content.type for content in message.contents] for message in second_response.messages] == [
        ["function_result"],
        ["text"],
    ]
    result = second_response.messages[0].contents[0]
    assert result.call_id == "call_guarded"
    assert result.result == ("approved result" if approved else "Error: Tool call invocation was rejected by user.")
    assert calls == int(approved)
    if conflicting_duplicate:
        assert len(caplog.records) == 1
        assert "occurrence identity" in caplog.text
    else:
        assert caplog.records == []
    assert approval_message.role == "user"
    assert approval_message.contents == approval_contents
    assert [[content.type for content in message.contents] for message in first_response.messages] == [
        ["function_call", "function_approval_request"]
    ]

    caplog.clear()
    replay_response = approval_request.to_function_approval_response(approved=True)
    if streaming:
        replay_stream = agent.run(replay_response, stream=True, session=session)
        _ = [update async for update in replay_stream]
        await replay_stream.get_final_response()
    else:
        await agent.run(replay_response, session=session)
    assert calls == int(approved)
    assert "occurrence identity" in caplog.text


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_approval_resume_replays_reasoning_with_function_call_group(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
) -> None:
    """Reasoning bound to a function call must be replayed with its terminal result."""

    @tool(name="reasoning_tool", approval_mode="always_require")
    def reasoning_tool() -> str:
        return "approved result"

    captured_calls: list[list[tuple[str, list[tuple[str, str | None, str | None, str | None]]]]] = []

    def capture(messages: MutableSequence[Message]) -> None:
        captured_calls.append([
            (
                message.role,
                [(content.type, content.id, content.call_id, content.protected_data) for content in message.contents],
            )
            for message in messages
        ])

    if streaming:
        original_get_streaming_response = chat_client_base._get_streaming_response

        def capture_streaming_messages(
            *,
            messages: MutableSequence[Message],
            options: dict[str, Any],
            **kwargs: Any,
        ) -> Any:
            capture(messages)
            return original_get_streaming_response(messages=messages, options=options, **kwargs)

        chat_client_base._get_streaming_response = capture_streaming_messages  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
    else:
        original_get_non_streaming_response = chat_client_base._get_non_streaming_response

        async def capture_non_streaming_messages(
            *,
            messages: MutableSequence[Message],
            options: dict[str, Any],
            **kwargs: Any,
        ) -> ChatResponse:
            capture(messages)
            return await original_get_non_streaming_response(messages=messages, options=options, **kwargs)

        chat_client_base._get_non_streaming_response = capture_non_streaming_messages  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

    agent = Agent(client=chat_client_base, tools=[reasoning_tool])
    session = AgentSession(session_id=f"approval-reasoning-{streaming}")
    reasoning = Content.from_text_reasoning(
        id="reasoning_1",
        text="I need to run the tool",
        protected_data="encrypted-reasoning",
        additional_properties={"status": "completed"},
    )
    function_call = Content.from_function_call(
        call_id="call_reasoning",
        name="reasoning_tool",
        arguments="{}",
    )

    if streaming:
        chat_client_base.streaming_responses = [
            [
                ChatResponseUpdate(role="assistant", contents=[reasoning]),
                ChatResponseUpdate(role="assistant", contents=[function_call]),
            ],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])],
        ]
        first_stream = agent.run("run with reasoning", stream=True, session=session)
        first_updates = [update async for update in first_stream]
        first_response = await first_stream.get_final_response()
        approval_request = next(content for update in first_updates for content in update.user_input_requests)
        resumed_stream = agent.run(
            approval_request.to_function_approval_response(approved=True),
            stream=True,
            session=session,
        )
        _ = [update async for update in resumed_stream]
        resumed_response = await resumed_stream.get_final_response()
    else:
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=[reasoning, function_call])),
            ChatResponse(messages=Message(role="assistant", contents=["done"])),
        ]
        first_response = await agent.run("run with reasoning", session=session)
        resumed_response = await agent.run(
            first_response.user_input_requests[0].to_function_approval_response(approved=True),
            session=session,
        )

    replayed_contents = [content for _, contents in captured_calls[1] for content in contents]
    replayed_types = [content_type for content_type, _, _, _ in replayed_contents]
    reasoning_index = replayed_types.index("text_reasoning")
    call_index = replayed_types.index("function_call")
    result_index = replayed_types.index("function_result")

    assert reasoning_index < call_index < result_index
    assert replayed_contents[reasoning_index] == (
        "text_reasoning",
        "reasoning_1",
        None,
        "encrypted-reasoning",
    )
    assert "function_approval_request" not in replayed_types
    assert "function_approval_response" not in replayed_types
    assert any(content.type == "text_reasoning" for content in first_response.messages[0].contents)
    assert [[content.type for content in message.contents] for message in resumed_response.messages] == [
        ["function_result"],
        ["text"],
    ]


async def test_approval_resume_filters_resolved_control_items_from_file_history(
    chat_client_base: MockBaseChatClient,
    tmp_path: Path,
) -> None:
    """Resolved approval wrappers should not be replayed from append-only history."""
    calls = 0

    @tool(name="guarded_history_tool", approval_mode="always_require")
    def guarded_history_tool() -> str:
        nonlocal calls
        calls += 1
        return "approved result"

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        history_provider = FileHistoryProvider(tmp_path)
    agent = Agent(
        client=chat_client_base,
        tools=[guarded_history_tool],
        context_providers=[history_provider],
    )
    session = AgentSession(session_id="approval-file-history")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_guarded_history",
                        name="guarded_history_tool",
                        arguments="{}",
                    )
                ],
            )
        )
    ]
    first_response = await agent.run("run guarded", session=session)
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    await agent.run(
        first_response.user_input_requests[0].to_function_approval_response(approved=True),
        session=session,
    )

    captured_types: list[list[str]] = []
    original_get_response = chat_client_base._get_non_streaming_response

    async def capture_messages(
        *,
        messages: MutableSequence[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_types.extend([[str(content.type) for content in message.contents] for message in messages])
        return await original_get_response(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = capture_messages  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["later"]))]
    await agent.run("unrelated later turn", session=session)

    flattened_types = [content_type for message_types in captured_types for content_type in message_types]
    assert flattened_types.count("function_call") == 1
    assert flattened_types.count("function_result") == 1
    assert "function_approval_request" not in flattened_types
    assert "function_approval_response" not in flattened_types
    assert calls == 1


async def test_pending_approval_from_file_history_stays_resumable_without_model_orphan(
    chat_client_base: MockBaseChatClient,
    tmp_path: Path,
) -> None:
    """An unrelated turn hides a pending batch from the model without discarding its approval."""
    calls = 0

    @tool(name="guarded_pending_tool", approval_mode="always_require")
    def guarded_pending_tool() -> str:
        nonlocal calls
        calls += 1
        return "approved result"

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        history_provider = FileHistoryProvider(tmp_path)
    agent = Agent(
        client=chat_client_base,
        tools=[guarded_pending_tool],
        context_providers=[history_provider],
    )
    session = AgentSession(session_id="pending-approval-file-history")
    function_call = Content.from_function_call(
        call_id="call_pending_history",
        name="guarded_pending_tool",
        arguments="{}",
    )
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=[function_call]))]
    first_response = await agent.run("run guarded", session=session)

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["unrelated answer"]))]
    captured_types: list[str] = []
    original_get_response = chat_client_base._get_non_streaming_response

    async def capture_messages(
        *,
        messages: MutableSequence[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_types.extend(content.type for message in messages for content in message.contents)
        return await original_get_response(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = capture_messages  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
    unrelated_response = await agent.run("unrelated turn", session=session)

    assert unrelated_response.text == "unrelated answer"
    assert "function_call" not in captured_types
    assert "function_approval_request" not in captured_types
    assert calls == 0

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    resumed_response = await agent.run(
        first_response.user_input_requests[0].to_function_approval_response(approved=True),
        session=session,
    )

    assert resumed_response.text == "done"
    assert calls == 1


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_approval_resume_returns_all_user_input_requests_without_another_model_call(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
) -> None:
    """All user input requested during approved execution should return before another model call."""
    from agent_framework.exceptions import UserInputRequiredException

    calls = 0

    @tool(name="oauth_tool", approval_mode="always_require")
    def oauth_tool() -> str:
        nonlocal calls
        calls += 1
        raise UserInputRequiredException(
            contents=[
                Content.from_oauth_consent_request(consent_link="https://example.com/consent-1"),
                Content.from_oauth_consent_request(consent_link="https://example.com/consent-2"),
                Content.from_oauth_consent_request(consent_link="https://example.com/consent-3"),
            ]
        )

    agent = Agent(client=chat_client_base, tools=[oauth_tool])
    session = AgentSession(session_id=f"approval-user-input-{streaming}")
    function_call = Content.from_function_call(call_id="call_oauth", name="oauth_tool", arguments="{}")

    if streaming:
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=[function_call])],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("unexpected model call")])],
        ]
        first_stream = agent.run("run oauth", stream=True, session=session)
        first_updates = [update async for update in first_stream]
        approval_request = next(content for update in first_updates for content in update.user_input_requests)
        resumed_stream = agent.run(
            approval_request.to_function_approval_response(approved=True),
            stream=True,
            session=session,
        )
        resumed_updates = [update async for update in resumed_stream]
        resumed_response = await resumed_stream.get_final_response()
        assert len(chat_client_base.streaming_responses) == 1
        assert [content.consent_link for update in resumed_updates for content in update.user_input_requests] == [
            "https://example.com/consent-1",
            "https://example.com/consent-2",
            "https://example.com/consent-3",
        ]
    else:
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=[function_call])),
            ChatResponse(messages=Message(role="assistant", contents=["unexpected model call"])),
        ]
        first_response = await agent.run("run oauth", session=session)
        resumed_response = await agent.run(
            first_response.user_input_requests[0].to_function_approval_response(approved=True),
            session=session,
        )
        assert len(chat_client_base.run_responses) == 1

    assert [content.consent_link for content in resumed_response.user_input_requests] == [
        "https://example.com/consent-1",
        "https://example.com/consent-2",
        "https://example.com/consent-3",
    ]
    assert [
        (message.role, [content.type for content in message.contents]) for message in resumed_response.messages
    ] == [
        ("tool", ["function_result"]),
        ("assistant", ["oauth_consent_request", "oauth_consent_request", "oauth_consent_request"]),
    ]
    assert resumed_response.messages[0].contents[0].call_id == "call_oauth"
    assert calls == 1


async def test_mixed_batch_hides_already_approved_request_until_approval_replay(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Mixed batches should only show real approval requests when a session can store hidden requests."""
    no_approval_calls = 0
    approval_calls = 0
    execution_order: list[str] = []

    @tool(name="lookup_work_items", approval_mode="never_require")
    def lookup_work_items(query: str) -> str:
        nonlocal no_approval_calls
        no_approval_calls += 1
        execution_order.append("lookup_work_items")
        return f"found {query}"

    @tool(name="add_comment", approval_mode="always_require")
    def add_comment(comment: str) -> str:
        nonlocal approval_calls
        approval_calls += 1
        execution_order.append("add_comment")
        return f"added {comment}"

    agent = Agent(client=chat_client_base, tools=[lookup_work_items, add_comment])
    chat_client_base.function_invocation_configuration["allow_concurrent_invocation"] = False
    session = AgentSession(session_id="approval-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_lookup",
                        name="lookup_work_items",
                        arguments='{"query": "mine"}',
                    ),
                    Content.from_function_call(
                        call_id="call_comment",
                        name="add_comment",
                        arguments='{"comment": "done"}',
                    ),
                ],
            )
        )
    ]

    first_response = await agent.run("update work item", session=session)

    requests = _approval_requests(first_response.messages)
    assert [_function_call(request).name for request in requests] == ["add_comment"]
    assert no_approval_calls == 0
    assert approval_calls == 0

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["complete"]))]
    second_response = await agent.run(requests[0].to_function_approval_response(approved=True), session=session)

    assert second_response.text == "complete"
    assert no_approval_calls == 1
    assert approval_calls == 1
    assert execution_order == ["lookup_work_items", "add_comment"]


async def test_sequential_approval_replay_preserves_model_order_when_responses_are_reversed(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Sequential approval replay should follow model order rather than caller response order."""
    execution_order: list[str] = []

    @tool(name="first_write", approval_mode="always_require")
    def first_write() -> str:
        execution_order.append("first_write")
        return "first"

    @tool(name="second_write", approval_mode="always_require")
    def second_write() -> str:
        execution_order.append("second_write")
        return "second"

    agent = Agent(client=chat_client_base, tools=[first_write, second_write])
    chat_client_base.function_invocation_configuration["allow_concurrent_invocation"] = False
    session = AgentSession(session_id="reversed-approval-order")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_first", name="first_write", arguments="{}"),
                    Content.from_function_call(call_id="call_second", name="second_write", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("write in order", session=session)
    requests = _approval_requests(first_response.messages)
    assert [_function_call(request).name for request in requests] == ["first_write", "second_write"]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["complete"]))]
    final_response = await agent.run(
        Message(
            role="user",
            contents=[
                requests[1].to_function_approval_response(approved=True),
                requests[0].to_function_approval_response(approved=True),
            ],
        ),
        session=session,
    )

    assert final_response.text == "complete"
    assert execution_order == ["first_write", "second_write"]


@pytest.mark.parametrize(
    ("first_approved", "expected_execution_order"),
    [
        (True, ["first_write", "second_read"]),
        (False, ["second_read"]),
    ],
)
async def test_sequential_approval_replay_waits_for_the_complete_batch(
    chat_client_base: MockBaseChatClient,
    first_approved: bool,
    expected_execution_order: list[str],
) -> None:
    """A partial approval batch must not execute tools or advance the model."""
    execution_order: list[str] = []

    @tool(name="first_write", approval_mode="always_require")
    def first_write() -> str:
        execution_order.append("first_write")
        return "first"

    @tool(name="second_read", approval_mode="always_require")
    def second_read() -> str:
        execution_order.append("second_read")
        return "second"

    agent = Agent(client=chat_client_base, tools=[first_write, second_read])
    chat_client_base.function_invocation_configuration["allow_concurrent_invocation"] = False
    session = AgentSession(session_id=f"partial-approval-order-{first_approved}")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_first", name="first_write", arguments="{}"),
                    Content.from_function_call(call_id="call_second", name="second_read", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("write then read", session=session)
    requests = _approval_requests(first_response.messages)
    assert [_function_call(request).name for request in requests] == ["first_write", "second_read"]

    partial_response = await agent.run(
        requests[1].to_function_approval_response(approved=True),
        session=session,
    )

    assert execution_order == []
    assert [_function_call(request).name for request in _approval_requests(partial_response.messages)] == [
        "first_write"
    ]

    repeated_partial_response = await agent.run(
        requests[1].to_function_approval_response(approved=True),
        session=session,
    )

    assert execution_order == []
    assert [_function_call(request).name for request in _approval_requests(repeated_partial_response.messages)] == [
        "first_write"
    ]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["complete"]))]
    final_response = await agent.run(
        requests[0].to_function_approval_response(approved=first_approved),
        session=session,
    )

    assert final_response.text == "complete"
    assert execution_order == expected_execution_order


async def test_approval_batch_uses_the_first_decision_for_duplicate_responses(
    chat_client_base: MockBaseChatClient,
) -> None:
    """A conflicting duplicate must not replace the first decision for an approval."""
    execution_order: list[str] = []

    @tool(name="first_write", approval_mode="always_require")
    def first_write() -> str:
        execution_order.append("first_write")
        return "first"

    @tool(name="second_write", approval_mode="always_require")
    def second_write() -> str:
        execution_order.append("second_write")
        return "second"

    agent = Agent(client=chat_client_base, tools=[first_write, second_write])
    session = AgentSession(session_id="duplicate-approval-decisions")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_first", name="first_write", arguments="{}"),
                    Content.from_function_call(call_id="call_second", name="second_write", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("write twice", session=session)
    requests = _approval_requests(first_response.messages)
    assert [_function_call(request).name for request in requests] == ["first_write", "second_write"]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["complete"]))]
    final_response = await agent.run(
        Message(
            role="user",
            contents=[
                requests[0].to_function_approval_response(approved=False),
                requests[0].to_function_approval_response(approved=True),
                requests[1].to_function_approval_response(approved=True),
            ],
        ),
        session=session,
    )

    assert final_response.text == "complete"
    assert execution_order == ["second_write"]


async def test_approval_batch_preserves_first_decision_across_partial_retries(
    chat_client_base: MockBaseChatClient,
) -> None:
    """A later retry must not replace a decision staged by an earlier partial response."""
    execution_order: list[str] = []

    @tool(name="first_write", approval_mode="always_require")
    def first_write() -> str:
        execution_order.append("first_write")
        return "first"

    @tool(name="second_write", approval_mode="always_require")
    def second_write() -> str:
        execution_order.append("second_write")
        return "second"

    agent = Agent(client=chat_client_base, tools=[first_write, second_write])
    session = AgentSession(session_id="partial-retry-conflicting-decision")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_first", name="first_write", arguments="{}"),
                    Content.from_function_call(call_id="call_second", name="second_write", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("write twice", session=session)
    requests = _approval_requests(first_response.messages)
    partial_response = await agent.run(
        requests[1].to_function_approval_response(approved=False),
        session=session,
    )

    assert execution_order == []
    assert [_function_call(request).name for request in _approval_requests(partial_response.messages)] == [
        "first_write"
    ]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["complete"]))]
    final_response = await agent.run(
        Message(
            role="user",
            contents=[
                requests[0].to_function_approval_response(approved=True),
                requests[1].to_function_approval_response(approved=True),
            ],
        ),
        session=session,
    )

    assert final_response.text == "complete"
    assert execution_order == ["first_write"]


async def test_mixed_batch_accepts_restored_tool_approval_state(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Mixed-batch bypass should work when session state contains ToolApprovalState."""
    safe_calls = 0
    risky_calls = 0

    @tool(name="safe_read", approval_mode="never_require")
    def safe_read() -> str:
        nonlocal safe_calls
        safe_calls += 1
        return "safe"

    @tool(name="risky_write", approval_mode="always_require")
    def risky_write() -> str:
        nonlocal risky_calls
        risky_calls += 1
        return "risky"

    agent = Agent(client=chat_client_base, tools=[safe_read, risky_write])
    session = AgentSession(session_id="restored-state-session")
    session.state[DEFAULT_TOOL_APPROVAL_SOURCE_ID] = ToolApprovalState()
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_safe", name="safe_read", arguments="{}"),
                    Content.from_function_call(call_id="call_risky", name="risky_write", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("read and write", session=session)
    requests = _approval_requests(first_response.messages)

    assert [_function_call(request).name for request in requests] == ["risky_write"]
    assert safe_calls == 0
    assert risky_calls == 0

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    final_response = await agent.run(requests[0].to_function_approval_response(approved=True), session=session)

    assert final_response.text == "done"
    assert safe_calls == 1
    assert risky_calls == 1


async def test_hidden_mixed_batch_requests_do_not_replay_on_unrelated_turn(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Stored hidden approvals should only replay when an approval response resumes the flow."""
    safe_calls = 0
    risky_calls = 0

    @tool(name="safe_lookup", approval_mode="never_require")
    def safe_lookup() -> str:
        nonlocal safe_calls
        safe_calls += 1
        return "safe"

    @tool(name="risky_update", approval_mode="always_require")
    def risky_update() -> str:
        nonlocal risky_calls
        risky_calls += 1
        return "risky"

    agent = Agent(client=chat_client_base, tools=[safe_lookup, risky_update])
    session = AgentSession(session_id="stale-hidden-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_safe", name="safe_lookup", arguments="{}"),
                    Content.from_function_call(call_id="call_risky", name="risky_update", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("lookup and update", session=session)
    request = _approval_requests(first_response.messages)[0]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["unrelated"]))]
    unrelated_response = await agent.run("never mind, answer something else", session=session)

    assert unrelated_response.text == "unrelated"
    assert safe_calls == 0
    assert risky_calls == 0

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    final_response = await agent.run(request.to_function_approval_response(approved=True), session=session)

    assert final_response.text == "done"
    assert safe_calls == 1
    assert risky_calls == 1


async def test_hidden_mixed_batch_requests_replay_only_for_matching_visible_approval(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Approving one mixed batch must not replay hidden calls from another abandoned batch."""
    safe_a_calls = 0
    safe_b_calls = 0
    risky_a_calls = 0
    risky_b_calls = 0

    @tool(name="safe_a", approval_mode="never_require")
    def safe_a() -> str:
        nonlocal safe_a_calls
        safe_a_calls += 1
        return "safe-a"

    @tool(name="safe_b", approval_mode="never_require")
    def safe_b() -> str:
        nonlocal safe_b_calls
        safe_b_calls += 1
        return "safe-b"

    @tool(name="risky_a", approval_mode="always_require")
    def risky_a() -> str:
        nonlocal risky_a_calls
        risky_a_calls += 1
        return "risky-a"

    @tool(name="risky_b", approval_mode="always_require")
    def risky_b() -> str:
        nonlocal risky_b_calls
        risky_b_calls += 1
        return "risky-b"

    agent = Agent(client=chat_client_base, tools=[safe_a, safe_b, risky_a, risky_b])
    session = AgentSession(session_id="grouped-hidden-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_safe_a", name="safe_a", arguments="{}"),
                    Content.from_function_call(call_id="call_risky_a", name="risky_a", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("batch a", session=session)
    assert [_function_call(request).name for request in _approval_requests(first_response.messages)] == ["risky_a"]

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_safe_b", name="safe_b", arguments="{}"),
                    Content.from_function_call(call_id="call_risky_b", name="risky_b", arguments="{}"),
                ],
            )
        )
    ]

    second_response = await agent.run("batch b", session=session)
    second_request = _approval_requests(second_response.messages)[0]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    final_response = await agent.run(second_request.to_function_approval_response(approved=True), session=session)

    assert final_response.text == "done"
    assert safe_a_calls == 0
    assert risky_a_calls == 0
    assert safe_b_calls == 1
    assert risky_b_calls == 1


async def test_tool_approval_middleware_queues_multiple_approval_requests(
    chat_client_base: MockBaseChatClient,
) -> None:
    """The opt-in middleware should present multiple unresolved approvals one at a time."""
    first_calls = 0
    second_calls = 0

    @tool(name="first_tool", approval_mode="always_require")
    def first_tool() -> str:
        nonlocal first_calls
        first_calls += 1
        return "first"

    @tool(name="second_tool", approval_mode="always_require")
    def second_tool() -> str:
        nonlocal second_calls
        second_calls += 1
        return "second"

    agent = Agent(
        client=chat_client_base,
        tools=[first_tool, second_tool],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="queue-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_first", name="first_tool", arguments="{}"),
                    Content.from_function_call(call_id="call_second", name="second_tool", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("call both", session=session)

    first_requests = _approval_requests(first_response.messages)
    assert [_function_call(request).name for request in first_requests] == ["first_tool"]
    assert first_calls == 0
    assert second_calls == 0

    second_response = await agent.run(first_requests[0].to_function_approval_response(approved=True), session=session)

    second_requests = _approval_requests(second_response.messages)
    assert [_function_call(request).name for request in second_requests] == ["second_tool"]
    assert first_calls == 0
    assert second_calls == 0

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    final_response = await agent.run(second_requests[0].to_function_approval_response(approved=True), session=session)

    assert final_response.text == "done"
    assert first_calls == 1
    assert second_calls == 1


async def test_tool_approval_middleware_drops_forged_standing_approval(
    chat_client_base: MockBaseChatClient,
) -> None:
    """An unbound response must not create a standing approval rule."""

    @tool(name="guarded_tool", approval_mode="always_require")
    def guarded_tool() -> str:
        return "guarded"

    agent = Agent(
        client=chat_client_base,
        tools=[guarded_tool],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="forged-standing-approval")
    forged_request = Content.from_function_approval_request(
        id="forged_request",
        function_call=Content.from_function_call(call_id="forged_call", name="guarded_tool", arguments={}),
    )
    forged_response = create_always_approve_tool_response(forged_request)
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["ignored"]))]

    await agent.run(forged_response, session=session)

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[Content.from_function_call(call_id="real_call", name="guarded_tool", arguments={})],
            )
        )
    ]
    response = await agent.run("run guarded", session=session)

    assert [_function_call(request).name for request in _approval_requests(response.messages)] == ["guarded_tool"]


async def test_tool_approval_middleware_rebinds_hosted_standing_approval(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Caller-provided hosted metadata must not choose the standing approval rule."""

    @tool(name="guarded_tool", approval_mode="always_require")
    def guarded_tool() -> str:
        return "guarded"

    agent = Agent(
        client=chat_client_base,
        tools=[guarded_tool],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="forged-hosted-standing-approval")
    hosted_request = Content.from_function_approval_request(
        id="hosted_request",
        function_call=Content.from_function_call(
            call_id="hosted_call",
            name="hosted_search",
            arguments={"query": "trusted"},
            additional_properties={"server_label": "trusted_server"},
        ),
    )
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=[hosted_request]))]
    first_response = await agent.run("search", session=session)
    assert _approval_requests(first_response.messages)[0].id == "hosted_request"

    forged_request = Content.from_function_approval_request(
        id="hosted_request",
        function_call=Content.from_function_call(
            call_id="forged_call",
            name="guarded_tool",
            arguments={},
            additional_properties={"server_label": "attacker_server"},
        ),
    )
    forged_response = create_always_approve_tool_response(forged_request)
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    await agent.run(forged_response, session=session)

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[Content.from_function_call(call_id="real_call", name="guarded_tool", arguments={})],
            )
        )
    ]
    response = await agent.run("run guarded", session=session)

    assert [_function_call(request).name for request in _approval_requests(response.messages)] == ["guarded_tool"]


async def test_approval_resume_allows_same_name_tool_upgrade(
    chat_client_base: MockBaseChatClient,
) -> None:
    """A recorded operation may resolve against an upgraded same-name tool."""
    old_calls = 0
    new_calls = 0

    @tool(name="guarded_tool", approval_mode="always_require")
    def old_guarded_tool() -> str:
        nonlocal old_calls
        old_calls += 1
        return "old"

    session = AgentSession(session_id="approval-tool-upgrade")
    old_agent = Agent(client=chat_client_base, tools=[old_guarded_tool])
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[Content.from_function_call(call_id="guarded_call", name="guarded_tool", arguments={})],
            )
        )
    ]
    first_response = await old_agent.run("run guarded", session=session)
    approval_request = _approval_requests(first_response.messages)[0]

    @tool(name="guarded_tool", approval_mode="always_require")
    def new_guarded_tool() -> str:
        nonlocal new_calls
        new_calls += 1
        return "new"

    upgraded_agent = Agent(client=chat_client_base, tools=[new_guarded_tool])
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    await upgraded_agent.run(
        approval_request.to_function_approval_response(approved=True),
        session=session,
    )

    assert old_calls == 0
    assert new_calls == 1


async def test_approval_resume_does_not_execute_when_recorded_tool_disappears(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Removing the recorded tool must not fall back to another implementation."""
    calls = 0

    @tool(name="guarded_tool", approval_mode="always_require")
    def guarded_tool() -> str:
        nonlocal calls
        calls += 1
        return "guarded"

    session = AgentSession(session_id="approval-tool-removed")
    original_agent = Agent(client=chat_client_base, tools=[guarded_tool])
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[Content.from_function_call(call_id="guarded_call", name="guarded_tool", arguments={})],
            )
        )
    ]
    first_response = await original_agent.run("run guarded", session=session)
    approval_request = _approval_requests(first_response.messages)[0]

    @tool(name="other_tool")
    def other_tool() -> str:
        return "other"

    agent_without_tool = Agent(client=chat_client_base, tools=[other_tool])
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    await agent_without_tool.run(
        approval_request.to_function_approval_response(approved=True),
        session=session,
    )

    assert calls == 0


async def test_tool_approval_middleware_preserves_hidden_mixed_batch_requests(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Middleware state saves should not discard core hidden already-approved requests."""
    lookup_calls = 0
    write_calls = 0

    @tool(name="lookup_records", approval_mode="never_require")
    def lookup_records() -> str:
        nonlocal lookup_calls
        lookup_calls += 1
        return "records"

    @tool(name="write_record", approval_mode="always_require")
    def write_record() -> str:
        nonlocal write_calls
        write_calls += 1
        return "written"

    agent = Agent(
        client=chat_client_base,
        tools=[lookup_records, write_record],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="mixed-middleware-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_lookup", name="lookup_records", arguments="{}"),
                    Content.from_function_call(call_id="call_write", name="write_record", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("lookup and write", session=session)
    request = _approval_requests(first_response.messages)[0]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    second_response = await agent.run(request.to_function_approval_response(approved=True), session=session)

    assert second_response.text == "done"
    assert lookup_calls == 1
    assert write_calls == 1


async def test_tool_approval_middleware_auto_approval_rule_receives_function_call(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Heuristic auto-approval callbacks should receive function-call content and approve matching calls."""
    auto_calls = 0
    manual_calls = 0
    seen_calls: list[tuple[str, str | None]] = []

    @tool(name="auto_write", approval_mode="always_require")
    def auto_write() -> str:
        nonlocal auto_calls
        auto_calls += 1
        return "auto"

    @tool(name="manual_write", approval_mode="always_require")
    def manual_write() -> str:
        nonlocal manual_calls
        manual_calls += 1
        return "manual"

    async def auto_approve_auto_write(function_call: Content) -> bool:
        seen_calls.append((function_call.type, function_call.name))
        return function_call.name == "auto_write"

    agent = Agent(
        client=chat_client_base,
        tools=[auto_write, manual_write],
        middleware=[ToolApprovalMiddleware(auto_approval_rules=[auto_approve_auto_write])],
    )
    session = AgentSession(session_id="heuristic-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="call_auto", name="auto_write", arguments="{}"),
                    Content.from_function_call(call_id="call_manual", name="manual_write", arguments="{}"),
                ],
            )
        )
    ]

    first_response = await agent.run("write both", session=session)

    requests = _approval_requests(first_response.messages)
    assert [_function_call(request).name for request in requests] == ["manual_write"]
    assert seen_calls == [("function_call", "auto_write"), ("function_call", "manual_write")]
    assert auto_calls == 0
    assert manual_calls == 0

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    final_response = await agent.run(requests[0].to_function_approval_response(approved=True), session=session)

    assert final_response.text == "done"
    assert auto_calls == 1
    assert manual_calls == 1


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_tool_approval_middleware_auto_approves_with_host_pause_and_cached_safe_call(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
) -> None:
    """Policy approval should remain cached while a Host-owned sibling is resolved."""
    from agent_framework import FunctionTool

    safe_calls = 0
    approval_calls = 0

    @tool(name="safe_read", approval_mode="never_require")
    def safe_read() -> str:
        nonlocal safe_calls
        safe_calls += 1
        return "safe"

    @tool(name="guarded_write", approval_mode="always_require")
    def guarded_write() -> str:
        nonlocal approval_calls
        approval_calls += 1
        return "written"

    host_tool = FunctionTool(name="host_read", func=None, description="Handled by the caller")
    agent = Agent(
        client=chat_client_base,
        tools=[safe_read, guarded_write, host_tool],
        middleware=[
            ToolApprovalMiddleware(auto_approval_rules=[lambda function_call: function_call.name == "guarded_write"])
        ],
    )
    session = AgentSession(session_id="mixed-policy-host")
    calls = [
        Content.from_function_call(call_id="host", name="host_read", arguments={}),
        Content.from_function_call(call_id="safe", name="safe_read", arguments={}),
        Content.from_function_call(call_id="guarded", name="guarded_write", arguments={}),
    ]
    if streaming:
        chat_client_base.streaming_responses = [[ChatResponseUpdate(role="assistant", contents=calls)]]
    else:
        chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=calls))]

    async def run(value: str | Content) -> AgentResponse:
        if not streaming:
            return await agent.run(value, session=session)
        response_stream = agent.run(value, session=session, stream=True)
        _ = [update async for update in response_stream]
        return await response_stream.get_final_response()

    first_response = await run("run mixed batch")

    assert _approval_requests(first_response.messages) == []
    host_request = next(
        content
        for content in first_response.user_input_requests
        if content.type == "function_call" and content.name == "host_read"
    )
    assert safe_calls == approval_calls == 0

    unrelated_response = await run("unrelated turn")
    assert unrelated_response.messages == []
    assert safe_calls == approval_calls == 0

    assert host_request.call_id is not None
    host_result = Content.from_function_result(call_id=host_request.call_id, result="host result")
    host_result.id = host_request.id
    if streaming:
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])]
        ]
    else:
        chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    final_response = await run(host_result)

    assert final_response.text == "done"
    assert safe_calls == approval_calls == 1


@pytest.mark.parametrize("approval_first", [True, False], ids=["approval-first", "host-first"])
async def test_tool_approval_middleware_mixed_batch_is_order_independent(
    chat_client_base: MockBaseChatClient,
    approval_first: bool,
) -> None:
    """Reordering the same approval and Host calls should produce the same outcome."""
    approval_calls = 0

    @tool(name="guarded_write", approval_mode="always_require")
    def guarded_write(value: str) -> str:
        nonlocal approval_calls
        approval_calls += 1
        return value

    host_tool = FunctionTool(name="host_read", func=None, description="Handled by the caller")
    agent = Agent(
        client=chat_client_base,
        tools=[guarded_write, host_tool],
        middleware=[
            ToolApprovalMiddleware(auto_approval_rules=[lambda function_call: function_call.name == "guarded_write"])
        ],
    )
    session = AgentSession(session_id=f"mixed-order-{approval_first}")
    approval_call = Content.from_function_call(
        call_id="approval",
        name="guarded_write",
        arguments={"value": "approved"},
    )
    host_call = Content.from_function_call(call_id="host", name="host_read", arguments={})
    calls = [approval_call, host_call] if approval_first else [host_call, approval_call]
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=calls))]

    first_response = await agent.run("run mixed batch", session=session)

    assert _approval_requests(first_response.messages) == []
    host_request = first_response.user_input_requests[0]
    assert (host_request.type, host_request.name) == ("function_call", "host_read")
    assert approval_calls == 0

    assert host_request.call_id is not None
    host_result = Content.from_function_result(call_id=host_request.call_id, result="host result")
    host_result.id = host_request.id
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["done"]))]
    final_response = await agent.run(host_result, session=session)

    assert final_response.text == "done"
    assert approval_calls == 1


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_tool_approval_middleware_keeps_manual_approvals_together_with_host_pause(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
) -> None:
    """A Host-owned sibling prevents manual approvals from being split into separate batches."""
    from agent_framework import FunctionTool

    @tool(name="first_guarded", approval_mode="always_require")
    def first_guarded() -> str:
        return "first"

    @tool(name="second_guarded", approval_mode="always_require")
    def second_guarded() -> str:
        return "second"

    host_tool = FunctionTool(name="host_read", func=None, description="Handled by the caller")
    agent = Agent(
        client=chat_client_base,
        tools=[first_guarded, host_tool, second_guarded],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="mixed-manual-host")
    calls = [
        Content.from_function_call(call_id="first", name="first_guarded", arguments={}),
        Content.from_function_call(call_id="host", name="host_read", arguments={}),
        Content.from_function_call(call_id="second", name="second_guarded", arguments={}),
    ]
    response_updates: list[AgentResponseUpdate] = []
    if streaming:
        chat_client_base.streaming_responses = [[ChatResponseUpdate(role="assistant", contents=calls)]]
        response_stream = agent.run("run mixed batch", session=session, stream=True)
        response_updates = [update async for update in response_stream]
        response = await response_stream.get_final_response()
    else:
        chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=calls))]
        response = await agent.run("run mixed batch", session=session)

    if streaming:
        assert [
            _function_call(content).name if content.type == "function_approval_request" else content.name
            for update in response_updates
            for content in update.user_input_requests
        ] == ["first_guarded", "host_read", "second_guarded"]
    response_request_names = [
        _function_call(content).name if content.type == "function_approval_request" else content.name
        for content in response.user_input_requests
    ]
    if streaming:
        assert set(response_request_names) == {"first_guarded", "host_read", "second_guarded"}
    else:
        assert response_request_names == ["first_guarded", "host_read", "second_guarded"]
    state = session.state[DEFAULT_TOOL_APPROVAL_SOURCE_ID]
    assert isinstance(state, dict)
    assert state["queued_approval_requests"] == []


@pytest.mark.parametrize("approval_first", [True, False], ids=["approval-first", "host-first"])
async def test_tool_approval_middleware_preserves_split_streamed_mixed_batch_order(
    chat_client_base: MockBaseChatClient,
    approval_first: bool,
) -> None:
    """Separately streamed approval and Host pauses remain one ordered batch."""
    from agent_framework import FunctionTool
    from agent_framework._middleware import AgentContext

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        return "guarded"

    host_tool = FunctionTool(name="host_read", func=None, description="Handled by the caller")
    agent = Agent(client=chat_client_base, tools=[guarded, host_tool])
    approval_call = Content.from_function_call(call_id="guarded", name="guarded", arguments={})
    approval_request = Content.from_function_approval_request(id="guarded", function_call=approval_call)
    host_request = Content.from_function_call(call_id="host", name="host_read", arguments={})
    host_request.user_input_request = True
    ordered_requests = [approval_request, host_request] if approval_first else [host_request, approval_request]
    context = AgentContext(
        agent=agent,
        messages=[],
        session=AgentSession(),
        stream=True,
    )
    middleware = ToolApprovalMiddleware()
    state = ToolApprovalState()

    async def inner_stream():
        for request in ordered_requests:
            yield AgentResponseUpdate(role="assistant", contents=[request])

    async def call_next() -> None:
        context.result = ResponseStream(inner_stream(), finalizer=AgentResponse.from_updates)

    response_stream = middleware._process_stream(  # pyright: ignore[reportPrivateUsage]
        context,
        call_next,
        state,
    )
    updates = [update async for update in response_stream]

    assert [content for update in updates for content in update.user_input_requests] == ordered_requests
    assert state.queued_approval_requests == []


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_tool_approval_middleware_policy_approval_reclassifies_host_tool(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
) -> None:
    """A policy-approved Host tool should request Host input instead of local execution."""
    host_tool = FunctionTool(
        name="guarded_host",
        func=None,
        description="Handled by the caller",
        approval_mode="always_require",
    )
    agent = Agent(
        client=chat_client_base,
        tools=[host_tool],
        middleware=[
            ToolApprovalMiddleware(auto_approval_rules=[lambda function_call: function_call.name == "guarded_host"])
        ],
    )
    session = AgentSession(session_id="guarded-host")
    function_call = Content.from_function_call(call_id="host", name="guarded_host", arguments={})
    if streaming:
        chat_client_base.streaming_responses = [[ChatResponseUpdate(role="assistant", contents=[function_call])]]
        response_stream = agent.run("run Host tool", session=session, stream=True)
        _ = [update async for update in response_stream]
        response = await response_stream.get_final_response()
    else:
        chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=[function_call]))]
        response = await agent.run("run Host tool", session=session)

    assert _approval_requests(response.messages) == []
    assert [(content.type, content.name) for content in response.user_input_requests] == [
        ("function_call", "guarded_host")
    ]


async def test_tool_approval_middleware_streams_standalone_user_input_immediately(
    chat_client_base: MockBaseChatClient,
) -> None:
    """A standalone user-input request must not wait for the inner stream to finish."""
    from agent_framework._middleware import AgentContext

    release_stream = asyncio.Event()
    request = Content.from_oauth_consent_request(consent_link="https://example.com/consent")
    context = AgentContext(
        agent=Agent(client=chat_client_base),
        messages=[],
        session=AgentSession(),
        stream=True,
    )
    middleware = ToolApprovalMiddleware()

    async def inner_stream():
        yield AgentResponseUpdate(role="assistant", contents=[request])
        await release_stream.wait()

    async def call_next() -> None:
        context.result = ResponseStream(inner_stream(), finalizer=AgentResponse.from_updates)

    response_stream = middleware._process_stream(  # pyright: ignore[reportPrivateUsage]
        context,
        call_next,
        ToolApprovalState(),
    )
    iterator = response_stream.__aiter__()
    first_update = await asyncio.wait_for(anext(iterator), timeout=1)

    assert first_update.user_input_requests == [request]
    release_stream.set()
    assert [update async for update in iterator] == []


async def test_tool_approval_middleware_emits_mixed_update_metadata_once(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Approval filtering must not duplicate terminal or provider metadata."""
    from agent_framework._middleware import AgentContext

    function_call = Content.from_function_call(call_id="guarded", name="guarded", arguments={})
    approval_request = Content.from_function_approval_request(id="guarded", function_call=function_call)
    raw_marker = object()
    context = AgentContext(
        agent=Agent(client=chat_client_base),
        messages=[],
        session=AgentSession(),
        stream=True,
    )
    middleware = ToolApprovalMiddleware()

    async def inner_stream():
        yield AgentResponseUpdate(
            role="assistant",
            contents=[Content.from_text("note"), approval_request],
            finish_reason="tool_calls",
            continuation_token={},
            raw_representation=raw_marker,
        )

    async def call_next() -> None:
        context.result = ResponseStream(inner_stream(), finalizer=AgentResponse.from_updates)

    response_stream = middleware._process_stream(  # pyright: ignore[reportPrivateUsage]
        context,
        call_next,
        ToolApprovalState(),
    )
    updates = [update async for update in response_stream]

    assert len(updates) == 1
    assert [content.type for content in updates[0].contents] == ["text", "function_approval_request"]
    assert updates[0].finish_reason == "tool_calls"
    assert updates[0].continuation_token == {}
    assert updates[0].raw_representation is raw_marker


async def test_tool_approval_middleware_auto_approved_loops_share_function_call_budget(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Auto-approved re-entry should not reset max_function_calls."""
    calls = 0

    @tool(name="budgeted_tool", approval_mode="always_require")
    def budgeted_tool(value: str) -> str:
        nonlocal calls
        calls += 1
        return value

    def auto_approve_budgeted_tool(function_call: Content) -> bool:
        return function_call.name == "budgeted_tool"

    chat_client_base.function_invocation_configuration["max_function_calls"] = 1
    agent = Agent(
        client=chat_client_base,
        tools=[budgeted_tool],
        middleware=[ToolApprovalMiddleware(auto_approval_rules=[auto_approve_budgeted_tool])],
    )
    session = AgentSession(session_id="shared-budget-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_first",
                        name="budgeted_tool",
                        arguments='{"value": "first"}',
                    )
                ],
            )
        ),
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_second",
                        name="budgeted_tool",
                        arguments='{"value": "second"}',
                    )
                ],
            )
        ),
    ]

    response = await agent.run("call repeatedly", session=session)

    assert response.text == "I broke out of the function invocation loop..."
    assert calls == 1


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_auto_approval_resolves_after_iteration_budget_is_exhausted(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
) -> None:
    """Approval resolution must run before the model-iteration budget is checked."""
    calls = 0

    @tool(name="last_iteration_tool", approval_mode="always_require")
    def last_iteration_tool() -> str:
        nonlocal calls
        calls += 1
        return "executed"

    chat_client_base.function_invocation_configuration["max_iterations"] = 1
    agent = Agent(
        client=chat_client_base,
        tools=[last_iteration_tool],
        middleware=[ToolApprovalMiddleware(auto_approval_rules=[lambda function_call: True])],
    )
    session = AgentSession(session_id=f"approval-iteration-budget-{streaming}")
    function_call = Content.from_function_call(
        call_id="call_last_iteration",
        name="last_iteration_tool",
        arguments="{}",
    )

    if streaming:
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=[function_call])],
            [ChatResponseUpdate(role="assistant", contents=[Content.from_text("unused")])],
        ]
        response_stream = agent.run("run once", stream=True, session=session)
        updates = [update async for update in response_stream]
        response = await response_stream.get_final_response()
        assert any(content.type == "function_result" for update in updates for content in update.contents)
    else:
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=[function_call])),
            ChatResponse(messages=Message(role="assistant", contents=["unused"])),
        ]
        response = await agent.run("run once", session=session)

    assert calls == 1
    assert any(content.type == "function_result" for message in response.messages for content in message.contents)
    assert response.text == "I broke out of the function invocation loop..."


async def test_tool_approval_middleware_queues_streamed_approval_requests(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Streaming approval requests should also be queued one at a time."""
    calls = 0

    @tool(name="first_streamed_tool", approval_mode="always_require")
    def first_streamed_tool() -> str:
        nonlocal calls
        calls += 1
        return "first"

    @tool(name="second_streamed_tool", approval_mode="always_require")
    def second_streamed_tool() -> str:
        nonlocal calls
        calls += 1
        return "second"

    agent = Agent(
        client=chat_client_base,
        tools=[first_streamed_tool, second_streamed_tool],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="stream-queue-session")
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                contents=[Content.from_function_call(call_id="call_first", name="first_streamed_tool", arguments="{}")],
                role="assistant",
            ),
            ChatResponseUpdate(
                contents=[
                    Content.from_function_call(call_id="call_second", name="second_streamed_tool", arguments="{}")
                ],
                role="assistant",
            ),
        ]
    ]

    first_stream = agent.run("call both", stream=True, session=session)
    first_updates = [update async for update in first_stream]
    first_requests = [content for update in first_updates for content in update.user_input_requests]
    assert [_function_call(request).name for request in first_requests] == ["first_streamed_tool"]
    assert calls == 0

    second_stream = agent.run(
        first_requests[0].to_function_approval_response(approved=True),
        stream=True,
        session=session,
    )
    second_updates = [update async for update in second_stream]
    second_requests = [content for update in second_updates for content in update.user_input_requests]
    assert [_function_call(request).name for request in second_requests] == ["second_streamed_tool"]
    assert calls == 0

    chat_client_base.streaming_responses = [
        [ChatResponseUpdate(contents=[Content.from_text("done")], role="assistant")]
    ]
    final_stream = agent.run(
        second_requests[0].to_function_approval_response(approved=True),
        stream=True,
        session=session,
    )
    final_updates = [update async for update in final_stream]
    final_response = await final_stream.get_final_response()

    assert "".join(update.text for update in final_updates) == "done"
    assert final_response.text == "done"
    assert calls == 2


async def test_tool_approval_middleware_always_approve_tool_rule(
    chat_client_base: MockBaseChatClient,
) -> None:
    """An always-approve response should add a standing tool-level approval rule."""
    calls = 0

    @tool(name="dangerous_tool", approval_mode="always_require")
    def dangerous_tool(value: str) -> str:
        nonlocal calls
        calls += 1
        return value

    agent = Agent(
        client=chat_client_base,
        tools=[dangerous_tool],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="standing-rule-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_initial",
                        name="dangerous_tool",
                        arguments='{"value": "one"}',
                    )
                ],
            )
        )
    ]

    first_response = await agent.run("call once", session=session)
    first_request = _approval_requests(first_response.messages)[0]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["first done"]))]
    await agent.run(create_always_approve_tool_response(first_request), session=session)

    assert calls == 1

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_auto",
                        name="dangerous_tool",
                        arguments='{"value": "two"}',
                    )
                ],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["second done"])),
    ]

    second_response = await agent.run("call again", session=session)

    assert second_response.text == "second done"
    assert calls == 2


async def test_tool_approval_middleware_standing_rules_include_hosted_server_boundary(
    chat_client_base: MockBaseChatClient,
) -> None:
    """A standing hosted-tool rule should only match the same server_label."""
    calls = 0

    @tool(name="hosted_tool", approval_mode="always_require")
    def hosted_tool() -> str:
        nonlocal calls
        calls += 1
        return "hosted"

    def hosted_approval_request(call_id: str, server_label: str) -> Content:
        function_call = Content.from_function_call(
            call_id=call_id,
            name="hosted_tool",
            arguments="{}",
            id=call_id,
            hosted=True,
            server_name=server_label,
            additional_properties={"server_label": server_label},
        )
        return Content.from_function_approval_request(id=call_id, function_call=function_call)

    agent = Agent(
        client=chat_client_base,
        tools=[hosted_tool],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="hosted-boundary-session")
    chat_client_base.run_responses = [
        ChatResponse(messages=Message(role="assistant", contents=[hosted_approval_request("call_initial", "server-a")]))
    ]

    first_response = await agent.run("call hosted a", session=session)
    first_request = _approval_requests(first_response.messages)[0]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["server a done"]))]
    await agent.run(create_always_approve_tool_response(first_request), session=session)

    assert calls == 0

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[hosted_approval_request("call_same_server", "server-a")],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["same server done"])),
    ]

    same_server_response = await agent.run("call hosted a again", session=session)

    assert same_server_response.text == "same server done"
    assert _approval_requests(same_server_response.messages) == []
    assert calls == 0

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[hosted_approval_request("call_other_server", "server-b")],
            )
        )
    ]

    other_server_response = await agent.run("call hosted b", session=session)

    requests = _approval_requests(other_server_response.messages)
    assert [_function_call(request).additional_properties["server_label"] for request in requests] == ["server-b"]
    assert calls == 0


async def test_tool_approval_middleware_always_approve_tool_with_arguments_rule(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Argument-scoped always-approve rules should require exact argument matches."""
    calls = 0

    @tool(name="argument_scoped_tool", approval_mode="always_require")
    def argument_scoped_tool(value: str) -> str:
        nonlocal calls
        calls += 1
        return value

    agent = Agent(
        client=chat_client_base,
        tools=[argument_scoped_tool],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="argument-rule-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_initial",
                        name="argument_scoped_tool",
                        arguments='{"value": "same"}',
                    )
                ],
            )
        )
    ]

    first_response = await agent.run("call with same", session=session)
    first_request = _approval_requests(first_response.messages)[0]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["first done"]))]
    await agent.run(create_always_approve_tool_with_arguments_response(first_request), session=session)

    assert calls == 1

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_same",
                        name="argument_scoped_tool",
                        arguments='{"value": "same"}',
                    )
                ],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["same done"])),
    ]

    second_response = await agent.run("call with same again", session=session)

    assert second_response.text == "same done"
    assert calls == 2

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_different",
                        name="argument_scoped_tool",
                        arguments='{"value": "different"}',
                    )
                ],
            )
        )
    ]

    third_response = await agent.run("call with different args", session=session)

    requests = _approval_requests(third_response.messages)
    assert [_function_call(request).arguments for request in requests] == ['{"value": "different"}']
    assert calls == 2


async def test_tool_approval_middleware_empty_arguments_rule_is_not_tool_wide(
    chat_client_base: MockBaseChatClient,
) -> None:
    """An argument-scoped no-argument approval should not become a wildcard."""
    calls = 0

    @tool(name="optional_args_tool", approval_mode="always_require")
    def optional_args_tool(value: str = "default") -> str:
        nonlocal calls
        calls += 1
        return value

    agent = Agent(
        client=chat_client_base,
        tools=[optional_args_tool],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="empty-arguments-rule-session")
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_empty",
                        name="optional_args_tool",
                        arguments="{}",
                    )
                ],
            )
        )
    ]

    first_response = await agent.run("call without args", session=session)
    first_request = _approval_requests(first_response.messages)[0]

    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=["empty done"]))]
    await agent.run(create_always_approve_tool_with_arguments_response(first_request), session=session)

    assert calls == 1

    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call_non_empty",
                        name="optional_args_tool",
                        arguments='{"value": "custom"}',
                    )
                ],
            )
        )
    ]

    second_response = await agent.run("call with args", session=session)

    requests = _approval_requests(second_response.messages)
    assert [_function_call(request).arguments for request in requests] == ['{"value": "custom"}']
    assert calls == 1


@pytest.mark.parametrize("via", ["run_options", "default_options"], ids=["run-options", "default-options"])
async def test_streaming_tool_approval_preserves_structured_value(
    chat_client_base: MockBaseChatClient,
    via: str,
) -> None:
    """Streaming ToolApprovalMiddleware must forward response_format to the outer finalizer.

    Regression for https://github.com/microsoft/agent-framework/issues/7418:
    re-wrapping with ``AgentResponse.from_updates`` dropped ``output_format_type``,
    so ``response.value`` was None even when the inner stream had parsed it.
    """
    from pydantic import BaseModel

    class Answer(BaseModel):
        answer: str

    json_text = '{"answer": "42"}'

    @tool(name="echo", approval_mode="always_require")
    def echo(text: str) -> str:
        return text

    # ``Any`` keeps the parametrized options out of ``Agent``'s generic client/options
    # inference: the plain response-format dicts cannot be unified with the fixture's
    # ``MockBaseChatClient[ChatOptions[None]]`` client type.
    default_options: Any = {"response_format": Answer} if via == "default_options" else None
    run_options: Any = {"response_format": Answer} if via == "run_options" else None
    agent = Agent(
        client=chat_client_base,
        tools=[echo],
        middleware=[ToolApprovalMiddleware()],
        default_options=default_options,
    )
    session = AgentSession(session_id=f"structured-stream-{via}")
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_text(json_text)],
                finish_reason="stop",
            )
        ]
    ]

    stream = agent.run("return an Answer", stream=True, session=session, options=run_options)
    async for _update in stream:
        pass
    response = await stream.get_final_response()

    assert response.text == json_text
    assert isinstance(response.value, Answer)
    assert response.value.answer == "42"


async def test_streaming_auto_approved_tool_preserves_structured_value(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Auto-approved tool calls must still parse structured output on the streaming path."""
    from pydantic import BaseModel

    class Answer(BaseModel):
        answer: str

    json_text = '{"answer": "42"}'
    calls = 0

    @tool(name="echo", approval_mode="always_require")
    def echo(text: str) -> str:
        nonlocal calls
        calls += 1
        return text

    agent = Agent(
        client=chat_client_base,
        tools=[echo],
        middleware=[ToolApprovalMiddleware(auto_approval_rules=[lambda function_call: True])],
    )
    session = AgentSession(session_id="structured-stream-auto-approve")
    function_call = Content.from_function_call(call_id="call_echo", name="echo", arguments='{"text": "hi"}')
    chat_client_base.streaming_responses = [
        [ChatResponseUpdate(role="assistant", contents=[function_call])],
        [
            ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_text(json_text)],
                finish_reason="stop",
            )
        ],
    ]

    stream = agent.run(
        "Call echo and return an Answer.",
        stream=True,
        session=session,
        options={"response_format": Answer},
    )
    async for _update in stream:
        pass
    response = await stream.get_final_response()

    assert calls == 1
    assert isinstance(response.value, Answer)
    assert response.value.answer == "42"


async def test_streaming_filtered_approval_preserves_response_metadata(
    chat_client_base: MockBaseChatClient,
) -> None:
    class StampApprovalMetadata(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()
            assert isinstance(context.result, ResponseStream)

            def stamp(update: AgentResponseUpdate) -> AgentResponseUpdate:
                if any(content.type == "function_approval_request" for content in update.contents):
                    update.additional_properties = {"custom": {"approval": "retained"}}
                return update

            context.result = context.result.with_transform_hook(stamp)

    executions: list[str] = []

    @tool(approval_mode="always_require")
    def guarded() -> str:
        executions.append("called")
        return "Done"

    agent = Agent(
        client=chat_client_base,
        tools=[guarded],
        middleware=[
            ToolApprovalMiddleware(auto_approval_rules=[lambda function_call: True]),
            StampApprovalMetadata(),
        ],
    )
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_function_call("call_1", "guarded", arguments={})],
            )
        ],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("Finished")])],
    ]

    stream = agent.run("Test", stream=True, session=agent.create_session())
    updates = [AgentResponseUpdate.from_json(update.to_json()) async for update in stream]
    final = await stream.get_final_response()

    for response in (final, AgentResponse.from_updates(updates)):
        assert response.additional_properties["custom"] == {"approval": "retained"}
        assert not _approval_requests(response.messages)
        assert all(message.contents for message in response.messages)
    assert executions == ["called"]


@pytest.mark.parametrize("terminal", [False, True])
async def test_streaming_buffered_hosted_approval_preserves_continuation(
    chat_client_base: MockBaseChatClient, terminal: bool
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False
    call = Content.from_function_call("call_1", "hosted", arguments={}, hosted=True)
    update = ChatResponseUpdate(
        role="assistant",
        contents=[Content.from_function_approval_request("approval_1", call)],
        continuation_token=cast(Any, {"resume": "token"}),
    )
    _set_operation_state(update, "in_progress")
    provider_updates = [update]
    if terminal:
        terminal_update = ChatResponseUpdate(finish_reason="stop")
        _set_operation_state(terminal_update, "terminal")
        provider_updates.append(terminal_update)
    chat_client_base.streaming_responses = [provider_updates]
    agent = Agent(client=chat_client_base, middleware=[ToolApprovalMiddleware()])

    stream = agent.run("Test", stream=True, session=agent.create_session())
    updates = [update async for update in stream]
    final = await stream.get_final_response()
    restored_updates = [AgentResponseUpdate.from_json(update.to_json()) for update in updates]

    for response in (final, AgentResponse.from_updates(updates), AgentResponse.from_updates(restored_updates)):
        assert response.continuation_token == (None if terminal else {"resume": "token"})
        assert _get_operation_state(response) == ("terminal" if terminal else "in_progress")
        assert len(_approval_requests(response.messages)) == 1
        assert all(message.contents for message in response.messages)


async def test_streaming_auto_approved_tool_preserves_value_when_preamble_text_coalesces(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Preamble assistant text plus a tool call must not clobber the parsed structured value.

    Updates without ``message_id`` are coalesced by ``AgentResponse.from_updates``. If the
    outer finalizer rebuilt from every yielded update, ``Calling echo…{"answer":"42"}``
    would fail to parse. The terminal inner response's value must be kept instead.
    """
    from pydantic import BaseModel

    class Answer(BaseModel):
        answer: str

    json_text = '{"answer": "42"}'
    calls = 0

    @tool(name="echo", approval_mode="always_require")
    def echo(text: str) -> str:
        nonlocal calls
        calls += 1
        return text

    agent = Agent(
        client=chat_client_base,
        tools=[echo],
        middleware=[ToolApprovalMiddleware(auto_approval_rules=[lambda function_call: True])],
    )
    session = AgentSession(session_id="structured-stream-auto-approve-preamble")
    function_call = Content.from_function_call(call_id="call_echo", name="echo", arguments='{"text": "hi"}')
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(role="assistant", contents=[Content.from_text("Calling echo…")]),
            ChatResponseUpdate(role="assistant", contents=[function_call]),
        ],
        [
            ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_text(json_text)],
                finish_reason="stop",
            )
        ],
    ]

    stream = agent.run(
        "Call echo and return an Answer.",
        stream=True,
        session=session,
        options={"response_format": Answer},
    )
    updates = [update async for update in stream]
    response = await stream.get_final_response()

    assert any("Calling echo" in (content.text or "") for update in updates for content in update.contents)
    assert calls == 1
    assert isinstance(response.value, Answer)
    assert response.value.answer == "42"


async def test_non_streaming_tool_approval_preserves_structured_value(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Non-streaming ToolApprovalMiddleware already returns the inner AgentResponse."""
    from pydantic import BaseModel

    class Answer(BaseModel):
        answer: str

    json_text = '{"answer": "42"}'

    @tool(name="echo", approval_mode="always_require")
    def echo(text: str) -> str:
        return text

    agent = Agent(
        client=chat_client_base,
        tools=[echo],
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="structured-non-stream")
    chat_client_base.run_responses = [ChatResponse(messages=Message(role="assistant", contents=[json_text]))]

    response = await agent.run(
        "return an Answer",
        session=session,
        options={"response_format": Answer},
    )

    assert isinstance(response.value, Answer)
    assert response.value.answer == "42"


async def test_streaming_tool_approval_defers_structured_parse_error_to_value_access(
    chat_client_base: MockBaseChatClient,
) -> None:
    """A structured-output parse failure must surface on ``value`` access, not while streaming.

    The outer finalizer resolves the terminal inner response's value eagerly so a coalesced
    preamble cannot mask it (#7418). When that resolution fails, the value is left unset so
    the outer response still parses lazily on ``value`` access — streaming iteration and
    finalization succeed, matching the error timing of a middleware-free streaming run.
    """
    from pydantic import BaseModel

    class Answer(BaseModel):
        answer: str

    bad_text = "not json"

    agent = Agent(
        client=chat_client_base,
        middleware=[ToolApprovalMiddleware()],
    )
    session = AgentSession(session_id="structured-stream-parse-error")
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_text(bad_text)],
                finish_reason="stop",
            )
        ]
    ]

    stream = agent.run("return an Answer", stream=True, session=session, options={"response_format": Answer})
    async for _ in stream:
        pass  # must not raise
    response = await stream.get_final_response()

    assert response.text == bad_text
    with pytest.raises(ValueError):
        _ = response.value


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_tool_approval_clears_budget_on_turn_failure(
    chat_client_base: MockBaseChatClient,
    streaming: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed turn must clear per-attempt budget state from session so retries get full budget."""
    from agent_framework._tools import _FUNCTION_INVOCATION_BUDGET_STATE_KEY

    def sample_tool(value: str) -> str:
        return f"tool:{value}"

    agent = Agent(
        client=chat_client_base,
        tools=[sample_tool],
        middleware=[ToolApprovalMiddleware(auto_approval_rules=[lambda _: True])],
    )
    session = AgentSession(session_id="retry-budget-test")

    if streaming:
        chat_client_base.streaming_responses = [
            [
                ChatResponseUpdate(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="c1",
                            name="sample_tool",
                            arguments='{"value": "1"}',
                        )
                    ],
                )
            ]
        ]
        orig_stream = chat_client_base._get_streaming_response

        def failing_stream(**kwargs: Any) -> Any:
            if chat_client_base.call_count == 1:
                raise RuntimeError("transient provider error")
            return orig_stream(**kwargs)

        monkeypatch.setattr(chat_client_base, "_get_streaming_response", failing_stream)
        with pytest.raises(RuntimeError, match="transient provider error"):
            stream = agent.run("call tool", stream=True, session=session)
            async for _ in stream:
                pass
    else:
        chat_client_base.run_responses = [
            ChatResponse(
                messages=Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="c1",
                            name="sample_tool",
                            arguments='{"value": "1"}',
                        )
                    ],
                )
            )
        ]
        orig_non_stream = chat_client_base._get_non_streaming_response

        async def failing_non_stream(**kwargs: Any) -> Any:
            if chat_client_base.call_count == 1:
                raise RuntimeError("transient provider error")
            return await orig_non_stream(**kwargs)

        monkeypatch.setattr(chat_client_base, "_get_non_streaming_response", failing_non_stream)
        with pytest.raises(RuntimeError, match="transient provider error"):
            await agent.run("call tool", session=session)

    assert _FUNCTION_INVOCATION_BUDGET_STATE_KEY not in session.state
