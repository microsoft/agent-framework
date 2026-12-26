# Copyright (c) Microsoft. All rights reserved.

"""Caller-scoped session ids for agents hosted with ``A2AExecutor``."""

from __future__ import annotations

import hashlib
import json

from a2a.server.context import ServerCallContext

_MISSING_USER_NAME_MESSAGE = "A2AExecutor requires a user name for authenticated callers."


# Duplicates ``agent_framework_hosting.scoped_session_key`` so this package does not depend on agent-framework-hosting.
def scoped_session_key(owner: str, session_id: str) -> str:
    """Return a store key that binds a session id to the principal that owns it.

    The key is the SHA-256 hex digest of the framed ``[owner, session_id]`` pair, so it fits store-name limits and
    does not hold either value in plain text. It is not a secret: predictable values can be recovered by guessing.

    Raises:
        ValueError: If ``owner`` or ``session_id`` is empty.
    """
    if not owner:
        raise ValueError("owner must be a non-empty string.")
    if not session_id:
        raise ValueError("session_id must be a non-empty string.")
    identity = json.dumps([owner, session_id], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def caller_session_id(call_context: ServerCallContext, context_id: str) -> str:
    """Return the session id that stores the history of ``context_id`` for the caller of ``call_context``.

    An A2A ``contextId`` is a conversation lookup identifier chosen by the client, not proof of ownership. For an
    authenticated caller, the id is scoped by the caller's tenant and user name, the identity the A2A task stores use,
    so another caller who sends the same ``contextId`` resolves to a different session. An unauthenticated caller is
    scoped to a separate, tenant-specific namespace, so a client-supplied ``contextId`` cannot address an authenticated
    caller's session. Unauthenticated callers in the same tenant share that namespace.

    Raises:
        PermissionError: If the caller is authenticated but has no user name, so the session cannot be scoped.
    """
    user = call_context.user
    if not user.is_authenticated:
        owner = json.dumps({"anonymous": call_context.tenant}, ensure_ascii=False, separators=(",", ":"))
        return scoped_session_key(owner, context_id)
    if not user.user_name:
        raise PermissionError(_MISSING_USER_NAME_MESSAGE)
    owner = json.dumps([call_context.tenant, user.user_name], ensure_ascii=False, separators=(",", ":"))
    return scoped_session_key(owner, context_id)
