# Copyright (c) Microsoft. All rights reserved.

"""Tests for AgentExecutor handling of tool calls and results in streaming mode."""

from collections.abc import AsyncIterable, Awaitable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Never, cast, overload

import pytest

from agent_framework import (
    Agent,
    AgentExecutor,
    AgentExecutorResponse,
    AgentResponse,
    AgentResponseUpdate,
    AgentRunInputs,
    AgentSession,
    BaseAgent,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    ComputerSafetyCheck,
    Content,
    FileHistoryProvider,
    FunctionTool,
    InMemoryCheckpointStorage,
    InMemoryHistoryProvider,
    Message,
    RawAgent,
    ResponseStream,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowEvent,
    WorkflowExecutor,
    executor,
    tool,
)
from agent_framework._clients import BaseChatClient
from agent_framework._tools import FunctionInvocationLayer
from agent_framework._types import _get_operation_state, _set_operation_state
from agent_framework.exceptions import AgentInvalidResponseException


class _ToolCallingAgent(BaseAgent):
    """Mock agent that simulates tool calls and results in streaming mode."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = ...,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = ...,
        *,
        stream: Literal[True],
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        if stream:
            return ResponseStream(self._run_stream_impl(), finalizer=AgentResponse.from_updates)

        async def _run() -> AgentResponse[Any]:
            return AgentResponse(messages=[Message("assistant", ["done"])])

        return _run()

    async def _run_stream_impl(self) -> AsyncIterable[AgentResponseUpdate]:
        """Simulate streaming with tool calls and results."""
        # First update: some text
        yield AgentResponseUpdate(
            contents=[Content.from_text(text="Let me search for that...")],
            role="assistant",
        )

        # Second update: tool call (no text!)
        yield AgentResponseUpdate(
            contents=[
                Content.from_function_call(
                    call_id="call_123",
                    name="search",
                    arguments={"query": "weather"},
                )
            ],
            role="assistant",
        )

        # Third update: tool result (no text!)
        yield AgentResponseUpdate(
            contents=[
                Content.from_function_result(
                    call_id="call_123",
                    result={"temperature": 72, "condition": "sunny"},
                )
            ],
            role="tool",
        )

        # Fourth update: final text response
        yield AgentResponseUpdate(
            contents=[Content.from_text(text="The weather is sunny, 72°F.")],
            role="assistant",
        )


async def test_agent_executor_emits_tool_calls_in_streaming_mode() -> None:
    """Test that AgentExecutor emits updates containing FunctionCallContent and FunctionResultContent."""
    # Arrange
    agent = _ToolCallingAgent(id="tool_agent", name="ToolAgent")
    agent_exec = AgentExecutor(agent, id="tool_exec")

    workflow = WorkflowBuilder(start_executor=agent_exec).build()

    # Act: run in streaming mode
    events: list[WorkflowEvent[AgentResponseUpdate]] = []
    async for event in workflow.run("What's the weather?", stream=True):
        if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
            events.append(event)

    # Assert: we should receive 4 events (text, function call, function result, text)
    assert len(events) == 4, f"Expected 4 events, got {len(events)}"

    # First event: text update
    assert events[0].data is not None
    assert events[0].data.contents[0].type == "text"
    assert events[0].data.contents[0].text is not None
    assert "Let me search" in events[0].data.contents[0].text

    # Second event: function call
    assert events[1].data is not None
    assert events[1].data.contents[0].type == "function_call"
    func_call = events[1].data.contents[0]
    assert func_call.call_id == "call_123"
    assert func_call.name == "search"

    # Third event: function result
    assert events[2].data is not None
    assert events[2].data.contents[0].type == "function_result"
    func_result = events[2].data.contents[0]
    assert func_result.call_id == "call_123"

    # Fourth event: final text
    assert events[3].data is not None
    assert events[3].data.contents[0].type == "text"
    assert events[3].data.contents[0].text is not None
    assert "sunny" in events[3].data.contents[0].text


@tool(approval_mode="always_require")
def mock_tool_requiring_approval(query: str) -> str:
    """Mock tool that requires approval before execution."""
    return f"Executed tool with query: {query}"


class MockChatClient(FunctionInvocationLayer[Any], BaseChatClient[Any]):
    """Simple implementation of a chat client with function invocation support.

    This mock uses the proper layer hierarchy:
    - FunctionInvocationLayer.get_response intercepts calls and handles tool invocation
    - BaseChatClient.get_response prepares messages and calls _inner_get_response
    - _inner_get_response provides the actual mock responses
    """

    def __init__(self, parallel_request: bool = False) -> None:
        FunctionInvocationLayer.__init__(self)
        BaseChatClient.__init__(self)
        self._iteration: int = 0
        self._parallel_request: bool = parallel_request

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        """Provide mock responses for the function invocation layer."""
        if stream:
            return self._build_response_stream(self._stream_response())

        async def _get_response() -> ChatResponse:
            return self._create_response()

        return _get_response()

    def _create_response(self) -> ChatResponse:
        """Create a mock response based on iteration count."""
        if self._iteration == 0:
            if self._parallel_request:
                response = ChatResponse(
                    messages=Message(
                        "assistant",
                        [
                            Content.from_function_call(
                                call_id="1", name="mock_tool_requiring_approval", arguments='{"query": "test"}'
                            ),
                            Content.from_function_call(
                                call_id="2", name="mock_tool_requiring_approval", arguments='{"query": "test"}'
                            ),
                        ],
                    )
                )
            else:
                response = ChatResponse(
                    messages=Message(
                        "assistant",
                        [
                            Content.from_function_call(
                                call_id="1", name="mock_tool_requiring_approval", arguments='{"query": "test"}'
                            )
                        ],
                    )
                )
        else:
            response = ChatResponse(messages=Message("assistant", ["Tool executed successfully."]))

        self._iteration += 1
        return response

    async def _stream_response(self) -> AsyncIterable[ChatResponseUpdate]:
        """Generate mock streaming responses."""
        if self._iteration == 0:
            if self._parallel_request:
                yield ChatResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            call_id="1", name="mock_tool_requiring_approval", arguments='{"query": "test"}'
                        ),
                        Content.from_function_call(
                            call_id="2", name="mock_tool_requiring_approval", arguments='{"query": "test"}'
                        ),
                    ],
                    role="assistant",
                )
            else:
                yield ChatResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            call_id="1", name="mock_tool_requiring_approval", arguments='{"query": "test"}'
                        )
                    ],
                    role="assistant",
                )
        else:
            yield ChatResponseUpdate(contents=[Content.from_text(text="Tool executed ")], role="assistant")
            yield ChatResponseUpdate(contents=[Content.from_text(text="successfully.")], role="assistant")

        self._iteration += 1


@executor(id="test_executor")
async def test_executor(agent_executor_response: AgentExecutorResponse, ctx: WorkflowContext[Never, str]) -> None:  # type: ignore[valid-type]
    await ctx.yield_output(agent_executor_response.agent_response.text)


async def test_agent_executor_tool_call_with_approval() -> None:
    """Test that AgentExecutor handles tool calls requiring approval."""
    # Arrange
    agent = Agent(
        client=MockChatClient(),
        name="ApprovalAgent",
        tools=[mock_tool_requiring_approval],
    )

    workflow = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()

    # Act
    events = await workflow.run("Invoke tool requiring approval")

    # Assert
    assert len(events.get_request_info_events()) == 1
    approval_request = events.get_request_info_events()[0]
    assert approval_request.data.type == "function_approval_request"
    assert approval_request.data.function_call.name == "mock_tool_requiring_approval"
    assert approval_request.data.function_call.arguments == '{"query": "test"}'

    # Act
    events = await workflow.run(
        responses={approval_request.request_id: approval_request.data.to_function_approval_response(True)}
    )

    # Assert
    final_response = events.get_outputs()
    assert len(final_response) == 1
    assert final_response[0] == "Tool executed successfully."


async def test_agent_executor_tool_call_with_approval_streaming() -> None:
    """Test that AgentExecutor handles tool calls requiring approval in streaming mode."""
    # Arrange
    agent = Agent(
        client=MockChatClient(),
        name="ApprovalAgent",
        tools=[mock_tool_requiring_approval],
    )

    workflow = WorkflowBuilder(start_executor=agent).add_edge(agent, test_executor).build()

    # Act
    request_info_events: list[WorkflowEvent] = []
    async for event in workflow.run("Invoke tool requiring approval", stream=True):
        if event.type == "request_info":
            request_info_events.append(event)

    # Assert
    assert len(request_info_events) == 1
    approval_request = request_info_events[0]
    assert approval_request.data.type == "function_approval_request"
    assert approval_request.data.function_call.name == "mock_tool_requiring_approval"
    assert approval_request.data.function_call.arguments == '{"query": "test"}'

    # Act
    output: str | None = None
    async for event in workflow.run(
        stream=True, responses={approval_request.request_id: approval_request.data.to_function_approval_response(True)}
    ):
        if event.type == "output":
            output = event.data

    # Assert
    assert output is not None
    assert output == "Tool executed successfully."


async def test_agent_executor_parallel_tool_call_with_approval() -> None:
    """Test that AgentExecutor handles parallel tool calls requiring approval."""
    # Arrange
    agent = Agent(
        client=MockChatClient(parallel_request=True),
        name="ApprovalAgent",
        tools=[mock_tool_requiring_approval],
    )

    workflow = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()

    # Act
    events = await workflow.run("Invoke tool requiring approval")

    # Assert
    assert len(events.get_request_info_events()) == 2
    for approval_request in events.get_request_info_events():
        assert approval_request.data.type == "function_approval_request"
        assert approval_request.data.function_call.name == "mock_tool_requiring_approval"
        assert approval_request.data.function_call.arguments == '{"query": "test"}'

    # Act
    responses = {
        approval_request.request_id: approval_request.data.to_function_approval_response(True)  # type: ignore
        for approval_request in events.get_request_info_events()
    }
    events = await workflow.run(responses=responses)

    # Assert
    final_response = events.get_outputs()
    assert len(final_response) == 1
    assert final_response[0] == "Tool executed successfully."


async def test_workflow_cancels_nested_pending_request_without_blocking_sibling() -> None:
    """Cancelling one nested request lets its resolved sibling complete the workflow."""
    agent = Agent(
        client=MockChatClient(parallel_request=True),
        name="ApprovalAgent",
        tools=[mock_tool_requiring_approval],
    )
    child = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()
    nested = WorkflowExecutor(
        child,
        id="nested-workflow",
        propagate_request=True,
        allow_direct_output=True,
    )
    parent = WorkflowBuilder(start_executor=nested).build()

    paused = await parent.run([Message(role="user", contents=["Invoke tool requiring approval"])])
    first_request, second_request = paused.get_request_info_events()

    await parent.cancel_pending_requests([first_request.request_id])
    resumed = await parent.run(
        responses={
            second_request.request_id: second_request.data.to_function_approval_response(True),
        }
    )

    assert resumed.get_outputs() == ["Tool executed successfully."]


async def test_workflow_final_cancellation_resumes_accumulated_sibling_response() -> None:
    """Cancelling the final request resumes an agent that already received its sibling response."""
    agent = Agent(
        client=MockChatClient(parallel_request=True),
        name="ApprovalAgent",
        tools=[mock_tool_requiring_approval],
    )
    workflow = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()

    paused = await workflow.run("Invoke tool requiring approval")
    first_request, second_request = paused.get_request_info_events()
    partial = await workflow.run(
        responses={
            first_request.request_id: first_request.data.to_function_approval_response(True),
        }
    )

    cancelled = await workflow.cancel_pending_requests([second_request.request_id])

    assert partial.get_outputs() == []
    assert cancelled.get_outputs() == ["Tool executed successfully."]


async def test_workflow_final_cancellation_preserves_runtime_tool_for_approved_sibling() -> None:
    """Cancellation continuation keeps request-scoped tools needed by an accepted sibling."""
    executed_queries: list[str] = []

    def execute_runtime_tool(query: str) -> str:
        executed_queries.append(query)
        return f"Executed runtime tool with query: {query}"

    runtime_tool = FunctionTool(
        name="mock_tool_requiring_approval",
        description="Request-scoped approval tool",
        func=execute_runtime_tool,
        approval_mode="always_require",
    )
    agent = Agent(
        client=MockChatClient(parallel_request=True),
        name="ApprovalAgent",
    )
    workflow = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()

    paused = await workflow.run("Invoke tool requiring approval", tools=[runtime_tool])
    first_request, second_request = paused.get_request_info_events()
    partial = await workflow.run(
        responses={
            first_request.request_id: first_request.data.to_function_approval_response(True),
        },
        tools=[runtime_tool],
    )

    cancelled = await workflow.cancel_pending_requests(
        [second_request.request_id],
        tools=[runtime_tool],
    )

    assert partial.get_outputs() == []
    assert cancelled.get_outputs() == ["Tool executed successfully."]
    assert executed_queries == ["test"]


async def test_agent_executor_parallel_tool_call_with_approval_streaming() -> None:
    """Test that AgentExecutor handles parallel tool calls requiring approval in streaming mode."""
    # Arrange
    agent = Agent(
        client=MockChatClient(parallel_request=True),
        name="ApprovalAgent",
        tools=[mock_tool_requiring_approval],
    )

    workflow = WorkflowBuilder(start_executor=agent).add_edge(agent, test_executor).build()

    # Act
    request_info_events: list[WorkflowEvent] = []
    async for event in workflow.run("Invoke tool requiring approval", stream=True):
        if event.type == "request_info":
            request_info_events.append(event)

    # Assert
    assert len(request_info_events) == 2
    for approval_request in request_info_events:
        assert approval_request.data.type == "function_approval_request"
        assert approval_request.data.function_call.name == "mock_tool_requiring_approval"
        assert approval_request.data.function_call.arguments == '{"query": "test"}'

    # Act
    responses = {
        approval_request.request_id: approval_request.data.to_function_approval_response(True)  # type: ignore
        for approval_request in request_info_events
    }

    output: str | None = None
    async for event in workflow.run(stream=True, responses=responses):
        if event.type == "output":
            output = event.data

    # Assert
    assert output is not None
    assert output == "Tool executed successfully."


# --- Declaration-only tool tests ---


class _ResumeCapturingAgent(BaseAgent):
    """Capture workflow resume inputs without function-loop normalization."""

    def __init__(self, requests: list[Content]) -> None:
        super().__init__(name="ResumeCapturingAgent")
        self.requests = requests
        self.received_messages: list[list[Message]] = []

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = ...,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = ...,
        *,
        stream: Literal[True],
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        assert isinstance(messages, list)
        captured: list[Message] = []
        for message in messages:
            assert isinstance(message, Message)
            captured.append(Message(role=message.role, contents=list(message.contents)))
        self.received_messages.append(captured)
        contents = self.requests if len(self.received_messages) == 1 and self.requests else [Content.from_text("done")]

        async def _run() -> AgentResponse[Any]:
            return AgentResponse(messages=[Message(role="assistant", contents=contents)])

        async def _stream() -> AsyncIterable[AgentResponseUpdate]:
            yield AgentResponseUpdate(role="assistant", contents=contents)

        if stream:
            return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)
        return _run()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("request_types", "expected_groups", "delivery"),
    [
        pytest.param(("host", "approval"), (("tool", 1), ("user", 1)), "batch", id="host-approval"),
        pytest.param(("approval", "host"), (("user", 1), ("tool", 1)), "batch", id="approval-host"),
        pytest.param(
            ("host", "approval", "host"),
            (("tool", 1), ("user", 1), ("tool", 1)),
            "batch",
            id="interleaved",
        ),
        pytest.param(
            ("host", "host", "approval", "approval", "host"),
            (("tool", 2), ("user", 2), ("tool", 1)),
            "batch",
            id="adjacent-groups",
        ),
        pytest.param(("approval", "host"), (("user", 1), ("tool", 1)), "partial", id="partial"),
        pytest.param(
            ("host", "approval", "host"),
            (("tool", 1), ("user", 1), ("tool", 1)),
            "checkpoint",
            id="checkpoint",
        ),
    ],
)
async def test_agent_executor_resume_preserves_content_roles_and_request_order(
    request_types: tuple[str, ...],
    expected_groups: tuple[tuple[str, int], ...],
    delivery: Literal["batch", "partial", "checkpoint"],
    stream: bool,
) -> None:
    """Reverse-submitted mixed replies retain roles, adjacent grouping, and original request order."""
    requests: list[Content] = []
    for index, request_type in enumerate(request_types):
        call = Content.from_function_call(call_id=f"call-{index}", name=request_type, id=f"request-{index}")
        if request_type == "approval":
            requests.append(Content.from_function_approval_request(id=f"request-{index}", function_call=call))
        else:
            call.user_input_request = True
            requests.append(call)
    original_requests = [request.to_dict() for request in requests]
    agent = _ResumeCapturingAgent(requests)
    storage = InMemoryCheckpointStorage() if delivery == "checkpoint" else None
    workflow = WorkflowBuilder(start_executor=agent, checkpoint_storage=storage).build()

    if stream:
        pending = [event async for event in workflow.run("Run tools", stream=True) if event.type == "request_info"]
    else:
        pending = (await workflow.run("Run tools")).get_request_info_events()
    assert [event.request_id for event in pending] == [request.id for request in requests]
    assert len(agent.received_messages) == 1

    replies: dict[str, Content] = {}
    for event in pending:
        if event.data.type == "function_approval_request":
            reply = event.data.to_function_approval_response(approved=True)
        else:
            assert event.data.call_id is not None
            reply = Content.from_function_result(call_id=event.data.call_id, result=f"result-{event.request_id}")
            reply.id = event.data.id
        replies[event.request_id] = reply
    expected_contents = [reply.to_dict() for reply in replies.values()]
    response_items = list(reversed(replies.items()))

    resuming_agent = agent
    if delivery != "batch":
        first_id, first_reply = response_items.pop(0)
        if stream:
            partial = [event async for event in workflow.run(responses={first_id: first_reply}, stream=True)]
            assert not any(event.type == "output" for event in partial)
        else:
            assert (await workflow.run(responses={first_id: first_reply})).get_outputs() == []
        assert len(agent.received_messages) == 1

    checkpoint_id: str | None = None
    if storage is not None:
        checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
        checkpoint = next(
            checkpoint
            for checkpoint in reversed(checkpoints)
            if checkpoint.state.get("_executor_state", {}).get(agent.name, {}).get("pending_responses_to_agent")
            and len(checkpoint.pending_request_info_events) == len(requests) - 1
        )
        checkpoint_id = checkpoint.checkpoint_id
        resuming_agent = _ResumeCapturingAgent([])
        workflow = WorkflowBuilder(
            name=workflow.name,
            start_executor=resuming_agent,
            checkpoint_storage=storage,
        ).build()

    if stream:
        resumed = [
            event
            async for event in workflow.run(responses=dict(response_items), checkpoint_id=checkpoint_id, stream=True)
        ]
        assert any(event.type == "output" and event.data.text == "done" for event in resumed)
    else:
        outputs = (await workflow.run(responses=dict(response_items), checkpoint_id=checkpoint_id)).get_outputs()
        assert len(outputs) == 1
        assert outputs[0].text == "done"
    assert len(resuming_agent.received_messages) == (1 if storage is not None else 2)
    messages = resuming_agent.received_messages[-1]
    assert [(message.role, len(message.contents)) for message in messages] == list(expected_groups)
    assert [content.to_dict() for message in messages for content in message.contents] == expected_contents
    assert [reply.to_dict() for reply in replies.values()] == expected_contents
    assert [request.to_dict() for request in requests] == original_requests


declaration_only_tool = FunctionTool(
    name="client_side_tool",
    func=None,
    description="A client-side tool that the framework cannot execute.",
    input_model={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
)


class DeclarationOnlyMockChatClient(FunctionInvocationLayer[Any], BaseChatClient[Any]):
    """Mock chat client that calls a declaration-only tool on first iteration."""

    def __init__(
        self,
        parallel_request: bool = False,
        mixed_request: bool = False,
        duplicate_host_call_id: bool = False,
    ) -> None:
        FunctionInvocationLayer.__init__(self)
        BaseChatClient.__init__(self)
        self._iteration: int = 0
        self._parallel_request: bool = parallel_request
        self._mixed_request: bool = mixed_request
        self._duplicate_host_call_id: bool = duplicate_host_call_id
        self.received_messages: list[list[Message]] = []

    def _mixed_request_contents(self) -> list[Content]:
        contents = [
            Content.from_function_call(
                call_id="approval-call",
                name="mock_tool_requiring_approval",
                arguments='{"query": "approved"}',
            ),
            Content.from_function_call(
                call_id="host-call",
                name="client_side_tool",
                arguments='{"query": "hosted"}',
            ),
        ]
        if self._duplicate_host_call_id:
            contents.append(
                Content.from_function_call(
                    call_id="host-call",
                    name="client_side_tool",
                    arguments='{"query": "also-hosted"}',
                )
            )
        return contents

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        self.received_messages.append(list(messages))
        if stream:
            return self._build_response_stream(self._stream_response())

        async def _get_response() -> ChatResponse:
            return self._create_response()

        return _get_response()

    def _create_response(self) -> ChatResponse:
        if self._iteration == 0:
            if self._mixed_request:
                response = ChatResponse(messages=Message("assistant", self._mixed_request_contents()))
            elif self._parallel_request:
                response = ChatResponse(
                    messages=Message(
                        "assistant",
                        [
                            Content.from_function_call(
                                call_id="1", name="client_side_tool", arguments='{"query": "test"}'
                            ),
                            Content.from_function_call(
                                call_id="2", name="client_side_tool", arguments='{"query": "test2"}'
                            ),
                        ],
                    )
                )
            else:
                response = ChatResponse(
                    messages=Message(
                        "assistant",
                        [
                            Content.from_function_call(
                                call_id="1", name="client_side_tool", arguments='{"query": "test"}'
                            )
                        ],
                    )
                )
        else:
            response = ChatResponse(messages=Message("assistant", ["Tool executed successfully."]))

        self._iteration += 1
        return response

    async def _stream_response(self) -> AsyncIterable[ChatResponseUpdate]:
        if self._iteration == 0:
            if self._mixed_request:
                yield ChatResponseUpdate(
                    contents=self._mixed_request_contents(),
                    role="assistant",
                )
            elif self._parallel_request:
                yield ChatResponseUpdate(
                    contents=[
                        Content.from_function_call(call_id="1", name="client_side_tool", arguments='{"query": "test"}'),
                        Content.from_function_call(
                            call_id="2", name="client_side_tool", arguments='{"query": "test2"}'
                        ),
                    ],
                    role="assistant",
                )
            else:
                yield ChatResponseUpdate(
                    contents=[
                        Content.from_function_call(call_id="1", name="client_side_tool", arguments='{"query": "test"}')
                    ],
                    role="assistant",
                )
        else:
            yield ChatResponseUpdate(contents=[Content.from_text(text="Tool executed ")], role="assistant")
            yield ChatResponseUpdate(contents=[Content.from_text(text="successfully.")], role="assistant")

        self._iteration += 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("approved", [False, True])
async def test_agent_executor_mixed_resume_executes_once_and_preserves_host_result(
    approved: bool, stream: bool
) -> None:
    """The real function loop consumes mixed replies without executing or replaying a tool twice."""
    executions: list[str] = []

    def execute_approved_tool(query: str) -> str:
        executions.append(query)
        return "Approved tool result"

    approval_tool = FunctionTool(
        name="mock_tool_requiring_approval",
        description="A tool that requires approval.",
        func=execute_approved_tool,
        approval_mode="always_require",
    )
    client = DeclarationOnlyMockChatClient(mixed_request=True)
    agent = Agent(client=client, name="MixedApprovalAgent", tools=[approval_tool, declaration_only_tool])
    workflow = WorkflowBuilder(start_executor=agent).build()
    if stream:
        pending = [event async for event in workflow.run("Run both tools", stream=True) if event.type == "request_info"]
    else:
        pending = (await workflow.run("Run both tools")).get_request_info_events()
    approval_request = next(event for event in pending if event.data.type == "function_approval_request")
    host_request = next(event for event in pending if event.data.type == "function_call")
    assert executions == []
    assert host_request.data.call_id is not None
    host_result = Content.from_function_result(call_id=host_request.data.call_id, result={"answer": 42})
    host_result.id = host_request.data.id
    approval_response = approval_request.data.to_function_approval_response(approved=approved)
    original_replies = [host_result.to_dict(), approval_response.to_dict()]

    partial = await workflow.run(responses={host_request.request_id: host_result})
    assert partial.get_outputs() == []
    assert executions == []
    assert len(client.received_messages) == 1

    if stream:
        updates = [
            event.data
            async for event in workflow.run(responses={approval_request.request_id: approval_response}, stream=True)
            if event.type == "output"
        ]
        response = AgentResponse.from_updates(updates)
    else:
        [response] = (await workflow.run(responses={approval_request.request_id: approval_response})).get_outputs()
    assert response.text == "Tool executed successfully."
    assert executions == (["approved"] if approved else [])
    assert len(client.received_messages) == 2
    [approval_result] = [
        content for message in response.messages for content in message.contents if content.type == "function_result"
    ]
    assert approval_result.call_id == approval_request.data.function_call.call_id
    assert all(message.role == "tool" for message in response.messages if approval_result in message.contents)

    await workflow.run("Continue without another tool call")
    assert executions == (["approved"] if approved else [])
    for messages in client.received_messages[1:]:
        results = [
            (message.role, content.call_id, content.result)
            for message in messages
            for content in message.contents
            if content.type == "function_result"
        ]
        assert results.count(("tool", host_result.call_id, host_result.result)) == 1
        assert sum(call_id == approval_result.call_id for _, call_id, _ in results) == 1
        assert not any(
            content.type in ("function_approval_request", "function_approval_response")
            for message in messages
            for content in message.contents
        )
    assert [host_result.to_dict(), approval_response.to_dict()] == original_replies


class ComputerUseMockChatClient(BaseChatClient[Any]):
    """Emit a computer request, then record the result used to resume it."""

    def __init__(
        self,
        *,
        parallel_requests: bool = False,
        duplicate_request_id: bool = False,
        missing_request_id: bool = False,
        separate_streamed_requests: bool = False,
    ) -> None:
        super().__init__()
        self.parallel_requests = parallel_requests
        self.duplicate_request_id = duplicate_request_id
        self.missing_request_id = missing_request_id
        self.separate_streamed_requests = separate_streamed_requests
        self.received_messages: list[list[Message]] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        self.received_messages.append(list(messages))
        if len(self.received_messages) == 1:
            contents = [
                Content.from_computer_tool_call(
                    id="computer-item-1",
                    call_id="computer-call-1",
                    actions=[{"type": "move", "x": 1, "y": 2}, {"type": "click", "x": 1, "y": 2}],
                    pending_safety_checks=[{"id": "safety-1", "message": "Review before clicking."}],
                )
            ]
            if self.missing_request_id:
                contents[0].id = None
            if self.parallel_requests:
                contents.append(
                    Content.from_computer_tool_call(
                        id="computer-item-1" if self.duplicate_request_id else "computer-item-2",
                        call_id="computer-call-2",
                        actions=[{"type": "click", "x": 3, "y": 4}],
                        pending_safety_checks=[{"id": "safety-2", "message": "Review before clicking."}],
                    )
                )
        else:
            contents = [Content.from_text("Computer task complete.")]

        if stream:

            async def updates() -> AsyncIterable[ChatResponseUpdate]:
                if self.separate_streamed_requests:
                    for content in contents:
                        yield ChatResponseUpdate(contents=[content], role="assistant")
                else:
                    yield ChatResponseUpdate(contents=contents, role="assistant")

            return self._build_response_stream(updates())

        async def response() -> ChatResponse:
            return ChatResponse(messages=Message(role="assistant", contents=contents))

        return response()


@pytest.mark.parametrize("agent_type", [Agent, RawAgent])
async def test_agent_executor_keeps_trailing_metadata_with_computer_request_operation(
    agent_type: type[RawAgent],
) -> None:
    class ForegroundComputerPauseClient(BaseChatClient[Any]):
        def _inner_get_response(
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            async def updates() -> AsyncIterable[ChatResponseUpdate]:
                progress = ChatResponseUpdate(
                    contents=[Content.from_text("Checking the screen.")],
                    role="assistant",
                    response_id="computer-response",
                    continuation_token=cast(Any, {"resume": "foreground"}),
                )
                _set_operation_state(progress, "in_progress")
                yield progress

                request = Content.from_computer_tool_call(
                    id="computer-item",
                    call_id="computer-call",
                    actions=[{"type": "click", "x": 1, "y": 2}],
                )
                computer_request = ChatResponseUpdate(
                    contents=[request],
                    role="assistant",
                    response_id="computer-response",
                )
                _set_operation_state(computer_request, "in_progress")
                yield computer_request

                terminal = ChatResponseUpdate(response_id="computer-response")
                _set_operation_state(terminal, "terminal")
                yield terminal

            return self._build_response_stream(updates())

    workflow = WorkflowBuilder(
        start_executor=agent_type(
            client=ForegroundComputerPauseClient(),
            name="ComputerAgent",
        )
    ).build()
    events = [event async for event in workflow.run("Use the computer", stream=True)]

    terminal_markers = [
        event.data
        for event in events
        if event.type == "intermediate"
        and isinstance(event.data, AgentResponseUpdate)
        and _get_operation_state(event.data) == "terminal"
    ]
    assert len(terminal_markers) == 1
    assert terminal_markers[0].response_id == "computer-response"
    assert any(event.type == "request_info" for event in events)
    assert not any(
        event.type == "output" and isinstance(event.data, AgentResponseUpdate) and not event.data.contents
        for event in events
    )


class MixedComputerFunctionClient(FunctionInvocationLayer[Any], BaseChatClient[Any]):
    """Return a computer call and a locally executable function in one model turn."""

    def __init__(self, *, function_first: bool, service_storage: bool) -> None:
        FunctionInvocationLayer.__init__(self)
        BaseChatClient.__init__(self)
        self.function_first = function_first
        self.service_storage = service_storage
        self.received_messages: list[list[Message]] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        self.received_messages.append([
            Message(role=message.role, contents=list(message.contents)) for message in messages
        ])
        if len(self.received_messages) == 1:
            computer = Content.from_computer_tool_call(
                id="computer-item-1",
                call_id="computer-call-1",
                actions=[{"type": "screenshot"}],
            )
            function = Content.from_function_call(
                id="function-item-1", call_id="function-call-1", name="local_compute", arguments="{}"
            )
            contents = [function, computer] if self.function_first else [computer, function]
        else:
            contents = [Content.from_text("Mixed batch complete.")]

        if stream:

            async def updates() -> AsyncIterable[ChatResponseUpdate]:
                yield ChatResponseUpdate(
                    contents=contents,
                    role="assistant",
                    conversation_id="conversation-1" if self.service_storage else None,
                )

            return self._build_response_stream(updates())

        async def response() -> ChatResponse:
            return ChatResponse(
                messages=Message(role="assistant", contents=contents),
                conversation_id="conversation-1" if self.service_storage else None,
            )

        return response()


@pytest.mark.parametrize("function_first", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("service_storage", "history_source"), [(False, None), (False, "workflow_history"), (True, None)]
)
@pytest.mark.parametrize("restore_checkpoint", [False, True])
async def test_workflow_mixed_computer_and_local_function_pauses_and_resumes_in_call_order(
    function_first: bool,
    stream: bool,
    service_storage: bool,
    history_source: str | None,
    restore_checkpoint: bool,
) -> None:
    client = MixedComputerFunctionClient(function_first=function_first, service_storage=service_storage)
    executions: list[int] = []

    @tool
    def local_compute() -> str:
        """Perform the local function once."""
        executions.append(1)
        return "local result"

    agent = Agent(
        client=client,
        name="MixedAgent",
        tools=[local_compute],
        default_options=ChatOptions(store=service_storage),
        context_providers=[InMemoryHistoryProvider(source_id=history_source)] if history_source else None,
    )
    storage = InMemoryCheckpointStorage() if restore_checkpoint else None
    workflow = WorkflowBuilder(start_executor=agent, checkpoint_storage=storage).build()
    if stream:
        requests = [
            event
            for event in [event async for event in workflow.run("Use both", stream=True)]
            if event.type == "request_info"
        ]
    else:
        requests = (await workflow.run("Use both")).get_request_info_events()

    [request] = requests
    assert request.data.type == "computer_tool_call"
    assert len(client.received_messages) == 1
    assert len(executions) == 1
    executor = workflow.executors["MixedAgent"]
    assert isinstance(executor, AgentExecutor)
    snapshot = await executor.on_checkpoint_save()
    assert [(item.type, item.call_id) for item in snapshot["pending_responses_to_agent"]] == [
        ("function_result", "function-call-1")
    ]
    result = Content.from_computer_tool_result(
        call_id="computer-call-1", screenshot=Content.from_data(b"png", "image/png")
    )
    run_kwargs: dict[str, Any] = {}
    if storage is not None:
        checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
        checkpoint = next(
            checkpoint
            for checkpoint in reversed(checkpoints)
            if request.request_id in checkpoint.pending_request_info_events
            and checkpoint.state.get("_executor_state", {}).get("MixedAgent", {}).get("pending_responses_to_agent")
        )
        workflow = WorkflowBuilder(
            name=workflow.name,
            start_executor=Agent(
                client=client,
                name="MixedAgent",
                tools=[local_compute],
                default_options=ChatOptions(store=service_storage),
                context_providers=[InMemoryHistoryProvider(source_id=history_source)] if history_source else None,
            ),
            checkpoint_storage=storage,
        ).build()
        run_kwargs["checkpoint_id"] = checkpoint.checkpoint_id
    if stream:
        resumed = [
            event async for event in workflow.run(responses={request.request_id: result}, stream=True, **run_kwargs)
        ]
        assert any(event.type == "output" for event in resumed)
    else:
        resumed = await workflow.run(responses={request.request_id: result}, **run_kwargs)
        assert resumed.get_outputs()

    assert len(client.received_messages) == 2
    assert len(executions) == 1
    results = [
        content
        for message in client.received_messages[-1]
        for content in message.contents
        if content.type in ("function_result", "computer_tool_result")
    ]
    assert [content.call_id for content in results] == (
        ["function-call-1", "computer-call-1"] if function_first else ["computer-call-1", "function-call-1"]
    )


@pytest.mark.parametrize("function_first", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("restore_checkpoint", [False, True])
async def test_workflow_mixed_computer_and_local_function_file_history(
    tmp_path: Path, function_first: bool, stream: bool, restore_checkpoint: bool
) -> None:
    client = MixedComputerFunctionClient(function_first=function_first, service_storage=False)
    executions: list[int] = []

    @tool
    def local_compute() -> str:
        """Run a local function once."""
        executions.append(1)
        return "local result"

    provider = FileHistoryProvider(tmp_path)
    agent = Agent(
        client=client,
        name="MixedAgent",
        tools=[local_compute],
        context_providers=[provider],
    )
    storage = InMemoryCheckpointStorage() if restore_checkpoint else None
    workflow = WorkflowBuilder(start_executor=agent, checkpoint_storage=storage).build()
    if stream:
        [request] = [
            event
            for event in [event async for event in workflow.run("Use both", stream=True)]
            if event.type == "request_info"
        ]
    else:
        [request] = (await workflow.run("Use both")).get_request_info_events()
    result = Content.from_computer_tool_result(
        call_id="computer-call-1", screenshot=Content.from_data(b"png", "image/png")
    )
    executor = workflow.executors["MixedAgent"]
    assert isinstance(executor, AgentExecutor)
    session_id = (await executor.on_checkpoint_save())["agent_session"]["session_id"]
    assert not any(
        content.type == "function_result"
        for message in await provider.get_messages(session_id)
        for content in message.contents
    )

    run_kwargs: dict[str, Any] = {}
    if storage is not None:
        checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
        checkpoint = next(
            checkpoint
            for checkpoint in reversed(checkpoints)
            if request.request_id in checkpoint.pending_request_info_events
        )
        workflow = WorkflowBuilder(
            name=workflow.name,
            start_executor=Agent(
                client=client,
                name="MixedAgent",
                tools=[local_compute],
                context_providers=[FileHistoryProvider(tmp_path)],
            ),
            checkpoint_storage=storage,
        ).build()
        run_kwargs["checkpoint_id"] = checkpoint.checkpoint_id

    if stream:
        _ = [event async for event in workflow.run(responses={request.request_id: result}, stream=True, **run_kwargs)]
    else:
        await workflow.run(responses={request.request_id: result}, **run_kwargs)

    assert len(executions) == 1
    results = [
        content
        for message in client.received_messages[-1]
        for content in message.contents
        if content.type in ("function_result", "computer_tool_result")
    ]
    expected_ids = ["function-call-1", "computer-call-1"] if function_first else ["computer-call-1", "function-call-1"]
    assert [content.call_id for content in results] == expected_ids

    await workflow.run("Start a new task")
    history_results = [
        content
        for message in client.received_messages[-1]
        for content in message.contents
        if content.type in ("function_result", "computer_tool_result")
    ]
    assert [content.call_id for content in history_results] == expected_ids
    assert len(executions) == 1


async def test_direct_agent_mixed_computer_turn_keeps_function_result_in_file_history(tmp_path: Path) -> None:
    client = MixedComputerFunctionClient(function_first=False, service_storage=False)
    provider = FileHistoryProvider(tmp_path)

    @tool
    def local_compute() -> str:
        """Run a local function."""
        return "local result"

    agent = Agent(client=client, tools=[local_compute], context_providers=[provider])
    session = agent.create_session()
    response = await agent.run("Use both", session=session)

    assert len(response.user_input_requests) == 1
    history = await provider.get_messages(session.session_id)
    assert any(content.type == "function_result" for message in history for content in message.contents)


async def test_workflow_agent_computer_call_resumes_with_explicit_safety_acknowledgment() -> None:
    client = ComputerUseMockChatClient()
    agent = Agent(client=client, name="ComputerAgent")
    workflow = WorkflowBuilder(start_executor=agent).build()
    workflow_agent = workflow.as_agent()

    paused = await workflow_agent.run("Use the computer")
    [request] = paused.user_input_requests
    assert request.type == "computer_tool_call"
    assert request.id == "computer-item-1"
    assert request.call_id == "computer-call-1"
    assert request.actions == [{"type": "move", "x": 1, "y": 2}, {"type": "click", "x": 1, "y": 2}]
    assert request.pending_safety_checks == [{"id": "safety-1", "message": "Review before clicking."}]
    assert len(client.received_messages) == 1

    result = Content.from_computer_tool_result(
        call_id=request.call_id or "",
        screenshot=Content.from_data(b"png", "image/png"),
        acknowledged_safety_checks=[{"id": "safety-1"}],
    )
    resumed = await workflow_agent.run(Message(role="tool", contents=[result]))
    assert resumed.text == "Computer task complete."
    [tool_message] = [message for message in client.received_messages[-1] if message.role == "tool"]
    assert tool_message.role == "tool"
    [received_result] = tool_message.contents
    assert received_result.type == "computer_tool_result"
    assert received_result.call_id == "computer-call-1"
    assert received_result.screenshot is not None
    assert received_result.screenshot.uri == "data:image/png;base64,cG5n"
    assert received_result.acknowledged_safety_checks == [{"id": "safety-1"}]


async def test_workflow_agent_computer_call_resumes_without_screenshot() -> None:
    client = ComputerUseMockChatClient()
    workflow_agent = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build().as_agent()

    paused = await workflow_agent.run("Use the computer")
    [request] = paused.user_input_requests
    result = Content.from_computer_tool_result(
        call_id="computer-call-1", acknowledged_safety_checks=[{"id": "safety-1"}]
    )

    resumed = await workflow_agent.run(Message(role="tool", contents=[result]))

    assert request.call_id == result.call_id
    assert resumed.text == "Computer task complete."
    [tool_message] = [message for message in client.received_messages[-1] if message.role == "tool"]
    [received_result] = tool_message.contents
    assert received_result.call_id == request.call_id
    assert received_result.screenshot is None
    assert received_result.acknowledged_safety_checks == [{"id": "safety-1"}]


@pytest.mark.parametrize(
    ("call_id", "acknowledged_checks", "message"),
    [
        ("computer-call-1", None, "explicitly acknowledge exactly"),
        ("computer-call-1", [{"id": "not-pending"}], "explicitly acknowledge exactly"),
        ("other-call", [{"id": "safety-1"}], "must match exactly one pending request"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_workflow_agent_computer_call_rejects_unmatched_safety_or_call_id(
    call_id: str, acknowledged_checks: list[ComputerSafetyCheck] | None, message: str, stream: bool
) -> None:
    client = ComputerUseMockChatClient()
    workflow_agent = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build().as_agent()
    if stream:
        paused = [update async for update in workflow_agent.run("Use the computer", stream=True)]
        assert len([request for update in paused for request in update.user_input_requests]) == 1
    else:
        paused_response = await workflow_agent.run("Use the computer")
        assert len(paused_response.user_input_requests) == 1

    invalid = Message(
        role="tool",
        contents=[
            Content.from_computer_tool_result(
                call_id=call_id,
                screenshot=Content.from_data(b"png", "image/png"),
                acknowledged_safety_checks=acknowledged_checks,
            )
        ],
    )
    with pytest.raises(AgentInvalidResponseException, match=message):
        if stream:
            _ = [update async for update in workflow_agent.run(invalid, stream=True)]
        else:
            await workflow_agent.run(invalid)
    assert len(client.received_messages) == 1
    corrected = Message(
        role="tool",
        contents=[
            Content.from_computer_tool_result(
                call_id="computer-call-1",
                screenshot=Content.from_data(b"png", "image/png"),
                acknowledged_safety_checks=[{"id": "safety-1"}],
            )
        ],
    )
    if stream:
        resumed_updates = [update async for update in workflow_agent.run(corrected, stream=True)]
        assert any(update.text == "Computer task complete." for update in resumed_updates)
    else:
        resumed = await workflow_agent.run(corrected)
        assert resumed.text == "Computer task complete."


@pytest.mark.parametrize("stream", [False, True])
async def test_workflow_rejects_duplicate_or_missing_computer_request_ids_before_emitting(
    stream: bool,
) -> None:
    clients = [
        ComputerUseMockChatClient(parallel_requests=True, duplicate_request_id=True),
        ComputerUseMockChatClient(missing_request_id=True),
    ]
    if stream:
        clients.append(
            ComputerUseMockChatClient(
                parallel_requests=True, duplicate_request_id=True, separate_streamed_requests=True
            )
        )
    for client in clients:
        workflow = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build()
        with pytest.raises(AgentInvalidResponseException, match="(Duplicate|non-empty)"):
            if stream:
                _ = [event async for event in workflow.run("Use the computer", stream=True)]
            else:
                await workflow.run("Use the computer")


async def test_workflow_computer_response_batch_prevalidates_before_consuming_requests() -> None:
    client = ComputerUseMockChatClient(parallel_requests=True)
    workflow = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build()
    first, second = (await workflow.run("Use the computer")).get_request_info_events()
    first_result = Content.from_computer_tool_result(
        call_id="computer-call-1", acknowledged_safety_checks=[{"id": "safety-1"}]
    )
    invalid_result = Content.from_computer_tool_result(call_id="computer-call-2")

    with pytest.raises(AgentInvalidResponseException, match="explicitly acknowledge exactly"):
        await workflow.run(responses={first.request_id: first_result, second.request_id: invalid_result})

    valid_result = Content.from_computer_tool_result(
        call_id="computer-call-2", acknowledged_safety_checks=[{"id": "safety-2"}]
    )
    resumed = await workflow.run(responses={first.request_id: first_result, second.request_id: valid_result})
    assert resumed.get_outputs()
    assert len(client.received_messages) == 2


async def test_workflow_agent_streams_computer_request_and_resume() -> None:
    client = ComputerUseMockChatClient()
    workflow_agent = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build().as_agent()

    updates = [update async for update in workflow_agent.run("Use the computer", stream=True)]
    requests = [content for update in updates for content in update.user_input_requests]
    [request] = requests
    assert request.id == "computer-item-1"
    assert request.actions is not None
    assert [action["type"] for action in request.actions] == ["move", "click"]

    result = Content.from_computer_tool_result(
        call_id=request.call_id or "",
        screenshot=Content.from_uri("https://example.com/screenshot.png", media_type="image/png"),
        acknowledged_safety_checks=[{"id": "safety-1"}],
    )
    resumed = [update async for update in workflow_agent.run(Message(role="tool", contents=[result]), stream=True)]
    assert any(update.text == "Computer task complete." for update in resumed)
    [tool_message] = [message for message in client.received_messages[-1] if message.role == "tool"]
    [received_result] = tool_message.contents
    assert received_result.type == "computer_tool_result"
    assert received_result.screenshot is result.screenshot


@pytest.mark.parametrize(
    ("stream", "restore_checkpoint"),
    [(False, False), (True, False), (False, True)],
)
async def test_workflow_parallel_computer_results_keep_request_order(stream: bool, restore_checkpoint: bool) -> None:
    client = ComputerUseMockChatClient(parallel_requests=True)
    storage = InMemoryCheckpointStorage() if restore_checkpoint else None
    workflow = WorkflowBuilder(
        start_executor=Agent(client=client, name="ComputerAgent"),
        checkpoint_storage=storage,
    ).build()

    if stream:
        requests = [
            event async for event in workflow.run("Use the computer", stream=True) if event.type == "request_info"
        ]
    else:
        requests = (await workflow.run("Use the computer")).get_request_info_events()
    assert [request.data.call_id for request in requests] == ["computer-call-1", "computer-call-2"]

    first, second = requests
    first_result = Content.from_computer_tool_result(
        call_id="computer-call-1",
        screenshot=Content.from_data(b"first", "image/png"),
        acknowledged_safety_checks=[{"id": "safety-1"}],
    )
    second_result = Content.from_computer_tool_result(
        call_id="computer-call-2",
        screenshot=Content.from_data(b"second", "image/png"),
        acknowledged_safety_checks=[{"id": "safety-2"}],
    )
    if stream:
        partial = [event async for event in workflow.run(responses={second.request_id: second_result}, stream=True)]
        assert not any(event.type == "output" for event in partial)
    else:
        partial = await workflow.run(responses={second.request_id: second_result})
        assert partial.get_outputs() == []
    assert len(client.received_messages) == 1

    if storage is not None:
        checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
        partial_checkpoint = next(
            checkpoint
            for checkpoint in reversed(checkpoints)
            if first.request_id in checkpoint.pending_request_info_events
            and checkpoint.state.get("_executor_state", {}).get("ComputerAgent", {}).get("pending_responses_to_agent")
        )
        workflow = WorkflowBuilder(
            name=workflow.name,
            start_executor=Agent(client=client, name="ComputerAgent"),
            checkpoint_storage=storage,
        ).build()
        resumed = await workflow.run(
            checkpoint_id=partial_checkpoint.checkpoint_id,
            responses={first.request_id: first_result},
        )
        assert resumed.get_outputs()
    elif stream:
        resumed_updates = [
            event async for event in workflow.run(responses={first.request_id: first_result}, stream=True)
        ]
        assert any(event.type == "output" for event in resumed_updates)
    else:
        resumed = await workflow.run(responses={first.request_id: first_result})
        assert resumed.get_outputs()

    [tool_message] = [message for message in client.received_messages[-1] if message.role == "tool"]
    assert [content.call_id for content in tool_message.contents] == ["computer-call-1", "computer-call-2"]
    assert [content.acknowledged_safety_checks for content in tool_message.contents] == [
        [{"id": "safety-1"}],
        [{"id": "safety-2"}],
    ]


async def test_workflow_agent_parallel_computer_results_follow_call_order() -> None:
    client = ComputerUseMockChatClient(parallel_requests=True)
    workflow_agent = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build().as_agent()
    first, second = (await workflow_agent.run("Use the computer")).user_input_requests

    resumed = await workflow_agent.run(
        Message(
            role="tool",
            contents=[
                Content.from_computer_tool_result(
                    call_id=second.call_id or "",
                    screenshot=Content.from_data(b"second", "image/png"),
                    acknowledged_safety_checks=[{"id": "safety-2"}],
                ),
                Content.from_computer_tool_result(
                    call_id=first.call_id or "",
                    screenshot=Content.from_data(b"first", "image/png"),
                    acknowledged_safety_checks=[{"id": "safety-1"}],
                ),
            ],
        )
    )

    assert resumed.text == "Computer task complete."
    [tool_message] = [message for message in client.received_messages[-1] if message.role == "tool"]
    assert [content.call_id for content in tool_message.contents] == ["computer-call-1", "computer-call-2"]


async def test_workflow_cancelling_one_computer_call_cancels_the_entire_batch_in_request_order() -> None:
    client = ComputerUseMockChatClient(parallel_requests=True)
    workflow = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build()
    _, second = (await workflow.run("Use the computer")).get_request_info_events()

    cancelled = await workflow.cancel_pending_requests([second.request_id])
    errors = [
        content.message
        for output in cancelled.get_outputs()
        for message in output.messages
        for content in message.contents
        if content.type == "error"
    ]
    assert errors == [
        "Computer call computer-call-1 was cancelled without a result.",
        "Computer call computer-call-2 was cancelled without a result.",
    ]
    assert not await workflow._runner_context.get_pending_request_info_events()
    assert len(client.received_messages) == 1


async def test_workflow_computer_cancellation_keeps_resolved_screenshot_and_starts_fresh() -> None:
    client = ComputerUseMockChatClient(parallel_requests=True)
    workflow = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build()
    first, second = (await workflow.run("Use the computer")).get_request_info_events()
    screenshot = Content.from_computer_tool_result(
        call_id="computer-call-2",
        screenshot=Content.from_data(b"resolved", "image/png"),
        acknowledged_safety_checks=[{"id": "safety-2"}],
    )
    partial = await workflow.run(responses={second.request_id: screenshot})
    assert not partial.get_outputs()

    cancelled = await workflow.cancel_pending_requests([first.request_id])
    terminal_contents = [
        content for output in cancelled.get_outputs() for msg in output.messages for content in msg.contents
    ]
    assert [(content.type, content.call_id) for content in terminal_contents] == [
        ("error", None),
        ("computer_tool_result", "computer-call-2"),
    ]
    assert terminal_contents[1].screenshot is not None
    assert not await workflow._runner_context.get_pending_request_info_events()
    assert len(client.received_messages) == 1

    fresh = await workflow.run("Start a new task")
    assert fresh.get_outputs()
    assert len(client.received_messages) == 2
    assert not any(
        item.type in ("computer_tool_call", "computer_tool_result")
        for message in client.received_messages[-1]
        for item in message.contents
    )


async def test_workflow_cancelling_mixed_computer_batch_keeps_function_evidence_and_resets_service() -> None:
    client = MixedComputerFunctionClient(function_first=True, service_storage=True)
    executions: list[int] = []

    @tool
    def local_compute() -> str:
        """Perform the local function once."""
        executions.append(1)
        return "local result"

    workflow = WorkflowBuilder(
        start_executor=Agent(
            client=client, name="MixedAgent", tools=[local_compute], default_options=ChatOptions(store=True)
        )
    ).build()
    [request] = (await workflow.run("Use both")).get_request_info_events()
    executor = workflow.executors["MixedAgent"]
    assert isinstance(executor, AgentExecutor)
    assert (await executor.on_checkpoint_save())["agent_session"]["service_session_id"] == "conversation-1"

    cancelled = await workflow.cancel_pending_requests([request.request_id])
    assert [
        (item.type, item.call_id)
        for output in cancelled.get_outputs()
        for msg in output.messages
        for item in msg.contents
    ] == [
        ("function_result", "function-call-1"),
        ("error", None),
    ]
    assert (await executor.on_checkpoint_save())["agent_session"]["service_session_id"] is None
    assert len(client.received_messages) == 1
    assert len(executions) == 1

    await workflow.run("Start a new task")
    assert len(client.received_messages) == 2
    assert not any(
        item.type in ("computer_tool_call", "function_call", "function_result")
        for msg in client.received_messages[-1]
        for item in msg.contents
    )


async def test_workflow_cancellation_does_not_fabricate_computer_result() -> None:
    client = ComputerUseMockChatClient()
    workflow = WorkflowBuilder(start_executor=Agent(client=client, name="ComputerAgent")).build()
    paused = await workflow.run("Use the computer")
    [request] = paused.get_request_info_events()
    assert request.request_id == "computer-item-1"
    assert request.data.call_id == "computer-call-1"

    cancelled = await workflow.cancel_pending_requests([request.request_id])
    outputs = cancelled.get_outputs()
    assert len(client.received_messages) == 1
    assert all(
        content.type != "computer_tool_result"
        for output in outputs
        for msg in output.messages
        for content in msg.contents
    )
    errors = [
        content
        for output in outputs
        for msg in output.messages
        for content in msg.contents
        if content.type == "error" and content.additional_properties.get("cancelled_computer_call")
    ]
    assert len(errors) == 1
    assert errors[0].message == "Computer call computer-call-1 was cancelled without a result."


async def test_agent_executor_declaration_only_tool_emits_request_info() -> None:
    """Test that AgentExecutor emits request_info when agent calls a declaration-only tool."""
    agent = Agent(
        client=DeclarationOnlyMockChatClient(),
        name="DeclarationOnlyAgent",
        tools=[declaration_only_tool],
    )

    workflow = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()

    # Act
    events = await workflow.run("Use the client side tool")

    # Assert - workflow should pause with a request_info event
    request_info_events = events.get_request_info_events()
    assert len(request_info_events) == 1
    request = request_info_events[0]
    assert request.data.type == "function_call"
    assert request.data.name == "client_side_tool"
    assert request.data.call_id == "1"

    # Act - provide the function result to resume the workflow
    events = await workflow.run(
        responses={
            request.request_id: Content.from_function_result(call_id=request.data.call_id, result="client result")
        }
    )

    # Assert - workflow should complete
    final_response = events.get_outputs()
    assert len(final_response) == 1
    assert final_response[0] == "Tool executed successfully."


async def test_workflow_agent_preserves_structured_declaration_only_tool_result() -> None:
    """WorkflowAgent keeps a client-tool result typed and tool-role for the owning AgentExecutor."""
    client = DeclarationOnlyMockChatClient()
    agent = Agent(
        client=client,
        name="DeclarationOnlyAgent",
        tools=[declaration_only_tool],
    )
    workflow = WorkflowBuilder(start_executor=agent).build()
    workflow_agent = workflow.as_agent()

    paused = await workflow_agent.run("Use the client side tool")
    [request] = paused.user_input_requests
    assert request.call_id is not None

    resumed = await workflow_agent.run(
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id=request.call_id, result={"answer": 42})],
        )
    )

    assert resumed.text == "Tool executed successfully."
    tool_messages = [message for message in client.received_messages[-1] if message.role == "tool"]
    assert len(tool_messages) == 1
    [result] = tool_messages[0].contents
    assert result.type == "function_result"
    assert result.result == '{"answer": 42}'


async def test_agent_executor_declaration_only_tool_emits_request_info_streaming() -> None:
    """Test that AgentExecutor emits request_info for declaration-only tools in streaming mode."""
    agent = Agent(
        client=DeclarationOnlyMockChatClient(),
        name="DeclarationOnlyAgent",
        tools=[declaration_only_tool],
    )

    workflow = WorkflowBuilder(start_executor=agent).add_edge(agent, test_executor).build()

    # Act
    request_info_events: list[WorkflowEvent] = []
    async for event in workflow.run("Use the client side tool", stream=True):
        if event.type == "request_info":
            request_info_events.append(event)

    # Assert
    assert len(request_info_events) == 1
    request = request_info_events[0]
    assert request.data.type == "function_call"
    assert request.data.name == "client_side_tool"
    assert request.data.call_id == "1"

    # Act - provide the function result
    output: str | None = None
    async for event in workflow.run(
        stream=True,
        responses={
            request.request_id: Content.from_function_result(call_id=request.data.call_id, result="client result")
        },
    ):
        if event.type == "output":
            output = event.data

    # Assert
    assert output is not None
    assert output == "Tool executed successfully."


async def test_agent_executor_parallel_declaration_only_tool_emits_request_info() -> None:
    """Test that AgentExecutor emits request_info for parallel declaration-only tool calls."""
    agent = Agent(
        client=DeclarationOnlyMockChatClient(parallel_request=True),
        name="DeclarationOnlyAgent",
        tools=[declaration_only_tool],
    )

    workflow = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()

    # Act
    events = await workflow.run("Use the client side tool")

    # Assert - should get 2 request_info events
    request_info_events = events.get_request_info_events()
    assert len(request_info_events) == 2
    for req in request_info_events:
        assert req.data.type == "function_call"
        assert req.data.name == "client_side_tool"

    # Act - provide both function results
    responses = {
        req.request_id: Content.from_function_result(call_id=req.data.call_id, result=f"result for {req.data.call_id}")
        for req in request_info_events
    }
    events = await workflow.run(responses=responses)

    # Assert - workflow should complete
    final_response = events.get_outputs()
    assert len(final_response) == 1
    assert final_response[0] == "Tool executed successfully."


async def test_workflow_cancels_host_member_of_mixed_batch_with_terminal_result() -> None:
    """Cancelling a Host-owned sibling completes the mixed batch with its exact call identity."""
    client = DeclarationOnlyMockChatClient(mixed_request=True)
    agent = Agent(
        client=client,
        name="MixedApprovalAgent",
        tools=[mock_tool_requiring_approval, declaration_only_tool],
    )
    workflow = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()

    paused = await workflow.run("Run both tools")
    requests = paused.get_request_info_events()
    approval_request = next(request for request in requests if request.data.type == "function_approval_request")
    host_request = next(request for request in requests if request.data.type == "function_call")

    cancelled = await workflow.cancel_pending_requests([host_request.request_id])
    assert cancelled.get_outputs() == []

    resumed = await workflow.run(
        responses={
            approval_request.request_id: approval_request.data.to_function_approval_response(approved=True),
        }
    )

    assert resumed.get_outputs() == ["Tool executed successfully."]
    function_results = [
        content
        for message in client.received_messages[-1]
        for content in message.contents
        if content.type == "function_result"
    ]
    cancelled_result = next(result for result in function_results if result.call_id == host_request.data.call_id)
    assert cancelled_result.additional_properties["cancelled"] is True


async def test_workflow_host_cancellation_preserves_occurrence_with_reused_call_id() -> None:
    """A Host cancellation identifies the exact occurrence when sibling call IDs are reused."""
    client = DeclarationOnlyMockChatClient(mixed_request=True, duplicate_host_call_id=True)
    agent = Agent(
        client=client,
        name="MixedApprovalAgent",
        tools=[mock_tool_requiring_approval, declaration_only_tool],
    )
    workflow = WorkflowBuilder(start_executor=agent, output_from=[test_executor]).add_edge(agent, test_executor).build()

    paused = await workflow.run("Run all tools")
    requests = paused.get_request_info_events()
    approval_request = next(request for request in requests if request.data.type == "function_approval_request")
    host_requests = [request for request in requests if request.data.type == "function_call"]
    assert len(host_requests) == 2
    assert host_requests[0].data.call_id == host_requests[1].data.call_id
    assert host_requests[0].data.id != host_requests[1].data.id

    cancelled = await workflow.cancel_pending_requests([host_requests[0].request_id])
    assert cancelled.get_outputs() == []

    sibling_result = Content.from_function_result(
        call_id=host_requests[1].data.call_id,
        result="Host sibling completed.",
    )
    sibling_result.id = host_requests[1].data.id
    resumed = await workflow.run(
        responses={
            approval_request.request_id: approval_request.data.to_function_approval_response(approved=True),
            host_requests[1].request_id: sibling_result,
        }
    )

    assert resumed.get_outputs() == ["Tool executed successfully."]
    function_results = [
        content
        for message in client.received_messages[-1]
        for content in message.contents
        if content.type == "function_result" and content.call_id == host_requests[0].data.call_id
    ]
    assert {result.id for result in function_results} == {
        host_requests[0].data.id,
        host_requests[1].data.id,
    }
    cancelled_result = next(result for result in function_results if result.id == host_requests[0].data.id)
    assert cancelled_result.additional_properties["cancelled"] is True
