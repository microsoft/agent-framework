# Copyright (c) Microsoft. All rights reserved.

"""Helpers for A2A agent tests."""

import json
from uuid import uuid4

import httpx
from a2a.types import AgentCard, AgentInterface, Part
from a2a.types import Message as A2AMessage
from a2a.types import Role as A2ARole
from google.protobuf.json_format import MessageToDict


def _card(*urls: str, binding: str = "JSONRPC") -> AgentCard:
    return AgentCard(
        name="Remote Agent",
        supported_interfaces=[AgentInterface(url=url, protocol_binding=binding) for url in urls],
    )


def _jsonrpc_reply(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content)
    message = A2AMessage(message_id=str(uuid4()), role=A2ARole.ROLE_AGENT, parts=[Part(text="pong")])
    result = {"message": MessageToDict(message)}
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})
