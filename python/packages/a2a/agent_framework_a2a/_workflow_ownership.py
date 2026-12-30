# Copyright (c) Microsoft. All rights reserved.

"""A2A context ownership of the agent sessions that a hosted workflow holds.

``A2AExecutor`` gives each A2A context its own outer ``AgentSession``. A ``WorkflowAgent`` does not pass that session
to the executors inside its workflow: each ``AgentExecutor`` keeps one ``AgentSession`` between runs, and conversation
history, pending approval requests, and standing approval rules live in it. A workflow that serves two A2A contexts
would therefore put one context's history into the other context's model calls.

``A2AExecutor`` binds each ``AgentExecutor`` of a hosted workflow, and the session it holds, to the first A2A context
that runs it, and refuses every other context. The binding includes the executors of nested ``WorkflowExecutor``
workflows and of the workflow behind a ``WorkflowAgent`` that an ``AgentExecutor`` wraps.

The binding follows live objects. It does not see state that an application loads from storage into a new object.
"""

from __future__ import annotations

import threading
import weakref
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, cast

from agent_framework import AgentExecutor, AgentSession, Workflow, WorkflowAgent, WorkflowExecutor


class IdentityOwners:
    """Owners of objects, keyed by object identity.

    The registry never calls ``__hash__`` or ``__eq__`` of the objects it tracks, so an unhashable object works and
    two distinct objects that compare equal stay apart. It holds weak references only, and an entry disappears when
    its object is collected. Callers serialize ``bind`` and ``owner_of`` themselves. The cleanup callback takes no
    lock, because it can run at any time, including while a caller holds one.
    """

    def __init__(self) -> None:
        self._entries: dict[int, tuple[weakref.ref[Any], str]] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def owner_of(self, subject: object) -> str | None:
        """Return the owner of ``subject``, or ``None`` when it has none."""
        entry = self._entries.get(id(subject))
        # A dead or different referent means the identity was reused after the original object was collected.
        return entry[1] if entry is not None and entry[0]() is subject else None

    def bind(self, subject: object, owner: str) -> None:
        """Bind ``subject`` to ``owner`` and replace any previous owner."""
        key = id(subject)
        entries = self._entries
        entry = entries.get(key)
        if entry is not None and entry[0]() is subject:
            entries[key] = (entry[0], owner)
            return

        def forget(reference: weakref.ref[Any]) -> None:
            current = entries.get(key)
            if current is not None and current[0] is reference:
                entries.pop(key, None)

        entries[key] = (weakref.ref(subject, forget), owner)


_OWNERS = IdentityOwners()
_CLAIM_LOCK = threading.Lock()


def _workflow_behind(agent: object) -> Workflow | None:
    """Return the workflow that ``agent`` runs, or ``None`` when it does not run one."""
    return agent.workflow if isinstance(agent, WorkflowAgent) else None


def _agent_executors(workflow: Workflow, visited: set[int] | None = None) -> Iterator[AgentExecutor]:
    """Yield the ``AgentExecutor`` instances of ``workflow`` and of every workflow nested in it.

    Nested workflows are sub-workflows of ``WorkflowExecutor`` and the workflow behind a ``WorkflowAgent`` that an
    ``AgentExecutor`` wraps.
    """
    visited = set() if visited is None else visited
    if id(workflow) in visited:
        return
    visited.add(id(workflow))
    for executor in workflow.get_executors_list():
        nested: Workflow | None = None
        if isinstance(executor, AgentExecutor):
            yield executor
            nested = _workflow_behind(executor.agent)
        elif isinstance(executor, WorkflowExecutor):
            nested = executor.workflow
        if nested is not None:
            yield from _agent_executors(nested, visited)


def _state_holders(workflow: Workflow) -> Iterator[AgentExecutor | AgentSession]:
    """Yield what keeps conversation and approval state: each ``AgentExecutor`` and the session it holds."""
    for executor in _agent_executors(workflow):
        yield executor
        session = getattr(executor, "_session", None)
        if isinstance(session, AgentSession):
            yield session


def claim_workflow_agent(agent: object, context_id: str) -> bool:
    """Bind the executors behind ``agent``, and the session each one holds, to the A2A context ``context_id``.

    An agent that does not run a workflow keeps its state in the outer session that ``A2AExecutor`` already creates
    for each context, so it needs no claim.

    Args:
        agent: The agent that ``A2AExecutor`` is about to run.
        context_id: The A2A context of the request.

    Returns:
        ``False`` when an executor or session already belongs to a different context. Nothing is bound in that case.
    """
    workflow = _workflow_behind(agent)
    if workflow is None:
        return True
    holders = list(_state_holders(workflow))
    with _CLAIM_LOCK:
        if any(_OWNERS.owner_of(holder) not in (None, context_id) for holder in holders):
            return False
        for holder in holders:
            _OWNERS.bind(holder, context_id)
    return True


def workflow_agent_tools(agent: object, run_kwargs: Mapping[str, Any]) -> list[str]:
    """Find configured tools backed by a WorkflowAgent, including tools on nested agents."""
    found: dict[str, None] = {}
    seen: set[int] = set()

    def visit_tools(tools: object) -> None:
        configured_tools = (
            cast("Sequence[object]", tools)
            if isinstance(tools, Sequence) and not isinstance(tools, (str, bytes, bytearray))
            else (tools,)
        )
        for tool in configured_tools:
            delegate = getattr(tool, "_wrapped_agent", None)
            if isinstance(delegate, WorkflowAgent):
                found[str(getattr(tool, "name", ""))] = None
            elif delegate is not None:
                visit_agent(delegate)

    def visit_options(options: object) -> None:
        if isinstance(options, Mapping):
            visit_tools(cast("Mapping[object, object]", options).get("tools"))

    def visit_agent(subject: object) -> None:
        if id(subject) in seen:
            return
        seen.add(id(subject))
        visit_options(getattr(subject, "default_options", None))
        workflow = _workflow_behind(subject)
        if workflow is not None:
            for executor in _agent_executors(workflow):
                visit_agent(executor.agent)

    visit_agent(agent)
    visit_options(run_kwargs.get("options"))
    visit_tools(run_kwargs.get("tools"))
    return list(found)
