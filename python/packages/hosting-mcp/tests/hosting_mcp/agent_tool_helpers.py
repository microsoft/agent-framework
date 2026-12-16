# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

from collections.abc import Awaitable, Mapping, Sequence
from typing import Any

from agent_framework import (
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    FunctionInvocationLayer,
    Message,
    ResponseStream,
)


class RecordingClient(FunctionInvocationLayer, BaseChatClient[ChatOptions[None]]):
    """Record messages and return their latest text."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[str]] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool = False,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        async def get_response() -> ChatResponse:
            self.calls.append([message.text for message in messages])
            return ChatResponse(messages=Message("assistant", [f"response: {messages[-1].text}"]))

        return get_response()
