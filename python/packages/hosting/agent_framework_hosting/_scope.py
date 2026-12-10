# Copyright (c) Microsoft. All rights reserved.

"""Owner-scoped session keys for app-owned hosting routes."""

from __future__ import annotations

import hashlib
import json


def scoped_session_key(owner: str, session_id: str) -> str:
    """Return a store key that binds a session id to the principal that owns it.

    Caller-facing session ids (``previous_response_id``, A2A ``context_id``, an
    MCP tool argument) are bearer values: anyone who has the id can continue the
    session. Use this key for every read and write of an owned session, so the
    same id under another owner resolves to a different session.

    The key is the SHA-256 hex digest of the framed ``[owner, session_id]``
    pair, so it fits store-name limits and does not hold either value in plain
    text. It is not a secret: predictable values can be recovered by guessing.
    Use scoped keys on every route that shares a store, because a route that
    accepts raw ids could otherwise address a scoped session by its key.
    Sessions that were stored under raw keys are not reachable through scoped
    keys.

    Args:
        owner: Authenticated principal that owns the session, such as a user or
            tenant id. The app derives it from its own authentication, never from
            caller-supplied request fields.
        session_id: Caller-facing session id.

    Returns:
        A 64-character hexadecimal store key.

    Raises:
        ValueError: If ``owner`` or ``session_id`` is empty.
    """
    if not owner:
        raise ValueError("owner must be a non-empty string.")
    if not session_id:
        raise ValueError("session_id must be a non-empty string.")
    identity = json.dumps([owner, session_id], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()
