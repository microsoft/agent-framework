# Copyright (c) Microsoft. All rights reserved.

"""Run per-request setup and wrap each run of a hosted Responses agent.

`ResponsesHostServer` has no separate hook around the response event stream. Instead, a request-aware
factory builds the agent for each request and reads the request context: forwarded `x-client-*`
headers and whether the response is being recovered after a crash. Agent middleware then wraps the
run. Normal agent runs use a `ResponseStream`: the middleware registers one transform for each
update and one for the final response. Provider-background submission and polls use non-streaming
agent runs, so middleware handles each `AgentResponse` directly. A poll can be intermediate.

An exception raised by the middleware or by one of its hooks fails the run; the host then returns
`response.failed`.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable

from agent_framework import Agent, AgentContext, AgentResponse, AgentResponseUpdate, ResponseStream
from agent_framework.foundry import FoundryChatClient, ResponsesHostServer, ResponsesRequest
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("request_hooks")

credential = DefaultAzureCredential()


def create_agent(*, request: ResponsesRequest) -> Agent:
    """Build the agent for one request and attach the audit middleware."""
    # The host closes each factory agent and its client after the request, so build a new client here.
    client = FoundryChatClient(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        model=os.environ["FOUNDRY_MODEL"],
        credential=credential,
    )
    # Forwarded x-client-* headers are caller-supplied: use them for labels, not for authorization.
    tenant = request.client_headers.get("x-client-tenant", "unknown")
    if request.is_recovery:
        logger.info("Recovering response %s for tenant %s.", request.response_id, tenant)

    async def audit(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
        await call_next()
        update_count = 0

        def count(update: AgentResponseUpdate) -> AgentResponseUpdate:
            nonlocal update_count
            update_count += 1
            return update

        def record(response: AgentResponse) -> AgentResponse:
            logger.info(
                "Response %s for tenant %s produced an agent result after %d streaming updates; usage: %s.",
                request.response_id,
                tenant,
                update_count,
                response.usage_details,
            )
            return response

        if isinstance(context.result, ResponseStream):
            context.result.with_update_transform(count).with_result_transform(record)
        elif context.result is not None:
            record(context.result)

    return Agent(client=client, instructions="Be concise.", middleware=[audit])


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    ResponsesHostServer(agent=create_agent).run()


if __name__ == "__main__":
    main()
