# Copyright (c) Microsoft. All rights reserved.

"""Host session-owned agents through the Responses protocol."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import secrets
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Generator,
    Mapping,
    MutableMapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, AsyncExitStack, aclosing, suppress
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, cast

from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    ChatOptions,
    Content,
    ContextProvider,
    FinishReason,
    HistoryProvider,
    InMemoryHistoryProvider,
    Message,
    RawAgent,
    ResponseStream,
    SessionStore,
    SupportsAgentRun,
    normalize_messages,
)
from agent_framework._tools import (
    _load_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
)
from agent_framework.exceptions import AgentFrameworkException
from agent_framework.observability import OBSERVABILITY_SETTINGS
from agent_framework.security import LabeledMessage
from agent_framework_foundry_hosting._agents_shared import (
    AgentSessionStoreProvider,
    AgentSource,
    ExtraFieldsPolicy,
    ParsedHostedAgentRequest,
    _approval_aliases,  # pyright: ignore[reportPrivateUsage]
    _ApprovalOutputError,  # pyright: ignore[reportPrivateUsage]
    _issued_approval_occurrences,  # pyright: ignore[reportPrivateUsage]
    _record_emitted_approvals,  # pyright: ignore[reportPrivateUsage]
    _store_approval_aliases,  # pyright: ignore[reportPrivateUsage]
    apply_extra_fields_policy,
    is_agent,
    parse_agent_turn,
    resolve_agent,
    validate_agent_source,
    validate_extra_fields_policy,
)
from agent_framework_foundry_hosting._consent import (
    consent_url_from_error,
    is_allowed_oauth_consent_link,
    normalize_allowed_oauth_consent_origins,
    normalize_oauth_consent_origin,
)
from agent_framework_foundry_hosting._shared import (
    DEFAULT_ALLOWED_URI_SCHEMES,
    FoundryRequestScope,
    InvalidHostedRequest,
    StoreProvider,
    _filter_input_uri_schemes,  # pyright: ignore[reportPrivateUsage]
    _InputParserFailure,  # pyright: ignore[reportPrivateUsage]
    _ParserContractError,  # pyright: ignore[reportPrivateUsage]
    _RunningTurns,  # pyright: ignore[reportPrivateUsage]
    _ShutdownChain,  # pyright: ignore[reportPrivateUsage]
    mark_foundry_hosting_used,
)
from azure.ai.agentserver.core import create_error_response, get_request_context
from azure.ai.agentserver.responses import (
    FoundryResourceNotFoundError,
    ResponseContext,
    ResponseProviderProtocol,
    ResponsesServerOptions,
)
from azure.ai.agentserver.responses._id_generator import IdGenerator
from azure.ai.agentserver.responses.aio import ResponseEventStream
from azure.ai.agentserver.responses.hosting import ResponsesAgentServerHost
from azure.ai.agentserver.responses.models import (
    CreateResponse,
    Item,
    OAuthConsentRequestOutputItem,
    OutputItem,
    ResponseStreamEvent,
)
from azure.ai.agentserver.responses.streaming._checkpoint import ResponseCheckpointEvent
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from ._request import ResponsesRequest, build_response_server_options, response_extra_fields
from ._responses_shared import (
    _APPROVAL_DECISIONS_KEY,  # pyright: ignore[reportPrivateUsage]
    _CONVERSATION_LOCKED_CODE,  # pyright: ignore[reportPrivateUsage]
    _HOSTED_CONVERSATION_CLAIM_KEY,  # pyright: ignore[reportPrivateUsage]
    _HOSTED_CONVERSATION_COMMITTED_KEY,  # pyright: ignore[reportPrivateUsage]
    _HOSTED_PROVIDER_OUTPUT_COUNT_KEY,  # pyright: ignore[reportPrivateUsage]
    _HOSTED_PROVIDER_STATE_KEY,  # pyright: ignore[reportPrivateUsage]
    _HOSTED_PROVIDER_USAGE_KEY,  # pyright: ignore[reportPrivateUsage]
    _HOSTED_SERVICE_CHILD_KEY,  # pyright: ignore[reportPrivateUsage]
    _HOSTED_SOURCE_CONVERSATION_KEY,  # pyright: ignore[reportPrivateUsage]
    _MAX_APPROVAL_DECISIONS,  # pyright: ignore[reportPrivateUsage]
    _PUBLIC_STREAM_FAILURE_MESSAGE,  # pyright: ignore[reportPrivateUsage]
    _agent_response_updates,  # pyright: ignore[reportPrivateUsage]
    _await_before_signal,  # pyright: ignore[reportPrivateUsage]
    _busy_conversation_rejection,  # pyright: ignore[reportPrivateUsage]
    _check_input_file_size,  # pyright: ignore[reportPrivateUsage]
    _conversation_key_from_request,  # pyright: ignore[reportPrivateUsage]
    _conversation_locked_events,  # pyright: ignore[reportPrivateUsage]
    _conversation_locked_response,  # pyright: ignore[reportPrivateUsage]
    _conversation_turn_key,  # pyright: ignore[reportPrivateUsage]
    _ConversationLockedFailure,  # pyright: ignore[reportPrivateUsage]
    _create_response_event_stream,  # pyright: ignore[reportPrivateUsage]
    _encode_native_approval_id,  # pyright: ignore[reportPrivateUsage]
    _has_token_usage,  # pyright: ignore[reportPrivateUsage]
    _hosted_internal_metadata,  # pyright: ignore[reportPrivateUsage]
    _InvalidPromptFailure,  # pyright: ignore[reportPrivateUsage]
    _items_to_messages,  # pyright: ignore[reportPrivateUsage]
    _log_response_failure,  # pyright: ignore[reportPrivateUsage]
    _mcp_approval_request_id,  # pyright: ignore[reportPrivateUsage]
    _native_approval_id,  # pyright: ignore[reportPrivateUsage]
    _output_items_to_messages,  # pyright: ignore[reportPrivateUsage]
    _OutputItemTracker,  # pyright: ignore[reportPrivateUsage]
    _PublicResponseFailure,  # pyright: ignore[reportPrivateUsage]
    _reject_busy_conversation,  # pyright: ignore[reportPrivateUsage]
    _set_agent_session,  # pyright: ignore[reportPrivateUsage]
    _SignalledIterator,  # pyright: ignore[reportPrivateUsage]
)

logger = logging.getLogger(__name__)


class _ConversationTurnReservation:
    def __init__(self, release: Callable[[], None]) -> None:
        self._release = release
        self._handler_claimed = False
        self._handler_finished = False
        self._response_finished = False
        self._released = False

    def claim(self) -> None:
        self._handler_claimed = True

    def handler_finished(self) -> None:
        self._handler_finished = True
        self._release_if_finished()

    def response_finished(self) -> None:
        self._response_finished = True
        self._release_if_finished()

    def _release_if_finished(self) -> None:
        if self._released:
            return
        if self._response_finished and (not self._handler_claimed or self._handler_finished):
            self._released = True
            self._release()


class _ResponseWithFinalizer(Response):
    def __init__(self, response: Response, finalize: Callable[[], None]) -> None:
        super().__init__(content=b"", status_code=response.status_code)
        self.raw_headers = response.raw_headers
        self.background = response.background
        self._response = response
        self._finalize = finalize

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self._response(scope, receive, send)
        finally:
            self._finalize()


_HOSTED_RESPONSES_HISTORY_SOURCE_ID = "_foundry_responses_history"
_HOSTED_PARSED_INPUTS_KEY = "_foundry_parsed_responses_inputs"
_HOSTED_REJECTED_HISTORY_IDS_KEY = "_foundry_rejected_responses_history_ids"
_HOSTED_HISTORY_BOUNDARY_KEY = "_foundry_responses_history_boundary"
_NATIVE_APPROVAL_CONTENT_TYPES = frozenset({"function_approval_request", "function_approval_response"})
_PENDING_APPROVAL_DECISIONS_KEY = "_foundry_pending_approval_decisions"
# The AgentServer protocol classifies every error response; a rejected request is the caller's error.
_ERROR_SOURCE_HEADER = "x-platform-error-source"
# Besides user messages, default input may only answer an approval request this host issued. Approval
# controls are bound to native pending state. A tool result from the caller (a Responses call output) is
# not default input: the host cannot tell a call that the caller must run from a call that the host runs
# and that an earlier turn left without a result. Item references are rejected because they resolve to
# arbitrary stored items.
_DEFAULT_INPUT_ITEM_TYPES = frozenset({"mcp_approval_request", "mcp_approval_response"})
# Requests that the caller answers with a decision or a sign-in, not with a tool result.
_NON_RESULT_REQUEST_CONTENT_TYPES = _NATIVE_APPROVAL_CONTENT_TYPES | {"oauth_consent_request"}
_CALLER_RUN_TOOL_WITHOUT_PARSER_MESSAGE = (
    "The agent asked the caller to run a tool, but this host accepts a tool result from the caller only "
    "with parse_input. Supply parse_input to ResponsesHostServer to host tools that the caller runs."
)
_MAX_DEFERRED_APPROVAL_UPDATES = 4096
_MAX_DEFERRED_APPROVAL_BYTES = 4 * 1024 * 1024

_HistorySource = Literal["host_managed", "agent_managed", "inference_service"]


def _is_hosted_responses_history_sentinel(provider: ContextProvider) -> bool:
    """Return whether ``provider`` is the host's transient history buffer."""
    return (
        isinstance(provider, InMemoryHistoryProvider)
        and provider.source_id == _HOSTED_RESPONSES_HISTORY_SOURCE_ID
        and provider.load_messages
        and provider.store_inputs
        and not provider.store_context_messages
        and provider.store_outputs
    )


@dataclass(frozen=True)
class _AgentConfiguration:
    agent_server_history: bool
    client_stores_by_default: bool
    hosted_history: bool


@dataclass(frozen=True)
class _PreparedApprovalTurn:
    session: AgentSession
    session_store: SessionStore
    input: tuple[list[Message], Sequence[Item], list[Message] | None]
    # Candidate decision records for the replies in this turn.
    decisions: tuple[dict[str, Any], ...] = ()


def _validate_agent_configuration(
    agent: SupportsAgentRun,
    history_source: _HistorySource,
    options: ResponsesServerOptions | None,
    *,
    background_source: Literal["host_managed", "inference_service"] = "host_managed",
) -> _AgentConfiguration:
    background_recovery = bool(options and options.resilient_background)
    if background_recovery and background_source != "inference_service":
        raise RuntimeError(
            "background_recovery=True requires background_source='inference_service' for regular agents. "
            "Use ResponsesWorkflowHostServer for checkpoint-based workflow recovery."
        )
    if background_source == "inference_service" and (
        not isinstance(agent, RawAgent) or getattr(cast(Any, agent).client, "STORES_BY_DEFAULT", None) is not True
    ):
        raise RuntimeError("Provider background requires a RawAgent with a storing, resumable Responses client.")
    if background_source == "host_managed" and isinstance(agent, RawAgent) and agent.default_options.get("background"):
        raise RuntimeError(
            "background_source='host_managed' runs background work in the Responses host and does not support "
            "provider background; remove `background=True` from the agent's default_options."
        )
    if isinstance(agent, RawAgent):
        identity_defaults = ("session_id", "agent_session_id", "user_id", "call_id", "service_session_id")
        if conflicting := [name for name in identity_defaults if agent.default_options.get(name) is not None]:
            raise RuntimeError(f"Model defaults cannot supply Foundry platform identity: {', '.join(conflicting)}.")

    uses_agent_server_history = history_source == "host_managed"
    client_stores_by_default = False
    if history_source != "agent_managed":
        if not isinstance(agent, RawAgent):
            raise RuntimeError(
                "history_source='host_managed' and 'inference_service' require a RawAgent so hosting can enforce "
                "downstream storage. Use history_source='agent_managed' for a custom SupportsAgentRun implementation "
                "on stored requests."
            )

        stores_by_default = getattr(cast(Any, agent).client, "STORES_BY_DEFAULT", None)
        if not isinstance(stores_by_default, bool):
            raise RuntimeError(
                "history_source='host_managed' or 'inference_service' requires the chat client to declare "
                "STORES_BY_DEFAULT so hosting can enforce downstream storage behavior."
            )
        client_stores_by_default = stores_by_default

        if history_source == "inference_service" and not stores_by_default:
            raise RuntimeError(
                "history_source='inference_service' requires a storing client that declares STORES_BY_DEFAULT=True."
            )

        service_continuation_options = [
            name
            for name in ("conversation_id", "previous_response_id", "conversation", "continuation_token", "response_id")
            if agent.default_options.get(name) is not None
        ]
        if service_continuation_options:
            raise RuntimeError(
                f"history_source='host_managed' or 'inference_service' cannot use developer defaults for downstream "
                f"continuation: {', '.join(service_continuation_options)}. "
                "Use history_source='agent_managed' to retain developer-controlled continuation."
            )

        if history_source in ("host_managed", "inference_service"):
            for provider in agent.context_providers:
                if isinstance(provider, HistoryProvider) and provider.load_messages:
                    if history_source == "host_managed" and _is_hosted_responses_history_sentinel(provider):
                        continue
                    raise RuntimeError(
                        "The selected history_source conflicts with a load-enabled HistoryProvider. "
                        "Remove that provider or select history_source='agent_managed'."
                    )
        if history_source == "host_managed" and not stores_by_default and agent.default_options.get("store") is True:
            raise RuntimeError(
                "The chat client does not store by default, but the agent sets a downstream store option. "
                "Remove that developer-owned default rather than letting hosting change it."
            )

    return _AgentConfiguration(
        agent_server_history=uses_agent_server_history,
        client_stores_by_default=client_stores_by_default,
        hosted_history=uses_agent_server_history,
    )


def _initialize_agent_history(agent: SupportsAgentRun, configuration: _AgentConfiguration) -> None:
    if not configuration.hosted_history or not isinstance(agent, RawAgent):
        return
    if not any(
        _is_hosted_responses_history_sentinel(provider)
        for provider in cast(Sequence[ContextProvider], agent.context_providers)
    ):
        agent.context_providers.append(InMemoryHistoryProvider(source_id=_HOSTED_RESPONSES_HISTORY_SOURCE_ID))


def _record_parsed_input_history(
    input_items: Sequence[OutputItem], response_id: str, messages: Sequence[Message], state: MutableMapping[str, Any]
) -> None:
    """Associate parsed messages with the IDs of this turn's persisted input items."""
    if not input_items:
        if messages:
            raise _PublicResponseFailure(
                ValueError(
                    "Host-managed history cannot retain parsed messages without a stored Responses input item. "
                    "Supply an input item or use history_source='agent_managed'."
                )
            )
        return

    raw_history = cast(Mapping[str, Any], state.get(_HOSTED_PARSED_INPUTS_KEY, {}))
    if not isinstance(raw_history, Mapping) or any(not isinstance(key, str) for key in raw_history):
        raise _PublicResponseFailure(ValueError("Stored parsed Responses history state is invalid."))
    parsed_history = dict(raw_history)
    group_id = secrets.token_urlsafe(18)
    serialized_messages: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, LabeledMessage):
            payload = message.to_dict()
            content_indices: list[int] = []
            if isinstance(payload["content"], list):
                content = list(cast(list[Any], payload["content"]))
                for index, item in enumerate(content):
                    if isinstance(item, Content):
                        content[index] = item.to_dict()
                        content_indices.append(index)
                payload["content"] = content
            base = Message.to_dict(message)
            serialized_messages.append({
                "_hosted_labeled_message": payload,
                "_hosted_labeled_content_indices": content_indices,
                "_hosted_message_contents": base["contents"],
                "_hosted_message_properties": {
                    key: base[key] for key in ("author_name", "message_id", "additional_properties") if key in base
                },
            })
        else:
            serialized_messages.append(message.to_dict())
    for index, input_item in enumerate(input_items):
        item_id = input_item.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise _PublicResponseFailure(ValueError("A persisted Responses input item has no item ID."))
        marker: dict[str, Any] = {
            "group_id": group_id,
            "response_id": response_id,
            "index": index,
            "count": len(input_items),
        }
        if index == 0:
            marker["messages"] = serialized_messages
        parsed_history[item_id] = marker
    state[_HOSTED_PARSED_INPUTS_KEY] = parsed_history


async def _load_persisted_response_input_items(
    context: ResponseContext, current_input_item_count: int
) -> list[OutputItem]:
    """Read the exact item IDs already assigned to this response by AgentServer."""
    provider = context._provider  # pyright: ignore[reportPrivateUsage]
    if provider is None:
        raise _PublicResponseFailure(ValueError("Parsed host-managed history requires a response storage provider."))

    items: list[OutputItem] = []
    after: str | None = None
    while True:
        page = await provider.get_input_items(
            context.response_id,
            limit=100,
            ascending=True,
            after=after,
            context=context.platform_context,
        )
        items.extend(page)
        if len(page) < 100:
            if len(items) < current_input_item_count:
                raise _PublicResponseFailure(ValueError("Stored Responses input items are incomplete."))
            return items[-current_input_item_count:] if current_input_item_count else []
        next_after = page[-1].get("id")
        if not isinstance(next_after, str) or not next_after or next_after == after:
            raise _PublicResponseFailure(ValueError("Stored Responses input-item pagination is invalid."))
        after = next_after


def _rejected_history_ids(state: Mapping[str, Any]) -> set[str]:
    raw_rejected: object = state.get(_HOSTED_REJECTED_HISTORY_IDS_KEY, [])
    if not isinstance(raw_rejected, list) or any(
        not isinstance(item_id, str) for item_id in cast(list[object], raw_rejected)
    ):
        raise _PublicResponseFailure(ValueError("Stored rejected Responses history state is invalid."))
    return set(cast(list[str], raw_rejected))


async def _exclude_uncommitted_history(
    context: ResponseContext,
    history: Sequence[OutputItem],
    *,
    session: AgentSession | None,
    current_input_count: int,
    stored: bool,
) -> tuple[Sequence[OutputItem], set[str] | None, str | None]:
    """Keep failed turns out of continuation history without shrinking its history limit.

    A named response stores only its own items, not the whole conversation. Its last item
    marks the committed prefix. A saved boundary preserves that prefix for empty turns.
    """
    state = session.state if session is not None else {}
    rejected_ids = _rejected_history_ids(state)
    if not isinstance(context.conversation_id, str):
        if not rejected_ids:
            return history, None, None
        previous_id = context.request.get("previous_response_id") if context.request else None
        provider = context._provider  # pyright: ignore[reportPrivateUsage]
        if not isinstance(previous_id, str) or provider is None:
            raise _PublicResponseFailure(ValueError("Filtered Responses history requires a response storage provider."))
        prior_ids = await provider.get_history_item_ids(previous_id, None, -1, context=context.platform_context)
        accepted_ids = [item_id for item_id in prior_ids if item_id not in rejected_ids]
        visible_ids = accepted_ids[-len(history) :] if history else []
        visible_items = await provider.get_items(visible_ids, context=context.platform_context)
        return [item for item in visible_items if item is not None], None, None
    committed_id = state.get(_HOSTED_CONVERSATION_COMMITTED_KEY)
    if committed_id is None and not history:
        return history, None, None
    if committed_id is not None and (not isinstance(committed_id, str) or not committed_id):
        raise _PublicResponseFailure(ValueError("Stored Responses conversation head is invalid."))
    boundary = state.get(_HOSTED_HISTORY_BOUNDARY_KEY)
    if boundary is not None and (not isinstance(boundary, str) or not boundary):
        raise _PublicResponseFailure(ValueError("Stored Responses history boundary is invalid."))
    provider = context._provider  # pyright: ignore[reportPrivateUsage]
    if provider is None:
        raise _PublicResponseFailure(ValueError("Conversation history requires a response storage provider."))

    current_items = (
        await _load_persisted_response_input_items(context, current_input_count)
        if stored and current_input_count
        else []
    )
    current_ids = [item_id for item in current_items if isinstance(item_id := item.get("id"), str)]
    if committed_id is None:
        conversation_ids = await provider.get_history_item_ids(
            None, context.conversation_id, -1, context=context.platform_context
        )
        boundary_index = -1
    else:
        committed_ids, conversation_ids = await asyncio.gather(
            provider.get_history_item_ids(committed_id, None, -1, context=context.platform_context),
            provider.get_history_item_ids(None, context.conversation_id, -1, context=context.platform_context),
        )
        committed_id_set = set(committed_ids)
        boundary_index = next(
            (
                index
                for index in range(len(conversation_ids) - 1, -1, -1)
                if conversation_ids[index] in committed_id_set or conversation_ids[index] == boundary
            ),
            -1,
        )
        if boundary_index == -1 and (committed_ids or boundary is not None):
            raise _PublicResponseFailure(ValueError("Cannot determine the committed Responses history boundary."))
    rejected_ids.update(set(conversation_ids[boundary_index + 1 :]) - set(current_ids))
    next_boundary = current_ids[-1] if current_ids else None
    if next_boundary is None and boundary_index >= 0:
        next_boundary = conversation_ids[boundary_index]
    if not rejected_ids:
        return history, None, next_boundary

    trusted_ids = [item_id for item_id in conversation_ids[: boundary_index + 1] if item_id not in rejected_ids]
    visible_ids = trusted_ids[-len(history) :] if history else []
    visible_items = await provider.get_items(visible_ids, context=context.platform_context)
    return [item for item in visible_items if item is not None], rejected_ids, next_boundary


def _parsed_history_groups(
    history: Sequence[OutputItem],
    parsed_input_history: Mapping[str, Any],
    *,
    custom_parser_enabled: bool,
) -> dict[str, list[tuple[str, int, int, Mapping[str, Any]]]]:
    """Validate parsed-input markers and require complete groups before policy filtering or replay."""
    grouped_markers: dict[str, list[tuple[str, int, int, Mapping[str, Any]]]] = {}
    for item in history:
        item_id = item.get("id")
        marker = parsed_input_history.get(item_id) if isinstance(item_id, str) else None
        if marker is None:
            if custom_parser_enabled and item.get("type") == "message" and item.get("role") == "user":
                raise _PublicResponseFailure(
                    ValueError(
                        "Host-managed history contains an input from before parsed-history tracking. "
                        "Start a new conversation to avoid replaying the original input."
                    )
                )
            continue
        if not isinstance(marker, Mapping):
            raise _PublicResponseFailure(ValueError("Stored parsed Responses history is invalid."))
        marker = cast(Mapping[str, Any], marker)

        group_id = marker.get("group_id")
        response_id = marker.get("response_id")
        index = marker.get("index")
        count = marker.get("count")
        if (
            not isinstance(group_id, str)
            or not group_id
            or not isinstance(response_id, str)
            or not response_id
            or type(index) is not int
            or type(count) is not int
            or count <= 0
            or index < 0
            or index >= count
        ):
            raise _PublicResponseFailure(ValueError("Stored parsed Responses history is invalid."))
        grouped_markers.setdefault(group_id, []).append((cast(str, item_id), index, count, marker))

    for entries in grouped_markers.values():
        count = entries[0][2]
        indices = [index for _, index, entry_count, _ in entries if entry_count == count]
        if len(indices) != count or sorted(indices) != list(range(count)) or len(indices) != len(entries):
            raise _PublicResponseFailure(
                ValueError(
                    "A parsed input turn is only partially present in host-managed history. "
                    "Increase max_history_items or start a new conversation."
                )
            )
    return grouped_markers


def _history_items_to_messages(
    history: Sequence[OutputItem],
    parsed_input_history: Mapping[str, Any],
    *,
    custom_parser_enabled: bool,
    mcp_approval_ids: Mapping[str, str] | None = None,
) -> list[Message]:
    """Restore parsed inputs while keeping unparsed historical inputs from leaking into model history."""
    grouped_markers = _parsed_history_groups(history, parsed_input_history, custom_parser_enabled=custom_parser_enabled)
    parsed_groups: dict[str, list[Message]] = {}
    for group_id, entries in grouped_markers.items():
        first_marker = next(marker for _, index, _, marker in entries if index == 0)
        raw_messages = cast(list[Message | Mapping[str, Any]], first_marker.get("messages"))
        if not isinstance(raw_messages, list) or any(
            not isinstance(message, (Mapping, Message)) for message in raw_messages
        ):
            raise _PublicResponseFailure(ValueError("Stored parsed Responses history is incomplete."))
        try:
            parsed_groups[group_id] = []
            for message in raw_messages:
                if isinstance(message, Message):
                    restored = message
                elif "_hosted_labeled_message" in message:
                    payload = dict(message["_hosted_labeled_message"])
                    indices = message.get("_hosted_labeled_content_indices", [])
                    if indices:
                        content = list(payload["content"])
                        for index in indices:
                            content[index] = Content.from_dict(content[index])
                        payload["content"] = content
                    restored = LabeledMessage.from_dict(payload)
                    if "_hosted_message_contents" in message:
                        restored.contents = Message.from_dict({
                            "role": restored.role,
                            "contents": message["_hosted_message_contents"],
                        }).contents
                    properties = cast(Mapping[str, Any], message.get("_hosted_message_properties", {}))
                    restored.author_name = properties.get("author_name")
                    restored.message_id = properties.get("message_id")
                    restored.additional_properties = dict(properties.get("additional_properties", {}))
                else:
                    restored = Message.from_dict(dict(message))
                parsed_groups[group_id].append(restored)
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise _PublicResponseFailure(ValueError("Stored parsed Responses history is invalid.")) from exc

    messages: list[Message] = []
    restored_groups: set[str] = set()
    for item in history:
        item_id = item.get("id")
        marker = parsed_input_history.get(item_id) if isinstance(item_id, str) else None
        if isinstance(marker, Mapping):
            group_id = cast(str, marker["group_id"])
            if group_id not in restored_groups:
                messages.extend(parsed_groups[group_id])
                restored_groups.add(group_id)
            continue
        messages.extend(_output_items_to_messages((item,), mcp_approval_ids=mcp_approval_ids))
    return messages


def _without_native_approval_controls(messages: Sequence[Message]) -> list[Message]:
    """Remove parser-supplied approval controls; the host restores them from the original request."""
    application_messages: list[Message] = []
    for message in messages:
        contents = [content for content in message.contents if content.type not in _NATIVE_APPROVAL_CONTENT_TYPES]
        if len(contents) == len(message.contents):
            application_messages.append(message)
        elif contents:
            filtered = copy(message)
            filtered.contents = contents
            if isinstance(filtered, LabeledMessage):
                filtered.content = contents
            application_messages.append(filtered)
    return application_messages


def _native_approval_controls(messages: Sequence[Message]) -> list[Message]:
    """Keep only approval controls converted and bound by the host."""
    controls: list[Message] = []
    for message in messages:
        contents = [content for content in message.contents if content.type in _NATIVE_APPROVAL_CONTENT_TYPES]
        if contents:
            controls.append(Message(role=message.role, contents=contents))
    return controls


def _approval_decision_candidates(
    session: AgentSession,
    decisions: Sequence[Item],
    approval_ids: Mapping[str, str],
    *,
    response_id: str,
    approver_user_id: str | None,
) -> tuple[dict[str, Any], ...]:
    """Describe exactly what each approval reply decides, before the agent consumes it."""
    pending_requests = _load_pending_approval_requests(session)
    issued = _issued_approval_occurrences(session)
    candidates: list[dict[str, Any]] = []
    for decision in decisions:
        item = cast(Mapping[str, Any], decision)
        wire_id = cast(str, item["approval_request_id"])
        request_id = approval_ids.get(wire_id)
        occurrence_id = issued.get(request_id) if request_id is not None else None
        pending_request = pending_requests.get(request_id) if request_id is not None else None
        function_call = pending_request.function_call if pending_request is not None else None
        if request_id is None or occurrence_id is None or function_call is None:
            continue
        record: dict[str, Any] = {
            "approval_request_id": wire_id,
            "request_id": request_id,
            "occurrence_id": occurrence_id,
            "call_id": function_call.call_id,
            "name": function_call.name,
            "arguments_sha256": _arguments_sha256(function_call.arguments),
            "approved": item["approve"],
            "approver_user_id": approver_user_id,
            "response_id": response_id,
        }
        if function_call.server_name:
            record["server_label"] = function_call.server_name
        reason = item.get("reason")
        if isinstance(reason, str) and reason:
            record["reason"] = reason
        candidates.append(record)
    return tuple(candidates)


def _approval_decision_occurrence(record: Mapping[str, Any]) -> tuple[str, str]:
    request_id = record.get("request_id")
    occurrence_id = record.get("occurrence_id")
    if not isinstance(request_id, str) or not isinstance(occurrence_id, str):
        raise RuntimeError("The stored pending approval decision record is invalid.")
    return request_id, occurrence_id


def _stage_approval_decisions(
    session: AgentSession, candidates: Sequence[Mapping[str, Any]], *, response_id: str
) -> None:
    if not candidates:
        return
    raw_staged = session.state.get(_PENDING_APPROVAL_DECISIONS_KEY)
    if raw_staged is not None and not isinstance(raw_staged, Mapping):
        raise RuntimeError("The stored pending approval decision state is invalid.")
    staged: dict[str, Any] = dict(cast(Mapping[str, Any], raw_staged)) if isinstance(raw_staged, Mapping) else {}
    existing = staged.get(response_id, [])
    if not isinstance(existing, list):
        raise RuntimeError("The stored pending approval decision batch is invalid.")
    existing_items = cast(list[Any], existing)
    if any(not isinstance(item, Mapping) for item in existing_items):
        raise RuntimeError("The stored pending approval decision batch is invalid.")
    existing_candidates = cast(list[Mapping[str, Any]], existing_items)
    candidates_by_occurrence: dict[str, dict[str, Any]] = {
        _approval_decision_occurrence(item)[1]: dict(item) for item in existing_candidates
    }
    candidates_by_occurrence.update({_approval_decision_occurrence(item)[1]: dict(item) for item in candidates})
    staged[response_id] = list(candidates_by_occurrence.values())
    session.state[_PENDING_APPROVAL_DECISIONS_KEY] = staged


def _drop_staged_approval_decisions(session: AgentSession, *, response_id: str) -> None:
    raw_staged = session.state.get(_PENDING_APPROVAL_DECISIONS_KEY)
    if raw_staged is None:
        return
    if not isinstance(raw_staged, Mapping):
        raise RuntimeError("The stored pending approval decision state is invalid.")
    staged = dict(cast(Mapping[str, Any], raw_staged))
    staged.pop(response_id, None)
    if staged:
        session.state[_PENDING_APPROVAL_DECISIONS_KEY] = staged
    else:
        session.state.pop(_PENDING_APPROVAL_DECISIONS_KEY, None)


def _record_approval_decisions(
    session: AgentSession,
    candidates: Sequence[Mapping[str, Any]] = (),
    *,
    response_id: str,
    finalize: bool = False,
) -> None:
    """Append decision records for consumed approvals to the session's private, bounded decision log.

    Staged records include the authenticated approver identity and survive provider-background recovery.
    """
    _stage_approval_decisions(session, candidates, response_id=response_id)
    raw_staged = session.state.get(_PENDING_APPROVAL_DECISIONS_KEY)
    staged_by_response: Mapping[str, Any] = (
        cast(Mapping[str, Any], raw_staged) if isinstance(raw_staged, Mapping) else {}
    )
    raw_candidates = staged_by_response.get(response_id, [])
    if not isinstance(raw_candidates, list):
        raise RuntimeError("The stored pending approval decision batch is invalid.")
    staged_items = cast(list[Any], raw_candidates)
    if any(not isinstance(item, Mapping) for item in staged_items):
        raise RuntimeError("The stored pending approval decision batch is invalid.")
    staged = cast(list[Mapping[str, Any]], staged_items)
    issued = _issued_approval_occurrences(session)
    consumed: list[Mapping[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    for item in staged:
        request_id, occurrence_id = _approval_decision_occurrence(item)
        if issued.get(request_id) != occurrence_id:
            consumed.append(item)
        elif not finalize:
            remaining.append(dict(item))
    raw_records = session.state.get(_APPROVAL_DECISIONS_KEY)
    records = list(cast(list[Any], raw_records)) if isinstance(raw_records, list) else []
    existing_keys: set[tuple[Any, Any, Any]] = set()
    for raw_record in records:
        if isinstance(raw_record, Mapping):
            record = cast(Mapping[str, Any], raw_record)
            existing_keys.add((record.get("response_id"), record.get("request_id"), record.get("occurrence_id")))
    decided_at = datetime.now(timezone.utc).isoformat()
    for candidate in consumed:
        record_key = (response_id, candidate.get("request_id"), candidate.get("occurrence_id"))
        if record_key in existing_keys:
            continue
        records.append({**candidate, "decided_at": decided_at})
        existing_keys.add(record_key)
    if records:
        session.state[_APPROVAL_DECISIONS_KEY] = records[-_MAX_APPROVAL_DECISIONS:]
    if remaining:
        staged = dict(cast(Mapping[str, Any], raw_staged))
        staged[response_id] = remaining
        session.state[_PENDING_APPROVAL_DECISIONS_KEY] = staged
    else:
        _drop_staged_approval_decisions(session, response_id=response_id)


def _outbound_approval_ids(
    session: AgentSession, candidates: Sequence[Mapping[str, Any]], *, response_id: str
) -> dict[str, str]:
    """Map this response's approval references, including decisions restored from session state."""
    outbound: dict[str, str] = {}
    raw_records = session.state.get(_APPROVAL_DECISIONS_KEY)
    records: list[Mapping[str, Any]] = (
        [cast(Mapping[str, Any], record) for record in cast(list[Any], raw_records) if isinstance(record, Mapping)]
        if isinstance(raw_records, list)
        else []
    )
    raw_staged = session.state.get(_PENDING_APPROVAL_DECISIONS_KEY)
    if raw_staged is not None and not isinstance(raw_staged, Mapping):
        raise RuntimeError("The stored pending approval decision state is invalid.")
    staged_by_response: Mapping[str, Any] = (
        cast(Mapping[str, Any], raw_staged) if isinstance(raw_staged, Mapping) else {}
    )
    raw_staged_candidates = staged_by_response.get(response_id, [])
    if not isinstance(raw_staged_candidates, list):
        raise RuntimeError("The stored pending approval decision batch is invalid.")
    raw_staged_items = cast(list[Any], raw_staged_candidates)
    if any(not isinstance(record, Mapping) for record in raw_staged_items):
        raise RuntimeError("The stored pending approval decision batch is invalid.")
    staged_candidates = cast(list[Mapping[str, Any]], raw_staged_items)
    for record in (*records, *staged_candidates, *candidates):
        if record.get("response_id") != response_id:
            continue
        request_id = record.get("request_id")
        wire_id = record.get("approval_request_id")
        if isinstance(request_id, str) and isinstance(wire_id, str):
            outbound[request_id] = wire_id
    return outbound


def _inbound_mcp_approval_ids(session: AgentSession | None) -> dict[str, str]:
    """Map issued approval IDs back to the native approval IDs recorded with their decisions.

    Hosted ``mcp_call`` output stores its native approval ID in item metadata, so this bounded
    decision log is only a fallback for items that do not carry that metadata.
    """
    if session is None:
        return {}
    raw_records = session.state.get(_APPROVAL_DECISIONS_KEY)
    raw_staged = session.state.get(_PENDING_APPROVAL_DECISIONS_KEY)
    records: list[Any] = list(cast(list[Any], raw_records)) if isinstance(raw_records, list) else []
    if isinstance(raw_staged, Mapping):
        for batch in cast(Mapping[str, Any], raw_staged).values():
            if isinstance(batch, list):
                records.extend(cast(list[Any], batch))
    inbound: dict[str, str] = {}
    ambiguous: set[str] = set()
    for raw_record in records:
        if not isinstance(raw_record, Mapping):
            continue
        record = cast(Mapping[str, Any], raw_record)
        wire_id = record.get("approval_request_id")
        request_id = record.get("request_id")
        if not isinstance(wire_id, str) or not wire_id or not isinstance(request_id, str) or not request_id:
            continue
        if inbound.get(wire_id, request_id) != request_id:
            ambiguous.add(wire_id)
        inbound[wire_id] = request_id
    return {wire_id: request_id for wire_id, request_id in inbound.items() if wire_id not in ambiguous}


def _arguments_sha256(arguments: object) -> str:
    """Hash call arguments canonically so a decision record identifies exactly what was approved."""
    if isinstance(arguments, str):
        with suppress(json.JSONDecodeError):
            arguments = json.loads(arguments)
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_default_input_items(items: Sequence[Any]) -> None:
    """Accept only user messages and approval replies as default caller input.

    Other roles and item types let a caller write instructions, assistant turns, tool calls, or tool
    results into the model transcript. Hosts that want them must convert the input in ``parse_input``.
    """
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("Each Responses input item must be an object.")
        item_data = cast(Mapping[str, Any], item)
        item_type = item_data.get("type", "message")
        if item_type == "message":
            if item_data.get("role") != "user":
                raise ValueError(
                    "The default Responses input accepts only user-role messages. "
                    "Supply parse_input to accept other roles."
                )
            _filter_input_uri_schemes((item_data,), DEFAULT_ALLOWED_URI_SCHEMES)
        elif not isinstance(item_type, str) or item_type not in _DEFAULT_INPUT_ITEM_TYPES:
            raise ValueError(
                "The default Responses input accepts only user messages and approval replies. Supply parse_input "
                "to accept other input items, such as the result of a tool that the caller runs."
            )


def _validate_input_file_sizes(items: Sequence[Any]) -> None:
    """Reject oversized inline files before the SDK stores them as conversation input."""
    for item in items:
        content = cast(Mapping[str, Any], item).get("content") if isinstance(item, Mapping) else None
        if not isinstance(content, list):
            continue
        for part in cast(list[Any], content):
            file_data = cast(Mapping[str, Any], part).get("file_data") if isinstance(part, Mapping) else None
            if isinstance(file_data, str):
                _check_input_file_size(file_data)


async def _accepted_history_items(
    context: ResponseContext,
    history: Sequence[OutputItem],
    parsed_input_history: Mapping[str, Any],
    *,
    custom_parser_enabled: bool,
) -> list[OutputItem]:
    """Replay accepted inputs and outputs verified against the stored response envelope."""
    candidate_response_ids = dict.fromkeys(
        response_id
        for item in history
        if item.get("id") not in parsed_input_history
        and isinstance(response_id := item.get("response_id"), str)
        and IdGenerator.is_valid(response_id)[0]
    )
    outputs_by_response: dict[str, dict[str, OutputItem]] = {}
    if candidate_response_ids:
        provider = context._provider  # pyright: ignore[reportPrivateUsage]
        if provider is None:
            raise _PublicResponseFailure(ValueError("Responses output history requires a storage provider."))

        async def load_output(response_id: str) -> dict[str, OutputItem]:
            try:
                response = await provider.get_response(response_id, context=context.platform_context)
            except (KeyError, FoundryResourceNotFoundError) as exc:
                raise _PublicResponseFailure(
                    ValueError("Cannot verify stored Responses output. Start a new conversation.")
                ) from exc
            return {
                item_id: output
                for output in response.get("output") or ()
                if isinstance(item_id := output.get("id"), str) and item_id
            }

        response_ids = list(candidate_response_ids)
        for offset in range(0, len(response_ids), 8):
            batch = response_ids[offset : offset + 8]
            outputs = await asyncio.gather(*(load_output(response_id) for response_id in batch), return_exceptions=True)
            for response_id, output in zip(batch, outputs, strict=True):
                if isinstance(output, BaseException):
                    raise output
                outputs_by_response[response_id] = output

    accepted: list[OutputItem] = []
    rejected_groups: set[str] = set()
    parsed_groups = (
        _parsed_history_groups(history, parsed_input_history, custom_parser_enabled=False)
        if not custom_parser_enabled
        else {}
    )
    for item in history:
        item_data = cast(Mapping[str, Any], item)
        item_id = item_data.get("id")
        response_id = item_data.get("response_id")
        if isinstance(item_id, str) and item_id in parsed_input_history:
            if not custom_parser_enabled:
                try:
                    _validate_default_input_items((item,))
                except ValueError:
                    marker = cast(Mapping[str, Any], parsed_input_history[item_id])
                    rejected_groups.add(cast(str, marker["group_id"]))
                    logger.warning("Skipped a stored Responses input item that the default input policy rejects.")
                    continue
            accepted.append(item)
        elif isinstance(response_id, str) and response_id and isinstance(item_id, str):
            # The history item supplies a lookup hint, not proof that the host emitted it.
            output = outputs_by_response.get(response_id, {}).get(item_id)
            if output is not None:
                accepted.append(output)
            else:
                logger.warning("Skipped an item not present in the stored Responses output.")
        elif custom_parser_enabled:
            if item_data.get("type") == "message" and item_data.get("role") == "user":
                # Fails closed below: this may predate parsed-history tracking.
                accepted.append(item)
            else:
                logger.warning("Skipped a stored Responses input item that the input parser did not accept.")
        else:
            try:
                _validate_default_input_items((item,))
            except ValueError:
                logger.warning("Skipped a stored Responses input item that the default input policy rejects.")
                continue
            accepted.append(item)
    if rejected_groups:
        rejected_ids = {item_id for group_id in rejected_groups for item_id, _, _, _ in parsed_groups[group_id]}
        accepted = [item for item in accepted if item.get("id") not in rejected_ids]
    return accepted


def _track_caller_run_calls(caller_run_calls: set[str], updates: Sequence[AgentResponseUpdate]) -> None:
    """Track the calls that the agent asks the caller to run and that have no result in this turn."""
    for update in updates:
        for content in update.contents:
            if content.call_id is None:
                continue
            if content.user_input_request and content.type not in _NON_RESULT_REQUEST_CONTENT_TYPES:
                caller_run_calls.add(content.call_id)
            elif content.type.endswith("_result"):
                caller_run_calls.discard(content.call_id)


class ResponsesHostServer(ResponsesAgentServerHost):
    """Host an agent through the Responses protocol."""

    _shutdown_chain: _ShutdownChain | None = None
    _sdk_shutdown_handler: Callable[[], Awaitable[None]] | None = None

    def __init__(
        self,
        agent: AgentSource[ResponsesRequest],
        *,
        parse_input: Callable[
            [ResponsesRequest], ParsedHostedAgentRequest[Any] | Awaitable[ParsedHostedAgentRequest[Any]]
        ]
        | None = None,
        extra_fields: ExtraFieldsPolicy = "warn",
        history_source: Literal["host_managed", "agent_managed", "inference_service"] = "host_managed",
        background_source: Literal["host_managed", "inference_service"] = "host_managed",
        max_history_items: int | None = None,
        agent_session_store_provider: StoreProvider[SessionStore] | None = None,
        response_store: ResponseProviderProtocol | None = None,
        background_recovery: bool = False,
        allowed_oauth_consent_origins: Sequence[str] | None = None,
        prefix: str = "",
        sse_keep_alive_interval_seconds: int | None = None,
        shutdown_grace_period_seconds: int = 10,
        on_shutdown: Callable[[], Awaitable[None] | None] | None = None,
        log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None,
        agent_server_kwargs: Mapping[str, Any] | None = None,
    ) -> None:
        """Initialize a ResponsesHostServer.

        Args:
            agent: The agent to handle responses for, or a sync/async callable that creates one for each request.
                A factory receives a `ResponsesRequest`: by keyword when it has a parameter named `request`,
                otherwise as its first positional parameter. Other parameters must have defaults. The factory
                may ignore the request.
                Factories run after request parsing; the request exposes trusted scope and this turn's input.
                Use a callable for agents that keep mutable state outside `AgentSession`.
                `WorkflowAgent` instances and factory results are rejected. Use `ResponsesWorkflowHostServer`
                with a native workflow factory instead.
                Approval-emitting runs must finalize matching native pending session state;
                hosting rejects unmatched requests before publishing them.

        Keyword Args:
            parse_input: Sync or async parser receiving the `ResponsesRequest` and returning `ParsedHostedAgentRequest`.
                Without a parser, the host accepts only user messages and approval replies as this turn's
                Responses `input` and passes no run options; request settings such as `temperature` or `tools`
                are not forwarded.
                A parser is required when the caller runs tools for the agent: declaration-only function tools,
                tools that ask the user for input, computer use, or tools that the caller defines. The caller
                returns each result as a `function_call_output` or `computer_call_output` item, which becomes
                `function_result` or `computer_tool_result` content in a `tool` message. The default input
                rejects these items with HTTP 400, and without a parser a turn in which the agent asks the caller
                to run a tool fails. Accepting tool results is the developer's decision because of an ambiguity:
                the host does not check a tool result against the transcript, so a caller can also answer a call
                that the host runs itself and that an earlier turn, for example a failed one, left without a
                result. With or without a parser, the host rejects a tool result for a call that waits for
                approval.
                A parser's `ParsedHostedAgentRequest.messages` replace this turn's converted input;
                host-managed history is still prepended. Use `request.get_input_messages()` to reuse
                the standard conversion.
                Native approval continuations are validated and bound by the host. `ParsedHostedAgentRequest.options`
                are passed to the agent as run options. `ParsedHostedAgentRequest.stream` and
                `ParsedHostedAgentRequest.background` must be `None` or match the request's flags, which the SDK owns.
            extra_fields: Policy for request fields the default parser does not consume, such as `temperature`,
                `tools`, or `extra_body`: `"warn"` (default) logs and ignores them, `"ignore"` drops
                them silently, and `"error"` returns HTTP 400 before starting a streaming or non-streaming response.
                It has no effect when `parse_input` is supplied.
            history_source: Who supplies prior messages to the *model*, independently of the caller's
                Responses `store` flag. Defaults to `"host_managed"`:

                - `"host_managed"`: Send the prior outer Responses transcript followed by this request's input.
                  For a storing chat client, force its per-run `store=False` and clear any restored
                  `service_session_id` to avoid replaying that transcript twice. A load-enabled
                  `HistoryProvider` or fixed downstream continuation default conflicts with this mode.
                - `"inference_service"`: Send only this request's input. On caller `store=True`, run the inner
                  client with `store=True` and save its issued `service_session_id` in the host's
                  private Microsoft Agent Framework session store. The next stored request resumes that provider thread;
                  it must not branch an already-used provider conversation.
                - `"agent_managed"`: Send only this request's input and preserve the agent's developer-owned
                  storage choice on stored requests. With an `InMemoryHistoryProvider` and
                  `default_options={"store": False}`, the provider loads prior messages from
                  the host-persisted Microsoft Agent Framework `AgentSession`. With `default_options={"store": True}`,
                  the downstream service retains history instead.

                For example, after a stored response to "My name is Ada", a stored follow-up
                "What is my name?" sends both turns to the model with `"host_managed"`, but
                sends only the follow-up with `"inference_service"` (plus a private service continuation).
                With `"agent_managed"`, the developer chooses either of those agent-owned history sources.
            background_source: `"host_managed"` (default) runs background work in the Responses host
                without invoking provider-native background APIs; `"inference_service"` opts a storing, resumable
                client into provider background polling and requires `history_source="inference_service"`.
                Each poll retains the caller's run options and `background=True`; local tools must be
                idempotent because a crash before the next private token is saved can replay them.
                Agent defaults and parsed options cannot set `background=True`, except under
                `"inference_service"` for a background request.
            max_history_items: Positive cap on prior outer history items, only with host-managed history.
                `None` leaves the installed SDK default unchanged; it does not mean unlimited.
                The cap does not limit tokens, turns, retention, or workflow checkpoints.
            agent_session_store_provider: Optional provider for Microsoft Agent Framework agent session storage.
                Stores the complete native session, including pending approvals, before an
                approval request is published. If omitted, uses `AgentSessionStoreProvider`.
            response_store: Optional response store for caller-facing persistence and history.
            background_recovery: Permit SDK recovery of eligible stored background responses,
                defaulting to `False`. This does not start background execution or guarantee recovery or
                exactly-once effects. Regular agents currently recover only saved inference-service
                continuations, so this requires inference-service history and background. Native workflows
                recover from checkpoints using this Responses option. `set_resilient_tasks_enabled` configures
                the process-wide Invocations task runtime; it is not required for Responses hosts, so MAF leaves
                that setting unchanged.
            allowed_oauth_consent_origins: HTTPS origins allowed for OAuth consent links. When omitted,
                only the known Foundry consent origins in `DEFAULT_OAUTH_CONSENT_ORIGINS` are allowed.
                A provided sequence replaces that default: every link must match an entry, and an empty
                sequence rejects every link. To add an origin, pass
                `[*DEFAULT_OAUTH_CONSENT_ORIGINS, "https://auth.example.com"]`. Entries are origins such as
                `"https://auth.example.com"`, or `"https://*.example.com"` to match any subdomain, and
                must not include a path, query, or fragment.
            prefix: URL prefix for the Responses routes, passed to the AgentServer SDK. By default the host serves
                `POST /responses`; with `prefix="/api/v1"` it serves `POST /api/v1/responses` instead. The get,
                delete, cancel, and input-items routes under `/responses/{response_id}` move with it. Other
                routes, such as `/readiness`, do not. See the AgentServer SDK's `ResponsesAgentServerHost`.
            sse_keep_alive_interval_seconds: Positive streaming heartbeat interval in seconds.
                `None` inherits `SSE_KEEPALIVE_INTERVAL` or the installed AgentServer SDK default.
                Set `SSE_KEEPALIVE_INTERVAL=0` to disable heartbeats.
                Zero and negative explicit values are invalid. This is not a request or inference timeout.
            shutdown_grace_period_seconds: Positive shutdown wait in seconds, defaulting to 10.
                The SDK also uses it when DELETE waits for response persistence. Not a request timeout.
            on_shutdown: Optional sync or async callable run during graceful shutdown, after the SDK
                drains in-flight responses and before hosting closes the agent. Handlers registered later
                with `shutdown_handler` run after it. A failing handler is logged and does not
                prevent later handlers or host cleanup.
            log_level: Logging level forwarded unchanged to AgentServer. `None` preserves the SDK default.
            agent_server_kwargs: Caller-owned settings expanded into the AgentServer SDK constructor.
                Hosting does not validate their contents or mutate the mapping. SDK errors propagate.

        Note:
            The *caller* controls outer persistence with `POST /responses` `store=True/False`.
            `store=False` writes no host-managed session or approval state and forces supported
            inner clients not to store, regardless of `history_source`. The constructor's
            `response_store=` argument selects the outer response-store backend.
            The former constructor `store=` alias is rejected. Outer `response.id` is the polling/continuation handle;
            any inner `service_session_id` is private and never replaces it.

            1. With `history_source="host_managed"`,
               the agent must not have a load-enabled history provider: the host supplies the transcript.
            2. Context providers must not keep required state only on their Python instances,
               because the hosting environment may get deactivated between requests. Provider
               state carried by `AgentSession`, including `InMemoryHistoryProvider` messages in
               `history_source="agent_managed"` mode, is persisted by the configured session store.
            3. The server owns the supplied agent instance and may add hosting-specific providers.
               Do not reuse the same agent with another host or invoke it directly after construction.
               An agent returned by a callable belongs to that request.
            4. `background_recovery=True` supports regular agents configured with
               `history_source="inference_service", background_source="inference_service"`.
               For provider background, only a saved private continuation token can be polled after a crash;
               a crash before the token is saved cannot be replayed safely.
               Other regular-agent runs are not crash-recoverable.
            5. Steering is unavailable. Framework-generated SDK options keep steering disabled.
            6. A stored, named `"inference_service"` or `"agent_managed"` conversation is claimed in the scoped
               session store before the agent runs. Conditional writes prevent a concurrent turn from mutating the same
               provider thread. If the turn fails or is cancelled, start a new conversation instead of
               reusing a potentially changed downstream thread.

        Raises:
            TypeError: If the agent is a `WorkflowAgent`, or native workflow settings are supplied.
            ValueError: If a host setting or its history/background applicability is invalid.
            RuntimeError: If the agent configuration conflicts with the selected history source,
                or the agent does not support the selected inference-service background mode.
        """
        if history_source not in ("host_managed", "agent_managed", "inference_service"):
            raise ValueError("history_source must be 'host_managed', 'agent_managed', or 'inference_service'.")
        if background_source not in ("host_managed", "inference_service"):
            raise ValueError("background_source must be 'host_managed' or 'inference_service'.")
        if background_source == "inference_service" and history_source != "inference_service":
            raise ValueError("Provider background requires history_source='inference_service'.")
        if max_history_items is not None and history_source != "host_managed":
            raise ValueError("max_history_items requires history_source='host_managed'.")
        if background_recovery and background_source != "inference_service":
            raise ValueError(
                "background_recovery=True requires history_source='inference_service' and "
                "background_source='inference_service' for regular agents."
            )
        validate_agent_source(agent)
        if parse_input is not None and not callable(parse_input):
            raise TypeError("parse_input must be a callable.")
        if on_shutdown is not None and not callable(on_shutdown):
            raise TypeError("on_shutdown must be a callable.")
        extra_fields = validate_extra_fields_policy(extra_fields)
        options = build_response_server_options(
            max_history_items=max_history_items,
            sse_keep_alive_interval_seconds=sse_keep_alive_interval_seconds,
            shutdown_grace_period_seconds=shutdown_grace_period_seconds,
            background_recovery=background_recovery,
        )

        resolved_agent = agent if is_agent(agent) else None
        configuration = (
            _validate_agent_configuration(resolved_agent, history_source, options, background_source=background_source)
            if resolved_agent is not None
            else None
        )

        # No caller-owned agent state is mutated until all validation and base-host construction succeed.
        self._allowed_oauth_consent_origins = normalize_allowed_oauth_consent_origins(allowed_oauth_consent_origins)
        super().__init__(
            prefix=prefix,
            options=options,
            store=response_store,
            log_level=log_level,
            **({} if agent_server_kwargs is None else agent_server_kwargs),
        )

        self._agent_source = agent
        self._agent = resolved_agent
        self._configuration = configuration
        self._history_source: _HistorySource = history_source
        self._background_source: Literal["host_managed", "inference_service"] = background_source
        self._parse_input = parse_input
        self._extra_fields: ExtraFieldsPolicy = extra_fields
        self._running_turns = _RunningTurns()
        self._pending_conversation_reservations: dict[tuple[str, str], _ConversationTurnReservation] = {}
        self._bind_request_preflight(prefix=prefix)
        self._host_options = options
        self._uses_agent_server_history = (
            configuration.agent_server_history if configuration is not None else history_source == "host_managed"
        )
        self._background_recovery = background_recovery
        if resolved_agent is not None and configuration is not None:
            _initialize_agent_history(resolved_agent, configuration)

        # Storage providers
        self._agent_session_store_provider = (
            AgentSessionStoreProvider() if agent_session_store_provider is None else agent_session_store_provider
        )
        self._owned_agent_session_store_provider = (
            self._agent_session_store_provider if agent_session_store_provider is None else None
        )

        # Lazy agent lifecycle: the agent (and any MCP tools it owns) is entered on
        # the first request rather than at server startup, so that authentication
        # failures during MCP connect can be surfaced to the client as an
        # `oauth_consent_request` stream event instead of crashing the server.
        self._agent_stack: AsyncExitStack | None = None
        self._agent_init_lock = asyncio.Lock()

        self._shutdown_chain = _ShutdownChain(
            sdk_handler=self._sdk_shutdown_handler, on_shutdown=on_shutdown, cleanup=self._cleanup_agent
        )
        super().shutdown_handler(self._shutdown_chain.run)
        self.response_handler(self._handle_response)

        mark_foundry_hosting_used()

    def _bind_request_preflight(self, *, prefix: str) -> None:
        """Validate the create request on its own route, before the SDK creates, stores, or streams a response.

        A turn the host fails later is still stored by the SDK and returned as history, so input the
        host does not accept must be an HTTP 400 here. The same holds for a request on a named
        conversation that has a turn running in this process.
        """
        path = f"/{prefix.strip('/')}/responses" if prefix.strip("/") else "/responses"
        for index, route in enumerate(self.router.routes):
            if not isinstance(route, Route) or route.path != path or "POST" not in (route.methods or ()):
                continue
            endpoint = cast(Callable[[Request], Awaitable[Response]], route.endpoint)

            async def checked_endpoint(
                request: Request, handler: Callable[[Request], Awaitable[Response]] = endpoint
            ) -> Response:
                rejection = await self._preflight_request(request) or await _busy_conversation_rejection(
                    request, self._running_turns
                )
                if rejection is not None:
                    return rejection

                if self._host_options.steerable_conversations:
                    key = None
                else:
                    key = await _conversation_key_from_request(request)
                reservation: _ConversationTurnReservation | None = None
                if key is not None:
                    slot = self._running_turns.start(key)
                    if slot is None:
                        return _conversation_locked_response()
                    reservation = _ConversationTurnReservation(slot.release)
                    self._pending_conversation_reservations[key] = reservation

                try:
                    response = await handler(request)
                except BaseException:
                    if key is not None and reservation is not None:
                        self._finish_conversation_reservation(key, reservation)
                    raise

                if key is None or reservation is None:
                    return response
                return _ResponseWithFinalizer(response, lambda: self._finish_conversation_reservation(key, reservation))

            self.router.routes[index] = Route(
                route.path,
                endpoint=checked_endpoint,
                methods=list(route.methods or ()),
                name=route.name,
                include_in_schema=route.include_in_schema,
            )
            return
        raise RuntimeError("The Responses create route is unavailable.")

    def _finish_conversation_reservation(self, key: tuple[str, str], reservation: _ConversationTurnReservation) -> None:
        if self._pending_conversation_reservations.get(key) is reservation:
            del self._pending_conversation_reservations[key]
        reservation.response_finished()

    async def _preflight_request(self, request: Request) -> Response | None:
        """Return an HTTP 400 for a request the selected parser cannot accept, or ``None`` to continue."""
        try:
            # Starlette caches the body on the request, so the SDK parses the same bytes afterwards.
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Let the SDK report malformed JSON using its normal validation contract.
            return None
        if not isinstance(payload, dict):
            return None
        body = cast(dict[str, Any], payload)
        input_items = body.get("input")
        code = "invalid_value"
        try:
            if self._parse_input is None and self._extra_fields == "error":
                code = "unsupported_parameter"
                apply_extra_fields_policy(
                    "error", response_extra_fields(cast(CreateResponse, body)), protocol="Responses"
                )
                code = "invalid_value"
            if isinstance(input_items, list):
                items = cast(list[Any], input_items)
                _validate_input_file_sizes(items)
                if self._parse_input is None:
                    _validate_default_input_items(items)
        except _PublicResponseFailure as exc:
            message = exc.public_message
        except ValueError as exc:
            message = str(exc)
        else:
            return None
        logger.warning("%s", message)
        return create_error_response(
            code,
            message,
            status_code=400,
            error_type="invalid_request_error",
            headers={_ERROR_SOURCE_HEADER: "user"},
        )

    async def _ensure_agent_ready(self) -> None:
        """Lazily enter the agent's async context exactly once.

        On failure the partial exit stack is closed and ``_agent_stack`` is left
        as ``None`` so a subsequent request (e.g. after the user completes OAuth
        consent) can retry the connection.
        """
        if self._agent_stack is not None:
            return
        async with self._agent_init_lock:
            if self._agent_stack is not None:
                return
            agent = self._agent
            if agent is None:
                raise RuntimeError("A request-scoped agent cannot use the server-lifetime initialization path.")
            stack = AsyncExitStack()
            try:
                if isinstance(agent, AbstractAsyncContextManager):
                    await stack.enter_async_context(cast(AbstractAsyncContextManager[Any], agent))
            except BaseException:
                await stack.aclose()
                raise
            self._agent_stack = stack

    def shutdown_handler(self, fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Add a graceful shutdown handler without replacing the SDK drain or hosting cleanup."""
        if self._shutdown_chain is None:
            # The SDK base registers its response drain during construction.
            self._sdk_shutdown_handler = fn
            return super().shutdown_handler(fn)
        self._shutdown_chain.add(fn)
        return fn

    async def _cleanup_agent(self) -> None:
        """Close the agent's async context and the default session store provider."""
        try:
            stack = self._agent_stack
            if stack is not None:
                self._agent_stack = None
                await stack.aclose()
        finally:
            provider = self._owned_agent_session_store_provider
            if isinstance(provider, AgentSessionStoreProvider):
                await provider.aclose()

    async def _parse_turn(
        self, request: CreateResponse, hosted_request: ResponsesRequest | None
    ) -> ParsedHostedAgentRequest[Any] | None:
        """Apply the custom parser contract, or the default parser's extra-field policy."""
        if self._parse_input is None:
            try:
                apply_extra_fields_policy(self._extra_fields, response_extra_fields(request), protocol="Responses")
            except (TypeError, ValueError) as exc:
                raise _InvalidPromptFailure(exc) from None
            return None

        if hosted_request is None:
            raise RuntimeError("Custom input parsing requires a prepared ResponsesRequest.")
        try:
            turn = await parse_agent_turn(self._parse_input, hosted_request)
        except InvalidHostedRequest as exc:
            raise _InvalidPromptFailure(exc) from None
        except _InputParserFailure:
            raise
        except _ParserContractError as exc:
            raise _PublicResponseFailure(exc) from None
        try:
            for name in ("stream", "background"):
                requested = request.get(name) is True
                parsed = getattr(turn, name)
                if parsed is not None and parsed != requested:
                    raise ValueError(
                        f"ParsedHostedAgentRequest.{name}={parsed} does not match "
                        f"the Responses request {name}={requested}."
                    )
        except ValueError as exc:
            raise _PublicResponseFailure(exc) from None
        return turn

    def _validate_provider_background(
        self, request: CreateResponse, agent: SupportsAgentRun, turn: ParsedHostedAgentRequest[Any] | None
    ) -> None:
        """Reject provider background that the outer request and host settings did not select."""
        if self._background_source == "inference_service" and request.get("background") is True:
            return
        sources = [
            name
            for name, enabled in (
                (
                    "the agent's default_options",
                    isinstance(agent, RawAgent) and agent.default_options.get("background"),
                ),
                ("the parse_input options", turn is not None and turn.options.get("background")),
            )
            if enabled
        ]
        if not sources:
            return
        reason = (
            "background_source='host_managed' runs background work in the Responses host and does not support "
            "provider background"
            if request.get("background") is True
            else "the outer request is not a background request"
        )
        raise _PublicResponseFailure(
            ValueError(
                f"Provider background cannot be enabled: {reason}; "
                f"remove `background=True` from {' and '.join(sources)}."
            )
        )

    async def _handle_response(
        self,
        request: CreateResponse,
        context: ResponseContext,
        cancellation_signal: asyncio.Event,
    ) -> AsyncGenerator[ResponseStreamEvent | ResponseCheckpointEvent]:
        """Handle the creation of a response; a named conversation runs one turn at a time in this process."""
        # With steering, the SDK starts a newer turn on a conversation on purpose while it cancels the older one.
        steering = self._host_options.steerable_conversations
        key = None if steering else _conversation_turn_key(get_request_context().user_id, context.conversation_id)
        reservation = self._pending_conversation_reservations.pop(key, None) if key is not None else None
        slot = None
        if reservation is not None:
            reservation.claim()
        elif key is not None:
            slot = self._running_turns.start(key)
        # A recovered response is the turn that was running, so it is never rejected here.
        if key is not None and slot is None and reservation is None and not context.is_recovery:
            # Two requests passed the route check at the same instant, and this one lost.
            for event in _conversation_locked_events(_create_response_event_stream(context, request)):
                yield event
            return
        turn = self._handle_turn(request, context, cancellation_signal)
        try:
            async for event in turn:
                yield event
        finally:
            try:
                await turn.aclose()
            finally:
                if reservation is not None:
                    reservation.handler_finished()
                elif slot is not None:
                    slot.release()

    async def _handle_turn(
        self,
        request: CreateResponse,
        context: ResponseContext,
        cancellation_signal: asyncio.Event,
    ) -> AsyncGenerator[ResponseStreamEvent | ResponseCheckpointEvent]:
        """Handle the creation of a response."""
        response_event_stream = _create_response_event_stream(context, request)
        if context.is_steered_turn:
            logger.debug("Serving steered turn (pending_input_count=%d)", context.pending_input_count)
        yield response_event_stream.emit_created()
        yield response_event_stream.emit_in_progress()

        terminal_event: ResponseStreamEvent | None = None
        try:
            try:
                scope = FoundryRequestScope.from_context(
                    self.config, get_request_context(), local_session_id=context.response_id
                )
            except (TypeError, ValueError, RuntimeError) as exc:
                raise _PublicResponseFailure(exc) from None
            hosted_request = (
                await ResponsesRequest.from_context(request, context, scope)
                if self._parse_input is not None or self._agent is None
                else None
            )
            turn = await self._parse_turn(request, hosted_request)
            approval_turn = await self._preflight_approval_batch(request, context, self._configuration, turn)
            await self._reject_results_for_approval_calls(request, context, turn, approval_turn)
            try:
                if self._agent is not None:
                    agent = self._agent
                else:
                    if hosted_request is None:
                        raise RuntimeError("An agent factory requires a prepared ResponsesRequest.")
                    agent = await resolve_agent(self._agent_source, hosted_request)
            except InvalidHostedRequest as exc:
                raise _InvalidPromptFailure(exc) from None
            try:
                configuration = self._configuration or _validate_agent_configuration(
                    agent, self._history_source, self._host_options, background_source=self._background_source
                )
            except (TypeError, ValueError, RuntimeError) as exc:
                raise _PublicResponseFailure(exc) from None
            if self._configuration is None:
                _initialize_agent_history(agent, configuration)
            self._validate_provider_background(request, agent, turn)
        except Exception as exc:
            for event in self._emit_failure(
                context.response_id,
                "request preparation",
                response_event_stream,
                None,
                exc,
            ):
                yield event
            return

        async with AsyncExitStack() as resources:
            inner = self._handle_prepared_response(
                request,
                context,
                cancellation_signal,
                response_event_stream,
                agent,
                configuration,
                resources,
                turn,
                approval_turn,
            )
            try:
                async for event in inner:
                    if isinstance(event, Mapping) and event.get("type") in (
                        "response.completed",
                        "response.incomplete",
                        "response.failed",
                    ):
                        terminal_event = event
                    else:
                        yield event
            finally:
                await inner.aclose()
        if terminal_event is not None:
            yield terminal_event

    async def _handle_prepared_response(
        self,
        request: CreateResponse,
        context: ResponseContext,
        cancellation_signal: asyncio.Event,
        response_event_stream: ResponseEventStream,
        agent: SupportsAgentRun,
        configuration: _AgentConfiguration,
        resources: AsyncExitStack,
        turn: ParsedHostedAgentRequest[Any] | None,
        approval_turn: _PreparedApprovalTurn | None,
    ) -> AsyncGenerator[ResponseStreamEvent | ResponseCheckpointEvent]:
        # Lazy-enter the agent (and any MCP tools it owns). The MCP client wraps gateway
        # consent failures (and other connection-time errors) in AgentFrameworkException; if
        # one of those is a consent error we surface the consent link to the client through
        # the already-opened response stream instead of failing the request. Other exception
        # types fall through to the outer handler below and become ``response.failed``.
        try:
            if self._configuration is not None:
                await self._ensure_agent_ready()
            elif isinstance(agent, AbstractAsyncContextManager):
                await resources.enter_async_context(agent)
        except AgentFrameworkException as ex:
            consent_errors_to_emit = consent_url_from_error(ex)
            if consent_errors_to_emit is None or len(consent_errors_to_emit) == 0:
                for event in self._emit_failure(
                    context.response_id,
                    "agent initialization",
                    response_event_stream,
                    None,
                    ex,
                ):
                    yield event
                return

            invalid_consent = next(
                (
                    consent_error
                    for consent_error in consent_errors_to_emit
                    if not is_allowed_oauth_consent_link(consent_error.consent_url, self._allowed_oauth_consent_origins)
                ),
                None,
            )
            if invalid_consent is not None:
                validation_error = ValueError(
                    f"OAuth consent request for tool '{invalid_consent.name}' must include an allowed safe HTTPS "
                    "consent link."
                )
                for event in self._emit_failure(
                    context.response_id,
                    "OAuth consent validation",
                    response_event_stream,
                    None,
                    _PublicResponseFailure(validation_error),
                ):
                    yield event
                return

            if request.get("store") is False:
                validation_error = ValueError("OAuth consent continuation requires store=true.")
                for event in self._emit_failure(
                    context.response_id,
                    "OAuth consent validation",
                    response_event_stream,
                    None,
                    _InvalidPromptFailure(validation_error),
                ):
                    yield event
                return

            oauth_items = [
                OAuthConsentRequestOutputItem(
                    id=IdGenerator.new_id("oacr"),
                    response_id=context.response_id,
                    type="oauth_consent_request",
                    consent_link=consent_error.consent_url,
                    server_label=consent_error.name,
                )
                for consent_error in consent_errors_to_emit
            ]
            try:
                platform_context = get_request_context()
                session_store = self._agent_session_store_provider.get_store(
                    config=self.config, platform_context=platform_context
                )
                previous_response_id = request.get("previous_response_id")
                session_load_id = context.conversation_id or previous_response_id
                session = await session_store.get(session_load_id) if session_load_id is not None else None
                if session is None:
                    if previous_response_id is not None and context.conversation_id is None:
                        raise _InvalidPromptFailure(
                            RuntimeError(
                                "Cannot find an existing agent session for "
                                f"previous_response_id={previous_response_id}."
                            )
                        )
                    session = agent.create_session()
                if context.conversation_id is not None:
                    _reject_busy_conversation(session)
                if previous_response_id is not None and context.conversation_id is None:
                    if session.service_session_id is not None and session.state.get(_HOSTED_SOURCE_CONVERSATION_KEY):
                        raise _InvalidPromptFailure(
                            ValueError("A service-managed downstream conversation cannot be forked.")
                        )
                    session.state.pop(_HOSTED_SOURCE_CONVERSATION_KEY, None)
                if context.conversation_id is not None:
                    session.state[_HOSTED_SOURCE_CONVERSATION_KEY] = context.conversation_id
                if configuration.agent_server_history:
                    input_items = await context.get_input_items()
                    rejected_ids = _rejected_history_ids(session.state)
                    rejected_ids.update(item["id"] for item in oauth_items)
                    if input_items:
                        persisted_items = await _load_persisted_response_input_items(context, len(input_items))
                        for item in persisted_items:
                            item_id = item.get("id")
                            if not isinstance(item_id, str) or not item_id:
                                raise _PublicResponseFailure(ValueError("A persisted Responses input item has no ID."))
                            rejected_ids.add(item_id)
                    session.state[_HOSTED_REJECTED_HISTORY_IDS_KEY] = sorted(rejected_ids)
                await _set_agent_session(session_store, context.response_id, session)
                if context.conversation_id is not None:
                    await _set_agent_session(session_store, context.conversation_id, session)
            except Exception as save_error:
                for event in self._emit_failure(
                    context.response_id,
                    "OAuth consent session persistence",
                    response_event_stream,
                    None,
                    save_error,
                ):
                    yield event
                return

            for consent_error, oauth_item in zip(consent_errors_to_emit, oauth_items, strict=True):
                # Consent links can carry per-user state, so only the origin is logged by default.
                logger.warning(
                    "OAuth consent is required for tool '%s' (consent link: %s).",
                    consent_error.name,
                    consent_error.consent_url
                    if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED
                    else normalize_oauth_consent_origin(consent_error.consent_url, require_origin_only=False),
                )
                builder = response_event_stream.add_output_item(oauth_item["id"])
                yield builder.emit_added(oauth_item)
                yield builder.emit_done(oauth_item)

            yield response_event_stream.emit_incomplete()
            return

        tracker = _OutputItemTracker(response_event_stream, self._allowed_oauth_consent_origins)
        try:
            inner = self._handle_inner_agent(
                request,
                context,
                response_event_stream,
                tracker,
                cancellation_signal,
                agent,
                configuration,
                turn,
                approval_turn,
            )

            try:
                async for event in inner:
                    yield event
            except BaseException:
                await inner.aclose()
                raise

            if cancellation_signal.is_set() and context.client_cancelled:
                # A cancelled run drains the inner generator without raising
                # (``_handle_inner_agent`` stops its
                # ``_SignalledIterator`` loop and return normally once the signal fires).
                # Emit nothing here so a caller cannot mistake this for a normal
                # completion; the host server's cancel-aware layer synthesizes the
                # cancelled terminal when the handler returns without one. Gated on
                # ``client_cancelled`` (not just the signal) because steering pressure
                # also sets ``cancellation_signal`` without that cause flag; a steered
                # turn must still drain ``tracker.close()`` and emit its normal terminal
                # below so its partial output is not misreported as a failure.
                return

            for event in tracker.close(final_answer=True, finalize_search=True):
                yield event

            if cancellation_signal.is_set() and context.client_cancelled:
                # Draining ``tracker.close()`` yields events one at a time, and each
                # ``yield`` above suspends this handler until the caller resumes it.
                # A cancellation can arrive during that window, after the earlier check
                # already passed, so it must be rechecked here, immediately before
                # selecting the terminal event. Same ``client_cancelled`` gate as above.
                return

            tracker.discard_pending_citations()
            incomplete_reason = tracker.incomplete_reason
            if tracker.oauth_consent_requested or incomplete_reason is not None:
                yield response_event_stream.emit_incomplete(reason=incomplete_reason, usage=tracker.usage)
            else:
                yield response_event_stream.emit_completed(usage=tracker.usage)
        except Exception as ex:
            for event in tracker.close():
                yield event

            for event in self._emit_failure(
                context.response_id,
                "response production",
                response_event_stream,
                tracker,
                ex,
            ):
                yield event

    async def _preflight_approval_batch(
        self,
        request: CreateResponse,
        context: ResponseContext,
        configuration: _AgentConfiguration | None,
        turn: ParsedHostedAgentRequest[Any] | None,
    ) -> _PreparedApprovalTurn | None:
        """Validate an approval turn before agent initialization or session mutation."""
        if context.is_recovery:
            return None
        raw_input = request.get("input")
        if isinstance(raw_input, str) or (
            isinstance(raw_input, list)
            and all(
                isinstance(item, Mapping) and item.get("type") not in {"mcp_approval_response", "item_reference"}
                for item in raw_input
            )
        ):
            return None
        input_items = await context.get_input_items()
        decisions = [item for item in input_items if item["type"] == "mcp_approval_response"]
        if not decisions:
            return None

        wire_ids = [item["approval_request_id"] for item in decisions]
        if any(not isinstance(wire_id, str) or not wire_id for wire_id in wire_ids) or any(
            type(item["approve"]) is not bool for item in decisions
        ):
            raise _InvalidPromptFailure(ValueError("An approval reply requires its exact ID and a boolean decision."))
        if len(set(wire_ids)) != len(wire_ids):
            raise _InvalidPromptFailure(ValueError("Duplicate approval replies are not allowed."))
        if any(item["type"] == "message" and item.get("role") == "user" for item in input_items):
            raise _InvalidPromptFailure(ValueError("Pending approval replies cannot be mixed with new input."))

        parsed_messages = None if turn is None else normalize_messages(turn.messages)
        if parsed_messages is not None and any(
            message.role == "user"
            and any(
                content.type not in _NATIVE_APPROVAL_CONTENT_TYPES and content.type != "function_result"
                for content in message.contents
            )
            for message in parsed_messages
        ):
            raise _InvalidPromptFailure(ValueError("Pending approval replies cannot be mixed with new input."))
        if request.get("store") is False:
            raise _InvalidPromptFailure(ValueError("Approval continuation requires store=true."))

        session_store = self._agent_session_store_provider.get_store(
            config=self.config, platform_context=get_request_context()
        )
        session_id = context.conversation_id or request.get("previous_response_id")
        session = await session_store.get(session_id) if session_id is not None else None
        if session is None:
            raise _InvalidPromptFailure(ValueError(f"No native pending approval matches {wire_ids[0]!r}."))
        if context.conversation_id is not None:
            _reject_busy_conversation(session)

        approval_ids: dict[str, str] = {}
        loaded_input = await self._load_request_input(
            context,
            session=session,
            configuration=configuration,
            input_messages=parsed_messages,
            input_items=input_items,
            approval_ids=approval_ids,
        )
        reply_ids = [
            content.id
            for message in loaded_input[0]
            for content in message.contents
            if content.type == "function_approval_response"
        ]
        if len(set(reply_ids)) != len(reply_ids):
            raise _InvalidPromptFailure(ValueError("Duplicate approval replies are not allowed."))
        if set(reply_ids) != set(_issued_approval_occurrences(session)):
            raise _InvalidPromptFailure(
                ValueError("Answer exactly the complete pending approval request batch that was issued.")
            )
        return _PreparedApprovalTurn(
            session=session,
            session_store=session_store,
            input=loaded_input,
            decisions=_approval_decision_candidates(
                session,
                decisions,
                approval_ids,
                response_id=context.response_id,
                approver_user_id=get_request_context().user_id,
            ),
        )

    async def _reject_results_for_approval_calls(
        self,
        request: CreateResponse,
        context: ResponseContext,
        turn: ParsedHostedAgentRequest[Any] | None,
        approval_turn: _PreparedApprovalTurn | None,
    ) -> None:
        """Reject a parsed tool result for a call that the host runs only after its approval.

        Approvals are host authority with either parser: the caller sends the decision, not the result.
        Only a parser can accept a tool result from the caller. This runs before the host saves a session
        for the response, so a later turn cannot continue from the rejected response and replay its input.
        """
        if turn is None or context.is_recovery:
            return
        result_call_ids = {
            content.call_id
            for message in normalize_messages(turn.messages)
            for content in message.contents
            if content.call_id is not None and content.type.endswith("_result")
        }
        if not result_call_ids:
            return
        if approval_turn is not None:
            session = approval_turn.session
        else:
            # The session that owns the history holds the pending approvals, also for an unstored turn.
            session_id = context.conversation_id or request.get("previous_response_id")
            if session_id is None:
                return
            session_store = self._agent_session_store_provider.get_store(
                config=self.config, platform_context=get_request_context()
            )
            session = await session_store.get(session_id)
        if any(
            pending.function_call is not None and pending.function_call.call_id in result_call_ids
            for pending in _load_pending_approval_requests(session).values()
        ):
            raise _InvalidPromptFailure(
                ValueError("A tool call that waits for approval cannot be answered with a tool result.")
            )

    async def _load_request_input(
        self,
        context: ResponseContext,
        *,
        session: AgentSession | Awaitable[AgentSession] | None,
        configuration: _AgentConfiguration | None,
        input_messages: list[Message] | None,
        input_items: Sequence[Item] | None = None,
        approval_ids: dict[str, str] | None = None,
    ) -> tuple[list[Message], Sequence[Item], list[Message] | None]:
        """Bind current wire approvals once and combine them with parsed input.

        When ``approval_ids`` is given, it receives the bound caller-facing to native approval IDs.
        """
        if input_items is None:
            input_items = await context.get_input_items()
        if input_messages is None:
            # Recovered requests and SDK-resolved input bypass the HTTP preflight.
            try:
                _validate_default_input_items(input_items)
            except ValueError as exc:
                raise _InvalidPromptFailure(exc) from None
        resolved_session = await session if inspect.isawaitable(session) else session
        uses_agent_server_history = (
            configuration.agent_server_history if configuration is not None else self._uses_agent_server_history
        )
        wire_ids: list[str] = []
        for input_item in input_items:
            if input_item["type"] == "mcp_approval_response":
                wire_ids.append(input_item["approval_request_id"])
            elif input_item["type"] == "mcp_approval_request":
                wire_ids.append(input_item["id"])
        if approval_ids is None:
            approval_ids = {}
        if wire_ids:
            # Use the SDK's scoped exact-item lookup rather than capped model history.
            provider = context._provider  # pyright: ignore[reportPrivateUsage]
            if provider is None or resolved_session is None:
                raise _InvalidPromptFailure(ValueError("Approval continuation requires a stored native session."))
            stored_items = await provider.get_items(wire_ids, context=context.platform_context)
            for wire_id, item in zip(wire_ids, stored_items, strict=True):
                if item is None or item["type"] != "mcp_approval_request" or item["id"] != wire_id:
                    raise _InvalidPromptFailure(ValueError(f"No native pending approval matches {wire_id!r}."))
                try:
                    approval_ids[wire_id] = _native_approval_id(cast(Mapping[str, Any], item), session=resolved_session)
                except _PublicResponseFailure as exc:
                    raise _InvalidPromptFailure(exc.error, exc.public_message) from None
        original_messages = _items_to_messages(
            input_items
            if input_messages is None
            else [item for item in input_items if item["type"] in ("mcp_approval_request", "mcp_approval_response")],
            session=resolved_session,
            approval_ids=approval_ids,
            include_hosted_approval_requests=uses_agent_server_history,
            mcp_approval_ids=_inbound_mcp_approval_ids(resolved_session),
        )
        if input_messages is None:
            return original_messages, input_items, None

        native_controls = _native_approval_controls(original_messages)
        parsed_application_messages = _without_native_approval_controls(input_messages)
        return [*native_controls, *parsed_application_messages], input_items, parsed_application_messages

    async def _load_request_messages(
        self,
        context: ResponseContext,
        *,
        session: AgentSession | Awaitable[AgentSession] | None = None,
        configuration: _AgentConfiguration | None = None,
        input_messages: list[Message] | None = None,
        prepared_input: tuple[list[Message], Sequence[Item], list[Message] | None] | None = None,
        stored: bool = True,
    ) -> list[Message]:
        """Load the request's input and prior history concurrently, assembled for the run.

        ``input_messages`` replaces this turn's converted input items, for example from ``parse_input``.

        The caller's input items and the conversation history are independent
        storage round-trips with no data dependency, so they are fetched in
        parallel to remove serial latency from the request critical path. The
        history read is only issued when AgentServer is the history source; in
        stateless single-turn requests it short-circuits without a round-trip.

        Returns the messages already ordered as model input (history precedes
        input), so the message-ordering rule lives only here and callers do not
        need to know the storage-result ordering. If either read fails, the
        sibling task is cancelled and drained so no storage read is orphaned.
        """
        uses_agent_server_history = (
            configuration.agent_server_history if configuration is not None else self._uses_agent_server_history
        )

        async def _load_input() -> tuple[list[Message], Sequence[Item], list[Message] | None]:
            if prepared_input is not None:
                return prepared_input
            return await self._load_request_input(
                context, session=session, configuration=configuration, input_messages=input_messages
            )

        async def _load_history() -> Sequence[OutputItem]:
            if not uses_agent_server_history:
                return ()
            return await context.get_history()

        input_task = asyncio.ensure_future(_load_input())
        history_task = asyncio.ensure_future(_load_history())
        try:
            (loaded_input, current_input_items, parsed_application_messages), history_items = await asyncio.gather(
                input_task, history_task
            )
        except BaseException:
            # gather surfaces the first failure without cancelling the sibling, and a
            # cancellation of this coroutine must not leave either read running. Cancel
            # both and await them so no storage operation is orphaned after we unwind.
            input_task.cancel()
            history_task.cancel()
            await asyncio.gather(input_task, history_task, return_exceptions=True)
            raise
        resolved_session = await session if inspect.isawaitable(session) else session
        state = resolved_session.state if resolved_session is not None else {}
        history_state = state
        rejected_ids: set[str] | None = None
        history_boundary: str | None = None
        history_session = resolved_session
        if uses_agent_server_history:
            if not stored:
                previous_id = context.request.get("previous_response_id") if context.request else None
                history_session_id = context.conversation_id or previous_id
                if isinstance(history_session_id, str):
                    session_store = self._agent_session_store_provider.get_store(
                        config=self.config, platform_context=get_request_context()
                    )
                    history_session = await session_store.get(history_session_id)
                    if history_session is None and isinstance(previous_id, str) and context.conversation_id is None:
                        raise _InvalidPromptFailure(
                            RuntimeError(
                                f"Cannot find an existing agent session for previous_response_id={previous_id}."
                            )
                        )
            history_state = history_session.state if history_session is not None else {}
            history_items, rejected_ids, history_boundary = await _exclude_uncommitted_history(
                context,
                history_items,
                session=history_session,
                current_input_count=len(current_input_items),
                stored=stored,
            )
        raw_parsed_history = cast(Mapping[str, Any], history_state.get(_HOSTED_PARSED_INPUTS_KEY, {}))
        if not isinstance(raw_parsed_history, Mapping) or any(not isinstance(key, str) for key in raw_parsed_history):
            raise _PublicResponseFailure(ValueError("Stored parsed Responses history state is invalid."))
        parsed_history = dict(raw_parsed_history)
        # Keep markers for rejected groups too, so their members stay rejected on later continuations.
        history_item_ids = {item_id for item in history_items if isinstance(item_id := item.get("id"), str)}
        history_items = await _accepted_history_items(
            context, history_items, parsed_history, custom_parser_enabled=self._parse_input is not None
        )
        history_messages = _history_items_to_messages(
            history_items,
            parsed_history,
            custom_parser_enabled=self._parse_input is not None,
            mcp_approval_ids=_inbound_mcp_approval_ids(history_session),
        )
        if rejected_ids is not None and stored:
            state[_HOSTED_REJECTED_HISTORY_IDS_KEY] = sorted(rejected_ids)
        if history_boundary is not None and stored:
            state[_HOSTED_HISTORY_BOUNDARY_KEY] = history_boundary
        parsed_history = {item_id: marker for item_id, marker in parsed_history.items() if item_id in history_item_ids}
        if parsed_history or _HOSTED_PARSED_INPUTS_KEY in state:
            state[_HOSTED_PARSED_INPUTS_KEY] = parsed_history
        if parsed_application_messages is not None and uses_agent_server_history and stored:
            if resolved_session is None:
                raise _PublicResponseFailure(ValueError("Parsed host-managed history requires a stored session."))
            persisted_input_items = await _load_persisted_response_input_items(context, len(current_input_items))
            _record_parsed_input_history(persisted_input_items, context.response_id, parsed_application_messages, state)
        return [*history_messages, *loaded_input]

    async def _handle_inner_agent(
        self,
        request: CreateResponse,
        context: ResponseContext,
        response_event_stream: ResponseEventStream,
        tracker: _OutputItemTracker,
        cancellation_signal: asyncio.Event,
        agent: SupportsAgentRun,
        configuration: _AgentConfiguration,
        turn: ParsedHostedAgentRequest[Any] | None,
        approval_turn: _PreparedApprovalTurn | None,
    ) -> AsyncGenerator[ResponseStreamEvent | ResponseCheckpointEvent]:
        """Handle a regular (non-workflow) agent.

        The response stream, tracker, and opening lifecycle events are produced
        by :meth:`_handle_response`, which also converts any raised exception
        into a terminal ``response.failed`` event (draining the tracker so the
        SSE stream stays well-formed).
        """
        provider_background = self._background_source == "inference_service" and request.get("background") is True
        if context.is_recovery and not provider_background:
            raise RuntimeError("A non-resumable agent cannot be replayed after a process crash.")

        stored = request.get("store") is not False
        approval_decisions = () if approval_turn is None else approval_turn.decisions

        request_messages_task: asyncio.Task[list[Message]] | None = None
        conversation_already_committed = False
        try:
            if not stored:
                if not isinstance(agent, RawAgent):
                    raise _PublicResponseFailure(
                        RuntimeError(
                            "store=false cannot guarantee that a custom agent will disable inner storage; "
                            "use a RawAgent or store=true."
                        )
                    )
                continuation_defaults = [
                    name
                    for name in (
                        "conversation_id",
                        "previous_response_id",
                        "conversation",
                        "continuation_token",
                        "response_id",
                    )
                    if agent.default_options.get(name) is not None
                ]
                if continuation_defaults:
                    raise RuntimeError(
                        "store=false cannot use developer defaults for downstream service continuation: "
                        + ", ".join(continuation_defaults)
                    )
                if any(
                    isinstance(provider, HistoryProvider)
                    and not isinstance(provider, InMemoryHistoryProvider)
                    and (provider.store_inputs or provider.store_context_messages or provider.store_outputs)
                    for provider in agent.context_providers
                ):
                    raise _PublicResponseFailure(
                        RuntimeError(
                            "store=false cannot prevent an external HistoryProvider from persisting responses. "
                            "Use an InMemoryHistoryProvider or store=true."
                        )
                    )
                if self._history_source == "agent_managed":
                    stores_by_default = getattr(cast(Any, agent).client, "STORES_BY_DEFAULT", None)
                    if not isinstance(stores_by_default, bool):
                        raise RuntimeError(
                            "store=false with history_source='agent_managed' requires a client declaring "
                            "STORES_BY_DEFAULT; "
                            "select history_source='host_managed' or 'inference_service', or use store=true."
                        )
                    if not stores_by_default and agent.default_options.get("store") is True:
                        raise RuntimeError(
                            "store=false with history_source='agent_managed' cannot safely override a storing "
                            "default on a client that does not declare storage support."
                        )

            platform_context = get_request_context()
            previous_response_id = request.get("previous_response_id")
            session_load_id = (
                context.response_id
                if context.is_recovery and provider_background
                else context.conversation_id or previous_response_id
            )
            if not stored and session_load_id is not None and self._history_source == "inference_service":
                raise _InvalidPromptFailure(
                    ValueError(
                        "store=false cannot resume service-managed history; start a new one-shot request "
                        "or use history_source='host_managed' or 'agent_managed'."
                    )
                )
            session_store = (
                approval_turn.session_store
                if approval_turn is not None
                else (
                    self._agent_session_store_provider.get_store(config=self.config, platform_context=platform_context)
                    if stored or (session_load_id is not None and self._history_source == "agent_managed")
                    else None
                )
            )

            session_ready: asyncio.Future[AgentSession] = asyncio.get_running_loop().create_future()
            if not (context.is_recovery and provider_background):
                request_messages_task = asyncio.ensure_future(
                    self._load_request_messages(
                        context,
                        session=session_ready,
                        configuration=configuration,
                        input_messages=None if turn is None else normalize_messages(turn.messages),
                        prepared_input=None if approval_turn is None else approval_turn.input,
                        stored=stored,
                    )
                )
            session = (
                approval_turn.session
                if approval_turn is not None
                else (
                    await session_store.get(session_load_id)
                    if session_store is not None and session_load_id is not None
                    else None
                )
            )
            if session is None:
                if context.is_recovery and provider_background:
                    raise _PublicResponseFailure(
                        RuntimeError("Provider background was interrupted before its continuation token was stored.")
                    )
                if stored and previous_response_id is not None and context.conversation_id is None:
                    raise _InvalidPromptFailure(
                        RuntimeError(
                            f"Cannot find an existing agent session for previous_response_id={previous_response_id}."
                        )
                    )
                session = agent.create_session()
            if (
                stored
                and session_store is not None
                and not context.is_recovery
                and await session_store.get(context.response_id) is not None
            ):
                # The SDK reserves a response ID only while its execution or replay is retained. A later
                # request reusing a caller-supplied ID must fail here, before the agent and its tools run,
                # rather than at the create-if-absent snapshot write after them.
                raise _InvalidPromptFailure(
                    ValueError("A stored response with this response ID already exists; use a new response ID.")
                )
            session_ready.set_result(session)
            approval_decisions = () if approval_turn is None else approval_turn.decisions
            _stage_approval_decisions(session, approval_decisions, response_id=context.response_id)
            tracker.set_approval_wire_ids(
                _outbound_approval_ids(session, approval_decisions, response_id=context.response_id)
            )
            provider_state = session.state.get(_HOSTED_PROVIDER_STATE_KEY)
            if context.conversation_id is not None:
                if context.is_recovery and provider_background:
                    if session_store is None:
                        raise RuntimeError("Provider background recovery requires agent session storage.")
                    head = await session_store.get(context.conversation_id)
                    conversation_already_committed = (
                        head is not None
                        and head.state.get(_HOSTED_CONVERSATION_CLAIM_KEY) is None
                        and head.state.get(_HOSTED_CONVERSATION_COMMITTED_KEY) == context.response_id
                        and isinstance(provider_state, Mapping)
                        and cast(Mapping[str, Any], provider_state).get("completed") is True
                    )
                    if not conversation_already_committed and (
                        head is None or head.state.get(_HOSTED_CONVERSATION_CLAIM_KEY) != context.response_id
                    ):
                        raise _PublicResponseFailure(
                            RuntimeError(
                                "Cannot recover provider background: the service-backed conversation claim "
                                "is no longer held by this response."
                            )
                        )
                else:
                    _reject_busy_conversation(session)
            if not stored and self._history_source == "agent_managed" and session.service_session_id is not None:
                raise _PublicResponseFailure(
                    ValueError(
                        "store=false cannot continue agent-managed downstream service history; "
                        "start a new one-shot request or use store=true."
                    )
                )
            if (
                not context.is_recovery
                and provider_state is not None
                and (
                    not isinstance(provider_state, Mapping)
                    or cast(Mapping[str, Any], provider_state).get("completed") is not True
                )
            ):
                raise _ConversationLockedFailure(
                    ValueError("A provider background response must complete before the next turn.")
                )
            if previous_response_id is not None and context.conversation_id is None and not context.is_recovery:
                if session.service_session_id is not None and session.state.get(_HOSTED_SOURCE_CONVERSATION_KEY):
                    raise _InvalidPromptFailure(
                        ValueError("A service-managed downstream conversation cannot be forked.")
                    )
                if (
                    stored
                    and self._history_source in ("inference_service", "agent_managed")
                    and session.service_session_id is not None
                    and session.state.get(_HOSTED_SERVICE_CHILD_KEY)
                ):
                    raise _InvalidPromptFailure(ValueError("A service-managed downstream response cannot be forked."))
        except BaseException as ex:
            # Session preparation failed (or the request was cancelled / the stream closed —
            # neither of which is an Exception). Cancel and drain the in-flight message-loading
            # task so it is not orphaned, and log only ordinary failures.
            if request_messages_task is not None:
                request_messages_task.cancel()
                with suppress(BaseException):
                    await request_messages_task
            if isinstance(ex, Exception):
                _log_response_failure("state storage preparation", context.response_id, ex)
            raise

        request_failure: Exception | None = None
        save_failure: Exception | None = None
        request_interrupted = False

        try:
            if configuration.agent_server_history:
                session.state.pop(_HOSTED_RESPONSES_HISTORY_SOURCE_ID, None)
                # A restored service ID belongs to the downstream model service. Replaying the
                # AgentServer transcript while resuming that service history would duplicate every
                # prior turn, so AgentServer-history mode always starts the model call statelessly.
                session.service_session_id = None

            messages = await request_messages_task if request_messages_task is not None else []
            run_kwargs: dict[str, Any] = {
                "messages": messages,
                "session": session,
            }
            chat_options = cast(ChatOptions[Any], {} if turn is None else dict(turn.options))
            are_options_set = bool(chat_options)
            if configuration.agent_server_history:
                if configuration.client_stores_by_default:
                    # The response provider already owns the transcript used for this run. Keep a
                    # storing downstream service stateless so it cannot become a second history source.
                    chat_options["store"] = False
                else:
                    # Do not pass a storage option to clients that do not advertise support for it.
                    chat_options.pop("store", None)
            elif self._history_source == "inference_service":
                chat_options["store"] = stored
                if not stored:
                    session.service_session_id = None
            elif (
                not stored
                and isinstance(agent, RawAgent)
                and (
                    getattr(cast(Any, agent).client, "STORES_BY_DEFAULT", False)
                    or agent.default_options.get("store") is not None
                )
            ):
                chat_options["store"] = False

            if isinstance(agent, RawAgent) or are_options_set:
                run_kwargs["options"] = chat_options

            if previous_response_id is not None and context.conversation_id is None and not context.is_recovery:
                if (
                    stored
                    and self._history_source in ("inference_service", "agent_managed")
                    and session.service_session_id is not None
                ):
                    if session_store is None:
                        raise RuntimeError("Service history requires agent session storage.")
                    session.state[_HOSTED_SERVICE_CHILD_KEY] = context.response_id
                    try:
                        await _set_agent_session(session_store, previous_response_id, session)
                    finally:
                        session.state.pop(_HOSTED_SERVICE_CHILD_KEY, None)
                session.state.pop(_HOSTED_SOURCE_CONVERSATION_KEY, None)

            if not context.is_recovery:
                session.state.pop(_HOSTED_PROVIDER_STATE_KEY, None)
                session.state.pop(_HOSTED_CONVERSATION_COMMITTED_KEY, None)

            if (
                stored
                and context.conversation_id is not None
                and not configuration.agent_server_history
                and not conversation_already_committed
            ):
                if session_store is None:
                    raise RuntimeError("Service history requires agent session storage.")
                # The scoped store's conditional write must succeed before the provider can
                # mutate its linear thread; a losing turn never reaches agent.run().
                session.state[_HOSTED_CONVERSATION_CLAIM_KEY] = context.response_id
                try:
                    await _set_agent_session(session_store, context.conversation_id, session)
                finally:
                    session.state.pop(_HOSTED_CONVERSATION_CLAIM_KEY, None)

            inner_stream: ResponseStream[AgentResponseUpdate, AgentResponse[Any]] | None = None
            updates: _SignalledIterator[AgentResponseUpdate] | None = None
            deferred_updates: list[AgentResponseUpdate] = []
            deferred_bytes = 0
            streamed_usage = False
            # Calls that the agent asks the caller to run. Only a host with ``parse_input`` can accept their results.
            caller_run_calls: set[str] = set()

            async def publish_updates(
                update_batch: Sequence[AgentResponseUpdate],
                *,
                complete_message: bool = False,
                usage_already_recorded: bool = False,
            ) -> AsyncGenerator[ResponseStreamEvent]:
                projected_updates = list(update_batch)
                if self._parse_input is None:
                    _track_caller_run_calls(caller_run_calls, update_batch)
                approval_wire_ids: dict[str, str] = {}
                approval_locations = [
                    (update_index, content_index, content)
                    for update_index, update in enumerate(update_batch)
                    for content_index, content in enumerate(update.contents)
                    if content.type == "function_approval_request"
                ]
                if approval_locations:
                    if not stored or session_store is None:
                        raise _InvalidPromptFailure(
                            ValueError("Approval and user-input continuation requires store=true.")
                        )
                    try:
                        recorded_requests = _record_emitted_approvals(
                            session, [request for _, _, request in approval_locations]
                        )
                    except _ApprovalOutputError as exc:
                        raise _PublicResponseFailure(ValueError(str(exc))) from None
                    projected_requests: dict[tuple[int, int], Content] = {}
                    approval_aliases = _approval_aliases(session) or {}
                    for (update_index, content_index, request), (recorded, occurrence_id) in zip(
                        approval_locations, recorded_requests, strict=True
                    ):
                        native_id = cast(str, recorded.id)
                        projection = copy(request)
                        projection.id = _encode_native_approval_id(native_id, occurrence_id)
                        projected_requests[update_index, content_index] = projection
                        # Record the caller-facing ID so the create route can validate replies before streaming.
                        wire_id = IdGenerator.new_mcp_approval_request_item_id(context.response_id)
                        approval_wire_ids[projection.id] = wire_id
                        approval_aliases[wire_id] = {"request_id": native_id, "occurrence_id": occurrence_id}

                    for update_index in {location[0] for location in approval_locations}:
                        projected_update = copy(update_batch[update_index])
                        projected_update.contents = [
                            projected_requests.get((update_index, content_index), content)
                            for content_index, content in enumerate(update_batch[update_index].contents)
                        ]
                        projected_updates[update_index] = projected_update
                    _store_approval_aliases(session, approval_aliases)
                    await _set_agent_session(session_store, context.response_id, session)
                    if context.conversation_id is not None and not conversation_already_committed:
                        if not configuration.agent_server_history:
                            session.state[_HOSTED_CONVERSATION_CLAIM_KEY] = context.response_id
                        try:
                            await _set_agent_session(session_store, context.conversation_id, session)
                        finally:
                            session.state.pop(_HOSTED_CONVERSATION_CLAIM_KEY, None)
                for projected_update in projected_updates:
                    async for event in tracker.handle_update(
                        projected_update,
                        complete_message=complete_message,
                        approval_session_id=session.session_id,
                        approval_wire_ids=approval_wire_ids or None,
                        usage_already_recorded=usage_already_recorded,
                    ):
                        yield event

            async def publish_update(
                update: AgentResponseUpdate, *, complete_message: bool = False
            ) -> AsyncGenerator[ResponseStreamEvent]:
                async for event in publish_updates(
                    [update], complete_message=complete_message, usage_already_recorded=True
                ):
                    yield event

            if provider_background:
                if session_store is None or not isinstance(agent, RawAgent):
                    raise RuntimeError("Provider background requires a stored Microsoft Agent Framework agent session.")
                output_count = _hosted_internal_metadata(response_event_stream).get(
                    _HOSTED_PROVIDER_OUTPUT_COUNT_KEY, 0
                )
                if type(output_count) is not int or output_count < 0:
                    raise RuntimeError("The persisted provider output cursor is invalid.")
                responses = self._provider_background_responses(
                    agent=cast(RawAgent[ChatOptions[Any]], agent),
                    messages=messages,
                    session=session,
                    session_store=session_store,
                    options=chat_options,
                    context=context,
                    cancellation_signal=cancellation_signal,
                    emitted_output_count=output_count,
                )
                async with aclosing(responses):
                    async for response, output_count in responses:
                        response_updates = list(_agent_response_updates(response, context.response_id))
                        if context.shutdown.is_set() or cancellation_signal.is_set():
                            continue
                        async for event in publish_updates(response_updates, complete_message=True):
                            yield event
                        if context.shutdown.is_set() or cancellation_signal.is_set():
                            continue
                        # Unfinished provider outputs end at a function result, so text is still
                        # active here only when it ends the finished answer.
                        for event in tracker.close(final_answer=True):
                            yield event
                        private_metadata = _hosted_internal_metadata(response_event_stream)
                        private_metadata[_HOSTED_PROVIDER_OUTPUT_COUNT_KEY] = output_count
                        private_metadata[_HOSTED_PROVIDER_USAGE_KEY] = tracker.usage_details
                        if self._background_recovery:
                            yield response_event_stream.checkpoint()
            else:
                inner_stream = agent.run(stream=True, **run_kwargs)  # type: ignore[reportUnknownMemberType]
                updates = _SignalledIterator(inner_stream, context.shutdown, cancellation_signal)
                async with aclosing(updates):
                    async for update in updates:
                        for content in update.contents:
                            if content.type == "usage" and _has_token_usage(content.usage_details):
                                tracker.record_usage(content)
                                streamed_usage = True
                        if not stored and any(
                            content.type in ("function_approval_request", "oauth_consent_request")
                            or content.user_input_request
                            for content in update.contents
                        ):
                            if any(content.type == "oauth_consent_request" for content in update.contents):
                                raise _InvalidPromptFailure(
                                    ValueError("OAuth consent continuation requires store=true.")
                                )
                            raise _InvalidPromptFailure(
                                ValueError("Approval and user-input continuation requires store=true.")
                            )
                        if deferred_updates or any(
                            content.type == "function_approval_request" for content in update.contents
                        ):
                            # Native providers can record approval authority only after their stream
                            # finishes. Keep subsequent output ordered behind that approval.
                            if len(deferred_updates) >= _MAX_DEFERRED_APPROVAL_UPDATES:
                                raise _PublicResponseFailure(
                                    ValueError("Deferred approval output exceeds the update-count limit.")
                                )
                            update_bytes = len(
                                update.to_json(ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
                                    "utf-8"
                                )
                            )
                            if deferred_bytes + update_bytes > _MAX_DEFERRED_APPROVAL_BYTES:
                                raise _PublicResponseFailure(
                                    ValueError("Deferred approval output exceeds the serialized-size limit.")
                                )
                            deferred_bytes += update_bytes
                            deferred_updates.append(update)
                        else:
                            async for event in publish_update(update):
                                yield event
            if inner_stream is not None and isinstance(updates, _SignalledIterator) and not updates.signalled:
                final = await inner_stream.get_final_response()
                if not streamed_usage and final.usage_details is not None and _has_token_usage(final.usage_details):
                    tracker.record_usage(Content.from_usage(final.usage_details))
                if final.continuation_token is not None and final.finish_reason is None:
                    raise RuntimeError(
                        "The inner agent returned an unfinished provider response; "
                        "configure background_source='inference_service' with history_source='inference_service' "
                        "to resume it."
                    )
                async for event in publish_updates(deferred_updates, usage_already_recorded=True):
                    yield event
            if caller_run_calls and not cancellation_signal.is_set() and not context.shutdown.is_set():
                # Default input rejects the result of such a call, so the caller could never continue this turn.
                raise _PublicResponseFailure(RuntimeError(_CALLER_RUN_TOOL_WITHOUT_PARSER_MESSAGE))
        except (asyncio.CancelledError, GeneratorExit):
            request_interrupted = True
            raise
        except Exception as ex:
            request_failure = ex
            _log_response_failure("agent execution", context.response_id, ex)
        finally:
            if configuration.hosted_history:
                session.state.pop(_HOSTED_RESPONSES_HISTORY_SOURCE_ID, None)
            if not provider_background and not context.is_recovery:
                session.state.pop(_HOSTED_PROVIDER_STATE_KEY, None)

            # Never persist a session that could resume an inner response contrary to the
            # history mode or the caller's explicit storage decision.
            stored_output_violation = (
                self._history_source == "host_managed" or not stored
            ) and session.service_session_id is not None
            if stored_output_violation:
                misconfigured = RuntimeError(
                    "The agent's chat client stored this turn server-side despite store=False for the inner model. "
                    "Configure the client to honor store=False, or use history_source='inference_service' "
                    "with store=true."
                )
                _log_response_failure("stored output validation", context.response_id, misconfigured)
                if request_failure is None and not request_interrupted:
                    request_failure = _PublicResponseFailure(misconfigured)
            if (
                self._history_source == "inference_service"
                and stored
                and _HOSTED_PROVIDER_STATE_KEY not in session.state
                and session.service_session_id is None
                and request_failure is None
                and not request_interrupted
                and not (cancellation_signal.is_set() and context.client_cancelled)
            ):
                request_failure = RuntimeError(
                    "history_source='inference_service' requires the chat client to return a service continuation ID."
                )
            try:
                provider_state = session.state.get(_HOSTED_PROVIDER_STATE_KEY)
                final_provider_state = not provider_background or (
                    request_failure is None
                    and not request_interrupted
                    and not (cancellation_signal.is_set() and context.client_cancelled)
                    and (
                        provider_state is None
                        or (
                            isinstance(provider_state, Mapping)
                            and cast(Mapping[str, Any], provider_state).get("completed") is True
                        )
                    )
                )
                superseded_by_steering = bool(self._host_options and self._host_options.steerable_conversations) and (
                    cancellation_signal.is_set() and not context.client_cancelled and not context.shutdown.is_set()
                )
                if stored and session_store is not None and not stored_output_violation and final_provider_state:
                    if context.conversation_id is not None:
                        session.state[_HOSTED_SOURCE_CONVERSATION_KEY] = context.conversation_id
                    _record_approval_decisions(
                        session,
                        approval_decisions,
                        response_id=context.response_id,
                        finalize=True,
                    )
                    aliases = _approval_aliases(session)
                    if aliases is not None:
                        _store_approval_aliases(session, aliases)
                    await _set_agent_session(session_store, context.response_id, session)
                    if (
                        context.conversation_id is not None
                        and not conversation_already_committed
                        and not superseded_by_steering
                        and not request_interrupted
                        and request_failure is None
                        and (
                            configuration.agent_server_history
                            or (not cancellation_signal.is_set() and not context.shutdown.is_set())
                        )
                    ):
                        if provider_background:
                            session.state.pop(_HOSTED_PROVIDER_STATE_KEY, None)
                        session.state[_HOSTED_CONVERSATION_COMMITTED_KEY] = context.response_id
                        await _set_agent_session(session_store, context.conversation_id, session)
            except Exception as save_error:
                save_failure = save_error
                if request_interrupted:
                    message = "Failed to persist the Agent Framework session while unwinding an interrupted request"
                elif request_failure is not None:
                    message = "Failed to persist the Agent Framework session after an agent failure"
                else:
                    message = "Failed to persist the Agent Framework session after a successful request"
                _log_response_failure(message, context.response_id, save_error)

        if request_failure is not None and save_failure is not None:
            raise RuntimeError(
                f"Agent request failed: {str(request_failure) or type(request_failure).__name__}; "
                f"session persistence also failed: {str(save_failure) or type(save_failure).__name__}"
            )
        elif request_failure is not None:
            raise request_failure
        elif save_failure is not None:
            raise save_failure

    async def _provider_background_responses(
        self,
        *,
        agent: RawAgent[ChatOptions[Any]],
        messages: list[Message],
        session: AgentSession,
        session_store: SessionStore,
        options: ChatOptions[Any],
        context: ResponseContext,
        cancellation_signal: asyncio.Event,
        emitted_output_count: int,
    ) -> AsyncGenerator[tuple[AgentResponse[Any], int]]:
        """Persist polling output with its private token and replay uncheckpointed output on recovery."""
        outputs: list[dict[str, Any]] = []

        async def proceed(*, has_token: bool) -> bool:
            if cancellation_signal.is_set() and context.client_cancelled:
                if not has_token:
                    logger.warning(
                        "Provider background submission was cancelled before a token was saved; "
                        "remote work may continue."
                    )
                return False
            if context.shutdown.is_set():
                if has_token and self._background_recovery:
                    await context.exit_for_recovery()
                if has_token:
                    raise RuntimeError("Provider background recovery requires background_recovery=True.")
                raise _PublicResponseFailure(
                    RuntimeError(
                        "Provider background submission stopped before its token was saved; cannot safely retry it."
                    )
                )
            if cancellation_signal.is_set():
                raise RuntimeError("Provider background was interrupted without a client cancellation.")
            return True

        async def run_provider(
            options: ChatOptions[Any], *, input_messages: list[Message] | None, phase: Literal["submit", "poll"]
        ) -> AgentResponse[Any]:
            try:
                response = await agent.run(input_messages, session=session, options=options)
            except Exception as exc:
                logger.warning("Inner provider background %s failed (%s).", phase, type(exc).__name__)
                raise RuntimeError(f"Inner provider background {phase} failed; inspect the host logs.") from exc
            _record_approval_decisions(session, response_id=context.response_id)
            return response

        async def save_private_state() -> None:
            try:
                await session_store.set(context.response_id, session)
            except Exception as exc:
                logger.warning("Private provider background state save failed (%s).", type(exc).__name__)
            else:
                return
            raise RuntimeError("Could not save private provider background state; inspect the host logs.")

        def record_output(response: AgentResponse[Any]) -> None:
            messages = response.messages
            if response.continuation_token is not None:
                # A tool loop prefixes completed calls/results to the unfinished model
                # response. Retain that prefix, not partial output that polling will repeat.
                for index in range(len(messages) - 1, -1, -1):
                    message = messages[index]
                    last_result = next(
                        (
                            offset
                            for offset in range(len(message.contents) - 1, -1, -1)
                            if message.contents[offset].type == "function_result"
                        ),
                        None,
                    )
                    if last_result is not None:
                        completed_message = copy(message)
                        completed_message.contents = message.contents[: last_result + 1]
                        messages = [*messages[:index], completed_message]
                        break
                else:
                    return
            serialized_messages: list[Message] = []
            for message in messages:
                contents: list[Content] = []
                changed = False
                for content in message.contents:
                    native_approval_id = (
                        _mcp_approval_request_id(content) if content.type == "mcp_server_tool_call" else None
                    )
                    if (
                        native_approval_id is not None
                        and content.additional_properties.get("approval_request_id") != native_approval_id
                    ):
                        content = copy(content)
                        content.additional_properties = {
                            **content.additional_properties,
                            "approval_request_id": native_approval_id,
                        }
                        changed = True
                    contents.append(content)
                if changed:
                    message = copy(message)
                    message.contents = contents
                    if isinstance(message, LabeledMessage):
                        message.content = contents
                serialized_messages.append(message)
            outputs.append(
                AgentResponse(
                    messages=serialized_messages,
                    usage_details=response.usage_details,
                    finish_reason=FinishReason(response.finish_reason) if response.finish_reason is not None else None,
                ).to_dict()
            )

        async def pending_outputs() -> AsyncGenerator[tuple[AgentResponse[Any], int]]:
            nonlocal emitted_output_count
            while emitted_output_count < len(outputs):
                if not await proceed(has_token=True):
                    return
                yield AgentResponse.from_dict(outputs[emitted_output_count]), emitted_output_count + 1
                if not await proceed(has_token=True):
                    return
                emitted_output_count += 1

        if context.is_recovery:
            saved = session.state.get(_HOSTED_PROVIDER_STATE_KEY)
            if not isinstance(saved, Mapping):
                raise _PublicResponseFailure(
                    RuntimeError("Cannot recover a provider background job without its stored continuation token.")
                )
            saved_payload = cast(Mapping[str, Any], saved)
            if saved_payload.get("outer_response_id") != context.response_id:
                raise _PublicResponseFailure(
                    RuntimeError("Cannot recover a provider background job without its stored continuation token.")
                )
            token = saved_payload.get("continuation_token")
            if not isinstance(token, Mapping):
                raise RuntimeError("The stored provider continuation token is invalid.")
            continuation_token: Mapping[str, Any] = cast(Mapping[str, Any], token)
            saved_outputs = saved_payload.get("outputs", [])
            if not isinstance(saved_outputs, list) or any(
                not isinstance(output, dict) for output in cast(list[object], saved_outputs)
            ):
                raise RuntimeError("The stored provider output is invalid.")
            outputs = cast(list[dict[str, Any]], saved_outputs)
            if emitted_output_count > len(outputs):
                raise RuntimeError("The persisted provider output cursor exceeds its private snapshot.")
            async for output in pending_outputs():
                yield output
            if saved_payload.get("completed") is True and outputs:
                await proceed(has_token=True)
                return
        else:
            if not await proceed(has_token=False):
                return
            completed, first = await _await_before_signal(
                lambda: run_provider(
                    cast(ChatOptions[Any], {**options, "background": True}),
                    input_messages=messages,
                    phase="submit",
                ),
                context.shutdown,
                cancellation_signal,
            )
            if not completed:
                if not await proceed(has_token=False):
                    return
                raise RuntimeError("Provider background submission was interrupted before its token was saved.")
            if first is None:
                raise RuntimeError("The provider did not return a background response.")
            if first.continuation_token is None:
                if not await proceed(has_token=False):
                    return
                yield first, 1
                return
            if not isinstance(first.continuation_token, Mapping):
                raise RuntimeError("The provider returned a continuation token that cannot be persisted.")
            continuation_token = cast(Mapping[str, Any], first.continuation_token)
            if any(message.contents for message in first.messages) or first.usage_details:
                record_output(first)
            session.state[_HOSTED_PROVIDER_STATE_KEY] = {
                "outer_response_id": context.response_id,
                "continuation_token": dict(continuation_token),
                "outputs": outputs,
            }
            await save_private_state()
            async for output in pending_outputs():
                yield output

        while True:
            if not await proceed(has_token=True):
                return
            slept, _ = await _await_before_signal(lambda: asyncio.sleep(2), context.shutdown, cancellation_signal)
            if not slept:
                if not await proceed(has_token=True):
                    return
                raise RuntimeError("Provider background polling was interrupted.")
            if not await proceed(has_token=True):
                return
            completed, current = await _await_before_signal(
                lambda token=continuation_token: run_provider(
                    cast(
                        ChatOptions[Any],
                        {**options, "background": True, "store": True, "continuation_token": token},
                    ),
                    input_messages=None,
                    phase="poll",
                ),
                context.shutdown,
                cancellation_signal,
            )
            if not completed:
                if not await proceed(has_token=True):
                    return
                raise RuntimeError("Provider background polling was interrupted.")
            if current is None:
                raise RuntimeError("The provider did not return a background response.")
            if current.continuation_token is None:
                # Save the completed output with its token before publishing it; recovery
                # replays the uncheckpointed output without invoking the agent again.
                record_output(current)
                session.state[_HOSTED_PROVIDER_STATE_KEY] = {
                    "outer_response_id": context.response_id,
                    "continuation_token": dict(continuation_token),
                    "completed": True,
                    "outputs": outputs,
                }
                await save_private_state()
                async for output in pending_outputs():
                    yield output
                return
            if not isinstance(current.continuation_token, Mapping):
                raise RuntimeError("The provider returned a continuation token that cannot be persisted.")
            if current.continuation_token == continuation_token:
                continue
            if any(message.contents for message in current.messages) or current.usage_details:
                record_output(current)
            continuation_token = cast(Mapping[str, Any], current.continuation_token)
            session.state[_HOSTED_PROVIDER_STATE_KEY] = {
                "outer_response_id": context.response_id,
                "continuation_token": dict(continuation_token),
                "outputs": outputs,
            }
            await save_private_state()
            async for output in pending_outputs():
                yield output

    @staticmethod
    def _emit_failure(
        response_id: str,
        phase: str,
        response_event_stream: ResponseEventStream,
        tracker: _OutputItemTracker | None,
        ex: BaseException,
        *,
        public_message: str | None = None,
    ) -> Generator[ResponseStreamEvent]:
        """Log ``ex`` and yield a terminal ``response.failed`` event.

        Drains any in-progress streaming output item first so the resulting
        SSE stream stays well-formed, then emits ``response.failed`` carrying a
        stable public message unless the caller explicitly supplies a safe
        validation message. Any error raised while draining the tracker is
        logged and otherwise ignored so that the original failure remains the
        terminal failure.
        """
        _log_response_failure(phase, response_id, ex)
        if tracker is not None:
            try:
                yield from tracker.close(finalize_search=True)
            except Exception as close_error:
                _log_response_failure("failed tracker cleanup", response_id, close_error)
            tracker.discard_pending_citations()
        if isinstance(ex, _InvalidPromptFailure):
            code = "invalid_prompt"
        elif isinstance(ex, _ConversationLockedFailure):
            code = _CONVERSATION_LOCKED_CODE
        else:
            code = "server_error"
        if public_message is not None:
            message = public_message
        elif isinstance(ex, _PublicResponseFailure):
            message = ex.public_message
        else:
            message = _PUBLIC_STREAM_FAILURE_MESSAGE
        yield response_event_stream.emit_failed(
            code=code,
            message=message,
            usage=tracker.usage if tracker is not None else None,
        )
