# Copyright (c) Microsoft. All rights reserved.

"""Build HITL workflows backed by real Foundry client stream conversion."""

from __future__ import annotations

import json
from importlib import import_module
from typing import Any, cast
from unittest.mock import MagicMock

from agent_framework import (
    Agent,
    AgentExecutor,
    Executor,
    RawAgent,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    handler,
    response_handler,
)
from agent_framework_foundry import FoundryChatClient
from openai import AsyncOpenAI, DefaultAsyncHttpxClient


class _ReviewBeforeModel(Executor):
    def __init__(self) -> None:
        super().__init__("review")

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str]) -> None:
        await ctx.request_info(message, str, request_id="first")
        await ctx.request_info(message, str, request_id="second")

    @response_handler
    async def decide(self, request: str, response: str, ctx: WorkflowContext[str]) -> None:
        replies = [*ctx.get_state("replies", []), response]
        ctx.set_state("replies", replies)
        if len(replies) == 2:
            await ctx.send_message(" ".join(replies))


def continuation_workflow(calls: list[dict[str, Any]], *, bare_raw: bool = False) -> Workflow:
    sdk_httpx = import_module(DefaultAsyncHttpxClient.__mro__[1].__module__.partition(".")[0])

    def respond(request: Any) -> Any:
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["stream"] is True
        assert payload["store"] is False
        assert not payload.get("background", False)
        output = {
            "type": "message",
            "id": "msg_foreground",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "APPROVED", "annotations": [], "logprobs": []}],
        }
        response = {
            "id": "resp_private_foreground",
            "object": "response",
            "created_at": 1_700_000_000,
            "model": "test-model",
            "status": "in_progress",
            "output": [],
            "store": False,
            "background": False,
        }
        events: list[dict[str, Any]] = [
            {"type": "response.created", "response": response},
            {"type": "response.in_progress", "response": response},
            {"type": "response.output_item.added", "output_index": 0, "item": {**output, "content": []}},
            {
                "type": "response.output_text.delta",
                "item_id": output["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": "APPROVED",
                "logprobs": [],
            },
            {"type": "response.output_item.done", "output_index": 0, "item": output},
            {"type": "response.completed", "response": {**response, "status": "completed", "output": [output]}},
        ]
        body = "".join(
            f"event: {event['type']}\ndata: {json.dumps({**event, 'sequence_number': index})}\n\n"
            for index, event in enumerate(events)
        )
        return sdk_httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body + "data: [DONE]\n\n")

    api_client = AsyncOpenAI(
        api_key="test-key",
        base_url="https://provider.test/v1",
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(transport=sdk_httpx.MockTransport(respond)),
    )
    project = MagicMock()
    project.get_openai_client.return_value = api_client
    agent_type = RawAgent if bare_raw else Agent
    model = AgentExecutor(
        agent_type(
            client=FoundryChatClient(project_client=project, model="test-model"),
            default_options=cast(Any, {"store": False}),
        ),
        id="model",
    )
    review = _ReviewBeforeModel()
    return WorkflowBuilder(name="foreground-hitl", start_executor=review).add_edge(review, model).build()
