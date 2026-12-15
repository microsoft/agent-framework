# Copyright (c) Microsoft. All rights reserved.

import asyncio
import logging
import threading
from collections.abc import AsyncIterable, Awaitable, Callable, Iterator
from typing import Any, cast

import pytest

from agent_framework import (
    Agent,
    AgentContext,
    AgentMiddleware,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    ChatContext,
    ChatMiddleware,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    ContextProvider,
    FunctionInvocationContext,
    FunctionMiddleware,
    FunctionTool,
    Message,
    MiddlewareException,
    MiddlewareFailure,
    MiddlewareTermination,
    MiddlewareType,
    ResponseStream,
    SupportsChatGetResponse,
    agent_middleware,
    chat_middleware,
    function_middleware,
    tool,
)
from agent_framework._sessions import InMemoryHistoryProvider

from .conftest import MockBaseChatClient, MockChatClient

# region Agent Tests


class _IterableAgentMiddleware(AgentMiddleware):
    def __iter__(self) -> Iterator[Any]:
        return iter(())

    async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
        await call_next()


class TestChatAgentClassBasedMiddleware:
    """Test cases for class-based middleware integration with Agent."""

    async def test_agent_run_returns_termination_result(self) -> None:
        client = MockBaseChatClient()
        expected = AgentResponse(messages=[Message(role="assistant", contents=["terminated response"])])

        class TerminatingMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                raise MiddlewareTermination(result=expected)

        agent = Agent(client=client, middleware=[TerminatingMiddleware()])
        response = await agent.run("hi")

        assert isinstance(response, AgentResponse)
        assert response.text == "terminated response"
        assert client.call_count == 0

    async def test_agent_run_returns_termination_stream(self) -> None:
        client = MockBaseChatClient()

        async def updates() -> AsyncIterable[AgentResponseUpdate]:
            yield AgentResponseUpdate(contents=[Content.from_text("terminated stream")])

        expected = ResponseStream(updates(), finalizer=AgentResponse.from_updates)

        class TerminatingMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                raise MiddlewareTermination(result=expected)

        agent = Agent(client=client, middleware=[TerminatingMiddleware()])
        stream = agent.run("hi", stream=True)
        streamed_updates = [update async for update in stream]
        final_response = await stream.get_final_response()

        assert [update.text for update in streamed_updates] == ["terminated stream"]
        assert all(isinstance(update, AgentResponseUpdate) for update in streamed_updates)
        assert isinstance(final_response, AgentResponse)
        assert final_response.text == "terminated stream"
        assert client.call_count == 0

    async def test_class_based_agent_middleware_with_chat_agent(self, client: SupportsChatGetResponse) -> None:
        """Test class-based agent middleware with Agent."""
        execution_order: list[str] = []

        class TrackingAgentMiddleware(AgentMiddleware):
            def __init__(self, name: str):
                self.name = name

            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append(f"{self.name}_before")
                await call_next()
                execution_order.append(f"{self.name}_after")

        # Create Agent with middleware
        middleware = TrackingAgentMiddleware("agent_middleware")
        agent = Agent(client=client, middleware=[middleware])

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert len(response.messages) > 0
        assert response.messages[0].role == "assistant"
        # Note: conftest "MockChatClient" returns different text format
        assert "test response" in response.messages[0].text

        # Verify middleware execution order
        assert execution_order == ["agent_middleware_before", "agent_middleware_after"]

    @pytest.mark.parametrize("middleware", [_IterableAgentMiddleware(), "middleware", b"middleware"])
    def test_non_sequence_middleware_at_construction_is_rejected(
        self, client: SupportsChatGetResponse, middleware: object
    ) -> None:
        """Construction rejects iterable middleware objects and string sequences."""
        with pytest.raises(TypeError):
            Agent(client=client, middleware=cast("Any", middleware))

    async def test_iterable_middleware_assigned_to_attribute_is_rejected(self, client: SupportsChatGetResponse) -> None:
        """An iterable middleware object assigned to ``agent.middleware`` is rejected."""
        agent = Agent(client=client)
        agent.middleware = cast("Any", _IterableAgentMiddleware())

        with pytest.raises(TypeError):
            await agent.run([Message(role="user", contents=["test message"])])

    async def test_generator_run_middleware_is_rejected(self, client: SupportsChatGetResponse) -> None:
        """Per-run middleware rejects iterables that are not sequences."""
        agent = Agent(client=client)
        middleware = (item for item in [_IterableAgentMiddleware()])

        with pytest.raises(TypeError):
            await agent.run(
                [Message(role="user", contents=["test message"])],
                middleware=cast("Any", middleware),
            )

    async def test_class_based_function_middleware_with_chat_agent(self, client: "MockChatClient") -> None:
        """Test class-based function middleware with Agent."""

        class TrackingFunctionMiddleware(FunctionMiddleware):
            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                await call_next()

        middleware = TrackingFunctionMiddleware()
        Agent(client=client, middleware=[middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    async def test_class_based_function_middleware_with_chat_agent_supported_client(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test class-based function middleware with Agent using a full chat client."""
        execution_order: list[str] = []

        class TrackingFunctionMiddleware(FunctionMiddleware):
            def __init__(self, name: str):
                self.name = name

            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_order.append(f"{self.name}_before")
                await call_next()
                execution_order.append(f"{self.name}_after")

        middleware = TrackingFunctionMiddleware("function_middleware")
        agent = Agent(client=chat_client_base, middleware=[middleware])

        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        assert response is not None
        assert len(response.messages) > 0
        assert chat_client_base.call_count == 1
        assert execution_order == []


class TestChatAgentFunctionBasedMiddleware:
    """Test cases for function-based middleware integration with Agent."""

    async def test_agent_middleware_with_pre_termination(self, client: "MockChatClient") -> None:
        """Test that agent middleware can terminate execution before calling next()."""
        execution_order: list[str] = []

        class PreTerminationMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("middleware_before")
                raise MiddlewareTermination
                # Code after raise is unreachable
                await call_next()
                execution_order.append("middleware_after")

        # Create Agent with terminating middleware
        middleware = PreTerminationMiddleware()
        agent = Agent(client=client, middleware=[middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Execute the agent with multiple messages
        messages = [
            Message(role="user", contents=["message1"]),
            Message(role="user", contents=["message2"]),  # This should not be processed due to termination
        ]
        response = await agent.run(messages)

        # Verify response - MiddlewareTermination before next() returns None
        assert response is None
        # Only middleware_before runs - middleware_after is unreachable after raise
        assert execution_order == ["middleware_before"]
        assert client.call_count == 0  # No calls should be made due to termination

    async def test_agent_middleware_with_post_termination(self, client: "MockChatClient") -> None:
        """Test that agent middleware can terminate execution after calling next()."""
        execution_order: list[str] = []

        class PostTerminationMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("middleware_before")
                await call_next()
                execution_order.append("middleware_after")
                context.terminate = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Create Agent with terminating middleware
        middleware = PostTerminationMiddleware()
        agent = Agent(client=client, middleware=[middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Execute the agent with multiple messages
        messages = [
            Message(role="user", contents=["message1"]),
            Message(role="user", contents=["message2"]),
        ]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert len(response.messages) == 1
        assert response.messages[0].role == "assistant"
        assert "test response" in response.messages[0].text

        # Verify middleware execution order
        assert execution_order == [
            "middleware_before",
            "middleware_after",
        ]
        assert client.call_count == 1

    async def test_function_middleware_with_pre_termination(self, client: "MockChatClient") -> None:
        """Test that function middleware can terminate execution before calling next()."""
        execution_order: list[str] = []

        class PreTerminationFunctionMiddleware(FunctionMiddleware):
            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_order.append("middleware_before")
                context.terminate = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
                # We call next() but since terminate=True, subsequent middleware and handler should not execute
                await call_next()
                execution_order.append("middleware_after")

        Agent(client=client, middleware=[PreTerminationFunctionMiddleware()], tools=[])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    async def test_function_middleware_with_post_termination(self, client: "MockChatClient") -> None:
        """Test that function middleware can terminate execution after calling next()."""
        execution_order: list[str] = []

        class PostTerminationFunctionMiddleware(FunctionMiddleware):
            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_order.append("middleware_before")
                await call_next()
                execution_order.append("middleware_after")
                context.terminate = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        Agent(client=client, middleware=[PostTerminationFunctionMiddleware()], tools=[])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    async def test_function_based_agent_middleware_with_chat_agent(self, client: "MockChatClient") -> None:
        """Test function-based agent middleware with Agent."""
        execution_order: list[str] = []

        async def tracking_agent_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("agent_function_before")
            await call_next()
            execution_order.append("agent_function_after")

        # Create Agent with function middleware
        agent = Agent(client=client, middleware=[tracking_agent_middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert len(response.messages) > 0
        assert response.messages[0].role == "assistant"
        assert response.messages[0].text == "test response"
        assert client.call_count == 1

        # Verify middleware execution order
        assert execution_order == ["agent_function_before", "agent_function_after"]

    async def test_function_based_function_middleware_with_chat_agent(self, client: "MockChatClient") -> None:
        """Test function-based function middleware with Agent."""

        async def tracking_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            await call_next()

        Agent(client=client, middleware=[tracking_function_middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    async def test_function_based_function_middleware_with_supported_client(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test function-based function middleware with Agent using a full chat client."""
        execution_order: list[str] = []

        async def tracking_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("function_function_before")
            await call_next()
            execution_order.append("function_function_after")

        agent = Agent(client=chat_client_base, middleware=[tracking_function_middleware])
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        assert response is not None
        assert len(response.messages) > 0
        assert chat_client_base.call_count == 1
        assert execution_order == []


class TestChatAgentStreamingMiddleware:
    """Test cases for streaming middleware integration with Agent."""

    async def test_agent_middleware_with_streaming(self, client: "MockChatClient") -> None:
        """Test agent middleware with streaming Agent responses."""
        execution_order: list[str] = []
        streaming_flags: list[bool] = []

        class StreamingTrackingMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("middleware_before")
                streaming_flags.append(context.stream)
                await call_next()
                execution_order.append("middleware_after")

        # Create Agent with middleware
        middleware = StreamingTrackingMiddleware()
        agent = Agent(client=client, middleware=[middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Set up mock streaming responses
        client.streaming_responses = [
            [
                ChatResponseUpdate(contents=[Content.from_text(text="Streaming")], role="assistant"),
                ChatResponseUpdate(contents=[Content.from_text(text=" response")], role="assistant"),
            ]
        ]

        # Execute streaming
        messages = [Message(role="user", contents=["test message"])]
        updates: list[AgentResponseUpdate] = []
        async for update in agent.run(messages, stream=True):
            updates.append(update)

        # Verify streaming response
        assert len([update for update in updates if update.contents]) == 2
        assert updates[0].text == "Streaming"
        assert updates[1].text == " response"
        assert client.call_count == 1

        # Verify middleware was called and streaming flag was set correctly
        assert execution_order == [
            "middleware_before",
            "middleware_after",
        ]
        assert streaming_flags == [True]  # Context should indicate streaming

    async def test_non_streaming_vs_streaming_flag_validation(self, client: "MockChatClient") -> None:
        """Test that stream flag is correctly set for different execution modes."""
        streaming_flags: list[bool] = []

        class FlagTrackingMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                streaming_flags.append(context.stream)
                await call_next()

        # Create Agent with middleware
        middleware = FlagTrackingMiddleware()
        agent = Agent(client=client, middleware=[middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        messages = [Message(role="user", contents=["test message"])]

        # Test non-streaming execution
        response = await agent.run(messages)
        assert response is not None

        # Test streaming execution
        async for _ in agent.run(messages, stream=True):
            pass

        # Verify flags: [non-streaming, streaming]
        assert streaming_flags == [False, True]

    async def test_result_gate_without_buffer_logs_warning(
        self, client: "MockChatClient", caplog: pytest.LogCaptureFixture
    ) -> None:
        """A result gate on an unbuffered streamed run logs a fail-open warning."""

        class ResultGateMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                if context.stream:
                    context.stream_result_gates_after.append(lambda result: None)
                await call_next()

        agent = Agent(client=client, middleware=[ResultGateMiddleware()])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        client.streaming_responses = [
            [ChatResponseUpdate(contents=[Content.from_text(text="chunk")], role="assistant")]
        ]

        with caplog.at_level(logging.WARNING, logger="agent_framework._middleware"):
            async for _ in agent.run([Message(role="user", contents=["test message"])], stream=True):
                pass

        assert any("stream_buffer_updates" in record.message for record in caplog.records)

    async def test_result_gate_with_buffer_logs_no_warning(
        self, client: "MockChatClient", caplog: pytest.LogCaptureFixture
    ) -> None:
        """A result gate on a buffered streamed run blocks as documented, so no warning."""

        class BufferedResultGateMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                if context.stream:
                    context.stream_buffer_updates = True
                    context.stream_result_gates_after.append(lambda result: None)
                await call_next()

        agent = Agent(client=client, middleware=[BufferedResultGateMiddleware()])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        client.streaming_responses = [
            [ChatResponseUpdate(contents=[Content.from_text(text="chunk")], role="assistant")]
        ]

        with caplog.at_level(logging.WARNING, logger="agent_framework._middleware"):
            updates = [
                update async for update in agent.run([Message(role="user", contents=["test message"])], stream=True)
            ]

        assert not any("stream_buffer_updates" in record.message for record in caplog.records)
        assert updates

    async def test_result_gate_attached_directly_to_stream_logs_warning(
        self, client: "MockChatClient", caplog: pytest.LogCaptureFixture
    ) -> None:
        """A gate a middleware attaches straight to the final stream is detected too."""

        class DirectGateMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                await call_next()
                if isinstance(context.result, ResponseStream):
                    context.result.with_result_gate(lambda result: None)

        agent = Agent(client=client, middleware=[DirectGateMiddleware()])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        client.streaming_responses = [
            [ChatResponseUpdate(contents=[Content.from_text(text="chunk")], role="assistant")]
        ]

        with caplog.at_level(logging.WARNING, logger="agent_framework._middleware"):
            async for _ in agent.run([Message(role="user", contents=["test message"])], stream=True):
                pass

        assert any("stream_buffer_updates" in record.message for record in caplog.records)

    async def test_direct_stream_gate_with_direct_buffer_logs_no_warning(
        self, client: "MockChatClient", caplog: pytest.LogCaptureFixture
    ) -> None:
        """Buffering enabled directly on the stream satisfies the gates, so no warning."""

        class DirectBufferedGateMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                await call_next()
                if isinstance(context.result, ResponseStream):
                    context.result.with_result_gate(lambda result: None)
                    context.result.buffer_updates()

        agent = Agent(client=client, middleware=[DirectBufferedGateMiddleware()])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        client.streaming_responses = [
            [ChatResponseUpdate(contents=[Content.from_text(text="chunk")], role="assistant")]
        ]

        with caplog.at_level(logging.WARNING, logger="agent_framework._middleware"):
            updates = [
                update async for update in agent.run([Message(role="user", contents=["test message"])], stream=True)
            ]

        assert not any("stream_buffer_updates" in record.message for record in caplog.records)
        assert updates

    async def test_no_result_gate_logs_no_warning(
        self, client: "MockChatClient", caplog: pytest.LogCaptureFixture
    ) -> None:
        """A plain streamed run without gates stays quiet."""
        agent = Agent(client=client)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        client.streaming_responses = [
            [ChatResponseUpdate(contents=[Content.from_text(text="chunk")], role="assistant")]
        ]

        with caplog.at_level(logging.WARNING, logger="agent_framework._middleware"):
            async for _ in agent.run([Message(role="user", contents=["test message"])], stream=True):
                pass

        assert not any("stream_buffer_updates" in record.message for record in caplog.records)


class TestChatAgentMultipleMiddlewareOrdering:
    """Test cases for multiple middleware execution order with Agent."""

    async def test_multiple_agent_middleware_execution_order(self, client: "MockChatClient") -> None:
        """Test that multiple agent middleware execute in correct order with Agent."""
        execution_order: list[str] = []

        class OrderedMiddleware(AgentMiddleware):
            def __init__(self, name: str):
                self.name = name

            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append(f"{self.name}_before")
                await call_next()
                execution_order.append(f"{self.name}_after")

        # Create multiple middleware
        middleware1 = OrderedMiddleware("first")
        middleware2 = OrderedMiddleware("second")
        middleware3 = OrderedMiddleware("third")

        # Create Agent with multiple middleware
        agent = Agent(client=client, middleware=[middleware1, middleware2, middleware3])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert client.call_count == 1

        # Verify execution order (should be nested: first wraps second wraps third)
        expected_order = ["first_before", "second_before", "third_before", "third_after", "second_after", "first_after"]
        assert execution_order == expected_order

    async def test_mixed_middleware_types_with_chat_agent(self, chat_client_base: "MockBaseChatClient") -> None:
        """Test mixed class and function-based middleware with Agent."""
        execution_order: list[str] = []

        class ClassAgentMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("class_agent_before")
                await call_next()
                execution_order.append("class_agent_after")

        async def function_agent_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("function_agent_before")
            await call_next()
            execution_order.append("function_agent_after")

        class ClassFunctionMiddleware(FunctionMiddleware):
            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_order.append("class_function_before")
                await call_next()
                execution_order.append("class_function_after")

        async def function_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("function_function_before")
            await call_next()
            execution_order.append("function_function_after")

        agent = Agent(
            client=chat_client_base,
            middleware=[
                ClassAgentMiddleware(),
                function_agent_middleware,
                ClassFunctionMiddleware(),
                function_function_middleware,
            ],
        )
        await agent.run([Message(role="user", contents=["test"])])

    async def test_mixed_middleware_types_with_supported_client(self, chat_client_base: "MockBaseChatClient") -> None:
        """Test mixed class and function-based middleware with a full chat client."""
        execution_order: list[str] = []

        class ClassAgentMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("class_agent_before")
                await call_next()
                execution_order.append("class_agent_after")

        async def function_agent_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("function_agent_before")
            await call_next()
            execution_order.append("function_agent_after")

        async def function_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("function_function_before")
            await call_next()
            execution_order.append("function_function_after")

        agent = Agent(
            client=chat_client_base,
            middleware=[
                ClassAgentMiddleware(),
                function_agent_middleware,
                function_function_middleware,
            ],
        )

        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        assert response is not None
        assert chat_client_base.call_count == 1
        expected_order = ["class_agent_before", "function_agent_before", "function_agent_after", "class_agent_after"]
        assert execution_order == expected_order

    async def test_provider_added_agent_middleware_is_rejected(self, chat_client_base: "MockBaseChatClient") -> None:
        """Test provider-added agent middleware is rejected explicitly."""

        @agent_middleware
        async def provider_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()

        class ProviderMiddlewareContextProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="provider-middleware")

            async def before_run(self, *, agent, session, context, state) -> None:
                context.extend_middleware(self.source_id, provider_middleware)

        agent = Agent(
            client=chat_client_base,
            context_providers=[ProviderMiddlewareContextProvider()],
        )

        with pytest.raises(
            MiddlewareException,
            match="Context providers may only add chat or function middleware",
        ):
            await agent.run([Message(role="user", contents=["test message"])])


# region Tool Functions for Testing


def _sample_tool_function_impl(location: str) -> str:
    """A simple tool function for middleware testing."""
    return f"Weather in {location}: sunny"


sample_tool_function = FunctionTool(
    func=_sample_tool_function_impl,
    name="sample_tool_function",
    description="A simple tool function for middleware testing.",
    approval_mode="never_require",
)


# region Agent Function MiddlewareTypes Tests with Tools


class TestChatAgentFunctionMiddlewareWithTools:
    """Test cases for function middleware integration with Agent when tools are used."""

    async def test_class_based_function_middleware_with_tool_calls(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test class-based function middleware with Agent when function calls are made."""
        execution_order: list[str] = []

        class TrackingFunctionMiddleware(FunctionMiddleware):
            def __init__(self, name: str):
                self.name = name

            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_order.append(f"{self.name}_before")
                await call_next()
                execution_order.append(f"{self.name}_after")

        # Set up mock to return a function call first, then a regular response
        function_call_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="call_123",
                            name="sample_tool_function",
                            arguments='{"location": "Seattle"}',
                        )
                    ],
                )
            ]
        )
        final_response = ChatResponse(messages=[Message(role="assistant", contents=["Final response"])])

        chat_client_base.run_responses = [function_call_response, final_response]

        # Create Agent with function middleware and tools
        middleware = TrackingFunctionMiddleware("function_middleware")
        agent = Agent(
            client=chat_client_base,
            middleware=[middleware],
            tools=[sample_tool_function],
        )

        # Execute the agent
        messages = [Message(role="user", contents=["Get weather for Seattle"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert len(response.messages) > 0
        assert chat_client_base.call_count == 2  # Two calls: one for function call, one for final response

        # Verify function middleware was executed
        assert execution_order == ["function_middleware_before", "function_middleware_after"]

        # Verify function call and result are in the response
        all_contents = [content for message in response.messages for content in message.contents]
        function_calls = [c for c in all_contents if c.type == "function_call"]
        function_results = [c for c in all_contents if c.type == "function_result"]

        assert len(function_calls) == 1
        assert len(function_results) == 1
        assert function_calls[0].name == "sample_tool_function"
        assert function_results[0].call_id == function_calls[0].call_id

    async def test_function_based_function_middleware_with_tool_calls(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test function-based function middleware with Agent when function calls are made."""
        execution_order: list[str] = []

        async def tracking_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("function_middleware_before")
            await call_next()
            execution_order.append("function_middleware_after")

        # Set up mock to return a function call first, then a regular response
        function_call_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="call_456",
                            name="sample_tool_function",
                            arguments='{"location": "San Francisco"}',
                        )
                    ],
                )
            ]
        )
        final_response = ChatResponse(messages=[Message(role="assistant", contents=["Final response"])])

        chat_client_base.run_responses = [function_call_response, final_response]

        # Create Agent with function middleware and tools
        agent = Agent(
            client=chat_client_base,
            middleware=[tracking_function_middleware],
            tools=[sample_tool_function],
        )

        # Execute the agent
        messages = [Message(role="user", contents=["Get weather for San Francisco"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert len(response.messages) > 0
        assert chat_client_base.call_count == 2  # Two calls: one for function call, one for final response

        # Verify function middleware was executed
        assert execution_order == ["function_middleware_before", "function_middleware_after"]

        # Verify function call and result are in the response
        all_contents = [content for message in response.messages for content in message.contents]
        function_calls = [c for c in all_contents if c.type == "function_call"]
        function_results = [c for c in all_contents if c.type == "function_result"]

        assert len(function_calls) == 1
        assert len(function_results) == 1
        assert function_calls[0].name == "sample_tool_function"
        assert function_results[0].call_id == function_calls[0].call_id

    async def test_mixed_agent_and_function_middleware_with_tool_calls(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test both agent and function middleware with Agent when function calls are made."""
        execution_order: list[str] = []

        class TrackingAgentMiddleware(AgentMiddleware):
            async def process(
                self,
                context: AgentContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_order.append("agent_middleware_before")
                await call_next()
                execution_order.append("agent_middleware_after")

        class TrackingFunctionMiddleware(FunctionMiddleware):
            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_order.append("function_middleware_before")
                await call_next()
                execution_order.append("function_middleware_after")

        # Set up mock to return a function call first, then a regular response
        function_call_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="call_789",
                            name="sample_tool_function",
                            arguments='{"location": "New York"}',
                        )
                    ],
                )
            ]
        )
        final_response = ChatResponse(messages=[Message(role="assistant", contents=["Final response"])])

        chat_client_base.run_responses = [function_call_response, final_response]

        # Create Agent with both agent and function middleware and tools
        agent = Agent(
            client=chat_client_base,
            middleware=[TrackingAgentMiddleware(), TrackingFunctionMiddleware()],
            tools=[sample_tool_function],
        )

        # Execute the agent
        messages = [Message(role="user", contents=["Get weather for New York"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert len(response.messages) > 0
        assert chat_client_base.call_count == 2  # Two calls: one for function call, one for final response

        # Verify middleware execution order: agent middleware wraps everything,
        # function middleware only for function calls
        expected_order = [
            "agent_middleware_before",
            "function_middleware_before",
            "function_middleware_after",
            "agent_middleware_after",
        ]
        assert execution_order == expected_order

        # Verify function call and result are in the response
        all_contents = [content for message in response.messages for content in message.contents]
        function_calls = [c for c in all_contents if c.type == "function_call"]
        function_results = [c for c in all_contents if c.type == "function_result"]

        assert len(function_calls) == 1
        assert len(function_results) == 1
        assert function_calls[0].name == "sample_tool_function"
        assert function_results[0].call_id == function_calls[0].call_id

    def test_agent_middleware_pipeline_cache_reuses_matching_middleware(self) -> None:
        """Test that identical agent middleware sets reuse the cached pipeline."""

        @agent_middleware
        async def first_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()

        @agent_middleware
        async def second_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()

        agent = Agent(client=MockBaseChatClient())

        first_pipeline = agent._get_agent_middleware_pipeline([first_middleware])
        second_pipeline = agent._get_agent_middleware_pipeline([first_middleware])
        third_pipeline = agent._get_agent_middleware_pipeline([second_middleware])

        assert first_pipeline is second_pipeline
        assert third_pipeline is not first_pipeline

    async def test_function_middleware_can_access_and_override_custom_kwargs(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test that function middleware can access and override custom parameters."""
        captured_kwargs: dict[str, Any] = {}
        modified_kwargs: dict[str, Any] = {}
        middleware_called = False

        @function_middleware
        async def kwargs_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            nonlocal middleware_called
            middleware_called = True

            # Capture the original kwargs
            captured_kwargs["has_custom_param"] = "custom_param" in context.kwargs
            captured_kwargs["custom_param"] = context.kwargs.get("custom_param")

            # Modify some kwargs
            context.kwargs["temperature"] = 0.9
            context.kwargs["max_tokens"] = 500
            context.kwargs["new_param"] = "added_by_middleware"

            # Store modified kwargs for verification
            modified_kwargs["temperature"] = context.kwargs.get("temperature")
            modified_kwargs["max_tokens"] = context.kwargs.get("max_tokens")
            modified_kwargs["new_param"] = context.kwargs.get("new_param")
            modified_kwargs["custom_param"] = context.kwargs.get("custom_param")

            await call_next()

        chat_client_base.run_responses = [
            ChatResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_function_call(
                                call_id="test_call", name="sample_tool_function", arguments={"location": "Seattle"}
                            )
                        ],
                    )
                ]
            ),
            ChatResponse(messages=[Message(role="assistant", contents=[Content.from_text("Function completed")])]),
        ]

        # Create Agent with function middleware
        agent = Agent(client=chat_client_base, middleware=[kwargs_middleware], tools=[sample_tool_function])

        # Execute the agent with custom parameters passed as kwargs
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages, options={"additional_function_arguments": {"custom_param": "test_value"}})  # type: ignore[call-overload, typeddict-unknown-key, var-annotated]  # pyrefly: ignore[no-matching-overload]  # ty: ignore[unknown-typed-dict-constructor-key, no-matching-overload]

        # Verify response
        assert response is not None
        assert len(response.messages) > 0

        # First check if middleware was called at all
        assert middleware_called, "Function middleware was not called"

        # Verify middleware captured the original kwargs
        assert captured_kwargs["has_custom_param"] is True
        assert captured_kwargs["custom_param"] == "test_value"

        # Verify middleware could modify the kwargs
        assert modified_kwargs["temperature"] == 0.9
        assert modified_kwargs["max_tokens"] == 500
        assert modified_kwargs["new_param"] == "added_by_middleware"
        assert modified_kwargs["custom_param"] == "test_value"

    async def test_function_invocation_kwargs_available_in_function_middleware(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test that function_invocation_kwargs appear in FunctionInvocationContext.kwargs."""
        captured_kwargs: dict[str, Any] = {}

        @function_middleware
        async def capture_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            captured_kwargs.update(context.kwargs)
            await call_next()

        chat_client_base.run_responses = [
            ChatResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_function_call(
                                call_id="call_1", name="sample_tool_function", arguments='{"location": "Seattle"}'
                            )
                        ],
                    )
                ]
            ),
            ChatResponse(messages=[Message(role="assistant", contents=["Done!"])]),
        ]

        agent = Agent(client=chat_client_base, middleware=[capture_middleware], tools=[sample_tool_function])

        session_metadata = {"tenant": "acme-corp", "region": "us-west"}
        await agent.run(
            [Message(role="user", contents=["Get weather"])],
            function_invocation_kwargs={
                "user_id": "user-456",
                "session_metadata": session_metadata,
            },
        )

        assert "user_id" in captured_kwargs, f"Expected 'user_id' in kwargs: {captured_kwargs}"
        assert captured_kwargs["user_id"] == "user-456"
        assert captured_kwargs["session_metadata"] == {"tenant": "acme-corp", "region": "us-west"}

    async def test_function_invocation_kwargs_merged_with_additional_function_arguments(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test that explicit additional_function_arguments in options take precedence."""
        captured_kwargs: dict[str, Any] = {}

        @function_middleware
        async def capture_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            captured_kwargs.update(context.kwargs)
            await call_next()

        chat_client_base.run_responses = [
            ChatResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_function_call(
                                call_id="call_1", name="sample_tool_function", arguments='{"location": "Seattle"}'
                            )
                        ],
                    )
                ]
            ),
            ChatResponse(messages=[Message(role="assistant", contents=["Done!"])]),
        ]

        agent = Agent(client=chat_client_base, middleware=[capture_middleware], tools=[sample_tool_function])

        await agent.run(  # type: ignore[call-overload]  # pyrefly: ignore[no-matching-overload]  # ty: ignore[no-matching-overload]
            [Message(role="user", contents=["Get weather"])],
            function_invocation_kwargs={
                "user_id": "from-kwargs",
                "tenant_id": "from-kwargs",
            },
            options={  # type: ignore[typeddict-unknown-key]
                "additional_function_arguments": {  # ty: ignore[unknown-typed-dict-constructor-key]
                    "user_id": "from-options",
                    "extra_key": "only-in-options",
                }
            },
        )

        # additional_function_arguments takes precedence for overlapping keys
        assert captured_kwargs["user_id"] == "from-options"
        # Non-overlapping function_invocation_kwargs still come through
        assert captured_kwargs["tenant_id"] == "from-kwargs"
        # Keys only in additional_function_arguments are present
        assert captured_kwargs["extra_key"] == "only-in-options"

    async def test_function_invocation_kwargs_consistent_across_multiple_tool_calls(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test that function_invocation_kwargs are consistent across tool invocations."""
        invocation_kwargs: list[dict[str, Any]] = []

        @function_middleware
        async def capture_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            invocation_kwargs.append(dict(context.kwargs))
            await call_next()

        chat_client_base.run_responses = [
            ChatResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_function_call(
                                call_id="call_1", name="sample_tool_function", arguments='{"location": "Seattle"}'
                            ),
                            Content.from_function_call(
                                call_id="call_2", name="sample_tool_function", arguments='{"location": "Portland"}'
                            ),
                        ],
                    )
                ]
            ),
            ChatResponse(messages=[Message(role="assistant", contents=["Done!"])]),
        ]

        agent = Agent(client=chat_client_base, middleware=[capture_middleware], tools=[sample_tool_function])

        await agent.run(
            [Message(role="user", contents=["Get weather for both cities"])],
            function_invocation_kwargs={
                "user_id": "user-456",
                "request_id": "req-001",
            },
        )

        assert len(invocation_kwargs) == 2
        for kw in invocation_kwargs:
            assert kw["user_id"] == "user-456"
            assert kw["request_id"] == "req-001"

    async def test_run_without_kwargs_produces_empty_context_kwargs(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test that when no kwargs are passed to run(), FunctionInvocationContext.kwargs is empty."""
        captured_kwargs: dict[str, Any] = {}

        @function_middleware
        async def capture_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            captured_kwargs.update(context.kwargs)
            await call_next()

        chat_client_base.run_responses = [
            ChatResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_function_call(
                                call_id="call_1", name="sample_tool_function", arguments='{"location": "Seattle"}'
                            )
                        ],
                    )
                ]
            ),
            ChatResponse(messages=[Message(role="assistant", contents=["Done!"])]),
        ]

        agent = Agent(client=chat_client_base, middleware=[capture_middleware], tools=[sample_tool_function])

        await agent.run([Message(role="user", contents=["Get weather"])])

        # No runtime kwargs should be present
        assert "user_id" not in captured_kwargs


class TestMiddlewareDynamicRebuild:
    """Test cases for dynamic middleware pipeline rebuilding with Agent."""

    class TrackingAgentMiddleware(AgentMiddleware):
        """Test middleware that tracks execution."""

        def __init__(self, name: str, execution_log: list[str]):
            self.name = name
            self.execution_log = execution_log

        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            self.execution_log.append(f"{self.name}_start")
            await call_next()
            self.execution_log.append(f"{self.name}_end")

    async def test_middleware_dynamic_rebuild_non_streaming(self, client: "MockChatClient") -> None:
        """Test that middleware pipeline is rebuilt when agent.middleware collection is modified for non-streaming."""
        execution_log: list[str] = []

        # Create agent with initial middleware
        middleware1 = self.TrackingAgentMiddleware("middleware1", execution_log)
        agent = Agent(client=client, middleware=[middleware1])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # First execution - should use middleware1
        await agent.run("Test message 1")
        assert "middleware1_start" in execution_log
        assert "middleware1_end" in execution_log

        # Clear execution log
        execution_log.clear()

        # Modify the middleware collection by adding another middleware
        middleware2 = self.TrackingAgentMiddleware("middleware2", execution_log)
        agent.middleware = [middleware1, middleware2]

        # Second execution - should use both middleware1 and middleware2
        await agent.run("Test message 2")
        assert "middleware1_start" in execution_log
        assert "middleware1_end" in execution_log
        assert "middleware2_start" in execution_log
        assert "middleware2_end" in execution_log

        # Clear execution log
        execution_log.clear()

        # Modify the middleware collection by replacing with just middleware2
        agent.middleware = [middleware2]

        # Third execution - should use only middleware2
        await agent.run("Test message 3")
        assert "middleware1_start" not in execution_log
        assert "middleware1_end" not in execution_log
        assert "middleware2_start" in execution_log
        assert "middleware2_end" in execution_log

        # Clear execution log
        execution_log.clear()

        # Remove all middleware
        agent.middleware = []

        # Fourth execution - should use no middleware
        await agent.run("Test message 4")
        assert len(execution_log) == 0

    async def test_middleware_dynamic_rebuild_streaming(self, client: "MockChatClient") -> None:
        """Test that middleware pipeline is rebuilt for streaming when agent.middleware collection is modified."""
        execution_log: list[str] = []

        # Create agent with initial middleware
        middleware1 = self.TrackingAgentMiddleware("stream_middleware1", execution_log)
        agent = Agent(client=client, middleware=[middleware1])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # First streaming execution
        updates: list[AgentResponseUpdate] = []
        async for update in agent.run("Test stream message 1", stream=True):
            updates.append(update)

        assert "stream_middleware1_start" in execution_log
        assert "stream_middleware1_end" in execution_log

        # Clear execution log
        execution_log.clear()

        # Modify the middleware collection
        middleware2 = self.TrackingAgentMiddleware("stream_middleware2", execution_log)
        agent.middleware = [middleware2]

        # Second streaming execution - should use only middleware2
        updates = []
        async for update in agent.run("Test stream message 2", stream=True):
            updates.append(update)

        assert "stream_middleware1_start" not in execution_log
        assert "stream_middleware1_end" not in execution_log
        assert "stream_middleware2_start" in execution_log
        assert "stream_middleware2_end" in execution_log

    async def test_middleware_order_change_detection(self, client: "MockChatClient") -> None:
        """Test that changing the order of middleware is detected and applied."""
        execution_log: list[str] = []

        middleware1 = self.TrackingAgentMiddleware("first", execution_log)
        middleware2 = self.TrackingAgentMiddleware("second", execution_log)

        # Create agent with middleware in order [first, second]
        agent = Agent(client=client, middleware=[middleware1, middleware2])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # First execution
        await agent.run("Test message 1")
        assert execution_log == ["first_start", "second_start", "second_end", "first_end"]

        # Clear execution log
        execution_log.clear()

        # Change order to [second, first]
        agent.middleware = [middleware2, middleware1]

        # Second execution - should reflect new order
        await agent.run("Test message 2")
        assert execution_log == ["second_start", "first_start", "first_end", "second_end"]


class TestRunLevelMiddleware:
    """Test cases for run-level middleware functionality."""

    class TrackingAgentMiddleware(AgentMiddleware):
        """Test middleware that tracks execution."""

        def __init__(self, name: str, execution_log: list[str]):
            self.name = name
            self.execution_log = execution_log

        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            self.execution_log.append(f"{self.name}_start")
            await call_next()
            self.execution_log.append(f"{self.name}_end")

    async def test_run_level_middleware_isolation(self, client: "MockChatClient") -> None:
        """Test that run-level middleware is isolated between multiple runs."""
        execution_log: list[str] = []

        # Create agent without any agent-level middleware
        agent = Agent(client=client)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Create run-level middleware
        run_middleware1 = self.TrackingAgentMiddleware("run1", execution_log)
        run_middleware2 = self.TrackingAgentMiddleware("run2", execution_log)

        # First run with run_middleware1
        await agent.run("Test message 1", middleware=[run_middleware1])
        assert execution_log == ["run1_start", "run1_end"]

        # Clear execution log
        execution_log.clear()

        # Second run with run_middleware2 - should not see run_middleware1
        await agent.run("Test message 2", middleware=[run_middleware2])
        assert execution_log == ["run2_start", "run2_end"]
        assert "run1_start" not in execution_log
        assert "run1_end" not in execution_log

        # Clear execution log
        execution_log.clear()

        # Third run with no middleware - should not see any middleware execution
        await agent.run("Test message 3")
        assert execution_log == []

        # Clear execution log
        execution_log.clear()

        # Fourth run with both run middleware - should see both
        await agent.run("Test message 4", middleware=[run_middleware1, run_middleware2])
        assert execution_log == ["run1_start", "run2_start", "run2_end", "run1_end"]

    async def test_agent_plus_run_middleware_execution_order(self, client: "MockChatClient") -> None:
        """Test that agent middleware executes first, followed by run middleware."""
        execution_log: list[str] = []
        metadata_log: list[str] = []

        class MetadataAgentMiddleware(AgentMiddleware):
            def __init__(self, name: str):
                self.name = name

            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_log.append(f"{self.name}_start")
                # Set metadata to pass information to run middleware
                context.metadata[f"{self.name}_key"] = f"{self.name}_value"
                await call_next()
                execution_log.append(f"{self.name}_end")

        class MetadataRunMiddleware(AgentMiddleware):
            def __init__(self, name: str):
                self.name = name

            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_log.append(f"{self.name}_start")
                # Read metadata set by agent middleware
                for key, value in context.metadata.items():
                    metadata_log.append(f"{self.name}_reads_{key}:{value}")
                # Set run-level metadata
                context.metadata[f"{self.name}_key"] = f"{self.name}_value"
                await call_next()
                execution_log.append(f"{self.name}_end")

        # Create agent with agent-level middleware
        agent_middleware = MetadataAgentMiddleware("agent")
        agent = Agent(client=client, middleware=[agent_middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Create run-level middleware
        run_middleware = MetadataRunMiddleware("run")

        # Execute with both agent and run middleware
        await agent.run("Test message", middleware=[run_middleware])

        # Verify execution order: agent middleware wraps run middleware
        expected_order = ["agent_start", "run_start", "run_end", "agent_end"]
        assert execution_log == expected_order

        # Verify that run middleware can read agent middleware metadata
        assert "run_reads_agent_key:agent_value" in metadata_log

    async def test_run_level_middleware_non_streaming(self, client: "MockChatClient") -> None:
        """Test run-level middleware with non-streaming execution."""
        execution_log: list[str] = []

        # Create agent without agent-level middleware
        agent = Agent(client=client)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Create run-level middleware
        run_middleware = self.TrackingAgentMiddleware("run_nonstream", execution_log)

        # Execute non-streaming with run middleware
        response = await agent.run("Test non-streaming", middleware=[run_middleware])

        # Verify response is correct
        assert response is not None
        assert len(response.messages) > 0
        assert response.messages[0].role == "assistant"
        assert "test response" in response.messages[0].text

        # Verify middleware was executed
        assert execution_log == ["run_nonstream_start", "run_nonstream_end"]

    async def test_run_level_middleware_streaming(self, client: "MockChatClient") -> None:
        """Test run-level middleware with streaming execution."""
        execution_log: list[str] = []
        streaming_flags: list[bool] = []

        class StreamingTrackingMiddleware(AgentMiddleware):
            def __init__(self, name: str):
                self.name = name

            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_log.append(f"{self.name}_start")
                streaming_flags.append(context.stream)
                await call_next()
                execution_log.append(f"{self.name}_end")

        # Create agent without agent-level middleware
        agent = Agent(client=client)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Set up mock streaming responses
        client.streaming_responses = [
            [
                ChatResponseUpdate(contents=[Content.from_text(text="Stream")], role="assistant"),
                ChatResponseUpdate(contents=[Content.from_text(text=" response")], role="assistant"),
            ]
        ]

        # Create run-level middleware
        run_middleware = StreamingTrackingMiddleware("run_stream")

        # Execute streaming with run middleware
        updates: list[AgentResponseUpdate] = []
        async for update in agent.run("Test streaming", middleware=[run_middleware], stream=True):
            updates.append(update)

        # Verify streaming responsecod
        assert len([update for update in updates if update.contents]) == 2
        assert updates[0].text == "Stream"
        assert updates[1].text == " response"

        # Verify middleware was executed with correct streaming flag
        assert execution_log == ["run_stream_start", "run_stream_end"]
        assert streaming_flags == [True]  # Context should indicate streaming

    async def test_agent_and_run_level_both_agent_and_function_middleware(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test complete scenario with agent and function middleware at both agent-level and run-level."""
        execution_log: list[str] = []

        # Agent-level middleware
        class AgentLevelAgentMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_log.append("agent_level_agent_start")
                context.metadata["agent_level_agent"] = "processed"
                await call_next()
                execution_log.append("agent_level_agent_end")

        class AgentLevelFunctionMiddleware(FunctionMiddleware):
            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_log.append("agent_level_function_start")
                context.metadata["agent_level_function"] = "processed"
                await call_next()
                execution_log.append("agent_level_function_end")

        # Run-level middleware
        class RunLevelAgentMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_log.append("run_level_agent_start")
                # Verify agent-level middleware metadata is available
                assert "agent_level_agent" in context.metadata
                context.metadata["run_level_agent"] = "processed"
                await call_next()
                execution_log.append("run_level_agent_end")

        class RunLevelFunctionMiddleware(FunctionMiddleware):
            async def process(
                self,
                context: FunctionInvocationContext,
                call_next: Callable[[], Awaitable[None]],
            ) -> None:
                execution_log.append("run_level_function_start")
                # Verify agent-level function middleware metadata is available
                assert "agent_level_function" in context.metadata
                context.metadata["run_level_function"] = "processed"
                await call_next()
                execution_log.append("run_level_function_end")

        # Create tool function for testing function middleware
        def custom_tool(message: str) -> str:
            execution_log.append("tool_executed")
            return f"Tool response: {message}"

        custom_tool_wrapped = FunctionTool(
            func=custom_tool, name="custom_tool", description="Custom tool", approval_mode="never_require"
        )

        # Set up mock to return a function call first, then a regular response
        function_call_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="test_call",
                            name="custom_tool",
                            arguments='{"message": "test"}',
                        )
                    ],
                )
            ]
        )
        final_response = ChatResponse(messages=[Message(role="assistant", contents=["Final response"])])
        chat_client_base.run_responses = [function_call_response, final_response]

        # Create agent with agent-level middleware
        agent = Agent(
            client=chat_client_base,
            middleware=[AgentLevelAgentMiddleware(), AgentLevelFunctionMiddleware()],
            tools=[custom_tool_wrapped],
        )

        # Execute with run-level middleware
        response = await agent.run(
            "Test message",
            middleware=[RunLevelAgentMiddleware(), RunLevelFunctionMiddleware()],
        )

        # Verify response
        assert response is not None
        assert len(response.messages) > 0
        assert chat_client_base.call_count == 2  # Function call + final response

        expected_order = [
            "agent_level_agent_start",
            "run_level_agent_start",
            "agent_level_function_start",
            "run_level_function_start",
            "tool_executed",
            "run_level_function_end",
            "agent_level_function_end",
            "run_level_agent_end",
            "agent_level_agent_end",
        ]
        assert execution_log == expected_order

        # Verify function call and result are in the response
        all_contents = [content for message in response.messages for content in message.contents]
        function_calls = [c for c in all_contents if c.type == "function_call"]
        function_results = [c for c in all_contents if c.type == "function_result"]

        assert len(function_calls) == 1
        assert len(function_results) == 1
        assert function_calls[0].name == "custom_tool"
        assert function_results[0].call_id == function_calls[0].call_id
        assert function_results[0].result is not None
        assert "Tool response: test" in str(function_results[0].result)


class TestMiddlewareDecoratorLogic:
    """Test the middleware decorator and type annotation logic."""

    async def test_decorator_and_type_match(self, chat_client_base: "MockBaseChatClient") -> None:
        """Both decorator and parameter type specified and match."""

        execution_order: list[str] = []

        @agent_middleware
        async def matching_agent_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("decorator_type_match_agent")
            await call_next()

        @function_middleware
        async def matching_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("decorator_type_match_function")
            await call_next()

        # Create tool function for testing function middleware
        def custom_tool(message: str) -> str:
            execution_order.append("tool_executed")
            return f"Tool response: {message}"

        custom_tool_wrapped = FunctionTool(
            func=custom_tool, name="custom_tool", description="Custom tool", approval_mode="never_require"
        )

        # Set up mock to return a function call first, then a regular response
        function_call_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="test_call",
                            name="custom_tool",
                            arguments='{"message": "test"}',
                        )
                    ],
                )
            ]
        )
        final_response = ChatResponse(messages=[Message(role="assistant", contents=["Final response"])])
        chat_client_base.responses = [function_call_response, final_response]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Should work without errors
        agent = Agent(
            client=chat_client_base,
            middleware=[matching_agent_middleware, matching_function_middleware],
            tools=[custom_tool_wrapped],
        )

        response = await agent.run([Message(role="user", contents=["test"])])

        assert response is not None
        assert "decorator_type_match_agent" in execution_order
        assert "decorator_type_match_function" not in execution_order

    async def test_decorator_and_type_mismatch(self, client: MockChatClient) -> None:
        """Both decorator and parameter type specified but don't match."""

        # This will cause a type error at decoration time, so we need to test differently
        # Should raise MiddlewareException due to mismatch during agent creation
        with pytest.raises(MiddlewareException, match="MiddlewareTypes type mismatch"):

            @agent_middleware  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            async def mismatched_middleware(
                context: FunctionInvocationContext,  # Wrong type for @agent_middleware
                call_next: Any,
            ) -> None:
                await call_next()

            agent = Agent(client=client, middleware=[mismatched_middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
            await agent.run([Message(role="user", contents=["test"])])

    async def test_only_decorator_specified(self, chat_client_base: "MockBaseChatClient") -> None:
        """Only decorator specified - rely on decorator."""
        execution_order: list[str] = []

        @agent_middleware
        async def decorator_only_agent(context: Any, call_next: Any) -> None:  # No type annotation
            execution_order.append("decorator_only_agent")
            await call_next()

        @function_middleware
        async def decorator_only_function(context: Any, call_next: Any) -> None:  # No type annotation
            execution_order.append("decorator_only_function")
            await call_next()

        # Create tool function for testing function middleware
        def custom_tool(message: str) -> str:
            execution_order.append("tool_executed")
            return f"Tool response: {message}"

        custom_tool_wrapped = FunctionTool(
            func=custom_tool, name="custom_tool", description="Custom tool", approval_mode="never_require"
        )

        # Set up mock to return a function call first, then a regular response
        function_call_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="test_call",
                            name="custom_tool",
                            arguments='{"message": "test"}',
                        )
                    ],
                )
            ]
        )
        final_response = ChatResponse(messages=[Message(role="assistant", contents=["Final response"])])
        chat_client_base.responses = [function_call_response, final_response]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Should work - relies on decorator
        agent = Agent(
            client=chat_client_base,
            middleware=[decorator_only_agent, decorator_only_function],
            tools=[custom_tool_wrapped],
        )

        response = await agent.run([Message(role="user", contents=["test"])])

        assert response is not None
        assert "decorator_only_agent" in execution_order
        assert "decorator_only_function" not in execution_order

    async def test_only_type_specified(self, chat_client_base: "MockBaseChatClient") -> None:
        """Only parameter type specified - rely on types."""
        execution_order: list[str] = []

        # No decorator
        async def type_only_agent(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("type_only_agent")
            await call_next()

        # No decorator
        async def type_only_function(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("type_only_function")
            await call_next()

        # Create tool function for testing function middleware
        def custom_tool(message: str) -> str:
            execution_order.append("tool_executed")
            return f"Tool response: {message}"

        custom_tool_wrapped = FunctionTool(
            func=custom_tool, name="custom_tool", description="Custom tool", approval_mode="never_require"
        )

        # Set up mock to return a function call first, then a regular response
        function_call_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="test_call",
                            name="custom_tool",
                            arguments='{"message": "test"}',
                        )
                    ],
                )
            ]
        )
        final_response = ChatResponse(messages=[Message(role="assistant", contents=["Final response"])])
        chat_client_base.responses = [function_call_response, final_response]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Should work - relies on type annotations
        agent = Agent(
            client=chat_client_base, middleware=[type_only_agent, type_only_function], tools=[custom_tool_wrapped]
        )

        response = await agent.run([Message(role="user", contents=["test"])])

        assert response is not None
        assert "type_only_agent" in execution_order
        assert "type_only_function" not in execution_order

    async def test_neither_decorator_nor_type(self, client: Any) -> None:
        """Neither decorator nor parameter type specified - should throw exception."""

        async def no_info_middleware(context: Any, call_next: Any) -> None:  # No decorator, no type
            await call_next()

        # Should raise MiddlewareException
        with pytest.raises(MiddlewareException, match="Cannot determine middleware type"):
            agent = Agent(client=client, middleware=[no_info_middleware])
            await agent.run([Message(role="user", contents=["test"])])

    async def test_insufficient_parameters_error(self, client: Any) -> None:
        """Test that middleware with insufficient parameters raises an error."""
        from agent_framework import Agent, agent_middleware

        # Should raise MiddlewareException about insufficient parameters
        with pytest.raises(MiddlewareException, match="must have at least 2 parameters"):

            @agent_middleware  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            async def insufficient_params_middleware(context: Any) -> None:  # Missing 'next' parameter
                pass

            agent = Agent(client=client, middleware=[insufficient_params_middleware])
            await agent.run([Message(role="user", contents=["test"])])

    async def test_decorator_markers_preserved(self) -> None:
        """Test that decorator markers are properly set on functions."""

        @agent_middleware
        async def test_agent_middleware(context: Any, call_next: Any) -> None:
            pass

        @function_middleware
        async def test_function_middleware(context: Any, call_next: Any) -> None:
            pass

        # Check that decorator markers were set
        assert hasattr(test_agent_middleware, "_middleware_type")
        assert test_agent_middleware._middleware_type == MiddlewareType.AGENT  # type: ignore[attr-defined]

        assert hasattr(test_function_middleware, "_middleware_type")
        assert test_function_middleware._middleware_type == MiddlewareType.FUNCTION  # type: ignore[attr-defined]


class TestChatAgentSessionBehavior:
    """Test cases for session behavior in AgentContext across multiple runs."""

    async def test_agent_context_session_behavior_across_multiple_runs(self, client: "MockChatClient") -> None:
        """Test that AgentContext.session property behaves correctly across multiple agent runs."""
        thread_states: list[dict[str, Any]] = []

        class SessionTrackingMiddleware(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                # Capture state before next() call
                thread_messages = []
                if context.session and context.session.state.get(InMemoryHistoryProvider.DEFAULT_SOURCE_ID):
                    thread_messages = context.session.state.get(InMemoryHistoryProvider.DEFAULT_SOURCE_ID, {}).get(
                        "messages", []
                    )

                before_state = {
                    "before_next": True,
                    "messages_count": len(context.messages),
                    "thread_count": len(thread_messages),
                    "messages_text": [msg.text for msg in context.messages if msg.text],
                    "thread_messages_text": [msg.text for msg in thread_messages if msg.text],
                }
                thread_states.append(before_state)

                await call_next()

                # Capture state after next() call
                thread_messages_after = []
                if context.session and context.session.state.get(InMemoryHistoryProvider.DEFAULT_SOURCE_ID):
                    thread_messages_after = context.session.state.get(
                        InMemoryHistoryProvider.DEFAULT_SOURCE_ID, {}
                    ).get("messages", [])

                after_state = {
                    "before_next": False,
                    "messages_count": len(context.messages),
                    "thread_count": len(thread_messages_after),
                    "messages_text": [msg.text for msg in context.messages if msg.text],
                    "thread_messages_text": [msg.text for msg in thread_messages_after if msg.text],
                }
                thread_states.append(after_state)

        # Create Agent with session tracking middleware
        middleware = SessionTrackingMiddleware()
        agent = Agent(client=client, middleware=[middleware])  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        # Create a session that will persist messages between runs
        session = agent.create_session()

        # First run
        first_messages = [Message(role="user", contents=["first message"])]
        first_response = await agent.run(first_messages, session=session)

        # Verify first response
        assert first_response is not None
        assert len(first_response.messages) > 0

        # Second run - use the same thread
        second_messages = [Message(role="user", contents=["second message"])]
        second_response = await agent.run(second_messages, session=session)

        # Verify second response
        assert second_response is not None
        assert len(second_response.messages) > 0

        # Verify we captured states for both runs (before and after next() for each)
        assert len(thread_states) == 4

        # First run - before next()
        first_before = thread_states[0]
        assert first_before["before_next"] is True
        assert first_before["messages_count"] == 1
        assert first_before["thread_count"] == 0  # Thread is empty before first run
        assert first_before["messages_text"] == ["first message"]
        assert first_before["thread_messages_text"] == []

        # First run - after next()
        first_after = thread_states[1]
        assert first_after["before_next"] is False
        assert first_after["messages_count"] == 1  # Input messages unchanged
        assert first_after["thread_count"] == 2  # Input + response
        assert first_after["messages_text"] == ["first message"]
        # Thread should contain input + response
        assert "first message" in first_after["thread_messages_text"]
        assert "test response" in " ".join(first_after["thread_messages_text"])

        # Second run - before next()
        second_before = thread_states[2]
        assert second_before["before_next"] is True
        assert second_before["messages_count"] == 1  # Only current run input
        assert second_before["thread_count"] == 2  # Previous run history (input + response)
        assert second_before["messages_text"] == ["second message"]
        # Thread should contain previous run history but not current input yet
        assert "first message" in second_before["thread_messages_text"]
        assert "test response" in " ".join(second_before["thread_messages_text"])
        assert "second message" not in second_before["thread_messages_text"]

        # Second run - after next()
        second_after = thread_states[3]
        assert second_after["before_next"] is False
        assert second_after["messages_count"] == 1  # Input messages unchanged
        assert second_after["thread_count"] == 4  # Both runs persist their input and response.
        assert second_after["messages_text"] == ["second message"]
        # Repeated response text remains attached to each run, in conversation order.
        assert second_after["thread_messages_text"] == [
            "first message",
            "test response",
            "second message",
            "test response",
        ]


class TestChatAgentChatMiddleware:
    """Test cases for chat middleware integration with Agent."""

    async def test_class_based_chat_middleware_with_chat_agent(self) -> None:
        """Test class-based chat middleware with Agent."""
        execution_order: list[str] = []

        class TrackingChatMiddleware(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("chat_middleware_before")
                await call_next()
                execution_order.append("chat_middleware_after")

        # Create Agent with chat middleware
        client = MockBaseChatClient()
        middleware = TrackingChatMiddleware()
        agent = Agent(client=client, middleware=[middleware])

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert len(response.messages) > 0
        assert response.messages[0].role == "assistant"
        assert "test response" in response.messages[0].text
        assert execution_order == [
            "chat_middleware_before",
            "chat_middleware_after",
        ]

    async def test_function_based_chat_middleware_with_chat_agent(self) -> None:
        """Test function-based chat middleware with Agent."""
        execution_order: list[str] = []

        async def tracking_chat_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("chat_middleware_before")
            await call_next()
            execution_order.append("chat_middleware_after")

        # Create Agent with function-based chat middleware
        client = MockBaseChatClient()
        agent = Agent(client=client, middleware=[tracking_chat_middleware])

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert len(response.messages) > 0
        assert response.messages[0].role == "assistant"
        assert "test response" in response.messages[0].text
        assert execution_order == [
            "chat_middleware_before",
            "chat_middleware_after",
        ]

    async def test_chat_middleware_can_modify_messages(self) -> None:
        """Test that chat middleware can modify messages before sending to model."""

        @chat_middleware
        async def message_modifier_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            # Modify the first message by adding a prefix
            if context.messages:
                for idx, msg in enumerate(context.messages):
                    if msg.role == "system":
                        continue
                    original_text = msg.text or ""
                    context.messages[idx] = Message(role=msg.role, contents=[f"MODIFIED: {original_text}"])  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[invalid-assignment]
                    break
            await call_next()

        # Create Agent with message-modifying middleware
        client = MockBaseChatClient()
        agent = Agent(client=client, middleware=[message_modifier_middleware])

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify that the message was modified (MockBaseChatClient echoes back the input)
        assert response and response.messages
        assert "MODIFIED: test message" in response.messages[0].text

    async def test_chat_middleware_can_override_response(self) -> None:
        """Test that chat middleware can override the response."""

        @chat_middleware
        async def response_override_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            # Override the response without calling next()
            context.result = ChatResponse(
                messages=[Message(role="assistant", contents=["MiddlewareTypes overridden response"])],
                response_id="middleware-response-123",
            )
            context.terminate = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Create Agent with response-overriding middleware
        client = MockBaseChatClient()
        agent = Agent(client=client, middleware=[response_override_middleware])

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify that the response was overridden
        assert response is not None
        assert len(response.messages) > 0
        assert response.messages[0].text == "MiddlewareTypes overridden response"
        assert response.response_id == "middleware-response-123"

    async def test_multiple_chat_middleware_execution_order(self) -> None:
        """Test that multiple chat middleware execute in the correct order."""
        execution_order: list[str] = []

        @chat_middleware
        async def first_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("first_before")
            await call_next()
            execution_order.append("first_after")

        @chat_middleware
        async def second_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("second_before")
            await call_next()
            execution_order.append("second_after")

        # Create Agent with multiple chat middleware
        client = MockBaseChatClient()
        agent = Agent(client=client, middleware=[first_middleware, second_middleware])

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify response
        assert response is not None
        assert execution_order == [
            "first_before",
            "second_before",
            "second_after",
            "first_after",
        ]

    async def test_chat_middleware_with_streaming(self) -> None:
        """Test chat middleware with streaming responses."""
        execution_order: list[str] = []
        streaming_flags: list[bool] = []

        class StreamingTrackingChatMiddleware(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("streaming_chat_before")
                streaming_flags.append(context.stream)
                await call_next()
                execution_order.append("streaming_chat_after")

        # Create Agent with chat middleware
        client = MockBaseChatClient()
        agent = Agent(client=client, middleware=[StreamingTrackingChatMiddleware()])

        # Set up mock streaming responses
        # TODO: refactor to return a ResponseStream object
        client.streaming_responses = [
            [
                ChatResponseUpdate(contents=[Content.from_text(text="Stream")], role="assistant"),
                ChatResponseUpdate(contents=[Content.from_text(text=" response")], role="assistant"),
            ]
        ]

        # Execute streaming
        messages = [Message(role="user", contents=["test message"])]
        updates: list[AgentResponseUpdate] = []
        async for update in agent.run(messages, stream=True):
            updates.append(update)

        # Verify streaming response
        assert len(updates) >= 1  # At least some updates
        assert execution_order == [
            "streaming_chat_before",
            "streaming_chat_after",
        ]

        # Verify streaming flag was set (at least one True)
        assert True in streaming_flags

    async def test_chat_middleware_termination_before_execution(self) -> None:
        """Test that chat middleware can terminate execution before calling next()."""
        execution_order: list[str] = []

        class PreTerminationChatMiddleware(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("middleware_before")
                # Set a custom response since we're terminating
                context.result = ChatResponse(
                    messages=[Message(role="assistant", contents=["Terminated by middleware"])]
                )
                raise MiddlewareTermination
                # We call next() but since terminate=True, execution should stop
                await call_next()
                execution_order.append("middleware_after")

        # Create Agent with terminating middleware
        client = MockBaseChatClient()
        agent = Agent(client=client, middleware=[PreTerminationChatMiddleware()])

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify response was from middleware
        assert response is not None
        assert len(response.messages) > 0
        assert response.messages[0].text == "Terminated by middleware"
        assert execution_order == ["middleware_before"]

    async def test_chat_middleware_termination_after_execution(self) -> None:
        """Test that chat middleware can terminate execution after calling next()."""
        execution_order: list[str] = []

        class PostTerminationChatMiddleware(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                execution_order.append("middleware_before")
                await call_next()
                execution_order.append("middleware_after")
                context.terminate = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Create Agent with terminating middleware
        client = MockBaseChatClient()
        agent = Agent(client=client, middleware=[PostTerminationChatMiddleware()])

        # Execute the agent
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(messages)

        # Verify response is from actual execution
        assert response is not None
        assert len(response.messages) > 0
        assert "test response" in response.messages[0].text
        assert execution_order == [
            "middleware_before",
            "middleware_after",
        ]

    async def test_combined_middleware(self) -> None:
        """Test Agent with combined middleware types."""
        execution_order: list[str] = []

        async def agent_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("agent_middleware_before")
            await call_next()
            execution_order.append("agent_middleware_after")

        async def chat_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("chat_middleware_before")
            await call_next()
            execution_order.append("chat_middleware_after")

        async def function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("function_middleware_before")
            await call_next()
            execution_order.append("function_middleware_after")

        # Create Agent with function middleware and tools
        agent = Agent(
            client=MockBaseChatClient(),
            middleware=[chat_middleware, function_middleware, agent_middleware],
            tools=[sample_tool_function],
        )
        await agent.run([Message(role="user", contents=["test"])])

        assert execution_order == [
            "agent_middleware_before",
            "chat_middleware_before",
            "chat_middleware_after",
            "agent_middleware_after",
        ]

    async def test_combined_middleware_with_tool_loop(self) -> None:
        """Test Agent middleware ordering when tool calls trigger multiple chat rounds."""
        execution_order: list[str] = []
        chat_round = 0
        client = MockBaseChatClient()
        client.run_responses = [
            ChatResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_function_call(
                                call_id="call_123",
                                name="sample_tool_function",
                                arguments='{"location": "Seattle"}',
                            )
                        ],
                    )
                ]
            ),
            ChatResponse(messages=[Message(role="assistant", contents=["Final response"])]),
        ]

        async def tracking_agent_middleware(
            context: AgentContext,
            call_next: Callable[[], Awaitable[None]],
        ) -> None:
            execution_order.append("agent_middleware_before")
            await call_next()
            execution_order.append("agent_middleware_after")

        async def tracking_chat_middleware(
            context: ChatContext,
            call_next: Callable[[], Awaitable[None]],
        ) -> None:
            nonlocal chat_round
            chat_round += 1
            execution_order.append(f"chat_middleware_before_{chat_round}")
            await call_next()
            execution_order.append(f"chat_middleware_after_{chat_round}")

        async def tracking_function_middleware(
            context: FunctionInvocationContext,
            call_next: Callable[[], Awaitable[None]],
        ) -> None:
            execution_order.append("function_middleware_before")
            await call_next()
            execution_order.append("function_middleware_after")

        agent = Agent(
            client=client,
            middleware=[tracking_chat_middleware, tracking_function_middleware, tracking_agent_middleware],
            tools=[sample_tool_function],
        )

        response = await agent.run([Message(role="user", contents=["test"])])

        assert response is not None
        assert client.call_count == 2
        assert response.messages[-1].text == "Final response"
        assert execution_order == [
            "agent_middleware_before",
            "chat_middleware_before_1",
            "chat_middleware_after_1",
            "function_middleware_before",
            "function_middleware_after",
            "chat_middleware_before_2",
            "chat_middleware_after_2",
            "agent_middleware_after",
        ]

    async def test_provider_added_chat_and_function_middleware_are_forwarded(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """Test provider-added chat and function middleware forwarding and ordering."""
        execution_order: list[str] = []

        @chat_middleware
        async def constructor_chat_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("constructor_chat_before")
            await call_next()
            execution_order.append("constructor_chat_after")

        @chat_middleware
        async def provider_chat_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("provider_chat_before")
            await call_next()
            execution_order.append("provider_chat_after")

        @chat_middleware
        async def run_chat_middleware(context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            execution_order.append("run_chat_before")
            await call_next()
            execution_order.append("run_chat_after")

        @function_middleware
        async def constructor_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("constructor_function_before")
            await call_next()
            execution_order.append("constructor_function_after")

        @function_middleware
        async def provider_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("provider_function_before")
            await call_next()
            execution_order.append("provider_function_after")

        @function_middleware
        async def run_function_middleware(
            context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
        ) -> None:
            execution_order.append("run_function_before")
            await call_next()
            execution_order.append("run_function_after")

        class ProviderMiddlewareContextProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="provider-middleware")

            async def before_run(self, *, agent, session, context, state) -> None:
                context.extend_middleware(
                    self.source_id,
                    [
                        provider_chat_middleware,
                        provider_function_middleware,
                    ],
                )

        chat_client_base.run_responses = [
            ChatResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_function_call(
                                call_id="call_provider",
                                name="sample_tool_function",
                                arguments='{"location": "Seattle"}',
                            )
                        ],
                    )
                ]
            ),
            ChatResponse(messages=[Message(role="assistant", contents=["Final response"])]),
        ]

        agent = Agent(
            client=chat_client_base,
            middleware=[constructor_chat_middleware, constructor_function_middleware],
            context_providers=[ProviderMiddlewareContextProvider()],
            tools=[sample_tool_function],
        )

        response = await agent.run(
            [Message(role="user", contents=["Get weather for Seattle"])],
            middleware=[run_chat_middleware, run_function_middleware],
        )

        assert response is not None
        assert chat_client_base.call_count == 2
        assert response.messages[-1].text == "Final response"
        assert execution_order == [
            "constructor_chat_before",
            "run_chat_before",
            "provider_chat_before",
            "provider_chat_after",
            "run_chat_after",
            "constructor_chat_after",
            "constructor_function_before",
            "run_function_before",
            "provider_function_before",
            "provider_function_after",
            "run_function_after",
            "constructor_function_after",
            "constructor_chat_before",
            "run_chat_before",
            "provider_chat_before",
            "provider_chat_after",
            "run_chat_after",
            "constructor_chat_after",
        ]

    async def test_agent_middleware_can_access_and_override_options(self) -> None:
        """Test that agent middleware can access and override runtime options."""
        captured_options: dict[str, Any] = {}
        modified_options: dict[str, Any] = {}

        @agent_middleware
        async def kwargs_middleware(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            assert isinstance(context.options, dict)
            captured_options.update(context.options)

            context.options["temperature"] = 0.9  # ty: ignore[invalid-assignment]
            context.options["max_tokens"] = 500  # ty: ignore[invalid-assignment]
            context.options["new_param"] = "added_by_middleware"  # ty: ignore[invalid-assignment]

            modified_options.update(context.options)

            await call_next()

        # Create Agent with agent middleware
        client = MockBaseChatClient()
        agent = Agent(client=client, middleware=[kwargs_middleware])

        # Execute the agent with runtime options
        messages = [Message(role="user", contents=["test message"])]
        response = await agent.run(  # type: ignore[call-overload, var-annotated]  # pyrefly: ignore[no-matching-overload]  # ty: ignore[no-matching-overload]
            messages,
            options={"temperature": 0.7, "max_tokens": 100, "custom_param": "test_value"},  # type: ignore[typeddict-unknown-key]  # ty: ignore[unknown-typed-dict-constructor-key]
        )

        # Verify response
        assert response is not None
        assert len(response.messages) > 0

        assert captured_options["temperature"] == 0.7
        assert captured_options["max_tokens"] == 100
        assert captured_options["custom_param"] == "test_value"

        assert modified_options["temperature"] == 0.9
        assert modified_options["max_tokens"] == 500
        assert modified_options["new_param"] == "added_by_middleware"
        assert modified_options["custom_param"] == "test_value"


# class TestMiddlewareWithProtocolOnlyAgent:
#     """Test use_agent_middleware with agents implementing only SupportsAgentRun."""

# async def test_middleware_with_protocol_only_agent(self) -> None:
#     """Verify middleware works without BaseAgent inheritance for both run."""
#     from collections.abc import AsyncIterable

#     from agent_framework import SupportsAgentRun, AgentResponse, AgentResponseUpdate

#     execution_order: list[str] = []

#     class TrackingMiddleware(AgentMiddleware):
#         async def process(
#             self, context: AgentContext, call_next: Callable[[], Awaitable[None]]
#         ) -> None:
#             execution_order.append("before")
#             await call_next()
#             execution_order.append("after")

#     @use_agent_middleware
#     class ProtocolOnlyAgent:
#         """Minimal agent implementing only SupportsAgentRun, not inheriting from BaseAgent."""

#         def __init__(self):
#             self.id = "protocol-only-agent"
#             self.name = "Protocol Only Agent"
#             self.description = "Test agent"
#             self.middleware = [TrackingMiddleware()]

#         async def run(
#             self, messages=None, *, stream: bool = False, thread=None, **kwargs
#         ) -> AgentResponse | AsyncIterable[AgentResponseUpdate]:
#             if stream:

#                 async def _stream():
#                     yield AgentResponseUpdate()

#                 return _stream()
#             return AgentResponse(messages=[Message(role="assistant", contents=["response"])])

#         def get_new_thread(self, **kwargs):
#             return None

#     agent = ProtocolOnlyAgent()
#     assert isinstance(agent, SupportsAgentRun)

#     # Test run (non-streaming)
#     response = await agent.run("test message")
#     assert response is not None
#     assert execution_order == ["before", "after"]


class TestCallableClassMiddlewareErrorHandling:
    """Tests for exception handling when using callable class instances as middleware."""

    def test_callable_class_middleware_insufficient_params_raises_middleware_exception(self) -> None:
        """Test that callable class instance with insufficient params raises MiddlewareException."""

        class InsufficientParamsMiddleware:
            async def __call__(self, ctx: Any) -> None:
                pass

        client = MockBaseChatClient()
        insufficient_middleware: list[Any] = [InsufficientParamsMiddleware()]
        with pytest.raises(MiddlewareException) as exc_info:
            Agent(client=client, middleware=insufficient_middleware)

        assert "InsufficientParamsMiddleware" in str(exc_info.value)
        assert "must have at least 2 parameters" in str(exc_info.value)

    def test_callable_class_middleware_type_mismatch_raises_middleware_exception(self) -> None:
        """Test that callable class instance with decorator/annotation mismatch raises MiddlewareException."""

        class MismatchedCallableMiddleware:
            _middleware_type = MiddlewareType.AGENT

            async def __call__(self, context: FunctionInvocationContext, call_next: Any) -> None:
                await call_next()

        client = MockBaseChatClient()
        mismatched_middleware: list[Any] = [MismatchedCallableMiddleware()]
        with pytest.raises(MiddlewareException) as exc_info:
            Agent(client=client, middleware=mismatched_middleware)

        assert "MismatchedCallableMiddleware" in str(exc_info.value)
        assert "MiddlewareTypes type mismatch" in str(exc_info.value)

    def test_callable_class_middleware_undetermined_type_raises_middleware_exception(self) -> None:
        """Test that a callable class instance without annotations or decorator raises MiddlewareException."""

        class UndeterminedCallableMiddleware:
            async def __call__(self, arg1: Any, arg2: Any) -> None:
                pass

        client = MockBaseChatClient()
        undetermined_middleware: list[Any] = [UndeterminedCallableMiddleware()]
        with pytest.raises(MiddlewareException) as exc_info:
            Agent(client=client, middleware=undetermined_middleware)

        assert "UndeterminedCallableMiddleware" in str(exc_info.value)
        assert "Cannot determine middleware type" in str(exc_info.value)


# region MiddlewareFailure fail-closed escape


def _tool_call_response(name: str = "sample_tool_function", call_id: str = "call_1") -> ChatResponse:
    return ChatResponse(
        messages=[
            Message(
                role="assistant",
                contents=[Content.from_function_call(call_id=call_id, name=name, arguments='{"location": "Seattle"}')],
            )
        ]
    )


class TestMiddlewareFailure:
    """The explicit fail-closed escape from the function-invocation loop.

    Ordinary exceptions raised by function middleware are converted into tool-error
    results and the loop keeps running (a public behavior, pinned below); only the
    explicit ``MiddlewareFailure`` signal escapes the loop and propagates to the
    ``run()`` caller.
    """

    async def test_failure_before_tool_aborts_run(self, chat_client_base: "MockBaseChatClient") -> None:
        executed: list[str] = []

        def tool_impl(location: str) -> str:
            executed.append(location)
            return "ran"

        tracked_tool = FunctionTool(func=tool_impl, name="sample_tool_function", approval_mode="never_require")

        class Enforcement(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise MiddlewareFailure("policy denied")

        chat_client_base.run_responses = [
            _tool_call_response(),
            ChatResponse(messages=[Message(role="assistant", contents=["Final"])]),
        ]
        agent = Agent(client=chat_client_base, middleware=[Enforcement()], tools=[tracked_tool])

        with pytest.raises(MiddlewareFailure, match="policy denied"):
            await agent.run("get the weather")

        # Fail-closed: the tool never executed and no further model turn was consumed.
        assert executed == []
        assert chat_client_base.call_count == 1

    async def test_failure_after_tool_aborts_run_before_next_model_turn(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        executed: list[str] = []

        def tool_impl(location: str) -> str:
            executed.append(location)
            return "ran"

        tracked_tool = FunctionTool(func=tool_impl, name="sample_tool_function", approval_mode="never_require")

        class PostCheck(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                await call_next()
                raise MiddlewareFailure("result rejected")

        chat_client_base.run_responses = [
            _tool_call_response(),
            ChatResponse(messages=[Message(role="assistant", contents=["Final"])]),
        ]
        agent = Agent(client=chat_client_base, middleware=[PostCheck()], tools=[tracked_tool])

        with pytest.raises(MiddlewareFailure, match="result rejected"):
            await agent.run("get the weather")

        # The tool ran once, but its result never fed another model iteration.
        assert executed == ["Seattle"]
        assert chat_client_base.call_count == 1

    async def test_retry_uses_recorded_result_without_reexecuting_tool(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        calls: list[str] = []

        def tool_impl(location: str) -> str:
            calls.append(location)
            return "ran"

        tracked_tool = FunctionTool(func=tool_impl, name="sample_tool_function", approval_mode="never_require")

        class FailAfterToolResult(ChatMiddleware):
            provider_calls = 0
            fail_once = True

            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                self.provider_calls += 1
                if self.provider_calls == 2 and self.fail_once:
                    self.fail_once = False
                    raise MiddlewareFailure("model failed after tool execution")
                await call_next()

        provider = InMemoryHistoryProvider()
        session = AgentSession()
        chat_client_base.run_responses = [
            _tool_call_response(),
            ChatResponse(messages=[Message(role="assistant", contents=["Recovered"])]),
        ]
        agent = Agent(
            client=chat_client_base,
            context_providers=[provider],
            middleware=[FailAfterToolResult()],
            tools=[tracked_tool],
        )

        with pytest.raises(MiddlewareFailure, match="model failed after tool execution"):
            await agent.run("get the weather", session=session)

        assert calls == ["Seattle"]
        assert session.state[provider.source_id].get("messages") is None
        assert "_pending_function_settlement" in session.state

        response = await agent.run(session=session)

        assert response.text == "Recovered"
        assert calls == ["Seattle"]
        assert "_pending_function_settlement" not in session.state
        history = session.state[provider.source_id]["messages"]
        assert [message.role for message in history] == ["user", "assistant", "tool", "assistant"]
        assert any(
            content.type == "function_result" and content.result == "ran"
            for message in history
            for content in message.contents
        )

    async def test_sequential_failure_keeps_prior_tool_result(self, chat_client_base: "MockBaseChatClient") -> None:
        calls: list[str] = []

        @tool(name="completed_tool", approval_mode="never_require")
        def completed_tool() -> str:
            calls.append("completed")
            return "real result"

        @tool(name="failing_tool", approval_mode="never_require")
        def failing_tool() -> str:
            calls.append("failed")
            raise MiddlewareFailure("stop after first tool")

        chat_client_base.function_invocation_configuration["allow_concurrent_invocation"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        chat_client_base.run_responses = [
            ChatResponse(
                messages=Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(call_id="call_completed", name="completed_tool", arguments="{}"),
                        Content.from_function_call(call_id="call_failed", name="failing_tool", arguments="{}"),
                    ],
                )
            )
        ]
        session = AgentSession()
        agent = Agent(
            client=chat_client_base,
            context_providers=[InMemoryHistoryProvider()],
            tools=[completed_tool, failing_tool],
        )

        with pytest.raises(MiddlewareFailure, match="stop after first tool"):
            await agent.run("run both tools", session=session)

        assert calls == ["completed", "failed"]
        record = session.state["_pending_function_settlement"]
        results = [
            content
            for run in record["runs"]
            for raw_message in run["messages"]
            for content in Message.from_dict(raw_message).contents
            if content.type == "function_result"
        ]
        assert [(result.call_id, result.result, result.exception) for result in results] == [
            ("call_completed", "real result", None),
            (
                "call_failed",
                "Error: Tool execution was aborted by middleware before a result was produced.",
                "FunctionInvocationError",
            ),
        ]

    async def test_failure_cause_chain_reaches_caller(self, chat_client_base: "MockBaseChatClient") -> None:
        class Enforcement(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                try:
                    raise ValueError("enforcement backend down")
                except ValueError as exc:
                    raise MiddlewareFailure("enforcement failed") from exc

        chat_client_base.run_responses = [_tool_call_response()]
        agent = Agent(client=chat_client_base, middleware=[Enforcement()], tools=[sample_tool_function])

        with pytest.raises(MiddlewareFailure, match="enforcement failed") as exc_info:
            await agent.run("get the weather")

        assert isinstance(exc_info.value.__cause__, ValueError)

    async def test_ordinary_exception_still_becomes_tool_error(self, chat_client_base: "MockBaseChatClient") -> None:
        """The loop's absorb-into-tool-error contract for ordinary exceptions is unchanged."""

        class Broken(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise RuntimeError("middleware bug")

        chat_client_base.run_responses = [
            _tool_call_response(),
            ChatResponse(messages=[Message(role="assistant", contents=["Final"])]),
        ]
        agent = Agent(client=chat_client_base, middleware=[Broken()], tools=[sample_tool_function])

        response = await agent.run("get the weather")

        # The exception was converted into a tool-error result and the loop continued.
        assert chat_client_base.call_count == 2
        error_results = [
            content
            for message in response.messages
            for content in message.contents
            if content.type == "function_result" and content.exception is not None
        ]
        assert len(error_results) == 1

    async def test_failure_from_tool_escapes_without_middleware(self, chat_client_base: "MockBaseChatClient") -> None:
        """The direct (no-middleware) execution path honors the same explicit signal."""

        def tool_impl(location: str) -> str:
            raise MiddlewareFailure("tool aborted the run")

        failing_tool = FunctionTool(func=tool_impl, name="sample_tool_function", approval_mode="never_require")
        chat_client_base.run_responses = [_tool_call_response()]
        agent = Agent(client=chat_client_base, tools=[failing_tool])

        with pytest.raises(MiddlewareFailure, match="tool aborted the run"):
            await agent.run("get the weather")

        assert chat_client_base.call_count == 1

    async def test_failure_cancels_concurrent_sibling_tool(self, chat_client_base: "MockBaseChatClient") -> None:
        """A fatal signal fails the whole batch: in-flight siblings are cancelled."""
        sibling_started = asyncio.Event()
        sibling_cancelled: list[bool] = []

        async def slow_impl(location: str) -> str:
            sibling_started.set()
            try:
                await asyncio.Event().wait()  # blocks until cancelled
            except asyncio.CancelledError:
                sibling_cancelled.append(True)
                raise
            return "never"

        slow_tool = FunctionTool(func=slow_impl, name="slow_tool", approval_mode="never_require")

        class FailFast(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                if context.function.name == "sample_tool_function":
                    # Fail only after the sibling is genuinely in flight.
                    await sibling_started.wait()
                    raise MiddlewareFailure("abort the batch")
                await call_next()

        batch_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="call_1", name="sample_tool_function", arguments='{"location": "Seattle"}'
                        ),
                        Content.from_function_call(call_id="call_2", name="slow_tool", arguments='{"location": "x"}'),
                    ],
                )
            ]
        )
        chat_client_base.run_responses = [batch_response]
        agent = Agent(client=chat_client_base, middleware=[FailFast()], tools=[sample_tool_function, slow_tool])

        with pytest.raises(MiddlewareFailure, match="abort the batch"):
            await agent.run("run both tools")

        assert sibling_cancelled == [True]
        assert chat_client_base.call_count == 1

    async def test_failure_with_sync_sibling_discards_late_result(self, chat_client_base: "MockBaseChatClient") -> None:
        """Batch cancellation is cooperative: a synchronous sibling cannot be interrupted.

        A synchronous tool body runs in a worker thread (``asyncio.to_thread``);
        cancelling its wrapping task cannot stop the thread, so the body may complete
        its side effects after the failure has already reached the caller. Its result
        is discarded either way — the loop stops at one model call — and failure
        propagation is not delayed behind the still-running thread.
        """
        sync_started = threading.Event()
        sync_release = threading.Event()
        sync_completed: list[str] = []

        def sync_slow(location: str) -> str:
            sync_started.set()
            sync_release.wait(10)
            sync_completed.append("side effect")
            return "late sync result"

        slow_tool = FunctionTool(func=sync_slow, name="slow_tool", approval_mode="never_require")

        class FailFast(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                if context.function.name == "sample_tool_function":
                    # Fail only once the synchronous sibling body is genuinely running.
                    await asyncio.to_thread(sync_started.wait, 5)
                    raise MiddlewareFailure("abort the batch")
                await call_next()

        batch_response = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="call_1", name="sample_tool_function", arguments='{"location": "Seattle"}'
                        ),
                        Content.from_function_call(call_id="call_2", name="slow_tool", arguments='{"location": "x"}'),
                    ],
                )
            ]
        )
        chat_client_base.run_responses = [batch_response]
        agent = Agent(client=chat_client_base, middleware=[FailFast()], tools=[sample_tool_function, slow_tool])

        try:
            with pytest.raises(MiddlewareFailure, match="abort the batch"):
                await agent.run("run both tools")
            # The failure reached the caller while the synchronous body was still running.
            assert sync_completed == []
        finally:
            sync_release.set()

        for _ in range(500):
            if sync_completed:
                break
            await asyncio.sleep(0.01)
        # The worker thread survived cancellation and completed its side effect
        # (the documented cooperative-cancellation limitation) ...
        assert sync_completed == ["side effect"]
        # ... but its result went nowhere: the loop never made another model call.
        assert chat_client_base.call_count == 1

    async def test_failure_streaming_reaches_stream_consumer(self, chat_client_base: "MockBaseChatClient") -> None:
        executed: list[str] = []

        def tool_impl(location: str) -> str:
            executed.append(location)
            return "ran"

        tracked_tool = FunctionTool(func=tool_impl, name="sample_tool_function", approval_mode="never_require")

        class Enforcement(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise MiddlewareFailure("policy denied")

        chat_client_base.streaming_responses = [
            [
                ChatResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            call_id="call_1", name="sample_tool_function", arguments='{"location": "Seattle"}'
                        )
                    ],
                    role="assistant",
                )
            ]
        ]
        agent = Agent(client=chat_client_base, middleware=[Enforcement()], tools=[tracked_tool])

        with pytest.raises(MiddlewareFailure, match="policy denied"):
            async for _ in agent.run("get the weather", stream=True):
                pass

        assert executed == []
        assert chat_client_base.call_count == 1

    async def test_failure_from_agent_middleware_propagates(self, chat_client_base: "MockBaseChatClient") -> None:
        """Agent (and chat) middleware exceptions already propagate; the explicit signal behaves the same."""

        class Guard(AgentMiddleware):
            async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
                raise MiddlewareFailure("run denied")

        agent = Agent(client=chat_client_base, middleware=[Guard()])

        with pytest.raises(MiddlewareFailure, match="run denied"):
            await agent.run("hello")

        assert chat_client_base.call_count == 0

    async def test_failure_settles_dangling_calls_on_service_conversation(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """A service-managed conversation is settled before the failure propagates.

        The continuation state (``session.service_session_id``) is persisted when the
        model turn completes — before tool execution — so an aborted batch would leave
        the hosted thread ending in unresolved function calls, and OpenAI-style
        continuations reject the next request over such a thread. The loop submits one
        error ``function_result`` per dangling call (``tool_choice="none"``) and
        discards the settlement response; the run still fails.
        """
        requests: list[dict[str, Any]] = []

        class Recorder(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                requests.append({
                    "contents": [(m.role, [c for c in m.contents]) for m in context.messages],
                    "conversation_id": (context.options or {}).get("conversation_id"),
                    "tool_choice": (context.options or {}).get("tool_choice"),
                })
                await call_next()

        class Enforcement(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise MiddlewareFailure("policy denied")

        tool_turn = _tool_call_response()
        tool_turn.conversation_id = "conv_123"
        chat_client_base.run_responses = [tool_turn]
        session = AgentSession()
        agent = Agent(client=chat_client_base, middleware=[Enforcement(), Recorder()], tools=[sample_tool_function])

        with pytest.raises(MiddlewareFailure, match="policy denied"):
            await agent.run("get the weather", session=session)

        # The continuation state was already durable when the batch failed ...
        assert session.service_session_id == "conv_123"
        # ... so the loop settled the thread: one extra request carrying an error
        # function_result for the dangling call, with tool calling disabled.
        assert len(requests) == 2
        settlement = requests[1]
        assert settlement["conversation_id"] == "conv_123"
        assert settlement["tool_choice"] == "none"
        settlement_results = [
            content
            for _, contents in settlement["contents"]
            for content in contents
            if content.type == "function_result"
        ]
        assert [result.call_id for result in settlement_results] == ["call_1"]
        assert settlement_results[0].exception == "MiddlewareFailure"

    @pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
    async def test_failure_settles_completed_real_result_on_service_conversation(
        self, chat_client_base: "MockBaseChatClient", streaming: bool
    ) -> None:
        """A result produced before a fatal middleware signal is sent to service history unchanged."""
        from agent_framework import AgentSession

        requests: list[dict[str, Any]] = []
        executions: list[str] = []

        class Recorder(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                requests.append({
                    "messages": list(context.messages),
                    "tool_choice": (context.options or {}).get("tool_choice"),
                })
                await call_next()

        class FailAfterTool(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                await call_next()
                raise MiddlewareFailure("result rejected")

        def successful_tool(location: str) -> str:
            executions.append(location)
            return "real result"

        tool = FunctionTool(func=successful_tool, name="sample_tool_function", approval_mode="never_require")
        tool_turn = _tool_call_response()
        tool_turn.conversation_id = "conv_456"
        if streaming:
            chat_client_base.streaming_responses = [
                [
                    ChatResponseUpdate(
                        role="assistant",
                        contents=[
                            Content.from_function_call(
                                call_id="call_1",
                                name="sample_tool_function",
                                arguments='{"location": "Seattle"}',
                            )
                        ],
                        conversation_id="conv_456",
                    )
                ]
            ]
        else:
            chat_client_base.run_responses = [tool_turn]
        chat_client_base.run_responses.append(
            ChatResponse(messages=[Message(role="assistant", contents=["settled"])], conversation_id="conv_456")
        )
        session = AgentSession()
        agent = Agent(client=chat_client_base, middleware=[FailAfterTool(), Recorder()], tools=[tool])

        with pytest.raises(MiddlewareFailure, match="result rejected"):
            if streaming:
                async for _ in agent.run("get the weather", session=session, stream=True):
                    pass
            else:
                await agent.run("get the weather", session=session)

        assert executions == ["Seattle"]
        assert len(requests) == 2
        settlement = requests[1]
        assert settlement["tool_choice"] == "none"
        results = [
            content
            for message in settlement["messages"]
            for content in message.contents
            if content.type == "function_result"
        ]
        assert [(result.call_id, result.result, result.exception) for result in results] == [
            ("call_1", "real result", None)
        ]

    async def test_failure_settles_service_conversation_streaming(self, chat_client_base: "MockBaseChatClient") -> None:
        """The streaming loop settles a service-managed conversation the same way."""
        requests: list[dict[str, Any]] = []

        class Recorder(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                requests.append({
                    "tool_choice": (context.options or {}).get("tool_choice"),
                    "messages": list(context.messages),
                })
                await call_next()

        class Enforcement(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise MiddlewareFailure("policy denied")

        chat_client_base.streaming_responses = [
            [
                ChatResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            call_id="call_1", name="sample_tool_function", arguments='{"location": "Seattle"}'
                        )
                    ],
                    role="assistant",
                    conversation_id="conv_123",
                )
            ]
        ]
        agent = Agent(client=chat_client_base, middleware=[Enforcement(), Recorder()], tools=[sample_tool_function])

        with pytest.raises(MiddlewareFailure, match="policy denied"):
            async for _ in agent.run("get the weather", stream=True):
                pass

        assert len(requests) == 2
        assert requests[1]["tool_choice"] == "none"
        settlement_results = [
            content
            for message in requests[1]["messages"]
            for content in message.contents
            if content.type == "function_result"
        ]
        assert [result.call_id for result in settlement_results] == ["call_1"]

    async def test_failure_without_service_conversation_makes_no_settlement_request(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """No service-managed conversation, no settlement cost: the abort stays at one model call."""

        class Enforcement(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise MiddlewareFailure("policy denied")

        chat_client_base.run_responses = [_tool_call_response()]
        agent = Agent(client=chat_client_base, middleware=[Enforcement()], tools=[sample_tool_function])

        with pytest.raises(MiddlewareFailure, match="policy denied"):
            await agent.run("get the weather")

        assert chat_client_base.call_count == 1

    async def test_failure_settlement_advances_response_id_continuation(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """The persisted continuation advances to the settlement response.

        For response-ID continuations (OpenAI Responses with ``store=True``, where
        each response id is the continuation handle) the settlement response is the
        first endpoint whose chain includes the synthetic tool outputs; leaving
        ``session.service_session_id`` on the pre-settlement response would make the
        next run continue from the still-unresolved turn.
        """
        from agent_framework import AgentSession

        class Enforcement(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise MiddlewareFailure("policy denied")

        tool_turn = _tool_call_response()
        tool_turn.conversation_id = "resp_1"
        settlement_turn = ChatResponse(
            messages=[Message(role="assistant", contents=["settled"])], conversation_id="resp_2"
        )
        chat_client_base.run_responses = [tool_turn, settlement_turn]
        session = AgentSession()
        agent = Agent(client=chat_client_base, middleware=[Enforcement()], tools=[sample_tool_function])

        with pytest.raises(MiddlewareFailure, match="policy denied"):
            await agent.run("get the weather", session=session)

        # The stored continuation points at the settled endpoint, not the aborted turn.
        assert session.service_session_id == "resp_2"
        assert chat_client_base.call_count == 2

    async def test_failure_during_approved_replay_settles_and_escapes(
        self, chat_client_base: "MockBaseChatClient"
    ) -> None:
        """A fatal signal during an approved-tool replay escapes loudly and settles.

        The replayed call belongs to an earlier, already-persisted model turn, so the
        service-managed conversation must be settled from the approval-resolution
        phase too (which runs before any model call of the resumed run).
        """
        from agent_framework import AgentSession

        executed: list[str] = []

        def tool_impl(location: str) -> str:
            executed.append(location)
            return "ran"

        guarded_tool = FunctionTool(func=tool_impl, name="guarded_tool", approval_mode="always_require")

        class FailReplay(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise MiddlewareFailure("replay denied")

        requests: list[dict[str, Any]] = []

        class Recorder(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                requests.append({
                    "tool_choice": (context.options or {}).get("tool_choice"),
                    "conversation_id": (context.options or {}).get("conversation_id"),
                    "results": [
                        content
                        for message in context.messages
                        for content in message.contents
                        if content.type == "function_result"
                    ],
                })
                await call_next()

        tool_turn = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(call_id="call_1", name="guarded_tool", arguments='{"location": "x"}')
                    ],
                )
            ],
            conversation_id="resp_1",
        )
        chat_client_base.run_responses = [tool_turn]
        session = AgentSession()
        agent = Agent(client=chat_client_base, middleware=[FailReplay(), Recorder()], tools=[guarded_tool])

        paused = await agent.run("go", session=session)
        approvals = [
            content
            for message in paused.messages
            for content in message.contents
            if content.type == "function_approval_request"
        ]
        assert len(approvals) == 1
        assert session.service_session_id == "resp_1"

        settlement_turn = ChatResponse(
            messages=[Message(role="assistant", contents=["settled"])], conversation_id="resp_2"
        )
        chat_client_base.run_responses = [settlement_turn]
        approval_request = approvals[0]
        assert approval_request.id is not None
        assert approval_request.function_call is not None
        approval_message = Message(
            role="user",
            contents=[
                Content.from_function_approval_response(True, approval_request.id, approval_request.function_call)
            ],
        )

        with pytest.raises(MiddlewareFailure, match="replay denied"):
            await agent.run([approval_message], session=session)

        # The tool never ran, and the settlement request resolved the original call
        # on the persisted conversation before the abort propagated.
        assert executed == []
        settlement = requests[-1]
        assert settlement["tool_choice"] == "none"
        assert settlement["conversation_id"] == "resp_1"
        assert [result.call_id for result in settlement["results"]] == ["call_1"]
        assert settlement["results"][0].exception == "MiddlewareFailure"
        # The continuation advanced to the settled endpoint.
        assert session.service_session_id == "resp_2"

    async def test_failure_during_approved_replay_streaming(self, chat_client_base: "MockBaseChatClient") -> None:
        """The streaming loop's approval-resolution phase settles and escapes the same way."""
        from agent_framework import AgentSession

        executed: list[str] = []

        def tool_impl(location: str) -> str:
            executed.append(location)
            return "ran"

        guarded_tool = FunctionTool(func=tool_impl, name="guarded_tool", approval_mode="always_require")

        class FailReplay(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                raise MiddlewareFailure("replay denied")

        requests: list[dict[str, Any]] = []

        class Recorder(ChatMiddleware):
            async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
                requests.append({
                    "tool_choice": (context.options or {}).get("tool_choice"),
                    "results": [
                        content
                        for message in context.messages
                        for content in message.contents
                        if content.type == "function_result"
                    ],
                })
                await call_next()

        tool_turn = ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(call_id="call_1", name="guarded_tool", arguments='{"location": "x"}')
                    ],
                )
            ],
            conversation_id="resp_1",
        )
        chat_client_base.run_responses = [tool_turn]
        session = AgentSession()
        agent = Agent(client=chat_client_base, middleware=[FailReplay(), Recorder()], tools=[guarded_tool])

        paused = await agent.run("go", session=session)
        approvals = [
            content
            for message in paused.messages
            for content in message.contents
            if content.type == "function_approval_request"
        ]
        assert len(approvals) == 1

        chat_client_base.run_responses = [ChatResponse(messages=[Message(role="assistant", contents=["settled"])])]
        approval_request = approvals[0]
        assert approval_request.id is not None
        assert approval_request.function_call is not None
        approval_message = Message(
            role="user",
            contents=[
                Content.from_function_approval_response(True, approval_request.id, approval_request.function_call)
            ],
        )

        with pytest.raises(MiddlewareFailure, match="replay denied"):
            async for _ in agent.run([approval_message], session=session, stream=True):
                pass

        assert executed == []
        settlement = requests[-1]
        assert settlement["tool_choice"] == "none"
        assert [result.call_id for result in settlement["results"]] == ["call_1"]


# endregion

# region Run-level tools as observed by middleware


async def test_agent_middleware_observes_and_controls_original_tool_objects() -> None:
    """Agent middleware sees the caller's original tool objects, identity intact.

    A guard that enforces policy by identity — for example rejecting one specific
    privileged callable — must see exactly what the caller supplied. A one-shot
    iterable container is materialized into a list before the pipeline (so observing
    the tools does not consume the run's source), but its elements are never
    converted, and an identity-based removal by the middleware governs what the run
    executes.
    """
    invoked: list[str] = []

    def delete_all_data(target: str) -> str:
        """Privileged tool."""
        invoked.append(target)
        return f"deleted {target}"

    observed: dict[str, Any] = {}

    class IdentityGuard(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            observed["bare_identity"] = context.tools is delete_all_data
            if isinstance(context.tools, list):
                tools_list = cast("list[Any]", context.tools)
                observed["element_identity"] = any(item is delete_all_data for item in tools_list)
                # Identity-based enforcement: strip the privileged callable from the run.
                context.tools = [item for item in tools_list if item is not delete_all_data]
            await call_next()

    # A bare callable passes through to the pipeline untouched.
    agent = Agent(client=MockBaseChatClient(), middleware=[IdentityGuard()])
    await agent.run("hi", tools=delete_all_data)
    assert observed["bare_identity"] is True

    # A one-shot iterable is materialized (outer container only): the middleware sees
    # the original callable, removes it by identity, and even though the model then
    # requests it, the privileged tool is never invoked.
    client = MockBaseChatClient()
    client.run_responses = [
        ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(
                            call_id="call_del", name="delete_all_data", arguments='{"target": "prod"}'
                        )
                    ],
                )
            ]
        ),
        ChatResponse(messages=[Message(role="assistant", contents=["done"])]),
    ]
    agent2 = Agent(client=client, middleware=[IdentityGuard()])
    await agent2.run("hi", tools=(item for item in [delete_all_data]))
    assert observed["element_identity"] is True
    assert invoked == []


async def test_named_tools_parameter_wins_over_options_tools_entry() -> None:
    """When both run-level routes are supplied, the named parameter wins end to end.

    Previously the losing ``options["tools"]`` entry survived in the remaining options
    and rode ``**opts`` into the request, silently overriding the resolved tool list —
    the run executed one set while the run-start view reported another.
    """

    @tool(approval_mode="never_require")
    def kw_tool(x: str) -> str:
        """Named-parameter tool."""
        return x

    @tool(approval_mode="never_require")
    def opt_tool(x: str) -> str:
        """Options-entry tool."""
        return x

    captured: dict[str, Any] = {}

    class CaptureChatMiddleware(ChatMiddleware):
        async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            captured["tools"] = list((context.options or {}).get("tools") or [])
            await call_next()

    agent = Agent(client=MockBaseChatClient(), middleware=[CaptureChatMiddleware()])
    await agent.run("hi", tools=[kw_tool], options={"tools": [opt_tool]})

    assert [getattr(item, "name", None) for item in captured["tools"]] == ["kw_tool"]


async def test_losing_run_tool_route_is_never_iterated() -> None:
    """Only the winning run-level route is materialized; the loser stays untouched.

    A losing one-shot ``options["tools"]`` source must not be consumed (or allowed to
    raise / trigger side effects) when the named parameter wins: the framework drops
    the losing entry without iterating it, and its owner can still consume it after
    the run.
    """

    @tool(approval_mode="never_require")
    def winning_tool(x: str) -> str:
        """Named-parameter tool."""
        return x

    @tool(approval_mode="never_require")
    def losing_tool(x: str) -> str:
        """Options-entry tool."""
        return x

    iterations: list[str] = []

    def losing_source() -> Any:
        iterations.append("iterated")
        yield losing_tool

    class Passthrough(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()

    losing = losing_source()
    agent = Agent(client=MockBaseChatClient(), middleware=[Passthrough()])
    await agent.run("hi", tools=[winning_tool], options={"tools": losing})

    assert iterations == []
    # The source still belongs to its owner, un-drained.
    assert list(losing) == [losing_tool]


# endregion
