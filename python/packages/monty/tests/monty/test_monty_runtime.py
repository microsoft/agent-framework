# Copyright (c) Microsoft. All rights reserved.

"""Local runtime regressions that do not require external services."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

import pytest
from agent_framework import Content, FunctionTool
from pydantic_monty import MontyRuntimeError, MountDir

from agent_framework_monty import MontyExecuteCodeTool
from agent_framework_monty import _monty_bridge as bridge_module
from agent_framework_monty import _mount_gate as gate_module
from agent_framework_monty._execute_code_tool import _make_tool_callback
from agent_framework_monty._monty_bridge import InlineCodeBridge

_RUNAWAY_GUEST = "while True:\n    pass"
_READ_MOUNT_FILE = "from pathlib import Path\nPath('/input/value.txt').read_text()\n"
_READ_MOUNT_FILE_IGNORING_ERRORS = (
    "from pathlib import Path\ntry:\n    Path('/input/value.txt').read_text()\nexcept Exception:\n    pass\n"
)
_WRITE_FILE_THEN_PAUSE = "from pathlib import Path\nPath('/input/{name}.txt').write_text('{name}')\nawait pause()\n"


@pytest.mark.parametrize(
    "resource_limits",
    [
        {"max_duration_secs": 5.0, "max_memory": 64 * 1024 * 1024},
        {"max_feed_duration_secs": 5.0},
        {"max_turn_duration_secs": 5.0},
        {"max_duration_secs": 5.0, "max_turn_duration_secs": 1.0},
        {"max_duration_secs": None},
    ],
)
async def test_duration_limits_allow_execution_without_mutating_configuration(resource_limits: dict[str, Any]) -> None:
    original_limits = dict(resource_limits)
    execute_code = MontyExecuteCodeTool(resource_limits=resource_limits)

    contents = await execute_code._run_code(code="print('completed')")

    assert not any(content.type == "error" for content in contents)
    assert any(content.type == "text" and "completed" in (content.text or "") for content in contents)
    assert resource_limits == original_limits
    assert execute_code.resource_limits == original_limits
    assert execute_code.build_serializable_state()["resource_limits"] == original_limits


@pytest.mark.parametrize(
    ("duration_key", "limit_scope"),
    [
        ("max_duration_secs", "feed"),
        ("max_feed_duration_secs", "feed"),
        ("max_turn_duration_secs", "turn"),
    ],
)
async def test_duration_limits_stop_execution_with_a_timeout(duration_key: str, limit_scope: str) -> None:
    bridge = InlineCodeBridge({}, resource_limits={duration_key: 0.001})

    with pytest.raises(MontyRuntimeError, match=f"TimeoutError: {limit_scope} time limit exceeded"):
        await bridge.run("while True:\n    pass")


@pytest.mark.parametrize("legacy_duration", [None, 5.0])
async def test_legacy_and_feed_duration_limits_are_rejected_as_ambiguous(legacy_duration: float | None) -> None:
    bridge = InlineCodeBridge(
        {},
        resource_limits={"max_duration_secs": legacy_duration, "max_feed_duration_secs": 1.0},
    )

    with pytest.raises(ValueError, match="Specify only one of max_duration_secs and max_feed_duration_secs"):
        await bridge.run("print('must not run')")


async def test_default_feed_duration_limit_stops_runaway_guest_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "DEFAULT_MAX_FEED_DURATION_SECS", 0.3)

    with pytest.raises(MontyRuntimeError, match="feed time limit exceeded"):
        await InlineCodeBridge({}).run(_RUNAWAY_GUEST)


@pytest.mark.parametrize(
    ("code", "use_mount"),
    [
        (_RUNAWAY_GUEST, False),
        (f"await record()\n{_RUNAWAY_GUEST}", False),
        (f"{_READ_MOUNT_FILE_IGNORING_ERRORS}{_RUNAWAY_GUEST}", False),
        (f"{_READ_MOUNT_FILE}{_RUNAWAY_GUEST}", True),
    ],
    ids=["feed", "resume_after_host_tool", "resume_after_os_error", "resume_after_mount_read"],
)
async def test_runaway_guest_code_does_not_block_the_event_loop(code: str, use_mount: bool, tmp_path: Path) -> None:
    (tmp_path / "value.txt").write_text("value", encoding="utf-8")
    mounts = [MountDir(host_path=str(tmp_path), virtual_path="/input", mode="read-only")] if use_mount else None
    loop = asyncio.get_running_loop()
    timestamps = [loop.time()]

    async def record() -> None:
        # Measure only the time after the guest resumes from this host call.
        timestamps[:] = [loop.time()]

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(0.01)
            timestamps.append(loop.time())

    bridge = InlineCodeBridge({"record": record}, mounts=mounts, resource_limits={"max_feed_duration_secs": 1.0})
    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        with pytest.raises(MontyRuntimeError, match="feed time limit exceeded"):
            await bridge.run(code)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
    timestamps.append(loop.time())

    # A blocked loop leaves a gap about as long as the 1 s guest budget.
    assert max(later - earlier for earlier, later in zip(timestamps, timestamps[1:])) < 0.5


async def test_timeout_around_running_guest_code_returns_promptly_and_later_runs_recover() -> None:
    guest_started = asyncio.Event()

    async def record() -> None:
        guest_started.set()

    bridge = InlineCodeBridge({"record": record}, resource_limits={"max_feed_duration_secs": 2.0})
    run = asyncio.create_task(bridge.run(f"await record()\n{_RUNAWAY_GUEST}"))
    await asyncio.wait_for(guest_started.wait(), timeout=30)
    started = asyncio.get_running_loop().time()

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run, timeout=0.3)

    assert run.cancelled()
    assert asyncio.get_running_loop().time() - started < 1.5
    assert (await InlineCodeBridge({}).run("1 + 1"))["output"] == 2


async def test_concurrent_runs_sharing_a_writable_mount_capture_only_their_own_files(tmp_path: Path) -> None:
    async def pause() -> None:
        await asyncio.sleep(0.05)

    execute_code = MontyExecuteCodeTool(tools=[FunctionTool(name="pause", func=pause)], workspace_root=tmp_path)

    first, second = await asyncio.gather(
        execute_code._run_code(code=_WRITE_FILE_THEN_PAUSE.format(name="first")),
        execute_code._run_code(code=_WRITE_FILE_THEN_PAUSE.format(name="second")),
    )

    assert [(c.additional_properties or {}).get("path") for c in first if c.type == "data"] == ["/input/first.txt"]
    assert [(c.additional_properties or {}).get("path") for c in second if c.type == "data"] == ["/input/second.txt"]


async def test_concurrent_runs_without_a_writable_mount_overlap() -> None:
    arrivals = 0
    both_arrived = asyncio.Event()

    async def rendezvous() -> None:
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            both_arrived.set()
        # Serialized runs would never meet here, so this wait would time out.
        await asyncio.wait_for(both_arrived.wait(), timeout=10)

    execute_code = MontyExecuteCodeTool(tools=[FunctionTool(name="rendezvous", func=rendezvous)])

    results = await asyncio.gather(
        execute_code._run_code(code="await rendezvous()"),
        execute_code._run_code(code="await rendezvous()"),
    )

    assert not any(content.type == "error" for contents in results for content in contents)


async def test_runs_of_one_provider_take_turns_on_a_writable_mount(tmp_path: Path) -> None:
    first_in_host_tool = asyncio.Event()
    release_first = asyncio.Event()
    second_reached_host_tool = asyncio.Event()

    async def first_wait() -> None:
        first_in_host_tool.set()
        await release_first.wait()

    async def second_wait() -> None:
        second_reached_host_tool.set()

    # A provider gives every agent run its own run-scoped tool.
    execute_code = MontyExecuteCodeTool(tools=[first_wait, second_wait], workspace_root=tmp_path)
    first_run = execute_code.create_run_tool()
    second_run = execute_code.create_run_tool()
    write_first = "from pathlib import Path\nPath('/input/first.txt').write_text('first')\nawait first_wait()\n"
    write_second = "from pathlib import Path\nPath('/input/second.txt').write_text('second')\nawait second_wait()\n"

    first = asyncio.create_task(first_run._run_code(code=write_first))
    async with asyncio.timeout(30):
        await first_in_host_tool.wait()
    second = asyncio.create_task(second_run._run_code(code=write_second))
    # A run that did not wait for its turn would have reached its host tool by now.
    await asyncio.sleep(0.5)
    assert not second_reached_host_tool.is_set()

    release_first.set()
    async with asyncio.timeout(30):
        first_contents, second_contents = await asyncio.gather(first, second)

    assert [(c.additional_properties or {}).get("path") for c in first_contents if c.type == "data"] == [
        "/input/first.txt"
    ]
    assert [(c.additional_properties or {}).get("path") for c in second_contents if c.type == "data"] == [
        "/input/second.txt"
    ]


async def test_host_tool_can_start_another_run_of_the_same_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failure here would make the nested run wait for its caller, so keep it short.
    monkeypatch.setattr(gate_module, "WAIT_TIMEOUT_SECS", 5.0)
    execute_code = MontyExecuteCodeTool(workspace_root=tmp_path)
    outer_run = execute_code.create_run_tool()
    inner_run = execute_code.create_run_tool()

    async def nested() -> str:
        contents = await inner_run._run_code(code="1 + 1")
        return contents[0].text or str(contents[0])

    outer_run.add_tools(FunctionTool(name="nested", func=nested))

    async with asyncio.timeout(30):
        contents = await outer_run._run_code(code="print(await nested())")

    assert [content.type for content in contents] == ["text"]
    assert (contents[0].text or "").strip() == "2"


async def test_call_that_waits_too_long_for_its_turn_returns_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate_module, "WAIT_TIMEOUT_SECS", 0.3)
    in_host_tool = asyncio.Event()
    release = asyncio.Event()

    async def block() -> None:
        in_host_tool.set()
        await release.wait()

    execute_code = MontyExecuteCodeTool(tools=[block], workspace_root=tmp_path)
    holder = asyncio.create_task(execute_code._run_code(code="await block()"))
    async with asyncio.timeout(30):
        await in_host_tool.wait()
        waiting = await execute_code._run_code(code="1 + 1")

    assert [content.type for content in waiting] == ["error"]
    assert "waiting for another execute_code call" in str(waiting[0])

    release.set()
    async with asyncio.timeout(30):
        assert not any(content.type == "error" for content in await holder)
        assert not any(content.type == "error" for content in await execute_code._run_code(code="1 + 1"))


async def test_tool_can_be_used_from_several_event_loops(tmp_path: Path) -> None:
    async def pause() -> None:
        await asyncio.sleep(0.05)

    execute_code = MontyExecuteCodeTool(tools=[FunctionTool(name="pause", func=pause)], workspace_root=tmp_path)

    async def two_overlapping_calls() -> tuple[list[Content], list[Content]]:
        return await asyncio.gather(
            execute_code._run_code(code="await pause()"),
            execute_code._run_code(code="await pause()"),
        )

    def run_in_new_event_loop() -> tuple[list[Content], list[Content]]:
        return asyncio.run(two_overlapping_calls())

    results = [*await two_overlapping_calls(), *await asyncio.to_thread(run_in_new_event_loop)]

    assert not any(content.type == "error" for contents in results for content in contents)


@pytest.mark.parametrize("recording_host_tool", ["positional_or_keyword", "keyword_only"], indirect=True)
async def test_positional_tool_call_is_rejected_before_any_host_tool_runs(
    recording_host_tool: tuple[FunctionTool, list[str | None]],
) -> None:
    host_tool, calls = recording_host_tool
    execute_code = MontyExecuteCodeTool(tools=[host_tool], include_detailed_errors=True)

    contents = await execute_code._run_code(code='await record(label="first")\nawait record("second")')

    assert [content.type for content in contents] == ["error"]
    assert "positional" in (contents[0].error_details or "").lower()
    # Type checking fails before execution, so even the valid first call never reaches the host.
    assert calls == []


@pytest.mark.parametrize("recording_host_tool", ["positional_or_keyword", "keyword_only"], indirect=True)
async def test_positional_tool_call_is_rejected_when_type_checking_is_bypassed(
    recording_host_tool: tuple[FunctionTool, list[str | None]],
) -> None:
    host_tool, calls = recording_host_tool
    bridge = InlineCodeBridge({"record": _make_tool_callback(host_tool)})

    with pytest.raises(MontyRuntimeError, match="record accepts keyword arguments only"):
        await bridge.run('await record("second")')

    assert calls == []


@pytest.mark.parametrize("recording_host_tool", ["positional_or_keyword", "keyword_only"], indirect=True)
async def test_keyword_tool_call_runs_and_omitted_parameters_use_defaults(
    recording_host_tool: tuple[FunctionTool, list[str | None]],
) -> None:
    host_tool, calls = recording_host_tool
    execute_code = MontyExecuteCodeTool(tools=[host_tool])

    contents = await execute_code._run_code(code='await record(label="named")\nawait record()')

    assert not any(content.type == "error" for content in contents)
    assert calls == ["named", None]


@pytest.mark.parametrize(
    ("unsupplied_parameter_host_tool", "expected_call"),
    [
        ("context", "x:FunctionInvocationContext"),
        ("var_keyword", "x"),
        ("var_positional", "x"),
        ("method", "x"),
    ],
    indirect=["unsupplied_parameter_host_tool"],
)
async def test_typed_call_does_not_require_parameters_that_guest_code_cannot_supply(
    unsupplied_parameter_host_tool: tuple[FunctionTool, list[str]],
    expected_call: str,
) -> None:
    host_tool, calls = unsupplied_parameter_host_tool
    execute_code = MontyExecuteCodeTool(tools=[host_tool], include_detailed_errors=True)

    contents = await execute_code._run_code(code='await lookup(query="x")')

    assert not any(content.type == "error" for content in contents)
    assert calls == [expected_call]


@pytest.mark.parametrize("unsupplied_parameter_host_tool", ["var_keyword"], indirect=True)
async def test_typed_call_with_undeclared_keyword_is_rejected_before_any_host_tool_runs(
    unsupplied_parameter_host_tool: tuple[FunctionTool, list[str]],
) -> None:
    host_tool, calls = unsupplied_parameter_host_tool
    execute_code = MontyExecuteCodeTool(tools=[host_tool], include_detailed_errors=True)

    contents = await execute_code._run_code(code='await lookup(query="x", extra=1)')

    assert [content.type for content in contents] == ["error"]
    assert "unknown-argument" in (contents[0].error_details or "")
    assert calls == []


def _shared_list_graph(depth: int) -> str:
    # Each level references the previous list twice, so the graph expands to ``2 ** (depth + 1)`` items.
    return f"a = [0]\nfor i in range({depth}):\n    a = [a, a]\n"


async def test_result_that_expands_beyond_the_value_budget_returns_an_error() -> None:
    execute_code = MontyExecuteCodeTool()

    contents = await execute_code._run_code(code=_shared_list_graph(30) + "a")

    assert [content.type for content in contents] == ["error"]
    assert "items" in (contents[0].message or "")


async def test_result_with_aliased_dict_keys_is_charged_for_every_reference() -> None:
    execute_code = MontyExecuteCodeTool()

    code = "t = (0,)\nfor i in range(20):\n    t = (t, t)\n{t: 1}"
    contents = await execute_code._run_code(code=code)

    assert [content.type for content in contents] == ["error"]


@pytest.mark.parametrize("call", ["sink(payload=a)", "call_tool('sink', payload=a)"])
async def test_argument_that_expands_beyond_the_value_budget_is_rejected_before_the_tool_runs(call: str) -> None:
    calls = 0

    def sink(payload: Any) -> None:
        nonlocal calls
        calls += 1

    execute_code = MontyExecuteCodeTool(tools=[FunctionTool(name="sink", func=sink)])
    code = (
        _shared_list_graph(30) + f"msg = ''\ntry:\n    await {call}\nexcept Exception as exc:\n    msg = str(exc)\nmsg"
    )

    contents = await execute_code._run_code(code=code)

    assert calls == 0
    # The used-up budget also rejects the string the guest returns after catching the error.
    assert [content.type for content in contents] == ["error"]
    assert "items" in (contents[0].message or "")


async def test_used_up_character_budget_rejects_later_calls_without_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "MAX_GUEST_VALUE_CHARS", 3)
    calls: list[str] = []

    def sink(payload: str) -> None:
        calls.append("sink")

    def noop() -> None:
        calls.append("noop")

    execute_code = MontyExecuteCodeTool(
        tools=[FunctionTool(name="sink", func=sink), FunctionTool(name="noop", func=noop)]
    )
    code = (
        "try:\n    await sink(payload='abcd')\nexcept Exception:\n    pass\n"
        "try:\n    await noop()\nexcept Exception:\n    pass\n"
        "None"
    )

    contents = await execute_code._run_code(code=code)

    assert calls == []
    assert [content.type for content in contents] == ["error"]


async def test_value_budget_is_shared_by_every_call_and_the_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "MAX_GUEST_VALUE_ITEMS", 12)
    received: list[list[int]] = []

    def sink(payload: list[int]) -> None:
        received.append(payload)

    execute_code = MontyExecuteCodeTool(tools=[FunctionTool(name="sink", func=sink)])
    # Each call charges 2 (keyword mapping) + 3 (list) items; the third call goes over the budget.
    code = (
        "outcomes = []\n"
        "for i in range(3):\n"
        "    try:\n"
        "        await sink(payload=[1, 2, 3])\n"
        "        outcomes.append('ok')\n"
        "    except Exception:\n"
        "        outcomes.append('rejected')\n"
        "outcomes"
    )

    contents = await execute_code._run_code(code=code)

    assert len(received) == 2
    # The result itself is charged too, after both accepted calls used 10 of the 12 items.
    assert [content.type for content in contents] == ["error"]


async def test_value_that_fits_the_budget_exactly_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "MAX_GUEST_VALUE_ITEMS", 3)
    execute_code = MontyExecuteCodeTool()

    fits = await execute_code._run_code(code="[1, 2, 3]")
    over = await execute_code._run_code(code="[1, 2, 3, 4]")

    assert [content.text for content in fits] == ["[1, 2, 3]"]
    assert [content.type for content in over] == ["error"]


async def test_cancelled_call_keeps_its_turn_until_a_running_sync_tool_returns(tmp_path: Path) -> None:
    import threading

    tool_started = threading.Event()
    release_tool = threading.Event()

    def write_late() -> None:
        tool_started.set()
        release_tool.wait(30)
        (tmp_path / "late.txt").write_text("late")

    def noop() -> None:
        return None

    execute_code = MontyExecuteCodeTool(
        tools=[FunctionTool(name="write_late", func=write_late), FunctionTool(name="noop", func=noop)],
        workspace_root=tmp_path,
    )
    first = asyncio.create_task(execute_code.create_run_tool()._run_code(code="await write_late()"))
    async with asyncio.timeout(30):
        await asyncio.to_thread(tool_started.wait, 30)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(execute_code.create_run_tool()._run_code(code="await noop()"))
    await asyncio.sleep(0.2)
    # The cancelled call's tool can still write to the mount, so the next call waits for it.
    assert not second.done()
    release_tool.set()
    async with asyncio.timeout(30):
        contents = await second

    assert not any(content.type == "data" for content in contents)
    assert (tmp_path / "late.txt").read_text() == "late"


async def test_turn_outlives_the_event_loop_of_a_cancelled_sync_tool(tmp_path: Path) -> None:
    import threading

    tool_started = threading.Event()
    release_tool = threading.Event()

    def write_late() -> None:
        tool_started.set()
        release_tool.wait(30)
        (tmp_path / "late.txt").write_text("late")

    def noop() -> None:
        return None

    execute_code = MontyExecuteCodeTool(
        tools=[FunctionTool(name="write_late", func=write_late), FunctionTool(name="noop", func=noop)],
        workspace_root=tmp_path,
    )

    async def start_then_shut_down() -> None:
        asyncio.create_task(execute_code.create_run_tool()._run_code(code="await write_late()"))
        await asyncio.to_thread(tool_started.wait, 30)
        # Returning makes ``asyncio.run`` cancel the pending call and every task it started, then close its loop.

    await asyncio.to_thread(asyncio.run, start_then_shut_down())

    second = asyncio.create_task(execute_code.create_run_tool()._run_code(code="await noop()"))
    await asyncio.sleep(0.2)
    assert not second.done()
    release_tool.set()
    async with asyncio.timeout(30):
        contents = await second

    assert not any(content.type == "data" for content in contents)
    assert (tmp_path / "late.txt").read_text() == "late"
