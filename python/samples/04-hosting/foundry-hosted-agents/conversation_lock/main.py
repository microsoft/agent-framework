# /// script
# dependencies = ["agent-framework-foundry-hosting-responses", "agent-framework-foundry-hosting-invocations", "httpx"]
# ///
# Copyright (c) Microsoft. All rights reserved.

"""Show the same-process `conversation_locked` rejection for overlapping turns, then a safe resend.

The hosts allow one turn at a time per conversation. This model-free demo drives a Responses host
and an Invocations host in-process. A gated chat client holds the first turn open, so a second turn on
the same named Responses `conversation`, or on the same Invocations sandbox (`agent_session_id`), is
rejected with HTTP 400 `conversation_locked` before it runs. Once the first turn completes, the rejected
turn is sent again unchanged and succeeds.

Key components:
- `GatedChatClient`: a deterministic chat client that echoes the last user message once released.
- `ResponsesHostServer` and `InvocationsHostServer`: the same hosts as the Basic samples, called through
  `httpx.ASGITransport` instead of a network port.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
from typing import Any

import httpx
from agent_framework import (
    Agent,
    BaseChatClient,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    ResponseStream,
)
from agent_framework.foundry import (
    InvalidHostedRequest,
    InvocationsHostServer,
    ParsedHostedAgentRequest,
    ResponsesHostServer,
)
from starlette.requests import Request

# Skip the AgentServer SDK's console logging and telemetry export so the demo output stays readable.
QUIET = {"configure_observability": None}


class GatedChatClient(BaseChatClient):
    """Echo the last message, but only after `release` is set, so a turn can be held open."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        text = f"echo: {messages[-1].text}"

        async def wait_for_release() -> None:
            self.started.set()
            await self.release.wait()

        async def updates() -> AsyncIterator[ChatResponseUpdate]:
            await wait_for_release()
            yield ChatResponseUpdate(role="assistant", contents=[Content.from_text(text)])

        if stream:
            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

        async def response() -> ChatResponse:
            await wait_for_release()
            return ChatResponse(messages=[Message("assistant", [text])])

        return response()


async def parse_invocation(request: Request) -> ParsedHostedAgentRequest[Any]:
    """Accept the Invocations Basic sample's `{"prompt": "..."}` body."""
    payload = await request.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("prompt"), str):
        raise InvalidHostedRequest("prompt must be a string.")
    return ParsedHostedAgentRequest[Any](messages=payload["prompt"], options={})


def describe(label: str, response: httpx.Response) -> None:
    body = response.json()
    if response.status_code != 200:
        print(f"  {label}: HTTP {response.status_code} {body['error']['code']}")
    elif "response" in body:
        print(f"  {label}: HTTP 200 {body['response']!r}")
    else:
        print(f"  {label}: HTTP 200 {body['output'][0]['content'][0]['text']!r}")


async def overlap_then_resend(
    chat_client: GatedChatClient,
    send: Callable[[str], Coroutine[Any, Any, httpx.Response]],
) -> None:
    # 1. Start the first turn; the gated client holds it open.
    first = asyncio.create_task(send("first"))
    await chat_client.started.wait()

    # 2. A second turn on the same conversation is rejected before it runs.
    describe("overlapping second turn", await send("second"))

    # 3. Let the first turn finish. The host releases the lock before it returns.
    chat_client.release.set()
    describe("first turn", await first)

    # 4. The rejected turn never ran, so resending it unchanged is safe.
    describe("resent second turn", await send("second"))


async def responses_demo() -> None:
    print("Responses: two turns on the same named conversation")
    chat_client = GatedChatClient()
    server = ResponsesHostServer(
        agent=Agent(client=chat_client, instructions="Echo the user."), agent_server_kwargs=QUIET
    )
    # A named conversation is the lock key, scoped to the user. A bare previous_response_id is not
    # locked: two turns may legally continue (fork) the same earlier response.
    conversation = f"conv_{uuid.uuid4().hex}"
    headers = {"x-agent-user-id": "local-user"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://localhost") as client:

        async def send(text: str) -> httpx.Response:
            body = {"input": text, "conversation": conversation, "store": True}
            return await client.post("/responses", headers=headers, json=body)

        await overlap_then_resend(chat_client, send)


async def invocations_demo() -> None:
    print("Invocations: two turns in the same sandbox session")
    chat_client = GatedChatClient()
    agent = Agent(client=chat_client, instructions="Echo the user.")
    server = InvocationsHostServer(agent, parse_input=parse_invocation, agent_server_kwargs=QUIET)
    # Locally, the agent_session_id query parameter names the sandbox; in Foundry the platform routes by it.
    session = f"sandbox-{uuid.uuid4().hex}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://localhost") as client:

        async def send(text: str) -> httpx.Response:
            return await client.post("/invocations", params={"agent_session_id": session}, json={"prompt": text})

        await overlap_then_resend(chat_client, send)


async def main() -> None:
    await responses_demo()
    await invocations_demo()


if __name__ == "__main__":
    asyncio.run(main())

"""
Sample output:

Responses: two turns on the same named conversation
  overlapping second turn: HTTP 400 conversation_locked
  first turn: HTTP 200 'echo: first'
  resent second turn: HTTP 200 'echo: second'
Invocations: two turns in the same sandbox session
  overlapping second turn: HTTP 400 conversation_locked
  first turn: HTTP 200 'echo: first'
  resent second turn: HTTP 200 'echo: second'
"""
