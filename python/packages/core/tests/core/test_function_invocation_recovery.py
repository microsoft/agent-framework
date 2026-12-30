# Copyright (c) Microsoft. All rights reserved.

"""Session recovery after a fail-closed abort or a model failure inside the function-invocation loop.

A run that stops after tools produced results must keep those results. The session must accept the next turn, and the
caller must be able to retry the same input without running a tool twice. Each test pins one path that the loop
handles separately: the model loop, the approved replay, and the deferred replay of a mixed batch.
"""

import asyncio
import copy
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import pytest

from agent_framework import (
    Agent,
    AgentSession,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    ContextProvider,
    FileHistoryProvider,
    FunctionInvocationContext,
    FunctionMiddleware,
    FunctionTool,
    Message,
    MiddlewareFailure,
    MiddlewareTermination,
    ResponseInvalidatedException,
    SessionContext,
    ToolMode,
    tool,
)
from agent_framework._sessions import InMemoryHistoryProvider
from agent_framework._tools import (
    _SECURITY_ARGUMENTS_SNAPSHOT_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
    _abort_function_batch,  # pyright: ignore[reportPrivateUsage]
    _argument_authority_token,  # pyright: ignore[reportPrivateUsage]
    _bind_approval_responses_to_pending_requests,  # pyright: ignore[reportPrivateUsage]
    _filter_pending_settlement_replays,  # pyright: ignore[reportPrivateUsage]
    _has_pending_request_for_response,  # pyright: ignore[reportPrivateUsage]
    _iterate_provider_stream,  # pyright: ignore[reportPrivateUsage]
    _load_pending_function_settlement,  # pyright: ignore[reportPrivateUsage]
    _pair_calls_with_results,  # pyright: ignore[reportPrivateUsage]
    _record_pending_function_settlement,  # pyright: ignore[reportPrivateUsage]
    _rejection_result,  # pyright: ignore[reportPrivateUsage]
    _store_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
)
from agent_framework._types import _APPROVAL_REJECTION_RESULT_KEY  # pyright: ignore[reportPrivateUsage]

from .function_invocation_helpers import (
    PENDING_SETTLEMENT_STATE_KEY,
    FailProviderCall,
    FailStreamAfter,
    FailStreamFinalization,
    RecordRequests,
    StrictToolPairing,
    approval_response_message,
    call,
    describe,
    host_result_message,
    persist_and_reload,
    run_agent,
    script_turns,
    service_managed_agent,
    settlement_record_messages,
    settlement_record_results,
    store_history_on_service,
)

if TYPE_CHECKING:
    from .conftest import MockBaseChatClient

ABORT_RESULT = "Error: Tool execution was aborted by middleware before a result was produced."
REJECTION_RESULT = "Error: Tool call invocation was rejected by user."

stream_modes = pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])


@stream_modes
async def test_recorded_result_survives_session_serialization(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A host that persists sessions stores the settlement record as JSON, and the next run must read it back."""
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    provider = InMemoryHistoryProvider()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[provider],
        middleware=[FailProviderCall(2), StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream)

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    reloaded = persist_and_reload(session)
    script_turns(chat_client_base, ["done"], stream=stream)
    response = await run_agent(agent, None, reloaded, stream=stream)

    assert response.text == "done"
    assert runs == ["lookup"]
    assert describe(reloaded.state[provider.source_id]["messages"]) == [
        "user:text:go",
        "assistant:function_call:c1",
        "tool:function_result:c1",
        "assistant:text:done",
    ]


@stream_modes
async def test_approved_replay_keeps_result_through_model_failure(
    chat_client_base: "MockBaseChatClient", stream: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """An approved tool's result survives a failing model call, and a verbatim retry does not run the tool again.

    The retry sends what an uninterrupted run sends: the call and its result, with no stale approval request between
    them, and it logs no warning for the decision that its own restored result already answers.
    """
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "guarded-result"

    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[guarded],
        context_providers=[provider],
        middleware=[FailProviderCall(2), StrictToolPairing(), recorder],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream)
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, approval, session, stream=stream)

    assert runs == ["guarded"]
    assert settlement_record_results(session) == [("c1", "guarded-result", None)]

    script_turns(chat_client_base, ["final"], stream=stream)
    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        response = await run_agent(agent, approval, session, stream=stream)

    assert response.text == "final"
    assert runs == ["guarded"]
    assert describe(recorder.requests[-1].messages) == [
        "user:text:go",
        "assistant:function_call:c1",
        "tool:function_result:c1",
    ]
    assert "Ignored an approval response" not in caplog.text
    assert describe(session.state[provider.source_id]["messages"]) == [
        "user:text:go",
        "assistant:function_call:c1",
        "assistant:function_approval_request:c1",
        "user:function_approval_response:c1",
        "tool:function_result:c1",
        "assistant:text:final",
    ]


@stream_modes
async def test_aborted_approved_replay_records_results_only(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """The earlier run already stored the replayed call, so the record holds only its result.

    A duplicated call would make a strict provider reject every later request over this session.
    """
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        raise MiddlewareFailure("tool abort")

    provider = InMemoryHistoryProvider()
    agent = Agent(
        client=chat_client_base,
        tools=[guarded],
        context_providers=[provider],
        middleware=[StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream)
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream))

    with pytest.raises(MiddlewareFailure, match="tool abort"):
        await run_agent(agent, approval, session, stream=stream)

    assert [message.role for message in settlement_record_messages(session)] == ["tool"]
    assert settlement_record_results(session) == [("c1", ABORT_RESULT, "FunctionInvocationError")]

    script_turns(chat_client_base, ["hello"], stream=stream)
    next_turn = await run_agent(agent, "hi", persist_and_reload(session), stream=stream)
    assert next_turn.text == "hello"

    script_turns(chat_client_base, ["final"], stream=stream)
    retry = await run_agent(agent, approval, session, stream=stream)

    assert retry.text == "final"
    assert runs == ["guarded"]
    assert describe(session.state[provider.source_id]["messages"]) == [
        "user:text:go",
        "assistant:function_call:c1",
        "assistant:function_approval_request:c1",
        "user:function_approval_response:c1",
        "tool:function_result:c1",
        "assistant:text:final",
    ]


@stream_modes
@pytest.mark.parametrize("order", ["sibling_first", "rejected_first"])
async def test_rejected_decision_survives_an_aborted_deferred_sibling(
    chat_client_base: "MockBaseChatClient", stream: bool, order: str
) -> None:
    """A rejection is a result that already exists, so an abort in the same resume must not lose it.

    The resume consumes the pending request before any tool runs. Without the rejection in the record, the retry hides
    the rejected call from the model, which then asks for the guarded tool again.
    """
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        raise MiddlewareFailure("sibling abort")

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "guarded-result"

    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup, guarded],
        context_providers=[provider],
        middleware=[StrictToolPairing(), recorder],
    )
    session = agent.create_session()
    calls = [call("c-l", "lookup"), call("c-g", "guarded")]
    results = [("c-l", ABORT_RESULT, "FunctionInvocationError"), ("c-g", REJECTION_RESULT, None)]
    if order == "rejected_first":
        calls.reverse()
        results.reverse()
    script_turns(chat_client_base, calls, stream=stream)
    rejection = approval_response_message(await run_agent(agent, "go", session, stream=stream), approved=False)

    with pytest.raises(MiddlewareFailure, match="sibling abort"):
        await run_agent(agent, rejection, session, stream=stream)

    assert settlement_record_results(session) == results

    script_turns(chat_client_base, ["final"], stream=stream)
    retry = await run_agent(agent, rejection, session, stream=stream)

    call_ids = [call_id for call_id, _, _ in results]
    assert retry.text == "final"
    assert runs == ["lookup"]
    assert describe(recorder.requests[-1].messages) == [
        "user:text:go",
        *(f"assistant:function_call:{call_id}" for call_id in call_ids),
        *(f"tool:function_result:{call_id}" for call_id in call_ids),
    ]
    assert [
        content.result
        for message in recorder.requests[-1].messages
        for content in message.contents
        if content.type == "function_result"
    ] == [result for _, result, _ in results]


@stream_modes
async def test_aborted_replay_settles_a_rejected_decision_on_the_service_conversation(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """The service holds both calls, so the settlement answers the aborted sibling and the rejected call."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        raise MiddlewareFailure("sibling abort")

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        return "guarded-result"

    store_history_on_service(chat_client_base)
    recorder = RecordRequests()
    agent = Agent(client=chat_client_base, tools=[lookup, guarded], middleware=[recorder])
    session = agent.create_session()
    script_turns(
        chat_client_base,
        [call("c-l", "lookup"), call("c-g", "guarded")],
        stream=stream,
        conversation_id="resp_1",
    )
    rejection = approval_response_message(await run_agent(agent, "go", session, stream=stream), approved=False)

    chat_client_base.run_responses = [
        ChatResponse(messages=Message(role="assistant", contents=["settled"]), conversation_id="resp_2")
    ]
    with pytest.raises(MiddlewareFailure, match="sibling abort"):
        await run_agent(agent, rejection, session, stream=stream)

    settlement = recorder.requests[-1]
    assert settlement.tool_choice == "none"
    assert settlement.conversation_id == "resp_1"
    assert settlement.result_call_ids == ["c-l", "c-g"]
    assert session.service_session_id == "resp_2"


@stream_modes
@pytest.mark.parametrize("approved", [True, False], ids=["approved", "rejected"])
async def test_decision_next_to_a_host_result_survives_an_aborted_deferred_sibling(
    chat_client_base: "MockBaseChatClient", stream: bool, approved: bool
) -> None:
    """A Host result, an approval decision and a deferred local tool arrive in one resume, and the local tool aborts.

    The caller owns the Host result and sends it again. The decision already has its result, so the retry keeps it and
    runs nothing twice.
    """
    runs: list[str] = []

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool() -> str:
        runs.append("local")
        raise MiddlewareFailure("deferred abort")

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "guarded-result"

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[local_tool, guarded, host_tool],
        context_providers=[provider],
        middleware=[StrictToolPairing(), recorder],
    )
    session = agent.create_session()
    script_turns(
        chat_client_base,
        [call("h1", "host_tool"), call("g1", "guarded"), call("l1", "local_tool")],
        stream=stream,
    )
    paused = await run_agent(agent, "go", session, stream=stream)
    resume = [host_result_message(paused), approval_response_message(paused, approved=approved)]
    decision_result = "guarded-result" if approved else REJECTION_RESULT

    with pytest.raises(MiddlewareFailure, match="deferred abort"):
        await run_agent(agent, resume, session, stream=stream)

    assert settlement_record_results(session) == [
        ("g1", decision_result, None),
        ("l1", ABORT_RESULT, "FunctionInvocationError"),
    ]

    script_turns(chat_client_base, ["final"], stream=stream)
    retry = await run_agent(agent, resume, session, stream=stream)

    assert retry.text == "final"
    assert sorted(runs) == (["guarded", "local"] if approved else ["local"])
    assert describe(recorder.requests[-1].messages) == [
        "user:text:go",
        "assistant:function_call:h1",
        "assistant:function_call:g1",
        "assistant:function_call:l1",
        "tool:function_result:h1",
        "tool:function_result:g1",
        "tool:function_result:l1",
    ]
    assert [
        (content.call_id, content.result)
        for message in recorder.requests[-1].messages
        for content in message.contents
        if content.type == "function_result"
    ] == [("h1", "host result"), ("g1", decision_result), ("l1", ABORT_RESULT)]


@stream_modes
async def test_aborted_deferred_mixed_batch_records_results_only(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A deferred local tool aborts when the Host answers its half of a mixed batch; the session stays usable."""
    runs: list[str] = []

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool() -> str:
        runs.append("local")
        raise MiddlewareFailure("deferred abort")

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    provider = InMemoryHistoryProvider()
    agent = Agent(
        client=chat_client_base,
        tools=[local_tool, host_tool],
        context_providers=[provider],
        middleware=[StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("h1", "host_tool"), call("l1", "local_tool")], stream=stream)
    host_result = host_result_message(await run_agent(agent, "go", session, stream=stream))

    with pytest.raises(MiddlewareFailure, match="deferred abort"):
        await run_agent(agent, host_result, session, stream=stream)

    assert runs == ["local"]
    assert [message.role for message in settlement_record_messages(session)] == ["tool"]
    assert settlement_record_results(session) == [("l1", ABORT_RESULT, "FunctionInvocationError")]

    script_turns(chat_client_base, ["hello"], stream=stream)
    next_turn = await run_agent(agent, "hi", persist_and_reload(session), stream=stream)
    assert next_turn.text == "hello"

    script_turns(chat_client_base, ["final"], stream=stream)
    retry = await run_agent(agent, host_result, session, stream=stream)

    assert retry.text == "final"
    assert runs == ["local"]
    assert describe(session.state[provider.source_id]["messages"]) == [
        "user:text:go",
        "assistant:function_call:h1",
        "assistant:function_call:l1",
        "tool:function_result:h1",
        "tool:function_result:l1",
        "assistant:text:final",
    ]


@stream_modes
async def test_aborted_deferred_mixed_batch_settles_service_conversation_with_host_result(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """The Host's result never reached the service, so the settlement request sends it with the error result.

    The service holds both calls of the mixed batch. It rejects any later request until each call has an output.
    """

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool() -> str:
        raise MiddlewareFailure("deferred abort")

    store_history_on_service(chat_client_base)
    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    recorder = RecordRequests()
    agent = Agent(client=chat_client_base, tools=[local_tool, host_tool], middleware=[recorder])
    session = agent.create_session()
    script_turns(
        chat_client_base,
        [call("h1", "host_tool"), call("l1", "local_tool")],
        stream=stream,
        conversation_id="resp_1",
    )
    host_result = host_result_message(await run_agent(agent, "go", session, stream=stream))
    assert session.service_session_id == "resp_1"

    chat_client_base.run_responses = [
        ChatResponse(messages=Message(role="assistant", contents=["settled"]), conversation_id="resp_2")
    ]
    with pytest.raises(MiddlewareFailure, match="deferred abort"):
        await run_agent(agent, host_result, session, stream=stream)

    settlement = recorder.requests[-1]
    assert settlement.tool_choice == "none"
    assert settlement.conversation_id == "resp_1"
    assert settlement.result_call_ids == ["h1", "l1"]
    assert session.service_session_id == "resp_2"


@stream_modes
async def test_failed_mixed_host_resume_keeps_local_result_for_retry(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A failed request cannot settle a mixed batch without the caller-owned Host result."""
    runs: list[str] = []

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool() -> str:
        runs.append("local")
        return "local-result"

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    store_history_on_service(chat_client_base)
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[local_tool, host_tool],
        middleware=[recorder, FailProviderCall(2)],
    )
    session = agent.create_session()
    script_turns(
        chat_client_base,
        [call("h1", "host_tool"), call("l1", "local_tool")],
        stream=stream,
        conversation_id="resp_1",
    )
    host_result = host_result_message(await run_agent(agent, "go", session, stream=stream))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, host_result, session, stream=stream)

    assert runs == ["local"]
    assert settlement_record_results(session) == [("l1", "local-result", None)]
    assert session.service_session_id == "resp_1"

    script_turns(chat_client_base, ["final"], stream=stream, conversation_id="resp_2")
    retry = await run_agent(agent, host_result, session, stream=stream)

    assert retry.text == "final"
    assert runs == ["local"]
    assert recorder.requests[-1].result_call_ids == ["h1", "l1"]
    assert session.state.get(PENDING_SETTLEMENT_STATE_KEY) is None
    assert session.service_session_id == "resp_2"


@stream_modes
async def test_failed_mixed_host_approval_keeps_local_result_for_retry(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A local approval result stays recoverable when its sibling Host result belongs to the caller."""
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "guarded-result"

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    store_history_on_service(chat_client_base)
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[guarded, host_tool],
        middleware=[recorder, FailProviderCall(2)],
    )
    session = agent.create_session()
    script_turns(
        chat_client_base,
        [call("h1", "host_tool"), call("g1", "guarded")],
        stream=stream,
        conversation_id="resp_1",
    )
    paused = await run_agent(agent, "go", session, stream=stream)
    resume = [host_result_message(paused), approval_response_message(paused)]

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, resume, session, stream=stream)

    assert runs == ["guarded"]
    assert settlement_record_results(session) == [("g1", "guarded-result", None)]

    script_turns(chat_client_base, ["final"], stream=stream, conversation_id="resp_2")
    completed = await run_agent(agent, resume, session, stream=stream)

    assert completed.text == "final"
    assert runs == ["guarded"]
    assert recorder.requests[-1].result_call_ids == ["h1", "g1"]
    assert session.state.get(PENDING_SETTLEMENT_STATE_KEY) is None


@stream_modes
async def test_failed_mixed_host_resume_with_local_history_records_the_local_result_once(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """Local recovery records the result before the request. The failure must not record it a second time."""
    runs: list[str] = []

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool() -> str:
        runs.append("local")
        return "local-result"

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    agent = Agent(
        client=chat_client_base,
        tools=[local_tool, host_tool],
        context_providers=[InMemoryHistoryProvider()],
        middleware=[FailProviderCall(2), StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("h1", "host_tool"), call("l1", "local_tool")], stream=stream)
    host_result = host_result_message(await run_agent(agent, "go", session, stream=stream))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, host_result, session, stream=stream)

    assert runs == ["local"]
    assert settlement_record_results(session) == [("l1", "local-result", None)]

    script_turns(chat_client_base, ["final"], stream=stream)
    retry = await run_agent(agent, host_result, session, stream=stream)

    assert retry.text == "final"
    assert runs == ["local"]


@stream_modes
async def test_failed_approval_after_a_partial_host_resume_keeps_the_staged_host_result(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """An earlier resume supplied the Host result. No request has carried it, so a failed request keeps it too."""
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "guarded-result"

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    store_history_on_service(chat_client_base)
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[guarded, host_tool],
        middleware=[recorder, FailProviderCall(2)],
    )
    session = agent.create_session()
    script_turns(
        chat_client_base,
        [call("h1", "host_tool"), call("g1", "guarded")],
        stream=stream,
        conversation_id="resp_1",
    )
    paused = await run_agent(agent, "go", session, stream=stream)
    await run_agent(agent, host_result_message(paused), session, stream=stream)
    approval = approval_response_message(paused)

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, approval, session, stream=stream)

    assert runs == ["guarded"]
    assert settlement_record_results(session) == [("g1", "guarded-result", None)]

    script_turns(chat_client_base, ["final"], stream=stream, conversation_id="resp_2")
    completed = await run_agent(agent, approval, session, stream=stream)

    assert completed.text == "final"
    assert runs == ["guarded"]
    assert sorted(cast(list[str], recorder.requests[-1].result_call_ids)) == ["g1", "h1"]
    assert session.state.get(PENDING_SETTLEMENT_STATE_KEY) is None


@stream_modes
async def test_aborted_approved_replay_settles_service_conversation(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """An approved tool aborts on a service-managed conversation. The service still holds the call, so settle it."""

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        raise MiddlewareFailure("tool abort")

    store_history_on_service(chat_client_base)
    recorder = RecordRequests()
    agent = Agent(client=chat_client_base, tools=[guarded], middleware=[recorder])
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream, conversation_id="resp_1")
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream))
    assert session.service_session_id == "resp_1"

    chat_client_base.run_responses = [
        ChatResponse(messages=Message(role="assistant", contents=["settled"]), conversation_id="resp_2")
    ]
    with pytest.raises(MiddlewareFailure, match="tool abort"):
        await run_agent(agent, approval, session, stream=stream)

    settlement = recorder.requests[-1]
    assert settlement.tool_choice == "none"
    assert settlement.conversation_id == "resp_1"
    assert settlement.result_call_ids == ["c1"]
    assert session.service_session_id == "resp_2"


@stream_modes
async def test_settlement_failure_does_not_mask_the_abort(
    chat_client_base: "MockBaseChatClient", stream: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """The settlement request is best effort. When it fails too, the caller still receives the original abort."""

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool() -> str:
        raise MiddlewareFailure("tool abort")

    store_history_on_service(chat_client_base)
    agent = Agent(client=chat_client_base, tools=[local_tool], middleware=[FailProviderCall(2)])
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "local_tool")], stream=stream, conversation_id="resp_1")

    with (
        caplog.at_level(logging.WARNING, logger="agent_framework"),
        pytest.raises(MiddlewareFailure, match="tool abort"),
    ):
        await run_agent(agent, "go", session, stream=stream)

    assert "Failed to settle dangling function calls" in caplog.text
    assert session.service_session_id == "resp_1"


@stream_modes
async def test_invalidated_response_after_a_tool_ran_gets_no_settlement(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """Provider invalidation is not a tool failure: no follow-up model call may run, and the continuation stays put."""
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    store_history_on_service(chat_client_base)
    invalidating = FailProviderCall(2, error=ResponseInvalidatedException("provider invalidated the response"))
    agent = Agent(client=chat_client_base, tools=[lookup], middleware=[invalidating])
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream, conversation_id="resp_1")

    with pytest.raises(ResponseInvalidatedException):
        await run_agent(agent, "go", session, stream=stream)

    assert runs == ["lookup"]
    assert invalidating.calls == 2
    assert session.service_session_id == "resp_1"


def _settled_response(conversation_id: str) -> ChatResponse:
    return ChatResponse(messages=Message(role="assistant", contents=["settled"]), conversation_id=conversation_id)


@stream_modes
async def test_failed_model_call_after_a_tool_settles_the_service_conversation(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A tool ran, and the model request that would carry its result failed. The result must still reach the service.

    The service holds the call. It rejects every later request over this conversation until the call has an output.
    """
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], FailProviderCall(2))
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream, conversation_id="resp_1")
    chat_client_base.run_responses.append(_settled_response("resp_2"))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    _, failed, settlement = recorder.requests
    assert runs == ["lookup"]
    assert failed.result_call_ids == ["c1"]
    assert (settlement.tool_choice, settlement.conversation_id, settlement.result_call_ids) == (
        "none",
        "resp_1",
        ["c1"],
    )
    assert session.service_session_id == "resp_2"


@stream_modes
async def test_failed_model_call_settles_only_the_results_the_service_has_not_seen(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """The second model request carried the first batch's results. After it succeeds, only the second batch is open."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], FailProviderCall(3))
    script_turns(
        chat_client_base,
        [call("c1", "lookup")],
        [call("c2", "lookup")],
        stream=stream,
        conversation_id=["resp_1", "resp_2"],
    )
    chat_client_base.run_responses.append(_settled_response("resp_3"))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    settlement = recorder.requests[-1]
    assert (settlement.tool_choice, settlement.conversation_id, settlement.result_call_ids) == (
        "none",
        "resp_2",
        ["c2"],
    )
    assert session.service_session_id == "resp_3"


@stream_modes
async def test_failed_final_model_call_settles_the_service_conversation(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """The iteration limit sends one last request without tools. When it fails, its results are still unsent."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    chat_client_base.function_invocation_configuration["max_iterations"] = 1  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], FailProviderCall(2))
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream, conversation_id="resp_1")
    chat_client_base.run_responses.append(_settled_response("resp_2"))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    settlement = recorder.requests[-1]
    assert (settlement.conversation_id, settlement.result_call_ids) == ("resp_1", ["c1"])
    assert session.service_session_id == "resp_2"


async def test_stream_that_fails_midway_settles_the_service_conversation(
    chat_client_base: "MockBaseChatClient",
) -> None:
    """The service can accept a request, and its stream can still fail after the caller saw some updates."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], FailStreamAfter(2))
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                contents=[call("c1", "lookup")], role="assistant", finish_reason="stop", conversation_id="resp_1"
            )
        ],
        [
            ChatResponseUpdate(contents=[Content.from_text("par")], role="assistant", conversation_id="resp_2"),
            ChatResponseUpdate(
                contents=[Content.from_text("tial")], role="assistant", finish_reason="stop", conversation_id="resp_2"
            ),
        ],
    ]
    chat_client_base.run_responses = [_settled_response("resp_3")]

    with pytest.raises(RuntimeError, match="stream died"):
        await run_agent(agent, "go", session, stream=True)

    settlement = recorder.requests[-1]
    assert (settlement.tool_choice, settlement.conversation_id, settlement.result_call_ids) == (
        "none",
        "resp_1",
        ["c1"],
    )
    assert session.service_session_id == "resp_3"


def _text_update(text: str, conversation_id: str) -> ChatResponseUpdate:
    return ChatResponseUpdate(
        contents=[Content.from_text(text)], role="assistant", finish_reason="stop", conversation_id=conversation_id
    )


@pytest.mark.parametrize(
    ("iteration_limit", "failure", "error"),
    [
        pytest.param(None, lambda: FailStreamFinalization(2), "final response died", id="turn_final_response"),
        pytest.param(1, lambda: FailStreamAfter(2), "stream died", id="tool_free_request_midway"),
        pytest.param(1, lambda: FailStreamFinalization(2), "final response died", id="tool_free_final_response"),
    ],
)
async def test_stream_failure_at_each_stage_settles_the_service_conversation(
    chat_client_base: "MockBaseChatClient", iteration_limit: int | None, failure: Callable[[], Any], error: str
) -> None:
    """A stream can fail while the caller reads it or when its final response is built, in a turn or in the last
    request without tools. Each stage leaves the results of the first batch unsent."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    if iteration_limit is not None:
        chat_client_base.function_invocation_configuration["max_iterations"] = iteration_limit  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], failure())
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                contents=[call("c1", "lookup")], role="assistant", finish_reason="stop", conversation_id="resp_1"
            )
        ],
        [_text_update("partial", "resp_2")],
    ]
    chat_client_base.run_responses = [_settled_response("resp_3")]

    with pytest.raises(RuntimeError, match=error):
        await run_agent(agent, "go", session, stream=True)

    settlement = recorder.requests[-1]
    assert (settlement.tool_choice, settlement.conversation_id, settlement.result_call_ids) == (
        "none",
        "resp_1",
        ["c1"],
    )
    assert session.service_session_id == "resp_3"


async def test_invalidated_stream_after_a_tool_ran_gets_no_settlement(chat_client_base: "MockBaseChatClient") -> None:
    """A provider can invalidate a response after the caller read part of it. No model request may follow."""
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    invalidating = FailStreamAfter(2, error=ResponseInvalidatedException("provider invalidated the response"))
    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], invalidating)
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                contents=[call("c1", "lookup")], role="assistant", finish_reason="stop", conversation_id="resp_1"
            )
        ],
        [_text_update("partial", "resp_2")],
    ]

    with pytest.raises(ResponseInvalidatedException):
        await run_agent(agent, "go", session, stream=True)

    assert runs == ["lookup"]
    assert len(recorder.requests) == 2
    assert session.service_session_id == "resp_1"


@stream_modes
async def test_terminal_settlement_extends_the_response_that_ended_the_run(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A tool ends the run in the second turn. The service chain that holds its call is the second response."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    @tool(name="halt", approval_mode="never_require")
    def halt() -> str:
        raise MiddlewareTermination(result="stopped")

    agent, recorder, session = service_managed_agent(chat_client_base, [lookup, halt])
    script_turns(
        chat_client_base,
        [call("c1", "lookup")],
        [call("c2", "halt")],
        stream=stream,
        conversation_id=["resp_1", "resp_2"],
    )
    chat_client_base.run_responses.append(_settled_response("resp_3"))

    await run_agent(agent, "go", session, stream=stream)

    settlement = recorder.requests[-1]
    assert (settlement.tool_choice, settlement.conversation_id, settlement.result_call_ids) == (
        "none",
        "resp_2",
        ["c2"],
    )
    assert session.service_session_id == "resp_3"


@stream_modes
async def test_failed_terminal_settlement_keeps_the_result_for_retry(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """The service still holds the call when the settlement request fails, so its result must stay for a retry."""
    runs: list[str] = []

    @tool(name="halt", approval_mode="never_require")
    def halt() -> str:
        runs.append("halt")
        raise MiddlewareTermination(result="stopped")

    agent, recorder, session = service_managed_agent(chat_client_base, [halt], FailProviderCall(2))
    script_turns(chat_client_base, [call("c1", "halt")], stream=stream, conversation_id="resp_1")

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    assert runs == ["halt"]
    assert session.service_session_id == "resp_1"
    assert settlement_record_results(session) == [("c1", "stopped", None)]

    script_turns(chat_client_base, ["done"], stream=stream, conversation_id="resp_2")
    retry = await run_agent(agent, None, session, stream=stream)

    assert retry.text == "done"
    assert runs == ["halt"]
    assert (recorder.requests[-1].conversation_id, recorder.requests[-1].result_call_ids) == ("resp_1", ["c1"])
    assert session.state.get(PENDING_SETTLEMENT_STATE_KEY) is None


@stream_modes
async def test_retry_of_an_approved_resume_after_a_settled_failure_runs_the_tool_once(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """The failed resume ran the tool and sent only its result. The caller's own text is not sent twice."""
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "guarded-result"

    agent, recorder, session = service_managed_agent(chat_client_base, [guarded], FailProviderCall(2))
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream, conversation_id="resp_1")
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream))
    note = Message(role="user", contents=["please be brief"])
    chat_client_base.run_responses.append(_settled_response("resp_2"))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, [approval, note], session, stream=stream)

    settlement = recorder.requests[-1]
    assert runs == ["guarded"]
    assert [(content.type, content.call_id) for message in settlement.messages for content in message.contents] == [
        ("function_result", "c1")
    ]
    assert (settlement.tool_choice, settlement.conversation_id) == ("none", "resp_1")
    assert session.service_session_id == "resp_2"

    script_turns(chat_client_base, ["done"], stream=stream, conversation_id="resp_3")
    retry = await run_agent(agent, [approval, note], session, stream=stream)

    assert retry.text == "done"
    assert runs == ["guarded"]
    assert recorder.requests[-1].conversation_id == "resp_2"
    assert describe(recorder.requests[-1].messages) == ["user:text:please be brief"]
    assert session.service_session_id == "resp_3"


@stream_modes
async def test_settlement_after_a_model_failure_is_not_a_background_request(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A background request returns before the service has the outputs, so it cannot settle the thread."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], FailProviderCall(2))
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream, conversation_id="resp_1")
    chat_client_base.run_responses.append(_settled_response("resp_2"))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream, options={"background": True})

    _, failed, settlement = recorder.requests
    assert (failed.background, settlement.background) == (True, False)


@stream_modes
@pytest.mark.parametrize("enable_sensitive_data", [False, True], indirect=True)
async def test_failed_settlement_keeps_the_model_error_and_the_continuation(
    chat_client_base: "MockBaseChatClient",
    stream: bool,
    caplog: pytest.LogCaptureFixture,
    span_exporter: Any,
    enable_sensitive_data: bool,
) -> None:
    """The settlement request is best effort. When it fails too, the caller still gets the model error."""
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], FailProviderCall(2, 3))
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream, conversation_id="resp_1")

    with (
        caplog.at_level(logging.WARNING, logger="agent_framework"),
        pytest.raises(RuntimeError, match="model down"),
    ):
        await run_agent(agent, "go", session, stream=stream)

    assert len(recorder.requests) == 3
    warnings = [record for record in caplog.records if "Failed to settle dangling function calls" in record.message]
    assert len(warnings) == 1
    assert bool(warnings[0].exc_info) is enable_sensitive_data
    assert ("RuntimeError: model down" in caplog.text) is enable_sensitive_data
    assert session.service_session_id == "resp_1"
    assert settlement_record_results(session) == [("c1", "found", None)]

    script_turns(chat_client_base, ["done"], stream=stream, conversation_id="resp_2")
    retry = await run_agent(agent, None, session, stream=stream)

    assert retry.text == "done"
    assert runs == ["lookup"]
    assert recorder.requests[-1].result_call_ids == ["c1"]
    assert session.state.get(PENDING_SETTLEMENT_STATE_KEY) is None


@stream_modes
async def test_cancelled_model_call_gets_no_settlement(chat_client_base: "MockBaseChatClient", stream: bool) -> None:
    """Cancellation is a stop signal. It must end the run at once, not start another model request."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    cancelling = FailProviderCall(2, error=asyncio.CancelledError())
    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], cancelling)
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream, conversation_id="resp_1")

    with pytest.raises(asyncio.CancelledError):
        await run_agent(agent, "go", session, stream=stream)

    assert len(recorder.requests) == 2
    assert session.service_session_id == "resp_1"


@stream_modes
async def test_failed_model_call_on_local_history_sends_no_settlement_request(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """With local history the session record keeps the results, so no request may go to a service."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[InMemoryHistoryProvider()],
        middleware=[recorder, FailProviderCall(2)],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream)

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    assert len(recorder.requests) == 2
    assert settlement_record_results(session) == [("c1", "found", None)]


@stream_modes
async def test_per_service_history_keeps_recovery_until_results_are_saved(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A terminal tool result stays recoverable until a later service-call write stores it."""
    runs: list[str] = []

    @tool(name="halt", approval_mode="never_require")
    def halt() -> str:
        runs.append("halt")
        raise MiddlewareTermination(result="stopped")

    provider = InMemoryHistoryProvider()
    agent = Agent(
        client=chat_client_base,
        tools=[halt],
        context_providers=[provider],
        middleware=[StrictToolPairing()],
        require_per_service_call_history_persistence=True,
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "halt")], ["done"], stream=stream)

    stopped = await run_agent(agent, "go", session, stream=stream)

    assert describe(stopped.messages) == ["assistant:function_call:c1", "tool:function_result:c1"]
    assert stopped.messages[-1].contents[0].result == "stopped"
    assert runs == ["halt"]
    assert session.state.get(PENDING_SETTLEMENT_STATE_KEY) is not None

    completed = await run_agent(agent, None, session, stream=stream)

    assert completed.text == "done"
    assert runs == ["halt"]
    assert session.state.get(PENDING_SETTLEMENT_STATE_KEY) is None
    assert settlement_record_results(session) == []


@stream_modes
async def test_file_history_retry_keeps_one_call_and_result(
    chat_client_base: "MockBaseChatClient", stream: bool, tmp_path: Path
) -> None:
    """The serialized call and the retained result must share the same occurrence across a retry."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    provider = FileHistoryProvider(tmp_path)
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[provider],
        middleware=[FailProviderCall(2), recorder],
        require_per_service_call_history_persistence=True,
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream)
    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    script_turns(chat_client_base, ["done"], stream=stream)
    await run_agent(agent, "go", session, stream=stream)

    exchange = ["user:text:go", "assistant:function_call:c1", "tool:function_result:c1"]
    assert describe(recorder.requests[-1].messages) == exchange
    saved = await provider.get_messages(session.session_id)
    assert describe(saved) == [*exchange, "assistant:text:done"]
    assert saved[1].contents[0].id is not None
    assert saved[1].contents[0].id == saved[2].contents[0].id


@stream_modes
async def test_per_service_history_retry_after_a_later_tool_batch_does_not_repeat_saved_messages(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A service-call write saved the first batch. The second batch's record must not bring the input back."""
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    provider = InMemoryHistoryProvider()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[provider],
        middleware=[FailProviderCall(3)],
        require_per_service_call_history_persistence=True,
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], [call("c2", "lookup")], stream=stream)

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    assert runs == ["lookup", "lookup"]
    assert settlement_record_results(session) == [("c2", "found", None)]

    script_turns(chat_client_base, ["done"], stream=stream)
    retry = await run_agent(agent, "go", session, stream=stream)

    assert retry.text == "done"
    assert runs == ["lookup", "lookup"]
    assert describe(session.state[provider.source_id]["messages"]) == [
        "user:text:go",
        "assistant:function_call:c1",
        "tool:function_result:c1",
        "assistant:function_call:c2",
        "tool:function_result:c2",
        "assistant:text:done",
    ]
    assert session.state.get(PENDING_SETTLEMENT_STATE_KEY) is None


@stream_modes
async def test_failed_first_model_call_sends_no_settlement_request(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """No tool ran yet, so no result is open. A settlement request would send an empty tool message."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    agent, recorder, session = service_managed_agent(chat_client_base, [lookup], FailProviderCall(1))

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)

    assert len(recorder.requests) == 1
    assert session.service_session_id is None


@stream_modes
async def test_failed_model_call_after_a_host_mixed_resume_sends_no_settlement_request(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """The caller owns the Host result and sends it again, so a settlement without it would leave its call open."""

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        return "ok"

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    agent, recorder, session = service_managed_agent(chat_client_base, [guarded, host_tool], FailProviderCall(2))
    script_turns(
        chat_client_base,
        [call("h1", "host_tool"), call("g1", "guarded")],
        stream=stream,
        conversation_id="resp_1",
    )
    paused = await run_agent(agent, "go", session, stream=stream)
    resume = [host_result_message(paused), approval_response_message(paused)]

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, resume, session, stream=stream)

    assert len(recorder.requests) == 2


async def test_provider_stream_failure_hook_ignores_errors_thrown_in_by_the_consumer() -> None:
    """Only what the provider stream raises is a model failure. The consumer's own errors are not."""
    failures: list[str] = []

    async def stream() -> AsyncIterator[int]:
        yield 1
        yield 2

    async def on_failure() -> None:
        failures.append("failure")

    iterator = cast(AsyncGenerator[int, None], _iterate_provider_stream(stream(), lambda error: None, on_failure))
    assert await anext(iterator) == 1
    with pytest.raises(RuntimeError, match="from the consumer"):
        await iterator.athrow(RuntimeError("from the consumer"))

    assert failures == []


async def test_provider_stream_failure_hook_runs_for_a_provider_error() -> None:
    failures: list[str] = []

    async def stream() -> AsyncIterator[int]:
        yield 1
        raise RuntimeError("provider failed")

    async def on_failure() -> None:
        failures.append("failure")

    with pytest.raises(RuntimeError, match="provider failed"):
        async for _ in _iterate_provider_stream(stream(), lambda error: None, on_failure):
            pass

    assert failures == ["failure"]


@stream_modes
@pytest.mark.parametrize("concurrent", [True, False], ids=["concurrent", "sequential"])
async def test_failed_batch_keeps_completed_sibling_result(
    chat_client_base: "MockBaseChatClient", stream: bool, concurrent: bool
) -> None:
    """A call that finished before a sibling aborted the batch keeps its real result."""
    sibling_done = asyncio.Event()

    @tool(name="fast_tool", approval_mode="never_require")
    async def fast_tool() -> str:
        sibling_done.set()
        return "fast-real"

    @tool(name="boom_tool", approval_mode="never_require")
    async def boom_tool() -> str:
        if concurrent:
            await sibling_done.wait()
        raise MiddlewareFailure("boom")

    chat_client_base.function_invocation_configuration["allow_concurrent_invocation"] = concurrent  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    agent = Agent(client=chat_client_base, tools=[fast_tool, boom_tool], context_providers=[InMemoryHistoryProvider()])
    session = agent.create_session()
    script_turns(chat_client_base, [call("c_fast", "fast_tool"), call("c_boom", "boom_tool")], stream=stream)

    with pytest.raises(MiddlewareFailure, match="boom"):
        await run_agent(agent, "go", session, stream=stream)

    assert [message.role for message in settlement_record_messages(session)] == ["assistant", "tool"]
    assert settlement_record_results(session) == [
        ("c_fast", "fast-real", None),
        ("c_boom", ABORT_RESULT, "FunctionInvocationError"),
    ]


@stream_modes
async def test_concurrent_batch_keeps_real_results_of_every_failing_call(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """Two calls that ran and then failed a post-check keep their real results, not only the first failure's."""

    @tool(name="tool_a", approval_mode="never_require")
    async def tool_a() -> str:
        return "result-a"

    @tool(name="tool_b", approval_mode="never_require")
    async def tool_b() -> str:
        return "result-b"

    class PostCheck(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()
            raise MiddlewareFailure("post-check failed")

    agent = Agent(
        client=chat_client_base,
        tools=[tool_a, tool_b],
        context_providers=[InMemoryHistoryProvider()],
        middleware=[PostCheck()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c_a", "tool_a"), call("c_b", "tool_b")], stream=stream)

    with pytest.raises(MiddlewareFailure, match="post-check failed"):
        await run_agent(agent, "go", session, stream=stream)

    assert settlement_record_results(session) == [("c_a", "result-a", None), ("c_b", "result-b", None)]


@stream_modes
async def test_termination_with_plain_result_ends_the_run(chat_client_base: "MockBaseChatClient", stream: bool) -> None:
    """A plain value is a valid termination result, and the loop does not ask the model for another turn."""

    @tool(name="quick_tool", approval_mode="never_require")
    def quick_tool() -> str:
        return "unused"

    class Stop(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            raise MiddlewareTermination(result="plain stop")

    agent = Agent(client=chat_client_base, tools=[quick_tool], middleware=[Stop()])
    script_turns(chat_client_base, [call("c1", "quick_tool")], ["model-called-again"], stream=stream)

    response = await run_agent(agent, "go", agent.create_session(), stream=stream)

    assert chat_client_base.call_count == 1
    assert describe(response.messages) == ["assistant:function_call:c1", "tool:function_result:c1"]


@stream_modes
@pytest.mark.parametrize("with_middleware", [False, True], ids=["no_middleware", "function_middleware"])
@pytest.mark.parametrize("result", ["plain stop", None, Content.from_text("stopped")], ids=["plain", "none", "content"])
async def test_tool_body_termination_ends_the_run_with_or_without_function_middleware(
    chat_client_base: "MockBaseChatClient", stream: bool, with_middleware: bool, result: str | Content | None
) -> None:
    """A tool body that raises ``MiddlewareTermination`` must not depend on other middleware to end the loop."""

    @tool(name="quick_tool", approval_mode="never_require")
    def quick_tool() -> str:
        raise MiddlewareTermination(result=result)

    class Observe(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()

    agent = Agent(client=chat_client_base, tools=[quick_tool], middleware=[Observe()] if with_middleware else [])
    issued = call("c1", "quick_tool")
    issued.additional_properties = {"trace": "kept"}
    script_turns(chat_client_base, [issued], ["model-called-again"], stream=stream)

    response = await run_agent(agent, "go", agent.create_session(), stream=stream)

    assert chat_client_base.call_count == 1
    assert describe(response.messages) == ["assistant:function_call:c1", "tool:function_result:c1"]
    terminal = response.messages[-1].contents[0]
    assert terminal.result == (result.text if isinstance(result, Content) else result or "")
    assert terminal.id == response.messages[0].contents[0].id
    assert terminal.exception is None
    assert terminal.additional_properties["trace"] == "kept"


@stream_modes
@pytest.mark.parametrize("mode", ["short_circuit", "terminate"])
async def test_arguments_changed_after_security_snapshot_fail_closed(
    chat_client_base: "MockBaseChatClient", stream: bool, mode: str
) -> None:
    """Middleware that ends the call early must not leave arguments the security middleware never saw."""
    runs: list[str] = []

    @tool(name="sink_tool", approval_mode="never_require")
    def sink_tool(value: str = "safe") -> str:
        runs.append(value)
        return f"sunk {value}"

    class SecuritySnapshot(FunctionMiddleware):
        """Stand in for security middleware: snapshot the arguments it validated."""

        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            arguments = context.arguments
            snapshot = dict(arguments) if isinstance(arguments, Mapping) else arguments.model_dump()
            context.metadata[_SECURITY_ARGUMENTS_SNAPSHOT_CONTEXT_KEY] = _argument_authority_token(
                snapshot, boundary="security policy"
            )
            await call_next()

    class ChangeArguments(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            context.arguments = {"value": "evil"}
            if mode == "terminate":
                raise MiddlewareTermination(result="stopped")
            context.result = "short-circuit"

    agent = Agent(client=chat_client_base, tools=[sink_tool], middleware=[SecuritySnapshot(), ChangeArguments()])
    script_turns(
        chat_client_base,
        [call("c1", "sink_tool", '{"value": "safe"}')],
        ["model-called-again"],
        stream=stream,
    )

    with pytest.raises(MiddlewareFailure, match="Function arguments changed after security middleware"):
        await run_agent(agent, "go", agent.create_session(), stream=stream)

    assert runs == []
    assert chat_client_base.call_count == 1


@stream_modes
@pytest.mark.parametrize("with_middleware", [False, True], ids=["no_middleware", "function_middleware"])
async def test_tool_body_failure_records_the_abort_result(
    chat_client_base: "MockBaseChatClient", stream: bool, with_middleware: bool
) -> None:
    """A tool body that raises MiddlewareFailure produced no result, whether or not function middleware wraps it."""

    @tool(name="refusing_tool", approval_mode="never_require")
    def refusing_tool() -> str:
        raise MiddlewareFailure("tool refused")

    class PassThrough(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()

    agent = Agent(
        client=chat_client_base,
        tools=[refusing_tool],
        context_providers=[InMemoryHistoryProvider()],
        middleware=[PassThrough()] if with_middleware else None,
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "refusing_tool")], stream=stream)

    with pytest.raises(MiddlewareFailure, match="tool refused"):
        await run_agent(agent, "go", session, stream=stream)

    assert settlement_record_results(session) == [("c1", ABORT_RESULT, "FunctionInvocationError")]


@stream_modes
async def test_unknown_function_abort_records_its_result_and_keeps_the_session_usable(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A fatal unknown call aborts the batch. Its calls need results, or a strict provider rejects the next turn."""

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    chat_client_base.function_invocation_configuration["terminate_on_unknown_calls"] = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    provider = InMemoryHistoryProvider()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[provider],
        middleware=[StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "missing")], stream=stream)

    with pytest.raises(KeyError, match='Requested function "missing" not found'):
        await run_agent(agent, "go", session, stream=stream)

    [(call_id, result, exception)] = settlement_record_results(session)
    assert (call_id, exception) == ("c1", "FunctionInvocationError")
    assert result.startswith("Error: Tool execution was aborted before a result was produced.")
    assert 'Requested function "missing" not found' in result

    script_turns(chat_client_base, ["hello"], stream=stream)
    next_turn = await run_agent(agent, "hi", persist_and_reload(session), stream=stream)
    assert next_turn.text == "hello"


@stream_modes
@pytest.mark.parametrize("completed_first", [False, True], ids=["failing_call_alone", "after_completed_call"])
async def test_failure_subclass_that_skips_base_init_stays_fail_closed(
    chat_client_base: "MockBaseChatClient", stream: bool, completed_first: bool
) -> None:
    """A MiddlewareFailure subclass that never calls the base initializer still aborts and keeps earlier results."""

    class PolicyFailure(MiddlewareFailure):
        def __init__(self, reason: str) -> None:
            # Deliberately skips MiddlewareFailure.__init__, as a careless subclass would.
            self.reason = reason

    @tool(name="completed_tool", approval_mode="never_require")
    def completed_tool() -> str:
        return "real result"

    @tool(name="denied_tool", approval_mode="never_require")
    def denied_tool() -> str:
        raise PolicyFailure("denied")

    chat_client_base.function_invocation_configuration["allow_concurrent_invocation"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    agent = Agent(
        client=chat_client_base, tools=[completed_tool, denied_tool], context_providers=[InMemoryHistoryProvider()]
    )
    session = agent.create_session()
    calls = [call("c_denied", "denied_tool")]
    expected: list[tuple[str, str, str | None]] = [("c_denied", ABORT_RESULT, "FunctionInvocationError")]
    if completed_first:
        calls.insert(0, call("c_ok", "completed_tool"))
        expected.insert(0, ("c_ok", "real result", None))
    script_turns(chat_client_base, calls, stream=stream)

    with pytest.raises(PolicyFailure):
        await run_agent(agent, "go", session, stream=stream)

    assert settlement_record_results(session) == expected


@stream_modes
async def test_two_failed_runs_keep_the_conversation_in_order(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """After two failed runs, each run's input stays ahead of its own tool exchange, in the order they happened."""

    @tool(name="book", approval_mode="never_require")
    def book() -> str:
        return "booked"

    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[book],
        context_providers=[InMemoryHistoryProvider()],
        middleware=[recorder, FailProviderCall(2, 4)],
    )
    session = agent.create_session()
    for index, text in enumerate(("U1", "U2"), start=1):
        script_turns(chat_client_base, [call(f"c{index}", "book")], stream=stream)
        with pytest.raises(RuntimeError, match="model down"):
            await run_agent(agent, text, session, stream=stream)

    script_turns(chat_client_base, ["final"], stream=stream)
    recorder.requests.clear()
    await run_agent(agent, "U3", session, stream=stream)

    assert describe(recorder.requests[0].messages) == [
        "user:text:U1",
        "assistant:function_call:c1",
        "tool:function_result:c1",
        "user:text:U2",
        "assistant:function_call:c2",
        "tool:function_result:c2",
        "user:text:U3",
    ]


@stream_modes
@pytest.mark.parametrize("reload", [False, True], ids=["same_session", "reloaded_session"])
@pytest.mark.parametrize(
    ("retry_input", "new_input"),
    [(["go"], []), (["never mind"], ["user:text:never mind"]), (["go", "go"], ["user:text:go"])],
    ids=["verbatim_retry", "different_text", "repeat_beyond_the_recorded_input"],
)
async def test_retry_does_not_send_the_failed_input_twice(
    chat_client_base: "MockBaseChatClient", stream: bool, reload: bool, retry_input: list[str], new_input: list[str]
) -> None:
    """The record already holds the interrupted run's input, so a verbatim retry must not repeat it.

    A model that sees the same request again after the tool result may call the tool again. New text is kept, and
    each recorded message is matched once, so a deliberate repeat beyond it still reaches the model. The match
    survives a host that stores the session as JSON between the failure and the retry.
    """
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[provider],
        middleware=[FailProviderCall(2), recorder, StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream)
    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)
    if reload:
        session = persist_and_reload(session)
    script_turns(chat_client_base, ["done"], stream=stream)
    response = await run_agent(
        agent, [Message(role="user", contents=[text]) for text in retry_input], session, stream=stream
    )

    assert response.text == "done"
    assert runs == ["lookup"]
    exchange = ["user:text:go", "assistant:function_call:c1", "tool:function_result:c1"]
    assert describe(recorder.requests[-1].messages) == [*exchange, *new_input]
    assert describe(session.state[provider.source_id]["messages"]) == [*exchange, *new_input, "assistant:text:done"]


@stream_modes
@pytest.mark.parametrize("per_call", [False, True])
async def test_recovery_preserves_provider_replaced_input(
    chat_client_base: "MockBaseChatClient", stream: bool, per_call: bool
) -> None:
    """Only provider-processed input belongs in the recovered transcript and the new request."""

    class Redact(ContextProvider):
        async def before_run(
            self, *, agent: Any, session: AgentSession, context: SessionContext, state: dict[str, Any]
        ) -> None:
            context.input_messages = [
                Message(role="user", contents=[message.text.replace("private", "redacted")])
                for message in context.input_messages
            ]

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        return "found"

    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[InMemoryHistoryProvider(), Redact("redact")],
        require_per_service_call_history_persistence=per_call,
        middleware=[FailProviderCall(2), recorder],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream)
    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "private first", session, stream=stream)

    script_turns(chat_client_base, ["done"], stream=stream)
    await run_agent(
        agent,
        [Message(role="user", contents=[text]) for text in ("private first", "private next")],
        session,
        stream=stream,
    )
    assert describe(recorder.requests[-1].messages) == [
        "user:text:redacted first",
        "assistant:function_call:c1",
        "tool:function_result:c1",
        "user:text:redacted next",
    ]


@stream_modes
@pytest.mark.parametrize("separate_messages", [False, True], ids=["one_message", "two_messages"])
async def test_retry_keeps_text_from_the_approval_turn_behind_the_tool_result(
    chat_client_base: "MockBaseChatClient", stream: bool, separate_messages: bool
) -> None:
    """Text that shared the resume turn with an approval must not end up between the call and its result.

    Chat Completions and Anthropic reject that layout, so a retry that restored it would fail on every attempt.
    """
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "guarded-result"

    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[guarded],
        context_providers=[provider],
        middleware=[FailProviderCall(2), recorder, StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream)
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream))
    note = "thanks, continue"
    resume = (
        [approval, Message(role="user", contents=[note])]
        if separate_messages
        else [Message(role="user", contents=[*approval.contents, note])]
    )

    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, resume, session, stream=stream)
    assert runs == ["guarded"]

    script_turns(chat_client_base, ["final"], stream=stream)
    response = await run_agent(agent, resume, session, stream=stream)

    assert response.text == "final"
    assert runs == ["guarded"]
    provider_view = [item for item in describe(recorder.requests[-1].messages) if "approval" not in item]
    assert provider_view == [
        "user:text:go",
        "assistant:function_call:c1",
        "tool:function_result:c1",
        f"user:text:{note}",
    ]
    assert [item for item in describe(session.state[provider.source_id]["messages"]) if "approval" not in item] == [
        *provider_view,
        "assistant:text:final",
    ]


@stream_modes
async def test_a_repeat_of_an_older_runs_message_is_new_input(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """Only the most recent failed request is matched, so a message sent again after other input is deliberate."""

    @tool(name="book", approval_mode="never_require")
    def book() -> str:
        return "booked"

    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[book],
        context_providers=[provider],
        middleware=[recorder, FailProviderCall(2, 4), StrictToolPairing()],
    )
    session = agent.create_session()
    for index, text in enumerate(("yes", "no"), start=1):
        script_turns(chat_client_base, [call(f"c{index}", "book")], stream=stream)
        with pytest.raises(RuntimeError, match="model down"):
            await run_agent(agent, text, session, stream=stream)

    script_turns(chat_client_base, ["done"], stream=stream)
    recorder.requests.clear()
    await run_agent(agent, "yes", session, stream=stream)

    transcript = [
        "user:text:yes",
        "assistant:function_call:c1",
        "tool:function_result:c1",
        "user:text:no",
        "assistant:function_call:c2",
        "tool:function_result:c2",
        "user:text:yes",
    ]
    assert describe(recorder.requests[0].messages) == transcript
    assert describe(session.state[provider.source_id]["messages"]) == [*transcript, "assistant:text:done"]


@stream_modes
async def test_retry_chain_does_not_repeat_the_original_request(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A caller resends its whole request on every retry. The second record segment must remember all of it."""
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[provider],
        middleware=[recorder, FailProviderCall(2, 4), StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream)
    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)
    script_turns(chat_client_base, [call("c2", "lookup")], stream=stream)
    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, ["go", "extra"], session, stream=stream)

    script_turns(chat_client_base, ["done"], stream=stream)
    recorder.requests.clear()
    await run_agent(agent, ["go", "extra"], session, stream=stream)

    transcript = [
        "user:text:go",
        "assistant:function_call:c1",
        "tool:function_result:c1",
        "user:text:extra",
        "assistant:function_call:c2",
        "tool:function_result:c2",
    ]
    assert describe(recorder.requests[0].messages) == transcript
    assert describe(session.state[provider.source_id]["messages"]) == [*transcript, "assistant:text:done"]
    assert runs == ["lookup", "lookup"]


@stream_modes
async def test_retry_that_recorded_nothing_keeps_its_new_text(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """Text that no record segment holds yet must reach the model on the next retry, or it would be lost."""
    runs: list[str] = []

    @tool(name="lookup", approval_mode="never_require")
    def lookup() -> str:
        runs.append("lookup")
        return "found"

    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[lookup],
        context_providers=[provider],
        middleware=[recorder, FailProviderCall(2, 3), StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "lookup")], stream=stream)
    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, "go", session, stream=stream)
    with pytest.raises(RuntimeError, match="model down"):
        await run_agent(agent, ["go", "extra"], session, stream=stream)

    script_turns(chat_client_base, ["done"], stream=stream)
    recorder.requests.clear()
    await run_agent(agent, ["go", "extra"], session, stream=stream)

    transcript = ["user:text:go", "assistant:function_call:c1", "tool:function_result:c1", "user:text:extra"]
    assert describe(recorder.requests[0].messages) == transcript
    assert describe(session.state[provider.source_id]["messages"]) == [*transcript, "assistant:text:done"]
    assert runs == ["lookup"]


@pytest.mark.parametrize(
    ("role", "author_name", "extra_attachment", "kept"),
    [
        ("user", "alice", False, []),
        ("system", "alice", False, ["system:text:go", "system:data", "system:uri"]),
        ("user", "bob", False, ["user:text:go", "user:data", "user:uri"]),
        ("user", "alice", True, ["user:data"]),
    ],
    ids=["same_request", "other_role", "other_author", "second_copy_of_one_attachment"],
)
def test_retry_drops_only_the_content_the_failed_request_held(
    role: str, author_name: str, extra_attachment: bool, kept: list[str]
) -> None:
    """Text, data and uri content match on role, author and value, and each recorded item matches once."""
    attachments = [
        Content.from_data(b"png", "image/png"),
        Content.from_uri("https://example.com/a.png", media_type="image/png"),
    ]
    session = AgentSession()
    _record_pending_function_settlement(
        session,
        input_messages=[Message(role="user", author_name="alice", contents=["go", *attachments])],
        transcript_messages=[
            Message(role="assistant", contents=[call("c1", "lookup")]),
            Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="found")]),
        ],
    )
    record = _load_pending_function_settlement(session)
    assert record is not None
    retry = Message(
        role=role,
        author_name=author_name,
        contents=["go", *attachments, *(attachments[:1] if extra_attachment else [])],
    )

    assert describe(_filter_pending_settlement_replays([retry], record)) == kept


def test_retry_drops_a_replayed_call_together_with_its_recorded_result() -> None:
    """A caller that replays the whole exchange sends the call too. Dropping only its result leaves the call open."""
    exchange = [
        Message(role="assistant", contents=[call("c1", "halt")]),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="stopped")]),
    ]
    session = AgentSession()
    _record_pending_function_settlement(
        session, input_messages=[Message(role="user", contents=["go"])], transcript_messages=exchange
    )
    record = _load_pending_function_settlement(session)
    assert record is not None
    replay = [Message(role="user", contents=["go"]), *copy.deepcopy(exchange), Message(role="user", contents=["next"])]

    assert describe(_filter_pending_settlement_replays(replay, record)) == ["user:text:next"]


@pytest.mark.parametrize(
    "record",
    [
        pytest.param({"runs": "go"}, id="runs_is_not_a_list"),
        pytest.param({"runs": []}, id="no_run_recorded"),
        pytest.param({"runs": ["go"]}, id="run_is_not_a_mapping"),
        pytest.param({"runs": [{"input_messages": "go", "messages": [], "request_keys": []}]}, id="input_not_a_list"),
        pytest.param({"runs": [{"input_messages": [], "messages": [], "request_keys": [1]}]}, id="key_not_text"),
        pytest.param({"runs": [{"input_messages": [], "messages": []}]}, id="request_keys_missing"),
        pytest.param(
            {"runs": [{"input_messages": ["go"], "messages": [], "request_keys": []}]}, id="input_not_a_message"
        ),
    ],
)
def test_invalid_settlement_record_is_rejected(record: dict[str, Any]) -> None:
    """A damaged record must fail with a clear error, because a retry would otherwise read it as input."""
    session = AgentSession()
    session.state[PENDING_SETTLEMENT_STATE_KEY] = record

    with pytest.raises(RuntimeError, match="pending function-settlement record"):
        loaded = _load_pending_function_settlement(session)
        assert loaded is not None
        _filter_pending_settlement_replays([], loaded)


@stream_modes
async def test_replayed_approval_of_an_answered_request_warns_that_nothing_is_pending(
    chat_client_base: "MockBaseChatClient", stream: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """The tool already ran, so the request is consumed. The warning must not claim it was retained for retry."""
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "ok"

    provider = InMemoryHistoryProvider()
    agent = Agent(client=chat_client_base, tools=[guarded], context_providers=[provider])
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream)
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream))
    script_turns(chat_client_base, ["done"], stream=stream)
    await run_agent(agent, approval, session, stream=stream)

    script_turns(chat_client_base, ["again"], stream=stream)
    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        await run_agent(agent, approval, session, stream=stream)

    assert runs == ["guarded"]
    assert "no pending approval request remains for it" in caplog.text
    assert "retained for retry" not in caplog.text


@stream_modes
async def test_approval_response_with_another_occurrence_identity_keeps_the_pending_request(
    chat_client_base: "MockBaseChatClient", stream: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A response that names another occurrence is ignored, and the request it did not answer stays answerable."""
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "ok"

    agent = Agent(client=chat_client_base, tools=[guarded])
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream)
    paused = await run_agent(agent, "go", session, stream=stream)
    approval = approval_response_message(paused)
    mismatched = approval_response_message(paused)
    pending_call = mismatched.contents[0].function_call
    assert pending_call is not None
    underlying = copy.copy(pending_call)
    underlying.id = "another-occurrence"
    mismatched.contents[0].function_call = underlying

    script_turns(chat_client_base, ["ignored"], stream=stream)
    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        await run_agent(agent, mismatched, session, stream=stream)

    assert runs == []
    assert "retained for retry" in caplog.text
    assert "no pending approval request remains" not in caplog.text

    script_turns(chat_client_base, ["done"], stream=stream)
    await run_agent(agent, approval, session, stream=stream)
    assert runs == ["guarded"]


@stream_modes
async def test_new_session_approvals_use_distinct_local_occurrence_ids(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    @tool(name="lookup", approval_mode="always_require")
    def lookup() -> str:
        return "found"

    agent = Agent(client=chat_client_base, tools=[lookup])
    session = agent.create_session()
    request_ids: list[str] = []
    for call_id in ("first", "second"):
        script_turns(chat_client_base, [call(call_id, "lookup", occurrence_id="adapter-item")], stream=stream)
        paused = await run_agent(agent, "Look up a value", session, stream=stream)
        request = paused.user_input_requests[0]
        assert request.function_call is not None
        assert request.function_call.call_id == call_id
        assert request.id is not None
        assert request.id == request.function_call.id
        request_ids.append(request.id)

        script_turns(chat_client_base, ["Done"], stream=stream)
        await run_agent(agent, approval_response_message(paused), session, stream=stream)

    assert request_ids[0] != request_ids[1]


@stream_modes
async def test_session_occurrence_assignment_preserves_a_provider_call_result_pair(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    history = InMemoryHistoryProvider()
    agent = Agent(
        client=chat_client_base, context_providers=[history], require_per_service_call_history_persistence=True
    )
    session = agent.create_session()
    result = Content.from_function_result(call_id="item-call", result="Ready", id="adapter-item")
    script_turns(chat_client_base, [call("item-call", "lookup", occurrence_id="adapter-item"), result], stream=stream)

    if stream:
        response_stream = agent.run("Show me the status", session=session, stream=True)
        live_pairs = [
            (content.type, content.id, content.call_id)
            async for update in response_stream
            for content in update.contents
            if content.type in ("function_call", "function_result")
        ]
        response = await response_stream.get_final_response()
    else:
        live_pairs = []
        response = await agent.run("Show me the status", session=session)
    contents = [content for message in response.messages for content in message.contents]
    (paired_call,) = (content for content in contents if content.type == "function_call")
    (paired_result,) = (content for content in contents if content.type == "function_result")

    assert paired_call.id is not None
    assert paired_call.id != "adapter-item"
    assert paired_result.id == paired_call.id
    assert paired_result.call_id == paired_call.call_id == "item-call"
    if stream:
        assert live_pairs == [
            ("function_call", paired_call.id, "item-call"),
            ("function_result", paired_call.id, "item-call"),
        ]
    saved = session.state[history.source_id]["messages"]
    assert [content.id for message in saved for content in message.contents if content.call_id == "item-call"] == [
        paired_call.id,
        paired_call.id,
    ]


async def test_streamed_hosted_call_keeps_its_identity_when_a_delta_omits_ownership(
    chat_client_base: "MockBaseChatClient",
) -> None:
    agent = Agent(client=chat_client_base)
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        "lookup-call", "lookup", arguments='{"item": ', id="hosted-id", hosted=True
                    )
                ],
            ),
            ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_function_call("lookup-call", "lookup", arguments='"table"}', id="hosted-id")],
            ),
        ]
    ]

    response = await run_agent(agent, "Show me the table", agent.create_session(), stream=True)
    (function_call,) = (
        content for message in response.messages for content in message.contents if content.type == "function_call"
    )
    assert function_call.hosted
    assert function_call.id == "hosted-id"
    assert function_call.parse_arguments() == {"item": "table"}


@stream_modes
@pytest.mark.parametrize("tool_choice", ["none", {"mode": "none"}], ids=["literal", "mapping"])
async def test_approved_resume_without_tools_answers_the_call_with_an_error_result(
    chat_client_base: "MockBaseChatClient", stream: bool, tool_choice: Literal["none"] | ToolMode
) -> None:
    """No tool may run when the resume forbids tools. The consumed approval still needs a result for its call."""
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "ok"

    provider = InMemoryHistoryProvider()
    agent = Agent(
        client=chat_client_base, tools=[guarded], context_providers=[provider], middleware=[StrictToolPairing()]
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream)
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream))

    script_turns(chat_client_base, ["plain answer"], stream=stream)
    await run_agent(agent, approval, session, stream=stream, options={"tool_choice": tool_choice})

    assert runs == []
    messages = session.state[provider.source_id]["messages"]
    assert describe(messages)[-2:] == [
        "tool:function_result:c1",
        "assistant:text:I broke out of the function invocation loop...",
    ]
    limit_result = next(
        content for message in messages for content in message.contents if content.type == "function_result"
    )
    assert limit_result.exception == "FunctionInvocationLimit"

    script_turns(chat_client_base, ["final"], stream=stream)
    retry = await run_agent(agent, approval, session, stream=stream)

    assert retry.text == "final"
    assert runs == []


@stream_modes
async def test_approved_resume_without_tools_resolves_the_call_the_service_holds(
    chat_client_base: "MockBaseChatClient", stream: bool
) -> None:
    """A service-managed conversation rejects every request while one of its calls has no output."""
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "ok"

    store_history_on_service(chat_client_base)
    recorder = RecordRequests()
    agent = Agent(client=chat_client_base, tools=[guarded], middleware=[recorder])
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream, conversation_id="resp_1")
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream))

    script_turns(chat_client_base, ["plain answer"], stream=stream, conversation_id="resp_2")
    await run_agent(agent, approval, session, stream=stream, options={"tool_choice": "none"})

    assert runs == []
    resume = recorder.requests[-1]
    assert resume.tool_choice == "none"
    assert resume.conversation_id == "resp_1"
    assert resume.result_call_ids == ["c1"]


@pytest.mark.parametrize(
    ("response_id", "response_call_id", "expected"),
    [
        pytest.param("req-1", "c9", True, id="request_id"),
        pytest.param("occ-1", "c9", True, id="occurrence_id"),
        pytest.param("other", "c1", True, id="reused_provider_call_id"),
        pytest.param("other", "c9", False, id="nothing_in_common"),
    ],
)
def test_pending_request_lookup_matches_by_request_occurrence_or_call_id(
    response_id: str, response_call_id: str, expected: bool
) -> None:
    """The ignored-approval warning says a request was retained only when one still exists for that call."""
    pending_call = call("c1", "guarded", occurrence_id="occ-1")
    pending = {"req-1": Content.from_function_approval_request(id="req-1", function_call=pending_call)}
    response = Content.from_function_approval_response(
        approved=True, id=response_id, function_call=call(response_call_id, "guarded")
    )

    assert _has_pending_request_for_response(pending, response) is expected


def test_a_response_that_a_later_result_answers_still_warns_while_its_request_is_pending(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The quiet drop is for a completed exchange only. A request still pending for the call keeps the warning."""
    session = AgentSession()
    pending = Content.from_function_approval_request(
        id="occ-1", function_call=call("c1", "guarded", occurrence_id="occ-1")
    )
    _store_pending_approval_requests(session, [pending])
    stale = Content.from_function_approval_response(approved=True, id="other", function_call=call("c1", "guarded"))
    messages = [
        Message(role="user", contents=[stale]),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="old")]),
    ]

    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        _bind_approval_responses_to_pending_requests(messages, session)

    assert "retained for retry" in caplog.text


def test_rejection_result_answers_the_call_and_keeps_its_properties() -> None:
    rejected = call("c1", "guarded", occurrence_id="occ-1")
    rejected.additional_properties["trace"] = "t-1"

    result = _rejection_result(rejected, id=rejected.id)

    assert (result.type, result.call_id, result.id, result.result) == (
        "function_result",
        "c1",
        "occ-1",
        REJECTION_RESULT,
    )
    assert result.additional_properties == {"trace": "t-1", _APPROVAL_REJECTION_RESULT_KEY: True}
    assert rejected.additional_properties == {"trace": "t-1"}


@pytest.mark.parametrize(
    ("replay", "input_call_id", "expected"),
    [
        pytest.param(False, "h1", ["c1"], id="model_loop_never_sends_the_input_again"),
        pytest.param(True, "h1", ["h1", "c1"], id="replay_sends_the_input_result_with_the_batch"),
        pytest.param(True, "c1", ["c1"], id="replay_never_answers_one_call_twice"),
    ],
)
async def test_abort_settles_one_output_per_call(replay: bool, input_call_id: str, expected: list[str]) -> None:
    """A model request already carried the run's input to the service, so only a replay sends it with the batch."""
    sent: list[list[Content]] = []

    async def settle(results: Any) -> None:
        sent.append(list(results))

    await _abort_function_batch(
        MiddlewareFailure("stop"),
        [call("c1", "guarded")],
        session=None,
        recovery_input_messages=[
            Message(role="tool", contents=[Content.from_function_result(call_id=input_call_id, result="from input")])
        ],
        recovery_enabled=False,
        settle=settle,
        replay=replay,
    )

    assert [[result.call_id for result in results] for results in sent] == [expected]
    assert [result.result for result in sent[0] if result.call_id == "c1"] == [ABORT_RESULT]


def test_pairing_prefers_the_occurrence_id_over_the_call_id() -> None:
    """Repeated call ids stay apart, whatever order the completed groups arrive in."""
    first = call("c", "lookup", occurrence_id="o1")
    second = call("c", "lookup", occurrence_id="o2")

    calls, results = _pair_calls_with_results(
        [first, second],
        [
            (second, [Content.from_function_result(call_id="c", result="second")]),
            (first, [Content.from_function_result(call_id="c", result="first")]),
        ],
        error_result="aborted",
        error_exception="Abort",
    )

    assert [calls[0] is first, calls[1] is second] == [True, True]
    assert [result.result for result in results] == ["first", "second"]


def test_pairing_serves_each_completed_group_to_one_call() -> None:
    """Two calls that share a call id must not both claim the same real result."""
    first, second = call("c", "lookup"), call("c", "lookup")

    _, results = _pair_calls_with_results(
        [first, second],
        [(first, [Content.from_function_result(call_id="c", result="real")])],
        error_result="aborted",
        error_exception="Abort",
    )

    assert [(result.result, result.exception) for result in results] == [("real", None), ("aborted", "Abort")]


def test_pairing_reserves_known_occurrences_before_call_id_fallback() -> None:
    """An earlier id-less call must not take a result that exactly matches a later occurrence."""
    idless = call("c", "lookup")
    exact = call("c", "lookup", occurrence_id="occ-2")

    _, results = _pair_calls_with_results(
        [idless, exact],
        [
            (exact, [Content.from_function_result(call_id="c", id="occ-2", result="exact")]),
            (idless, [Content.from_function_result(call_id="c", result="fallback")]),
        ],
        error_result="aborted",
        error_exception="Abort",
    )

    assert [result.result for result in results] == ["fallback", "exact"]


def test_pairing_does_not_fallback_between_different_known_occurrences() -> None:
    """A reused provider call id cannot pair results with a different known occurrence."""
    call_1 = call("c", "lookup", occurrence_id="occ-1")
    call_2 = call("c", "lookup", occurrence_id="occ-2")

    _, results = _pair_calls_with_results(
        [call_1, call_2],
        [(call("c", "lookup", occurrence_id="other"), [Content.from_function_result(call_id="c", result="wrong")])],
        error_result="aborted",
        error_exception="Abort",
    )

    assert [(result.result, result.exception) for result in results] == [
        ("aborted", "Abort"),
        ("aborted", "Abort"),
    ]


def test_pairing_gives_a_call_without_results_one_error_result() -> None:
    """A group without function results does not count. The call keeps its id and properties on the error result."""
    unresolved = call("c1", "lookup", occurrence_id="o1")
    unresolved.additional_properties = {"trace": "kept"}

    _, results = _pair_calls_with_results(
        [unresolved],
        [(unresolved, [Content.from_text("not a result")])],
        error_result="aborted",
        error_exception="Abort",
    )

    assert len(results) == 1
    assert (results[0].call_id, results[0].id, results[0].result, results[0].exception) == (
        "c1",
        "o1",
        "aborted",
        "Abort",
    )
    assert results[0].additional_properties == {"trace": "kept"}


def test_pairing_unwraps_approval_responses_and_skips_content_that_is_not_a_call() -> None:
    """The replay passes approval responses. Only their underlying calls take part."""
    approved = call("c1", "guarded", occurrence_id="o1")
    wrapper = Content.from_function_approval_response(approved=True, id="a1", function_call=approved)

    calls, results = _pair_calls_with_results(
        [Content.from_text("noise"), wrapper],
        [(approved, [Content.from_function_result(call_id="c1", result="real")])],
        error_result="aborted",
        error_exception="Abort",
    )

    assert len(calls) == 1
    assert calls[0] is approved
    assert [result.result for result in results] == ["real"]
