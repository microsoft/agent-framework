# Copyright (c) Microsoft. All rights reserved.

"""Helpers for function-invocation tests."""

from agent_framework import (
    AgentSession,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Message,
    SupportsChatGetResponse,
)


async def run_chat_response(
    client: SupportsChatGetResponse,
    messages: list[Message],
    *,
    streaming: bool,
    options: ChatOptions,
    session: AgentSession,
    updates: list[ChatResponseUpdate],
) -> ChatResponse:
    """Run one scripted chat response and collect its streaming updates, if any."""
    if not streaming:
        return await client.get_response(messages, options=options, client_kwargs={"session": session})
    stream = client.get_response(messages, stream=True, options=options, client_kwargs={"session": session})
    updates.extend([update async for update in stream])
    return await stream.get_final_response()
