# Copyright (c) Microsoft. All rights reserved.

"""Helpers for AG-UI tests that resume approved tool calls through a core ``Agent``."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Mapping, MutableSequence, Sequence
from typing import Any

from ag_ui.core import BaseEvent
from agent_framework import Agent, ChatResponseUpdate, Content, FunctionTool, Message, MiddlewareTypes
from conftest import StreamingChatClientStub  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]

from agent_framework_ag_ui._agent import AgentConfig
from agent_framework_ag_ui._agent_run import run_agent_stream
from agent_framework_ag_ui._approval_lifecycle import ApprovalExecutionOwner, ApprovalStatus
from agent_framework_ag_ui._approval_state import InMemoryAGUIApprovalStateStore, approval_state_thread_id

RESUME_THREAD_ID = "thread-approved-resume"


def in_run_agent(
    *tools: FunctionTool,
    middleware: Sequence[MiddlewareTypes] | None = None,
    model_requests: list[list[Message]] | None = None,
) -> Agent:
    """Return a core ``Agent``, so AG-UI resolves approvals during the agent run.

    Args:
        tools: The tools the agent can execute.
        middleware: Agent-level middleware. Its function middleware wraps the AG-UI approval middleware.
        model_requests: Receives the messages of every model request.
    """

    async def stream_fn(
        messages: MutableSequence[Message], options: dict[str, Any], **kwargs: Any
    ) -> AsyncIterator[ChatResponseUpdate]:
        if model_requests is not None:
            model_requests.append(list(messages))
        yield ChatResponseUpdate(contents=[Content.from_text(text="Done.")], role="assistant")

    return Agent(client=StreamingChatClientStub(stream_fn), tools=list(tools), middleware=middleware)


def approved_resume(
    agent: Agent,
    calls: Mapping[str, str],
    *,
    owner: ApprovalExecutionOwner = ApprovalExecutionOwner.LOCAL,
) -> tuple[AsyncGenerator[BaseEvent], InMemoryAGUIApprovalStateStore]:
    """Register one pending approval per call and start a resume that approves every call.

    Args:
        agent: The agent that owns the tools.
        calls: Maps each function call id to its tool name. Every call has no arguments.
        owner: The transition owner recorded for the pending approvals.

    Returns:
        The unconsumed AG-UI event stream of the resume and the approval store it uses.
    """
    store = InMemoryAGUIApprovalStateStore()
    for call_id, tool_name in calls.items():
        store.register(
            owner=owner,
            thread_ids=[approval_state_thread_id(scope=None, thread_id=RESUME_THREAD_ID)],
            name=tool_name,
            arguments="{}",
            request_id=call_id,
            interrupt_id=call_id,
        )
    events = run_agent_stream(
        {
            "thread_id": RESUME_THREAD_ID,
            "run_id": "resume-run",
            "messages": [
                {"role": "user", "content": "Continue"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": call_id, "type": "function", "function": {"name": tool_name, "arguments": "{}"}}
                        for call_id, tool_name in calls.items()
                    ],
                },
            ],
            "resume": [
                {"interruptId": call_id, "status": "resolved", "payload": {"approved": True}} for call_id in calls
            ],
        },
        agent,
        AgentConfig(),
        approval_state_store=store,
    )
    return events, store


def approval_status(store: InMemoryAGUIApprovalStateStore, call_id: str) -> ApprovalStatus:
    """Return the lifecycle status of the approval registered for a call by ``approved_resume``."""
    occurrence = store.lifecycle.occurrence_for_alias(
        thread_id=approval_state_thread_id(scope=None, thread_id=RESUME_THREAD_ID),
        interrupt_id=call_id,
    )
    if occurrence is None:
        raise AssertionError(f"No approval occurrence is registered for call {call_id!r}.")
    return occurrence.status
