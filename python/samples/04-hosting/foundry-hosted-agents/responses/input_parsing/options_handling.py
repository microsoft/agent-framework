# Copyright (c) Microsoft. All rights reserved.

# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "agent-framework-foundry",
#     "agent-framework-foundry-hosting-responses",
#     "azure-identity",
#     "python-dotenv",
# ]
# ///

"""Pass through and rewrite selected Responses generation options."""

from __future__ import annotations

import os

from agent_framework import Agent
from agent_framework.foundry import (
    FoundryChatClient,
    FoundryChatOptions,
    ParsedHostedAgentRequest,
    ResponsesHostServer,
    ResponsesRequest,
)
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

load_dotenv()

MAX_OUTPUT_TOKENS = 512


def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[FoundryChatOptions]:
    """Pass through temperature and cap a supplied output-token limit."""
    options: FoundryChatOptions = {}

    temperature = request.options.get("temperature")
    if temperature is not None:
        options["temperature"] = temperature

    max_tokens = request.options.get("max_tokens")
    if max_tokens is not None:
        options["max_tokens"] = min(max_tokens, MAX_OUTPUT_TOKENS)

    return ParsedHostedAgentRequest(
        messages=request.get_input_messages(allowed_roles={"user"}),
        options=options,
    )


def main() -> None:
    agent = Agent(
        client=FoundryChatClient(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            model=os.environ["FOUNDRY_MODEL"],
            credential=DefaultAzureCredential(),
        ),
        instructions="Be concise.",
        default_options=FoundryChatOptions(temperature=0.2, max_tokens=256),
    )
    ResponsesHostServer(agent=agent, parse_input=parse_input).run()


if __name__ == "__main__":
    main()
