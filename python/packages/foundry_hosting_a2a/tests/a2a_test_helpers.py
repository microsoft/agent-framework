# Copyright (c) Microsoft. All rights reserved.

"""Test doubles for Foundry A2A persistence."""

from copy import deepcopy

from agent_framework import AgentSession
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import ListTasksRequest, ListTasksResponse, Task
from azure.ai.agentserver.a2a import FoundryTaskStore
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext, get_request_context


class FailingSessionStore:
    """Fail one requested session write, then use the in-memory implementation."""

    def __init__(self) -> None:
        self._sessions: dict[str, AgentSession] = {}
        self.fail_next_set = False

    async def get(self, session_id: str) -> AgentSession | None:
        session = self._sessions.get(session_id)
        return deepcopy(session) if session is not None else None

    async def set(self, session_id: str, session: AgentSession) -> None:
        if self.fail_next_set:
            self.fail_next_set = False
            raise RuntimeError("session persistence failed")
        self._sessions[session_id] = deepcopy(session)


class StaticSessionStoreProvider:
    """Return one test session store for every request."""

    def __init__(self, store: FailingSessionStore) -> None:
        self.store = store

    def get_store(
        self, *, config: AgentConfig, platform_context: FoundryAgentRequestContext
    ) -> FailingSessionStore:
        return self.store


class RecordingFoundryTaskStore(FoundryTaskStore):
    """Record the Foundry call ID used by each native task-store operation."""

    def __init__(self) -> None:
        super().__init__("a2a-test")
        self._memory_store = InMemoryTaskStore()
        self.operations: list[tuple[str, str | None]] = []

    def _record(self, operation: str) -> None:
        self.operations.append((operation, get_request_context().call_id))

    async def save(self, task: Task, context: ServerCallContext) -> None:
        self._record("save")
        await self._memory_store.save(task, context)

    async def get(self, task_id: str, context: ServerCallContext) -> Task | None:
        self._record("get")
        return await self._memory_store.get(task_id, context)

    async def list(self, params: ListTasksRequest, context: ServerCallContext) -> ListTasksResponse:
        self._record("list")
        return await self._memory_store.list(params, context)

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        self._record("delete")
        await self._memory_store.delete(task_id, context)
