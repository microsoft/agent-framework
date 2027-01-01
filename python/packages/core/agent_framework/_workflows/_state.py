# Copyright (c) Microsoft. All rights reserved.

import copy
import logging
import threading
from collections.abc import Callable
from contextvars import Context, ContextVar, copy_context
from typing import Any

logger = logging.getLogger(__name__)

# The State and epoch that writes from the current task belong to. Set for each superstep's iteration
# task so executor tasks inherit it; writes made outside any superstep are always accepted.
_bound_epoch: ContextVar[tuple["State", object] | None] = ContextVar("_bound_epoch", default=None)


class State:
    """Manages shared state across executors within a workflow.

    State provides access to workflow state data that is shared across executors
    during workflow execution. It implements superstep caching semantics where
    writes are staged in a pending buffer and only committed to the actual state
    at superstep boundaries.

    Superstep Semantics:
        - `set()` writes to a pending buffer, not directly to committed state
        - `get()` checks pending buffer first, then committed state
        - `commit()` moves all pending changes to committed state (called by Runner at superstep boundary)
        - `discard()` clears pending changes without committing
        - `begin_epoch()` starts a new owner of the state; `set()`, `delete()`, `clear()`, `commit()`,
          `discard()`, `import_state()` and `begin_epoch()` from tasks bound to an earlier epoch (for
          example a dropped run's cancelled executor) are ignored; the ownership check and the update happen
          under one lock, so a dropped run's sync handler still running in a worker thread cannot publish a
          write after a newer epoch has started

    Reserved Keys:
        Keys starting with underscore (_) are reserved for internal framework use.
        Do not use these in user code.
    """

    def __init__(self) -> None:
        """Initialize the state."""
        self._committed: dict[str, Any] = {}
        self._pending: dict[str, Any] = {}
        self._epoch = object()
        self._lock = threading.Lock()

    @property
    def epoch(self) -> object:
        """The current write epoch."""
        return self._epoch

    def begin_epoch(self) -> object:
        """Start a new write epoch and return it."""
        with self._lock:
            if not self._is_stale_write():
                self._epoch = object()
            return self._epoch

    def begin_run(self) -> tuple["State", object] | None:
        """Start a new write epoch for a run the workflow has accepted, owned by the calling context.

        The calling context drives the run. A task created by an executor of an earlier run is bound to
        that run's epoch; it is unbound here so the new run's setup and superstep commits are accepted,
        while executor tasks of the earlier run stay stale. Returns the binding removed, for :meth:`end_run`.
        """
        bound = _bound_epoch.get()
        if bound is not None and bound[0] is self:
            _bound_epoch.set(None)
        else:
            bound = None
        self.begin_epoch()
        return bound

    def end_run(self, bound: tuple["State", object] | None) -> None:
        """Rebind the calling context to the epoch :meth:`begin_run` unbound it from."""
        if bound is not None:
            _bound_epoch.set(bound)

    def bound_context(self) -> Context:
        """Return a copy of the current context whose writes, and its tasks' writes, belong to the current epoch."""
        context = copy_context()
        context.run(_bound_epoch.set, (self, self._epoch))
        return context

    def _is_stale_write(self) -> bool:
        bound = _bound_epoch.get()
        if bound is None or bound[0] is not self or bound[1] is self._epoch:
            return False
        logger.debug("Ignoring a state write from a superstep that no longer owns this state.")
        return True

    def set(self, key: str, value: Any) -> None:
        """Set a value in the pending state buffer.

        The value will be visible to subsequent `get()` calls but won't be
        committed to the actual state until `commit()` is called. A deep copy is
        stored so later caller mutations do not change pending state.

        Note:
            When multiple executors run concurrently within the same superstep,
            each executor's writes go to the same pending buffer. The last write
            for a given key wins when commit() is called. This is consistent with
            the .NET behavior and the superstep execution model where all executors
            in a superstep see the same committed state at the start.
        """
        value = copy.deepcopy(value)
        with self._lock:
            if self._is_stale_write():
                return
            self._pending[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        """Get a value from state, checking pending first then committed.

        Args:
            key: The key to retrieve.
            default: Value to return if key is not found. Defaults to None.

        Returns:
            A deep copy of the value if found, otherwise the default value. Mutate
            the returned value and pass it to :meth:`set` to update workflow state.
        """
        if key in self._pending:
            value = self._pending[key]
            if value is _DeleteSentinel:
                return default
            return copy.deepcopy(value)
        if key in self._committed:
            return copy.deepcopy(self._committed[key])
        return default

    def has(self, key: str) -> bool:
        """Check if a key exists in pending or committed state."""
        if key in self._pending:
            return self._pending[key] is not _DeleteSentinel
        return key in self._committed

    def _validate(self, key: str, validator: Callable[[Any], None]) -> None:
        """Validate a stored value before copying it.

        The internal validator must not mutate or retain the value. Missing and
        pending-deleted keys are not validated, matching ``get`` visibility.
        """
        value = self._pending.get(key, self._committed.get(key, _DeleteSentinel))
        if value is not _DeleteSentinel:
            validator(value)

    def delete(self, key: str) -> None:
        """Mark a key for deletion.

        If the key exists in committed state, a sentinel is stored in pending
        to indicate deletion at commit time. If it only exists in pending,
        it is removed from pending.
        """
        with self._lock:
            if self._is_stale_write():
                return
            if key not in self._pending and key not in self._committed:
                raise KeyError(f"Key '{key}' not found in state.")

            if key in self._committed:
                # Mark for deletion from committed state at commit time
                self._pending[key] = _DeleteSentinel
            elif key in self._pending:
                # Only exists in pending, safe to just remove
                del self._pending[key]

    def clear(self) -> None:
        """Clear both committed and pending state."""
        with self._lock:
            if self._is_stale_write():
                return
            self._committed.clear()
            self._pending.clear()

    def commit(self) -> None:
        """Commit pending changes to the committed state.

        Called by the Runner at superstep boundaries after successful execution.
        """
        with self._lock:
            if self._is_stale_write():
                return
            for key, value in self._pending.items():
                if value is _DeleteSentinel:
                    self._committed.pop(key, None)
                else:
                    self._committed[key] = value
            self._pending.clear()

    def discard(self) -> None:
        """Discard all pending changes without committing."""
        with self._lock:
            if self._is_stale_write():
                return
            self._pending.clear()

    def export_state(self) -> dict[str, Any]:
        """Export a deepcopy of the committed state.

        Note:
            Does not include pending changes. Values must support :func:`copy.deepcopy`.
        """
        return copy.deepcopy(self._committed)

    def import_state(self, state: dict[str, Any]) -> None:
        """Import state from a serialized dictionary.

        Merges a deepcopy into committed state. Does not affect pending changes.
        Values must support :func:`copy.deepcopy`.
        """
        state = copy.deepcopy(state)
        with self._lock:
            if self._is_stale_write():
                return
            self._committed.update(state)


class _DeleteSentinelType:
    """Sentinel type to mark keys for deletion in pending state."""

    pass


_DeleteSentinel = _DeleteSentinelType()
