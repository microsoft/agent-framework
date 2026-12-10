# Copyright (c) Microsoft. All rights reserved.

"""Approval state that both agent hosts keep in the native agent session.

The agent records each pending approval request in its ``AgentSession``. A host adds two private values:
an occurrence ID on each pending request that it issued to a caller, and a map from each caller-facing
request ID to that request and occurrence. A caller-facing ID therefore names one issued occurrence. It
cannot bind to a later request that reuses the same native ID.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping, Sequence
from copy import copy
from typing import cast

from agent_framework import AgentSession, Content
from agent_framework._tools import (
    _bind_approval_response_to_pending_request,  # pyright: ignore[reportPrivateUsage]
    _load_collected_approval_response_ids,  # pyright: ignore[reportPrivateUsage]
    _load_pending_approval_ids,  # pyright: ignore[reportPrivateUsage]
    _load_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
    _load_queued_approval_ids,  # pyright: ignore[reportPrivateUsage]
    _store_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
)

from ._shared import (
    _InvalidContinuationError,  # pyright: ignore[reportPrivateUsage]
    _InvalidTurnError,  # pyright: ignore[reportPrivateUsage]
)

# Private property of a pending approval request: the occurrence that a host issued to the caller.
_NATIVE_APPROVAL_OCCURRENCE_KEY = "_foundry_approval_occurrence"
# Private session state: caller-facing approval ID -> issued native request and occurrence.
_NATIVE_APPROVAL_ALIASES_KEY = "_foundry_approval_aliases"


class _ApprovalOutputError(ValueError):
    """The approval requests that an agent emitted do not match its pending state. The message is host-authored."""


def _issued_approval_occurrences(session: AgentSession) -> dict[str, str]:
    """Return the issued, still-unanswered native approvals keyed by request ID with their occurrence IDs."""
    pending_requests = _load_pending_approval_requests(session)
    collected = _load_collected_approval_response_ids(session)
    issued: dict[str, str] = {}
    for request_id in _load_pending_approval_ids(session):
        pending_request = pending_requests.get(request_id)
        occurrence_id = (
            None
            if pending_request is None
            else pending_request.additional_properties.get(_NATIVE_APPROVAL_OCCURRENCE_KEY)
        )
        if request_id not in collected and isinstance(occurrence_id, str) and occurrence_id:
            issued[request_id] = occurrence_id
    return issued


def _approval_aliases(session: AgentSession) -> dict[str, dict[str, str]] | None:
    """Return the issued caller-facing approval IDs whose native approval request is still pending.

    Aliases for an earlier occurrence of a still-pending request are kept so a stale reply is reported as
    stale; aliases are dropped once their request is no longer pending. ``None`` means the session predates
    alias recording, so only the in-handler check can validate replies.
    """
    raw_aliases = session.state.get(_NATIVE_APPROVAL_ALIASES_KEY)
    if not isinstance(raw_aliases, Mapping):
        return None
    pending_ids = _load_pending_approval_ids(session)
    aliases: dict[str, dict[str, str]] = {}
    for wire_id, raw_alias in cast(Mapping[object, object], raw_aliases).items():
        if not isinstance(wire_id, str) or not isinstance(raw_alias, Mapping):
            continue
        alias = cast(Mapping[object, object], raw_alias)
        request_id = alias.get("request_id")
        occurrence_id = alias.get("occurrence_id")
        if isinstance(request_id, str) and isinstance(occurrence_id, str) and request_id in pending_ids:
            aliases[wire_id] = {"request_id": request_id, "occurrence_id": occurrence_id}
    return aliases


def _store_approval_aliases(session: AgentSession, aliases: Mapping[str, Mapping[str, str]]) -> None:
    session.state[_NATIVE_APPROVAL_ALIASES_KEY] = {wire_id: dict(alias) for wire_id, alias in aliases.items()}


def _record_emitted_approvals(session: AgentSession, emitted: Sequence[Content]) -> list[tuple[Content, str]]:
    """Check the approval requests that an agent emitted against its native pending state.

    Every emitted request must equal the pending snapshot that the agent recorded in the session, and the
    agent must emit every pending request that no middleware queued. A request that passes gets an occurrence
    ID on its pending snapshot. Returns the snapshot and the occurrence ID of each emitted request, in order.

    Raises:
        _ApprovalOutputError: If the agent's output does not match its pending state.
    """
    pending = _load_pending_approval_requests(session)
    pending_ids = _load_pending_approval_ids(session)
    eligible_ids = pending_ids - _load_queued_approval_ids(session)
    emitted_ids = [request.id for request in emitted]
    if len(set(emitted_ids)) != len(emitted_ids):
        raise _ApprovalOutputError("The agent emitted duplicate approval requests.")
    recorded_requests: list[tuple[Content, str]] = []
    assigned_occurrence = False
    for request in emitted:
        if request.id in pending_ids and request.id not in eligible_ids:
            raise _ApprovalOutputError("The agent emitted an approval request that is not currently pending.")
        recorded = pending.get(request.id) if request.id in pending_ids else None
        comparable = Content.from_dict(recorded.to_dict()) if recorded is not None else None
        compared = Content.from_dict(request.to_dict())
        if comparable is not None:
            comparable.additional_properties.pop(_NATIVE_APPROVAL_OCCURRENCE_KEY, None)
        compared.additional_properties.pop(_NATIVE_APPROVAL_OCCURRENCE_KEY, None)
        if (
            request.id is None
            or recorded is None
            or recorded.function_call is None
            or comparable is None
            or comparable.to_dict() != compared.to_dict()
        ):
            raise _ApprovalOutputError(
                "The agent emitted an approval request without matching native pending state. "
                "Use native agent/session approval handling before the run completes."
            )
        occurrence_id = recorded.additional_properties.get(_NATIVE_APPROVAL_OCCURRENCE_KEY)
        if not isinstance(occurrence_id, str) or not occurrence_id:
            occurrence_id = secrets.token_hex(16)
            recorded.additional_properties[_NATIVE_APPROVAL_OCCURRENCE_KEY] = occurrence_id
            assigned_occurrence = True
        recorded_requests.append((recorded, occurrence_id))

    if any(
        (recorded := pending.get(request_id)) is None
        or not isinstance(recorded.additional_properties.get(_NATIVE_APPROVAL_OCCURRENCE_KEY), str)
        or not recorded.additional_properties.get(_NATIVE_APPROVAL_OCCURRENCE_KEY)
        for request_id in eligible_ids
    ):
        raise _ApprovalOutputError("The agent must emit every unqueued pending approval request in the batch.")
    if assigned_occurrence:
        _store_pending_approval_requests(session, list(pending.values()))
    return recorded_requests


def issue_approval_requests(session: AgentSession, emitted: Sequence[Content]) -> list[Content]:
    """Give each approval request that the agent emitted a new caller-facing ID, and record it in the session.

    Returns one copy of each request for the caller: its ``id`` is the caller-facing ID, and it carries no
    private host property.

    Raises:
        _ApprovalOutputError: If the agent's output does not match its pending state.
    """
    recorded_requests = _record_emitted_approvals(session, emitted)
    aliases = _approval_aliases(session) or {}
    issued: list[Content] = []
    for recorded, occurrence_id in recorded_requests:
        request_id = f"apr_{secrets.token_hex(16)}"
        aliases[request_id] = {"request_id": cast(str, recorded.id), "occurrence_id": occurrence_id}
        issued.append(_caller_copy(recorded, request_id))
    _store_approval_aliases(session, aliases)
    return issued


def _caller_copy(recorded: Content, request_id: str) -> Content:
    """Copy a pending approval request for the caller, with its caller-facing ID and no private host property."""
    projection = copy(recorded)
    projection.id = request_id
    projection.additional_properties = {
        key: value for key, value in recorded.additional_properties.items() if key != _NATIVE_APPROVAL_OCCURRENCE_KEY
    }
    return projection


def unanswered_approval_requests(session: AgentSession) -> list[Content]:
    """Return a caller copy of each issued approval request that still waits for a decision.

    Each copy carries the caller-facing ID that was issued last for it. A turn that leaves approvals pending,
    and emits no new approval request, sends these again so that the caller sees what the agent waits for.
    """
    aliases = _approval_aliases(session) or {}
    issued = _issued_approval_occurrences(session)
    pending = _load_pending_approval_requests(session)
    request_ids: dict[str, str] = {}
    for request_id, alias in aliases.items():
        if issued.get(alias["request_id"]) == alias["occurrence_id"]:
            # A later entry for the same request replaces an earlier one.
            request_ids[alias["request_id"]] = request_id
    return [
        _caller_copy(request, request_ids[native_id])
        for native_id, request in pending.items()
        if native_id in request_ids
    ]


def bind_approval_replies(session: AgentSession, replies: Sequence[Content]) -> list[Content]:
    """Check a batch of approval replies against the issued requests, and return the decisions for the agent.

    Only the ``id`` and the ``approved`` decision of a reply are read. The function call comes from the pending
    request in the session, so a caller cannot change the call that it approves. The check changes no state.

    Raises:
        InvalidHostedRequest: If a reply names no issued pending request, names an earlier occurrence, has no
            boolean decision, or if the batch is not exactly the batch that was issued.
    """
    aliases = _approval_aliases(session) or {}
    issued = _issued_approval_occurrences(session)
    pending = _load_pending_approval_requests(session)
    decisions: dict[str, Content] = {}
    for reply in replies:
        alias = aliases.get(reply.id) if isinstance(reply.id, str) else None
        request = pending.get(alias["request_id"]) if alias is not None else None
        if alias is None or request is None or issued.get(alias["request_id"]) != alias["occurrence_id"]:
            raise _InvalidContinuationError("An approval reply does not match a pending approval request.")
        if alias["request_id"] in decisions:
            raise _InvalidContinuationError("Duplicate approval replies are not allowed.")
        if type(reply.approved) is not bool:
            raise _InvalidTurnError("An approval reply requires a boolean decision.")
        decision = Content(
            "function_approval_response",
            id=alias["request_id"],
            approved=reply.approved,
            function_call=request.function_call,
        )
        bound = _bind_approval_response_to_pending_request(decision, session, consume=False)
        if bound is None:
            raise _InvalidContinuationError("An approval reply does not match a pending approval request.")
        decision.function_call = bound.function_call
        decisions[alias["request_id"]] = decision
    if set(decisions) != set(issued):
        raise _InvalidContinuationError("Answer exactly the complete pending approval request batch that was issued.")
    return list(decisions.values())


def prune_approval_aliases(session: AgentSession) -> None:
    """Drop the caller-facing IDs of requests that are no longer pending."""
    aliases = _approval_aliases(session)
    if aliases is not None:
        _store_approval_aliases(session, aliases)
