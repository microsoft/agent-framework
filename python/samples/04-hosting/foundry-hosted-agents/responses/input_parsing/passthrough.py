# Copyright (c) Microsoft. All rights reserved.

"""Accept every Responses input item the standard conversion supports.

By default, `ResponsesHostServer` rejects input other than user messages and approval replies. This
parser opts in to everything: system and developer messages, assistant turns, tool calls and tool
results all reach the model exactly as the caller sent them.

Use it only when every caller is trusted to write the transcript, for example another service of
yours that replays a full conversation on each request. A caller that controls these items can
override the agent's instructions and invent tool results. The explicit `None` also disables the
default attachment URI scheme policy.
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


def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[ChatOptions]:
    """Convert the whole turn without filtering roles, item types, or content."""
    return ParsedHostedAgentRequest[ChatOptions](
        messages=request.get_input_messages(allowed_uri_schemes=None),
        options={},
    )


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
