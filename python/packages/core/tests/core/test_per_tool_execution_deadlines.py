# Copyright (c) Microsoft. All rights reserved.

"""Agent-level regression for the per-tool execution deadline sample."""

import asyncio
import runpy
from pathlib import Path
from typing import Any

import pytest

from agent_framework import Agent, ChatResponse, Content, FunctionTool, Message, MiddlewareFailure

from .conftest import MockBaseChatClient


@pytest.fixture
def deadline_sample() -> dict[str, Any]:
    """Load the sample before the async test starts."""
    sample_path = Path(__file__).resolve().parents[4] / "samples/02-agents/middleware/per_tool_execution_deadlines.py"
    return runpy.run_path(str(sample_path))


async def test_mutating_deadline_aborts_real_agent_concurrent_batch(
    chat_client_base: MockBaseChatClient, deadline_sample: dict[str, Any]
) -> None:
    """A fatal timeout waits for a deadline-configured sibling's cleanup."""
    policy_type = deadline_sample["DeadlinePolicy"]
    middleware_type = deadline_sample["PerToolDeadlineMiddleware"]

    sibling_started = asyncio.Event()
    sibling_cleanup_finished = asyncio.Event()
    write_calls = 0

    async def write_impl(location: str) -> str:
        nonlocal write_calls
        write_calls += 1
        await sibling_started.wait()
        await asyncio.Event().wait()
        return "never"

    async def sibling_impl(location: str) -> str:
        sibling_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)
            sibling_cleanup_finished.set()
            raise
        return "never"

    write_tool = FunctionTool(
        name="write_tool",
        func=write_impl,
        approval_mode="never_require",
    )
    sibling_tool = FunctionTool(
        name="sibling_tool",
        func=sibling_impl,
        approval_mode="never_require",
    )

    chat_client_base.run_responses = [
        ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="call_1",
                            name="write_tool",
                            arguments='{"location": "Seattle"}',
                        ),
                        Content.from_function_call(
                            call_id="call_2",
                            name="sibling_tool",
                            arguments='{"location": "Seattle"}',
                        ),
                    ],
                )
            ]
        )
    ]

    middleware = middleware_type({
        "write_tool": policy_type(0.05, read_only=False),
        "sibling_tool": policy_type(5, read_only=True),
    })

    agent = Agent(
        client=chat_client_base,
        middleware=[middleware],
        tools=[write_tool, sibling_tool],
    )

    with pytest.raises(
        MiddlewareFailure,
        match="side effects may have occurred",
    ):
        await asyncio.wait_for(agent.run("run both tools"), timeout=2)

    assert write_calls == 1
    assert sibling_cleanup_finished.is_set()
    assert chat_client_base.call_count == 1
