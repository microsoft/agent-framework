# Copyright (c) Microsoft. All rights reserved.

"""Helpers for the A2AExecutor caller-scoped session tests."""

from typing import Any

from a2a.auth.user import User
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Part, Role, SendMessageRequest, Task
from a2a.types import Message as A2AMessage
from agent_framework import BaseChatClient, ChatResponse, Content, Message, SupportsAgentRun
from agent_framework.a2a import A2AExecutor


class NamedUser(User):
    """An A2A user with a fixed authentication state and user name."""

    def __init__(self, name: str, *, authenticated: bool = True) -> None:
        self._name = name
        self._authenticated = authenticated

    @property
    def is_authenticated(self) -> bool:
        return self._authenticated

    @property
    def user_name(self) -> str:
        return self._name


class RecordingEchoChatClient(BaseChatClient):
    """A chat client that records the text of every model input and echoes it back."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[str]] = []

    def _inner_get_response(self, *, messages: Any, stream: bool, options: Any, **kwargs: Any) -> Any:
        texts = [message.text for message in messages if message.text]
        self.calls.append(texts)

        async def respond() -> ChatResponse:
            return ChatResponse(messages=[Message(role="assistant", contents=[Content.from_text(" | ".join(texts))])])

        return respond()


def build_handler(agent: SupportsAgentRun) -> DefaultRequestHandler:
    """Return the documented A2AExecutor and DefaultRequestHandler composition for ``agent``."""
    card = AgentCard(
        name="session-scope-test",
        description="session-scope-test",
        version="1",
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text"],
        default_output_modes=["text"],
        supported_interfaces=[
            AgentInterface(url="http://localhost:9999/", protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        skills=[AgentSkill(id="test", name="test", description="test", tags=["test"])],
    )
    return DefaultRequestHandler(agent_executor=A2AExecutor(agent), task_store=InMemoryTaskStore(), agent_card=card)


async def send_message(
    handler: DefaultRequestHandler, call_context: ServerCallContext, text: str, context_id: str | None = None
) -> Task:
    """Send one message/send request as the caller of ``call_context`` and return the resulting task."""
    message = A2AMessage(message_id=f"{context_id}-{text}", role=Role.ROLE_USER, parts=[Part(text=text)])
    if context_id is not None:
        message.context_id = context_id
    result = await handler.on_message_send(SendMessageRequest(message=message), call_context)
    assert isinstance(result, Task)
    return result
