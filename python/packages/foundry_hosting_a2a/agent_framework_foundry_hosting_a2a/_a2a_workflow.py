# Copyright (c) Microsoft. All rights reserved.

"""Host native workflows through the A2A protocol on Foundry Hosted Agents."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from typing import Any, Final, Literal

from a2a.helpers import new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import AgentCard, Part, TaskState
from a2a.utils.errors import A2AError, InternalError, InvalidParamsError, InvalidRequestError
from agent_framework_foundry_hosting._workflows_shared import WorkflowResolver, WorkflowSource, workflow_agents
from agent_framework_hosting_a2a import a2a_from_workflow_run, a2a_to_workflow_run
from azure.ai.agentserver.core import AgentConfig, get_request_context

from ._a2a_shared import (
    FAILURE_MESSAGE,
    _FoundryA2AHost,  # pyright: ignore[reportPrivateUsage]
    _RunningExecutions,  # pyright: ignore[reportPrivateUsage]
    log_a2a_failure,
    task_owner,
    validate_agent_card,
)

_CONTINUATION_UNSUPPORTED: Final[str] = (
    "A2A workflow hosting runs each task once. Send a new message without a task ID."
)
_EXTERNAL_INPUT_UNSUPPORTED: Final[str] = (
    "The workflow requested external input, which A2A workflow hosting does not support."
)


class _WorkflowExecutor(AgentExecutor):
    """Run one freshly built workflow for each A2A task."""

    def __init__(
        self,
        workflow: WorkflowSource[RequestContext],
        *,
        agent_card: AgentCard,
        running: _RunningExecutions,
        config: Callable[[], AgentConfig],
    ) -> None:
        self._resolver = WorkflowResolver(workflow)
        self._input_modes = tuple(agent_card.default_input_modes)
        self._output_modes = tuple(agent_card.default_output_modes)
        self._running = running
        self._config = config

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        # The SDK cancels the running execution next and records the cancellation once it has stopped.
        return

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        try:
            await self._execute(context, event_queue)
        except (A2AError, asyncio.CancelledError):
            raise
        except Exception:
            # The SDK reports an exception's text to the caller, so only host-authored errors may leave.
            log_a2a_failure("A2A workflow execution failed")
            raise InternalError(message=FAILURE_MESSAGE) from None

    async def _execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        if message is None or context.task_id is None or context.context_id is None:
            raise InvalidParamsError(message="An A2A message is required.")
        if context.current_task is not None:
            raise InvalidRequestError(message=_CONTINUATION_UNSUPPORTED)
        try:
            task_owner(self._config(), get_request_context(), context.call_context)
        except PermissionError as exc:
            raise InvalidRequestError(message=str(exc)) from None

        execution = self._running.add_current()
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        try:
            try:
                workflow = await self._resolver.resolve(context)
            except Exception:
                log_a2a_failure("The A2A workflow factory failed")
                raise InternalError(message=FAILURE_MESSAGE) from None
            async with AsyncExitStack() as resources:
                entered: set[int] = set()
                for agent in workflow_agents(workflow):
                    if id(agent) not in entered and isinstance(agent, AbstractAsyncContextManager):
                        entered.add(id(agent))
                        await resources.enter_async_context(agent)

                try:
                    value = a2a_to_workflow_run(message, workflow, input_modes=self._input_modes)
                except ValueError as exc:
                    raise InvalidParamsError(message=str(exc)) from None

                await event_queue.enqueue_event(
                    new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED, history=[message])
                )
                await updater.start_work()
                try:
                    result = await workflow.run(value)
                    if result.get_request_info_events():
                        await updater.failed(
                            message=updater.new_agent_message([Part(text=_EXTERNAL_INPUT_UNSUPPORTED)])
                        )
                        return
                    parts = a2a_from_workflow_run(result, output_modes=self._output_modes)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log_a2a_failure("A2A workflow run failed")
                    await updater.failed(message=updater.new_agent_message([Part(text=FAILURE_MESSAGE)]))
                    return
                if parts:
                    await updater.add_artifact(parts, last_chunk=True)
                await updater.complete()
        finally:
            self._running.discard(execution)


class A2AWorkflowHostServer(_FoundryA2AHost):
    """Host a native Agent Framework workflow with the A2A protocol on Foundry Hosted Agents.

    Experimental: this host and its package are in the alpha stage and may change or be removed.
    """

    def __init__(
        self,
        workflow: WorkflowSource[RequestContext],
        *,
        agent_card: AgentCard,
        task_store: TaskStore | None = None,
        shutdown_grace_period_seconds: int | None = None,
        on_shutdown: Callable[[], Awaitable[None] | None] | None = None,
        log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None,
        agent_server_kwargs: Mapping[str, Any] | None = None,
    ) -> None:
        """Create an A2A workflow host that runs one fresh workflow per task.

        Each task runs once to completion. The message must contain exactly one part that matches the start
        executor's input type, and the workflow outputs become one task artifact. Workflows that request external
        input fail the task; checkpointed continuation is not supported.

        Args:
            workflow: Request-aware factory returning a freshly built ``Workflow`` for each task. It receives the
                native A2A ``RequestContext``: by keyword when it has a parameter named ``request``, otherwise as
                its first positional parameter. The host rejects shared workflows, executors, agents, or clients.

        Keyword Args:
            agent_card: Native A2A v1.0 agent card. Its default input and output modes are enforced. Push
                notifications and the authenticated extended card are not supported.
            task_store: Native A2A task store. Defaults to Foundry task storage when hosted and in-memory storage
                locally. A supplied store remains application-owned.
            shutdown_grace_period_seconds: Positive shutdown wait in seconds, passed to AgentServer as
                ``graceful_shutdown_timeout``. Running tasks may use most of it to finish before the SDK closes.
            on_shutdown: Optional sync or async callable run during graceful shutdown.
            log_level: Logging level forwarded unchanged to AgentServer.
            agent_server_kwargs: Caller-owned settings expanded into the AgentServer SDK constructor.

        Raises:
            TypeError: If the workflow source, agent card, shutdown hook, or a setting type is invalid.
            ValueError: If the agent card enables unsupported features or the shutdown wait is not positive.
        """
        validate_agent_card(agent_card)
        running = _RunningExecutions()
        executor = _WorkflowExecutor(workflow, agent_card=agent_card, running=running, config=lambda: self.config)
        super().__init__(
            executor,
            agent_card=agent_card,
            task_store=task_store,
            interrupted_task_timeout_seconds=None,
            shutdown_grace_period_seconds=shutdown_grace_period_seconds,
            on_shutdown=on_shutdown,
            cleanup=None,
            running=running,
            log_level=log_level,
            agent_server_kwargs=agent_server_kwargs,
        )
