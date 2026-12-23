# Copyright (c) Microsoft. All rights reserved.

"""A2AExecutor must not let one hosted workflow carry history from one A2A context into another."""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
)
from a2a.types import Message as A2AMessage
from a2a_workflow_test_helpers import (  # pyright: ignore[reportMissingImports]  # pyrefly: ignore[missing-import]  # ty: ignore[import-not-found]
    agent_texts,
)
from agent_framework import (
    Agent,
    AgentExecutor,
    BaseChatClient,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    SupportsAgentRun,
    WorkflowBuilder,
    WorkflowExecutor,
)
from agent_framework.a2a import A2AExecutor
from pytest import fixture, mark, raises

from agent_framework_a2a._a2a_executor import CONTEXT_CONFLICT_MESSAGE
from agent_framework_a2a._workflow_ownership import IdentityOwners, claim_workflow_agent

SECRET = "VICTIM_SECRET_8f21"
OTHER_TEXT = "other context asks for history"

SendMessage = Callable[[DefaultRequestHandler, str, str], Awaitable[Task]]


@fixture
def make_client() -> Callable[[], Any]:
    """Return a factory for a chat client that records each model input and echoes the user messages."""

    class RecordingEchoChatClient(BaseChatClient):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[list[tuple[str, str]]] = []

        def _inner_get_response(self, *, messages: Any, stream: bool, options: Any, **kwargs: Any) -> Any:
            observed = [(str(message.role), message.text) for message in messages]
            self.calls.append(observed)
            user_text = " | ".join(text for role, text in observed if role == "user")
            if stream:

                async def updates() -> AsyncIterator[ChatResponseUpdate]:
                    yield ChatResponseUpdate(contents=[Content.from_text(user_text)], role="assistant")

                return self._build_response_stream(updates())

            async def respond() -> ChatResponse:
                return ChatResponse(messages=[Message(role="assistant", contents=[Content.from_text(user_text)])])

            return respond()

    return RecordingEchoChatClient


@fixture
def make_handler() -> Callable[..., DefaultRequestHandler]:
    """Return a factory for the documented singleton A2AExecutor and DefaultRequestHandler composition."""

    def build(agent: SupportsAgentRun, *, stream: bool = False) -> DefaultRequestHandler:
        card = AgentCard(
            name="workflow-context-test",
            description="workflow-context-test",
            version="1",
            capabilities=AgentCapabilities(streaming=stream),
            default_input_modes=["text"],
            default_output_modes=["text"],
            supported_interfaces=[
                AgentInterface(url="http://localhost:9999/", protocol_binding="JSONRPC", protocol_version="1.0")
            ],
            skills=[AgentSkill(id="test", name="test", description="test", tags=["test"])],
        )
        return DefaultRequestHandler(
            agent_executor=A2AExecutor(agent, stream=stream), task_store=InMemoryTaskStore(), agent_card=card
        )

    return build


@fixture
def send() -> SendMessage:
    """Return a coroutine function that sends one message/send request in a given context."""

    async def send_message(handler: DefaultRequestHandler, context_id: str, text: str) -> Task:
        message = A2AMessage(
            message_id=f"{context_id}-{text}", context_id=context_id, role=Role.ROLE_USER, parts=[Part(text=text)]
        )
        result = await handler.on_message_send(SendMessageRequest(message=message), ServerCallContext())
        assert isinstance(result, Task)
        return result

    return send_message


@mark.parametrize("location", ["direct", "nested-agent", "workflow", "run-options", "run-tools"])
def test_executor_rejects_configured_workflow_tools(make_client: Callable[[], Any], location: str) -> None:
    workflow = WorkflowBuilder(start_executor=Agent(client=make_client(), name="inner")).build().as_agent("workflow")
    workflow_tool = workflow.as_tool(name="workflow_tool")
    agent = Agent(client=make_client(), tools=[workflow_tool])
    host: SupportsAgentRun = agent
    run_kwargs: dict[str, Any] = {}
    if location == "nested-agent":
        host = Agent(client=make_client(), tools=[agent.as_tool(name="delegate")])
    elif location == "workflow":
        host = WorkflowBuilder(start_executor=agent).build().as_agent("host")
    elif location == "run-options":
        host = Agent(client=make_client())
        run_kwargs = {"options": {"tools": [workflow_tool]}}
    elif location == "run-tools":
        host = Agent(client=make_client())
        run_kwargs = {"tools": workflow_tool}

    with raises(ValueError, match="WorkflowAgent exposed as a tool.*workflow_tool"):
        A2AExecutor(host, run_kwargs=run_kwargs)


async def test_executor_rejects_workflow_tool_added_after_construction(
    make_client: Callable[[], Any], make_handler: Callable[..., DefaultRequestHandler], send: SendMessage
) -> None:
    client = make_client()
    delegate = Agent(client=make_client(), name="delegate")
    host = Agent(client=client, tools=[delegate.as_tool(name="delegate_tool")])
    handler = make_handler(host)
    workflow = WorkflowBuilder(start_executor=Agent(client=make_client(), name="inner")).build().as_agent("workflow")
    delegate.default_options["tools"] = [workflow.as_tool(name="internal_workflow_tool")]

    result = await send(handler, "one-context", "hello")

    assert result.status.state == TaskState.TASK_STATE_FAILED
    assert [part.text for part in result.status.message.parts] == [
        "A2AExecutor does not support a WorkflowAgent exposed as a tool."
    ]
    assert client.calls == []


@mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
async def test_shared_workflow_agent_refuses_second_context(
    make_client: Callable[[], Any], make_handler: Callable[..., DefaultRequestHandler], send: SendMessage, stream: bool
) -> None:
    """A second A2A context fails before the model runs and never receives the first context's history."""
    client = make_client()
    workflow_agent = WorkflowBuilder(start_executor=Agent(client=client, name="inner")).build().as_agent("shared")
    handler = make_handler(workflow_agent, stream=stream)

    first = await send(handler, "victim-context", SECRET)
    second = await send(handler, "attacker-context", OTHER_TEXT)

    assert first.status.state == TaskState.TASK_STATE_COMPLETED
    assert second.status.state == TaskState.TASK_STATE_FAILED
    assert [part.text for part in second.status.message.parts] == [CONTEXT_CONFLICT_MESSAGE]
    assert len(client.calls) == 1
    assert all(SECRET not in text for text in agent_texts(second))


async def test_shared_workflow_agent_keeps_history_within_one_context(
    make_client: Callable[[], Any], make_handler: Callable[..., DefaultRequestHandler], send: SendMessage
) -> None:
    """Multi-turn history in the same A2A context keeps working."""
    client = make_client()
    workflow_agent = WorkflowBuilder(start_executor=Agent(client=client, name="inner")).build().as_agent("shared")
    handler = make_handler(workflow_agent)

    await send(handler, "one-context", SECRET)
    follow_up = await send(handler, "one-context", "follow-up")

    assert follow_up.status.state == TaskState.TASK_STATE_COMPLETED
    assert client.calls[-1] == [("user", SECRET), ("assistant", SECRET), ("user", "follow-up")]


async def test_workflow_agent_per_context_serves_each_context(
    make_client: Callable[[], Any], make_handler: Callable[..., DefaultRequestHandler], send: SendMessage
) -> None:
    """A separate workflow and executor per context isolates the contexts and serves both."""
    handlers: list[DefaultRequestHandler] = []
    clients: list[Any] = []
    for _ in range(2):
        client = make_client()
        clients.append(client)
        workflow = WorkflowBuilder(start_executor=Agent(client=client, name="inner")).build()
        handlers.append(make_handler(workflow.as_agent("per-context")))

    await send(handlers[0], "victim-context", SECRET)
    other = await send(handlers[1], "attacker-context", OTHER_TEXT)

    assert other.status.state == TaskState.TASK_STATE_COMPLETED
    assert clients[1].calls == [[("user", OTHER_TEXT)]]


async def test_plain_agent_serves_several_contexts(
    make_client: Callable[[], Any], make_handler: Callable[..., DefaultRequestHandler], send: SendMessage
) -> None:
    """An agent that keeps its state in the per-context session is not bound to a context."""
    client = make_client()
    handler = make_handler(Agent(client=client, name="plain"))

    await send(handler, "victim-context", SECRET)
    other = await send(handler, "attacker-context", OTHER_TEXT)

    assert other.status.state == TaskState.TASK_STATE_COMPLETED
    assert client.calls[-1] == [("user", OTHER_TEXT)]


def test_claim_binds_executors_of_nested_workflows(make_client: Callable[[], Any]) -> None:
    """Executors in a WorkflowExecutor sub-workflow and behind a wrapped WorkflowAgent are bound too."""
    sub_workflow = WorkflowBuilder(start_executor=Agent(client=make_client(), name="sub")).build()
    inner_agent = WorkflowBuilder(start_executor=Agent(client=make_client(), name="deep")).build().as_agent("inner")
    sub_executor = WorkflowExecutor(sub_workflow, id="sub-workflow")
    wrapped = AgentExecutor(inner_agent, id="wrapped")
    outer = WorkflowBuilder(start_executor=wrapped).add_edge(wrapped, sub_executor).build().as_agent("outer")
    assert claim_workflow_agent(outer, "context-a")

    assert not claim_workflow_agent(sub_workflow.as_agent("sub-alone"), "context-b")
    assert not claim_workflow_agent(inner_agent, "context-b")
    assert claim_workflow_agent(inner_agent, "context-a")


def test_claim_refuses_workflow_sharing_a_session_with_another_context(make_client: Callable[[], Any]) -> None:
    """Two workflows whose executors share one AgentSession cannot serve different contexts."""
    agent = Agent(client=make_client(), name="inner")
    session = agent.create_session()
    first = WorkflowBuilder(start_executor=AgentExecutor(agent, session=session, id="a")).build().as_agent("first")
    second = WorkflowBuilder(start_executor=AgentExecutor(agent, session=session, id="b")).build().as_agent("second")

    assert claim_workflow_agent(first, "context-a")
    assert not claim_workflow_agent(second, "context-b")
    assert claim_workflow_agent(second, "context-a")


def test_claim_ignores_agents_without_a_workflow(make_client: Callable[[], Any]) -> None:
    """A plain agent needs no claim."""
    agent = Agent(client=make_client(), name="plain")

    assert claim_workflow_agent(agent, "context-a")
    assert claim_workflow_agent(agent, "context-b")


def test_identity_owners_uses_identity_and_forgets_collected_objects() -> None:
    """Equal or unhashable objects stay apart, and a collected object leaves no entry."""

    class Unhashable:
        __hash__ = None  # type: ignore[assignment]

        def __eq__(self, other: object) -> bool:
            return True

    owners = IdentityOwners()
    first, second = Unhashable(), Unhashable()
    owners.bind(first, "context-a")

    assert owners.owner_of(first) == "context-a"
    assert owners.owner_of(second) is None

    del first
    assert len(owners) == 0
