# Copyright (c) Microsoft. All rights reserved.

"""Host a Responses agent with a function tool that the caller runs.

The agent declares `get_device_battery` without an implementation. When the model calls it, the host
ends the turn with a `function_call` output item. The caller runs a matching local function and
continues the turn with a `function_call_output` input item, see `client.py`.

The default input policy rejects `function_call_output` with HTTP 400. `parse_input` opts in narrowly:
it accepts user text and tool results only, so a caller still cannot add system, developer or assistant
messages, tool calls, or attachments.

Environment variables:
    FOUNDRY_PROJECT_ENDPOINT: Microsoft Foundry project endpoint.
    FOUNDRY_MODEL: Model deployment name.
"""

from __future__ import annotations

import os

from agent_framework import Agent, ChatOptions, FunctionTool
from agent_framework.foundry import (
    FoundryChatClient,
    ParsedHostedAgentRequest,
    ResponsesHostServer,
    ResponsesRequest,
)
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

load_dotenv()

# No `func`: the host only declares the tool, so the model's call is handed to the caller.
get_device_battery = FunctionTool(
    name="get_device_battery",
    description="Get the battery level of the caller's device.",
    input_model={
        "type": "object",
        "properties": {"device": {"type": "string", "description": "The device name, for example 'phone'."}},
        "required": ["device"],
        "additionalProperties": False,
    },
)


def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[ChatOptions]:
    """Accept user text and the caller's tool results (`function_call_output`), nothing else."""
    # `function_call_output` arrives as a `tool` message with `function_result` content.
    messages = request.get_input_messages(
        allowed_roles={"user", "tool"},
        allowed_content_types={"text", "function_result"},
    )
    return ParsedHostedAgentRequest[ChatOptions](messages=messages, options={})


def main() -> None:
    client = FoundryChatClient(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        model=os.environ.get("FOUNDRY_MODEL") or os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
        credential=DefaultAzureCredential(),
    )
    agent = Agent(
        client=client,
        instructions="You are a helpful assistant. Use get_device_battery for battery questions.",
        tools=[get_device_battery],
    )

    # The host does not check that a tool result answers a call it handed out. That is acceptable here
    # because this agent has no tools that the host runs itself.
    server = ResponsesHostServer(agent=agent, parse_input=parse_input, history_source="host_managed")
    server.run()


if __name__ == "__main__":
    main()
