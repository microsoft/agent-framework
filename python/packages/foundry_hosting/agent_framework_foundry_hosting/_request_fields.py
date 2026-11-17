# Copyright (c) Microsoft. All rights reserved.

"""Define the request fields accepted by the default agent input parsers."""

from __future__ import annotations

from typing import Final

# Host-owned identity, storage, and continuation fields. Parser run options and agent defaults cannot set them.
_HOST_CONTROLLED_FIELDS: Final[frozenset[str]] = frozenset({
    "agent",
    "agent_reference",
    "agent_session_id",
    "background",
    "call_id",
    "continuation_token",
    "conversation",
    "conversation_id",
    "extra_body",
    "input",
    "previous_response_id",
    "response_id",
    "service_session_id",
    "session_id",
    "store",
    "stream",
    "user",
    "user_id",
})

RESPONSES_ALLOWED_REQUEST_FIELDS: Final[frozenset[str]] = _HOST_CONTROLLED_FIELDS | {
    "metadata",
    "model",
    "stream_options",
}
"""Responses request fields that the default ``ResponsesHostServer`` parser accepts without applying ``extra_fields``.

Top-level fields and keys nested in ``extra_body`` outside this set are reported by the ``extra_fields`` policy.
Fields with a ``None`` value are not reported. The Responses SDK still validates the request schema and field values.
This set does not apply when ``parse_input`` is supplied or to workflow hosts.
"""

INVOCATIONS_ALLOWED_REQUEST_FIELDS: Final[frozenset[str]] = frozenset({"background", "messages", "stream"})
"""JSON body fields that the default ``InvocationsHostServer`` parser accepts without applying ``extra_fields``.

Other top-level fields are reported by the ``extra_fields`` policy. The default parser still validates values:
``messages`` is required, ``stream`` and ``background`` must be booleans, and ``background=true`` is rejected.
This set does not apply when ``parse_input`` is supplied or to workflow hosts.
"""
