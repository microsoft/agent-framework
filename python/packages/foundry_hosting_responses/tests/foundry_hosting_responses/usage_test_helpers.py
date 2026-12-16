# Copyright (c) Microsoft. All rights reserved.

"""Helpers for hosted Responses usage tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any

from agent_framework import AgentResponseUpdate, Executor, UsageDetails, WorkflowContext, handler
from azure.ai.agentserver.responses import ResponseContext
from azure.ai.agentserver.responses.aio import ResponseEventStream
from azure.ai.agentserver.responses.models import CreateResponse

from agent_framework_foundry_hosting_responses._responses_shared import (
    _HOSTED_PROVIDER_USAGE_KEY,  # pyright: ignore[reportPrivateUsage]
    _create_response_event_stream,  # pyright: ignore[reportPrivateUsage]
    _hosted_internal_metadata,  # pyright: ignore[reportPrivateUsage]
)


async def yield_updates(updates: Sequence[AgentResponseUpdate]) -> AsyncIterator[AgentResponseUpdate]:
    for update in updates:
        yield update


def create_stream_with_restored_usage(
    context: ResponseContext, request: CreateResponse, *, usage: UsageDetails
) -> ResponseEventStream:
    stream = _create_response_event_stream(context, request)
    _hosted_internal_metadata(stream)[_HOSTED_PROVIDER_USAGE_KEY] = usage
    return stream


class UsageOutputExecutor(Executor):
    def __init__(self, output: Any) -> None:
        super().__init__("usage-output")
        self.output = output

    @handler
    async def run(self, message: str, ctx: WorkflowContext[str, Any]) -> None:
        await ctx.yield_output(self.output)


class UsageSequenceExecutor(Executor):
    def __init__(self, outputs: Sequence[Any], *, fail: bool) -> None:
        super().__init__("usage-sequence")
        self.outputs = outputs
        self.fail = fail

    @handler
    async def run(self, message: str, ctx: WorkflowContext[str, Any]) -> None:
        for output in self.outputs:
            await ctx.yield_output(output)
        if self.fail:
            raise RuntimeError("workflow failed")
