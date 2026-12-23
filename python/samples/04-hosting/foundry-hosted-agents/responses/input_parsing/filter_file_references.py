# Copyright (c) Microsoft. All rights reserved.

"""Accept user messages, but remove references to stored files and remote URLs.

The host passes `file_id`, `image_url` and `file_url` content through to the model provider, which
reads them with the agent's identity. A caller who knows a file ID in the agent's project can
therefore ask the model to read that file. This parser keeps user text and inline (`data:`) images
and files, and drops anything the provider would have to fetch. Dropping one disallowed reference
still runs the turn with the rest of the input; a request with nothing acceptable left is rejected.
"""

from __future__ import annotations

import os

from agent_framework import Agent, ChatOptions
from agent_framework.foundry import (
    FoundryChatClient,
    InvalidHostedRequest,
    ParsedHostedAgentRequest,
    ResponsesHostServer,
    ResponsesRequest,
)
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

load_dotenv()


def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[ChatOptions]:
    """Keep user messages whose content the provider does not have to fetch."""
    # "warn" drops each disallowed message or content item and logs the counts instead of
    # rejecting the request. Use the default, on_disallowed="raise", to reject the whole request.
    messages = request.get_input_messages(
        allowed_roles={"user"},
        allowed_content_types={"text", "data"},
        on_disallowed="warn",
    )
    if not messages:
        # Everything was dropped; do not run the agent on an empty turn.
        raise InvalidHostedRequest("Input must contain user text or inline data; file IDs and URLs are not accepted.")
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
