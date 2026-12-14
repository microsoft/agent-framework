# Copyright (c) Microsoft. All rights reserved.

"""Share task ownership, identity, storage, and shutdown between the Foundry A2A hosts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final, Literal
from weakref import WeakSet

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.cluster.task_store import VersionedTaskStore
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.events.event_queue_v2 import EventQueueSource
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskStore, TaskUpdater
from a2a.types import (
    AgentCard,
    CancelTaskRequest,
    ListTasksRequest,
    ListTasksResponse,
    Message,
    Part,
    SendMessageRequest,
    Task,
    TaskState,
)
from a2a.utils.errors import InvalidRequestError, TaskNotCancelableError
from agent_framework._telemetry import mark_feature_used
from agent_framework.observability import OBSERVABILITY_SETTINGS
from agent_framework_foundry_hosting._shared import (
    _ShutdownChain,  # pyright: ignore[reportPrivateUsage]
    invocations_shutdown_kwargs,
)
from azure.ai.agentserver.a2a import A2AAgentServerHost, FoundryTaskStore
from azure.ai.agentserver.core import (
    AgentConfig,
    FoundryAgentRequestContext,
    get_request_context,
    reset_request_context,
    set_request_context,
)

from ._feature_usage import FeatureIndex

if TYPE_CHECKING:
    from a2a.server.agent_execution.active_task import ActiveTask
    from a2a.server.cluster.version import TaskVersion

logger = logging.getLogger(__name__)

DEFAULT_INTERRUPTED_TASK_TIMEOUT_SECONDS: Final[float] = 600.0
FAILURE_MESSAGE: Final[str] = "The agent could not complete the request."
CONTEXT_BUSY_MESSAGE: Final[str] = "Another request is currently operating on this context. Retry in a few seconds."
INTERRUPTED_STATES: Final[frozenset[TaskState]] = frozenset({
    TaskState.TASK_STATE_INPUT_REQUIRED,
    TaskState.TASK_STATE_AUTH_REQUIRED,
})
# Shutdown leaves this share of the SDK's graceful wait for closing the handler, stores, and credentials.
_DRAIN_SHARE: Final[float] = 0.8
_PLATFORM_CONTEXT_STATE_KEY: Final[str] = "_agent_framework_foundry_hosting_a2a_platform_context"


def log_a2a_failure(message: str) -> None:
    """Log the exception type and include its details only when sensitive data logging is enabled."""
    exc = sys.exc_info()[1]
    logger.error(
        "%s (error_type=%s).",
        message,
        type(exc).__name__ if exc is not None else "Unknown",
        exc_info=exc if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED else None,
        stacklevel=2,
    )


def validate_agent_card(agent_card: object) -> AgentCard:
    """Accept only the A2A card features that the Foundry passthrough serves."""
    if not isinstance(agent_card, AgentCard):
        raise TypeError("agent_card must be a native a2a.types.AgentCard.")
    capabilities = agent_card.capabilities
    if capabilities.push_notifications:
        raise ValueError("Foundry A2A hosting does not support push notifications; disable them in the agent card.")
    if capabilities.extended_agent_card:
        raise ValueError(
            "Foundry A2A hosting does not serve an authenticated extended agent card; disable it in the agent card."
        )
    if not agent_card.default_input_modes or not agent_card.default_output_modes:
        raise ValueError("The agent card requires at least one default input mode and output mode.")
    return agent_card


def validate_interrupted_task_timeout(value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("interrupted_task_timeout_seconds must be a number or None.")
    if value <= 0:
        raise ValueError("interrupted_task_timeout_seconds must be positive when supplied.")
    return float(value)


def task_owner(config: AgentConfig, platform: FoundryAgentRequestContext, call_context: ServerCallContext) -> str:
    """Hash the identity that also scopes the native task store, so a context never outlives its task owner.

    Raises:
        PermissionError: If a hosted request lacks the platform identity that brokers its storage calls.
    """
    if config.is_hosted and (not platform.user_id or not platform.call_id):
        raise PermissionError("Foundry hosted A2A requests require a trusted user ID and call ID.")
    identity = json.dumps(
        [platform.user_id, call_context.tenant, call_context.user.user_name],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def context_key(owner: str, context_id: str) -> str:
    """Name a context without storing the client-chosen ID, whose length the caller controls."""
    return f"{owner}/{hashlib.sha256(context_id.encode('utf-8')).hexdigest()[:32]}"


def status_message(updater: TaskUpdater, parts: list[Part]) -> Message:
    return updater.new_agent_message(parts=parts)


async def reemit_interrupted_status(updater: TaskUpdater, task: Task, notice: str) -> None:
    """Keep an interrupted task answerable: repeat its request and say why this attempt did not continue it."""
    parts = [Part(text=notice)]
    if task.status.HasField("message"):
        parts.extend(part for part in task.status.message.parts if part.WhichOneof("content") != "text")
    await updater.update_status(task.status.state, message=status_message(updater, parts))


class _RunningExecutions:
    """Track local execution and pending SDK persistence until shutdown."""

    def __init__(self) -> None:
        self._tasks: dict[asyncio.Task[Any], tuple[str | None, EventQueue]] = {}
        self._queues: WeakSet[EventQueueSource] = WeakSet()

    def add_current(self, task_id: str | None, queue: EventQueue) -> None:
        if isinstance(queue, EventQueueSource):
            self._queues.add(queue)
        task = asyncio.current_task()
        if task is not None:
            self._tasks[task] = (task_id, queue)
            task.add_done_callback(self._discard)

    def _discard(self, task: asyncio.Task[Any]) -> None:
        self._tasks.pop(task)

    def owns(self, task_id: str, queue: EventQueue) -> bool:
        return any(
            not task.done() and local_id == task_id and local_queue is queue
            for task, (local_id, local_queue) in self._tasks.items()
        )

    async def drain(self, timeout: float) -> None:
        async with asyncio.timeout(timeout):
            while pending := {task for task in self._tasks if not task.done()}:
                await asyncio.wait(pending)
            await asyncio.gather(*(self._wait_for_persistence(queue) for queue in self._queues))

    @staticmethod
    async def _wait_for_persistence(queue: EventQueueSource) -> None:
        # a2a-sdk 1.3 acknowledges the default sink only after saving each event.
        # Joining the sink before dispatch can miss an event still in the incoming queue.
        await queue._join_incoming_queue()  # pyright: ignore[reportPrivateUsage]
        sink = queue._default_sink  # pyright: ignore[reportPrivateUsage]
        if sink is not None:
            await sink.queue.join()


class _FoundryContextTaskStore(TaskStore):
    """Bind the task's current Foundry request context for every storage operation."""

    def __init__(self, store: FoundryTaskStore) -> None:
        self._store = store

    @staticmethod
    @contextmanager
    def _bind_context(context: ServerCallContext) -> Iterator[None]:
        platform_context = context.state.get(_PLATFORM_CONTEXT_STATE_KEY)
        if platform_context is None:
            yield
            return
        if not isinstance(platform_context, FoundryAgentRequestContext):
            raise TypeError("The A2A task context contains an invalid Foundry request context.")
        token = set_request_context(platform_context)
        try:
            yield
        finally:
            reset_request_context(token)

    async def save(self, task: Task, context: ServerCallContext) -> None:
        with self._bind_context(context):
            await self._store.save(task, context)

    async def get(self, task_id: str, context: ServerCallContext) -> Task | None:
        with self._bind_context(context):
            return await self._store.get(task_id, context)

    async def list(self, params: ListTasksRequest, context: ServerCallContext) -> ListTasksResponse:
        with self._bind_context(context):
            return await self._store.list(params, context)

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        with self._bind_context(context):
            await self._store.delete(task_id, context)


class _FoundryRequestHandler(DefaultRequestHandler):
    """Keep continuation context and cancellation consistent with the task store."""

    def __init__(
        self,
        *,
        agent_executor: AgentExecutor,
        task_store: TaskStore,
        agent_card: AgentCard,
        interrupted_task_timeout: float | None,
        running: _RunningExecutions,
    ) -> None:
        super().__init__(
            agent_executor=agent_executor,
            task_store=task_store,
            agent_card=agent_card,
            interrupted_task_timeout=interrupted_task_timeout,
        )
        self._running = running
        self._requires_local_execution = not isinstance(task_store, (InMemoryTaskStore, VersionedTaskStore))

    @staticmethod
    def _capture_platform_context(context: ServerCallContext) -> None:
        context.state[_PLATFORM_CONTEXT_STATE_KEY] = get_request_context()

    async def _setup_active_task(
        self, params: SendMessageRequest, call_context: ServerCallContext
    ) -> tuple[ActiveTask, RequestContext]:
        self._capture_platform_context(call_context)
        if params.message.task_id and (self._requires_local_execution or not params.message.context_id):
            stored = await self._versioned_store.get(params.message.task_id, call_context)
            if stored is not None:
                if self._requires_local_execution and stored.task.status.state in (
                    TaskState.TASK_STATE_SUBMITTED,
                    TaskState.TASK_STATE_WORKING,
                ):
                    raise InvalidRequestError(message="This task is still running and cannot be continued.")
                # The SDK otherwise generates a context ID before recreating an evicted task.
                if not params.message.context_id:
                    canonical = SendMessageRequest()
                    canonical.CopyFrom(params)
                    canonical.message.context_id = stored.task.context_id
                    params = canonical
        return await super()._setup_active_task(params, call_context)

    async def on_cancel_task(self, params: CancelTaskRequest, context: ServerCallContext) -> Task | None:
        self._capture_platform_context(context)
        return await super().on_cancel_task(params, context)

    @staticmethod
    def _not_local() -> TaskNotCancelableError:
        return TaskNotCancelableError(message="Only the replica running this task can cancel it.")

    async def _cancel_remote(self, task_id: str, task: Task, version: TaskVersion, context: ServerCallContext) -> Task:
        if self._requires_local_execution:
            raise self._not_local()
        return await super()._cancel_remote(task_id, task, version, context)

    async def _cancel_local(self, task_id: str, context: ServerCallContext) -> Task:
        if not self._requires_local_execution:
            return await super()._cancel_local(task_id, context)
        active = await self._active_task_registry.get(task_id)
        if active is None:
            raise self._not_local()
        queue = active._event_queue_agent  # pyright: ignore[reportPrivateUsage]
        if not self._running.owns(task_id, queue):
            raise self._not_local()
        # Use the verified instance: a registry hit alone can come from a subscriber, not the executor.
        try:
            return await active.cancel(context)
        finally:
            active.schedule_idle_release()


class _FoundryA2AHost(A2AAgentServerHost):  # pyright: ignore[reportUnusedClass]
    """Own the native request handler and its task store, which the Foundry A2A hosts configure."""

    _shutdown_chain: _ShutdownChain | None = None
    _sdk_shutdown_handler: Callable[[], Awaitable[None]] | None = None

    def __init__(
        self,
        executor: AgentExecutor,
        *,
        agent_card: AgentCard,
        task_store: TaskStore | None,
        interrupted_task_timeout_seconds: float | None,
        shutdown_grace_period_seconds: int | None,
        on_shutdown: Callable[[], Awaitable[None] | None] | None,
        cleanup: Callable[[], Awaitable[None]] | None,
        running: _RunningExecutions,
        log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None,
        agent_server_kwargs: Mapping[str, Any] | None,
    ) -> None:
        validate_agent_card(agent_card)
        timeout = validate_interrupted_task_timeout(interrupted_task_timeout_seconds)
        shutdown_kwargs = invocations_shutdown_kwargs(shutdown_grace_period_seconds, on_shutdown)
        self._owned_foundry_task_store: FoundryTaskStore | None = None
        if task_store is None:
            # AgentServer resolves the same configuration; the store choice must exist before its constructor.
            config = AgentConfig.from_env()
            if config.is_hosted:
                agent_identity = config.agent_guid or config.agent_name
                if not agent_identity:
                    raise ValueError("Hosted default task storage requires a Foundry agent identity.")
                self._owned_foundry_task_store = FoundryTaskStore(f"a2a/tasks/{agent_identity}")
                task_store = self._owned_foundry_task_store
            else:
                task_store = InMemoryTaskStore()
        if isinstance(task_store, FoundryTaskStore):
            task_store = _FoundryContextTaskStore(task_store)
        self._native_request_handler = _FoundryRequestHandler(
            agent_executor=executor,
            task_store=task_store,
            agent_card=agent_card,
            interrupted_task_timeout=timeout,
            running=running,
        )
        self._running_executions = running
        super().__init__(
            agent_card=agent_card,
            request_handler=self._native_request_handler,
            log_level=log_level,
            **shutdown_kwargs,
            **({} if agent_server_kwargs is None else agent_server_kwargs),
        )
        self._shutdown_chain = _ShutdownChain(
            sdk_handler=self._sdk_shutdown_handler,
            on_shutdown=on_shutdown,
            cleanup=cleanup,
        )
        super().shutdown_handler(self._shutdown_chain.run)
        mark_feature_used(FeatureIndex.FOUNDRY_HOSTING_A2A)

    def shutdown_handler(self, fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Add a graceful shutdown handler without replacing hosting cleanup."""
        if self._shutdown_chain is None:
            self._sdk_shutdown_handler = fn
            return super().shutdown_handler(fn)
        self._shutdown_chain.add(fn)
        return fn

    async def _dispatch_shutdown(self) -> None:
        try:
            await self._running_executions.drain(self._graceful_shutdown_timeout * _DRAIN_SHARE)
        except TimeoutError:
            logger.warning("Grace period expired before Foundry A2A tasks finished persisting.")
        except Exception:
            log_a2a_failure("Failed to drain running A2A executions")
        try:
            await self._native_request_handler.aclose()
        finally:
            try:
                await super()._dispatch_shutdown()
            finally:
                if self._owned_foundry_task_store is not None:
                    await self._owned_foundry_task_store.aclose()
