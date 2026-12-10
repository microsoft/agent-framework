# Copyright (c) Microsoft. All rights reserved.

"""Define the request fields accepted by the default agent input parsers."""

from __future__ import annotations

from typing import Final

RESPONSES_ALLOWED_REQUEST_FIELDS: Final[frozenset[str]] = frozenset({
    "agent_reference",
    "agent_session_id",
    "background",
    "conversation",
    "input",
    "metadata",
    "model",
    "previous_response_id",
    "store",
    "stream",
})
"""Responses request fields that the default ``ResponsesHostServer`` parser accepts without applying ``extra_fields``.

Top-level fields outside this set, including a literal ``extra_body``, are reported by the ``extra_fields`` policy.
Fields with a ``None`` value are not reported. The Responses SDK still validates the request schema and field values.
This set does not apply when ``parse_input`` is supplied or to workflow hosts.
"""

INVOCATIONS_ALLOWED_REQUEST_FIELDS: Final[frozenset[str]] = frozenset({
    "background",
    "messages",
    "responses",
    "stream",
})
"""JSON body fields that the default ``InvocationsHostServer`` parser accepts without applying ``extra_fields``.

Other top-level fields are reported by the ``extra_fields`` policy. The default parser still validates values:
exactly one of ``messages`` and ``responses`` is required, ``responses`` maps pending request IDs to approval
decisions, ``stream`` and ``background`` must be booleans, and ``background=true`` is rejected.
This set does not apply when ``parse_input`` is supplied or to workflow hosts.
"""
