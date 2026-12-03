# Copyright (c) Microsoft. All rights reserved.

from typing import Literal, TypedDict

from agent_framework import AgentResponse, AgentResponseUpdate, Content
from hypothesis import strategies as st


class InputMessage(TypedDict):
    """Describe consecutive chunks belonging to a single logical message."""

    role: Literal["assistant", "user"]
    chunks: list[str]


class Scenario(TypedDict):
    """Describe a stream in terms shared by the Python and .NET adapters."""

    agentId: str
    responseId: str
    messages: list[InputMessage]


scenarios = st.fixed_dictionaries(
    {
        "agentId": st.uuids().map(str),
        "responseId": st.uuids().map(str),
        "messages": st.lists(
            st.fixed_dictionaries(
                {
                    "role": st.sampled_from(("assistant", "user")),
                    "chunks": st.lists(st.text(max_size=32), min_size=1, max_size=5),
                }
            ),
            max_size=5,
        ),
    }
)


def python_response(scenario: Scenario) -> dict[str, object]:
    """Aggregate public agent updates and project only shared response fields."""
    response = AgentResponse.from_updates(
        [
            AgentResponseUpdate(
                agent_id=scenario["agentId"],
                response_id=scenario["responseId"],
                message_id=f"message-{index}",
                role=message["role"],
                contents=[Content.from_text(chunk)],
            )
            for index, message in enumerate(scenario["messages"])
            for chunk in message["chunks"]
        ]
    )
    return {
        "agentId": response.agent_id,
        "responseId": response.response_id,
        "messages": [
            {"messageId": message.message_id, "role": message.role, "text": message.text}
            for message in response.messages
        ],
    }
