# Copyright (c) Microsoft. All rights reserved.

"""Accept user and assistant messages, but never system or developer messages.

Clients that keep the conversation themselves resend earlier assistant turns with each request.
This parser lets them do that while the agent's instructions stay under the developer's control:
a caller cannot add a `system` or `developer` message, a tool call, or a tool result.
"""

from __future__ import annotations

import os

from agent_framework import Agent, ChatOptions
from agent_framework.foundry import (
    FoundryChatClient,
    ParsedHostedAgentRequest,
    ResponsesHostServer,
    ResponsesRequest,
)
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

load_dotenv()

ALLOWED_ROLES = {"user", "assistant"}
ALLOWED_CONTENT_TYPES = {"text"}


def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[ChatOptions]:
    """Keep plain-text user and assistant messages and reject everything else."""
    messages = request.get_input_messages(
        allowed_roles=ALLOWED_ROLES,
        allowed_content_types=ALLOWED_CONTENT_TYPES,
    )
    return ParsedHostedAgentRequest[ChatOptions](messages=messages, options={})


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
