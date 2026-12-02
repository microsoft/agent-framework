# Copyright (c) Microsoft. All rights reserved.

"""Shared execution state for app-owned hosting routes.

Two independent state holders, one per target kind, since agents and
workflows keep different continuation state:

- ``AgentState`` pairs an agent target with a ``SessionStore``
  (``session_id -> AgentSession``).
- ``WorkflowState`` resolves a workflow target. Workflow checkpointing uses
  the existing ``CheckpointStorage`` abstraction directly; apps can keep their
  own ``session_id -> checkpoint_id`` cursor when they need per-session resume.

``SessionStore`` is plain storage: it only gets/sets/deletes what it is given.
It does not know how to create a new value for a ``session_id`` it hasn't seen
before -- that is ``AgentState``'s job (see ``AgentState.get_or_create_session``),
since only the state object has both the store and the resolved target.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import warnings
import weakref
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Generic, Protocol, TypedDict, TypeVar, cast, runtime_checkable

from agent_framework import (
    AgentExecutor,
    AgentRunInputs,
    AgentSession,
    ChatOptions,
    FunctionalWorkflowAgent,
    SessionStore,
    SupportsAgentRun,
    Workflow,
    WorkflowAgent,
    WorkflowExecutor,
)
from agent_framework._telemetry import mark_feature_used

from ._feature_usage import FeatureIndex

AgentT = TypeVar("AgentT", bound=SupportsAgentRun)
WorkflowT = TypeVar("WorkflowT", bound=Workflow)


def _reject_workflow_agent(target: object) -> None:
    """Raise when ``target`` is a workflow wrapped as an agent."""
    if isinstance(target, WorkflowAgent):
        alternative = "Host the workflow with WorkflowState instead."
    elif isinstance(target, FunctionalWorkflowAgent):
        alternative = "Run the functional workflow from your route code, with one workflow instance per caller."
    else:
        return
    raise TypeError(
        f"AgentState does not support {type(target).__name__} targets. A workflow agent keeps workflow state "
        f"in memory between runs, so one instance would serve every session. {alternative}"
    )


@runtime_checkable
class SupportsBuild(Protocol):
    """A builder that produces a ``Workflow`` via a zero-argument ``build()``.

    Matches ``agent_framework.WorkflowBuilder`` and the orchestration
    builders in ``agent_framework_orchestrations`` (``ConcurrentBuilder``,
    ``GroupChatBuilder``, ``HandoffBuilder``, ``MagenticBuilder``,
    ``SequentialBuilder``) structurally, without ``agent-framework-hosting``
    depending on either package.
    """

    def build(self) -> Workflow: ...


class AgentRunArgs(TypedDict):
    """Arguments prepared for ``Agent.run``."""

    messages: AgentRunInputs
    options: ChatOptions[Any]
    stream: bool


class WorkflowRunArgs(TypedDict):
    """Arguments prepared for ``Workflow.run``."""

    message: Any | None
    responses: Mapping[str, Any] | None
    stream: bool


class AgentState(Generic[AgentT]):
    """Shared execution state for app-owned agent hosting routes.

    Holds the Agent Framework agent target and a :class:`SessionStore` that
    route code may share. Does not own routes, middleware, protocol
    dispatch, or native SDK calls -- web frameworks keep those concerns.

    ``WorkflowAgent`` and ``FunctionalWorkflowAgent`` targets are not
    supported, because one instance keeps workflow state for every session.
    Host graph workflows with :class:`WorkflowState`.
    """

    def __init__(
        self,
        target: AgentT | Awaitable[AgentT] | Callable[[], AgentT | Awaitable[AgentT]],
        *,
        session_store: SessionStore | None = None,
        cache_target: bool = True,
    ) -> None:
        """Create shared state for ``target``.

        Args:
            target: Agent target used by route code. May be a target
                instance, a synchronous factory, an asynchronous factory, or
                an awaitable target.

        Keyword Args:
            session_store: Existing store to use. Defaults to a fresh
                in-memory :class:`SessionStore`.
            cache_target: Whether to cache a resolved callable/awaitable
                target. Defaults to ``True`` so expensive target setup
                happens once.

        Raises:
            ValueError: If ``cache_target=False`` is used with a one-shot
                awaitable target.
            TypeError: If ``target`` is a ``WorkflowAgent`` or
                ``FunctionalWorkflowAgent``. Factory results are checked
                when :meth:`get_target` resolves them.
        """
        _reject_workflow_agent(target)
        if not cache_target and inspect.isawaitable(target):
            raise ValueError("cache_target=False requires a target instance or callable target factory")
        self._target_source = target
        self._cache_target = cache_target
        self._cached_target: AgentT | None = None
        self._target_lock = asyncio.Lock()
        if not callable(target) and not inspect.isawaitable(target):
            self._cached_target = target
        self._session_store: SessionStore = session_store if session_store is not None else SessionStore()
        self._session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        mark_feature_used(FeatureIndex.HOSTING)

    async def get_target(self) -> AgentT:
        """Return the resolved target.

        Returns:
            The target instance. Callable and awaitable targets are resolved
            first and cached by default.

        Raises:
            TypeError: If a factory or awaitable resolves to a
                ``WorkflowAgent`` or ``FunctionalWorkflowAgent``.
        """
        if self._cache_target and self._cached_target is not None:
            return self._cached_target

        if self._cache_target:
            async with self._target_lock:
                if self._cached_target is not None:
                    return self._cached_target
                target = self._target_source() if callable(self._target_source) else self._target_source
                if inspect.isawaitable(target):
                    target = await target
                _reject_workflow_agent(target)
                self._cached_target = target
                return target

        target = self._target_source() if callable(self._target_source) else self._target_source
        if inspect.isawaitable(target):
            target = await target
        _reject_workflow_agent(target)
        return target

    @property
    def target(self) -> AgentT:
        """Return a synchronously available target.

        Raises:
            RuntimeError: If the target is a callable or awaitable that has not
                been resolved with :meth:`get_target`.
        """
        if self._cached_target is not None:
            return self._cached_target
        if not callable(self._target_source) and not inspect.isawaitable(self._target_source):
            return self._target_source
        raise RuntimeError("target is resolved asynchronously; use `await state.get_target()`")

    @property
    def session_store(self) -> SessionStore:
        """Return the session store for this state."""
        return self._session_store

    async def get_or_create_session(self, session_id: str) -> AgentSession:
        """Return the session for ``session_id``, creating and storing one if missing.

        Args:
            session_id: Opaque app-selected session ID.

        Returns:
            An independent working copy of the stored or newly created
            ``AgentSession``.
        """
        session_lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with session_lock:
            session = await self._session_store.get(session_id)
            if session is None:
                target = await self.get_target()
                stored_session = target.create_session(session_id=session_id)
                await self._session_store.set(session_id, stored_session)
                session = copy.deepcopy(stored_session)
            return session

    async def set_session(self, session_id: str, session: AgentSession) -> None:
        """Store ``session`` under ``session_id`` in this state's session store.

        Args:
            session_id: Opaque app-selected session ID.
            session: Session to store.
        """
        await self._session_store.set(session_id, session)


def _agent_executors(workflow: Workflow) -> list[AgentExecutor]:
    """Return the ``AgentExecutor`` instances in ``workflow`` and its nested sub-workflows."""
    found: list[AgentExecutor] = []
    seen_workflows: set[int] = set()
    pending = [workflow]
    while pending:
        current = pending.pop()
        if id(current) in seen_workflows:
            continue
        seen_workflows.add(id(current))
        for executor in current.get_executors_list():
            if isinstance(executor, AgentExecutor):
                found.append(executor)
            elif isinstance(executor, WorkflowExecutor):
                pending.append(executor.workflow)
    return found


class WorkflowState(Generic[WorkflowT]):
    """Shared execution state for app-owned workflow hosting routes.

    Holds the Agent Framework workflow target. Does not own routes,
    middleware, protocol dispatch, native SDK calls, or checkpoint storage --
    web frameworks and workflow/app code keep those concerns.

    A ``Workflow`` keeps its state between runs, and an ``AgentExecutor`` keeps
    one ``AgentSession`` (history, pending approvals, and standing approval
    rules) between runs. A cached target is therefore shared by every call.

    Caching is safe when:

    - one trusted caller or conversation uses this state, such as local
      development or a single-user bot; or
    - no executor keeps state for a caller, for example a workflow of plain
      function executors; or
    - you resume human-in-the-loop requests in memory with
      ``run(responses=...)`` and accept that one caller owns the workflow.

    Caching is not safe when different users or conversations call the same
    target and the workflow has ``AgentExecutor`` instances or other
    executors that keep state. For those callers, pass a factory that creates
    the workflow and its executors on every call and set
    ``cache_target=False``. A builder target returns a new ``Workflow`` per
    call but reuses the executors registered on it; only a builder that
    creates its executors in ``build()`` gives each call new executors. The
    orchestration builders do this for the agents they receive, not for
    executor instances you pass in.

    The state emits one ``UserWarning`` when it shares ``AgentExecutor``
    instances between calls: when it caches a workflow that has them, or when
    ``cache_target=False`` resolves a workflow that reuses them. Filter the
    warning when your app meets one of the safe cases above.
    """

    def __init__(
        self,
        target: WorkflowT | SupportsBuild | Awaitable[WorkflowT] | Callable[[], WorkflowT | Awaitable[WorkflowT]],
        *,
        cache_target: bool = True,
    ) -> None:
        """Create shared state for ``target``.

        Args:
            target: Workflow target used by route code. May be a target
                instance, a ``WorkflowBuilder``-shaped builder (see
                :class:`SupportsBuild`; the state calls ``build()`` for you),
                a synchronous factory, an asynchronous factory, or an
                awaitable target.

        Keyword Args:
            cache_target: Whether to cache a resolved callable/awaitable/built
                target. Defaults to ``True`` so expensive target setup
                happens once. ``False`` resolves a new target for every call;
                the new target still shares whatever the factory or builder
                reuses, such as executors created outside it. See the class
                docstring for when caching is safe.

        Raises:
            ValueError: If ``cache_target=False`` is used with a one-shot
                awaitable target.
        """
        if isinstance(target, SupportsBuild):
            # WorkflowBuilder (and the orchestration builders) are not
            # themselves callable or awaitable, so normalize to the bound
            # `build` method -- the resolution logic below already knows how
            # to treat a zero-arg factory. `build()` is typed to return the
            # `Workflow` base class rather than this instance's narrower
            # `WorkflowT`, but it is the same object the caller asked for.
            target = cast("Callable[[], WorkflowT]", target.build)
        if not cache_target and inspect.isawaitable(target):
            raise ValueError("cache_target=False requires a target instance or callable target factory")
        self._target_source = target
        self._cache_target = cache_target
        self._cached_target: WorkflowT | None = None
        self._target_lock = asyncio.Lock()
        self._warned_shared_executors = False
        # Keyed by id() so executors that define __eq__ without __hash__ are tracked too.
        self._resolved_agent_executors: weakref.WeakValueDictionary[int, AgentExecutor] = weakref.WeakValueDictionary()
        if not callable(target) and not inspect.isawaitable(target):
            self._cached_target = target
            self._warn_if_agent_executors_shared(target, cached=True)
        mark_feature_used(FeatureIndex.HOSTING)

    def _warn_if_agent_executors_shared(self, workflow: Workflow, *, cached: bool) -> None:
        """Warn once when ``AgentExecutor`` instances serve more than one call."""
        if self._warned_shared_executors:
            return
        agent_executors = _agent_executors(workflow)
        if cached:
            shared = agent_executors
        else:
            shared = [executor for executor in agent_executors if id(executor) in self._resolved_agent_executors]
            for executor in agent_executors:
                self._resolved_agent_executors[id(executor)] = executor
        if not shared:
            return
        self._warned_shared_executors = True
        executor_ids = ", ".join(sorted(executor.id for executor in shared))
        if cached:
            reason = f"WorkflowState reuses one workflow for every call, and it has AgentExecutor(s) {executor_ids}."
        else:
            reason = (
                f"WorkflowState(cache_target=False) resolved a new workflow that reuses AgentExecutor(s) "
                f"{executor_ids} from an earlier call."
            )
        warnings.warn(
            f"{reason} Each AgentExecutor keeps one AgentSession (history, pending approvals, and standing "
            "approval rules) between runs, so these calls share it. This is safe only when one trusted caller or "
            "conversation uses this state. For independent callers, pass a factory that creates the workflow and "
            "its executors on every call, and set cache_target=False.",
            UserWarning,
            stacklevel=3,
        )

    async def get_target(self) -> WorkflowT:
        """Return the resolved target.

        Returns:
            The target instance. Callable and awaitable targets are resolved
            first and cached by default.
        """
        if self._cache_target and self._cached_target is not None:
            return self._cached_target

        if self._cache_target:
            async with self._target_lock:
                if self._cached_target is not None:
                    return self._cached_target
                target = self._target_source() if callable(self._target_source) else self._target_source
                if inspect.isawaitable(target):
                    target = await target
                self._cached_target = target
                self._warn_if_agent_executors_shared(target, cached=True)
                return target

        target = self._target_source() if callable(self._target_source) else self._target_source
        if inspect.isawaitable(target):
            target = await target
        self._warn_if_agent_executors_shared(target, cached=False)
        return target

    @property
    def target(self) -> WorkflowT:
        """Return a synchronously available target.

        Raises:
            RuntimeError: If the target is a callable or awaitable that has not
                been resolved with :meth:`get_target`.
        """
        if self._cached_target is not None:
            return self._cached_target
        if not callable(self._target_source) and not inspect.isawaitable(self._target_source):
            return self._target_source
        raise RuntimeError("target is resolved asynchronously; use `await state.get_target()`")
