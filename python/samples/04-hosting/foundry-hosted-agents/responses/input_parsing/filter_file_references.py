# Copyright (c) Microsoft. All rights reserved.

"""Accept user messages, but remove references to stored files and remote URLs.

The default parser passes `file_id`, `image_url` and `file_url` content through to the model
provider, which reads them with the agent's identity. A caller who knows a file ID in the agent's
project can therefore ask the model to read that file. This parser keeps user text and inline
(`data:`) images and files, and rejects anything the provider would have to fetch.
"""

from __future__ import annotations

import os

from agent_framework import Agent, ChatOptions, Content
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


def is_accepted(content: Content) -> bool:
    """Accept text and inline data; reject hosted files and remote URLs."""
    # `hosted_file` is a file ID, and `uri` is a URL the provider fetches. Inline `data:` content
    # has the type `data`, so it carries its own bytes and names nothing in the project.
    return content.type in ("text", "data")


async def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[ChatOptions]:
    """Keep user messages whose content the provider does not have to fetch."""
    messages = await request.get_input_messages()
    for message in messages:
        if message.role != "user":
            raise InvalidHostedRequest("Only user messages are accepted.")
        if not all(is_accepted(content) for content in message.contents):
            # Reject rather than silently drop, so the caller knows the file was not read.
            raise InvalidHostedRequest("File IDs and remote URLs are not accepted; send the content inline.")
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
