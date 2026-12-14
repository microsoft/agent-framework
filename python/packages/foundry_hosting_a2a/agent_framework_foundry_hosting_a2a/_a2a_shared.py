# Copyright (c) Microsoft. All rights reserved.

"""Share task ownership, identity, storage, and shutdown between the Foundry A2A hosts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final, Literal

from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskStore, TaskUpdater
from a2a.types import AgentCard, Message, Part, Task, TaskState
from agent_framework._telemetry import mark_feature_used
from agent_framework.observability import OBSERVABILITY_SETTINGS
from agent_framework_foundry_hosting._shared import (
    _ShutdownChain,  # pyright: ignore[reportPrivateUsage]
    invocations_shutdown_kwargs,
)
from azure.ai.agentserver.a2a import A2AAgentServerHost, FoundryTaskStore
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext

from ._feature_usage import FeatureIndex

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
    """Track running ``execute`` calls so that shutdown can let them finish before the SDK closes their queues."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()

    def add_current(self) -> asyncio.Task[Any] | None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        return task

    def discard(self, task: asyncio.Task[Any] | None) -> None:
        if task is not None:
            self._tasks.discard(task)

    async def drain(self, timeout: float) -> None:
        pending = {task for task in self._tasks if not task.done()}
        if pending and timeout > 0:
            await asyncio.wait(pending, timeout=timeout)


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
        self._native_request_handler = DefaultRequestHandler(
            agent_executor=executor,
            task_store=task_store,
            agent_card=agent_card,
            interrupted_task_timeout=timeout,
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
            # Closing the handler cancels running executions, which would leave their tasks working in storage.
            await self._running_executions.drain(self._graceful_shutdown_timeout * _DRAIN_SHARE)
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
