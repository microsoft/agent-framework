# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from agent_framework import (
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    ResponseStream,
)


class RecordingChatClient(BaseChatClient[ChatOptions[Any]]):
    """A local chat client that records each request and returns a fixed response."""

    def __init__(
        self,
        *,
        block_first_response: bool = False,
        fail_calls: set[int] | None = None,
        cancel_calls: set[int] | None = None,
    ) -> None:
        super().__init__()
        self.calls: list[list[tuple[str, str]]] = []
        self.block_first_response = block_first_response
        self.fail_calls = fail_calls or set()
        self.cancel_calls = cancel_calls or set()
        self.first_response_started = asyncio.Event()
        self.release_first_response = asyncio.Event()
        if not block_first_response:
            self.release_first_response.set()

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool = False,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Any:
        del options, kwargs
        self.calls.append([(message.role, message.text) for message in messages])
        call_number = len(self.calls)
        response_id = f"response-{call_number}"

        async def _wait_or_fail() -> None:
            if call_number == 1 and self.block_first_response:
                self.first_response_started.set()
                await self.release_first_response.wait()
            if call_number in self.cancel_calls:
                raise asyncio.CancelledError
            if call_number in self.fail_calls:
                raise RuntimeError("controlled local test failure")

        if stream:

            async def _stream() -> AsyncIterator[ChatResponseUpdate]:
                await _wait_or_fail()
                yield ChatResponseUpdate(
                    role="assistant",
                    contents=[Content.from_text(text="ok")],
                    response_id=response_id,
                )

            return ResponseStream(_stream(), finalizer=ChatResponse.from_updates)

        async def _response() -> ChatResponse:
            await _wait_or_fail()
            return ChatResponse(messages=[Message(role="assistant", contents=["ok"])], response_id=response_id)

        return _response()
