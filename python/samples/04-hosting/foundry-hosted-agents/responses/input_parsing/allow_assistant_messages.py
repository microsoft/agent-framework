# Copyright (c) Microsoft. All rights reserved.

"""Accept user and assistant messages, but never system or developer messages.

Clients that keep the conversation themselves resend earlier assistant turns with each request.
This parser lets them do that while the agent's instructions stay under the developer's control:
a caller cannot add a `system` or `developer` message, a tool call, or a tool result.
"""

from __future__ import annotations

import os

from agent_framework import Agent, ChatOptions
from agent_framework.foundry import FoundryChatClient
from agent_framework_foundry_hosting import (
    InvalidHostedRequest,
    ParsedHostedAgentRequest,
    ResponsesHostServer,
    ResponsesRequest,
)
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

load_dotenv()

ALLOWED_ROLES = {"user", "assistant"}
ALLOWED_CONTENT_TYPES = {"text"}


async def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[ChatOptions]:
    """Keep plain-text user and assistant messages and reject everything else."""
    messages = await request.get_input_messages()
    for message in messages:
        if message.role not in ALLOWED_ROLES:
            # InvalidHostedRequest reports a client error; its message is returned to the caller.
            raise InvalidHostedRequest(f"Messages with the role {message.role!r} are not accepted.")
        # Tool calls arrive as assistant messages and tool results as tool messages, so the
        # content check is what keeps a caller from inventing them.
        for content in message.contents:
            if content.type not in ALLOWED_CONTENT_TYPES:
                raise InvalidHostedRequest(f"Input content of type {content.type!r} is not accepted.")
    return ParsedHostedAgentRequest(messages=messages, options={})


def main() -> None:
    agent = Agent(
        client=FoundryChatClient(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            model=os.environ["FOUNDRY_MODEL"],
            credential=DefaultAzureCredential(),
        ),
        instructions="Be concise.",
    )
    ResponsesHostServer(agent=agent, parse_input=parse_input).run()


if __name__ == "__main__":
    main()
