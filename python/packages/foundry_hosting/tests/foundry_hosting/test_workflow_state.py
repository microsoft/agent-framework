# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import gc
from collections.abc import AsyncIterator, Awaitable, Mapping, Sequence
from dataclasses import replace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_framework import (
    Agent,
    AgentExecutor,
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Executor,
    InMemoryCheckpointStorage,
    MCPStreamableHTTPTool,
    Message,
    RawAgent,
    ResponseStream,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowExecutor,
    WorkflowInvocationKwargs,
    handler,
    response_handler,
    tool,
)
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext
from azure.ai.agentserver.core.storage import FoundryStorageConflictError, FoundryStoragePreconditionError

from agent_framework_foundry_hosting import (
    CheckpointStoreProvider,
    FoundryRequestScope,
    WorkflowTurn,
)
from agent_framework_foundry_hosting._workflows_shared import (
    FoundryWorkflowBindingStore,
    HostedWorkflowRun,
    WorkflowBlockedError,
    WorkflowConflictError,
    WorkflowHead,
    WorkflowResolver,
    prepare_workflow_kwargs,
)


def _scope(*, user: str = "user", sandbox: str = "sandbox", call: str = "call") -> FoundryRequestScope:
    return FoundryRequestScope(sandbox, user, call, False)


def _config() -> AgentConfig:
    return AgentConfig(
        agent_name="",
        agent_version="",
        agent_id="",
        is_hosted=False,
        project_endpoint="",
        project_id="",
        session_id="",
        port=8088,
        appinsights_connection_string="",
        otlp_endpoint="",
        sse_keepalive_interval=0,
    )


class _Counter(Executor):
    def __init__(self, id: str = "counter") -> None:
        super().__init__(id)

    @handler
    async def start(self, message: int, ctx: WorkflowContext[int, int]) -> None:
        count = ctx.get_state("count", 0) + message
        ctx.set_state("count", count)
        await ctx.yield_output(count)


class _Review(Executor):
    def __init__(self) -> None:
        super().__init__("review")

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str, str]) -> None:
        await ctx.request_info(message, bool, request_id="first")
        await ctx.request_info(message, bool, request_id="second")

    @response_handler
    async def decide(self, request: str, response: bool, ctx: WorkflowContext[str, str]) -> None:
        await ctx.yield_output(f"{request}:{response}")


class _Approval(Executor):
    def __init__(self) -> None:
        super().__init__("approval")

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str, str]) -> None:
        function = Content.from_function_call("call-1", "delete", arguments={"path": message}, id="approval-1")
        await ctx.request_info(
            Content.from_function_approval_request("approval-1", function), Content, request_id="approval-1"
        )

    @response_handler
    async def decide(self, request: Content, response: Content, ctx: WorkflowContext[str, str]) -> None:
        await ctx.yield_output("approved" if response.approved else "rejected")


class _Loop(Executor):
    def __init__(self) -> None:
        super().__init__("loop")

    @handler
    async def step(self, message: int, ctx: WorkflowContext[int, int]) -> None:
        await ctx.yield_output(message)
        if message:
            await ctx.send_message(message - 1)


class _RegistryExecutor(Executor):
    def __init__(self, agent: Agent[Any]) -> None:
        super().__init__("registry")
        self._agents = {"registered": agent}

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str, str]) -> None:
        await ctx.yield_output(message)


def _workflow(executor: Executor | None = None, *, name: str = "native-test") -> Workflow:
    executor = executor or _Counter()
    builder = WorkflowBuilder(name=name, start_executor=executor)
    if isinstance(executor, _Loop):
        builder.add_edge(executor, executor)
    return builder.build()


async def _prepare(
    response_id: str,
    *,
    workflow: Workflow | None = None,
    scope: FoundryRequestScope | None = None,
    **kwargs: Any,
) -> HostedWorkflowRun:
    scope = scope or _scope()
    return await HostedWorkflowRun.prepare(
        workflow or _workflow(),
        scope=scope,
        response_id=response_id,
        config=_config(),
        platform_context=FoundryAgentRequestContext(
            session_id=scope.session_id,
            user_id=scope.user_id,
            call_id=scope.call_id,
        ),
        checkpoint_store_provider=CheckpointStoreProvider(),
        **kwargs,
    )


async def _finish(run: HostedWorkflowRun, turn: WorkflowTurn[Any]) -> list[Any]:
    turn = run.validate_turn(turn)
    await run.claim()
    outputs = [event.data async for event in run.events(turn) if event.type == "output"]
    await run.stage({"output": outputs})
    await run.commit()
    return outputs


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"input": "x", "responses": {"r": True}},
        {"responses": {}},
        {"responses": {1: "x"}},
        {"input": "x", "stream": 1},
    ],
)
def test_turn_rejects_invalid_shape(values: dict[str, Any]) -> None:
    with pytest.raises((TypeError, ValueError)):
        WorkflowTurn(**values)


async def test_resolver_requires_fresh_built_graphs_and_resources() -> None:
    shared = _workflow()
    resolver: WorkflowResolver[object] = WorkflowResolver(lambda request: shared)
    assert await resolver.resolve(object()) is shared
    with pytest.raises(RuntimeError, match="cannot share"):
        await resolver.resolve(object())

    executor = _Counter()
    executor_resolver: WorkflowResolver[object] = WorkflowResolver(lambda request: _workflow(executor))
    first = await executor_resolver.resolve(object())
    with pytest.raises(RuntimeError, match="cannot share"):
        await executor_resolver.resolve(object())
    assert first.get_start_executor() is executor

    def zero_argument_factory() -> Workflow:
        return _workflow()

    with pytest.raises(TypeError, match="workflow factory must accept the request"):
        WorkflowResolver(cast(Any, zero_argument_factory))

    def builder_factory(request: object) -> Any:
        return WorkflowBuilder(start_executor=_Counter())

    builder_resolver: WorkflowResolver[object] = WorkflowResolver(builder_factory)
    with pytest.raises(TypeError, match="built Workflow"):
        await builder_resolver.resolve(object())
    stored_resolver: WorkflowResolver[object] = WorkflowResolver(
        lambda _: WorkflowBuilder(start_executor=_Counter(), checkpoint_storage=InMemoryCheckpointStorage()).build()
    )
    with pytest.raises(RuntimeError, match="without a store"):
        await stored_resolver.resolve(object())


async def test_resolver_rejects_executors_shared_through_fresh_subworkflow_wrappers() -> None:
    shared_inner = _Counter("inner")

    def create(request: object) -> Workflow:
        return _workflow(WorkflowExecutor(_workflow(shared_inner, name="inner"), id="sub"))

    resolver: WorkflowResolver[object] = WorkflowResolver(create)
    await resolver.resolve(object())
    with pytest.raises(RuntimeError, match="cannot share"):
        await resolver.resolve(object())


async def test_resolver_accepts_fresh_graphs_after_previous_graphs_are_released() -> None:
    resolver: WorkflowResolver[object] = WorkflowResolver(lambda request: _workflow())
    for _ in range(5):
        await resolver.resolve(object())
        gc.collect()
    assert not resolver._owned  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("wrapped_workflow", [False, True])
@pytest.mark.parametrize("async_factory", [False, True])
async def test_workflow_sources_reject_agents_before_dispatch(wrapped_workflow: bool, async_factory: bool) -> None:
    regular_agent = Agent(client=MagicMock(spec=BaseChatClient))
    agent = (
        WorkflowBuilder(start_executor=AgentExecutor(regular_agent)).build().as_agent()
        if wrapped_workflow
        else regular_agent
    )
    requests: list[object] = []

    def create(request: object) -> Any:
        requests.append(request)
        return agent

    async def create_async(request: object) -> Any:
        return create(request)

    with patch.object(agent, "run") as run:
        with pytest.raises(TypeError, match="request-aware factory"):
            WorkflowResolver(cast(Any, agent))
        resolver: WorkflowResolver[object] = WorkflowResolver(create_async if async_factory else create)
        request = object()
        with pytest.raises(TypeError, match="must return a built Workflow"):
            await resolver.resolve(request)
        assert requests == [request]
        run.assert_not_called()


async def test_request_aware_async_factory() -> None:
    requests: list[object] = []

    async def create(request: object) -> Workflow:
        requests.append(request)
        return _workflow()

    resolver: WorkflowResolver[object] = WorkflowResolver(create)
    one, two = object(), object()
    first, second = await resolver.resolve(one), await resolver.resolve(two)
    assert first is not second
    assert first.get_start_executor() is not second.get_start_executor()
    assert requests == [one, two]


@pytest.mark.parametrize("mcp", [False, True])
async def test_resolver_rejects_reused_local_and_mcp_tools(mcp: bool) -> None:
    class _UnusedClient(BaseChatClient):
        async def _inner_get_response(self, **kwargs: Any) -> Any:
            raise AssertionError("Ownership validation must not call the model.")

    @tool
    def local_tool(value: str) -> str:
        """Return a value without accessing external services."""
        return value

    shared = MCPStreamableHTTPTool(name="shared", url="https://unused.example.test/mcp") if mcp else local_tool

    def create(request: object) -> Workflow:
        agent = Agent(client=_UnusedClient(), name="agent", tools=[shared])
        return _workflow(AgentExecutor(agent, id="agent"))

    resolver: WorkflowResolver[object] = WorkflowResolver(create)
    first = await resolver.resolve(object())
    with pytest.raises(RuntimeError, match="cannot share"):
        await resolver.resolve(object())
    assert first.get_start_executor().id == "agent"


async def test_resolver_rejects_reused_registry_backed_agent_resources() -> None:
    class _UnusedClient(BaseChatClient):
        async def _inner_get_response(self, **kwargs: Any) -> Any:
            raise AssertionError("Ownership validation must not call the model.")

    shared = Agent(client=_UnusedClient(), name="registered")
    resolver: WorkflowResolver[object] = WorkflowResolver(lambda request: _workflow(_RegistryExecutor(shared)))

    await resolver.resolve(object())
    with pytest.raises(RuntimeError, match="cannot share"):
        await resolver.resolve(object())


async def test_resolver_tracks_non_weak_referenceable_resources_without_rejecting_fresh_ones() -> None:
    class _UnusedClient(BaseChatClient):
        async def _inner_get_response(self, **kwargs: Any) -> Any:
            raise AssertionError("Ownership validation must not call the model.")

    class SlottedProvider:
        __slots__ = ()

    shared = SlottedProvider()

    def create(provider: object) -> Workflow:
        agent = Agent(
            client=_UnusedClient(),
            name="registered",
            context_providers=[cast(Any, provider)],
        )
        return _workflow(AgentExecutor(agent, id="registered"))

    fresh_resolver: WorkflowResolver[object] = WorkflowResolver(lambda request: create(SlottedProvider()))
    await fresh_resolver.resolve(object())
    await fresh_resolver.resolve(object())

    shared_resolver: WorkflowResolver[object] = WorkflowResolver(lambda request: create(shared))
    await shared_resolver.resolve(object())
    with pytest.raises(RuntimeError, match="cannot share"):
        await shared_resolver.resolve(object())


@pytest.mark.parametrize("raw", [False, True])
async def test_shared_real_agent_options_use_the_correct_existing_boundary(raw: bool) -> None:
    calls: list[dict[str, Any]] = []
    agents: list[RawAgent[Any]] = []

    class RecordingClient(BaseChatClient):
        STORES_BY_DEFAULT = True

        def _inner_get_response(
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            calls.append({"options": dict(options), "kwargs": kwargs})

            async def updates() -> AsyncIterator[ChatResponseUpdate]:
                yield ChatResponseUpdate(role="assistant", contents=[Content.from_text("safe")])

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    def create(request: object) -> Workflow:
        agent = (
            RawAgent(
                client=RecordingClient(),
                name="model",
                default_options=cast(ChatOptions[Any], {"store": False, "temperature": 0.6}),
            )
            if raw
            else Agent(
                client=RecordingClient(),
                name="model",
                default_options=cast(ChatOptions[Any], {"store": True, "temperature": 0.2}),
            )
        )
        agents.append(agent)
        return _workflow(AgentExecutor(agent, id="model"))

    resolver = WorkflowResolver(create)
    workflow = await resolver.resolve(object())
    run = await _prepare("model-turn", workflow=workflow, fresh_factory=True)
    turn = run.validate_turn(
        WorkflowTurn(input=[Message("user", "hello")], client_kwargs={"options": {"temperature": 0.6}})
    )
    clients, functions = prepare_workflow_kwargs(workflow, turn, run.scope, fresh_factory=True)
    await run.claim()
    events = [event async for event in run.events(turn, client_kwargs=clients, function_invocation_kwargs=functions)]
    assert any(event.type == "output" for event in events)
    await run.stage({"output": ["safe"]})
    await run.commit()
    assert calls[0]["options"]["store"] is False
    assert calls[0]["options"]["temperature"] == 0.6
    assert "options" not in calls[0]["kwargs"]
    assert agents[0].default_options["temperature"] == (0.6 if raw else 0.2)
    if raw:
        with pytest.raises(ValueError, match="materialized"):
            prepare_workflow_kwargs(
                _workflow(
                    AgentExecutor(
                        RawAgent(
                            client=RecordingClient(),
                            name="model",
                            default_options=cast(ChatOptions[Any], {"store": False, "temperature": 0.2}),
                        ),
                        id="model",
                    )
                ),
                WorkflowTurn(input=[Message("user", "hello")], client_kwargs={"options": {"temperature": 0.6}}),
                run.scope,
                fresh_factory=True,
            )


async def test_exact_pairs_restore_state_and_reject_old_lineage() -> None:
    first = await _prepare("one")
    assert await _finish(first, WorkflowTurn(input=2)) == [2]
    first_checkpoint = first.checkpoint_id
    second = await _prepare("two", previous_response_id="one")
    assert second.checkpoint_id == first_checkpoint
    assert await _finish(second, WorkflowTurn(input=3)) == [5]
    assert second.checkpoint_id != first_checkpoint
    with pytest.raises(WorkflowConflictError, match="stale or forked"):
        await _prepare("fork", previous_response_id="one")
    store = FoundryWorkflowBindingStore(_scope())
    old, _ = await store.get_response("one")
    assert old is not None and old.binding.checkpoint_id == first_checkpoint
    recovered = await _prepare("one", recovery=True)
    assert recovered.already_completed
    assert recovered.snapshot == {"output": [2]}
    recovered.validate_turn(WorkflowTurn(input=2))
    await recovered.claim()
    assert [event async for event in recovered.events(WorkflowTurn(input=2))] == []
    await recovered.commit()
    head, _ = await store.get_head("one", None)
    assert head is not None and head.binding == second.binding


async def test_completed_response_replay_is_explicit_and_does_not_advance_the_head() -> None:
    first = await _prepare("one", workflow=_workflow(_Review()))
    await _finish(first, WorkflowTurn(input="review"))
    store = FoundryWorkflowBindingStore(_scope())
    before, before_etag = await store.get_head("one", None)
    with pytest.raises(WorkflowConflictError, match="already exists"):
        await _prepare("one", workflow=_workflow(_Review()))

    replay = await _prepare("one", workflow=_workflow(_Review()), replay_completed=True)
    assert replay.has_completed_output
    assert replay.snapshot is not None
    assert replay.snapshot["output"] == []
    after, after_etag = await store.get_head("one", None)
    assert (after, after_etag) == (before, before_etag)


async def test_default_store_integrity_hashes_the_persisted_encoding_without_repickling() -> None:
    first = await _prepare("one", workflow=_workflow(_Approval()))
    with patch(
        "agent_framework_foundry_hosting._workflows_shared._checkpoint_hash",
        side_effect=AssertionError("default storage must not re-pickle checkpoints for integrity"),
    ):
        await _finish(first, WorkflowTurn(input="/safe"))
        second = await _prepare("two", workflow=_workflow(_Approval()), previous_response_id="one")
    assert set(second.pending_requests) == {"approval-1"}


async def test_superseded_cleanup_lags_one_turn_and_retries_a_failed_delete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = await _prepare("one", reclaim_superseded=True)
    assert await _finish(first, WorkflowTurn(input=1)) == [1]
    second = await _prepare("two", previous_response_id="one", reclaim_superseded=True)
    assert await _finish(second, WorkflowTurn(input=1)) == [2]
    store = FoundryWorkflowBindingStore(_scope())
    # The turn that "two" continues from stays until the next claim.
    assert (await store.get_response("one"))[0] is not None

    third = await _prepare("three", previous_response_id="two", reclaim_superseded=True)
    with patch.object(
        FoundryWorkflowBindingStore,
        "delete_response",
        AsyncMock(side_effect=RuntimeError("private cleanup detail")),
    ):
        assert await _finish(third, WorkflowTurn(input=1)) == [3]
    old, _ = await store.get_response("one")
    current, _ = await store.get_response("three")
    assert old is not None and current is not None and current.status == "completed"
    assert "Failed to reclaim superseded native workflow state" in caplog.text

    fourth = await _prepare("four", previous_response_id="three", reclaim_superseded=True)
    assert await _finish(fourth, WorkflowTurn(input=1)) == [4]
    assert await store.get_response("one") == (None, None)
    assert await store.get_response("two") == (None, None)
    assert (await store.get_response("three"))[0] is not None
    final, _ = await store.get_response("four")
    assert final is not None and final.status == "completed"


async def test_reclaim_leaves_a_request_that_read_the_head_before_the_claim_with_a_conflict() -> None:
    assert await _finish(await _prepare("one", reclaim_superseded=True), WorkflowTurn(input=1)) == [1]
    assert await _finish(
        await _prepare("two", previous_response_id="one", reclaim_superseded=True), WorkflowTurn(input=1)
    ) == [2]
    winner = await _prepare("three", previous_response_id="two", reclaim_superseded=True)
    winner.validate_turn(WorkflowTurn(input=1))
    read_head = FoundryWorkflowBindingStore.get_head
    claimed: list[bool] = []

    async def read_head_then_lose(self: FoundryWorkflowBindingStore, lineage_id: str, conversation_id: Any) -> Any:
        head = await read_head(self, lineage_id, conversation_id)
        if not claimed:
            # Another process claims the workflow between this request's read of the head and its next read.
            claimed.append(True)
            await winner.claim()
        return head

    with patch.object(FoundryWorkflowBindingStore, "get_head", read_head_then_lose):
        loser = await _prepare("late", previous_response_id="two", reclaim_superseded=True)
    loser.validate_turn(WorkflowTurn(input=1))

    # The loser still found the turn that it continues from, so it loses on the conditional write.
    with pytest.raises(WorkflowConflictError):
        await loser.claim()
    store = FoundryWorkflowBindingStore(_scope())
    assert await store.get_response("one") == (None, None)
    assert (await store.get_response("two"))[0] is not None


async def test_state_is_kept_without_reclaim() -> None:
    for number, (response_id, previous) in enumerate([("one", None), ("two", "one"), ("three", "two")], start=1):
        run = await _prepare(response_id, previous_response_id=previous)
        assert await _finish(run, WorkflowTurn(input=1)) == [number]
    store = FoundryWorkflowBindingStore(_scope())
    for response_id in ("one", "two", "three"):
        record, _ = await store.get_response(response_id)
        assert record is not None and record.status == "completed"


@pytest.mark.parametrize("scope", [_scope(user="other"), _scope(sandbox="other")])
async def test_checkpoint_and_reply_scope_isolation(scope: FoundryRequestScope) -> None:
    first = await _prepare("one", workflow=_workflow(_Review()))
    await _finish(first, WorkflowTurn(input="review"))
    with pytest.raises(ValueError, match="trusted scope"):
        await _prepare("two", workflow=_workflow(_Review()), scope=scope, previous_response_id="one")
    with pytest.raises(RuntimeError, match="unavailable"):
        await _prepare("one", workflow=_workflow(_Review()), scope=scope, recovery=True)


@pytest.mark.parametrize("changed", [_workflow(_Counter("changed")), _workflow(name="changed")])
async def test_graph_and_name_mismatch(changed: Workflow) -> None:
    first = await _prepare("one", lineage_id="invocations")
    await _finish(first, WorkflowTurn(input=1))
    with pytest.raises(WorkflowConflictError, match="incompatible"):
        await _prepare("two", workflow=changed, lineage_id="invocations")


async def test_partial_and_invalid_replies_do_not_claim_or_consume() -> None:
    first = await _prepare("one", workflow=_workflow(_Review()))
    await _finish(first, WorkflowTurn(input="review"))
    second = await _prepare("two", workflow=_workflow(_Review()), previous_response_id="one")
    for replies in ({"first": True}, {"first": True, "forged": False}, {"first": {}, "second": True}):
        with pytest.raises(ValueError):
            second.validate_turn(WorkflowTurn(responses=replies))
        head, _ = await second.store.get_head("one", None)
        assert head is not None and head.response_id is None
    assert await _finish(second, WorkflowTurn(responses={"first": True, "second": False})) == [
        "review:True",
        "review:False",
    ]
    with pytest.raises(WorkflowConflictError, match="stale or forked"):
        await _prepare("replay", workflow=_workflow(_Review()), previous_response_id="one")


async def test_forged_embedded_approval_is_rejected_before_consumption() -> None:
    first = await _prepare("one", workflow=_workflow(_Approval()))
    await _finish(first, WorkflowTurn(input="/safe"))
    second = await _prepare("two", workflow=_workflow(_Approval()), previous_response_id="one")
    pending = second.pending_requests["approval-1"].data
    forged = Content.from_function_call("call-1", "delete", arguments={"path": "/forged"}, id="approval-1")
    with pytest.raises(ValueError, match="exact pending"):
        second.validate_turn(
            WorkflowTurn(
                responses={
                    "approval-1": Content.from_function_approval_response(True, "approval-1", forged),
                }
            )
        )
    decision = pending.to_function_approval_response(True)
    assert await _finish(second, WorkflowTurn(responses={"approval-1": decision})) == ["approved"]


async def test_racing_claims_consume_authority_once() -> None:
    first = await _prepare("one")
    await _finish(first, WorkflowTurn(input=1))
    left = await _prepare("left", previous_response_id="one")
    right = await _prepare("right", previous_response_id="one")
    left.validate_turn(WorkflowTurn(input=1))
    right.validate_turn(WorkflowTurn(input=1))
    await left.claim()
    with pytest.raises(RuntimeError, match="Another request"):
        await right.claim()
    await left.abort()
    with pytest.raises(RuntimeError, match="fresh workflow lineage"):
        await _prepare("retry", previous_response_id="one")


@pytest.mark.parametrize("error", [FoundryStorageConflictError, FoundryStoragePreconditionError])
async def test_both_sdk_cas_errors_are_visible_and_private(error: type[Exception]) -> None:
    storage = MagicMock()
    storage.__aenter__ = AsyncMock(return_value=storage)
    storage.__aexit__ = AsyncMock(return_value=None)
    storage.create_item = AsyncMock(side_effect=error("private-token-and-checkpoint"))
    store = FoundryWorkflowBindingStore(_scope())
    run = await _prepare("one")
    run.validate_turn(WorkflowTurn(input=1))
    with (
        patch.object(store, "_get_store", AsyncMock(return_value=storage)),
        pytest.raises(RuntimeError, match="Another request") as raised,
    ):
        await store.save_head(WorkflowHead("one", None), expected_etag=None)
    assert "private-token" not in str(raised.value)


async def test_store_false_writes_nothing_and_rejects_resumption() -> None:
    with patch("azure.ai.agentserver.core.storage.FoundryStateStore.get_or_create") as get_store:
        run = await _prepare("one", stored=False)
        assert await _finish(run, WorkflowTurn(input=3)) == [3]
        get_store.assert_not_called()
    with pytest.raises(ValueError, match="one-shot"):
        await _prepare("two", stored=False, previous_response_id="one")
    with patch("azure.ai.agentserver.core.storage.FoundryStateStore.get_or_create") as get_store:
        run = await _prepare("pause", workflow=_workflow(_Review()), stored=False)
        turn = run.validate_turn(WorkflowTurn(input="review"))
        await run.claim()
        with pytest.raises(ValueError, match="store=true"):
            async for event in run.events(turn):
                assert event.type != "request_info"
        get_store.assert_not_called()


async def test_close_does_not_commit_and_abort_blocks_authority() -> None:
    run = await _prepare("one", workflow=_workflow(_Loop()))
    turn = run.validate_turn(WorkflowTurn(input=2))
    await run.claim()
    events = run.events(turn)
    async for event in events:
        if event.type == "superstep_completed":
            await run.stage({"output": [2]})
            break
    await events.aclose()
    with pytest.raises(RuntimeError, match="finalization"):
        await run.commit()
    await run.abort()
    with pytest.raises(RuntimeError, match="fresh workflow lineage"):
        await _prepare("one", workflow=_workflow(_Loop()), recovery=True)


async def test_recovery_uses_exact_output_pair_not_newer_core_checkpoint() -> None:
    run = await _prepare("one", workflow=_workflow(_Loop()))
    turn = run.validate_turn(WorkflowTurn(input=2))
    await run.claim()
    events = run.events(turn)
    async for event in events:
        if event.type == "superstep_completed":
            await run.stage({"output": [2]})
            break
    paired = run.binding.checkpoint_id
    async for event in events:
        if event.type == "superstep_completed":
            break
    assert run.checkpoint_id != paired
    await events.aclose()
    recovered = await _prepare("one", workflow=_workflow(_Loop()), recovery=True)
    assert recovered.checkpoint_id == paired
    assert recovered.snapshot == {"output": [2]}
    turn = recovered.validate_turn(WorkflowTurn(input=2))
    await recovered.claim()
    outputs = [event.data async for event in recovered.events(turn) if event.type == "output"]
    assert outputs == [1, 0]
    await recovered.stage({"output": [2, *outputs]})
    await recovered.commit()


async def test_checkpoint_mutation_and_foreign_pairing_fail() -> None:
    run = await _prepare("one")
    await _finish(run, WorkflowTurn(input=1))
    assert run._storage is not None and run.checkpoint_id is not None
    checkpoint = await run._storage.storage.load(run.checkpoint_id)
    await run._storage.storage.save(replace(checkpoint, state={**checkpoint.state, "forged": True}))
    with pytest.raises(ValueError, match="does not match"):
        await _prepare("two", previous_response_id="one")
    fresh = await _prepare("fresh")
    fresh.validate_turn(WorkflowTurn(input=1))
    await fresh.claim()
    with pytest.raises(ValueError, match="exact workflow turn"):
        await fresh.stage({"output": []}, checkpoint_id=run.checkpoint_id)
    await fresh.abort()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"session": "forged"},
        {"additional_function_arguments": {"call_id": "forged"}},
        {"options": {"previous_response_id": "forged"}},
        WorkflowInvocationKwargs(executor_kwargs={"counter": {"options": {"conversation_id": "forged"}}}),
    ],
)
def test_client_kwargs_reject_controls_in_all_namespaces(kwargs: Any) -> None:
    with pytest.raises(ValueError, match="controls"):
        prepare_workflow_kwargs(_workflow(), WorkflowTurn(input=1, client_kwargs=kwargs), _scope())


def test_tool_context_stays_separate_from_model_options() -> None:
    clients, functions = prepare_workflow_kwargs(
        _workflow(),
        WorkflowTurn(
            input=1,
            client_kwargs={"options": {"temperature": 0.5}},
            function_invocation_kwargs={"ticket": "application"},
        ),
        _scope(),
    )
    assert functions.global_kwargs == {"ticket": "application"}


def test_workflow_parser_can_supply_agent_options() -> None:
    clients, _ = prepare_workflow_kwargs(
        _workflow(),
        WorkflowTurn(input=1, client_kwargs={"instructions": "developer", "tools": []}),
        _scope(),
    )
    assert clients.global_kwargs["instructions"] == "developer"
    assert clients.global_kwargs["tools"] == []
    # Platform identity must not become a runtime kwarg: MCP servers receive any kwarg name they declare.
    assert "additional_function_arguments" not in clients.global_kwargs
    assert all("additional_function_arguments" not in values for values in clients.executor_kwargs.values())


async def test_missing_pair_cannot_replay_original_input() -> None:
    run = await _prepare("one")
    run.validate_turn(WorkflowTurn(input=1))
    await run.claim()
    with pytest.raises(WorkflowBlockedError, match="start a fresh workflow lineage"):
        await _prepare("one", recovery=True)
    record, _ = await run.store.get_response("one")
    head, _ = await run.store.get_head("one", None)
    assert record is not None and record.status == "blocked"
    assert head is not None and head.blocked


async def test_partial_claim_head_without_response_record_is_repaired_as_blocked() -> None:
    run = await _prepare("one")
    owner = "interrupted-owner"
    await run.store.save_head(
        WorkflowHead("one", None, response_id="one", owner=owner),
        expected_etag=None,
    )

    with pytest.raises(WorkflowBlockedError, match="start a fresh workflow lineage"):
        await _prepare("one", recovery=True)

    record, _ = await run.store.get_response("one")
    head, _ = await run.store.get_head("one", None)
    assert record is not None and record.status == "blocked" and record.owner == owner
    assert head is not None and head.blocked


async def test_later_named_turn_repairs_partial_claim_head_without_waiting_forever() -> None:
    conversation = "named-conversation"
    run = await _prepare("one", conversation_id=conversation)
    owner = "interrupted-owner"
    await run.store.save_head(
        WorkflowHead("one", conversation, response_id="one", owner=owner),
        expected_etag=None,
    )

    with pytest.raises(WorkflowBlockedError, match="start a fresh workflow lineage"):
        await _prepare("two", conversation_id=conversation)

    record, _ = await run.store.get_response("one")
    head, _ = await run.store.get_head("one", conversation)
    assert record is not None and record.status == "blocked" and record.owner == owner
    assert head is not None and head.blocked
