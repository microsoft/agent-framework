# Copyright (c) Microsoft. All rights reserved.

"""Map selected Responses request fields to agent run options with a custom input parser."""

from __future__ import annotations

import os

from agent_framework import Agent
from agent_framework.foundry import FoundryChatClient, FoundryChatOptions
from agent_framework_foundry_hosting import (
    ParsedHostedAgentRequest,
    ResponsesHostServer,
    ResponsesRequest,
)
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

load_dotenv()


async def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[FoundryChatOptions]:
    """Forward the caller's temperature; keep the agent's own output-token default."""
    options: FoundryChatOptions = {}
    temperature = request.request.get("temperature")
    if temperature is not None:
        options["temperature"] = temperature
    return ParsedHostedAgentRequest[FoundryChatOptions](messages=await request.get_input_messages(), options=options)


def main() -> None:
    agent = Agent(
        client=FoundryChatClient(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            model=os.environ.get("FOUNDRY_MODEL") or os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
            credential=DefaultAzureCredential(),
        ),
        instructions="Be concise.",
        default_options=FoundryChatOptions(max_tokens=256),
    )
    ResponsesHostServer(
        agent=agent,
        history_source="host_managed",
        parse_input=parse_input,
    ).run()


if __name__ == "__main__":
    main()
