# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Literal

import pytest
from pydantic import BaseModel

from agent_framework import (
    Agent,
    AgentBudget,
    AgentContext,
    AgentLoopBudgetTimeoutError,
    AgentMiddleware,
    AgentModeProvider,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    BackgroundTaskInfo,
    BackgroundTaskStatus,
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    ContextProvider,
    FileHistoryProvider,
    JudgeVerdict,
    Message,
    MiddlewareTermination,
    ResponseStream,
    TodoItem,
    TodoProvider,
    UsageDetails,
    background_tasks_running,
    background_tasks_running_message,
    set_agent_mode,
    todos_remaining,
    todos_remaining_message,
    tool,
)
from agent_framework._harness._loop import (
    DEFAULT_JUDGE_MAX_ITERATIONS,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_NEXT_MESSAGE,
    AgentLoopMiddleware,
)
from agent_framework._sessions import _RunPersistenceGate  # pyright: ignore[reportPrivateUsage]
from agent_framework._tools import _PENDING_FUNCTION_SETTLEMENT_STATE_KEY  # pyright: ignore[reportPrivateUsage]
from agent_framework._types import LOOP_INJECTED_MESSAGE_PROPERTY
from agent_framework.exceptions import AgentInvalidResponseException

from .conftest import MockBaseChatClient


class RecordingChatClient(BaseChatClient[ChatOptions[None]]):
    """A minimal chat client that records inputs and returns scripted responses.

    When ``service_mode=True`` it emulates a service that stores history: it advertises
    ``STORES_BY_DEFAULT=True``, records the ``conversation_id`` threaded into each call
    (``received_conversation_ids``) and stamps every response with a fresh ``conversation_id``
    (``conv-<n>``) so the agent propagates it onto the session.

    When ``replace_usage=True`` each streamed call ends with one native ``replace`` usage
    snapshot, as Bedrock, Gemini or Ollama do.
    """

    def __init__(
        self,
        *,
        texts: list[str] | None = None,
        honor_response_format: bool = False,
        service_mode: bool = False,
        replace_usage: bool = False,
    ) -> None:
        super().__init__()
        self.call_count: int = 0
        self.received_messages: list[list[str]] = []
        self.received_response_formats: list[Any] = []
        self.received_conversation_ids: list[str | None] = []
        self._texts = list(texts) if texts is not None else []
        self._honor_response_format = honor_response_format
        self.service_mode = service_mode
        self._replace_usage = replace_usage
        if service_mode:
            object.__setattr__(self, "STORES_BY_DEFAULT", True)
        self._conv_counter = 0

    def _next_text(self, messages: Sequence[Message]) -> str:
        if self._texts:
            return self._texts.pop(0)
        last = messages[-1].text if messages else ""
        return f"response to: {last}"

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool = False,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        self.received_messages.append([m.text for m in messages])
        response_format = options.get("response_format")
        self.received_response_formats.append(response_format)
        conversation_id_option = options.get("conversation_id")
        self.received_conversation_ids.append(
            conversation_id_option if isinstance(conversation_id_option, str) else None
        )
        conversation_id: str | None = None
        if self.service_mode:
            self._conv_counter += 1
            conversation_id = f"conv-{self._conv_counter}"
        if stream:
            return self._stream(messages, conversation_id)

        async def _get() -> ChatResponse:
            self.call_count += 1
            return ChatResponse(
                messages=Message(role="assistant", contents=[self._next_text(messages)]),
                response_format=response_format if self._honor_response_format else None,
                conversation_id=conversation_id,
            )

        return _get()

    def _stream(
        self, messages: Sequence[Message], conversation_id: str | None = None
    ) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
        async def _gen() -> AsyncIterable[ChatResponseUpdate]:
            self.call_count += 1
            text = self._next_text(messages)
            yield ChatResponseUpdate(
                contents=[Content.from_text(text)],
                role="assistant",
                finish_reason=None if self._replace_usage else "stop",
                conversation_id=conversation_id,
            )
            if self._replace_usage:
                usage: UsageDetails = {
                    "input_token_count": 10 * self.call_count,
                    "output_token_count": self.call_count,
                }
                yield ChatResponseUpdate(
                    contents=[Content.from_usage(usage, merge_mode="replace")], finish_reason="stop"
                )

        def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
            return ChatResponse.from_updates(updates)

        return ResponseStream(_gen(), finalizer=_finalize)


# region construction / validation


def test_fresh_context_restore_preserves_live_function_settlement_state() -> None:
    """A committed record is not resurrected, and a newer pending record is not discarded."""
    session = AgentSession()
    session.state[_PENDING_FUNCTION_SETTLEMENT_STATE_KEY] = {"runs": ["committed"]}
    committed_snapshot = session.to_dict()
    session.state.pop(_PENDING_FUNCTION_SETTLEMENT_STATE_KEY)

    AgentLoopMiddleware._restore_session(session, committed_snapshot)

    assert _PENDING_FUNCTION_SETTLEMENT_STATE_KEY not in session.state

    pending_snapshot = session.to_dict()
    pending_record = {"runs": ["pending"]}
    session.state[_PENDING_FUNCTION_SETTLEMENT_STATE_KEY] = pending_record

    AgentLoopMiddleware._restore_session(session, pending_snapshot)

    assert session.state[_PENDING_FUNCTION_SETTLEMENT_STATE_KEY] is pending_record


def always_continue(**kwargs: Any) -> bool:
    """A ``should_continue`` predicate that always keeps looping (bounded by ``max_iterations``)."""
    return True


async def _resolve_should_continue_result(value: Any) -> Any:
    if isinstance(value, Awaitable):
        return await value
    return value


@pytest.mark.parametrize("bad", [0, -1])
def test_rejects_non_positive_max_iterations(bad: int) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        AgentLoopMiddleware(always_continue, max_iterations=bad)


def test_judge_mode_default_max_iterations() -> None:
    middleware = AgentLoopMiddleware.with_judge(RecordingChatClient())
    assert middleware.max_iterations == DEFAULT_JUDGE_MAX_ITERATIONS


def test_judge_mode_explicit_unbounded() -> None:
    middleware = AgentLoopMiddleware.with_judge(RecordingChatClient(), max_iterations=None)
    assert middleware.max_iterations is None


def test_judge_mode_custom_max_iterations() -> None:
    middleware = AgentLoopMiddleware.with_judge(RecordingChatClient(), max_iterations=3)
    assert middleware.max_iterations == 3


def test_default_max_iterations_applied() -> None:
    assert AgentLoopMiddleware(always_continue).max_iterations == DEFAULT_MAX_ITERATIONS


def test_explicit_none_is_unbounded() -> None:
    assert AgentLoopMiddleware(always_continue, max_iterations=None).max_iterations is None


def test_constructor_configures_feedback_loop() -> None:
    record = lambda *, iteration, **kwargs: f"note-{iteration}"  # noqa: E731
    mw = AgentLoopMiddleware(
        always_continue,
        max_iterations=4,
        record_feedback=record,
        fresh_context=True,
    )

    assert isinstance(mw, AgentLoopMiddleware)
    assert mw.max_iterations == 4
    assert mw.record_feedback is record
    assert mw.fresh_context is True
    assert mw.should_continue is always_continue


def test_constructor_sets_should_continue() -> None:
    predicate = lambda *, iteration, **kwargs: iteration < 3  # noqa: E731
    mw = AgentLoopMiddleware(should_continue=predicate, max_iterations=5)

    assert mw.should_continue is predicate
    assert mw.max_iterations == 5


def test_with_judge_factory_builds_judge_condition() -> None:
    mw = AgentLoopMiddleware.with_judge(RecordingChatClient())

    # The judge client is wrapped into a should_continue predicate.
    assert mw.should_continue is not None
    assert mw.max_iterations == DEFAULT_JUDGE_MAX_ITERATIONS
    # fresh_context defaults to False and is forwarded to the constructor.
    assert mw.fresh_context is False


def test_with_judge_forwards_fresh_context() -> None:
    mw = AgentLoopMiddleware.with_judge(RecordingChatClient(), fresh_context=True)

    assert mw.fresh_context is True


# region non-streaming behavior


async def test_loop_stops_at_max_iterations() -> None:
    client = RecordingChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, max_iterations=3)])

    response = await agent.run("start")

    assert client.call_count == 3
    assert isinstance(response, AgentResponse)


async def test_should_continue_controls_iterations_and_receives_kwargs() -> None:
    client = RecordingChatClient()
    seen: list[dict[str, Any]] = []

    def should_continue(*, iteration: int, last_result: AgentResponse, **kwargs: Any) -> bool:
        seen.append({"iteration": iteration, "last_result": last_result, **kwargs})
        return iteration < 2

    agent = Agent(client=client, middleware=[AgentLoopMiddleware(should_continue=should_continue)])

    await agent.run("start")

    # Runs twice: predicate returns True after iteration 1, then False after iteration 2.
    assert client.call_count == 2
    assert [entry["iteration"] for entry in seen] == [1, 2]
    assert all(isinstance(entry["last_result"], AgentResponse) for entry in seen)
    assert seen[0]["original_messages"][0].text == "start"


async def test_async_should_continue_is_awaited() -> None:
    client = RecordingChatClient()
    calls: list[int] = []

    async def should_continue(*, iteration: int, **kwargs: Any) -> bool:
        calls.append(iteration)
        return iteration < 3

    agent = Agent(client=client, middleware=[AgentLoopMiddleware(should_continue=should_continue)])

    await agent.run("start")

    # The coroutine predicate is awaited each iteration and governs the stop at iteration 3.
    assert client.call_count == 3
    assert calls == [1, 2, 3]


async def test_default_next_message_nudge_is_used() -> None:
    client = RecordingChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, max_iterations=2)])

    await agent.run("original task")

    # First run carries the original prompt; the second carries the default nudge.
    assert any("original task" in text for text in client.received_messages[0])
    assert any(DEFAULT_NEXT_MESSAGE in text for text in client.received_messages[1])


async def test_custom_next_message_callable() -> None:
    client = RecordingChatClient()

    def next_message(*, iteration: int, **kwargs: Any) -> str:
        return f"iteration {iteration} follow-up"

    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=2, next_message=next_message)],
    )

    await agent.run("original task")

    assert any("iteration 1 follow-up" in text for text in client.received_messages[1])


async def test_next_message_returning_none_reuses_messages() -> None:
    client = RecordingChatClient()

    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=2, next_message=lambda **kwargs: None)],
    )

    await agent.run("only message")

    assert any("only message" in text for text in client.received_messages[1])


# region return aggregation


async def test_non_streaming_returns_aggregated_transcript_by_default() -> None:
    client = RecordingChatClient(texts=["first answer", "second answer"])
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=2, inject_progress=False)],
    )

    response = await agent.run("start")

    assert isinstance(response, AgentResponse)
    # Both iterations' assistant messages and the injected user nudge are present.
    assert "first answer" in response.text
    assert "second answer" in response.text
    assert DEFAULT_NEXT_MESSAGE in response.text
    roles = [m.role for m in response.messages]
    assert roles == ["assistant", "user", "assistant"]


async def test_non_streaming_return_final_only_returns_last_response() -> None:
    client = RecordingChatClient(texts=["first answer", "second answer"])
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=2, return_final_only=True)],
    )

    response = await agent.run("start")

    assert isinstance(response, AgentResponse)
    assert response.text == "second answer"
    assert "first answer" not in response.text


@pytest.mark.parametrize("return_final_only", [False, True])
async def test_non_streaming_loop_preserves_namespaced_metadata(
    chat_client_base: MockBaseChatClient, return_final_only: bool
) -> None:
    first_metadata = {"custom": {"first": 1, "shared": {"old": True}}, "status": "first"}
    final_metadata = {"custom": {"last": 2, "shared": {"new": True}}, "status": "last"}
    chat_client_base.run_responses = [
        ChatResponse(messages=[Message("assistant", ["First"])], additional_properties=first_metadata),
        ChatResponse(messages=[Message("assistant", ["Last"])], additional_properties=final_metadata),
    ]
    agent = Agent(
        client=chat_client_base,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=2, return_final_only=return_final_only)],
    )

    response = await agent.run("Test")

    expected = {"last": 2, "shared": {"new": True}}
    if not return_final_only:
        expected["first"] = 1
    assert response.additional_properties["custom"] == expected
    assert response.additional_properties["status"] == "last"
    assert first_metadata == {"custom": {"first": 1, "shared": {"old": True}}, "status": "first"}
    assert final_metadata == {"custom": {"last": 2, "shared": {"new": True}}, "status": "last"}


# region feedback loop


async def test_record_feedback_callable_captures_and_injects_progress() -> None:
    client = RecordingChatClient()
    captured: list[list[str]] = []

    def record_feedback(*, iteration: int, progress: list[str], **kwargs: Any) -> str:
        captured.append(list(progress))
        return f"step-{iteration}-done"

    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=3, record_feedback=record_feedback)],
    )

    await agent.run("task")

    # The progress passed to record_feedback reflects prior iterations, not the entry it produces.
    assert captured == [[], ["step-1-done"], ["step-1-done", "step-2-done"]]
    # With no session the full accumulated log is injected into later iterations' input.
    assert any("step-1-done" in text for text in client.received_messages[1])
    assert any("step-2-done" in text for text in client.received_messages[2])


async def test_feedback_fallback_records_response_text() -> None:
    client = RecordingChatClient(texts=["first answer", "second answer"])
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, max_iterations=2)])

    await agent.run("task")

    # Without a record_feedback callable, the response text becomes the progress entry.
    assert any("first answer" in text for text in client.received_messages[1])


async def test_should_continue_feedback_flows_to_callables() -> None:
    client = RecordingChatClient()
    seen_feedback: list[str | None] = []

    def should_continue(*, iteration: int, **kwargs: Any) -> tuple[bool, str | None]:
        return iteration < 2, f"feedback-{iteration}"

    def record_feedback(*, feedback: str | None, **kwargs: Any) -> str:
        seen_feedback.append(feedback)
        return f"logged-{feedback}"

    def next_message(*, feedback: str | None, **kwargs: Any) -> str:
        return f"address: {feedback}"

    agent = Agent(
        client=client,
        middleware=[
            AgentLoopMiddleware(
                should_continue=should_continue,
                record_feedback=record_feedback,
                next_message=next_message,
            )
        ],
    )

    await agent.run("task")

    # record_feedback sees the same iteration's should_continue feedback.
    assert seen_feedback == ["feedback-1", "feedback-2"]
    # next_message relays the feedback into the second iteration's input.
    assert any("address: feedback-1" in text for text in client.received_messages[1])


async def test_should_continue_plain_bool_yields_no_feedback() -> None:
    client = RecordingChatClient()
    seen: list[str | None] = []

    def next_message(*, feedback: str | None, **kwargs: Any) -> str:
        seen.append(feedback)
        return "continue"

    agent = Agent(
        client=client,
        middleware=[
            AgentLoopMiddleware(
                should_continue=lambda *, iteration, **kwargs: iteration < 2,
                next_message=next_message,
            )
        ],
    )

    await agent.run("task")

    assert seen == [None]


async def test_inject_progress_false_exposes_kwarg_without_injecting() -> None:
    client = RecordingChatClient()
    seen: list[list[str]] = []

    def should_continue(*, iteration: int, progress: list[str], **kwargs: Any) -> bool:
        seen.append(list(progress))
        return iteration < 2

    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(should_continue=should_continue, inject_progress=False)],
    )

    await agent.run("task")

    # ``should_continue`` is evaluated before this iteration's entry is recorded, so it sees the
    # log from prior iterations: empty on the first pass, the first entry on the second.
    assert seen == [[], ["response to: task"]]
    # ...but nothing is injected into the next iteration's input.
    assert not any("Progress so far" in text for text in client.received_messages[1])


async def test_fresh_context_resets_to_original_task_plus_progress() -> None:
    client = RecordingChatClient()
    agent = Agent(
        client=client,
        middleware=[
            AgentLoopMiddleware(
                always_continue,
                max_iterations=2,
                fresh_context=True,
                record_feedback=lambda *, iteration, **kwargs: f"note-{iteration}",
            )
        ],
    )

    await agent.run("original task")

    # Fresh context restarts from the original task and carries the progress log forward.
    assert any("original task" in text for text in client.received_messages[1])
    assert any("note-1" in text for text in client.received_messages[1])


def test_restore_session_resets_to_snapshot() -> None:
    session = AgentSession(service_session_id="svc-baseline")
    session.state["k"] = "baseline"
    snapshot = session.to_dict()

    # Mutate as a run would: change the service id and working state.
    session.service_session_id = "svc-mutated"
    session.state["k"] = "mutated"
    session.state["added"] = "in-loop"

    AgentLoopMiddleware._restore_session(session, snapshot)

    assert session.service_session_id == "svc-baseline"
    assert session.state == {"k": "baseline"}
    # The same session_id is preserved (restored in place).
    assert session.session_id == AgentSession.from_dict(snapshot).session_id


async def test_fresh_context_with_session_resets_history() -> None:
    # With a local-history session, a non-fresh loop would re-feed the prior assistant turn into
    # the next iteration. fresh_context must snapshot the session and restore it between iterations
    # so the second run does not see iteration 1's response.
    client = RecordingChatClient(texts=["alpha", "beta"])
    session = AgentSession()
    agent = Agent(
        client=client,
        middleware=[
            AgentLoopMiddleware(
                always_continue,
                max_iterations=2,
                fresh_context=True,
                inject_progress=False,
            )
        ],
    )

    await agent.run("task", session=session)

    # The first iteration's assistant response ("alpha") must not leak into the second run's input.
    assert not any("alpha" in text for text in client.received_messages[1])
    assert any("task" in text for text in client.received_messages[1])


@pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])
@pytest.mark.parametrize("serialization_format", ["json", "msgpack"], ids=["jsonl", "msgpack"])
async def test_fresh_context_with_file_history_restores_pre_loop_transcript(
    tmp_path: Any, stream: bool, serialization_format: Literal["json", "msgpack"]
) -> None:
    client = RecordingChatClient(texts=["iteration-1", "iteration-2", "later"])
    provider = FileHistoryProvider(tmp_path, serialization_format=serialization_format)
    session = AgentSession()
    initial_history = [
        Message(role="user", contents=["pre-loop user turn"]),
        Message(role="assistant", contents=["pre-loop assistant turn"]),
    ]
    await provider.save_messages(session.session_id, initial_history)
    session_file = provider._session_file_path(session.session_id)  # pyright: ignore[reportPrivateUsage]
    original_file_contents = session_file.read_bytes()

    agent = Agent(
        client=client,
        context_providers=[provider],
        middleware=[
            AgentLoopMiddleware(
                always_continue,
                max_iterations=2,
                fresh_context=True,
                inject_progress=False,
                next_message=lambda **_: "second task",
            )
        ],
    )
    if stream:
        async for _ in agent.run("first task", session=session, stream=True):
            pass
    else:
        await agent.run("first task", session=session)

    second_iteration_input = client.received_messages[1]
    assert any("pre-loop user turn" in text for text in second_iteration_input)
    assert any("pre-loop assistant turn" in text for text in second_iteration_input)
    assert any("second task" in text for text in second_iteration_input)
    assert not any("iteration-1" in text for text in second_iteration_input)

    persisted_file_contents = session_file.read_bytes()
    assert len(persisted_file_contents) > len(original_file_contents)
    assert persisted_file_contents.startswith(original_file_contents)
    persisted_history = await provider.get_messages(session.session_id)
    assert any(message.text == "iteration-1" for message in persisted_history)
    assert any(message.text == "iteration-2" for message in persisted_history)
    assert sum(message.text == "pre-loop user turn" for message in persisted_history) == 1
    assert sum(message.text == "pre-loop assistant turn" for message in persisted_history) == 1
    provider_state = session.state[provider.source_id]
    assert set(provider_state) == {provider._VISIBLE_HISTORY_RANGES_STATE_KEY}  # pyright: ignore[reportPrivateUsage]
    visible_history = await provider.get_messages(session.session_id, state=provider_state)
    assert not any(message.text == "iteration-1" for message in visible_history)

    next_agent = Agent(client=client, context_providers=[provider])
    await next_agent.run("later task", session=session)
    later_input = client.received_messages[2]
    assert any("pre-loop assistant turn" in text for text in later_input)
    assert any("iteration-2" in text for text in later_input)
    assert not any("iteration-1" in text for text in later_input)


async def test_fresh_context_loop_failure_after_restore_hides_intermediate_history(tmp_path: Any) -> None:
    client = RecordingChatClient(texts=["iteration-1"])
    provider = FileHistoryProvider(tmp_path)
    session = AgentSession()

    async def fail_next_message(**kwargs: Any) -> str:
        raise RuntimeError("next message failed")

    agent = Agent(
        client=client,
        context_providers=[provider],
        middleware=[
            AgentLoopMiddleware(
                always_continue,
                max_iterations=2,
                fresh_context=True,
                inject_progress=False,
                next_message=fail_next_message,
            )
        ],
    )

    with pytest.raises(RuntimeError, match="next message failed"):
        await agent.run("first task", session=session)

    provider_state = session.state[provider.source_id]
    visible_history = await provider.get_messages(session.session_id, state=provider_state)
    assert not any(message.text == "iteration-1" for message in visible_history)
    assert any(message.text == "iteration-1" for message in await provider.get_messages(session.session_id))


@pytest.mark.parametrize("stream", [False, True])
async def test_nested_fresh_loops_discard_intermediate_file_history(tmp_path: Any, stream: bool) -> None:
    client = RecordingChatClient(texts=["outer-1 inner-1", "outer-1 inner-2", "outer-2 inner-1", "outer-2 inner-2"])
    provider = FileHistoryProvider(tmp_path)
    session = AgentSession()
    agent = Agent(
        client=client,
        context_providers=[provider],
        middleware=[
            AgentLoopMiddleware(always_continue, max_iterations=2, fresh_context=True, inject_progress=False)
            for _ in range(2)
        ],
    )
    if stream:
        async for _ in agent.run("task", session=session, stream=True):
            pass
    else:
        await agent.run("task", session=session)

    assert not any("outer-1" in text for text in client.received_messages[2])
    visible = await provider.get_messages(session.session_id, state=session.state[provider.source_id])
    assert [message.text for message in visible if message.role == "assistant"] == ["outer-2 inner-2"]
    physical = await provider.get_messages(session.session_id)
    assert len([message for message in physical if message.role == "assistant"]) == 4


async def test_fresh_stream_snapshot_error_leaves_file_history_state_untouched(tmp_path: Any) -> None:
    class FailingSnapshotSession(AgentSession):
        def to_dict(self) -> dict[str, Any]:
            raise RuntimeError("snapshot failed")

    session = FailingSnapshotSession()
    provider = FileHistoryProvider(tmp_path)
    agent = Agent(
        client=RecordingChatClient(),
        context_providers=[provider],
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=2, fresh_context=True)],
    )
    with pytest.raises(RuntimeError, match="snapshot failed"):
        async for _ in agent.run("task", session=session, stream=True):
            pass
    assert session.state == {}


@pytest.mark.parametrize("allow", [True, False], ids=["allow", "deny"])
@pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])
@pytest.mark.parametrize("per_call", [False, True], ids=["run_end", "per_call"])
async def test_fresh_loop_deferred_file_history_keeps_only_final_pass_visible(
    tmp_path: Any, allow: bool, stream: bool, per_call: bool
) -> None:
    class GatedPersistence(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            gate = _RunPersistenceGate()
            context._run_persistence_gate = gate  # pyright: ignore[reportPrivateUsage]

            async def release() -> None:
                assert await provider.get_messages(session.session_id) == []
                if allow:
                    await gate.flush()
                else:
                    gate.drop()

            @asynccontextmanager
            async def consumption_scope() -> AsyncGenerator[None]:
                with gate:
                    yield

            with gate:
                await call_next()
            if context.stream:
                context.stream_buffer_updates = True
                context.stream_consumption_context_manager_factories.append(consumption_scope)
                context._stream_release_hooks.append(release)  # pyright: ignore[reportPrivateUsage]
            else:
                await release()

    session = AgentSession()
    provider = FileHistoryProvider(tmp_path)
    client = MockBaseChatClient[ChatOptions[None]]()
    responses = [ChatResponse(messages=Message("assistant", [text])) for text in ("first", "final")]
    client.run_responses.extend(responses)
    client.streaming_responses.extend(response.to_updates() for response in responses)
    agent = Agent(
        client=client,
        context_providers=[provider],
        require_per_service_call_history_persistence=per_call,
        middleware=[
            GatedPersistence(),
            AgentLoopMiddleware(always_continue, max_iterations=2, fresh_context=True, inject_progress=False),
        ],
    )
    if stream:
        async for _ in agent.run("task", session=session, stream=True):
            pass
    else:
        await agent.run("task", session=session)
    physical = await provider.get_messages(session.session_id)
    expected_physical = ["first", "final"] if allow else []
    assert [message.text for message in physical if message.role == "assistant"] == expected_physical
    visible = await provider.get_messages(session.session_id, state=session.state[provider.source_id])
    assert [message.text for message in visible if message.role == "assistant"] == (["final"] if allow else [])


@pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])
@pytest.mark.parametrize("serialization_format", ["json", "msgpack"], ids=["jsonl", "msgpack"])
async def test_fresh_context_file_history_keeps_all_final_iteration_service_calls(
    tmp_path: Any, stream: bool, serialization_format: Literal["json", "msgpack"]
) -> None:
    @tool(approval_mode="never_require")
    def lookup() -> str:
        """Return a fixed value."""
        return "lookup result"

    class RecordingMockClient(MockBaseChatClient[ChatOptions[None]]):
        def __init__(self) -> None:
            super().__init__()
            self.received_inputs: list[list[Message]] = []

        def _inner_get_response(
            self,
            *,
            messages: Any,
            stream: bool,
            options: Any,
            **kwargs: Any,
        ) -> Any:
            self.received_inputs.append(list(messages))
            return super()._inner_get_response(messages=messages, stream=stream, options=options, **kwargs)

    client = RecordingMockClient()
    iteration_responses = [
        ChatResponse(messages=Message("assistant", [Content.from_function_call(call_id="call-1", name="lookup")])),
        ChatResponse(messages=Message("assistant", ["iteration-1"])),
        ChatResponse(messages=Message("assistant", [Content.from_function_call(call_id="call-2", name="lookup")])),
        ChatResponse(messages=Message("assistant", ["iteration-2"])),
    ]
    client.run_responses.extend(iteration_responses)
    client.streaming_responses.extend(response.to_updates() for response in iteration_responses)

    provider = FileHistoryProvider(tmp_path, serialization_format=serialization_format)
    session = AgentSession()
    agent = Agent(
        client=client,
        tools=[lookup],
        context_providers=[provider],
        require_per_service_call_history_persistence=True,
        middleware=[
            AgentLoopMiddleware(
                always_continue,
                max_iterations=2,
                fresh_context=True,
                inject_progress=False,
                next_message=lambda **_: "second task",
            )
        ],
    )
    if stream:
        async for _ in agent.run("first task", session=session, stream=True):
            pass
    else:
        await agent.run("first task", session=session)

    second_service_call = client.received_inputs[3]
    assert any(message.role == "user" and message.text == "second task" for message in second_service_call)
    assert any(content.type == "function_call" for message in second_service_call for content in message.contents)
    assert any(content.type == "function_result" for message in second_service_call for content in message.contents)
    assert not any(message.text == "iteration-1" for message in second_service_call)

    provider_state = session.state[provider.source_id]
    visible_history = await provider.get_messages(session.session_id, state=provider_state)
    visible_text = [message.text for message in visible_history]
    assert "second task" in visible_text
    assert "iteration-2" in visible_text
    assert "iteration-1" not in visible_text
    assert any(content.type == "function_call" for message in visible_history for content in message.contents)
    assert any(content.type == "function_result" for message in visible_history for content in message.contents)


def _session_history_text(session: AgentSession) -> str:
    """Join all history messages stored under any provider key in the session state."""
    parts: list[str] = []
    for value in session.state.values():
        if isinstance(value, dict):
            for msg in value.get("messages", []):
                if isinstance(msg, Message):
                    parts.append(msg.text)
    return " | ".join(parts)


@pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])
@pytest.mark.parametrize("fresh_context", [False, True], ids=["accumulate", "fresh"])
@pytest.mark.parametrize("inject_progress", [False, True], ids=["no_progress", "progress"])
@pytest.mark.parametrize("store", [False, True], ids=["local", "service"])
async def test_fresh_context_session_matrix(
    stream: bool, fresh_context: bool, inject_progress: bool, store: bool
) -> None:
    """Validate session handling across the streaming x fresh_context x inject_progress x store matrix.

    The loop runs two iterations per ``agent.run`` (``max_iterations=2``) and we drive two runs on
    the same session. ``record_feedback`` emits a distinct ``note-<n>`` marker (not the response
    text) so the *session* observables (local history / service conversation id) stay decoupled from
    the in-memory progress log: ``r1i1``/``r1i2`` only ever reach the model through the session,
    while ``"Progress so far"`` only appears when ``inject_progress`` injects the log.

    Expectations:
    * Within a run, ``fresh_context`` restores the pre-loop baseline before each later iteration, so
      iteration 2 does not see iteration 1's output; without it, context accumulates.
    * After a run the session reflects the *final* iteration's pass (it is not reset to the
      pre-loop baseline), so the next ``agent.run`` continues from there regardless of
      ``fresh_context``.
    * ``inject_progress`` controls whether the progress log is injected into later iterations'
      input, independently of the session axes.
    """
    # Four client calls total: run1[iter1, iter2], run2[iter1, iter2].
    client = RecordingChatClient(texts=["r1i1", "r1i2", "r2i1", "r2i2"], service_mode=store)

    def make_agent() -> Agent[Any]:
        return Agent(
            client=client,
            middleware=[
                AgentLoopMiddleware(
                    always_continue,
                    max_iterations=2,
                    fresh_context=fresh_context,
                    inject_progress=inject_progress,
                    record_feedback=lambda *, iteration, **kwargs: f"note-{iteration}",
                )
            ],
        )

    session = AgentSession()

    async def run(agent: Agent[Any], text: str) -> None:
        if stream:
            async for _ in agent.run(text, session=session, stream=True):
                pass
        else:
            await agent.run(text, session=session)

    await run(make_agent(), "task-1")
    history_after_run1 = _session_history_text(session)
    svc_after_run1 = session.service_session_id
    await run(make_agent(), "task-2")
    history_after_run2 = _session_history_text(session)
    svc_after_run2 = session.service_session_id

    # Exactly four model calls were made (two iterations per run, no function calling).
    assert len(client.received_messages) == 4
    r1i2_in = client.received_messages[1]
    r2i1_in = client.received_messages[2]
    r2i2_in = client.received_messages[3]

    # inject_progress controls whether the progress log is injected into later iterations' input,
    # independently of every other axis.
    if inject_progress:
        assert any("Progress so far" in text for text in r1i2_in)
        assert any("note-1" in text for text in r1i2_in)
        assert any("Progress so far" in text for text in r2i2_in)
    else:
        assert not any("Progress so far" in text for text in r1i2_in)
        assert not any("Progress so far" in text for text in r2i2_in)

    if store:
        # Service-side storage: history lives behind a conversation id, not in local state.
        # conv-1..conv-4 are minted across the four calls; the session holds the latest per run.
        assert client.received_conversation_ids[0] is None  # run1 iter1: clean baseline
        assert svc_after_run1 == "conv-2"  # run1 persisted its final (iter2) pass
        assert client.received_conversation_ids[2] == "conv-2"  # run2 continues from run1's final
        assert svc_after_run2 == "conv-4"  # run2 persisted its final (iter2) pass
        if fresh_context:
            # Each later iteration is restored to that run's pre-loop baseline conversation id.
            assert client.received_conversation_ids[1] is None  # run1 iter2 reset to baseline
            assert client.received_conversation_ids[3] == "conv-2"  # run2 iter2 reset to run2 baseline
        else:
            # Conversation id threads forward across iterations within a run.
            assert client.received_conversation_ids[1] == "conv-1"
            assert client.received_conversation_ids[3] == "conv-3"
    else:
        # Local history: prior turns are replayed into later calls via the session state. The
        # progress log carries note-<n> markers, so r1i1/r1i2 reach the model only via the session.
        # Cross-run continuity always holds: run2 sees run1's final (iter2) response.
        assert any("r1i2" in text for text in r2i1_in)
        assert "r1i2" in history_after_run1
        assert "r1i2" in history_after_run2
        if fresh_context:
            # Within a run, iteration 2 is restored to the baseline and does not see iteration 1.
            assert not any("r1i1" in text for text in r1i2_in)
            assert not any("r2i1" in text for text in r2i2_in)
            # The intermediate (iter1) pass is discarded; only the final pass is persisted.
            assert "r1i1" not in history_after_run1
        else:
            # Without fresh_context, iteration 2 sees iteration 1's accumulated turn.
            assert any("r1i1" in text for text in r1i2_in)
            assert any("r2i1" in text for text in r2i2_in)
            assert "r1i1" in history_after_run1


class _Answer(BaseModel):
    name: str


@pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])
@pytest.mark.parametrize("return_final_only", [False, True], ids=["aggregate", "final_only"])
@pytest.mark.parametrize("fresh_context", [False, True], ids=["accumulate", "fresh"])
async def test_response_format_parsed_across_loop(stream: bool, return_final_only: bool, fresh_context: bool) -> None:
    """A response_format set on the agent is applied every iteration and parsed on the final result.

    Each iteration returns a *different* valid JSON object. The aggregated (``return_final_only=False``)
    non-streaming response concatenates every iteration's text plus the injected nudges, which is not
    valid JSON on its own; ``.value`` must still return the final iteration's pre-parsed object rather
    than attempting (and failing) to re-parse the combined text.
    """
    client = RecordingChatClient(
        texts=['{"name": "first"}', '{"name": "final"}'],
        honor_response_format=True,
    )
    agent = Agent(
        client=client,
        middleware=[
            AgentLoopMiddleware(
                always_continue,
                max_iterations=2,
                fresh_context=fresh_context,
                return_final_only=return_final_only,
            )
        ],
    )

    if stream:
        run_stream = agent.run("question", options={"response_format": _Answer}, stream=True)
        async for _ in run_stream:
            pass
        result = await run_stream.get_final_response()
    else:
        result = await agent.run("question", options={"response_format": _Answer})

    # The response_format is forwarded to every iteration, so each response is parsed independently.
    assert client.received_response_formats == [_Answer, _Answer]
    # The structured value reflects the final iteration and is not re-derived from aggregated text.
    assert result.value == _Answer(name="final")


async def test_should_continue_marker_stops_loop_early() -> None:
    client = RecordingChatClient(texts=["working <promise>COMPLETE</promise>"])

    def should_continue(*, last_result: AgentResponse, **kwargs: Any) -> bool:
        return "<promise>COMPLETE</promise>" not in last_result.text

    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(should_continue, max_iterations=10)],
    )

    await agent.run("task")

    assert client.call_count == 1


async def test_should_continue_callable_stops_loop_early() -> None:
    client = RecordingChatClient()

    def should_continue(*, iteration: int, **kwargs: Any) -> bool:
        return iteration < 2

    agent = Agent(client=client, middleware=[AgentLoopMiddleware(should_continue, max_iterations=10)])

    await agent.run("task")

    assert client.call_count == 2


async def test_resolve_next_message_injects_full_log_without_session() -> None:
    mw = AgentLoopMiddleware(always_continue, max_iterations=5)
    loop_kwargs: dict[str, Any] = {
        "progress": ["e1", "e2"],
        "session": None,
        "iteration": 1,
        "last_result": None,
        "messages": [],
        "original_messages": [],
        "agent": None,
    }

    result = await mw._resolve_next_message(
        loop_kwargs,
        messages_used=[Message(role="user", contents=["x"])],
        original_messages=[Message(role="user", contents=["orig"])],
    )

    progress_text = result[0].text
    assert "e1" in progress_text
    assert "e2" in progress_text


async def test_resolve_next_message_injects_latest_entry_with_session() -> None:
    mw = AgentLoopMiddleware(always_continue, max_iterations=5)
    loop_kwargs: dict[str, Any] = {
        "progress": ["e1", "e2"],
        "session": object(),
        "iteration": 1,
        "last_result": None,
        "messages": [],
        "original_messages": [],
        "agent": None,
    }

    result = await mw._resolve_next_message(
        loop_kwargs,
        messages_used=[Message(role="user", contents=["x"])],
        original_messages=[Message(role="user", contents=["orig"])],
    )

    progress_text = result[0].text
    assert "e2" in progress_text
    assert "e1" not in progress_text


# region judge mode


async def test_judge_stops_when_answered_on_first_pass() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=["VERDICT: DONE"])

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("solve it")

    assert agent_client.call_count == 1
    assert judge_client.call_count == 1


async def test_judge_continues_until_answered() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=["VERDICT: MORE", "VERDICT: DONE"])

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("solve it")

    assert agent_client.call_count == 2
    assert judge_client.call_count == 2


async def test_judge_text_fallback_negative_verdict_keeps_looping() -> None:
    """Regression: a negative verdict in the text fallback must not be read as success.

    ``{"answered": false}`` upper-cases to contain the substring ``ANSWERED`` and not
    ``NOT_ANSWERED``; the non-overlapping ``VERDICT: MORE`` marker keeps the loop running rather
    than stopping on the incomplete answer.
    """
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(
        texts=['{"answered": false}\nVERDICT: MORE', '{"answered": true}\nVERDICT: DONE'],
    )

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("solve it")

    assert agent_client.call_count == 2
    assert judge_client.call_count == 2


async def test_judge_text_fallback_without_marker_keeps_looping() -> None:
    """A fallback reply with no recognizable verdict marker keeps the loop running until the cap."""
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=["The response looks reasonable."] * 20)

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("solve it")

    assert agent_client.call_count == DEFAULT_JUDGE_MAX_ITERATIONS


async def test_judge_respects_default_max_iterations() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=["VERDICT: MORE"] * 20)

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("never done")

    assert agent_client.call_count == DEFAULT_JUDGE_MAX_ITERATIONS


async def test_judge_requests_structured_output() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=['{"answered": true}'], honor_response_format=True)

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("solve it")

    assert judge_client.received_response_formats == [JudgeVerdict]


async def test_judge_supports_provider_response_format_and_async_verdict_parser() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=["incomplete", "complete"])
    provider_format = {"answered": {"type": "provider_boolean"}}
    parsed_responses: list[ChatResponse[Any]] = []

    async def parse_verdict(response: ChatResponse[Any]) -> JudgeVerdict:
        parsed_responses.append(response)
        answered = response.text == "complete"
        return JudgeVerdict(
            answered=answered,
            reasoning="Provider-specific verdict was complete." if answered else "Add the missing detail.",
        )

    agent = Agent(
        client=agent_client,
        middleware=[
            AgentLoopMiddleware.with_judge(
                judge_client,
                response_format=provider_format,
                verdict_parser=parse_verdict,
            )
        ],
    )

    await agent.run("solve it")

    assert agent_client.call_count == 2
    assert judge_client.received_response_formats == [provider_format, provider_format]
    assert [response.text for response in parsed_responses] == ["incomplete", "complete"]
    assert any("Add the missing detail." in text for text in agent_client.received_messages[1])


async def test_judge_rejects_invalid_custom_verdict_parser_result_without_text_fallback() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=["VERDICT: DONE"])

    def invalid_parser(response: ChatResponse[Any]) -> Any:
        return response.text == "VERDICT: DONE"

    agent = Agent(
        client=agent_client,
        middleware=[
            AgentLoopMiddleware.with_judge(
                judge_client,
                response_format={"answered": {"type": "provider_boolean"}},
                verdict_parser=invalid_parser,
            )
        ],
    )

    with pytest.raises(TypeError, match="verdict_parser must return JudgeVerdict"):
        await agent.run("solve it")

    assert agent_client.call_count == 1
    assert judge_client.call_count == 1


async def test_judge_uses_structured_value_to_stop() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=['{"answered": true, "reasoning": "done"}'], honor_response_format=True)

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("solve it")

    assert agent_client.call_count == 1
    assert judge_client.call_count == 1


async def test_judge_uses_structured_value_to_continue() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(
        texts=['{"answered": false}', '{"answered": true}'],
        honor_response_format=True,
    )

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("solve it")

    assert agent_client.call_count == 2
    assert judge_client.call_count == 2


async def test_judge_feedback_is_returned_to_agent() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(
        texts=[
            '{"answered": false, "reasoning": "Mention the moon too."}',
            '{"answered": true, "reasoning": "Looks complete."}',
        ],
        honor_response_format=True,
    )

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("explain the night sky")

    # The judge's reasoning from the first verdict is injected into the second iteration's input.
    assert agent_client.call_count == 2
    assert any("Mention the moon too." in text for text in agent_client.received_messages[1])


async def test_judge_criteria_injects_agent_instruction_and_judge_criteria() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=['{"answered": true}'], honor_response_format=True)

    agent = Agent(
        client=agent_client,
        middleware=[
            AgentLoopMiddleware.with_judge(
                judge_client,
                criteria=["Mentions the moon", "Cites a source"],
            )
        ],
    )

    await agent.run("explain the night sky")

    # The criteria are injected as an extra instruction for the agent on its first run.
    assert any("Mentions the moon" in text for text in agent_client.received_messages[0])
    assert any("Cites a source" in text for text in agent_client.received_messages[0])
    # ...and rendered into the judge instructions (the judge's first message is its system prompt).
    assert "Mentions the moon" in judge_client.received_messages[0][0]
    assert "Cites a source" in judge_client.received_messages[0][0]


async def test_judge_custom_instructions_template_substitutes_criteria() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=['{"answered": true}'], honor_response_format=True)

    agent = Agent(
        client=agent_client,
        middleware=[
            AgentLoopMiddleware.with_judge(
                judge_client,
                instructions="Judge strictly. Criteria:{{criteria}}",
                criteria=["Is concise"],
            )
        ],
    )

    await agent.run("write a haiku")

    system_prompt = judge_client.received_messages[0][0]
    assert "Judge strictly." in system_prompt
    assert "Is concise" in system_prompt
    assert "{{criteria}}" not in system_prompt


async def test_judge_without_criteria_strips_placeholder() -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=['{"answered": true}'], honor_response_format=True)

    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    await agent.run("solve it")

    # The default instructions contain the placeholder, which is removed when no criteria are given.
    assert "{{criteria}}" not in judge_client.received_messages[0][0]
    # No extra system instruction is injected for the agent.
    assert not any("must satisfy all of the following criteria" in text for text in agent_client.received_messages[0])


async def test_additional_instructions_injected_as_system_message() -> None:
    client = RecordingChatClient()
    agent = Agent(
        client=client,
        middleware=[
            AgentLoopMiddleware(
                always_continue,
                max_iterations=2,
                fresh_context=True,
                additional_instructions="Be terse.",
            )
        ],
    )

    await agent.run("hello")

    # The extra instruction is injected ahead of the input and preserved across fresh_context resets.
    assert any("Be terse." in text for text in client.received_messages[0])
    assert any("Be terse." in text for text in client.received_messages[1])


# region provider helpers


def test_background_tasks_running_helper_reflects_state() -> None:
    from agent_framework import BackgroundAgentsProvider

    provider_source = "background_agents"

    class _DummyAgent:
        name = "worker"
        description = "does work"

        def run(self, *args: Any, **kwargs: Any) -> Any: ...

    provider = BackgroundAgentsProvider([_DummyAgent()])  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]
    session = AgentSession()
    agent = _FakeHarnessAgent(provider)
    predicate = background_tasks_running()

    # No tasks -> not running.
    assert predicate(session=session, agent=agent) is False

    running = BackgroundTaskInfo(
        id=1,
        agent_name="worker",
        description="job",
        status=BackgroundTaskStatus.RUNNING,
    )
    session.state[provider_source] = {"next_task_id": 2, "tasks": [running.to_dict()]}
    assert predicate(session=session, agent=agent) is True

    completed = BackgroundTaskInfo(
        id=1,
        agent_name="worker",
        description="job",
        status=BackgroundTaskStatus.COMPLETED,
    )
    session.state[provider_source] = {"next_task_id": 2, "tasks": [completed.to_dict()]}
    assert predicate(session=session, agent=agent) is False


def test_background_tasks_running_helper_requires_session_agent_and_provider() -> None:
    from agent_framework import BackgroundAgentsProvider

    class _DummyAgent:
        name = "worker"
        description = "does work"

        def run(self, *args: Any, **kwargs: Any) -> Any: ...

    provider = BackgroundAgentsProvider([_DummyAgent()])  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]
    session = AgentSession()
    session.state["background_agents"] = {
        "next_task_id": 2,
        "tasks": [
            BackgroundTaskInfo(
                id=1, agent_name="worker", description="job", status=BackgroundTaskStatus.RUNNING
            ).to_dict()
        ],
    }
    predicate = background_tasks_running()

    # Missing session or agent -> False.
    assert predicate(session=None, agent=_FakeHarnessAgent(provider)) is False
    assert predicate(session=session, agent=None) is False
    # Agent without a BackgroundAgentsProvider -> False.
    assert predicate(session=session, agent=_FakeHarnessAgent()) is False


def test_background_tasks_running_message_lists_running_tasks() -> None:
    from agent_framework import BackgroundAgentsProvider

    class _DummyAgent:
        name = "worker"
        description = "does work"

        def run(self, *args: Any, **kwargs: Any) -> Any: ...

    provider = BackgroundAgentsProvider([_DummyAgent()])  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]
    session = AgentSession()
    agent = _FakeHarnessAgent(provider)
    session.state["background_agents"] = {
        "next_task_id": 4,
        "tasks": [
            BackgroundTaskInfo(
                id=1, agent_name="worker", description="first job", status=BackgroundTaskStatus.RUNNING
            ).to_dict(),
            BackgroundTaskInfo(
                id=2, agent_name="worker", description="done job", status=BackgroundTaskStatus.COMPLETED
            ).to_dict(),
            BackgroundTaskInfo(
                id=3, agent_name="worker", description="third job", status=BackgroundTaskStatus.RUNNING
            ).to_dict(),
        ],
    }

    message = background_tasks_running_message(session=session, agent=agent)
    assert message is not None
    assert "2 background task(s) running" in message
    assert "#1 (worker): first job" in message
    assert "#3 (worker): third job" in message
    assert "done job" not in message


def test_background_tasks_running_message_returns_none_when_idle() -> None:
    from agent_framework import BackgroundAgentsProvider

    class _DummyAgent:
        name = "worker"
        description = "does work"

        def run(self, *args: Any, **kwargs: Any) -> Any: ...

    provider = BackgroundAgentsProvider([_DummyAgent()])  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]
    session = AgentSession()
    agent = _FakeHarnessAgent(provider)

    # No running tasks at all.
    assert background_tasks_running_message(session=session, agent=agent) is None
    # Missing session/agent/provider -> None.
    assert background_tasks_running_message(session=None, agent=agent) is None
    assert background_tasks_running_message(session=session, agent=None) is None
    assert background_tasks_running_message(session=session, agent=_FakeHarnessAgent()) is None


# region todos_remaining / todos_remaining_message helpers


class _FakeHarnessAgent:
    """Minimal stand-in for a harness agent exposing built-in context providers."""

    def __init__(self, *providers: Any) -> None:
        self.context_providers = list(providers)


async def _save_todos(provider: TodoProvider, session: AgentSession, items: list[TodoItem]) -> None:
    await provider.store.save_state(
        session,
        items,
        next_id=len(items) + 1,
        source_id=provider.source_id,
    )


async def test_todos_remaining_reflects_store_state() -> None:
    provider = TodoProvider()
    session = AgentSession()
    agent = _FakeHarnessAgent(provider)
    predicate = todos_remaining()

    # No items yet -> nothing to continue for.
    assert await _resolve_should_continue_result(predicate(session=session, agent=agent)) is False

    await _save_todos(provider, session, [TodoItem(id=1, title="open", is_complete=False)])
    assert await _resolve_should_continue_result(predicate(session=session, agent=agent)) is True

    await _save_todos(provider, session, [TodoItem(id=1, title="open", is_complete=True)])
    assert await _resolve_should_continue_result(predicate(session=session, agent=agent)) is False


async def test_todos_remaining_requires_session_agent_and_provider() -> None:
    provider = TodoProvider()
    session = AgentSession()
    await _save_todos(provider, session, [TodoItem(id=1, title="open", is_complete=False)])

    predicate = todos_remaining()
    # Missing session or agent -> False.
    assert await _resolve_should_continue_result(predicate(session=None, agent=_FakeHarnessAgent(provider))) is False
    assert await _resolve_should_continue_result(predicate(session=session, agent=None)) is False
    # Agent without a TodoProvider -> False.
    assert await _resolve_should_continue_result(predicate(session=session, agent=_FakeHarnessAgent())) is False


async def test_todos_remaining_mode_gating() -> None:
    provider = TodoProvider()
    mode_provider = AgentModeProvider()
    session = AgentSession()
    agent = _FakeHarnessAgent(provider, mode_provider)
    await _save_todos(provider, session, [TodoItem(id=1, title="open", is_complete=False)])

    predicate = todos_remaining(looping_modes=["execute"])

    # Default mode is "plan" -> not in allowed modes -> False even with open todos.
    assert await _resolve_should_continue_result(predicate(session=session, agent=agent)) is False

    set_agent_mode(session, "execute")
    assert await _resolve_should_continue_result(predicate(session=session, agent=agent)) is True

    # Case-insensitive matching.
    predicate_upper = todos_remaining(looping_modes=["EXECUTE"])
    assert await _resolve_should_continue_result(predicate_upper(session=session, agent=agent)) is True


async def test_todos_remaining_modes_none_ignores_mode() -> None:
    provider = TodoProvider()
    mode_provider = AgentModeProvider()
    session = AgentSession()
    agent = _FakeHarnessAgent(provider, mode_provider)
    await _save_todos(provider, session, [TodoItem(id=1, title="open", is_complete=False)])

    predicate = todos_remaining(looping_modes=None)
    # "plan" mode still loops because no mode gating is applied.
    assert await _resolve_should_continue_result(predicate(session=session, agent=agent)) is True


def test_todos_remaining_rejects_empty_modes() -> None:
    with pytest.raises(ValueError):
        todos_remaining(looping_modes=[])


async def test_todos_remaining_message_lists_open_items() -> None:
    provider = TodoProvider()
    session = AgentSession()
    agent = _FakeHarnessAgent(provider)
    await _save_todos(
        provider,
        session,
        [
            TodoItem(id=1, title="first", is_complete=False),
            TodoItem(id=2, title="second", is_complete=True),
            TodoItem(id=3, title="third", is_complete=False),
        ],
    )

    message = await todos_remaining_message(session=session, agent=agent)
    assert message is not None
    assert "2 open todo item(s)" in message
    assert "- first" in message
    assert "- third" in message
    assert "second" not in message


async def test_todos_remaining_message_returns_none_when_unavailable() -> None:
    provider = TodoProvider()
    session = AgentSession()
    agent = _FakeHarnessAgent(provider)

    # No session / agent.
    assert await todos_remaining_message(session=None, agent=agent) is None
    assert await todos_remaining_message(session=session, agent=None) is None
    # Agent without a TodoProvider.
    assert await todos_remaining_message(session=session, agent=_FakeHarnessAgent()) is None
    # All todos complete -> nothing to remind about.
    await _save_todos(provider, session, [TodoItem(id=1, title="done", is_complete=True)])
    assert await todos_remaining_message(session=session, agent=agent) is None


# region streaming behavior


async def test_streaming_reyields_updates_and_final_is_last_iteration() -> None:
    client = RecordingChatClient(texts=["first", "second"])

    def should_continue(*, iteration: int, **kwargs: Any) -> bool:
        return iteration < 2

    agent = Agent(client=client, middleware=[AgentLoopMiddleware(should_continue=should_continue)])

    stream = agent.run("go", stream=True)
    updates = [update async for update in stream]
    final = await stream.get_final_response()

    texts = "".join(u.text for u in updates if u.text)
    assert "first" in texts
    assert "second" in texts
    # Final response reflects the last iteration only.
    assert "second" in final.text
    assert "first" not in final.text
    assert client.call_count == 2


async def test_streaming_keeps_earlier_iteration_usage_when_snapshots_replace() -> None:
    client = RecordingChatClient(texts=["first", "second"], replace_usage=True)
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, max_iterations=2)])

    stream = agent.run("go", stream=True)
    updates = [update async for update in stream]
    final = await stream.get_final_response()

    usage = [(c.merge_mode, c.usage_details) for u in updates for c in u.contents if c.type == "usage"]
    assert usage == [
        ("replace", {"input_token_count": 10, "output_token_count": 1}),
        ("replace", {"input_token_count": 30, "output_token_count": 3}),
    ]
    assert AgentResponse.from_updates(updates).usage_details == {"input_token_count": 30, "output_token_count": 3}
    # The finalized response is still the last iteration's own response.
    assert final.usage_details == {"input_token_count": 20, "output_token_count": 2}


async def test_streaming_injects_nudge_messages_as_user_updates() -> None:
    client = RecordingChatClient(texts=["first", "second"])
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, max_iterations=2)])

    stream = agent.run("go", stream=True)
    updates = [update async for update in stream]
    await stream.get_final_response()

    # The nudge that drives the second iteration is surfaced as a user update in the stream.
    user_texts = [u.text for u in updates if u.role == "user"]
    assert any(DEFAULT_NEXT_MESSAGE in text for text in user_texts)


async def test_non_streaming_marks_loop_injected_messages() -> None:
    client = RecordingChatClient(texts=["first answer", "second answer"])
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=2, inject_progress=False)],
    )

    response = await agent.run("start")

    assert isinstance(response, AgentResponse)
    injected = [m for m in response.messages if m.role == "user"]
    assert len(injected) == 1
    properties = injected[0].additional_properties or {}
    assert properties[LOOP_INJECTED_MESSAGE_PROPERTY] is True


async def test_streaming_marks_loop_injected_updates() -> None:
    client = RecordingChatClient(texts=["first", "second"])
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, max_iterations=2)])

    stream = agent.run("go", stream=True)
    updates = [update async for update in stream]
    await stream.get_final_response()

    user_updates = [u for u in updates if u.role == "user"]
    assert user_updates
    assert all((u.additional_properties or {})[LOOP_INJECTED_MESSAGE_PROPERTY] is True for u in user_updates)


async def test_streaming_stops_at_max_iterations() -> None:
    client = RecordingChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, max_iterations=2)])

    stream = agent.run("go", stream=True)
    _ = [update async for update in stream]
    await stream.get_final_response()

    assert client.call_count == 2


async def test_streaming_should_continue_marker_stops_and_injects_progress() -> None:
    client = RecordingChatClient(texts=["progress made", "all <promise>COMPLETE</promise>"])

    def should_continue(*, last_result: AgentResponse, **kwargs: Any) -> bool:
        return "<promise>COMPLETE</promise>" not in last_result.text

    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(should_continue, max_iterations=10)],
    )

    stream = agent.run("go", stream=True)
    _ = [update async for update in stream]
    await stream.get_final_response()

    # Loop stops once the marker appears (second iteration), not at max_iterations.
    assert client.call_count == 2
    # The first iteration's feedback was injected into the second iteration's input.
    assert any("progress made" in text for text in client.received_messages[1])


async def test_streaming_middleware_termination_stops_cleanly() -> None:
    client = RecordingChatClient(texts=["only"])

    class TerminateOnSecond(AgentMiddleware):
        def __init__(self) -> None:
            self.calls = 0

        async def process(self, context: AgentContext, call_next: Any) -> None:
            self.calls += 1
            if self.calls >= 2:
                raise MiddlewareTermination
            await call_next()

    terminator = TerminateOnSecond()
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=5), terminator],
    )

    stream = agent.run("go", stream=True)
    updates = [update async for update in stream]
    final = await stream.get_final_response()

    # First iteration completed; the second was terminated before producing output.
    assert client.call_count == 1
    assert terminator.calls == 2
    assert "only" in final.text
    assert any("only" in (u.text or "") for u in updates)


# region approval escape hatch


def _approval_request_content() -> Content:
    """Build a pending tool-approval request content (as a downstream approval middleware would)."""
    return Content.from_function_approval_request(
        id="call-1",
        function_call=Content.from_function_call(call_id="call-1", name="write_file"),
    )


class _ApprovalChatClient(BaseChatClient[ChatOptions[None]]):
    """A minimal client that returns a pending approval request on its first call, text thereafter."""

    def __init__(self) -> None:
        super().__init__()
        self.call_count = 0

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool = False,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        first = self.call_count == 0
        contents: list[Any] = [_approval_request_content()] if first else [Content.from_text("done")]
        if stream:

            async def _gen() -> AsyncIterable[ChatResponseUpdate]:
                self.call_count += 1
                yield ChatResponseUpdate(contents=contents, role="assistant", finish_reason="stop")

            return ResponseStream(_gen(), finalizer=lambda updates: ChatResponse.from_updates(updates))

        async def _get() -> ChatResponse:
            self.call_count += 1
            return ChatResponse(messages=Message(role="assistant", contents=contents))

        return _get()


def test_has_pending_approval_request_detects_request() -> None:
    response = AgentResponse(messages=[Message(role="assistant", contents=[_approval_request_content()])])
    assert AgentLoopMiddleware._has_pending_approval_request(response) is True


def test_has_pending_approval_request_false_for_plain_response() -> None:
    response = AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
    assert AgentLoopMiddleware._has_pending_approval_request(response) is False
    assert AgentLoopMiddleware._has_pending_approval_request(None) is False


async def test_non_streaming_escape_hatch_stops_on_pending_approval() -> None:
    client = _ApprovalChatClient()
    calls: list[int] = []

    def should_continue(*, iteration: int, **kwargs: Any) -> bool:
        calls.append(iteration)
        return True

    agent = Agent(client=client, middleware=[AgentLoopMiddleware(should_continue, max_iterations=5)])

    response = await agent.run("write a file")

    # The loop stops after the first iteration because it carries a pending approval request,
    # before should_continue is evaluated and without injecting next_message.
    assert client.call_count == 1
    assert calls == []
    assert AgentLoopMiddleware._has_pending_approval_request(response) is True


async def test_streaming_escape_hatch_stops_on_pending_approval() -> None:
    client = _ApprovalChatClient()
    calls: list[int] = []

    def should_continue(*, iteration: int, **kwargs: Any) -> bool:
        calls.append(iteration)
        return True

    agent = Agent(client=client, middleware=[AgentLoopMiddleware(should_continue, max_iterations=5)])

    stream = agent.run("write a file", stream=True)
    _ = [update async for update in stream]
    final = await stream.get_final_response()

    assert client.call_count == 1
    assert calls == []
    assert AgentLoopMiddleware._has_pending_approval_request(final) is True


# region outer loop budget


@pytest.mark.parametrize(
    "settings",
    [
        {"max_tokens": -1},
        {"current_tokens": True},
        {"max_duration": float("inf")},
        {"max_cost": 1.0},
        {"current_cost": float("nan")},
        {"costs_per_million": {"input_token_count": 1}},
        {"costs_per_million": {"default": 1, "typo": 2}},
        {"costs_per_million": {"default": -1}},
        {"costs_per_million": {"default": 0}, "cost_for_usage": lambda _: 0},
    ],
)
def test_loop_budget_rejects_invalid_configuration(settings: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        AgentBudget(**settings)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("seeded_budget", "reason"),
    [
        ({"max_tokens": 10, "current_tokens": 10}, "token_budget_exceeded"),
        ({"max_cost": 2.0, "current_cost": 2.0, "costs_per_million": {"default": 1}}, "cost_budget_exceeded"),
        ({"max_duration": 0, "max_tokens": 0}, "time_budget_exceeded"),
    ],
)
async def test_loop_budget_exhausted_seed_skips_dispatch(
    stream: bool, seeded_budget: dict[str, Any], reason: str
) -> None:
    client = RecordingChatClient()
    provider = _TurnScopedRecordingProvider()
    agent = Agent(client=client, context_providers=[provider])
    budget = AgentBudget(**seeded_budget)
    middleware = [AgentLoopMiddleware(always_continue, budget=budget)]

    if stream:
        response_stream = agent.run("start", stream=True, middleware=middleware)
        assert [update async for update in response_stream] == []
        result = await response_stream.get_final_response()
    else:
        result = await agent.run("start", middleware=middleware)

    assert client.received_messages == []
    assert provider.after_calls == 0
    assert result.messages == []
    assert result.usage_details is None
    assert result.additional_properties["loop_exit_reason"] == reason
    assert result.additional_properties["loop_budget"]["current_tokens"] == budget.current_tokens
    assert result.additional_properties["loop_budget"]["current_cost"] == budget.current_cost
    assert result.additional_properties["loop_budget"]["run_tokens"] == 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("return_final_only", [False, True])
async def test_loop_budget_counts_final_iterations_once_and_supports_reseeding(
    stream: bool, return_final_only: bool
) -> None:
    client = MockBaseChatClient[ChatOptions[None]]()
    usage: UsageDetails = {
        "input_token_count": 100,
        "output_token_count": 20,
        "cache_read_input_token_count": 40,
        "cache_creation_input_token_count": 10,
        "reasoning_output_token_count": 5,
    }
    rates = {"default": 10.0, "output_token_count": 50.0, "cache_read_input_token_count": 1.0}
    expected_cost = (50 * 10 + 15 * 50 + 40 + 10 * 10 + 5 * 10) / 1_000_000
    first_budget = AgentBudget(max_tokens=250, current_tokens=10, current_cost=1, costs_per_million=rates)
    rates["default"] = 100.0  # The first budget owns its own copy.
    agent = Agent(client=client)
    budget = first_budget

    for rounds in (2, 1):
        client.run_responses = [
            ChatResponse(
                messages=Message("assistant", [f"pass {index}"]), model=f"deployment-{index}", usage_details=usage
            )
            for index in range(rounds)
        ]
        client.streaming_responses = [
            [
                ChatResponseUpdate(
                    contents=[Content.from_text(f"pass {index}"), Content.from_usage({"input_token_count": 1})],
                    model=f"deployment-{index}",
                ),
                ChatResponseUpdate(contents=[Content.from_usage(usage, merge_mode="replace")]),
            ]
            for index in range(rounds)
        ]
        middleware = [AgentLoopMiddleware(always_continue, return_final_only=return_final_only, budget=budget)]
        if stream:
            response_stream = agent.run("start", stream=True, middleware=middleware)
            result = await response_stream.get_final_response()
        else:
            result = await agent.run("start", middleware=middleware)

        assert result.model == f"deployment-{rounds - 1}"
        assert result.usage_details is not None
        assert result.usage_details["input_token_count"] == (100 if stream or return_final_only else 100 * rounds)
        report = result.additional_properties["loop_budget"]
        assert report["current_tokens"] == budget.current_tokens
        assert report["current_cost"] == budget.current_cost
        assert report["run_tokens"] == 120 * rounds
        assert report["run_cost"] == pytest.approx(rounds * expected_cost)
        assert result.additional_properties["loop_exit_reason"] == "token_budget_exceeded"
        budget = AgentBudget(
            max_tokens=370,
            current_tokens=report["current_tokens"] + report["run_tokens"],
            current_cost=report["current_cost"] + report["run_cost"],
            costs_per_million=first_budget.costs_per_million,
        )
    assert client.call_count == 3


@pytest.mark.parametrize("stream", [False, True])
async def test_loop_budget_prices_iteration_models_and_skips_judge_at_limit(stream: bool) -> None:
    client = MockBaseChatClient[ChatOptions[None]]()
    for model in ("cheap", "expensive"):
        response = ChatResponse(
            messages=Message("assistant", ["pass"]), model=model, usage_details={"total_token_count": 1}
        )
        client.run_responses.append(response)
        client.streaming_responses.append(response.to_updates())
    judge = RecordingChatClient(texts=["VERDICT: MORE"])
    priced_models: list[str] = []

    def price(response: AgentResponse) -> float:
        assert response.model is not None
        assert response.usage_details == {"total_token_count": 1}
        priced_models.append(response.model)
        return 0.25 if response.model == "cheap" else 0.75

    budget = AgentBudget(max_cost=1.0, cost_for_usage=price)
    loop = AgentLoopMiddleware.with_judge(judge, max_iterations=2, budget=budget)
    agent = Agent(client=client, middleware=[loop])
    result = await (agent.run("start", stream=True).get_final_response() if stream else agent.run("start"))

    assert priced_models == ["cheap", "expensive"]
    assert judge.call_count == 1
    assert result.additional_properties["loop_exit_reason"] == "cost_budget_exceeded"
    assert result.additional_properties["loop_budget"]["run_cost"] == 1.0


@pytest.mark.parametrize("stream", [False, True])
async def test_loop_budget_does_not_infer_a_missing_model(stream: bool) -> None:
    client = RecordingChatClient()
    calls: list[str | None] = []

    def price(response: AgentResponse) -> float:
        calls.append(response.model)
        return 0.125

    agent = Agent(
        client=client,
        middleware=[
            AgentLoopMiddleware(
                always_continue,
                max_iterations=1,
                budget=AgentBudget(
                    cost_for_usage=price,
                ),
            )
        ],
    )
    result = await (agent.run("start", stream=True).get_final_response() if stream else agent.run("start"))
    assert calls == [None]
    assert result.additional_properties["loop_budget"]["run_tokens"] is None
    assert result.additional_properties["loop_budget"]["run_cost"] == 0.125


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("usage", "settings", "error", "match"),
    [
        ({"total_token_count": None}, {"max_tokens": 10}, AgentInvalidResponseException, "max_tokens"),
        ({}, {"max_tokens": 10}, AgentInvalidResponseException, "max_tokens"),
        (
            {"total_token_count": 20},
            {"max_cost": 1.0, "costs_per_million": {"default": 1}},
            AgentInvalidResponseException,
            "max_cost",
        ),
        (
            {"input_token_count": 1, "output_token_count": 2, "cache_read_input_token_count": 2},
            {"costs_per_million": {"default": 1}},
            AgentInvalidResponseException,
            "subsets",
        ),
        (
            {"total_token_count": 1},
            {"cost_for_usage": lambda _: float("nan")},
            ValueError,
            "cost_for_usage result",
        ),
    ],
)
async def test_loop_budget_rejects_unusable_metering(
    stream: bool, usage: UsageDetails, settings: dict[str, Any], error: type[Exception], match: str
) -> None:
    client = MockBaseChatClient[ChatOptions[None]](function_invocation_configuration={"enabled": False})
    response = ChatResponse(messages=Message("assistant", ["pass"]), usage_details=usage)
    client.run_responses.append(response)
    client.streaming_responses.append(response.to_updates())
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, budget=AgentBudget(**settings))])

    if stream:
        response_stream = agent.run("start", stream=True)
        with pytest.raises(error, match=match) as raised:
            await response_stream.get_final_response()
        with pytest.raises(error, match=match) as repeated:
            await response_stream.get_final_response()
        assert repeated.value is raised.value
    else:
        with pytest.raises(error, match=match):
            await agent.run("start")

    assert client.call_count == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("inject_status", [False, True])
async def test_loop_budget_optionally_adds_meter_status_to_next_iteration(stream: bool, inject_status: bool) -> None:
    inputs: list[list[str]] = []

    class CaptureInputs(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            inputs.append([message.text for message in context.messages if message.role == "user"])
            await call_next()

    client = MockBaseChatClient[ChatOptions[None]](function_invocation_configuration={"enabled": False})
    for text in ("first", "second"):
        response = ChatResponse(
            messages=Message("assistant", [text]),
            usage_details={"input_token_count": 10, "output_token_count": 10},
        )
        client.run_responses.append(response)
        client.streaming_responses.append(response.to_updates())
    budget = AgentBudget(
        max_tokens=60,
        max_cost=1,
        current_tokens=5,
        current_cost=0.1,
        costs_per_million={"default": 1_000},
        inject_status_message=inject_status,
    )
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, budget=budget, max_iterations=2), CaptureInputs()],
    )
    result = await agent.run("start", stream=True).get_final_response() if stream else await agent.run("start")

    assert inputs[0] == ["start"]
    status_messages = [text for text in inputs[1] if text.startswith("Loop budget:")]
    if inject_status:
        assert len(status_messages) == 1
        assert status_messages[0].startswith("Loop budget: tokens 25 / 60; estimated cost 0.12 / 1;")
    else:
        assert status_messages == []
    assert result.additional_properties["loop_budget"]["run_tokens"] == 40
    assert result.additional_properties["loop_budget"]["run_cost"] == pytest.approx(0.04)


@pytest.mark.parametrize("stream", [False, True])
async def test_loop_budget_preserves_completed_approval_without_required_usage(stream: bool) -> None:
    client = _ApprovalChatClient()
    judge = RecordingChatClient()
    agent = Agent(
        client=client,
        middleware=[
            AgentLoopMiddleware.with_judge(judge, max_iterations=1, budget=AgentBudget(max_tokens=1, max_duration=5))
        ],
    )
    if stream:
        response_stream = agent.run("approve this", stream=True)
        updates = [update async for update in response_stream]
        assert [content.id for update in updates for content in update.user_input_requests] == ["call-1"]
        result = await response_stream.get_final_response()
    else:
        result = await agent.run("approve this")
    assert [content.id for content in result.user_input_requests] == ["call-1"]
    assert client.call_count == 1
    assert judge.call_count == 0
    assert result.additional_properties["loop_budget"]["run_tokens"] is None
    assert "loop_exit_reason" not in result.additional_properties


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("use_callback", [False, True])
async def test_loop_budget_keeps_measured_spend_before_unmetered_approval(stream: bool, use_callback: bool) -> None:
    client = MockBaseChatClient[ChatOptions[None]](function_invocation_configuration={"enabled": False})
    responses = [
        ChatResponse(
            messages=Message("assistant", ["first iteration"]),
            usage_details={"input_token_count": 2, "output_token_count": 1},
        ),
        ChatResponse(messages=Message("assistant", [_approval_request_content()])),
    ]
    client.run_responses.extend(responses)
    client.streaming_responses.extend(response.to_updates() for response in responses)

    def price(response: AgentResponse) -> float:
        assert response.usage_details is not None
        inputs = response.usage_details["input_token_count"]
        assert inputs is not None
        return inputs / 2

    budget = AgentBudget(
        max_tokens=10,
        max_cost=2,
        costs_per_million=None if use_callback else {"default": 1_000_000 / 3},
        cost_for_usage=price if use_callback else None,
    )
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(always_continue, budget=budget)])

    result = await agent.run("start", stream=True).get_final_response() if stream else await agent.run("start")

    assert [content.id for content in result.user_input_requests] == ["call-1"]
    assert client.call_count == 2
    snapshot = result.additional_properties["loop_budget"]
    assert snapshot["run_tokens"] is None
    assert snapshot["run_cost"] is None
    assert snapshot["known_run_tokens"] == 3
    assert snapshot["known_run_cost"] == pytest.approx(1.0)


async def test_streaming_loop_budget_releases_only_finalized_approval() -> None:
    client = MockBaseChatClient[ChatOptions[None]](function_invocation_configuration={"enabled": False})
    original = _approval_request_content()
    revised = Content.from_function_approval_request(
        id="call-1",
        function_call=Content.from_function_call(call_id="call-1", name="write_file", arguments={"path": "revised"}),
    )
    client.streaming_responses.append([
        ChatResponseUpdate(role="assistant", message_id="approval", contents=[original]),
        ChatResponseUpdate(role="assistant", message_id="approval", contents=[revised], merge_mode="replace"),
    ])
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, budget=AgentBudget(max_duration=5))],
    )

    response_stream = agent.run("start", stream=True)
    requests = [request async for update in response_stream for request in update.user_input_requests]
    result = await response_stream.get_final_response()

    assert [request.to_dict() for request in requests] == [revised.to_dict()]
    assert requests == result.user_input_requests


async def test_streaming_loop_budget_uses_explicit_finalized_zero_over_missing_stream_usage() -> None:
    class ExplicitZero(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            async def updates() -> AsyncIterable[AgentResponseUpdate]:
                yield AgentResponseUpdate(contents=[Content.from_usage({"total_token_count": None})])

            context.result = ResponseStream(
                updates(), finalizer=lambda _: AgentResponse(usage_details={"total_token_count": 0})
            )

    agent = Agent(
        client=RecordingChatClient(),
        middleware=[
            AgentLoopMiddleware(always_continue, max_iterations=1, budget=AgentBudget(max_tokens=10)),
            ExplicitZero(),
        ],
    )
    result = await agent.run("start", stream=True).get_final_response()

    assert result.additional_properties["loop_budget"]["run_tokens"] == 0
    assert result.additional_properties["loop_exit_reason"] == "iteration_cap_reached"


@pytest.mark.parametrize("stream", [False, True])
async def test_loop_budget_preserves_completed_session_when_deadline_expires_between_iterations(stream: bool) -> None:
    client = RecordingChatClient(service_mode=True)
    provider = _TurnScopedRecordingProvider()

    async def next_message(**_: object) -> str:
        await asyncio.sleep(0.25)
        return "never dispatched"

    agent = Agent(
        client=client,
        context_providers=[provider],
        middleware=[
            AgentLoopMiddleware(
                always_continue, next_message=next_message, fresh_context=True, budget=AgentBudget(max_duration=0.2)
            )
        ],
    )
    session = agent.create_session()
    if stream:
        response_stream = agent.run("start", session=session, stream=True)
        updates = [update async for update in response_stream]
        assert all(update.role != "user" for update in updates)
        result = await response_stream.get_final_response()
    else:
        result = await agent.run("start", session=session)

    assert "never dispatched" not in result.text
    assert client.call_count == 1
    assert session.service_session_id == "conv-1"
    assert provider.after_calls == 1
    assert result.additional_properties["loop_exit_reason"] == "time_budget_exceeded"


async def test_streaming_loop_budget_starts_on_first_consumption() -> None:
    agent = Agent(
        client=RecordingChatClient(texts=["completed"]),
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=1, budget=AgentBudget(max_duration=0.2))],
    )
    response_stream = await agent.run("start", stream=True)
    await asyncio.sleep(0.25)
    result = await response_stream.get_final_response()

    assert result.text == "completed"
    assert result.additional_properties["loop_exit_reason"] == "iteration_cap_reached"


async def test_non_streaming_loop_budget_finishes_inflight_iteration_before_stopping() -> None:
    client = MockBaseChatClient[ChatOptions[None]]()
    client.run_responses.append(
        ChatResponse(messages=Message("assistant", ["completed"]), usage_details={"total_token_count": 50})
    )
    judge = RecordingChatClient()

    class SlowAgentMiddleware(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await asyncio.sleep(0.15)
            await call_next()

    budget = AgentBudget(max_tokens=1, max_duration=0.1, max_cost=0.25, cost_for_usage=lambda _: 0.25)
    agent = Agent(
        client=client, middleware=[AgentLoopMiddleware.with_judge(judge, budget=budget), SlowAgentMiddleware()]
    )
    result = await agent.run("start")

    assert client.call_count == 1
    assert judge.call_count == 0
    assert result.text == "completed"
    assert result.additional_properties["loop_exit_reason"] == "time_budget_exceeded"
    assert result.additional_properties["loop_budget"]["run_tokens"] == 50


@pytest.mark.parametrize("stall", ["read", "finalizer", "consumer"])
async def test_streaming_loop_budget_aborts_without_releasing_partial_approval(stall: str) -> None:
    cleanup_calls = 0
    finalizations = 0
    pricing_calls: list[UsageDetails | None] = []
    blocker = asyncio.Event()
    provider = _TurnScopedRecordingProvider()

    class SlowClient(RecordingChatClient):
        def _stream(
            self, messages: Sequence[Message], conversation_id: str | None = None
        ) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _gen() -> AsyncIterable[ChatResponseUpdate]:
                self.call_count += 1
                yield ChatResponseUpdate(
                    contents=[Content.from_text("started"), Content.from_usage({"total_token_count": 2})]
                )
                if self.call_count == 1:
                    return
                yield ChatResponseUpdate(contents=[Content.from_usage({"total_token_count": 6}, merge_mode="replace")])
                yield ChatResponseUpdate(
                    response_id="consumer-stall" if stall == "consumer" else None,
                    contents=[Content.from_usage({"total_token_count": 1})],
                )
                yield ChatResponseUpdate(contents=[_approval_request_content()])
                if stall == "read":
                    await blocker.wait()

            async def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                nonlocal finalizations
                if self.call_count == 2 and stall == "finalizer":
                    await blocker.wait()
                finalizations += 1
                return ChatResponse.from_updates(updates)

            async def _cleanup() -> None:
                nonlocal cleanup_calls
                cleanup_calls += 1
                if stall == "consumer" and response._stream_error is None:  # pyright: ignore[reportPrivateUsage]
                    await response.get_final_response()

            response: ResponseStream[ChatResponseUpdate, ChatResponse] = ResponseStream(
                _gen(), finalizer=_finalize, cleanup_hooks=[_cleanup]
            )
            return response

    def price(response: AgentResponse) -> float:
        pricing_calls.append(response.usage_details)
        return 0.25

    duration = 0.3
    client = SlowClient()
    loop = AgentLoopMiddleware(always_continue, budget=AgentBudget(max_duration=duration, cost_for_usage=price))
    agent = Agent(
        client=client,
        context_providers=[provider],
        middleware=[loop],
    )
    response_stream = agent.run("start", stream=True)
    seen_requests = []
    with pytest.raises(AgentLoopBudgetTimeoutError) as raised:
        async for update in response_stream:
            seen_requests.extend(update.user_input_requests)
            if stall == "consumer" and update.response_id == "consumer-stall":
                await asyncio.sleep(duration + 0.05)

    assert isinstance(raised.value, TimeoutError)
    assert raised.value.loop_exit_reason == "time_budget_exceeded"
    assert raised.value.loop_budget["run_tokens"] == 2
    assert raised.value.loop_budget["run_cost"] == 0.25
    assert raised.value.loop_budget["interrupted_tokens"] == 7
    assert pricing_calls == [{"total_token_count": 2}]
    assert seen_requests == []
    assert cleanup_calls == 2
    assert finalizations == 1
    assert provider.after_calls == 0
    with pytest.raises(AgentLoopBudgetTimeoutError) as repeated:
        await response_stream.get_final_response()
    assert repeated.value is raised.value


@pytest.mark.parametrize("stream", [False, True])
async def test_loop_budget_keeps_unreported_counts_unknown_across_function_rounds(stream: bool) -> None:
    @tool(approval_mode="never_require")
    def lookup() -> str:
        """Return a fixed value."""
        return "value"

    def round_usage(inputs: int | None, outputs: int | None) -> UsageDetails:
        return {"input_token_count": inputs, "output_token_count": outputs, "total_token_count": None}

    def responses(first: UsageDetails, final: UsageDetails) -> list[ChatResponse]:
        call = Content.from_function_call(call_id="call-1", name="lookup", arguments="{}")
        return [
            ChatResponse(messages=Message("assistant", [call]), usage_details=first),
            ChatResponse(messages=Message("assistant", ["done"]), usage_details=final),
        ]

    async def run(first: UsageDetails, final: UsageDetails) -> AgentResponse:
        client = MockBaseChatClient[ChatOptions[None]]()
        client.run_responses.extend(responses(first, final))
        client.streaming_responses.extend(response.to_updates() for response in responses(first, final))
        budget = AgentBudget(max_tokens=1_000)
        agent = Agent(
            client=client,
            tools=[lookup],
            middleware=[AgentLoopMiddleware(always_continue, budget=budget, max_iterations=1)],
        )
        if stream:
            return await agent.run("start", stream=True).get_final_response()
        return await agent.run("start")

    # Unreported totals must not count as zero; input plus output is used instead.
    result = await run(round_usage(100, 20), round_usage(10, 5))
    assert result.additional_properties["loop_budget"]["run_tokens"] == 135

    # Rounds that report no counts cannot be metered, even after aggregation turns them into zeros.
    with pytest.raises(AgentInvalidResponseException, match="Cannot evaluate max_tokens"):
        await run(round_usage(None, None), round_usage(None, None))


async def test_streaming_loop_budget_timeout_reaches_provider_through_function_invocation() -> None:
    cleanup_errors: list[BaseException | None] = []
    finalizations = 0
    blocker = asyncio.Event()

    class SlowFunctionClient(MockBaseChatClient[ChatOptions[None]]):
        def _get_streaming_response(self, **kwargs: Any) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _gen() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(contents=[Content.from_text("started")])
                await blocker.wait()

            def _finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                nonlocal finalizations
                finalizations += 1
                return ChatResponse.from_updates(updates)

            async def _cleanup() -> None:
                cleanup_errors.append(response._stream_error)  # pyright: ignore[reportPrivateUsage]

            response: ResponseStream[ChatResponseUpdate, ChatResponse] = ResponseStream(
                _gen(), finalizer=_finalize, cleanup_hooks=[_cleanup]
            )
            return response

    duration = 0.2
    loop = AgentLoopMiddleware(always_continue, budget=AgentBudget(max_duration=duration))
    agent = Agent(client=SlowFunctionClient(), middleware=[loop])
    response_stream = agent.run("start", stream=True)
    with pytest.raises(AgentLoopBudgetTimeoutError):
        async for _ in response_stream:
            # Pause the consumer so the deadline is detected while the provider stream is suspended.
            await asyncio.sleep(duration + 0.05)

    assert len(cleanup_errors) == 1
    assert cleanup_errors[0] is not None
    assert finalizations == 0


async def test_streaming_loop_budget_closes_stream_installed_during_timed_out_setup() -> None:
    cleanup_calls = 0
    blocker = asyncio.Event()

    class SlowSetup(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()
            assert isinstance(context.result, ResponseStream)
            resolved = context.result

            def cleanup() -> None:
                nonlocal cleanup_calls
                cleanup_calls += 1

            async def resolve() -> ResponseStream[AgentResponseUpdate, AgentResponse]:
                return resolved.with_cleanup_hook(cleanup)

            context.result = ResponseStream.from_awaitable(resolve())
            await context.result
            await blocker.wait()

    agent = Agent(
        client=RecordingChatClient(),
        middleware=[AgentLoopMiddleware(always_continue, budget=AgentBudget(max_duration=0.2)), SlowSetup()],
    )
    with pytest.raises(AgentLoopBudgetTimeoutError) as raised:
        await agent.run("start", stream=True).get_final_response()
    assert cleanup_calls == 1
    assert raised.value.loop_budget["run_tokens"] == 0
    assert raised.value.loop_budget["interrupted_tokens"] is None


async def test_streaming_loop_budget_cancellation_during_timeout_cleanup_keeps_failed_readback() -> None:
    cleanup_started = asyncio.Event()
    blocker = asyncio.Event()

    class BlockCleanup(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            async def cleanup() -> None:
                cleanup_started.set()
                await blocker.wait()

            await call_next()
            assert isinstance(context.result, ResponseStream)
            context.result.with_cleanup_hook(cleanup)

    duration = 0.2
    agent = Agent(
        client=RecordingChatClient(texts=["partial"]),
        middleware=[AgentLoopMiddleware(always_continue, budget=AgentBudget(max_duration=duration)), BlockCleanup()],
    )
    response_stream = agent.run("start", stream=True)

    async def consume() -> None:
        assert (await anext(response_stream)).text == "partial"
        # Windows timers can wake up to one clock tick early, so sleep clearly past the deadline.
        await asyncio.sleep(duration + 0.1)
        await anext(response_stream)

    pending = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=5)
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    with pytest.raises(AgentLoopBudgetTimeoutError):
        await response_stream.get_final_response()


@pytest.mark.parametrize("external_cancel", [False, True])
async def test_streaming_loop_budget_preserves_unrelated_timeout_and_cancellation(external_cancel: bool) -> None:
    ready = asyncio.Event()
    closed = asyncio.Event()
    blocker = asyncio.Event()
    upstream_error = TimeoutError("provider timeout")

    class FailingClient(RecordingChatClient):
        def _stream(
            self, messages: Sequence[Message], conversation_id: str | None = None
        ) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _gen() -> AsyncIterable[ChatResponseUpdate]:
                try:
                    yield ChatResponseUpdate(contents=[Content.from_text("started")])
                    ready.set()
                    if external_cancel:
                        await blocker.wait()
                    raise upstream_error
                finally:
                    closed.set()

            return ResponseStream(_gen(), finalizer=ChatResponse.from_updates)

    agent = Agent(
        client=FailingClient(),
        middleware=[AgentLoopMiddleware(always_continue, budget=AgentBudget(max_duration=10))],
    )
    task = asyncio.create_task(agent.run("start", stream=True).get_final_response())
    await ready.wait()
    if external_cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(TimeoutError) as raised:
            await task
        assert raised.value is upstream_error
    assert closed.is_set()


@pytest.mark.parametrize("stream", [False, True])
async def test_loop_budget_does_not_count_child_usage_from_custom_tool(stream: bool) -> None:
    parent_client = MockBaseChatClient[ChatOptions[None]]()
    child_client = MockBaseChatClient[ChatOptions[None]]()
    child = Agent(client=child_client)
    child_client.run_responses.append(
        ChatResponse(messages=Message("assistant", ["child answer"]), usage_details={"total_token_count": 900})
    )
    child_tokens: list[int | None] = []

    @tool
    async def delegate() -> str:
        """Get a result from the child agent."""
        result = await child.run("subtask")
        assert result.usage_details is not None
        child_tokens.append(result.usage_details["total_token_count"])
        return result.text

    for contents in ([Content.from_function_call(call_id="call-child", name="delegate")], ["parent answer"]):
        response = ChatResponse(messages=Message("assistant", contents), usage_details={"total_token_count": 5})
        parent_client.run_responses.append(response)
        parent_client.streaming_responses.append(response.to_updates())
    agent = Agent(
        client=parent_client,
        tools=[delegate],
        middleware=[AgentLoopMiddleware(always_continue, budget=AgentBudget(max_tokens=10))],
    )
    result = await (agent.run("start", stream=True).get_final_response() if stream else agent.run("start"))

    assert child_tokens == [900]
    assert parent_client.call_count == 2
    assert result.additional_properties["loop_budget"]["run_tokens"] == 10
    assert result.additional_properties["loop_exit_reason"] == "token_budget_exceeded"


# region turn-scoped after_run providers (#7236)


class _TurnScopedRecordingProvider(ContextProvider):
    after_run_once_per_turn = True

    def __init__(self) -> None:
        super().__init__("turn-scoped-test")
        self.after_calls = 0

    async def after_run(self, *, agent: Any, session: Any, context: Any, state: dict[str, Any]) -> None:
        self.after_calls += 1


class _RunScopedRecordingProvider(ContextProvider):
    def __init__(self) -> None:
        super().__init__("run-scoped-test")
        self.after_calls = 0

    async def after_run(self, *, agent: Any, session: Any, context: Any, state: dict[str, Any]) -> None:
        self.after_calls += 1


class _StrictTransportChatClient(RecordingChatClient):
    def __init__(self) -> None:
        super().__init__()
        self.received_provider_options: list[str] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool = False,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        self._strict_transport(**options)
        return super()._inner_get_response(messages=messages, stream=stream, options=options, **kwargs)

    def _strict_transport(self, *, tool_choice: Any, _provider_option: str) -> None:
        self.received_provider_options.append(_provider_option)


@pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])
async def test_loop_marker_is_not_forwarded_to_provider_transport(stream: bool) -> None:
    client = _StrictTransportChatClient()
    turn_scoped = _TurnScopedRecordingProvider()
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=1)],
        context_providers=[turn_scoped],
    )
    options = {"_provider_option": "kept"}

    if stream:
        response = agent.run(  # type: ignore[call-overload]  # pyrefly: ignore[no-matching-overload]  # ty: ignore[no-matching-overload]
            "start",
            stream=True,
            options=options,  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        )
        _ = [update async for update in response]
        await response.get_final_response()
    else:
        await agent.run(  # type: ignore[call-overload]  # pyrefly: ignore[no-matching-overload]  # ty: ignore[no-matching-overload]
            "start",
            options=options,  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        )

    assert client.received_provider_options == ["kept"]
    assert turn_scoped.after_calls == 1


async def test_turn_scoped_after_run_fires_once_per_loop() -> None:
    client = RecordingChatClient()
    turn_scoped = _TurnScopedRecordingProvider()
    run_scoped = _RunScopedRecordingProvider()
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=3)],
        context_providers=[turn_scoped, run_scoped],
    )

    await agent.run("start")

    assert client.call_count == 3
    assert turn_scoped.after_calls == 1
    assert run_scoped.after_calls == 3


async def test_turn_scoped_after_run_fires_once_per_loop_streaming() -> None:
    client = RecordingChatClient()
    turn_scoped = _TurnScopedRecordingProvider()
    run_scoped = _RunScopedRecordingProvider()
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=3)],
        context_providers=[turn_scoped, run_scoped],
    )

    stream = agent.run("start", stream=True)
    _ = [update async for update in stream]
    await stream.get_final_response()

    assert client.call_count == 3
    assert turn_scoped.after_calls == 1
    assert run_scoped.after_calls == 3


@pytest.mark.parametrize("stop_mode", ["full_consumption", "early_close", "cancellation"])
async def test_streaming_loop_releases_active_inner_stream(stop_mode: str) -> None:
    cleanup_calls = 0
    block_second_update = asyncio.Event()

    class CleanupRecordingClient(RecordingChatClient):
        def _stream(
            self, messages: Sequence[Message], conversation_id: str | None = None
        ) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _gen() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant")
                if stop_mode == "cancellation":
                    await block_second_update.wait()
                yield ChatResponseUpdate(contents=[Content.from_text("second")], role="assistant")

            async def _cleanup() -> None:
                nonlocal cleanup_calls
                cleanup_calls += 1

            return ResponseStream(
                _gen(),
                finalizer=ChatResponse.from_updates,
                cleanup_hooks=[_cleanup],
            )

    agent = Agent(
        client=CleanupRecordingClient(),
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=1)],
    )

    stream = agent.run("start", stream=True)
    if stop_mode == "early_close":
        await anext(stream)
        await stream.close()
    elif stop_mode == "cancellation":
        await anext(stream)
        next_update = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        next_update.cancel()
        with pytest.raises(asyncio.CancelledError):
            await next_update
    else:
        _ = [update async for update in stream]
        await stream.get_final_response()

    assert cleanup_calls == 1


async def test_turn_scoped_after_run_fires_normally_without_loop() -> None:
    client = RecordingChatClient()
    turn_scoped = _TurnScopedRecordingProvider()
    agent = Agent(client=client, context_providers=[turn_scoped])

    await agent.run("start")

    assert turn_scoped.after_calls == 1


class _RaiseOnSecondIterationClient(RecordingChatClient):
    """Succeeds on the first loop iteration and raises on the second.

    By the time the second iteration fails, a prior-iteration final response already
    exists, which is the condition under which a loop could erroneously run the
    turn-scoped ``after_run`` with a stale response.
    """

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool = False,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        if stream:

            async def _gen() -> AsyncIterable[ChatResponseUpdate]:
                self.call_count += 1
                if self.call_count >= 2:
                    raise RuntimeError("boom on iteration 2")
                yield ChatResponseUpdate(contents=[Content.from_text("first")], role="assistant", finish_reason="stop")

            return ResponseStream(_gen(), finalizer=ChatResponse.from_updates)

        async def _get() -> ChatResponse:
            self.call_count += 1
            if self.call_count >= 2:
                raise RuntimeError("boom on iteration 2")
            return ChatResponse(messages=Message(role="assistant", contents=["first"]))

        return _get()


async def test_turn_scoped_after_run_skipped_on_loop_exception_non_streaming() -> None:
    """A loop iteration that raises must not fire turn-scoped after_run (non-streaming).

    Matches the normal (non-loop) run contract, where after_run does not fire when the
    run raises.
    """
    client = _RaiseOnSecondIterationClient()
    turn_scoped = _TurnScopedRecordingProvider()
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=5)],
        context_providers=[turn_scoped],
    )

    with pytest.raises(RuntimeError, match="boom"):
        await agent.run("start")

    assert turn_scoped.after_calls == 0


async def test_turn_scoped_after_run_skipped_on_loop_exception_streaming() -> None:
    """A loop iteration that raises must not fire turn-scoped after_run (streaming).

    Regression: the streaming loop previously fired the turn-scoped after-providers from a
    ``finally`` block, so an exception on a later iteration ran them with the prior
    iteration's stale final response - diverging from both the non-streaming path and the
    normal (non-loop) run contract.
    """
    client = _RaiseOnSecondIterationClient()
    turn_scoped = _TurnScopedRecordingProvider()
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=5)],
        context_providers=[turn_scoped],
    )

    with pytest.raises(RuntimeError, match="boom"):
        stream = agent.run("start", stream=True)
        _ = [update async for update in stream]
        await stream.get_final_response()

    assert turn_scoped.after_calls == 0


async def test_turn_scoped_after_run_skipped_on_streaming_early_close() -> None:
    """Dropping a streaming loop early (GeneratorExit) must not fire turn-scoped after_run."""

    class _TwoUpdatesPerIterationClient(RecordingChatClient):
        def _inner_get_response(
            self,
            *,
            messages: Sequence[Message],
            stream: bool = False,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def _gen() -> AsyncIterable[ChatResponseUpdate]:
                self.call_count += 1
                yield ChatResponseUpdate(contents=[Content.from_text("a")], role="assistant")
                yield ChatResponseUpdate(contents=[Content.from_text("b")], role="assistant", finish_reason="stop")

            return ResponseStream(_gen(), finalizer=ChatResponse.from_updates)

    client = _TwoUpdatesPerIterationClient()
    turn_scoped = _TurnScopedRecordingProvider()
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=5)],
        context_providers=[turn_scoped],
    )

    stream = agent.run("start", stream=True)
    # Pull until iteration 2's client call has started: that guarantees iteration 1 fully
    # finalized (so a prior-iteration final response exists) before we drop the stream.
    pulled = 0
    async for _update in stream:
        pulled += 1
        if client.call_count >= 2:
            break
        if pulled > 100:  # pragma: no cover - safety bound against hanging the test
            pytest.fail("second loop iteration never started")
    assert client.call_count >= 2
    await stream.close()

    assert turn_scoped.after_calls == 0


def test_compaction_provider_defers_to_turn_boundary() -> None:
    from agent_framework._compaction import CompactionProvider

    assert CompactionProvider(after_strategy=None).after_run_once_per_turn is True


class _OptionsRecordingProvider(ContextProvider):
    after_run_once_per_turn = True

    def __init__(self) -> None:
        super().__init__("options-recorder")
        self.seen_options: list[dict[str, Any]] = []

    async def after_run(self, *, agent: Any, session: Any, context: Any, state: dict[str, Any]) -> None:
        self.seen_options.append(dict(context.options))


async def test_turn_scoped_after_run_sees_run_options() -> None:
    client = RecordingChatClient()
    provider = _OptionsRecordingProvider()
    agent = Agent(
        client=client,
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=2)],
        context_providers=[provider],
    )

    await agent.run(  # type: ignore[call-overload]  # pyrefly: ignore[no-matching-overload]  # ty: ignore[no-matching-overload]
        "start",
        options={"custom_flag": "yes"},  # type: ignore[typeddict-unknown-key]  # ty: ignore[unknown-typed-dict-constructor-key]
    )

    assert provider.seen_options == [{"custom_flag": "yes"}]


async def test_nested_agent_run_inside_loop_iteration_is_not_suppressed() -> None:
    inner_provider = _TurnScopedRecordingProvider()
    inner_agent = Agent(client=RecordingChatClient(), context_providers=[inner_provider])

    @tool(name="run_inner", approval_mode="never_require")
    async def run_inner() -> str:
        await inner_agent.run("nested task")
        return "done"

    outer_client = MockBaseChatClient()
    outer_client.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[Content.from_function_call(call_id="c1", name="run_inner", arguments="{}")],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["finished"])),
    ]
    outer = Agent(
        client=outer_client,
        tools=[run_inner],
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=1)],
        context_providers=[_TurnScopedRecordingProvider()],
    )

    await outer.run("start")

    assert inner_provider.after_calls == 1


async def test_nested_same_agent_run_with_separate_session_is_not_suppressed() -> None:
    turn_scoped = _TurnScopedRecordingProvider()
    holder: dict[str, Any] = {}

    @tool(name="run_nested", approval_mode="never_require")
    async def run_nested() -> str:
        # Recursively running the same agent on its own session is a separate
        # turn boundary, so its turn-scoped providers must still fire.
        await holder["agent"].run("nested task", session=AgentSession())
        return "done"

    outer_client = MockBaseChatClient()
    outer_client.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[Content.from_function_call(call_id="c1", name="run_nested", arguments="{}")],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["finished"])),
    ]
    outer = Agent(
        client=outer_client,
        tools=[run_nested],
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=1)],
        context_providers=[turn_scoped],
    )
    holder["agent"] = outer

    await outer.run("start", session=AgentSession())

    # once for the loop's turn boundary, once for the nested run's own turn
    assert turn_scoped.after_calls == 2


async def test_concurrent_same_agent_run_during_stream_pause_is_not_suppressed() -> None:
    turn_scoped = _TurnScopedRecordingProvider()
    agent = Agent(
        client=RecordingChatClient(),
        middleware=[AgentLoopMiddleware(always_continue, max_iterations=1)],
        context_providers=[turn_scoped],
    )

    stream = agent.run("start", stream=True)
    first = True
    async for _update in stream:
        if first:
            first = False
            # a run started by the caller while the outer stream is paused is
            # its own turn, not a loop iteration
            await agent.run("concurrent turn", session=AgentSession())
    await stream.get_final_response()

    # once for the loop boundary, once for the concurrent run's own boundary
    assert turn_scoped.after_calls == 2


# --- Framework stop-reason tests ---

LOOP_EXIT_REASON_KEY = "loop_exit_reason"


async def test_loop_sets_iteration_cap_reason_in_additional_properties() -> None:
    client = RecordingChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(lambda **_: True, max_iterations=2)])

    response = await agent.run("task")

    assert client.call_count == 2
    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "iteration_cap_reached"


async def test_loop_sets_iteration_cap_reason_streaming() -> None:
    client = RecordingChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(lambda **_: True, max_iterations=2)])

    stream = agent.run("task", stream=True)
    async for _ in stream:
        pass
    response = await stream.get_final_response()

    assert client.call_count == 2
    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "iteration_cap_reached"


class StaleExitReasonChatClient(RecordingChatClient):
    """Stamps a stale ``loop_exit_reason`` on every response, emulating an inner provider or nested loop."""

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool = False,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        inner = super()._inner_get_response(messages=messages, stream=stream, options=options, **kwargs)
        if isinstance(inner, ResponseStream):

            async def _gen() -> AsyncIterable[ChatResponseUpdate]:
                async for update in inner:
                    update.additional_properties = {LOOP_EXIT_REASON_KEY: "stale_reason"}
                    yield update

            return ResponseStream(_gen(), finalizer=ChatResponse.from_updates)

        async def _get() -> ChatResponse:
            response = await inner
            response.additional_properties = {LOOP_EXIT_REASON_KEY: "stale_reason"}
            return response

        return _get()


async def test_loop_cap_overwrites_pre_existing_exit_reason() -> None:
    client = StaleExitReasonChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(lambda **_: True, max_iterations=2)])

    response = await agent.run("task")

    assert client.call_count == 2
    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "iteration_cap_reached"


async def test_loop_cap_overwrites_pre_existing_exit_reason_streaming() -> None:
    client = StaleExitReasonChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(lambda **_: True, max_iterations=2)])

    stream = agent.run("task", stream=True)
    async for _ in stream:
        pass
    response = await stream.get_final_response()

    assert client.call_count == 2
    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "iteration_cap_reached"


async def test_judge_sets_completed_in_additional_properties() -> None:
    """Judge marks the response as completed when the task is answered."""
    agent_client = RecordingChatClient(texts=["The task is fully complete."])
    judge_client = RecordingChatClient(texts=['{"answered": true, "reasoning": "done"}'], honor_response_format=True)
    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    response = await agent.run("do the task")

    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "completed"


async def test_judge_sets_completed_in_additional_properties_streaming() -> None:
    agent_client = RecordingChatClient(texts=["The task is fully complete."])
    judge_client = RecordingChatClient(texts=['{"answered": true, "reasoning": "done"}'], honor_response_format=True)
    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    stream = agent.run("do the task", stream=True)
    async for _ in stream:
        pass
    response = await stream.get_final_response()

    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "completed"


async def test_judge_sets_completed_only_once_answered() -> None:
    """Judge does not stamp completed until the task is actually answered."""
    agent_client = RecordingChatClient(texts=["Still working...", "Now done."])
    judge_client = RecordingChatClient(
        texts=['{"answered": false, "reasoning": "needs more"}', '{"answered": true, "reasoning": "done"}'],
        honor_response_format=True,
    )
    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    response = await agent.run("do the task")

    assert agent_client.call_count == 2
    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "completed"


@pytest.mark.parametrize("stream", [False, True])
async def test_judge_is_skipped_when_cap_fires(stream: bool) -> None:
    agent_client = RecordingChatClient()
    judge_client = RecordingChatClient(texts=['{"answered": false}'] * 2, honor_response_format=True)
    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client, max_iterations=2)])

    if stream:
        updates = agent.run("do the task", stream=True)
        async for _ in updates:
            pass
        response = await updates.get_final_response()
    else:
        response = await agent.run("do the task")

    assert judge_client.call_count == 1
    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "iteration_cap_reached"


async def test_stale_inner_exit_reason_is_cleared_before_outer_evaluation() -> None:
    """A stale inner loop_exit_reason must not leak into, or block, the outer loop's decision."""
    agent_client = StaleExitReasonChatClient(texts=["The task is fully complete."])
    judge_client = RecordingChatClient(texts=['{"answered": true, "reasoning": "done"}'], honor_response_format=True)
    agent = Agent(client=agent_client, middleware=[AgentLoopMiddleware.with_judge(judge_client)])

    response = await agent.run("do the task")

    assert response.additional_properties.get(LOOP_EXIT_REASON_KEY) == "completed"


@pytest.mark.parametrize("stream", [False, True])
async def test_stale_inner_exit_reason_is_cleared_when_loop_stops_without_reason(stream: bool) -> None:
    """If the outer loop stops without stamping a reason, the inner stale value must not survive."""
    client = StaleExitReasonChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(lambda **_: False, max_iterations=5)])

    if stream:
        updates = agent.run("task", stream=True)
        async for _ in updates:
            pass
        response = await updates.get_final_response()
    else:
        response = await agent.run("task")

    assert LOOP_EXIT_REASON_KEY not in response.additional_properties


async def test_loop_clears_stale_exit_reason_when_stream_terminates_before_finalizing() -> None:
    class TerminateAfterUpdate(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Any) -> None:
            async def generate() -> AsyncIterable[AgentResponseUpdate]:
                yield AgentResponseUpdate(
                    contents=[Content.from_text("partial answer")],
                    role="assistant",
                    additional_properties={LOOP_EXIT_REASON_KEY: "completed", "other_metadata": True},
                )
                raise MiddlewareTermination

            context.result = ResponseStream(generate(), finalizer=AgentResponse.from_updates)

    agent = Agent(
        client=RecordingChatClient(),
        middleware=[AgentLoopMiddleware(always_continue), TerminateAfterUpdate()],
    )

    stream = agent.run("task", stream=True)
    updates = [update async for update in stream]
    response = await stream.get_final_response()

    assert updates[0].text == "partial answer"
    assert response.additional_properties == {"other_metadata": True}


@pytest.mark.parametrize("stream", [False, True])
async def test_loop_preserves_metadata_written_by_should_continue(stream: bool) -> None:
    def should_continue(*, last_result: AgentResponse, iteration: int, **_: Any) -> bool:
        assert LOOP_EXIT_REASON_KEY not in last_result.additional_properties
        last_result.additional_properties["review"] = {"iteration": iteration}
        if iteration == 1:
            last_result.additional_properties["first_pass"] = True
            return True
        last_result.additional_properties[LOOP_EXIT_REASON_KEY] = "need_input"
        return False

    client = StaleExitReasonChatClient()
    agent = Agent(client=client, middleware=[AgentLoopMiddleware(should_continue, max_iterations=3)])

    if stream:
        updates = agent.run("task", stream=True)
        async for _ in updates:
            pass
        response = await updates.get_final_response()
    else:
        response = await agent.run("task")

    assert client.call_count == 2
    assert response.additional_properties["review"] == {"iteration": 2}
    assert response.additional_properties[LOOP_EXIT_REASON_KEY] == "need_input"
    if not stream:
        assert response.additional_properties["first_pass"] is True
