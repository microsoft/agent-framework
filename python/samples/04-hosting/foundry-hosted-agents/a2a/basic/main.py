# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "agent-framework-foundry",
#     "agent-framework-foundry-hosting-a2a",
#     "azure-identity",
#     "python-dotenv",
# ]
# ///
# Copyright (c) Microsoft. All rights reserved.

"""Host an Agent Framework agent with the experimental Foundry A2A host.

The agent keeps its conversation in a MAF AgentSession per A2A context, streams text
artifacts, and pauses with ``input-required`` when a tool needs approval.
"""

from __future__ import annotations

import os
from typing import Annotated

from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from agent_framework import Agent, InMemoryHistoryProvider, tool
from agent_framework.foundry import A2AHostServer, FoundryChatClient, FoundryChatOptions
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from pydantic import Field

load_dotenv()


@tool(approval_mode="never_require")
def get_weather(location: Annotated[str, Field(description="The location to get the weather for.")]) -> str:
    """Get the weather for a location."""
    return f"The weather in {location} is sunny with a high of 22°C."


@tool(approval_mode="always_require")
def book_table(restaurant: str, people: int) -> str:
    """Book a restaurant table. A caller must approve each booking."""
    return f"Booked a table for {people} at {restaurant}."


def main() -> None:
    # 1. Create the agent. The host stores its AgentSession, so keep provider-managed storage off.
    agent = Agent[FoundryChatOptions](
        client=FoundryChatClient(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            model=os.environ.get("FOUNDRY_MODEL") or os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
            credential=DefaultAzureCredential(),
        ),
        instructions="You are a helpful travel assistant. Keep your answers brief.",
        tools=[get_weather, book_table],
        context_providers=[InMemoryHistoryProvider()],
        default_options={"store": False},
    )

    # 2. Describe the agent with a native A2A v1.0 card. Foundry rewrites the public card URL when hosted.
    card = AgentCard(
        name="travel-assistant",
        description="Answers weather questions and books restaurant tables.",
        version="1.0.0",
        default_input_modes=["text"],
        default_output_modes=["text"],
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(url="http://localhost:8088/a2a", protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        skills=[
            AgentSkill(
                id="travel",
                name="Travel assistant",
                description="Weather lookups and table bookings.",
                tags=["travel"],
            )
        ],
    )

    # 3. Serve the agent at POST /a2a and the card at /a2a/.well-known/agent-card.json.
    A2AHostServer(agent, agent_card=card).run()


if __name__ == "__main__":
    main()
