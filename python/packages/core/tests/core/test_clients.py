# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_framework import (
    EXCLUDE_REASON_KEY,
    EXCLUDED_KEY,
    GROUP_ANNOTATION_KEY,
    GROUP_TOKEN_COUNT_KEY,
    SUMMARIZED_BY_SUMMARY_ID_KEY,
    SUMMARY_OF_MESSAGE_IDS_KEY,
    Agent,
    AgentTriggeredCompactionStrategy,
    BaseChatClient,
    CharacterEstimatorTokenizer,
    ChatMiddleware,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    CompactionProvider,
    Content,
    FileHistoryProvider,
    InMemoryHistoryProvider,
    Message,
    SlidingWindowStrategy,
    SummarizationStrategy,
    SupportsChatGetResponse,
    TokenBudgetComposedStrategy,
    ToolResultCompactionStrategy,
    TruncationStrategy,
    annotate_message_groups,
    apply_compaction,
    included_messages,
    tool,
)
from agent_framework._sessions import LOCAL_HISTORY_CONVERSATION_ID
from agent_framework.exceptions import ChatClientInvalidRequestException
from agent_framework.security import ConfidentialityLabel, ContentLabel, SecureAgentConfig

if TYPE_CHECKING:
    from .conftest import MockBaseChatClient


class _NoOpChatMiddleware(ChatMiddleware):
    async def process(self, context: Any, call_next: Any) -> None:
        await call_next()


class _TupleMessagesChatMiddleware(ChatMiddleware):
    async def process(self, context: Any, call_next: Any) -> None:
        context.messages = tuple(context.messages)
        await call_next()


class _RestoreMessagesChatMiddleware(ChatMiddleware):
    async def process(self, context: Any, call_next: Any) -> None:
        original_messages = tuple(context.messages)
        await call_next()
        context.messages = original_messages


class _CompactAllButLatestChatMiddleware(ChatMiddleware):
    def __init__(self, *, terminate: bool = False) -> None:
        self.terminate = terminate

    async def process(self, context: Any, call_next: Any) -> None:
        messages = list(context.messages)
        annotate_message_groups(messages)
        summarized = messages[:-1]
        summary = Message(
            role="user",
            contents=["<summary of earlier conversation>"],
            message_id="summary_1",
            additional_properties={
                GROUP_ANNOTATION_KEY: {
                    SUMMARY_OF_MESSAGE_IDS_KEY: [message.message_id for message in summarized if message.message_id]
                }
            },
        )
        for message in summarized:
            annotation = message.additional_properties.setdefault(GROUP_ANNOTATION_KEY, {})
            annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] = summary.message_id
            message.additional_properties[EXCLUDED_KEY] = True
            message.additional_properties[EXCLUDE_REASON_KEY] = "test_compaction"
        messages.insert(0, summary)
        context.messages = list(included_messages(messages))
        if self.terminate:
            context.result = ChatResponse(messages=[Message(role="assistant", contents=["terminated"])])
            return
        await call_next()


class _FixedSummarizer:
    async def get_response(self, *args: Any, **kwargs: Any) -> ChatResponse:
        return ChatResponse(messages=[Message(role="assistant", contents=["SUMMARY"])])


class _FixedTokenizer:
    def __init__(self, token_count: int) -> None:
        self.token_count = token_count

    def count_tokens(self, text: str) -> int:
        return self.token_count


def test_chat_client_type(client: SupportsChatGetResponse):
    assert isinstance(client, SupportsChatGetResponse)


async def test_chat_client_get_response(client: SupportsChatGetResponse):
    response = await client.get_response([Message(role="user", contents=["Hello"])])
    assert response.text == "test response"
    assert response.messages[0].role == "assistant"


async def test_chat_client_get_response_streaming(client: SupportsChatGetResponse):
    async for update in client.get_response([Message(role="user", contents=["Hello"])], stream=True):
        assert update.text == "test streaming response " or update.text == "another update"
        assert update.role == "assistant"


def test_base_client(chat_client_base: SupportsChatGetResponse):
    assert isinstance(chat_client_base, BaseChatClient)
    assert isinstance(chat_client_base, SupportsChatGetResponse)


async def test_base_client_default_lifecycle(chat_client_base: BaseChatClient) -> None:
    await chat_client_base.close()
    async with chat_client_base as entered:
        assert entered is chat_client_base
        response = await entered.get_response([Message(role="user", contents=["Hello"])])
        assert response.text == "test response - Hello"
        updates = [update async for update in entered.get_response([Message("user", ["Hello"])], stream=True)]
        assert updates
    await chat_client_base.close()
    assert (await chat_client_base.get_response([Message("user", ["Again"])])).text == "test response - Again"


@pytest.mark.parametrize("error", [None, RuntimeError("body failed")])
async def test_base_client_context_calls_close(chat_client_base: BaseChatClient, error: BaseException | None) -> None:
    with patch.object(chat_client_base, "close", new_callable=AsyncMock) as close:
        if error is None:
            async with chat_client_base:
                close.assert_not_awaited()
        else:
            with pytest.raises(type(error)) as raised:
                async with chat_client_base:
                    raise error
            assert raised.value is error
        close.assert_awaited_once_with()


async def test_base_client_context_closes_on_cancellation(chat_client_base: BaseChatClient) -> None:
    entered = asyncio.Event()

    async def run_client() -> None:
        async with chat_client_base:
            entered.set()
            await asyncio.Event().wait()

    with patch.object(chat_client_base, "close", new_callable=AsyncMock) as close:
        task = asyncio.create_task(run_client())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()
        close.assert_awaited_once_with()


@pytest.mark.parametrize("error", [None, RuntimeError("body failed")])
async def test_base_client_context_accepts_sync_close(
    chat_client_base: BaseChatClient, error: RuntimeError | None
) -> None:
    with patch.object(chat_client_base, "close", new_callable=MagicMock, return_value=None) as close:
        if error is None:
            async with chat_client_base:
                close.assert_not_called()
        else:
            with pytest.raises(RuntimeError) as raised:
                async with chat_client_base:
                    raise error
            assert raised.value is error
        close.assert_called_once_with()


async def test_base_client_context_propagates_cleanup_failure(chat_client_base: BaseChatClient) -> None:
    with (
        patch.object(chat_client_base, "close", new_callable=AsyncMock, side_effect=RuntimeError("close failed")),
        pytest.raises(RuntimeError, match="close failed"),
    ):
        async with chat_client_base:
            pass


async def test_base_client_context_closes_after_early_stream_exit(chat_client_base: BaseChatClient) -> None:
    with patch.object(chat_client_base, "close", new_callable=AsyncMock) as close:
        async with chat_client_base:
            async with chat_client_base.get_response([Message("user", ["Hello"])], stream=True) as stream:
                async for update in stream:
                    assert update.text
                    break
            close.assert_not_awaited()
        close.assert_awaited_once_with()


def test_base_client_rejects_direct_additional_properties(chat_client_base: SupportsChatGetResponse) -> None:
    with pytest.raises(TypeError):
        type(chat_client_base)(legacy_key="legacy-value")  # type: ignore[call-arg]  # pyrefly: ignore[bad-instantiation, unexpected-keyword]  # ty: ignore[unknown-argument]


def test_base_client_as_agent_uses_explicit_additional_properties(chat_client_base: SupportsChatGetResponse) -> None:
    agent = chat_client_base.as_agent(additional_properties={"team": "core"})  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    assert agent.additional_properties == {"team": "core"}


def test_base_client_as_agent_rejects_function_invocation_configuration(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    with pytest.raises(
        TypeError,
        match=r"as_agent\(\) got an unexpected keyword argument 'function_invocation_configuration'",
    ):
        chat_client_base.as_agent(function_invocation_configuration={"enabled": False})  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_base_client_get_response_uses_explicit_client_kwargs(chat_client_base: SupportsChatGetResponse) -> None:
    async def fake_inner_get_response(**kwargs):
        assert kwargs["trace_id"] == "trace-123"
        assert "function_invocation_kwargs" not in kwargs
        return ChatResponse(messages=[Message(role="assistant", contents=["ok"])])

    with patch.object(
        chat_client_base,
        "_inner_get_response",
        side_effect=fake_inner_get_response,
    ) as mock_inner_get_response:
        await chat_client_base.get_response(
            [Message(role="user", contents=["hello"])],
            function_invocation_kwargs={"tool_request_id": "tool-123"},
            client_kwargs={"trace_id": "trace-123"},
        )
        mock_inner_get_response.assert_called_once()


async def test_base_client_get_response(chat_client_base: SupportsChatGetResponse):
    response = await chat_client_base.get_response([Message(role="user", contents=["Hello"])])
    assert response.messages[0].role == "assistant"
    assert response.messages[0].text == "test response - Hello"


async def test_base_client_get_response_streaming(chat_client_base: SupportsChatGetResponse):
    async for update in chat_client_base.get_response([Message(role="user", contents=["Hello"])], stream=True):
        assert update.text == "update - Hello" or update.text == "another update"


async def test_base_client_applies_compaction_before_non_streaming_inner_call(
    chat_client_base: SupportsChatGetResponse,
):
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = TruncationStrategy(max_n=1, compact_to=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    captured_roles: list[list[str]] = []
    original = chat_client_base._get_non_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    async def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_roles.append([message.role for message in messages])
        return await original(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]
    await chat_client_base.get_response([
        Message(role="user", contents=["Hello"]),
        Message(role="assistant", contents=["Previous response"]),
    ])
    assert captured_roles == [["assistant"]]


async def test_base_client_applies_compaction_before_streaming_inner_call(
    chat_client_base: SupportsChatGetResponse,
):
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = TruncationStrategy(max_n=1, compact_to=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    captured_roles: list[list[str]] = []
    original = chat_client_base._get_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ):
        captured_roles.append([message.role for message in messages])
        return original(messages=messages, options=options, **kwargs)

    chat_client_base._get_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]
    async for _ in chat_client_base.get_response(
        [
            Message(role="user", contents=["Hello"]),
            Message(role="assistant", contents=["Previous response"]),
        ],
        stream=True,
    ):
        pass
    assert captured_roles == [["assistant"]]


async def test_base_client_per_call_compaction_override_applies_before_inner_call(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    captured_roles: list[list[str]] = []
    original = chat_client_base._get_non_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    async def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_roles.append([message.role for message in messages])
        return await original(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]
    await chat_client_base.get_response(
        [
            Message(role="user", contents=["Hello"]),
            Message(role="assistant", contents=["Previous response"]),
        ],
        compaction_strategy=TruncationStrategy(max_n=1, compact_to=1),
    )
    assert captured_roles == [["assistant"]]


@pytest.mark.parametrize("stream", [False, True])
async def test_agent_triggered_compaction_rejects_default_service_storage(
    chat_client_base: SupportsChatGetResponse,
    stream: bool,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.STORES_BY_DEFAULT = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    strategy = AgentTriggeredCompactionStrategy(TruncationStrategy(max_n=2, compact_to=1))

    with pytest.raises(ChatClientInvalidRequestException, match="store=False"):
        if stream:
            response_stream = chat_client_base.get_response(
                [Message(role="user", contents=["Hello"])],
                stream=True,
                compaction_strategy=strategy,
            )
            async for _ in response_stream:
                pass
        else:
            response = chat_client_base.get_response(
                [Message(role="user", contents=["Hello"])],
                stream=False,
                compaction_strategy=strategy,
            )
            _ = await response


async def test_agent_triggered_compaction_rejects_explicit_store_true(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    strategy = AgentTriggeredCompactionStrategy(TruncationStrategy(max_n=2, compact_to=1))

    with pytest.raises(ChatClientInvalidRequestException, match="store=False"):
        await chat_client_base.get_response(
            [Message(role="user", contents=["Hello"])],
            options=ChatOptions(store=True),
            compaction_strategy=strategy,
        )


async def test_nested_agent_triggered_compaction_rejects_service_storage(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    class StrategyWrapper:
        def __init__(self, strategy: Any) -> None:
            self.inner = strategy
            self.requires_client_managed_history = strategy.requires_client_managed_history

        async def __call__(self, messages: list[Message]) -> bool:
            return await self.inner(messages)

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.STORES_BY_DEFAULT = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    strategy = StrategyWrapper(AgentTriggeredCompactionStrategy(TruncationStrategy(max_n=2, compact_to=1)))

    with pytest.raises(ChatClientInvalidRequestException, match="store=False"):
        await chat_client_base.get_response(
            [Message(role="user", contents=["Hello"])],
            compaction_strategy=strategy,
        )


async def test_composed_agent_triggered_compaction_rejects_service_storage(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.STORES_BY_DEFAULT = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    tokenizer = _FixedTokenizer(1)
    strategy = TokenBudgetComposedStrategy(
        token_budget=1,
        tokenizer=tokenizer,
        strategies=[AgentTriggeredCompactionStrategy(TruncationStrategy(max_n=2, compact_to=1))],
    )

    assert strategy.requires_client_managed_history is True
    with pytest.raises(ChatClientInvalidRequestException, match="store=False"):
        await chat_client_base.get_response(
            [Message(role="user", contents=["Hello"])],
            compaction_strategy=strategy,
        )


async def test_agent_triggered_compaction_rejects_service_conversation_id(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    strategy = AgentTriggeredCompactionStrategy(TruncationStrategy(max_n=2, compact_to=1))

    with pytest.raises(ChatClientInvalidRequestException, match="service-managed continuation"):
        await chat_client_base.get_response(
            [Message(role="user", contents=["Hello"])],
            options=ChatOptions(store=False, conversation_id="service-conversation"),
            compaction_strategy=strategy,
        )


@pytest.mark.parametrize("conversation_id", [None, LOCAL_HISTORY_CONVERSATION_ID])
async def test_agent_triggered_compaction_allows_client_managed_history(
    chat_client_base: SupportsChatGetResponse,
    conversation_id: str | None,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.STORES_BY_DEFAULT = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    strategy = AgentTriggeredCompactionStrategy(TruncationStrategy(max_n=2, compact_to=1))
    options = ChatOptions(store=False)
    if conversation_id is not None:
        options["conversation_id"] = conversation_id

    response = await chat_client_base.get_response(
        [Message(role="user", contents=["Hello"])],
        options=options,
        compaction_strategy=strategy,
    )

    assert response.text == "test response - Hello"


async def test_base_client_per_call_tokenizer_override_annotates_messages(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    captured_token_counts: list[list[int | None]] = []
    original = chat_client_base._get_non_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    async def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_token_counts.append([
            group.get(GROUP_TOKEN_COUNT_KEY) if isinstance(group, dict) else None
            for group in (message.additional_properties.get(GROUP_ANNOTATION_KEY) for message in messages)
        ])
        return await original(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]
    await chat_client_base.get_response(
        [
            Message(role="user", contents=["Hello"]),
            Message(role="assistant", contents=["Previous response"]),
        ],
        compaction_strategy=SlidingWindowStrategy(keep_last_groups=2),
        tokenizer=_FixedTokenizer(17),
    )
    assert captured_token_counts == [[17, 17]]


async def test_base_client_per_call_tokenizer_override_without_strategy_annotates_messages(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    captured_token_counts: list[list[int | None]] = []
    original = chat_client_base._get_non_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    async def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_token_counts.append([
            group.get(GROUP_TOKEN_COUNT_KEY) if isinstance(group, dict) else None
            for group in (message.additional_properties.get(GROUP_ANNOTATION_KEY) for message in messages)
        ])
        return await original(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]
    await chat_client_base.get_response(
        [
            Message(role="user", contents=["Hello"]),
            Message(role="assistant", contents=["Previous response"]),
        ],
        tokenizer=_FixedTokenizer(17),
    )
    assert captured_token_counts == [[17, 17]]


async def test_base_client_default_tokenizer_without_strategy_annotates_messages(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.tokenizer = _FixedTokenizer(19)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    captured_token_counts: list[list[int | None]] = []
    original = chat_client_base._get_non_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    async def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_token_counts.append([
            group.get(GROUP_TOKEN_COUNT_KEY) if isinstance(group, dict) else None
            for group in (message.additional_properties.get(GROUP_ANNOTATION_KEY) for message in messages)
        ])
        return await original(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]
    await chat_client_base.get_response([
        Message(role="user", contents=["Hello"]),
        Message(role="assistant", contents=["Previous response"]),
    ])
    assert captured_token_counts == [[19, 19]]


def _tool_call_response(call_id: str, location: str) -> ChatResponse:
    return ChatResponse(
        messages=Message(
            role="assistant",
            contents=[
                Content.from_function_call(
                    call_id=call_id,
                    name="lookup_weather",
                    arguments=f'{{"location": "{location}"}}',
                )
            ],
        ),
        response_id=f"resp_{call_id}",
    )


def _is_tool_result_summary(message: Message) -> bool:
    text = message.text or ""
    return message.role == "assistant" and text.startswith("[Tool results:")


@pytest.mark.parametrize(
    "chat_middleware",
    [None, _NoOpChatMiddleware(), _TupleMessagesChatMiddleware(), _RestoreMessagesChatMiddleware()],
    ids=["none", "list", "tuple", "restore"],
)
async def test_function_loop_persists_inserted_summaries_across_iterations(
    chat_client_base: SupportsChatGetResponse,
    chat_middleware: ChatMiddleware | None,
) -> None:
    # Regression test for #4991: compaction inserts summary messages and excludes the
    # originals. Across tool-loop iterations the exclusion flags persisted (shared Message
    # objects) but the inserted summaries were dropped (they only lived on a throwaway copy),
    # so older tool groups were silently lost with no summary representing them.
    chat_client_base.function_invocation_configuration["enabled"] = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.function_invocation_configuration["max_iterations"] = 3  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = ToolResultCompactionStrategy(keep_last_tool_call_groups=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    if chat_middleware is not None:
        chat_client_base.chat_middleware = [chat_middleware]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    @tool(name="lookup_weather", approval_mode="never_require")
    def lookup_weather(location: str) -> str:
        return f"Weather in {location}: sunny"

    chat_client_base.run_responses = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _tool_call_response("call_1", "London"),
        _tool_call_response("call_2", "Paris"),
        _tool_call_response("call_3", "Tokyo"),
    ]

    captured_inputs: list[list[Message]] = []
    original = chat_client_base._get_non_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    async def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_inputs.append(list(messages))
        return await original(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]

    await chat_client_base.get_response(
        [Message(role="user", contents=["What is the weather in London?"])],
        options={"tools": [lookup_weather]},  # type: ignore[typeddict-unknown-key]
    )

    # The final model call should represent every compacted tool group with a summary.
    # Two older tool groups get collapsed (London, Paris) while the last (Tokyo) is kept.
    final_input = captured_inputs[-1]
    summaries = [message for message in final_input if _is_tool_result_summary(message)]
    summary_text = " ".join(message.text or "" for message in summaries)

    assert len(summaries) == 2, [message.text for message in final_input]
    assert "London" in summary_text
    assert "Paris" in summary_text


def _tool_call_update(call_id: str, location: str) -> list[ChatResponseUpdate]:
    return [
        ChatResponseUpdate(
            contents=[
                Content.from_function_call(
                    call_id=call_id,
                    name="lookup_weather",
                    arguments=f'{{"location": "{location}"}}',
                )
            ],
            role="assistant",
            finish_reason="stop",
            response_id=f"resp_{call_id}",
        )
    ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["client", "provider", "per_call_file"])
async def test_secure_agent_reuses_live_compaction_summaries(
    chat_client_base: MockBaseChatClient, stream: bool, mode: str, tmp_path: Path
) -> None:
    """Keep live summaries usable across model calls; reloaded per-call summaries stop the run."""
    history = FileHistoryProvider(storage_path=tmp_path) if mode == "per_call_file" else InMemoryHistoryProvider()
    security = SecureAgentConfig(
        message_labeler=lambda _source, _message: ContentLabel(confidentiality=ConfidentialityLabel.PRIVATE)
    )
    strategy = ToolResultCompactionStrategy(keep_last_tool_call_groups=0)
    executed: list[str] = []

    @tool(
        name="lookup_weather",
        additional_properties={"accepts_untrusted": True, "max_allowed_confidentiality": "private"},
    )
    def lookup_weather(location: str) -> str:
        executed.append(location)
        return "sunny"

    agent = Agent(
        client=chat_client_base,
        tools=[lookup_weather],
        context_providers=(
            [history, CompactionProvider(before_strategy=strategy), security]
            if mode == "provider"
            else [history, security]
        ),
        compaction_strategy=None if mode == "provider" else strategy,
        tokenizer=CharacterEstimatorTokenizer(),
        require_per_service_call_history_persistence=mode == "per_call_file",
    )
    session = agent.create_session()
    await history.save_messages(
        session.session_id,
        [
            Message(role="user", contents=["Previous question"]),
            _tool_call_response("previous-call", "London").messages[0],
            Message(role="tool", contents=[Content.from_function_result(call_id="previous-call", result="sunny")]),
            Message(role="assistant", contents=["Previous answer"]),
        ],
        state=session.state.setdefault(history.source_id, {}),
    )
    final = Message(role="assistant", contents=["Done"])
    chat_client_base.run_responses = [
        _tool_call_response("current-call", "Paris"),
        ChatResponse(messages=[final]),
    ]
    chat_client_base.streaming_responses = [
        _tool_call_update("current-call", "Paris"),
        [ChatResponseUpdate(role="assistant", contents=final.contents)],
    ]
    method = "_get_streaming_response" if stream else "_get_non_streaming_response"
    with patch.object(chat_client_base, method, wraps=getattr(chat_client_base, method)) as model:

        async def run() -> Any:
            if stream:
                return await agent.run("Current question", session=session, stream=True).get_final_response()
            return await agent.run("Current question", session=session)

        if mode == "per_call_file":
            # Per-call persistence reloads the summary as a new object; FIDES cannot verify it in-run.
            with pytest.raises(ValueError, match="without verified input labels"):
                await run()
            assert executed == ["Paris"]
            assert model.call_count == 1
            return
        response = await run()

    assert response.messages[-1].text == "Done"
    assert executed == ["Paris"]
    first, second = [call.kwargs["messages"] for call in model.call_args_list]
    first_summary = next(message for message in first if _is_tool_result_summary(message))
    assert any(message.text == first_summary.text for message in second)


@pytest.mark.parametrize("with_chat_middleware", [False, True])
async def test_function_loop_persists_inserted_summaries_across_iterations_streaming(
    chat_client_base: SupportsChatGetResponse,
    with_chat_middleware: bool,
) -> None:
    # Streaming counterpart of the #4991 regression test: the summary persistence fix in
    # ``_prepare_messages_for_model_call`` must cover the streaming tool loop too.
    chat_client_base.function_invocation_configuration["enabled"] = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.function_invocation_configuration["max_iterations"] = 3  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = ToolResultCompactionStrategy(keep_last_tool_call_groups=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    if with_chat_middleware:
        chat_client_base.chat_middleware = [_NoOpChatMiddleware()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    @tool(name="lookup_weather", approval_mode="never_require")
    def lookup_weather(location: str) -> str:
        return f"Weather in {location}: sunny"

    chat_client_base.streaming_responses = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _tool_call_update("call_1", "London"),
        _tool_call_update("call_2", "Paris"),
        _tool_call_update("call_3", "Tokyo"),
    ]

    captured_inputs: list[list[Message]] = []
    original = chat_client_base._get_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ):
        captured_inputs.append(list(messages))
        return original(messages=messages, options=options, **kwargs)

    chat_client_base._get_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]

    stream = chat_client_base.get_response(
        [Message(role="user", contents=["What is the weather in London?"])],
        stream=True,
        options={"tools": [lookup_weather]},  # type: ignore[typeddict-unknown-key]
    )
    async for _ in stream:
        pass

    final_input = captured_inputs[-1]
    summaries = [message for message in final_input if _is_tool_result_summary(message)]
    summary_text = " ".join(message.text or "" for message in summaries)

    assert len(summaries) == 2, [message.text for message in final_input]
    assert "London" in summary_text
    assert "Paris" in summary_text


async def test_function_loop_returns_compaction_summaries_in_final_response(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    # Regression test for #8099: compaction excludes tool groups via flags on Message
    # objects shared with the returned transcript, but inserts summary messages only into
    # the model-input list. The final response kept only the exclusion flags, so persisted
    # history (loaded with skip_excluded=True) silently lost the summarized tool results.
    chat_client_base.function_invocation_configuration["enabled"] = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.function_invocation_configuration["max_iterations"] = 3  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = ToolResultCompactionStrategy(keep_last_tool_call_groups=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    @tool(name="lookup_weather", approval_mode="never_require")
    def lookup_weather(location: str) -> str:
        return f"Weather in {location}: sunny"

    chat_client_base.run_responses = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _tool_call_response("call_1", "London"),
        _tool_call_response("call_2", "Paris"),
        ChatResponse(messages=Message(role="assistant", contents=["done"]), response_id="resp_done"),
    ]

    response = await chat_client_base.get_response(
        [Message(role="user", contents=["What is the weather in London?"])],
        options={"tools": [lookup_weather]},  # type: ignore[typeddict-unknown-key]
    )

    def _is_call(message: Message, call_id: str) -> bool:
        return any(content.type == "function_call" and content.call_id == call_id for content in message.contents)

    def _is_result(message: Message, call_id: str) -> bool:
        return any(content.type == "function_result" and content.call_id == call_id for content in message.contents)

    summary_index = next(
        (index for index, message in enumerate(response.messages) if _is_tool_result_summary(message)), None
    )
    first_call_1_index = next(
        (index for index, message in enumerate(response.messages) if _is_call(message, "call_1")), None
    )
    call_messages = {
        call_id: [
            message for message in response.messages if _is_call(message, call_id) or _is_result(message, call_id)
        ]
        for call_id in ("call_1", "call_2")
    }

    assert summary_index is not None, [message.text for message in response.messages]
    assert "London" in (response.messages[summary_index].text or "")
    # The summary replaces the excluded group in transcript order: it precedes the group it summarizes.
    assert first_call_1_index is not None
    assert summary_index < first_call_1_index
    assert all(message.additional_properties.get(EXCLUDED_KEY, False) for message in call_messages["call_1"]), [
        message.additional_properties for message in call_messages["call_1"]
    ]
    assert call_messages["call_2"]
    assert not any(message.additional_properties.get(EXCLUDED_KEY, False) for message in call_messages["call_2"])


async def test_function_loop_returns_compaction_summaries_when_iteration_budget_exhausted(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    # Companion of test_function_loop_returns_compaction_summaries_in_final_response for the
    # max-iterations terminal path: summaries inserted before the final no-tools model call
    # must reach the returned transcript too, not only the model input.
    chat_client_base.function_invocation_configuration["enabled"] = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.function_invocation_configuration["max_iterations"] = 3  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = ToolResultCompactionStrategy(keep_last_tool_call_groups=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    @tool(name="lookup_weather", approval_mode="never_require")
    def lookup_weather(location: str) -> str:
        return f"Weather in {location}: sunny"

    chat_client_base.run_responses = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _tool_call_response("call_1", "London"),
        _tool_call_response("call_2", "Paris"),
        _tool_call_response("call_3", "Tokyo"),
    ]

    response = await chat_client_base.get_response(
        [Message(role="user", contents=["What is the weather in London?"])],
        options={"tools": [lookup_weather]},  # type: ignore[typeddict-unknown-key]
    )

    summaries = [message for message in response.messages if _is_tool_result_summary(message)]
    summary_text = " ".join(message.text or "" for message in summaries)

    def _first_call_index(call_id: str) -> int | None:
        return next(
            (
                index
                for index, message in enumerate(response.messages)
                if any(content.type == "function_call" and content.call_id == call_id for content in message.contents)
            ),
            None,
        )

    assert len(summaries) == 2, [message.text for message in response.messages]
    assert "London" in summary_text
    assert "Paris" in summary_text
    # Each summary precedes the excluded group it replaces in transcript order.
    first_call_1_index = _first_call_index("call_1")
    first_call_2_index = _first_call_index("call_2")
    assert first_call_1_index is not None and first_call_2_index is not None
    london_summary_index = next(
        index
        for index, message in enumerate(response.messages)
        if _is_tool_result_summary(message) and "London" in (message.text or "")
    )
    paris_summary_index = next(
        index
        for index, message in enumerate(response.messages)
        if _is_tool_result_summary(message) and "Paris" in (message.text or "")
    )
    assert london_summary_index < first_call_1_index
    assert paris_summary_index < first_call_2_index


@pytest.mark.parametrize(
    ("caller_role", "expected_summary"),
    [("system", "SUMMARY"), ("user", "tool-result")],
    ids=["transcript-owned", "includes-caller-input"],
)
async def test_function_loop_reconciles_nested_compaction_summaries(
    chat_client_base: SupportsChatGetResponse,
    caller_role: Any,
    expected_summary: str,
) -> None:
    class _CompactToolResultsBeforeDownstream(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            assert isinstance(context.messages, list)
            await apply_compaction(
                context.messages,
                strategy=ToolResultCompactionStrategy(keep_last_tool_call_groups=1),
            )
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.function_invocation_configuration["max_iterations"] = 3  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [_CompactToolResultsBeforeDownstream()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = SummarizationStrategy(  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        client=_FixedSummarizer(),  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        target_count=2,
        threshold=0,
    )

    @tool(name="lookup_weather", approval_mode="never_require")
    def lookup_weather(location: str) -> str:
        return f"Weather in {location}: sunny"

    chat_client_base.run_responses = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _tool_call_response("call_1", "London"),
        _tool_call_response("call_2", "Paris"),
        ChatResponse(messages=Message(role="assistant", contents=["done"]), response_id="resp_done"),
    ]

    response = await chat_client_base.get_response(
        [Message(role=caller_role, contents=["Weather request"])],
        options={"tools": [lookup_weather]},  # type: ignore[typeddict-unknown-key]
    )

    included_messages = [
        message for message in response.messages if not message.additional_properties.get(EXCLUDED_KEY, False)
    ]
    if expected_summary == "SUMMARY":
        assert [message.text for message in included_messages].count("SUMMARY") == 1
        assert not any(_is_tool_result_summary(message) for message in included_messages)
    else:
        assert not any(message.text == "SUMMARY" for message in response.messages)
        assert sum(_is_tool_result_summary(message) for message in included_messages) == 1


@pytest.mark.parametrize("terminal_kind", ["approval", "user-input", "middleware-termination"])
async def test_function_loop_returns_compacted_transcript_on_early_terminal_exit(
    chat_client_base: SupportsChatGetResponse,
    terminal_kind: str,
) -> None:
    from agent_framework._middleware import FunctionMiddleware, MiddlewareTermination
    from agent_framework.exceptions import UserInputRequiredException

    class _TerminateTerminalTool(FunctionMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            if context.function.name == "terminal_tool":
                context.result = "terminated by middleware"
                raise MiddlewareTermination
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.function_invocation_configuration["max_iterations"] = 4  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = ToolResultCompactionStrategy(keep_last_tool_call_groups=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    @tool(name="lookup_weather", approval_mode="never_require")
    def lookup_weather(location: str) -> str:
        return f"Weather in {location}: sunny"

    if terminal_kind == "approval":

        @tool(name="terminal_tool", approval_mode="always_require")
        def terminal_tool() -> str:
            return "approved"

    elif terminal_kind == "user-input":

        @tool(name="terminal_tool", approval_mode="never_require")
        def terminal_tool() -> str:
            raise UserInputRequiredException(
                contents=[Content.from_oauth_consent_request(consent_link="https://example.com/consent")]
            )

    else:

        @tool(name="terminal_tool", approval_mode="never_require")
        def terminal_tool() -> str:
            return "should not execute"

    chat_client_base.run_responses = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _tool_call_response("call_1", "London"),
        _tool_call_response("call_2", "Paris"),
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[Content.from_function_call(call_id="call_terminal", name="terminal_tool", arguments="{}")],
            ),
            response_id="resp_terminal",
        ),
    ]
    client_kwargs = {"middleware": [_TerminateTerminalTool()]} if terminal_kind == "middleware-termination" else None

    response = await chat_client_base.get_response(
        [Message(role="user", contents=["Run the tools"])],
        options={"tools": [lookup_weather, terminal_tool]},  # type: ignore[typeddict-unknown-key]
        client_kwargs=client_kwargs,
    )

    summary_index = next(index for index, message in enumerate(response.messages) if _is_tool_result_summary(message))
    first_call_index = next(
        index
        for index, message in enumerate(response.messages)
        if any(content.type == "function_call" and content.call_id == "call_1" for content in message.contents)
    )
    correlated_contents = [
        content
        for message in response.messages
        for content in message.contents
        if content.call_id in {"call_1", "call_2", "call_terminal"}
    ]

    assert summary_index < first_call_index
    assert "London" in (response.messages[summary_index].text or "")
    assert sum(content.call_id == "call_1" for content in correlated_contents) == 2
    assert sum(content.call_id == "call_2" for content in correlated_contents) == 2
    expected_terminal_types = {
        "approval": ["function_call"],
        "user-input": ["function_call", "function_result", "oauth_consent_request"],
        "middleware-termination": ["function_call", "function_result"],
    }
    assert [content.type for content in correlated_contents if content.call_id == "call_terminal"] == (
        expected_terminal_types[terminal_kind]
    )
    if terminal_kind == "approval":
        assert any(
            content.type == "function_approval_request" for message in response.messages for content in message.contents
        )
    elif terminal_kind == "user-input":
        assert any(content.user_input_request for message in response.messages for content in message.contents)
    else:
        assert any(
            content.type == "function_result" and content.result == "terminated by middleware"
            for message in response.messages
            for content in message.contents
        )


@pytest.mark.parametrize("with_chat_middleware", [False, True])
async def test_function_loop_compaction_conversation_id_mode_does_not_resend_history(
    chat_client_base: SupportsChatGetResponse,
    with_chat_middleware: bool,
) -> None:
    # In conversation-id mode the server owns prior context, so the tool loop clears
    # ``prepped_messages`` and only sends the latest message. Compaction must not fight that
    # by re-inserting summaries or re-sending earlier turns.
    chat_client_base.function_invocation_configuration["enabled"] = True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.function_invocation_configuration["max_iterations"] = 3  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = ToolResultCompactionStrategy(keep_last_tool_call_groups=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    if with_chat_middleware:
        chat_client_base.chat_middleware = [_NoOpChatMiddleware()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    @tool(name="lookup_weather", approval_mode="never_require")
    def lookup_weather(location: str) -> str:
        return f"Weather in {location}: sunny"

    def _conversation_tool_call(call_id: str, location: str) -> ChatResponse:
        response = _tool_call_response(call_id, location)
        response.conversation_id = "conv_1"
        return response

    chat_client_base.run_responses = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _conversation_tool_call("call_1", "London"),
        _conversation_tool_call("call_2", "Paris"),
        _conversation_tool_call("call_3", "Tokyo"),
    ]

    captured_inputs: list[list[Message]] = []
    original = chat_client_base._get_non_streaming_response  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    async def _capture(
        *,
        messages: list[Message],
        options: dict[str, Any],
        **kwargs: Any,
    ) -> ChatResponse:
        captured_inputs.append(list(messages))
        return await original(messages=messages, options=options, **kwargs)

    chat_client_base._get_non_streaming_response = _capture  # type: ignore[attr-defined, method-assign]  # ty: ignore[missing-attribute]

    await chat_client_base.get_response(
        [Message(role="user", contents=["What is the weather in London?"])],
        options={"tools": [lookup_weather]},  # type: ignore[typeddict-unknown-key]
    )

    # After the conversation id is established the loop only forwards the latest message,
    # so subsequent model calls never receive the full history or summary messages.
    for sent in captured_inputs[1:]:
        assert len(sent) <= 1, [message.text for message in sent]
        assert not any(_is_tool_result_summary(message) for message in sent)


async def test_chat_middleware_does_not_persist_summary_of_middleware_messages(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    class _InsertEphemeralMessage(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            context.messages.insert(1, Message(role="user", contents=["ephemeral middleware context"]))
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [_InsertEphemeralMessage()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = SummarizationStrategy(  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        client=_FixedSummarizer(),  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        target_count=1,
        threshold=0,
    )
    messages = [
        Message(role="user", contents=["original request"]),
        Message(role="assistant", contents=["old response"]),
        Message(role="user", contents=["latest request"]),
    ]

    await chat_client_base.get_response(messages)

    assert [message.text for message in messages] == ["original request", "old response", "latest request"]
    assert all(not message.additional_properties.get("_excluded", False) for message in messages)


@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
@pytest.mark.parametrize("record_replacements", [True, False], ids=["registered", "unregistered"])
async def test_chat_middleware_reconciles_recorded_message_replacements(
    chat_client_base: SupportsChatGetResponse,
    caplog: pytest.LogCaptureFixture,
    stream: bool,
    record_replacements: bool,
) -> None:
    class _SplitToolMessage(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            rewritten: list[Message] = []
            for message in context.messages:
                if message.role != "tool":
                    rewritten.append(message)
                    continue
                tool_replacement = Message(role="tool", contents=["tool text"])
                promoted_replacement = Message(role="user", contents=["promoted rich content"])
                if record_replacements:
                    context.record_message_replacement(tool_replacement, message)
                    context.record_message_replacement(promoted_replacement, message)
                rewritten.extend((tool_replacement, promoted_replacement))
            context.messages = rewritten
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _SplitToolMessage(),
        _CompactAllButLatestChatMiddleware(),
    ]
    messages = [
        Message(role="user", contents=["q1"]),
        Message(role="tool", contents=["tool output"]),
        Message(role="user", contents=["q2"]),
    ]

    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        if stream:
            stream_response = chat_client_base.get_response(messages, stream=True)
            async for _ in stream_response:
                pass
        else:
            await chat_client_base.get_response(messages)

    rejection_records = [
        record for record in caplog.records if record.getMessage().startswith("Rejected 1 compaction summary message")
    ]
    if not record_replacements:
        assert [message.text for message in messages] == ["q1", "tool output", "q2"]
        assert all(message.additional_properties.get(EXCLUDED_KEY) is not True for message in messages)
        assert len(rejection_records) == 1
        assert rejection_records[0].__dict__["compaction_rejected_summary_count"] == 1
        assert all(message.text not in rejection_records[0].getMessage() for message in messages)
        return

    assert [message.text for message in messages] == [
        "<summary of earlier conversation>",
        "q1",
        "tool output",
        "q2",
    ]
    assert rejection_records == []
    for source_message in messages[1:3]:
        assert source_message.additional_properties[EXCLUDED_KEY] is True
        assert source_message.additional_properties[EXCLUDE_REASON_KEY] == "test_compaction"
        annotation = source_message.additional_properties[GROUP_ANNOTATION_KEY]
        assert annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] == "summary_1"
    assert messages[3].additional_properties.get(EXCLUDED_KEY) is not True


async def test_chat_middleware_reconciles_transitive_message_replacements(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    class _FirstReplacement(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            rewritten: list[Message] = []
            for message in context.messages:
                if message.role == "tool":
                    rewritten.append(
                        context.record_message_replacement(
                            Message(role="tool", contents=["first replacement"]),
                            message,
                        )
                    )
                else:
                    rewritten.append(message)
            context.messages = rewritten
            await call_next()

    class _SecondReplacement(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            rewritten: list[Message] = []
            for message in context.messages:
                if message.role == "tool":
                    rewritten.append(
                        context.record_message_replacement(
                            Message(role="tool", contents=["second replacement"]),
                            message,
                        )
                    )
                else:
                    rewritten.append(message)
            context.messages = rewritten
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _FirstReplacement(),
        _SecondReplacement(),
        _CompactAllButLatestChatMiddleware(),
    ]
    messages = [
        Message(role="user", contents=["q1"]),
        Message(role="tool", contents=["tool output"]),
        Message(role="user", contents=["q2"]),
    ]

    await chat_client_base.get_response(messages)

    assert messages[0].message_id == "summary_1"
    assert messages[2].text == "tool output"
    assert messages[2].additional_properties[EXCLUDED_KEY] is True
    annotation = messages[2].additional_properties[GROUP_ANNOTATION_KEY]
    assert annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] == "summary_1"


async def test_chat_middleware_rejects_partial_replacement_coverage(
    chat_client_base: SupportsChatGetResponse,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _SplitToolMessage(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            rewritten: list[Message] = []
            for message in context.messages:
                if message.role != "tool":
                    rewritten.append(message)
                    continue
                rewritten.extend((
                    context.record_message_replacement(
                        Message(role="tool", contents=["tool fragment"]),
                        message,
                    ),
                    context.record_message_replacement(
                        Message(role="user", contents=["promoted fragment"]),
                        message,
                    ),
                ))
            context.messages = rewritten
            await call_next()

    class _CompactOnlyFirstFragment(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            messages = list(context.messages)
            annotate_message_groups(messages)
            summarized = messages[0]
            assert summarized.message_id is not None
            summary = Message(
                role="user",
                contents=["<partial summary>"],
                message_id="summary_1",
                additional_properties={GROUP_ANNOTATION_KEY: {SUMMARY_OF_MESSAGE_IDS_KEY: [summarized.message_id]}},
            )
            annotation = summarized.additional_properties.setdefault(GROUP_ANNOTATION_KEY, {})
            annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] = summary.message_id
            summarized.additional_properties[EXCLUDED_KEY] = True
            context.messages = [summary, *messages[1:]]
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _SplitToolMessage(),
        _CompactOnlyFirstFragment(),
    ]
    messages = [
        Message(role="tool", contents=["tool output"]),
        Message(role="user", contents=["q2"]),
    ]

    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        await chat_client_base.get_response(messages)

    assert [message.text for message in messages] == ["tool output", "q2"]
    assert all(message.additional_properties.get(EXCLUDED_KEY) is not True for message in messages)
    assert any(record.getMessage().startswith("Rejected 1 compaction summary message") for record in caplog.records)


async def test_chat_middleware_accepts_nested_complete_replacement_coverage(
    chat_client_base: SupportsChatGetResponse,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _SplitToolMessage(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            source = context.messages[0]
            context.messages = [
                context.record_message_replacement(Message(role="tool", contents=["tool fragment"]), source),
                context.record_message_replacement(Message(role="user", contents=["promoted fragment"]), source),
                *context.messages[1:],
            ]
            await call_next()

    class _NestedCompaction(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            messages = list(context.messages)
            annotate_message_groups(messages)
            first_replacement, second_replacement = messages[:2]
            assert first_replacement.message_id is not None
            assert second_replacement.message_id is not None
            inner_summaries = [
                Message(
                    role="user",
                    contents=[f"<inner summary {index}>"],
                    message_id=f"summary_inner_{index}",
                    additional_properties={
                        GROUP_ANNOTATION_KEY: {SUMMARY_OF_MESSAGE_IDS_KEY: [replacement.message_id]}
                    },
                )
                for index, replacement in enumerate((first_replacement, second_replacement), start=1)
            ]
            for replacement, summary in zip((first_replacement, second_replacement), inner_summaries, strict=True):
                annotation = replacement.additional_properties.setdefault(GROUP_ANNOTATION_KEY, {})
                annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] = summary.message_id
                replacement.additional_properties[EXCLUDED_KEY] = True

            outer_summary = Message(
                role="user",
                contents=["<outer summary>"],
                message_id="summary_outer",
                additional_properties={
                    GROUP_ANNOTATION_KEY: {
                        SUMMARY_OF_MESSAGE_IDS_KEY: [summary.message_id for summary in inner_summaries]
                    }
                },
            )
            for summary in inner_summaries:
                annotation = summary.additional_properties.setdefault(GROUP_ANNOTATION_KEY, {})
                annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] = outer_summary.message_id
                summary.additional_properties[EXCLUDED_KEY] = True

            context.messages = [outer_summary, *inner_summaries, *messages[2:]]
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _SplitToolMessage(),
        _NestedCompaction(),
    ]
    messages = [
        Message(role="tool", contents=["tool output"]),
        Message(role="user", contents=["q2"]),
    ]

    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        await chat_client_base.get_response(messages)

    assert [message.text for message in messages] == ["<outer summary>", "tool output", "q2"]
    assert messages[1].additional_properties[EXCLUDED_KEY] is True
    annotation = messages[1].additional_properties[GROUP_ANNOTATION_KEY]
    assert annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] == "summary_outer"
    assert not any(record.getMessage().startswith("Rejected ") for record in caplog.records)


async def test_chat_middleware_rejects_duplicate_summary_ids(
    chat_client_base: SupportsChatGetResponse,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _DuplicateSummaryIds(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            messages = list(context.messages)
            annotate_message_groups(messages)
            summarized = messages[0]
            assert summarized.message_id is not None
            summary_properties = {GROUP_ANNOTATION_KEY: {SUMMARY_OF_MESSAGE_IDS_KEY: [summarized.message_id]}}
            summaries = [
                Message(
                    role="user",
                    contents=[f"<summary {index}>"],
                    message_id="summary_1",
                    additional_properties=summary_properties,
                )
                for index in range(2)
            ]
            annotation = summarized.additional_properties.setdefault(GROUP_ANNOTATION_KEY, {})
            annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] = "summary_1"
            summarized.additional_properties[EXCLUDED_KEY] = True
            context.messages = [*summaries, *messages[1:]]
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [_DuplicateSummaryIds()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    messages = [
        Message(role="user", contents=["q1"]),
        Message(role="user", contents=["q2"]),
    ]

    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        await chat_client_base.get_response(messages)

    assert [message.text for message in messages] == ["q1", "q2"]
    assert messages[0].additional_properties.get(EXCLUDED_KEY) is not True
    assert any(record.getMessage().startswith("Rejected 2 compaction summary message") for record in caplog.records)


@pytest.mark.parametrize("restore_in_place", [False, True], ids=["rebind", "in-place"])
async def test_chat_middleware_reconciles_recorded_replacement_before_termination_and_restore(
    chat_client_base: SupportsChatGetResponse,
    restore_in_place: bool,
) -> None:
    class _RestoreAfterCall(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            original_messages = tuple(context.messages)
            await call_next()
            if restore_in_place:
                assert isinstance(context.messages, list)
                context.messages[:] = original_messages
            else:
                context.messages = original_messages

    class _ReplaceToolMessage(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            rewritten: list[Message] = []
            for message in context.messages:
                if message.role == "tool":
                    rewritten.append(
                        context.record_message_replacement(
                            Message(role="tool", contents=["replacement"]),
                            message,
                        )
                    )
                else:
                    rewritten.append(message)
            context.messages = rewritten
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        _RestoreAfterCall(),
        _ReplaceToolMessage(),
        _CompactAllButLatestChatMiddleware(terminate=True),
    ]
    messages = [
        Message(role="user", contents=["q1"]),
        Message(role="tool", contents=["tool output"]),
        Message(role="user", contents=["q2"]),
    ]

    response = await chat_client_base.get_response(messages)

    assert response.text == "terminated"
    assert messages[0].message_id == "summary_1"
    assert messages[2].text == "tool output"
    assert messages[2].additional_properties[EXCLUDED_KEY] is True
    annotation = messages[2].additional_properties[GROUP_ANNOTATION_KEY]
    assert annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] == "summary_1"


@pytest.mark.parametrize("continue_pipeline", [True, False], ids=["call-next", "terminate"])
async def test_chat_middleware_reconciles_compaction_before_downstream(
    chat_client_base: SupportsChatGetResponse,
    continue_pipeline: bool,
) -> None:
    class _CompactBeforeDownstream(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            assert isinstance(context.messages, list)
            await apply_compaction(
                context.messages,
                strategy=ToolResultCompactionStrategy(keep_last_tool_call_groups=1),
            )
            if continue_pipeline:
                await call_next()
            else:
                context.result = ChatResponse(messages=[Message(role="assistant", contents=["terminated"])])

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [_CompactBeforeDownstream()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    messages = [
        Message(role="user", contents=["request"]),
        _tool_call_response("call_1", "first").messages[0],
        Message(role="tool", contents=[Content.from_function_result(call_id="call_1", result="first result")]),
        _tool_call_response("call_2", "second").messages[0],
        Message(role="tool", contents=[Content.from_function_result(call_id="call_2", result="second result")]),
    ]

    await chat_client_base.get_response(messages)

    assert any(_is_tool_result_summary(message) for message in messages)


async def test_chat_middleware_reconciles_compaction_before_termination_and_restore(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    class _RestoreAfterCall(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            original_messages = tuple(context.messages)
            await call_next()
            context.messages = original_messages

    class _CompactAndTerminate(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            assert isinstance(context.messages, list)
            await apply_compaction(
                context.messages,
                strategy=ToolResultCompactionStrategy(keep_last_tool_call_groups=1),
            )
            context.result = ChatResponse(messages=[Message(role="assistant", contents=["terminated"])])

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [_RestoreAfterCall(), _CompactAndTerminate()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    messages = [
        Message(role="user", contents=["request"]),
        _tool_call_response("call_1", "first").messages[0],
        Message(role="tool", contents=[Content.from_function_result(call_id="call_1", result="first result")]),
        _tool_call_response("call_2", "second").messages[0],
        Message(role="tool", contents=[Content.from_function_result(call_id="call_2", result="second result")]),
    ]

    await chat_client_base.get_response(messages)

    assert any(_is_tool_result_summary(message) for message in messages)


async def test_chat_middleware_reconciles_nested_compaction_summaries(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    class _CompactToolsBeforeDownstream(ChatMiddleware):
        async def process(self, context: Any, call_next: Any) -> None:
            assert isinstance(context.messages, list)
            await apply_compaction(
                context.messages,
                strategy=ToolResultCompactionStrategy(keep_last_tool_call_groups=1),
            )
            await call_next()

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [_CompactToolsBeforeDownstream()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = SummarizationStrategy(  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        client=_FixedSummarizer(),  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        target_count=1,
        threshold=0,
    )
    messages = [
        Message(role="user", contents=["request"]),
        _tool_call_response("call_1", "first").messages[0],
        Message(role="tool", contents=[Content.from_function_result(call_id="call_1", result="first result")]),
        _tool_call_response("call_2", "second").messages[0],
        Message(role="tool", contents=[Content.from_function_result(call_id="call_2", result="second result")]),
        Message(role="assistant", contents=["latest"]),
    ]

    await chat_client_base.get_response(messages)

    assert any(message.text == "SUMMARY" and not message.additional_properties.get("_excluded") for message in messages)


async def test_chat_middleware_persists_compaction_summary_when_model_call_fails(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    async def _raise_after_compaction(**kwargs: Any) -> ChatResponse:
        raise RuntimeError("model call failed")

    chat_client_base.function_invocation_configuration["enabled"] = False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.chat_middleware = [_NoOpChatMiddleware()]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.compaction_strategy = ToolResultCompactionStrategy(keep_last_tool_call_groups=1)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    messages = [
        Message(role="user", contents=["request"]),
        _tool_call_response("call_1", "first").messages[0],
        Message(role="tool", contents=[Content.from_function_result(call_id="call_1", result="first result")]),
        _tool_call_response("call_2", "second").messages[0],
        Message(role="tool", contents=[Content.from_function_result(call_id="call_2", result="second result")]),
    ]

    with (
        patch.object(chat_client_base, "_inner_get_response", side_effect=_raise_after_compaction),
        pytest.raises(RuntimeError, match="model call failed"),
    ):
        await chat_client_base.get_response(messages)

    assert any(_is_tool_result_summary(message) for message in messages)


def test_base_client_as_agent_does_not_copy_client_compaction_defaults(
    chat_client_base: SupportsChatGetResponse,
) -> None:
    strategy = TruncationStrategy(max_n=1, compact_to=1)
    tokenizer = _FixedTokenizer(11)
    chat_client_base.compaction_strategy = strategy  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    chat_client_base.tokenizer = tokenizer  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    agent = chat_client_base.as_agent(name="shared-client-agent")  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    assert agent.compaction_strategy is None  # type: ignore[attr-defined]
    assert agent.tokenizer is None  # type: ignore[attr-defined]


async def test_chat_client_instructions_handling(chat_client_base: SupportsChatGetResponse):
    instructions = "You are a helpful assistant."

    async def fake_inner_get_response(**kwargs):
        return ChatResponse(messages=[Message(role="assistant", contents=["ok"])])

    with patch.object(
        chat_client_base,
        "_inner_get_response",
        side_effect=fake_inner_get_response,
    ) as mock_inner_get_response:
        await chat_client_base.get_response(
            [Message(role="user", contents=["hello"])], options={"instructions": instructions}
        )
        mock_inner_get_response.assert_called_once()
        _, kwargs = mock_inner_get_response.call_args
        messages = kwargs.get("messages", [])
        assert len(messages) == 1
        assert messages[0].role == "user"
        assert messages[0].text == "hello"

        from agent_framework._types import prepend_instructions_to_messages

        appended_messages = prepend_instructions_to_messages(
            [Message(role="user", contents=["hello"])],
            instructions,
        )
        assert len(appended_messages) == 2
        assert appended_messages[0].role == "system"
        assert appended_messages[0].text == "You are a helpful assistant."
        assert appended_messages[1].role == "user"
        assert appended_messages[1].text == "hello"


def test_base_chat_client_to_dict_respects_exclude_and_exclude_none() -> None:
    class DummyClient(BaseChatClient):
        def _inner_get_response(self, *, messages, stream, options, **kwargs):
            raise NotImplementedError

    client = DummyClient(additional_properties={"kept": 1, "empty": None, "extra": "val"})

    # By default, exclude_none=True excludes None values from additional_properties
    d_default = client.to_dict()
    assert d_default == {"type": "dummy_client", "kept": 1, "extra": "val"}

    # exclude_none=False preserves None values
    d_with_none = client.to_dict(exclude_none=False)
    assert d_with_none == {"type": "dummy_client", "kept": 1, "empty": None, "extra": "val"}

    # exclude={'additional_properties'} excludes all additional_properties
    d_exclude_all = client.to_dict(exclude={"additional_properties"})
    assert d_exclude_all == {"type": "dummy_client"}

    # exclude={'extra'} excludes only the specified additional property key
    d_exclude_key = client.to_dict(exclude={"extra"})
    assert d_exclude_key == {"type": "dummy_client", "kept": 1}
