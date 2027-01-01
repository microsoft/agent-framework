# Copyright (c) Microsoft. All rights reserved.

"""Tool results stay directly behind their calls in the model input.

Chat Completions and Anthropic reject any message between a tool call and its result. A turn that carries user text
next to an approval decision or a Host result has that order, and so does the history such a turn leaves behind. The
function-invocation loop reorders the model input before its first provider call. It never edits stored history.
"""

import random
import warnings
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from agent_framework import (
    Agent,
    Content,
    FileHistoryProvider,
    FunctionTool,
    InMemoryHistoryProvider,
    Message,
    SlidingWindowStrategy,
    tool,
)
from agent_framework._feature_stage import ExperimentalWarning
from agent_framework._tools import (
    _drop_answered_approval_requests,  # pyright: ignore[reportPrivateUsage]
    _keep_results_behind_their_calls,  # pyright: ignore[reportPrivateUsage]
)

from .function_invocation_helpers import (
    RecordRequests,
    StrictToolPairing,
    approval_response_message,
    call,
    describe,
    host_result_message,
    layout,
    pairing_violation,
    run_agent,
    script_turns,
    shape,
)

if TYPE_CHECKING:
    from .conftest import MockBaseChatClient

stream_modes = pytest.mark.parametrize("stream", [False, True], ids=["non_streaming", "streaming"])


def reordered(*specs: str) -> list[str]:
    messages = layout(*specs)
    _keep_results_behind_their_calls(messages)
    return shape(messages)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(
            ["user: text", "assistant: call:c1", "user: text", "tool: result:c1"],
            ["user: text", "assistant: call:c1", "tool: result:c1", "user: text"],
            id="text_between_call_and_result",
        ),
        pytest.param(
            ["assistant: call:c1", "user: approval:c1 text", "tool: result:c1", "assistant: text"],
            ["assistant: call:c1", "tool: result:c1", "user: approval:c1 text", "assistant: text"],
            id="approval_decision_that_carries_text",
        ),
        pytest.param(
            ["assistant: call:c1 call:c2", "user: text", "tool: result:c1", "assistant: text", "tool: result:c2"],
            ["assistant: call:c1 call:c2", "tool: result:c1", "tool: result:c2", "user: text", "assistant: text"],
            id="results_in_separate_messages_keep_their_order",
        ),
        pytest.param(
            ["assistant: call:c1", "user: text", "assistant: call:c2", "tool: result:c2", "tool: result:c1"],
            ["assistant: call:c1", "tool: result:c1", "user: text", "assistant: call:c2", "tool: result:c2"],
            id="late_result_of_an_earlier_call",
        ),
    ],
)
def test_result_moves_up_behind_its_call(before: list[str], after: list[str]) -> None:
    assert reordered(*before) == after


@pytest.mark.parametrize(
    "specs",
    [
        pytest.param(
            ["user: text", "assistant: call:c1", "tool: result:c1", "assistant: text"],
            id="valid_order",
        ),
        pytest.param(["assistant: call:c1", "user: approval:c1", "tool: result:c1"], id="approval_only_message"),
        pytest.param(["assistant: call:c1", "assistant: call:c2", "tool: result:c1 result:c2"], id="split_batch"),
        pytest.param(["user: text", "tool: result:c1"], id="service_managed_result_without_call"),
        pytest.param(["assistant: call:c1", "user: text", "tool: result:c1 result:c9"], id="one_result_without_call"),
        pytest.param(["assistant: call:c1", "user: text", "tool: result:c1 text"], id="result_shares_its_message"),
        pytest.param(["assistant: call:c1", "assistant: reasoning", "tool: result:c1"], id="reasoning_between"),
        pytest.param(
            ["assistant: call:c1", "user: text", "assistant: reasoning", "tool: result:c1"],
            id="reasoning_behind_the_text",
        ),
        pytest.param(
            ["assistant: call:c1", "user: text", "assistant: call:c1", "tool: result:c1"],
            id="stale_call_with_a_reused_id",
        ),
        pytest.param(
            ["assistant: call:c1", "user: text", "assistant: call:c2", "tool: result:c1 result:c2"],
            id="never_ahead_of_the_later_call_it_also_answers",
        ),
    ],
)
def test_other_layouts_stay_as_they_are(specs: list[str]) -> None:
    assert reordered(*specs) == specs


def without_answered_requests(*specs: str) -> list[str]:
    messages = layout(*specs)
    _drop_answered_approval_requests(messages)
    return shape(messages)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(
            ["assistant: call:c1", "assistant: request:c1", "tool: result:c1"],
            ["assistant: call:c1", "tool: result:c1"],
            id="request_in_its_own_message",
        ),
        pytest.param(
            ["assistant: call:c1 request:c1 text", "tool: result:c1"],
            ["assistant: call:c1 text", "tool: result:c1"],
            id="request_that_shares_its_message",
        ),
        pytest.param(
            ["assistant: call:c1 call:c2", "assistant: request:c1 request:c2", "tool: result:c1 result:c2"],
            ["assistant: call:c1 call:c2", "tool: result:c1 result:c2"],
            id="batch_of_requests",
        ),
        pytest.param(
            ["assistant: call:c1 call:c2", "assistant: request:c1 request:c2", "tool: result:c1"],
            ["assistant: call:c1 call:c2", "assistant: request:c2", "tool: result:c1"],
            id="only_the_answered_request_leaves",
        ),
        pytest.param(
            ["assistant: call:c1", "assistant: request:c1", "user: approval:c1", "tool: result:c1"],
            ["assistant: call:c1", "user: approval:c1", "tool: result:c1"],
            id="decisions_are_not_requests",
        ),
    ],
)
def test_requests_answered_by_a_result_leave_the_model_input(before: list[str], after: list[str]) -> None:
    """Anthropic sends a message with only a request as an empty message, between a call and its result."""
    assert without_answered_requests(*before) == after


@pytest.mark.parametrize(
    "specs",
    [
        pytest.param(["user: text", "assistant: call:c1", "assistant: request:c1"], id="pending_request"),
        pytest.param(
            ["tool: result:c1", "assistant: call:c1", "assistant: request:c1"],
            id="request_behind_an_older_result_with_the_same_call_id",
        ),
        pytest.param(["assistant: call:c1", "tool: result:c1", "assistant: text"], id="no_request"),
    ],
)
def test_other_requests_stay_in_the_model_input(specs: list[str]) -> None:
    assert without_answered_requests(*specs) == specs


def test_hosted_requests_stay_in_the_model_input() -> None:
    """A hosted approval is provider protocol data, so the provider needs it even after its result."""
    hosted_call = Content.from_function_call("c1", "tool", arguments={}, hosted=True)
    request = Content.from_function_approval_request(id="c1", function_call=hosted_call)
    messages = [
        Message(role="assistant", contents=[hosted_call]),
        Message(role="assistant", contents=[request]),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="ok")]),
    ]
    before = list(messages)

    _drop_answered_approval_requests(messages)

    assert [id(message) for message in messages] == [id(message) for message in before]


def test_dropping_a_request_never_edits_the_stored_message() -> None:
    messages = layout("assistant: call:c1 request:c1", "tool: result:c1")
    stored = messages[0]
    stored_contents = list(stored.contents)

    _drop_answered_approval_requests(messages)

    assert messages[0] is not stored
    assert list(stored.contents) == stored_contents


def conversation(rng: random.Random, *, interleave: bool) -> list[Message]:
    """Build a valid conversation of tool turns. ``interleave`` puts plain messages between calls and results.

    A message with only an approval decision never reaches the pass: the loop turns the decision into a result or
    drops it before. A decision that carries text does reach it.
    """
    specs: list[str] = []
    for turn in range(rng.randint(1, 4)):
        ids = [f"t{turn}c{n}" for n in range(rng.randint(1, 3))]
        specs += ["user: text", "assistant: " + " ".join(f"call:{call_id}" for call_id in ids)]
        results = [f"tool: result:{call_id}" for call_id in ids]
        if rng.random() < 0.3:
            results = ["tool: " + " ".join(f"result:{call_id}" for call_id in ids)]
        rng.shuffle(results)
        if interleave:
            for _ in range(rng.randint(1, 3)):
                plain = rng.choice(["user: text", "assistant: text", f"user: approval:{ids[0]} text"])
                results.insert(rng.randint(0, len(results)), plain)
        specs += [*results, "assistant: text"]
    return layout(*specs)


@pytest.mark.parametrize("seed", range(200))
def test_valid_order_is_never_touched_and_broken_order_is_repaired(seed: int) -> None:
    rng = random.Random(seed)
    valid = conversation(rng, interleave=False)
    assert pairing_violation(valid) is None
    untouched = list(valid)
    _keep_results_behind_their_calls(untouched)
    assert [id(message) for message in untouched] == [id(message) for message in valid]

    broken = conversation(rng, interleave=True)
    before = list(broken)
    contents = [list(message.contents) for message in broken]
    _keep_results_behind_their_calls(broken)
    assert pairing_violation(broken) is None
    assert sorted(id(message) for message in broken) == sorted(id(message) for message in before)
    assert [list(message.contents) for message in before] == contents
    again = list(broken)
    _keep_results_behind_their_calls(again)
    assert [id(message) for message in again] == [id(message) for message in broken]


@pytest.mark.parametrize("seed", range(200))
def test_the_pass_only_reorders_whatever_the_input_is(seed: int) -> None:
    """Odd input must neither raise nor change a message: approved tools have already run when the pass starts."""
    rng = random.Random(seed)
    pool = ["call:c1", "call:c2", "result:c1", "result:c2", "result:c3", "text", "reasoning", "approval:c1"]
    messages = layout(
        *(
            f"{rng.choice(['user', 'assistant', 'tool'])}: " + " ".join(rng.choices(pool, k=rng.randint(0, 3)))
            for _ in range(rng.randint(0, 8))
        )
    )
    before = list(messages)
    contents = [list(message.contents) for message in messages]

    _keep_results_behind_their_calls(messages)

    assert sorted(id(message) for message in messages) == sorted(id(message) for message in before)
    assert [list(message.contents) for message in before] == contents


@pytest.mark.parametrize("layout_name", ["one_message", "response_then_text", "text_then_response"])
@pytest.mark.parametrize("store", ["memory", "file", "per_service_call", "compaction"])
@stream_modes
async def test_approval_resume_with_text_leaves_a_session_that_accepts_later_turns(
    chat_client_base: "MockBaseChatClient", tmp_path: Path, stream: bool, store: str, layout_name: str
) -> None:
    """User text next to an approval decision must not make the resume or any later turn fail."""
    runs: list[str] = []

    @tool(name="guarded", approval_mode="always_require")
    def guarded() -> str:
        runs.append("guarded")
        return "ok"

    recorder = RecordRequests()
    options: dict[str, object] = {"middleware": [recorder, StrictToolPairing()]}
    if store == "file":
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ExperimentalWarning)
            options["context_providers"] = [FileHistoryProvider(tmp_path)]
    else:
        options["context_providers"] = [InMemoryHistoryProvider()]
    if store == "per_service_call":
        options["require_per_service_call_history_persistence"] = True
    if store == "compaction":
        options["compaction_strategy"] = SlidingWindowStrategy(keep_last_groups=2)
    agent = Agent(client=chat_client_base, tools=[guarded], **options)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    session = agent.create_session()
    script_turns(chat_client_base, [call("c1", "guarded")], stream=stream)
    approval = approval_response_message(await run_agent(agent, "go", session, stream=stream)).contents[0]
    note = Content.from_text("note")
    resume = {
        "one_message": [Message(role="user", contents=[approval, note])],
        "response_then_text": [Message(role="user", contents=[approval]), Message(role="user", contents=[note])],
        "text_then_response": [Message(role="user", contents=[note]), Message(role="user", contents=[approval])],
    }[layout_name]

    script_turns(chat_client_base, ["done"], stream=stream)
    response = await run_agent(agent, resume, session, stream=stream)

    assert response.text == "done"
    assert runs == ["guarded"]
    if store != "compaction":
        assert describe(recorder.requests[-1].messages)[:3] == [
            "user:text:go",
            "assistant:function_call:c1",
            "tool:function_result:c1",
        ]

    for turn in range(1, 4):
        script_turns(chat_client_base, [f"again {turn}"], stream=stream)
        follow_up = await run_agent(agent, f"next {turn}", session, stream=stream)
        assert follow_up.text == f"again {turn}"
    assert runs == ["guarded"]


@pytest.mark.parametrize("order", ["result_then_text", "text_then_result"])
@stream_modes
async def test_mixed_batch_resume_with_text_leaves_a_session_that_accepts_later_turns(
    chat_client_base: "MockBaseChatClient", stream: bool, order: str
) -> None:
    """The Host result and the deferred local result stay behind their calls when the resume adds user text."""
    runs: list[str] = []

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool() -> str:
        runs.append("local")
        return "local result"

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller.")
    provider = InMemoryHistoryProvider()
    recorder = RecordRequests()
    agent = Agent(
        client=chat_client_base,
        tools=[local_tool, host_tool],
        context_providers=[provider],
        middleware=[recorder, StrictToolPairing()],
    )
    session = agent.create_session()
    script_turns(chat_client_base, [call("h1", "host_tool"), call("l1", "local_tool")], stream=stream)
    host_result = host_result_message(await run_agent(agent, "go", session, stream=stream))
    note = Message(role="user", contents=[Content.from_text("note")])
    resume = [host_result, note] if order == "result_then_text" else [note, host_result]

    script_turns(chat_client_base, ["done"], stream=stream)
    response = await run_agent(agent, resume, session, stream=stream)

    assert response.text == "done"
    assert runs == ["local"]
    assert describe(recorder.requests[-1].messages)[:5] == [
        "user:text:go",
        "assistant:function_call:h1",
        "assistant:function_call:l1",
        "tool:function_result:h1",
        "tool:function_result:l1",
    ]

    for turn in range(1, 3):
        script_turns(chat_client_base, [f"again {turn}"], stream=stream)
        follow_up = await run_agent(agent, f"next {turn}", session, stream=stream)
        assert follow_up.text == f"again {turn}"
    assert runs == ["local"]
