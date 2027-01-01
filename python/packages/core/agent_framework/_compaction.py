# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from contextvars import ContextVar
from itertools import chain
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Literal,
    Protocol,
    TypeAlias,
    cast,
    runtime_checkable,
)

from ._feature_stage import ExperimentalFeature, experimental
from ._sessions import ContextProvider, SessionContext
from ._telemetry import FeatureIndex, mark_feature_used
from ._types import (
    _APPROVAL_REJECTION_RESULT_KEY,  # pyright: ignore[reportPrivateUsage]
    SKILL_CONTEXT_NAME_KEY,
    ChatResponse,
    Content,
    Message,
)

if TYPE_CHECKING:
    from ._clients import SupportsChatGetResponse
    from ._tools import ApprovalMode, FunctionTool

GroupKind: TypeAlias = Literal["system", "user", "assistant_text", "tool_call"]
GROUP_ANNOTATION_KEY = "_group"
GROUP_ID_KEY = "id"
GROUP_KIND_KEY = "kind"
GROUP_INDEX_KEY = "index"
GROUP_HAS_REASONING_KEY = "has_reasoning"
GROUP_TOKEN_COUNT_KEY = "token_count"  # ruff:ignore[hardcoded-password-string] # nosec B105 - compaction metadata key, not a credential
GROUP_TOKEN_COUNT_BASIS_KEY = "token_count_basis"  # ruff:ignore[hardcoded-password-string] # nosec B105 - compaction metadata key, not a credential
# Bumped whenever the token-estimation serialization changes. Cached counts
# stamped with an older basis are recomputed instead of reused: annotations
# survive Message.to_dict()/from_dict() round-trips, so without the basis a
# transcript annotated before a serialization change keeps its stale counts.
TOKEN_COUNT_BASIS_VERSION = 3
EXCLUDED_KEY = "_excluded"
EXCLUDE_REASON_KEY = "_exclude_reason"
SUMMARY_OF_MESSAGE_IDS_KEY = "_summary_of_message_ids"
SUMMARY_OF_GROUP_IDS_KEY = "_summary_of_group_ids"
SUMMARIZED_BY_SUMMARY_ID_KEY = "_summarized_by_summary_id"
_AGENT_COMPACTION_TRIGGER_CONSUMED_KEY = "_agent_compaction_trigger_consumed"
_SKILL_UNLOAD_SELECTION_KEY = "_skill_unload_selection"
_SKILL_CONTEXT_TOOL_NAMES: Final[frozenset[str]] = frozenset({"load_skill", "read_skill_resource"})


logger = logging.getLogger("agent_framework")

# Record live inputs during compaction, not in serialized message annotations.
_SummaryInputs: TypeAlias = dict[int, tuple[Message, tuple[Message, ...]]]
_SUMMARY_INPUTS: ContextVar[_SummaryInputs | None] = ContextVar("_SUMMARY_INPUTS", default=None)


def _record_summary_inputs(summary: Message, inputs: Iterable[Message]) -> None:
    if (bindings := _SUMMARY_INPUTS.get()) is not None:
        bindings[id(summary)] = (summary, tuple(inputs))


_TOOL_CALL_CONTENT_TYPES: Final[set[str]] = {
    "function_call",
    "computer_tool_call",
    "mcp_server_tool_call",
    "code_interpreter_tool_call",
    "shell_tool_call",
    "image_generation_tool_call",
    "search_tool_call",
}


def _deduplicate_origin_session_ids(origin_session_ids: Iterable[str]) -> list[str]:
    """Return origin session IDs in first-seen order without duplicates."""
    unique_origin_session_ids: list[str] = []
    seen_origin_session_ids: set[str] = set()
    for origin_session_id in origin_session_ids:
        if origin_session_id not in seen_origin_session_ids:
            seen_origin_session_ids.add(origin_session_id)
            unique_origin_session_ids.append(origin_session_id)
    return unique_origin_session_ids


def _aggregate_origin_session_ids(messages: Sequence[Message]) -> list[str]:
    """Aggregate origin_session_ids from a sequence of Message objects.

    Extracts origin_session_ids from each message's _attribution and returns
    a deduplicated list preserving first-seen order. Messages without attribution
    or without origin_session_ids are silently skipped.

    Args:
        messages: The Message objects to aggregate provenance from.

    Returns:
        Deduplicated origin_session_ids in first-seen order.
    """
    origin_session_ids: list[str] = []
    for message in messages:
        attribution = message.additional_properties.get("_attribution")
        if not isinstance(attribution, Mapping):
            continue
        origins = attribution.get("origin_session_ids")  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
        if not isinstance(origins, Sequence) or isinstance(origins, str):
            continue
        for origin in cast("Sequence[Any]", origins):
            if isinstance(origin, str):
                origin_session_ids.append(origin)
    return _deduplicate_origin_session_ids(origin_session_ids)


@runtime_checkable
class TokenizerProtocol(Protocol):
    """Protocol for token counters used by token-aware compaction strategies."""

    def count_tokens(self, text: str) -> int:
        """Count tokens for a serialized message payload."""
        ...


@runtime_checkable
class CompactionStrategy(Protocol):
    """Protocol for in-place message compaction strategies.

    Strategies that require local/client-managed message history should expose
    ``requires_client_managed_history = True``. Wrappers and compositions must
    propagate that optional capability from nested strategies.
    """

    async def __call__(self, messages: list[Message]) -> bool:
        """Mutate message annotations and/or list contents in place.

        Assumes caller has already applied grouping annotations (and token
        annotations when required by the strategy).

        Returns:
            True if compaction changed message inclusion or content; otherwise False.
        """
        ...


class CharacterEstimatorTokenizer:
    """Fast heuristic tokenizer using a 4-char/token estimate."""

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)


def _has_content_type(message: Message, content_type: str) -> bool:
    return any(content.type == content_type for content in message.contents)


def _has_tool_call(message: Message) -> bool:
    return any(content.type in _TOOL_CALL_CONTENT_TYPES for content in message.contents)


def _has_reasoning(message: Message) -> bool:
    return _has_content_type(message, "text_reasoning")


def _is_tool_call_assistant(message: Message) -> bool:
    return message.role == "assistant" and _has_tool_call(message)


def _is_reasoning_only_assistant(message: Message) -> bool:
    if message.role != "assistant" or not message.contents:
        return False
    return all(content.type == "text_reasoning" for content in message.contents)


def _approval_request_identity(content: Content) -> str | None:
    """Return the shared identity of an approval request/response wrapper."""
    function_call = getattr(content, "function_call", None)
    identity = getattr(function_call, "call_id", None) or getattr(function_call, "id", None)
    if not isinstance(identity, str) or not identity:
        identity = content.id
    return identity if isinstance(identity, str) and identity else None


def _unambiguous_approval_pairs(messages: Sequence[Message]) -> list[tuple[int, int]]:
    """Pair approval responses with their latest matching request occurrence."""
    unmatched_request_indices: dict[str, list[int]] = {}
    resolved_identities: set[str] = set()
    pairs: list[tuple[int, int]] = []
    for message_index in range(len(messages)):
        message = messages[message_index]
        for content in message.contents:
            if message.role == "assistant" and content.type == "function_approval_request":
                identity = _approval_request_identity(content)
                if identity:
                    unmatched_request_indices.setdefault(identity, []).append(message_index)
            elif content.type == "function_approval_response":
                identity = _approval_request_identity(content)
                candidates = unmatched_request_indices.get(identity) if identity else None
                if candidates and identity is not None and identity not in resolved_identities:
                    pairs.append((candidates[-1], message_index))
                    resolved_identities.add(identity)
    return pairs


def _unambiguous_tool_call_output_pairs(messages: Sequence[Message]) -> list[tuple[int, int]]:
    """Pair tool results and approval requests with unambiguous declaration occurrences."""
    unmatched_declaration_indices: dict[tuple[str, str, str], list[int]] = {}
    pairs: list[tuple[int, int]] = []

    for message_index, message in enumerate(messages):
        if message.role not in ("assistant", "tool"):
            continue
        for content in message.contents:
            if (
                message.role == "assistant"
                and content.type in ("function_call", "computer_tool_call")
                and content.call_id
            ):
                unmatched_declaration_indices.setdefault((content.type, "", content.call_id), []).append(message_index)
                continue
            if (
                message.role == "assistant"
                and content.type == "search_tool_call"
                and content.call_id
                and content.tool_name
            ):
                unmatched_declaration_indices.setdefault(
                    ("search_tool_call", content.tool_name, content.call_id), []
                ).append(message_index)
                continue
            if message.role == "assistant" and content.type == "function_approval_request":
                function_call = getattr(content, "function_call", None)
                call_id = getattr(function_call, "call_id", None)
                candidates = unmatched_declaration_indices.get(("function_call", "", call_id)) if call_id else None
                if candidates is not None and len(candidates) == 1:
                    # The same declaration also owns the later tool result.
                    pairs.append((candidates[0], message_index))
                continue
            if content.type == "search_tool_result":
                if not content.call_id or not content.tool_name:
                    continue
                identity = ("search_tool_call", content.tool_name, content.call_id)
            elif content.type in ("function_result", "computer_tool_result") and content.call_id:
                call_type = "function_call" if content.type == "function_result" else "computer_tool_call"
                identity = (call_type, "", content.call_id)
            else:
                continue
            candidates = unmatched_declaration_indices.get(identity)
            if candidates is None or len(candidates) != 1:
                continue
            pairs.append((candidates.pop(), message_index))
    return pairs


def _ensure_message_ids(
    messages: list[Message], *, id_offset: int = 0, reserved_ids: Iterable[str] | None = None
) -> None:
    existing_ids: set[str] = set(reserved_ids) if reserved_ids is not None else set()
    existing_ids.update(message.message_id for message in messages if message.message_id)
    for index, message in enumerate(messages):
        if message.message_id:
            continue
        candidate = f"msg_{id_offset + index}"
        if candidate in existing_ids:
            counter = id_offset + len(messages)
            candidate = f"msg_{counter}"
            while candidate in existing_ids:
                counter += 1
                candidate = f"msg_{counter}"
        message.message_id = candidate
        existing_ids.add(candidate)


def _group_id_for(message: Message, group_index: int) -> str:
    if message.message_id:
        return f"group_{message.message_id}"
    return f"group_index_{group_index}"


def _link_tool_call_result_spans(messages: Sequence[Message], spans: list[dict[str, Any]]) -> None:
    """Link non-adjacent tool results to unambiguous declaration occurrences."""
    if len(spans) < 2:
        return

    span_by_message_index: dict[int, int] = {}
    for span_index, span in enumerate(spans):
        start_index = int(span["start_index"])
        end_index = int(span["end_index"])
        for message_index in range(start_index, end_index + 1):
            span_by_message_index[message_index] = span_index

    parents = list(range(len(spans)))

    def find(span_index: int) -> int:
        while parents[span_index] != span_index:
            parents[span_index] = parents[parents[span_index]]
            span_index = parents[span_index]
        return span_index

    def union(left: int, right: int) -> bool:
        left_root = find(left)
        right_root = find(right)
        if left_root == right_root:
            return False
        earlier_root = min(left_root, right_root)
        later_root = max(left_root, right_root)
        parents[later_root] = earlier_root
        return True

    linked = False
    pairs = [*_unambiguous_tool_call_output_pairs(messages), *_unambiguous_approval_pairs(messages)]
    for declaration_message_index, result_message_index in pairs:
        declaration_span_index = span_by_message_index[declaration_message_index]
        result_span_index = span_by_message_index[result_message_index]
        if declaration_span_index < result_span_index and union(result_span_index, declaration_span_index):
            linked = True
            if _has_content_type(messages[declaration_message_index], "search_tool_call"):
                spans[result_span_index]["kind"] = spans[declaration_span_index]["kind"]
    if not linked:
        return

    has_reasoning_by_root: dict[int, bool] = {}
    for span_index, span in enumerate(spans):
        root = find(span_index)
        has_reasoning_by_root[root] = has_reasoning_by_root.get(root, False) or bool(span["has_reasoning"])

    for span_index, span in enumerate(spans):
        root = find(span_index)
        span["group_id"] = spans[root]["group_id"]
        span["has_reasoning"] = has_reasoning_by_root[root]


def group_messages(
    messages: list[Message], *, id_offset: int = 0, reserved_ids: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """Compute group spans and metadata for annotation.

    Args:
        messages: The messages (or a slice of them) to group.

    Keyword Args:
        id_offset: Absolute starting index used when auto-assigning ``message_id``
            values, so incremental annotation of a list slice produces ids that
            stay unique across the full list.
        reserved_ids: Message ids that already exist outside ``messages`` (for
            example in a preserved prefix). Auto-assigned ids are guaranteed not
            to collide with these, preventing duplicate ids across the full list.

    Returns:
        Ordered list of lightweight span dicts with keys:
        ``group_id``, ``kind``, ``start_index``, ``end_index``, ``has_reasoning``.
        Non-contiguous function, computer, and native search call/result spans share a group id.
    """
    _ensure_message_ids(messages, id_offset=id_offset, reserved_ids=reserved_ids)
    spans: list[dict[str, Any]] = []
    i = 0
    group_index = 0

    while i < len(messages):
        current = messages[i]

        if current.role == "system":
            spans.append({
                "group_id": _group_id_for(current, group_index),
                "kind": "system",
                "start_index": i,
                "end_index": i,
                "has_reasoning": _has_reasoning(current),
            })
            i += 1
            group_index += 1
            continue

        if current.role == "user":
            spans.append({
                "group_id": _group_id_for(current, group_index),
                "kind": "user",
                "start_index": i,
                "end_index": i,
                "has_reasoning": _has_reasoning(current),
            })
            i += 1
            group_index += 1
            continue

        # Reasoning prefix before an assistant function_call joins the same tool_call group.
        # This includes the OpenAI Responses shape where reasoning and function_call
        # contents are co-located in the same assistant message.
        if _is_reasoning_only_assistant(current):
            prefix_start = i
            j = i
            while j < len(messages) and _is_reasoning_only_assistant(messages[j]):
                j += 1
            if j < len(messages) and _is_tool_call_assistant(messages[j]):
                k = j + 1
                has_reasoning = True
                while k < len(messages) and _is_reasoning_only_assistant(messages[k]):
                    has_reasoning = True
                    k += 1
                while k < len(messages) and messages[k].role == "tool":
                    k += 1
                spans.append({
                    "group_id": _group_id_for(messages[prefix_start], group_index),
                    "kind": "tool_call",
                    "start_index": prefix_start,
                    "end_index": k - 1,
                    "has_reasoning": has_reasoning or _has_reasoning(messages[j]),
                })
                i = k
                group_index += 1
                continue

        if _is_tool_call_assistant(current):
            has_reasoning = _has_reasoning(current)
            k = i + 1
            while k < len(messages) and _is_reasoning_only_assistant(messages[k]):
                has_reasoning = True
                k += 1
            while k < len(messages) and messages[k].role == "tool":
                k += 1
            spans.append({
                "group_id": _group_id_for(current, group_index),
                "kind": "tool_call",
                "start_index": i,
                "end_index": k - 1,
                "has_reasoning": has_reasoning,
            })
            i = k
            group_index += 1
            continue

        if current.role == "tool":
            k = i + 1
            while k < len(messages) and messages[k].role == "tool":
                k += 1
            spans.append({
                "group_id": _group_id_for(current, group_index),
                "kind": "tool_call",
                "start_index": i,
                "end_index": k - 1,
                "has_reasoning": False,
            })
            i = k
            group_index += 1
            continue

        spans.append({
            "group_id": _group_id_for(current, group_index),
            "kind": "assistant_text",
            "start_index": i,
            "end_index": i,
            "has_reasoning": _has_reasoning(current),
        })
        i += 1
        group_index += 1

    _link_tool_call_result_spans(messages, spans)
    return spans


def _coerce_group_kind(value: object) -> GroupKind | None:
    if value == "system":
        return "system"
    if value == "user":
        return "user"
    if value == "assistant_text":
        return "assistant_text"
    if value == "tool_call":
        return "tool_call"
    return None


def _read_group_annotation(message: Message) -> dict[str, Any] | None:
    raw_annotation = _read_group_annotation_raw(message)
    if raw_annotation is None:
        return None

    group_id = raw_annotation.get(GROUP_ID_KEY)
    group_kind = _coerce_group_kind(raw_annotation.get(GROUP_KIND_KEY))
    group_index = raw_annotation.get(GROUP_INDEX_KEY)
    has_reasoning = raw_annotation.get(GROUP_HAS_REASONING_KEY)
    token_count = raw_annotation.get(GROUP_TOKEN_COUNT_KEY)
    if token_count is not None and not isinstance(token_count, int):
        return None
    if (
        not isinstance(group_id, str)
        or group_kind is None
        or not isinstance(group_index, int)
        or not isinstance(has_reasoning, bool)
    ):
        return None

    return raw_annotation


def _read_group_annotation_raw(message: Message) -> dict[str, Any] | None:
    annotation = message.additional_properties.get(GROUP_ANNOTATION_KEY)
    if isinstance(annotation, Mapping):
        return annotation  # type: ignore[reportUnknownVariableType, return-value]
    return None


def _set_group_summarized_by_summary_id(message: Message, summary_id: str) -> None:
    annotation = _read_group_annotation_raw(message)
    if annotation is None:
        annotation = {}
        message.additional_properties[GROUP_ANNOTATION_KEY] = annotation
    annotation[SUMMARIZED_BY_SUMMARY_ID_KEY] = summary_id


def _reconcile_compaction_summaries(  # pyright: ignore[reportUnusedFunction]
    source_messages: list[Message],
    working_messages: Sequence[Message],
    source_message_identities: set[int],
    *,
    message_replacements: Sequence[tuple[Message, Sequence[Message]]] = (),
    warn_on_rejection: bool = False,
) -> None:
    """Reconcile summaries rooted in source-owned messages without persisting unrelated rewrites."""
    # Decide whether to build dependency maps from the messages, not the configured strategy.
    # Middleware or the inner client can insert summaries into the working list, while stale
    # exclusions may remain only on source messages that are no longer in that list.
    if not message_replacements and not any(
        GROUP_ANNOTATION_KEY in message.additional_properties for message in chain(source_messages, working_messages)
    ):
        return

    source_messages_by_identity = {id(message): message for message in source_messages}
    source_messages_by_id: dict[str, list[Message]] = {}
    for source_message in source_messages:
        if source_message.message_id:
            source_messages_by_id.setdefault(source_message.message_id, []).append(source_message)
    source_message_ids = {message.message_id for message in source_messages if message.message_id}

    replacement_messages_by_identity: dict[int, Message] = {}
    replacement_dependencies: dict[int, set[int]] = {}
    for replacement, sources in message_replacements:
        replacement_identity = id(replacement)
        replacement_messages_by_identity[replacement_identity] = replacement
        replacement_dependencies.setdefault(replacement_identity, set()).update(id(source) for source in sources)

    roots_by_identity = {
        source_identity: {source_identity}
        for source_identity in source_message_identities
        if source_identity in source_messages_by_identity
    }
    pending_replacement_identities = set(replacement_dependencies).difference(roots_by_identity)
    while pending_replacement_identities:
        newly_supported_replacements = {
            replacement_identity
            for replacement_identity in pending_replacement_identities
            if replacement_dependencies[replacement_identity]
            and replacement_dependencies[replacement_identity].issubset(roots_by_identity)
        }
        if not newly_supported_replacements:
            break
        for replacement_identity in newly_supported_replacements:
            roots_by_identity[replacement_identity] = set().union(
                *(
                    roots_by_identity[source_identity]
                    for source_identity in replacement_dependencies[replacement_identity]
                )
            )
        pending_replacement_identities.difference_update(newly_supported_replacements)

    resolved_replacement_identities = set(replacement_messages_by_identity).intersection(roots_by_identity)
    superseded_replacement_identities = {
        source_identity
        for replacement_identity in resolved_replacement_identities
        for source_identity in replacement_dependencies[replacement_identity]
        if source_identity in resolved_replacement_identities
    }
    leaf_replacement_identities = resolved_replacement_identities.difference(superseded_replacement_identities)
    required_leaves_by_source_identity: dict[int, set[int]] = {}
    for replacement_identity in leaf_replacement_identities:
        for source_identity in roots_by_identity[replacement_identity]:
            required_leaves_by_source_identity.setdefault(source_identity, set()).add(replacement_identity)

    roots_by_supported_id: dict[str, set[int]] = {}
    leaves_by_supported_id: dict[str, set[int]] = {}
    ambiguous_supported_ids: set[str] = set()

    def add_supported_id(message_id: str, roots: set[int], leaves: set[int]) -> None:
        if message_id in ambiguous_supported_ids:
            return
        existing_roots = roots_by_supported_id.get(message_id)
        existing_leaves = leaves_by_supported_id.get(message_id)
        if existing_roots is not None and (existing_roots != roots or existing_leaves != leaves):
            roots_by_supported_id.pop(message_id, None)
            leaves_by_supported_id.pop(message_id, None)
            ambiguous_supported_ids.add(message_id)
            return
        roots_by_supported_id[message_id] = roots
        leaves_by_supported_id[message_id] = leaves

    for source_message in source_messages:
        if source_message.message_id:
            add_supported_id(source_message.message_id, {id(source_message)}, set())

    resolved_replacements_by_id: dict[str, list[tuple[Message, set[int]]]] = {}
    for replacement_identity, replacement in replacement_messages_by_identity.items():
        roots = roots_by_identity.get(replacement_identity)
        if roots is None or not replacement.message_id:
            continue
        replacement_leaves: set[int] = (
            {replacement_identity} if replacement_identity in leaf_replacement_identities else set()
        )
        add_supported_id(replacement.message_id, roots, replacement_leaves)
        resolved_replacements_by_id.setdefault(replacement.message_id, []).append((replacement, roots))

    candidates: list[tuple[Message, set[str]]] = []
    for message in working_messages:
        if id(message) in source_message_identities:
            continue

        annotation = _read_group_annotation_raw(message)
        if annotation is None:
            continue
        summarized_message_ids: Any = annotation.get(SUMMARY_OF_MESSAGE_IDS_KEY)
        if (
            message.message_id
            and isinstance(summarized_message_ids, list)
            and summarized_message_ids
            and all(isinstance(value, str) for value in cast("list[Any]", summarized_message_ids))
        ):
            candidates.append((message, set(cast("list[str]", summarized_message_ids))))

    dependencies: dict[str, set[str]] = {}
    ambiguous_summary_ids: set[str] = set()
    for message, summary_ids in candidates:
        if not message.message_id:
            continue
        if message.message_id in dependencies:
            ambiguous_summary_ids.add(message.message_id)
            continue
        dependencies[message.message_id] = summary_ids

    resolved_summary_roots: dict[str, set[int]] = {}
    resolved_summary_leaves: dict[str, set[int]] = {}
    pending_summary_ids = set(dependencies).difference(ambiguous_summary_ids)
    while pending_summary_ids:
        newly_supported_summaries: dict[str, tuple[set[int], set[int]]] = {}
        for summary_id in pending_summary_ids:
            dependency_roots: list[set[int]] = []
            dependency_leaves: list[set[int]] = []
            for dependency_id in dependencies[summary_id]:
                if dependency_id in ambiguous_supported_ids:
                    break
                roots: set[int] | None = resolved_summary_roots.get(dependency_id)
                dependency_leaf_ids: set[int] | None = resolved_summary_leaves.get(dependency_id)
                if roots is None:
                    roots = roots_by_supported_id.get(dependency_id)
                    dependency_leaf_ids = leaves_by_supported_id.get(dependency_id)
                if roots is None:
                    break
                dependency_roots.append(roots)
                dependency_leaves.append(dependency_leaf_ids or set())
            else:
                summary_roots: set[int] = set()
                for roots in dependency_roots:
                    summary_roots.update(roots)
                summary_leaves: set[int] = set()
                for leaves in dependency_leaves:
                    summary_leaves.update(leaves)
                existing_roots = roots_by_supported_id.get(summary_id)
                existing_leaves = leaves_by_supported_id.get(summary_id)
                if summary_id not in ambiguous_supported_ids and (
                    existing_roots is None or (existing_roots == summary_roots and existing_leaves == summary_leaves)
                ):
                    newly_supported_summaries[summary_id] = (summary_roots, summary_leaves)

        if not newly_supported_summaries:
            break
        for summary_id, (summary_roots, summary_leaves) in newly_supported_summaries.items():
            resolved_summary_roots[summary_id] = summary_roots
            resolved_summary_leaves[summary_id] = summary_leaves
            roots_by_supported_id[summary_id] = summary_roots
            leaves_by_supported_id[summary_id] = summary_leaves
        pending_summary_ids.difference_update(newly_supported_summaries)

    accepted_ids = {
        summary_id
        for summary_id, summary_roots in resolved_summary_roots.items()
        if all(
            required_leaves_by_source_identity.get(source_identity, set()).issubset(resolved_summary_leaves[summary_id])
            for source_identity in summary_roots
        )
    }

    def nested_summary_ids(summary_id: str) -> set[str]:
        nested_ids: set[str] = set()
        pending_ids = [summary_id]
        while pending_ids:
            current_id = pending_ids.pop()
            for dependency_id in dependencies[current_id]:
                if dependency_id not in resolved_summary_roots or dependency_id in nested_ids:
                    continue
                nested_ids.add(dependency_id)
                pending_ids.append(dependency_id)
        return nested_ids

    consumed_accepted_ids: set[str] = set()
    used_summary_ids = set(accepted_ids)
    for summary_id in accepted_ids:
        nested_ids = nested_summary_ids(summary_id)
        used_summary_ids.update(nested_ids)
        consumed_accepted_ids.update(nested_ids.intersection(accepted_ids))
    endpoint_summary_ids = accepted_ids.difference(consumed_accepted_ids)

    def transfer_summary_exclusions(summary_id: str, durable_summary_id: str, visited_ids: set[str]) -> None:
        if summary_id in visited_ids:
            return
        visited_ids.add(summary_id)
        for dependency_id in dependencies[summary_id]:
            if dependency_id in resolved_summary_roots:
                transfer_summary_exclusions(dependency_id, durable_summary_id, visited_ids)

            for source_message in source_messages_by_id.get(dependency_id, ()):
                source_annotation = _read_group_annotation_raw(source_message)
                if (
                    source_annotation is None
                    or source_annotation.get(SUMMARIZED_BY_SUMMARY_ID_KEY) != summary_id
                    or source_message.additional_properties.get(EXCLUDED_KEY) is not True
                ):
                    continue
                _set_group_summarized_by_summary_id(source_message, durable_summary_id)

            for replacement, roots in resolved_replacements_by_id.get(dependency_id, ()):
                replacement_annotation = _read_group_annotation_raw(replacement)
                if (
                    replacement_annotation is None
                    or replacement_annotation.get(SUMMARIZED_BY_SUMMARY_ID_KEY) != summary_id
                    or replacement.additional_properties.get(EXCLUDED_KEY) is not True
                ):
                    continue
                exclusion_reason = replacement.additional_properties.get(EXCLUDE_REASON_KEY)
                for source_identity in roots:
                    source_message = source_messages_by_identity[source_identity]
                    _set_group_summarized_by_summary_id(source_message, durable_summary_id)
                    source_message.additional_properties[EXCLUDED_KEY] = True
                    if isinstance(exclusion_reason, str):
                        source_message.additional_properties[EXCLUDE_REASON_KEY] = exclusion_reason

    for summary_id in endpoint_summary_ids:
        transfer_summary_exclusions(summary_id, summary_id, set())

    for message in [*source_messages, *(candidate for candidate, _ in candidates)]:
        annotation = _read_group_annotation_raw(message)
        if annotation is None:
            continue
        summary_id = annotation.get(SUMMARIZED_BY_SUMMARY_ID_KEY)
        if not isinstance(summary_id, str) or summary_id in accepted_ids or summary_id in source_message_ids:
            continue
        annotation.pop(SUMMARIZED_BY_SUMMARY_ID_KEY, None)
        message.additional_properties.pop(EXCLUDED_KEY, None)
        message.additional_properties.pop(EXCLUDE_REASON_KEY, None)

    if warn_on_rejection:
        rejected_count = sum(message.message_id not in used_summary_ids for message, _ in candidates)
        if rejected_count:
            logger.warning(
                "Rejected %d compaction summary message(s) because their dependencies were not fully rooted in "
                "caller-owned messages or registered middleware replacements.",
                rejected_count,
                extra={"compaction_rejected_summary_count": rejected_count},
            )

    for message, _ in candidates:
        if message.message_id not in accepted_ids:
            continue
        summarized_source_identities = resolved_summary_roots[message.message_id]
        insertion_index = min(
            (
                index
                for index, source_message in enumerate(source_messages)
                if id(source_message) in summarized_source_identities
            ),
            default=len(source_messages),
        )
        source_messages.insert(insertion_index, message)


def _write_group_annotation(
    message: Message,
    *,
    group_id: str,
    kind: GroupKind,
    index: int,
    has_reasoning: bool,
) -> None:
    existing_raw_annotation = _read_group_annotation_raw(message)
    unknown_fields: dict[str, Any] = {}
    token_count: int | None = None
    if existing_raw_annotation is not None:
        raw_token_count = existing_raw_annotation.get(GROUP_TOKEN_COUNT_KEY)
        raw_token_count_basis = existing_raw_annotation.get(GROUP_TOKEN_COUNT_BASIS_KEY)
        # Preserve a cached count only when it was computed with the current
        # serialization basis; counts from older bases are stale and get
        # recomputed (see TOKEN_COUNT_BASIS_VERSION).
        if raw_token_count_basis == TOKEN_COUNT_BASIS_VERSION and (
            isinstance(raw_token_count, int) or raw_token_count is None
        ):
            token_count = raw_token_count
        unknown_fields = {
            key: value
            for key, value in existing_raw_annotation.items()
            if key
            not in {
                GROUP_ID_KEY,
                GROUP_KIND_KEY,
                GROUP_INDEX_KEY,
                GROUP_HAS_REASONING_KEY,
                GROUP_TOKEN_COUNT_KEY,
                GROUP_TOKEN_COUNT_BASIS_KEY,
            }
        }

    annotation = {
        GROUP_ID_KEY: group_id,
        GROUP_KIND_KEY: kind,
        GROUP_INDEX_KEY: index,
        GROUP_HAS_REASONING_KEY: has_reasoning,
        GROUP_TOKEN_COUNT_KEY: token_count,
        GROUP_TOKEN_COUNT_BASIS_KEY: TOKEN_COUNT_BASIS_VERSION if token_count is not None else None,
    }
    annotation.update(unknown_fields)
    message.additional_properties[GROUP_ANNOTATION_KEY] = annotation


def _group_id(message: Message) -> str | None:
    annotation = _read_group_annotation(message)
    if annotation is None:
        return None
    group_id = annotation.get(GROUP_ID_KEY)
    return group_id if isinstance(group_id, str) else None


def _group_kind(message: Message) -> GroupKind | None:
    annotation = _read_group_annotation(message)
    if annotation is None:
        return None
    return _coerce_group_kind(annotation.get(GROUP_KIND_KEY))


def _group_index(message: Message) -> int | None:
    annotation = _read_group_annotation(message)
    if annotation is None:
        return None
    group_index = annotation.get(GROUP_INDEX_KEY)
    return group_index if isinstance(group_index, int) else None


def _token_count(message: Message) -> int | None:
    annotation = _read_group_annotation(message)
    if annotation is None:
        return None
    token_count = annotation.get(GROUP_TOKEN_COUNT_KEY)
    # Counts stamped with an older serialization basis are stale: they were
    # computed from a different serialized form and must be recomputed.
    if annotation.get(GROUP_TOKEN_COUNT_BASIS_KEY) != TOKEN_COUNT_BASIS_VERSION:
        return None
    return token_count if isinstance(token_count, int) else None


def _write_token_count(message: Message, token_count: int) -> None:
    annotation = _read_group_annotation_raw(message)
    if annotation is None:
        return
    annotation[GROUP_TOKEN_COUNT_KEY] = token_count
    annotation[GROUP_TOKEN_COUNT_BASIS_KEY] = TOKEN_COUNT_BASIS_VERSION
    message.additional_properties[GROUP_ANNOTATION_KEY] = annotation


def _ordered_group_ids_from_annotations(messages: Sequence[Message]) -> list[str]:
    ordered_group_ids: list[str] = []
    seen: set[str] = set()
    for message in messages:
        group_id = _group_id(message)
        if group_id is not None and group_id not in seen:
            seen.add(group_id)
            ordered_group_ids.append(group_id)
    return ordered_group_ids


def _first_untokenized_index(messages: Sequence[Message]) -> int | None:
    for index, message in enumerate(messages):
        if _token_count(message) is None:
            return index
    return None


def _first_annotation_gaps(
    messages: Sequence[Message],
    *,
    include_tokens: bool,
) -> tuple[int | None, int | None]:
    first_unannotated: int | None = None
    first_untokenized: int | None = None
    for index, message in enumerate(messages):
        missing_group_annotation = first_unannotated is None and _group_id(message) is None
        missing_token_annotation = include_tokens and first_untokenized is None and _token_count(message) is None

        if missing_group_annotation:
            first_unannotated = index
        if missing_token_annotation:
            first_untokenized = index

        if missing_group_annotation or missing_token_annotation:
            break
    return first_unannotated, first_untokenized


def _reannotation_start(messages: Sequence[Message], index: int) -> int:
    if index <= 0:
        return 0
    previous_index = index - 1
    previous_group_id = _group_id(messages[previous_index])
    if previous_group_id is None:
        return previous_index
    while previous_index > 0:
        prior_group_id = _group_id(messages[previous_index - 1])
        if prior_group_id != previous_group_id:
            break
        previous_index -= 1
    return previous_index


def _tool_pair_reannotation_start(messages: Sequence[Message], start_index: int) -> int:
    unmatched_declaration_indices: dict[tuple[str, str, str], list[int]] = {}
    matching_indices: list[int] = []
    for message_index, message in enumerate(messages):
        if message.role not in ("assistant", "tool"):
            continue
        for content in message.contents:
            if (
                message.role == "assistant"
                and content.type in ("function_call", "computer_tool_call")
                and content.call_id
            ):
                unmatched_declaration_indices.setdefault((content.type, "", content.call_id), []).append(message_index)
                continue
            if (
                message.role == "assistant"
                and content.type == "search_tool_call"
                and content.call_id
                and content.tool_name
            ):
                unmatched_declaration_indices.setdefault(
                    ("search_tool_call", content.tool_name, content.call_id), []
                ).append(message_index)
                continue
            if content.type == "search_tool_result":
                if not content.call_id or not content.tool_name:
                    continue
                identity = ("search_tool_call", content.tool_name, content.call_id)
            elif content.type in ("function_result", "computer_tool_result") and content.call_id:
                call_type = "function_call" if content.type == "function_result" else "computer_tool_call"
                identity = (call_type, "", content.call_id)
            else:
                continue
            candidates = unmatched_declaration_indices.get(identity)
            if not candidates:
                continue
            if message_index >= start_index:
                # Keep every earlier candidate in the re-annotation slice. Otherwise an ambiguous result can
                # appear unambiguous when an older declaration is hidden outside the slice.
                matching_indices.extend(index for index in candidates if index < start_index)
            if len(candidates) == 1:
                candidates.pop()
    if not matching_indices:
        return start_index

    earliest_index = min(matching_indices)
    declaration_group_id = _group_id(messages[earliest_index])
    if declaration_group_id is None:
        return earliest_index
    while earliest_index > 0 and _group_id(messages[earliest_index - 1]) == declaration_group_id:
        earliest_index -= 1
    return earliest_index


def annotate_message_groups(
    messages: list[Message],
    *,
    from_index: int | None = None,
    force_reannotate: bool = False,
    tokenizer: TokenizerProtocol | None = None,
) -> list[str]:
    """Annotate message groups while reusing existing annotations when possible.

    By default, the function re-annotates only the suffix that contains new
    messages and keeps previously annotated prefixes untouched. A newly added
    function result expands that suffix back to its unique declaration. When a
    ``tokenizer`` is provided, token-count annotations are also populated
    incrementally.
    """
    if not messages:
        return []

    if force_reannotate:
        start_index = 0
    elif from_index is not None:
        start_index = max(0, min(from_index, len(messages) - 1))
    else:
        first_unannotated_index, first_untokenized_index = _first_annotation_gaps(
            messages,
            include_tokens=tokenizer is not None,
        )
        candidate_starts = [index for index in (first_unannotated_index, first_untokenized_index) if index is not None]
        if not candidate_starts:
            return _ordered_group_ids_from_annotations(messages)
        start_index = min(candidate_starts)

    start_index = _reannotation_start(messages, start_index)
    while True:
        expanded_start = _tool_pair_reannotation_start(messages, start_index)
        if expanded_start >= start_index:
            break
        # Expanding for one interleaved pair can expose an earlier result/call pair.
        start_index = expanded_start

    # Linked groups can be non-contiguous, so the last prefix message does not
    # necessarily carry the highest group index.
    prefix_group_indices = [
        group_index for message in messages[:start_index] if (group_index := _group_index(message)) is not None
    ]
    group_index_offset = max(prefix_group_indices, default=-1) + 1

    reserved_ids = {message.message_id for message in messages[:start_index] if message.message_id}
    spans = group_messages(messages[start_index:], id_offset=start_index, reserved_ids=reserved_ids)
    span_counts_by_group_id: dict[str, int] = {}
    for span in spans:
        group_id = str(span["group_id"])
        span_counts_by_group_id[group_id] = span_counts_by_group_id.get(group_id, 0) + 1
    linked_group_ids = {group_id for group_id, count in span_counts_by_group_id.items() if count > 1}

    group_indices: dict[str, int] = {}
    grouped_messages: dict[str, list[Message]] = {}
    for span in spans:
        group_id = str(span["group_id"])
        if group_id not in group_indices:
            group_indices[group_id] = group_index_offset + len(group_indices)
        kind = _coerce_group_kind(span["kind"])
        if kind is None:
            raise ValueError(f"Unexpected group kind in span: {span['kind']}")
        local_start_index = int(span["start_index"])
        local_end_index = int(span["end_index"])
        has_reasoning = bool(span["has_reasoning"])
        for idx in range(start_index + local_start_index, start_index + local_end_index + 1):
            message = messages[idx]
            _write_group_annotation(
                message,
                group_id=group_id,
                kind=kind,
                index=group_indices[group_id],
                has_reasoning=has_reasoning,
            )
            message.additional_properties.setdefault(EXCLUDED_KEY, False)
            if group_id in linked_group_ids:
                grouped_messages.setdefault(group_id, []).append(message)
            if tokenizer is not None and _token_count(message) is None:
                _write_token_count(message, tokenizer.count_tokens(_serialize_message(message)))

    for group in grouped_messages.values():
        if any(not message.additional_properties.get(EXCLUDED_KEY, False) for message in group):
            for message in group:
                message.additional_properties[EXCLUDED_KEY] = False
    return _ordered_group_ids_from_annotations(messages)


_OPAQUE_REASONING_KEYS: Final[frozenset[str]] = frozenset({"encrypted_content"})

# Host-only content that is retained for the framework but never replayed to
# the model. Keep this key in sync with _mcp._MCP_TOOL_RESULT_HOST_PAYLOAD_KEY;
# importing _mcp here would pull the full MCP stack into compaction.
_HOST_ONLY_ADDITIONAL_PROPERTY_KEYS: Final[frozenset[str]] = frozenset({"_mcp_tool_result_host_payload"})


def _strip_opaque_reasoning_payload(value: Any) -> Any:
    """Recursively drop opaque reasoning members, keeping clear-text payloads."""
    if isinstance(value, dict):
        entries = cast("dict[Any, Any]", value)
        filtered: dict[Any, Any] = {}
        for key, item in entries.items():
            if key in _OPAQUE_REASONING_KEYS:
                continue
            stripped = _strip_opaque_reasoning_payload(item)
            if stripped is not None:
                filtered[key] = stripped
        return filtered or None
    if isinstance(value, list):
        entries = cast("list[Any]", value)
        kept = [
            stripped
            for stripped in (_strip_opaque_reasoning_payload(entry) for entry in entries)
            if stripped is not None
        ]
        return kept or None
    return value


def _serialize_content(content: Content) -> dict[str, Any]:
    payload = content.to_dict(exclude_none=True)
    payload.pop("raw_representation", None)
    # ``items`` mirrors ``result`` for function_result content; exclude it
    # to avoid double-counting tokens during estimation.
    payload.pop("items", None)
    # ``protected_data`` carries provider reasoning payloads. JSON-serialised
    # reasoning_details (Chat Completions) are replayed to the provider as
    # clear text -- ``summary``, ``reasoning_text`` and nested ``reasoning.text``
    # are part of the context the provider receives, so only their opaque
    # members (``encrypted_content``) are excluded and the clear text stays
    # counted. Anything that is not such a JSON structure (Anthropic thinking
    # ``signature``, Responses API ``encrypted_content`` blobs) is replayed
    # opaquely and never tokenised; exclude it so estimation measures the text
    # the model actually sees.
    protected_data = payload.get("protected_data")
    if isinstance(protected_data, str) and protected_data:
        try:
            reasoning_payload = json.loads(protected_data)
        except ValueError:
            reasoning_payload = None
        filtered = (
            _strip_opaque_reasoning_payload(reasoning_payload) if isinstance(reasoning_payload, (dict, list)) else None
        )
        if filtered is None:
            payload.pop("protected_data", None)
        else:
            payload["protected_data"] = json.dumps(filtered, ensure_ascii=False)
    else:
        payload.pop("protected_data", None)
    additional_properties = payload.get("additional_properties")
    if isinstance(additional_properties, dict) and additional_properties:
        filtered_properties = _strip_opaque_reasoning_payload(additional_properties)
        if isinstance(filtered_properties, dict):
            for key in _HOST_ONLY_ADDITIONAL_PROPERTY_KEYS:
                filtered_properties.pop(key, None)
            payload["additional_properties"] = filtered_properties or {}
        else:
            payload["additional_properties"] = {}
    return payload


def _serialize_message(message: Message) -> str:
    serialized_contents = [_serialize_content(content) for content in message.contents]
    payload = {
        "role": message.role,
        "message_id": message.message_id,
        "contents": serialized_contents,
    }
    # ensure_ascii=False so non-ASCII text (e.g. CJK) is token-counted as the
    # actual characters the model sees, not as inflated ``\uXXXX`` escapes.
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def annotate_token_counts(
    messages: list[Message],
    *,
    tokenizer: TokenizerProtocol,
    from_index: int | None = None,
    force_retokenize: bool = False,
) -> None:
    """Annotate token-count metadata, incrementally by default."""
    if not messages:
        return

    # Token counts are stored inside group annotations.
    annotate_message_groups(messages, from_index=from_index)

    if force_retokenize:
        start_index = 0
    elif from_index is not None:
        start_index = max(0, min(from_index, len(messages) - 1))
    else:
        first_untokenized_index = _first_untokenized_index(messages)
        if first_untokenized_index is None:
            return
        start_index = first_untokenized_index

    for message in messages[start_index:]:
        _write_token_count(message, tokenizer.count_tokens(_serialize_message(message)))


def extend_compaction_messages(
    messages: list[Message],
    new_messages: Sequence[Message],
    *,
    tokenizer: TokenizerProtocol | None = None,
) -> None:
    """Append a batch of messages and annotate only the appended tail."""
    if not new_messages:
        return

    start_index = len(messages)
    messages.extend(new_messages)
    annotate_message_groups(
        messages,
        from_index=start_index,
        tokenizer=tokenizer,
    )


def append_compaction_message(
    messages: list[Message],
    message: Message,
    *,
    tokenizer: TokenizerProtocol | None = None,
) -> None:
    """Append a single message and incrementally annotate metadata."""
    extend_compaction_messages(messages, [message], tokenizer=tokenizer)


def included_messages(messages: list[Message]) -> list[Message]:
    return [message for message in messages if not message.additional_properties.get(EXCLUDED_KEY, False)]


def included_token_count(messages: list[Message]) -> int:
    total = 0
    for message in included_messages(messages):
        token_count = _token_count(message)
        if token_count is not None:
            total += token_count
    return total


def set_excluded(message: Message, *, excluded: bool, reason: str | None = None) -> bool:
    changed = bool(message.additional_properties.get(EXCLUDED_KEY, False)) != excluded
    if changed:
        message.additional_properties[EXCLUDED_KEY] = excluded
    if reason is not None:
        message.additional_properties[EXCLUDE_REASON_KEY] = reason
    return changed


def exclude_group_ids(messages: list[Message], group_ids: set[str], *, reason: str) -> bool:
    changed = False
    for message in messages:
        group_id = _group_id(message)
        if group_id is not None and group_id in group_ids:
            changed = set_excluded(message, excluded=True, reason=reason) or changed
    return changed


def project_included_messages(messages: list[Message]) -> list[Message]:
    return included_messages(messages)


def _group_messages_by_id(messages: list[Message]) -> dict[str, list[Message]]:
    grouped: dict[str, list[Message]] = {}
    for message in messages:
        group_id = _group_id(message)
        if group_id is None:
            continue
        grouped.setdefault(group_id, []).append(message)
    return grouped


def _group_kind_map(messages: list[Message]) -> dict[str, GroupKind]:
    kinds: dict[str, GroupKind] = {}
    for message in messages:
        group_id = _group_id(message)
        group_kind = _group_kind(message)
        if group_id is not None and group_kind is not None and group_id not in kinds:
            kinds[group_id] = group_kind
    return kinds


def _group_start_indices(messages: list[Message]) -> dict[str, int]:
    starts: dict[str, int] = {}
    for idx, message in enumerate(messages):
        group_id = _group_id(message)
        if group_id is not None and group_id not in starts:
            starts[group_id] = idx
    return starts


def _included_group_ids(messages: list[Message], ordered_group_ids: list[str]) -> list[str]:
    grouped = _group_messages_by_id(messages)
    included_ids: list[str] = []
    for group_id in ordered_group_ids:
        if any(not m.additional_properties.get(EXCLUDED_KEY, False) for m in grouped.get(group_id, [])):
            included_ids.append(group_id)
    return included_ids


def _minimum_retained_group_ids(
    messages: list[Message], ordered_group_ids: list[str], kinds: dict[str, GroupKind]
) -> set[str]:
    """Return the group ids needed to keep a compaction projection non-empty."""
    included_ids = _included_group_ids(messages, ordered_group_ids)
    non_system_ids = [group_id for group_id in included_ids if kinds.get(group_id) != "system"]
    if non_system_ids:
        return {non_system_ids[-1]}
    return {included_ids[-1]} if included_ids else set()


def _count_included_messages(messages: list[Message]) -> int:
    return len(included_messages(messages))


def _count_included_tokens(messages: list[Message]) -> int:
    return included_token_count(messages)


def _latest_group(messages: list[Message], *, include_excluded: bool) -> list[Message]:
    grouped = _group_messages_by_id(messages)
    for message in reversed(messages):
        if not include_excluded and message.additional_properties.get(EXCLUDED_KEY, False):
            continue
        group_id = _group_id(message)
        if group_id is not None:
            return grouped.get(group_id, [])
    return []


def _latest_included_group(messages: list[Message]) -> list[Message]:
    return _latest_group(messages, include_excluded=False)


def _function_call_result_pairs(
    messages: Sequence[Message],
    *,
    include_excluded: bool = False,
) -> list[tuple[Content, Content]]:
    candidate_messages = (
        list(messages)
        if include_excluded
        else [message for message in messages if not message.additional_properties.get(EXCLUDED_KEY, False)]
    )
    open_calls_by_call_id: dict[str, deque[Content]] = {}
    open_calls_by_occurrence_id: dict[tuple[str, str], deque[Content]] = {}
    closed_call_identities: set[int] = set()
    pairs: list[tuple[Content, Content]] = []

    for message in candidate_messages:
        for content in message.contents:
            if content.type == "function_call" and content.call_id:
                open_calls_by_call_id.setdefault(content.call_id, deque()).append(content)
                if content.id:
                    open_calls_by_occurrence_id.setdefault((content.id, content.call_id), deque()).append(content)
                continue
            if content.type != "function_result" or not content.call_id:
                continue

            matched_call: Content | None = None
            if content.id is not None:
                occurrence_queue = open_calls_by_occurrence_id.get((content.id, content.call_id))
                while occurrence_queue and id(occurrence_queue[0]) in closed_call_identities:
                    occurrence_queue.popleft()
                if occurrence_queue:
                    matched_call = occurrence_queue.popleft()
            else:
                call_queue = open_calls_by_call_id.get(content.call_id)
                while call_queue and id(call_queue[0]) in closed_call_identities:
                    call_queue.popleft()
                if call_queue:
                    matched_call = call_queue.popleft()
            if matched_call is None:
                continue

            closed_call_identities.add(id(matched_call))
            pairs.append((matched_call, content))

    return pairs


def _completed_function_call_pairs(
    messages: Sequence[Message],
    *,
    tool_name: str,
    include_consumed: bool = False,
    include_excluded: bool = False,
) -> list[tuple[Content, Content]]:
    return [
        (call, result)
        for call, result in _function_call_result_pairs(messages, include_excluded=include_excluded)
        if (
            call.name == tool_name
            and result.exception is None
            and result.additional_properties.get(_APPROVAL_REJECTION_RESULT_KEY) is not True
            and (include_consumed or call.additional_properties.get(_AGENT_COMPACTION_TRIGGER_CONSUMED_KEY) is not True)
        )
    ]


def _completed_function_calls(
    messages: Sequence[Message],
    *,
    tool_name: str,
    include_consumed: bool = False,
    include_excluded: bool = False,
) -> list[Content]:
    return [
        call
        for call, _ in _completed_function_call_pairs(
            messages,
            tool_name=tool_name,
            include_consumed=include_consumed,
            include_excluded=include_excluded,
        )
    ]


def _requires_client_managed_history(strategy: object | None) -> bool:
    return getattr(strategy, "requires_client_managed_history", False) is True


@experimental(feature_id=ExperimentalFeature.AGENT_TRIGGERED_COMPACTION)
class AgentTriggeredCompactionStrategy:
    """Run an existing compaction strategy after an agent invokes a trigger tool.

    The trigger tool must be registered explicitly on the agent alongside this
    strategy. A completed trigger call in the latest included message group is
    consumed once, then the wrapped strategy runs before the next model call.
    Wrapped strategies may provide ``create_trigger_tool()`` to replace the
    default ``compact_context`` tool with one specialized for their inputs.

    The consumed marker is stored on the completed trigger call occurrence
    rather than on this strategy instance, so one strategy can be shared safely
    by concurrent runs and composed trigger tools do not suppress each other.

    This strategy requires client-managed history (for example ``store=False``).
    Chat clients reject it when service-side storage or a service-managed
    conversation ID is active because local compaction cannot remove remote
    conversation context.
    """

    DEFAULT_TOOL_NAME: Final[str] = "compact_context"
    requires_client_managed_history = True

    def __init__(
        self,
        strategy: CompactionStrategy,
        *,
        tool_name: str = DEFAULT_TOOL_NAME,
        approval_mode: ApprovalMode = "never_require",
        exclude_trigger: bool = False,
    ) -> None:
        """Create an agent-triggered wrapper around one compaction strategy.

        Args:
            strategy: Existing strategy to invoke after a completed trigger call.

        Keyword Args:
            tool_name: Name for the default trigger tool when the wrapped
                strategy does not provide ``create_trigger_tool()``.
            approval_mode: Approval mode for the generated default trigger tool.
            exclude_trigger: Whether to exclude the completed trigger call/result
                group before the next model call. Defaults to False so the model
                can observe that compaction completed. A trigger group containing
                unrelated tool calls is always retained atomically.
        """
        if not callable(strategy):
            raise TypeError("strategy must be callable.")
        if not tool_name.strip():
            raise ValueError("tool_name must not be empty.")

        trigger_tool_factory = getattr(strategy, "create_trigger_tool", None)
        tool = (
            trigger_tool_factory()
            if callable(trigger_tool_factory)
            else self._create_default_tool(tool_name, approval_mode)
        )
        from ._tools import FunctionTool

        if not isinstance(tool, FunctionTool):
            raise TypeError("create_trigger_tool() must return a FunctionTool.")
        if not tool.name.strip():
            raise ValueError("trigger tool name must not be empty.")

        self.strategy = strategy
        self.tool = tool
        self.exclude_trigger = exclude_trigger

    @property
    def tokenizer(self) -> TokenizerProtocol | None:
        """Return the wrapped strategy's tokenizer, when it exposes one."""
        tokenizer = getattr(self.strategy, "tokenizer", None)
        return tokenizer if isinstance(tokenizer, TokenizerProtocol) else None

    @staticmethod
    def _create_default_tool(tool_name: str, approval_mode: ApprovalMode) -> FunctionTool:
        from ._tools import FunctionTool

        def request_compaction(reason: str | None = None) -> str:
            """Request configured context compaction before the next model call."""
            message = "Compaction requested. The configured strategy will run before the next model call."
            normalized_reason = reason.strip() if isinstance(reason, str) else ""
            return f"{message} Reason: {normalized_reason}" if normalized_reason else message

        return FunctionTool(
            name=tool_name,
            description=(
                "Request that the configured context compaction strategy run before the next model call. "
                "Call this tool by itself, after any other tool calls whose results should be eligible for compaction; "
                "do not call it in parallel with other tools."
            ),
            func=request_compaction,
            approval_mode=approval_mode,
            input_model={
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Why the agent is requesting compaction before the next model call.",
                    },
                },
                "additionalProperties": False,
            },
        )

    async def __call__(self, messages: list[Message]) -> bool:
        """Run the wrapped strategy once for the latest completed trigger call."""
        original_messages = list(messages)
        annotate_message_groups(messages)
        grouped = _group_messages_by_id(messages)
        trigger_group = _latest_included_group(messages)
        trigger_calls = _completed_function_calls(
            trigger_group,
            tool_name=self.tool.name,
        )
        if not trigger_calls:
            return False

        groups_to_hide: list[list[Message]] = [trigger_group]
        trigger_group_ids = {id(message) for message in trigger_group}
        for group in grouped.values():
            if any(id(message) in trigger_group_ids for message in group):
                continue
            if not any(
                content.type == "function_call"
                and content.name == self.tool.name
                and content.additional_properties.get(_AGENT_COMPACTION_TRIGGER_CONSUMED_KEY) is True
                for message in group
                if not message.additional_properties.get(EXCLUDED_KEY, False)
                for content in message.contents
            ):
                continue
            if self._is_trigger_only_group(group):
                groups_to_hide.append(group)

        hidden_messages = [message for group in groups_to_hide for message in group]
        trigger_state = [
            (
                message,
                EXCLUDED_KEY in message.additional_properties,
                message.additional_properties.get(EXCLUDED_KEY),
                EXCLUDE_REASON_KEY in message.additional_properties,
                message.additional_properties.get(EXCLUDE_REASON_KEY),
            )
            for message in hidden_messages
        ]
        for message in hidden_messages:
            set_excluded(message, excluded=True, reason="agent_compaction_trigger")

        try:
            changed = await self.strategy(messages)
        except BaseException:
            self._restore_hidden_messages(messages, original_messages, trigger_state)
            raise

        for trigger_call in trigger_calls:
            trigger_call.additional_properties[_AGENT_COMPACTION_TRIGGER_CONSUMED_KEY] = True

        has_unrelated_tool_calls = not self._is_trigger_only_group(trigger_group, include_excluded=True)
        trigger_message_ids = {id(message) for message in trigger_group}
        has_other_included_context = any(
            id(message) not in trigger_message_ids and not message.additional_properties.get(EXCLUDED_KEY, False)
            for message in messages
        )
        trigger_changed = self.exclude_trigger and not has_unrelated_tool_calls and has_other_included_context
        prior_trigger_state = [state for state in trigger_state if id(state[0]) not in trigger_message_ids]
        self._restore_hidden_messages(messages, original_messages, prior_trigger_state)
        if not trigger_changed:
            current_trigger_state = [state for state in trigger_state if id(state[0]) in trigger_message_ids]
            self._restore_hidden_messages(messages, original_messages, current_trigger_state)
        return changed or trigger_changed

    def _is_trigger_only_group(
        self,
        group: Sequence[Message],
        *,
        include_excluded: bool = False,
    ) -> bool:
        tool_calls = [
            content
            for message in group
            if include_excluded or not message.additional_properties.get(EXCLUDED_KEY, False)
            for content in message.contents
            if content.type in _TOOL_CALL_CONTENT_TYPES
        ]
        return bool(tool_calls) and all(
            content.type == "function_call" and content.name == self.tool.name for content in tool_calls
        )

    @staticmethod
    def _restore_trigger_group(
        trigger_state: Sequence[tuple[Message, bool, Any, bool, Any]],
    ) -> None:
        for message, had_excluded, excluded, had_reason, reason in trigger_state:
            if had_excluded:
                message.additional_properties[EXCLUDED_KEY] = excluded
            else:
                message.additional_properties.pop(EXCLUDED_KEY, None)
            if had_reason:
                message.additional_properties[EXCLUDE_REASON_KEY] = reason
            else:
                message.additional_properties.pop(EXCLUDE_REASON_KEY, None)

    @classmethod
    def _restore_hidden_messages(
        cls,
        messages: list[Message],
        original_messages: Sequence[Message],
        trigger_state: Sequence[tuple[Message, bool, Any, bool, Any]],
    ) -> None:
        restore_ids = {id(state[0]) for state in trigger_state}
        present_ids = {id(message) for message in messages}
        original_index_by_id = {id(message): index for index, message in enumerate(original_messages)}

        for original_message in original_messages:
            message_id = id(original_message)
            if message_id not in restore_ids or message_id in present_ids:
                continue
            original_index = original_index_by_id[message_id]
            next_anchor_id = next(
                (
                    id(candidate)
                    for candidate in original_messages[original_index + 1 :]
                    if id(candidate) in present_ids
                ),
                None,
            )
            if next_anchor_id is not None:
                insert_index = next(
                    index for index, candidate in enumerate(messages) if id(candidate) == next_anchor_id
                )
            else:
                previous_anchor_id = next(
                    (
                        id(candidate)
                        for candidate in reversed(original_messages[:original_index])
                        if id(candidate) in present_ids
                    ),
                    None,
                )
                if previous_anchor_id is None:
                    insert_index = len(messages)
                else:
                    insert_index = (
                        next(index for index, candidate in enumerate(messages) if id(candidate) == previous_anchor_id)
                        + 1
                    )
            messages.insert(insert_index, original_message)
            present_ids.add(message_id)

        cls._restore_trigger_group(trigger_state)


@experimental(feature_id=ExperimentalFeature.AGENT_TRIGGERED_COMPACTION)
class UnloadSkillsCompactionStrategy:
    """Exclude loaded skill bodies and resources selected by an unload tool.

    This strategy targets complete tool-call groups containing only
    ``load_skill`` and ``read_skill_resource`` calls. The latest completed
    ``unload_skill`` request selects one skill by name, or all skills when its
    ``skill_name`` argument is omitted or blank. Skill identity comes from
    successful load/resource result provenance, not the original model arguments.
    Groups without that provenance are retained.

    Use this as the wrapped strategy of :class:`AgentTriggeredCompactionStrategy`.
    The wrapper obtains the specialized ``unload_skill`` tool through
    :meth:`create_trigger_tool` and exposes that single tool to the caller.
    """

    DEFAULT_TOOL_NAME: Final[str] = "unload_skill"

    def __init__(
        self,
        *,
        tool_name: str = DEFAULT_TOOL_NAME,
        approval_mode: ApprovalMode = "never_require",
    ) -> None:
        """Create a skill-unloading strategy and its trigger tool.

        Keyword Args:
            tool_name: Name of the tool that requests skill unloading.
            approval_mode: Approval mode for the generated unload tool.
        """
        if not tool_name.strip():
            raise ValueError("tool_name must not be empty.")
        self.tool_name: str = tool_name
        self.approval_mode: ApprovalMode = approval_mode

    def create_trigger_tool(self) -> FunctionTool:
        """Create the ``unload_skill`` trigger tool used by the wrapper."""
        from ._tools import FunctionTool

        def request_skill_unload(skill_name: str | Sequence[str] | None = None) -> list[Content]:
            """Unload the full instructions and resources for selected skills."""
            if skill_name is None:
                requested_names: Sequence[str] = []
            elif isinstance(skill_name, str):
                requested_names = [skill_name]
            elif isinstance(skill_name, Sequence) and not isinstance(skill_name, (bytes, bytearray)):
                if any(not isinstance(name, str) for name in skill_name):
                    raise TypeError("skill_name must contain only strings.")
                requested_names = skill_name
            else:
                raise TypeError("skill_name must be a string, a sequence of strings, or None.")
            normalized_names = [name.strip() for name in requested_names if name.strip()]
            if normalized_names:
                formatted_names = ", ".join(f"'{name}'" for name in normalized_names)
                message = f"Skill(s) {formatted_names} will be unloaded before the next model call."
            else:
                message = "All loaded skills will be unloaded before the next model call."
            return [
                Content.from_text(
                    message,
                    additional_properties={_SKILL_UNLOAD_SELECTION_KEY: normalized_names},
                )
            ]

        return FunctionTool(
            name=self.tool_name,
            description=(
                "Unloads the full instructions and resources for one or more loaded skills. "
                "Omit skill_name to unload all loaded skills. Call this tool by itself after the relevant skill work "
                "is complete; do not call it in parallel with other tools."
            ),
            func=request_skill_unload,
            approval_mode=self.approval_mode,
            input_model={
                "type": "object",
                "properties": {
                    "skill_name": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                        "description": (
                            "The name of a skill to unload, a list of skill names to unload, "
                            "or omit to unload all loaded skills."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        )

    def _requested_skill_names(self, messages: list[Message]) -> set[str] | None:
        requests = _completed_function_call_pairs(
            _latest_group(messages, include_excluded=True),
            tool_name=self.tool_name,
            include_consumed=True,
            include_excluded=True,
        )
        if not requests:
            return set()

        requested_names: set[str] = set()
        for _, result in requests:
            selections = [
                item.additional_properties[_SKILL_UNLOAD_SELECTION_KEY]
                for item in (result.items or [])
                if item.type == "text" and _SKILL_UNLOAD_SELECTION_KEY in item.additional_properties
            ]
            if len(selections) != 1 or not isinstance(selections[0], list):
                return set()
            skill_names = cast("list[Any]", selections[0])
            if any(not isinstance(skill_name, str) for skill_name in skill_names):
                return set()
            normalized_names = {skill_name.strip().casefold() for skill_name in skill_names if skill_name.strip()}
            if not normalized_names:
                return None
            requested_names.update(normalized_names)
        return requested_names

    @staticmethod
    def _skill_names_for_removable_group(group: Sequence[Message]) -> set[str] | None:
        included_messages = [message for message in group if not message.additional_properties.get(EXCLUDED_KEY, False)]
        tool_calls = [
            content
            for message in included_messages
            for content in message.contents
            if content.type in _TOOL_CALL_CONTENT_TYPES
        ]
        if not tool_calls or any(
            call.type != "function_call" or call.name not in _SKILL_CONTEXT_TOOL_NAMES for call in tool_calls
        ):
            return None
        calls = tool_calls

        results_by_call_identity = {id(call): result for call, result in _function_call_result_pairs(included_messages)}
        skill_names: set[str] = set()
        for call in calls:
            result = results_by_call_identity.get(id(call))
            if (
                result is None
                or result.exception is not None
                or result.additional_properties.get(_APPROVAL_REJECTION_RESULT_KEY) is True
            ):
                return None
            skill_name = result.additional_properties.get(SKILL_CONTEXT_NAME_KEY)
            if not isinstance(skill_name, str) or not skill_name.strip():
                return None
            skill_names.add(skill_name.strip().casefold())
        return skill_names

    async def __call__(self, messages: list[Message]) -> bool:
        """Exclude matching loaded skill context groups."""
        ordered_group_ids = annotate_message_groups(messages)
        requested_skill_names = self._requested_skill_names(messages)
        if requested_skill_names == set():
            return False

        grouped = _group_messages_by_id(messages)
        changed = False
        for group_id in ordered_group_ids:
            group = grouped.get(group_id, [])
            skill_names = self._skill_names_for_removable_group(group)
            if skill_names is None:
                continue
            if requested_skill_names is not None and not skill_names.issubset(requested_skill_names):
                continue
            for message in group:
                changed = set_excluded(message, excluded=True, reason="skill_unload") or changed
        return changed


class TruncationStrategy:
    """Oldest-first compaction using a single metric threshold.

    This strategy runs after group annotations are computed and excludes whole
    groups (never partial tool-call groups). The metric is:
    - token count when ``tokenizer`` is provided
    - included message count when ``tokenizer`` is not provided
    Compaction triggers when the metric exceeds ``max_n`` and trims toward
    ``compact_to``. Protected groups are never excluded, so the result may
    remain above ``compact_to`` when those groups alone exceed it.
    """

    def __init__(
        self,
        *,
        max_n: int,
        compact_to: int,
        tokenizer: TokenizerProtocol | None = None,
        preserve_system: bool = True,
        preserve_first_user_group: bool = False,
        preserve_latest_user_group: bool = False,
    ) -> None:
        """Create a truncation strategy.

        Keyword Args:
            max_n: Trigger threshold measured in tokens when ``tokenizer`` is
                provided, otherwise measured in included messages.
            compact_to: Target value for the same metric used by ``max_n``.
                This argument is required and must be explicitly set.
            tokenizer: Optional tokenizer used for token-based truncation.
            preserve_system: When True, system groups remain included and only
                non-system groups are eligible for exclusion.
            preserve_first_user_group: When True, the earliest user group
                remains included along with the minimum retained group.
            preserve_latest_user_group: When True, the latest user group
                remains included if it is already included, along with the
                minimum retained group. Defaults to False.
        """
        if max_n <= 0:
            raise ValueError("max_n must be greater than 0.")
        if compact_to <= 0:
            raise ValueError("compact_to must be greater than 0.")
        if compact_to > max_n:
            raise ValueError("compact_to must be less than or equal to max_n.")
        self.max_n = max_n
        self.compact_to = compact_to
        self.tokenizer = tokenizer
        self.preserve_system = preserve_system
        self.preserve_first_user_group = preserve_first_user_group
        self.preserve_latest_user_group = preserve_latest_user_group

    async def __call__(self, messages: list[Message]) -> bool:
        ordered_group_ids = _ordered_group_ids_from_annotations(messages)
        if self.tokenizer is not None:
            over_limit = _count_included_tokens(messages) > self.max_n
        else:
            over_limit = _count_included_messages(messages) > self.max_n
        if not over_limit:
            return False

        grouped = _group_messages_by_id(messages)
        kinds = _group_kind_map(messages)
        protected_ids: set[str] = set()
        if self.preserve_system:
            protected_ids = {group_id for group_id in ordered_group_ids if kinds.get(group_id) == "system"}
        if self.preserve_first_user_group:
            first_user_group_id = next(
                (group_id for group_id in ordered_group_ids if kinds.get(group_id) == "user"),
                None,
            )
            if first_user_group_id is not None:
                protected_ids.add(first_user_group_id)
        if self.preserve_latest_user_group:
            included_group_ids = set(_included_group_ids(messages, ordered_group_ids))
            latest_user_group_id = next(
                (group_id for group_id in reversed(ordered_group_ids) if kinds.get(group_id) == "user"),
                None,
            )
            if latest_user_group_id is not None and latest_user_group_id in included_group_ids:
                protected_ids.add(latest_user_group_id)
        protected_ids.update(_minimum_retained_group_ids(messages, ordered_group_ids, kinds))

        changed = False
        for group_id in ordered_group_ids:
            if self.tokenizer is not None:
                target_met = _count_included_tokens(messages) <= self.compact_to
            else:
                target_met = _count_included_messages(messages) <= self.compact_to
            if target_met:
                break
            if group_id in protected_ids:
                continue
            for message in grouped.get(group_id, []):
                changed = set_excluded(message, excluded=True, reason="truncation") or changed
        return changed


class SlidingWindowStrategy:
    """Windowed compaction that keeps the most recent non-system groups.

    The strategy preserves recency by retaining only the last
    ``keep_last_groups`` included non-system groups. System groups can be kept
    as stable anchors when ``preserve_system`` is enabled.

    This can remove older user and assistant groups while keeping system
    instructions, which is useful when directives must persist but conversation
    history grows. Use ``SelectiveToolCallCompactionStrategy`` when only tool
    groups should be reduced.
    """

    def __init__(self, *, keep_last_groups: int, preserve_system: bool = True) -> None:
        """Create a sliding-window strategy.

        Args:
            keep_last_groups: Number of most-recent non-system groups to keep.
            preserve_system: Whether system groups should always remain included.
        """
        if keep_last_groups <= 0:
            raise ValueError(f"keep_last_groups must be more than 0, got {keep_last_groups}")
        self.keep_last_groups = keep_last_groups
        self.preserve_system = preserve_system

    async def __call__(self, messages: list[Message]) -> bool:
        ordered_group_ids = _ordered_group_ids_from_annotations(messages)
        grouped = _group_messages_by_id(messages)
        kinds = _group_kind_map(messages)

        included_group_ids = _included_group_ids(messages, ordered_group_ids)
        non_system_group_ids = [group_id for group_id in included_group_ids if kinds.get(group_id) != "system"]
        keep_non_system_ids = set(non_system_group_ids[-self.keep_last_groups :])
        keep_ids = set(keep_non_system_ids)
        if self.preserve_system:
            keep_ids.update(group_id for group_id in ordered_group_ids if kinds.get(group_id) == "system")

        changed = False
        for group_id in included_group_ids:
            if group_id in keep_ids:
                continue
            for message in grouped.get(group_id, []):
                changed = set_excluded(message, excluded=True, reason="sliding_window") or changed
        return changed


class SelectiveToolCallCompactionStrategy:
    """Compaction focused on reducing tool-call history growth.

    This strategy only targets groups annotated as ``tool_call`` and keeps the
    latest ``keep_last_tool_call_groups`` included tool-call groups. It is
    useful when tool chatter dominates token usage.

    It does not change non-tool-call groups, so it can be combined with other
    strategies that target different aspects of the message history.
    """

    def __init__(self, *, keep_last_tool_call_groups: int = 1) -> None:
        """Create a tool-call-focused compaction strategy.

        Args:
            keep_last_tool_call_groups: Number of newest included tool-call
                groups to retain. Set to 0 to remove all included tool-call
                groups.

        Raises:
            ValueError: If ``keep_last_tool_call_groups`` is negative.
        """
        if keep_last_tool_call_groups < 0:
            raise ValueError("keep_last_tool_call_groups must be greater than or equal to 0.")
        self.keep_last_tool_call_groups = keep_last_tool_call_groups

    async def __call__(self, messages: list[Message]) -> bool:
        ordered_group_ids = _ordered_group_ids_from_annotations(messages)
        grouped = _group_messages_by_id(messages)
        kinds = _group_kind_map(messages)

        included_tool_group_ids = [
            group_id
            for group_id in _included_group_ids(messages, ordered_group_ids)
            if kinds.get(group_id) == "tool_call"
        ]
        if len(included_tool_group_ids) <= self.keep_last_tool_call_groups:
            return False

        keep_ids: set[str] = (
            set(included_tool_group_ids[-self.keep_last_tool_call_groups :])
            if self.keep_last_tool_call_groups > 0
            else set()
        )
        changed = False
        for group_id in included_tool_group_ids:
            if group_id in keep_ids:
                continue
            for message in grouped.get(group_id, []):
                changed = set_excluded(message, excluded=True, reason="tool_call_compaction") or changed
        return changed


class ToolResultCompactionStrategy:
    """Collapse older tool-call groups into short summary messages.

    Unlike ``SelectiveToolCallCompactionStrategy`` which fully excludes old
    tool-call groups, this strategy *replaces* them with a compact summary
    message containing the tool results (e.g.
    ``[Tool results: get_weather: sunny, 18°C]``). This preserves a readable
    trace of what tools returned while reclaiming the token overhead of the
    full function-call/result message structure.

    The most recent ``keep_last_tool_call_groups`` tool-call groups are left
    untouched; older ones are collapsed.
    """

    _SUMMARY_PREFIX = "[Tool results: "
    _SUMMARY_SUFFIX = "]"
    _SUMMARY_MAX_CHARS = 4096
    _SUMMARY_TRUNCATION_MARKER = "... [truncated]"

    def __init__(self, *, keep_last_tool_call_groups: int = 1) -> None:
        """Create a tool-result compaction strategy.

        Keyword Args:
            keep_last_tool_call_groups: Number of newest included tool-call
                groups to retain verbatim. Older tool-call groups are collapsed
                into summary messages. Set to 0 to collapse all.

        Raises:
            ValueError: If ``keep_last_tool_call_groups`` is negative.
        """
        if keep_last_tool_call_groups < 0:
            raise ValueError("keep_last_tool_call_groups must be greater than or equal to 0.")
        self.keep_last_tool_call_groups = keep_last_tool_call_groups

    async def __call__(self, messages: list[Message]) -> bool:
        ordered_group_ids = _ordered_group_ids_from_annotations(messages)
        grouped = _group_messages_by_id(messages)
        kinds = _group_kind_map(messages)

        included_tool_group_ids = [
            group_id
            for group_id in _included_group_ids(messages, ordered_group_ids)
            if kinds.get(group_id) == "tool_call"
        ]
        if len(included_tool_group_ids) <= self.keep_last_tool_call_groups:
            return False

        keep_ids: set[str] = (
            set(included_tool_group_ids[-self.keep_last_tool_call_groups :])
            if self.keep_last_tool_call_groups > 0
            else set()
        )
        starts = _group_start_indices(messages)
        changed = False
        for group_id in included_tool_group_ids:
            if group_id in keep_ids:
                continue
            group_msgs = grouped.get(group_id, [])
            included_group_msgs = [msg for msg in group_msgs if not msg.additional_properties.get(EXCLUDED_KEY)]
            # Build a call_id -> tool-name map from tool-call contents.
            call_id_to_name: dict[str, str] = {}
            for msg in included_group_msgs:
                for content in msg.contents:
                    if content.type == "function_call" and content.call_id and content.name:
                        call_id_to_name[content.call_id] = content.name
                    elif (
                        content.type in ("mcp_server_tool_call", "search_tool_call")
                        and content.call_id
                        and content.tool_name
                    ):
                        call_id_to_name[content.call_id] = content.tool_name

            # Collect tool results with the tool name for context.
            tool_results: list[str] = []
            for msg in included_group_msgs:
                for content in msg.contents:
                    if content.type == "function_result":
                        result_text = content.result if isinstance(content.result, str) else str(content.result)
                        tool_name = call_id_to_name.get(content.call_id or "", "")
                        label = f"{tool_name}: {result_text}" if tool_name else result_text
                        tool_results.append(label.strip())
                    elif content.type == "mcp_server_tool_result":
                        result_text = _tool_result_text(content.output)
                        tool_name = call_id_to_name.get(content.call_id or "", "")
                        label = f"{tool_name}: {result_text}" if tool_name else result_text
                        tool_results.append(label.strip())
                    elif content.type == "search_tool_result":
                        result_text = _tool_result_text(content.result if content.result is not None else content.items)
                        tool_name = call_id_to_name.get(content.call_id or "", "")
                        label = f"{tool_name}: {result_text}" if tool_name else result_text
                        tool_results.append(label.strip())
            summary_text = self._summary_text(tool_results)

            summary_id = f"tool_summary_{group_id}"
            original_message_ids = [msg.message_id for msg in group_msgs if msg.message_id]

            # Mark originals as excluded with back-link to the summary.
            for msg in group_msgs:
                _set_group_summarized_by_summary_id(msg, summary_id)
                changed = set_excluded(msg, excluded=True, reason="tool_result_compaction") or changed

            # Aggregate provenance directly from the actual Message objects being summarized
            # This ensures origin_session_ids are preserved even when message_id is None
            aggregated_origins = _aggregate_origin_session_ids(group_msgs)

            # Insert summary with forward links to the originals.
            summary_annotation = {
                SUMMARY_OF_MESSAGE_IDS_KEY: original_message_ids,
                SUMMARY_OF_GROUP_IDS_KEY: [group_id],
            }
            insertion_index = starts.get(group_id, 0)

            summary_additional_properties: dict[str, Any] = {
                GROUP_ANNOTATION_KEY: summary_annotation,
            }
            if aggregated_origins:
                summary_additional_properties["_attribution"] = {"origin_session_ids": aggregated_origins}

            summary_message = Message(
                role="assistant",
                contents=[summary_text],
                message_id=summary_id,
                additional_properties=summary_additional_properties,
            )
            _record_summary_inputs(summary_message, included_group_msgs)
            messages.insert(insertion_index, summary_message)
            annotate_message_groups(messages, from_index=insertion_index, force_reannotate=False)
            starts = _group_start_indices(messages)
            grouped = _group_messages_by_id(messages)

        return changed

    @classmethod
    def _summary_text(cls, tool_results: list[str]) -> str:
        summary_label = "; ".join(tool_results) if tool_results else "no results"
        summary_text = f"{cls._SUMMARY_PREFIX}{summary_label}{cls._SUMMARY_SUFFIX}"
        if len(summary_text) <= cls._SUMMARY_MAX_CHARS:
            return summary_text

        allowed_label_chars = (
            cls._SUMMARY_MAX_CHARS
            - len(cls._SUMMARY_PREFIX)
            - len(cls._SUMMARY_TRUNCATION_MARKER)
            - len(cls._SUMMARY_SUFFIX)
        )
        if allowed_label_chars <= 0:
            return f"{cls._SUMMARY_PREFIX}{cls._SUMMARY_TRUNCATION_MARKER}{cls._SUMMARY_SUFFIX}"
        truncated_label = summary_label[:allowed_label_chars].rstrip()
        return f"{cls._SUMMARY_PREFIX}{truncated_label}{cls._SUMMARY_TRUNCATION_MARKER}{cls._SUMMARY_SUFFIX}"


def _tool_result_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
        text_parts: list[str] = []
        for item in cast(Sequence[object], value):
            if isinstance(item, Content) and item.type == "text" and item.text is not None:
                text_parts.append(item.text)
            elif isinstance(item, Mapping):
                item_mapping = cast(Mapping[str, object], item)
                text = item_mapping.get("text")
                if item_mapping.get("type") == "text" and isinstance(text, str):
                    text_parts.append(text)
        if text_parts:
            return "\n".join(text_parts)
    if isinstance(value, Mapping):
        try:
            return json.dumps(cast(Mapping[str, object], value), ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(cast(object, value))
    return str(cast(object, value))


def _format_summary_item_metadata(item: Content) -> str:
    """Render safe metadata for non-text rich result items.

    Never embeds binary payloads: data contents carry their bytes as a
    base64 data URI and are represented by media type and path only.
    """
    details: list[str] = []
    if item.media_type:
        details.append(f"media_type={item.media_type}")
    if item.type == "uri" and item.uri:
        details.append(f"uri={item.uri}")
    if item.type == "data":
        path = item.additional_properties.get("path")
        if isinstance(path, str) and path:
            details.append(f"path={path}")
    if item.file_id:
        details.append(f"file_id={item.file_id}")
    if item.name:
        details.append(f"name={item.name}")
    return f"{item.type} content" + (f" ({', '.join(details)})" if details else "")


def _format_summary_result_items(items: Sequence[Content]) -> str:
    """Render function_result items (text and error contents) for the summarizer transcript.

    Rich results store their payload in ``items`` (for example the error
    contents emitted by Monty and Hyperlight) while ``result`` only carries
    the concatenated text. Returns an empty string when nothing is renderable
    so callers can fall back to ``result``.
    """
    parts: list[str] = []
    for item in items:
        if item.type == "text" and item.text:
            parts.append(item.text)
        elif item.type == "error":
            label = item.message or ""
            if item.error_details:
                label = f"{label}: {item.error_details}" if label else item.error_details
            if item.error_code:
                label = f"error({item.error_code}): {label}"
            if label:
                parts.append(label)
        else:
            label = _format_summary_item_metadata(item)
            if label:
                parts.append(label)
    return "\n".join(parts)


def _format_summary_content(content: Content) -> str:
    """Render one content item for the summarizer input transcript.

    Tool calls and results are rendered with their name, arguments, result
    text, and call id so the summarizer sees the tool trajectory instead of a
    bare content type. Text contents are aggregated via ``Message.text``
    instead. Returns an empty string when the item has no structured rendering
    of its own, so callers can fall back to the legacy rendering.
    """
    if content.type == "function_call":
        arguments = _tool_result_text(content.arguments) if content.arguments is not None else ""
        call = f"function_call {content.name or ''}({arguments})"
        if content.call_id:
            call += f" [call_id={content.call_id}]"
        return call
    if content.type == "computer_tool_call":
        actions = _tool_result_text(content.actions) if content.actions is not None else "no actions"
        call_id_suffix = f" [call_id={content.call_id}]" if content.call_id else ""
        return f"computer_tool_call: {actions}{call_id_suffix}"
    if content.type == "computer_tool_result":
        call_id_suffix = f" [call_id={content.call_id}]" if content.call_id else ""
        screenshot_label = ": screenshot" if content.screenshot is not None else ""
        return f"computer_tool_result{screenshot_label}{call_id_suffix}"
    if content.type == "function_result":
        result_text = _format_summary_result_items(content.items) if content.items else ""
        if not result_text:
            result_text = _tool_result_text(content.result) if content.result is not None else "no result"
        if content.exception is not None:
            result_text = f"error: {result_text}"
        call_id_suffix = f" [call_id={content.call_id}]" if content.call_id else ""
        return f"function_result: {result_text}{call_id_suffix}"
    if content.type == "mcp_server_tool_call":
        arguments = _tool_result_text(content.arguments) if content.arguments is not None else ""
        call = f"mcp_tool_call {content.tool_name or ''}({arguments})"
        if content.call_id:
            call += f" [call_id={content.call_id}]"
        return call
    if content.type == "mcp_server_tool_result":
        result_text = _tool_result_text(content.output)
        if content.exception is not None:
            result_text = f"error: {result_text}"
        call_id_suffix = f" [call_id={content.call_id}]" if content.call_id else ""
        return f"mcp_tool_result: {result_text}{call_id_suffix}"
    if content.type in ("function_approval_request", "function_approval_response"):
        nested_call = content.function_call
        name = "" if nested_call is None else nested_call.name or nested_call.tool_name or ""
        label = "approval_request" if content.type == "function_approval_request" else "approval_response"
        rendered = f"{label}: {name} [id={content.id}]"
        if content.type == "function_approval_response":
            rendered += f" approved={content.approved}"
        return rendered
    return ""


def _format_summary_message(index: int, message: Message) -> str:
    parts: list[str] = []
    pending_text: list[str] = []
    for content in message.contents:
        rendered = _format_summary_content(content)
        if rendered:
            if pending_text:
                parts.append(" ".join(pending_text))
                pending_text = []
            parts.append(rendered)
        elif content.type == "text" and content.text:
            pending_text.append(content.text)
    if pending_text:
        parts.append(" ".join(pending_text))
    content_text = "; ".join(parts)
    if not content_text:
        content_text = ", ".join(content.type for content in message.contents)
    return f"{index}. [{message.role}] {content_text}"


def _format_messages_for_summary(messages: list[Message], *, start_index: int = 1) -> str:
    lines: list[str] = []
    for index, message in enumerate(messages, start=start_index):
        lines.append(_format_summary_message(index, message))
    return "\n".join(lines)


def _select_summary_input_groups(
    groups: Sequence[tuple[str, list[Message]]],
    *,
    prompt: str,
    max_summary_input_tokens: int | None,
    tokenizer: TokenizerProtocol,
) -> tuple[list[str], list[Message]]:
    if max_summary_input_tokens is None:
        return (
            [group_id for group_id, _ in groups],
            [message for _, group_messages in groups for message in group_messages],
        )

    selected_group_ids: list[str] = []
    selected_messages: list[Message] = []
    prompt_token_count = tokenizer.count_tokens(prompt)
    selected_message_count = 0
    selected_text_token_count = 0
    separator_token_count = tokenizer.count_tokens("\n")

    for group_id, group_messages in groups:
        group_text = _format_messages_for_summary(group_messages, start_index=selected_message_count + 1)
        candidate_text_token_count = selected_text_token_count + tokenizer.count_tokens(group_text)
        if selected_messages:
            candidate_text_token_count += separator_token_count
        candidate_token_count = prompt_token_count + candidate_text_token_count
        if candidate_token_count > max_summary_input_tokens:
            if not selected_messages:
                continue
            break
        selected_group_ids.append(group_id)
        selected_messages.extend(group_messages)
        selected_message_count += len(group_messages)
        selected_text_token_count = candidate_text_token_count

    return selected_group_ids, selected_messages


DEFAULT_SUMMARIZATION_PROMPT: Final[
    str
] = """**Generate a clear and complete summary of the entire conversation in no more than five sentences.**

The summary must always:
- Reflect contributions from both the user and the assistant
- Preserve context to support ongoing dialogue
- Incorporate any previously provided summary
- Emphasize the most relevant and meaningful points

The summary must never:
- Offer critique, correction, interpretation, or speculation
- Highlight errors, misunderstandings, or judgments of accuracy
- Comment on events or ideas not present in the conversation
- Omit any details included in an earlier summary
"""

DEFAULT_SUMMARY_INPUT_TOKEN_BUDGET: Final[int] = 8_000
SUMMARY_FAILURE_ERROR_THRESHOLD: Final[int] = 3


class SummarizationStrategy:
    """Summarize older included groups and replace them with linked summary text.

    The strategy monitors included non-system message count and triggers when
    that count grows beyond ``target_count + threshold``. When triggered, it
    summarizes the oldest groups and retains the newest content near
    ``target_count`` (subject to atomic group boundaries). It writes trace
    metadata in both directions: summary -> original message/group IDs and
    original -> summary ID.

    Security considerations:
        Unlike strategies that only remove or reorder existing messages (which carry no additional
        risk), this strategy calls out to an LLM to produce replacement summary content that
        permanently becomes part of chat history and is trusted the same as any other assistant
        message going forward. Using it is an explicit opt-in — it must be constructed with a
        summarization ``client``. A compromised or malicious summarization service could therefore
        return a summary containing unsafe instructions, which become a persistent part of the
        conversation — a form of indirect prompt injection that survives beyond the turn in which it
        was introduced. Only point ``client`` at a summarization service you trust as much as the
        primary model.
    """

    def __init__(
        self,
        *,
        client: SupportsChatGetResponse[Any],
        target_count: int = 4,
        threshold: int | None = 2,
        prompt: str | None = None,
        max_summary_input_tokens: int | None = DEFAULT_SUMMARY_INPUT_TOKEN_BUDGET,
        tokenizer: TokenizerProtocol | None = None,
    ) -> None:
        """Create a summarization strategy.

        Keyword Args:
            client: A chat client compatible with ``SupportsChatGetResponse``
                used to generate summary text. **Security:** its output permanently replaces the
                original messages in chat history, so only use a summarization service you trust as
                much as the primary model — see the class-level security considerations for the
                indirect-prompt-injection risk of an untrusted summarizer.
            target_count: Target number of included non-system messages to
                retain after summarization. Must be greater than 0.
            threshold: Extra included non-system messages allowed above
                ``target_count`` before summarization triggers. Must be greater
                than or equal to 0 when provided.
            prompt: Optional summarization instruction. If omitted, a default
                prompt that preserves goals, decisions, and unresolved items is
                used.
            max_summary_input_tokens: Maximum estimated token count for the
                summarizer request prompt and user transcript. Whole message
                groups are selected until the next group would exceed this
                budget. Pass ``None`` to disable the input budget.
            tokenizer: Token counter used to estimate summarizer request size.
                If omitted, :class:`CharacterEstimatorTokenizer` is used.

        Raises:
            ValueError: If ``target_count`` is less than 1.
            ValueError: If ``threshold`` is provided and is negative.
            ValueError: If ``max_summary_input_tokens`` is provided and is less
                than 1.
        """
        if target_count <= 0:
            raise ValueError("target_count must be greater than 0.")
        if threshold is not None and threshold < 0:
            raise ValueError("threshold must be greater than or equal to 0.")
        if max_summary_input_tokens is not None and max_summary_input_tokens <= 0:
            raise ValueError("max_summary_input_tokens must be greater than 0.")
        self.client = client
        self.target_count = target_count
        self.threshold = threshold if threshold is not None else 0
        self.prompt = prompt or DEFAULT_SUMMARIZATION_PROMPT
        self.max_summary_input_tokens = max_summary_input_tokens
        self.tokenizer = tokenizer or CharacterEstimatorTokenizer()
        self._consecutive_summary_failures = 0
        self._summary_failure_error_emitted = False

    def _record_summary_failure(self) -> None:
        self._consecutive_summary_failures += 1
        if (
            self._consecutive_summary_failures >= SUMMARY_FAILURE_ERROR_THRESHOLD
            and not self._summary_failure_error_emitted
        ):
            logger.error(
                "Summarization compaction has failed %s consecutive times; "
                "graceful summary compaction may no longer be contributing.",
                self._consecutive_summary_failures,
            )
            self._summary_failure_error_emitted = True

    def _record_summary_success(self) -> None:
        self._consecutive_summary_failures = 0
        self._summary_failure_error_emitted = False

    async def __call__(self, messages: list[Message]) -> bool:
        ordered_group_ids = _ordered_group_ids_from_annotations(messages)
        grouped = _group_messages_by_id(messages)
        kinds = _group_kind_map(messages)
        starts = _group_start_indices(messages)

        included_non_system_groups: list[tuple[str, list[Message]]] = []
        included_non_system_message_count = 0
        for group_id in _included_group_ids(messages, ordered_group_ids):
            if kinds.get(group_id) == "system":
                continue
            group_messages = [
                message
                for message in grouped.get(group_id, [])
                if not message.additional_properties.get(EXCLUDED_KEY, False)
            ]
            if not group_messages:
                continue
            included_non_system_groups.append((group_id, group_messages))
            included_non_system_message_count += len(group_messages)

        if included_non_system_message_count <= self.target_count + self.threshold:
            return False

        keep_group_ids: list[str] = []
        retained_message_count = 0
        for group_id, group_messages in reversed(included_non_system_groups):
            if retained_message_count >= self.target_count and keep_group_ids:
                break
            keep_group_ids.append(group_id)
            retained_message_count += len(group_messages)
        keep_group_id_set = set(keep_group_ids)

        group_ids_to_summarize = [
            group_id for group_id, _ in included_non_system_groups if group_id not in keep_group_id_set
        ]
        if not group_ids_to_summarize:
            return False

        candidate_groups = [
            (group_id, group_messages)
            for group_id, group_messages in included_non_system_groups
            if group_id not in keep_group_id_set
        ]
        group_ids_to_summarize, messages_to_summarize = _select_summary_input_groups(
            candidate_groups,
            prompt=self.prompt,
            max_summary_input_tokens=self.max_summary_input_tokens,
            tokenizer=self.tokenizer,
        )
        if not messages_to_summarize:
            if self.max_summary_input_tokens is not None:
                logger.warning(
                    "Skipping summarization compaction: no complete message group fits within max_summary_input_tokens."
                )
                self._record_summary_failure()
            return False

        try:
            summary_response: ChatResponse[None] = await self.client.get_response(
                [
                    Message(role="system", contents=[self.prompt]),
                    Message(
                        role="user",
                        contents=[_format_messages_for_summary(messages_to_summarize)],
                    ),
                ],
                stream=False,
            )
        except Exception as exc:
            logger.warning(
                "Skipping summarization compaction: summary generation failed (%s).",
                exc,
            )
            self._record_summary_failure()
            return False

        summary_text = summary_response.text.strip() if summary_response.text else ""
        if not summary_text:
            logger.warning("Skipping summarization compaction: summarizer returned no text.")
            self._record_summary_failure()
            return False
        self._record_summary_success()
        summary_id = f"summary_{len(messages)}"
        original_message_ids = [message.message_id for message in messages_to_summarize if message.message_id]
        summary_of_group_ids = list(group_ids_to_summarize)
        summary_annotation = {
            SUMMARY_OF_MESSAGE_IDS_KEY: original_message_ids,
            SUMMARY_OF_GROUP_IDS_KEY: summary_of_group_ids,
        }

        # Aggregate provenance directly from the actual Message objects being summarized
        # This ensures origin_session_ids are preserved even when message_id is None
        aggregated_origins = _aggregate_origin_session_ids(messages_to_summarize)

        summary_additional_properties: dict[str, Any] = {
            GROUP_ANNOTATION_KEY: summary_annotation,
        }
        if aggregated_origins:
            summary_additional_properties["_attribution"] = {"origin_session_ids": aggregated_origins}

        summary_message = Message(
            role="assistant",
            contents=[summary_text],
            message_id=summary_id,
            additional_properties=summary_additional_properties,
        )
        _record_summary_inputs(summary_message, messages_to_summarize)

        for message in messages_to_summarize:
            _set_group_summarized_by_summary_id(message, summary_id)
            set_excluded(message, excluded=True, reason="summarized")

        insertion_index = min(starts[group_id] for group_id in group_ids_to_summarize if group_id in starts)
        messages.insert(insertion_index, summary_message)
        annotate_message_groups(messages, from_index=insertion_index, force_reannotate=False)
        return True


class TokenBudgetComposedStrategy:
    """Compose multiple strategies until an included-token budget is satisfied.

    Strategies run in the provided order over shared message annotations. After
    each step, token counts are refreshed. If no strategy reaches budget, a
    deterministic fallback excludes oldest groups (and finally anchors when
    necessary) to enforce the limit, while retaining the minimum group needed
    for a non-empty projection. The result may remain above the budget when
    that group alone exceeds it.
    """

    def __init__(
        self,
        *,
        token_budget: int,
        tokenizer: TokenizerProtocol,
        strategies: Sequence[CompactionStrategy],
        early_stop: bool = True,
    ) -> None:
        """Create a composed token-budget strategy.

        Args:
            token_budget: Maximum included token count allowed after compaction.
            tokenizer: Tokenizer implementation used for per-message token
                annotation.
            strategies: Ordered strategy sequence to execute before fallback.
            early_stop: When True, stop as soon as budget is satisfied.
        """
        self.token_budget = token_budget
        self.tokenizer = tokenizer
        self.strategies = list(strategies)
        self.early_stop = early_stop

    @property
    def requires_client_managed_history(self) -> bool:
        """Return whether any nested strategy requires client-managed history."""
        return any(_requires_client_managed_history(strategy) for strategy in self.strategies)

    async def __call__(self, messages: list[Message]) -> bool:
        annotate_message_groups(messages)
        annotate_token_counts(messages, tokenizer=self.tokenizer)
        if included_token_count(messages) <= self.token_budget:
            return False

        changed = False
        for strategy in self.strategies:
            changed = (await strategy(messages)) or changed
            annotate_message_groups(messages)
            annotate_token_counts(messages, tokenizer=self.tokenizer)
            if self.early_stop and included_token_count(messages) <= self.token_budget:
                return changed

        if included_token_count(messages) <= self.token_budget:
            return changed

        ordered_group_ids = annotate_message_groups(messages)
        grouped = _group_messages_by_id(messages)
        kinds = _group_kind_map(messages)
        minimum_retained_ids = _minimum_retained_group_ids(messages, ordered_group_ids, kinds)
        for group_id in ordered_group_ids:
            if kinds.get(group_id) == "system" or group_id in minimum_retained_ids:
                continue
            for message in grouped.get(group_id, []):
                changed = set_excluded(message, excluded=True, reason="token_budget_fallback") or changed
            if included_token_count(messages) <= self.token_budget:
                break
        if included_token_count(messages) <= self.token_budget:
            return changed

        # Strict budget enforcement fallback: if anchors alone exceed budget, exclude remaining groups.
        for group_id in ordered_group_ids:
            if kinds.get(group_id) != "system" or group_id in minimum_retained_ids:
                continue
            for message in grouped.get(group_id, []):
                changed = set_excluded(message, excluded=True, reason="token_budget_fallback_strict") or changed
            if included_token_count(messages) <= self.token_budget:
                break
        return changed


async def _run_compaction_strategy(
    messages: list[Message],
    *,
    strategy: CompactionStrategy,
    tokenizer: TokenizerProtocol | None = None,
    phase: str,
) -> bool:
    """Apply a strategy and log aggregate metrics when it changes context."""
    resolved_tokenizer = tokenizer
    if resolved_tokenizer is None:
        strategy_tokenizer = getattr(strategy, "tokenizer", None)
        if isinstance(strategy_tokenizer, TokenizerProtocol):
            resolved_tokenizer = strategy_tokenizer

    annotate_message_groups(messages)
    if resolved_tokenizer is not None:
        annotate_token_counts(messages, tokenizer=resolved_tokenizer)
    before_message_count = _count_included_messages(messages)
    before_token_count = included_token_count(messages) if resolved_tokenizer is not None else None

    changed = await strategy(messages)
    if not changed:
        return False

    annotate_message_groups(messages)
    if resolved_tokenizer is not None:
        annotate_token_counts(messages, tokenizer=resolved_tokenizer)
    after_message_count = _count_included_messages(messages)
    after_token_count = included_token_count(messages) if resolved_tokenizer is not None else None
    strategy_name = getattr(strategy, "__name__", type(strategy).__name__)
    logger.info(
        "Compaction applied",
        extra={
            "compaction_phase": phase,
            "compaction_strategy": strategy_name,
            "compaction_included_messages_before": before_message_count,
            "compaction_included_messages_after": after_message_count,
            "compaction_included_tokens_before": before_token_count,
            "compaction_included_tokens_after": after_token_count,
        },
    )
    return True


async def apply_compaction(
    messages: list[Message],
    *,
    strategy: CompactionStrategy | None,
    tokenizer: TokenizerProtocol | None = None,
) -> list[Message]:
    """Apply configured compaction and return projected model-input messages."""
    if strategy is None:
        return messages
    await _run_compaction_strategy(
        messages,
        strategy=strategy,
        tokenizer=tokenizer,
        phase="in_run",
    )
    return project_included_messages(messages)


COMPACTION_STATE_KEY: Final[str] = "_compaction_messages"


def _set_attribution_source_id(message: Message, source_id: str) -> None:
    attribution = message.additional_properties.get("_attribution")
    merged: dict[str, Any] = dict(cast(Mapping[str, Any], attribution)) if isinstance(attribution, Mapping) else {}
    merged["source_id"] = source_id
    message.additional_properties["_attribution"] = merged


def _resolve_synthetic_message_sources(
    messages: Sequence[Message], source_by_id: Mapping[int, str]
) -> dict[str, frozenset[str] | None]:
    """Map synthetic summary ids to the sources of the messages they replace, or None when unknown."""
    replaced_by_summary: dict[str, list[Message]] = {}
    for message in messages:
        annotation = message.additional_properties.get(GROUP_ANNOTATION_KEY)
        if isinstance(annotation, Mapping):
            summary_id = cast(Mapping[str, Any], annotation).get(SUMMARIZED_BY_SUMMARY_ID_KEY)
            if isinstance(summary_id, str):
                replaced_by_summary.setdefault(summary_id, []).append(message)

    resolved: dict[str, frozenset[str] | None] = {}

    def resolve(summary_id: str, visiting: frozenset[str]) -> frozenset[str] | None:
        if summary_id in resolved:
            return resolved[summary_id]
        if summary_id in visiting or not replaced_by_summary.get(summary_id):
            return None
        sources: set[str] = set()
        for replaced in replaced_by_summary[summary_id]:
            source = source_by_id.get(id(replaced))
            if source is not None:
                sources.add(source)
                continue
            nested = resolve(replaced.message_id, visiting | {summary_id}) if replaced.message_id else None
            if nested is None:
                resolved[summary_id] = None
                return None
            sources.update(nested)
        resolved[summary_id] = frozenset(sources)
        return resolved[summary_id]

    for summary_id in replaced_by_summary:
        resolve(summary_id, frozenset())
    return resolved


class CompactionProvider(ContextProvider):
    """Context provider that compacts messages before and after agent runs.

    This provider accepts two separate strategies:

    - ``before_strategy``: Runs in ``before_run`` on messages already in the
      context (loaded by earlier providers such as a history provider).
      Compacts the loaded history before it reaches the model.
    - ``after_strategy``: Runs in ``after_run`` on the accumulated messages
      stored by a history provider in session state. This compacts the
      persisted history so the next turn starts with a smaller context.

    Either strategy may be ``None`` to skip that phase.

    Examples:
        .. code-block:: python

            from agent_framework import Agent, CompactionProvider, InMemoryHistoryProvider
            from agent_framework._compaction import (
                SlidingWindowStrategy,
                ToolResultCompactionStrategy,
            )

            history = InMemoryHistoryProvider()
            compaction = CompactionProvider(
                before_strategy=SlidingWindowStrategy(keep_last_groups=20),
                after_strategy=ToolResultCompactionStrategy(keep_last_tool_call_groups=1),
                history_source_id=history.source_id,
            )
            agent = Agent(
                client=client,
                name="assistant",
                context_providers=[history, compaction],
            )
            session = agent.create_session()
            await agent.run("Hello", session=session)
    """

    # Compacting persisted history mid-task rewrites the transcript the loop
    # still works from, so defer it to the end of the user turn.
    after_run_once_per_turn = True

    def __init__(
        self,
        *,
        before_strategy: CompactionStrategy | None = None,
        after_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        source_id: str = "compaction",
        history_source_id: str = "in_memory",
    ) -> None:
        """Create a compaction provider.

        Keyword Args:
            before_strategy: Strategy applied to loaded context messages before
                the model runs. ``None`` to skip pre-run compaction.
            after_strategy: Strategy applied to stored history messages after
                the model runs. Requires ``history_source_id`` to locate the
                messages in session state. ``None`` to skip post-run compaction.
            tokenizer: Optional tokenizer for token-aware strategies.
            source_id: Provider source id (default ``"compaction"``).
            history_source_id: The ``source_id`` of the history provider whose
                stored messages the ``after_strategy`` should compact
                (default ``"in_memory"``).
        """
        super().__init__(source_id)
        self.before_strategy = before_strategy
        self.after_strategy = after_strategy
        self.tokenizer = tokenizer
        self.history_source_id = history_source_id

    async def before_run(
        self,
        *,
        agent: Any,
        session: Any,
        context: Any,
        state: dict[str, Any],
    ) -> None:
        """Compact messages already present in the context from earlier providers."""
        mark_feature_used(FeatureIndex.CORE_COMPACTION_PROVIDER)
        if self.before_strategy is None:
            return

        all_messages: list[Message] = context.get_messages()
        if not all_messages:
            return

        # Track each original message's source before compaction
        source_by_id: dict[int, str] = {
            id(message): sid for sid, msgs in context.context_messages.items() for message in msgs
        }

        summary_inputs: dict[int, tuple[Message, tuple[Message, ...]]] = {}
        token = _SUMMARY_INPUTS.set(summary_inputs)
        try:
            await _run_compaction_strategy(
                all_messages,
                strategy=self.before_strategy,
                tokenizer=self.tokenizer,
                phase="before_run",
            )
        finally:
            _SUMMARY_INPUTS.reset(token)

        projected = project_included_messages(all_messages)
        if isinstance(context, SessionContext):
            bindings = context._compaction_inputs  # pyright: ignore[reportPrivateUsage]

            def original_inputs(message: Message) -> tuple[tuple[str, Message], ...] | None:
                message_identity = id(message)
                if message_identity in bindings:
                    return bindings[message_identity][1]
                if message_identity in source_by_id:
                    return ((source_by_id[message_identity], message),)

                inputs: dict[tuple[str, int], Message] = {}
                if message_identity in summary_inputs:
                    for child in summary_inputs[message_identity][1]:
                        if not (origins := original_inputs(child)):
                            inputs.clear()
                            break
                        inputs.update(((source, id(original)), original) for source, original in origins)
                resolved = tuple((source, original) for (source, _), original in inputs.items()) or None
                bindings[message_identity] = (message, resolved)
                return resolved

            for message in projected:
                if id(message) not in source_by_id:
                    original_inputs(message)

        # Synthetic messages inherit a source only when everything they replace came from that one
        # source; otherwise they go to this provider's own bucket so source-filtered history
        # providers never persist content derived from other sources.
        synthetic_sources = _resolve_synthetic_message_sources(all_messages, source_by_id)
        bucket_order: list[str] = list(context.context_messages)
        rebuilt: dict[str, list[Message]] = {sid: [] for sid in bucket_order}
        projected_order: list[tuple[str, Message]] = []
        for index, message in enumerate(projected):
            sid = source_by_id.get(id(message))
            if sid is None:
                sources = synthetic_sources.get(message.message_id) if message.message_id else None
                sid = next(iter(sources)) if sources is not None and len(sources) == 1 else self.source_id
                _set_attribution_source_id(message, sid)
                if sid not in rebuilt:
                    next_sid = next(
                        (source_by_id[id(later)] for later in projected[index + 1 :] if id(later) in source_by_id),
                        None,
                    )
                    position = bucket_order.index(next_sid) if next_sid is not None else len(bucket_order)
                    bucket_order.insert(position, sid)
                    rebuilt[sid] = []
            rebuilt[sid].append(message)
            projected_order.append((sid, message))

        context.context_messages.clear()
        context.context_messages.update((sid, rebuilt[sid]) for sid in bucket_order)
        if isinstance(context, SessionContext):
            bucket_sources = (sid for sid in bucket_order for _ in rebuilt[sid])
            context._compacted_message_order = (  # pyright: ignore[reportPrivateUsage]
                tuple(projected_order)
                if any(source != bucket for (source, _), bucket in zip(projected_order, bucket_sources, strict=True))
                else ()
            )

    async def after_run(
        self,
        *,
        agent: Any,
        session: Any,
        context: Any,
        state: dict[str, Any],
    ) -> None:
        """Compact stored history messages after the model runs."""
        if self.after_strategy is None:
            return

        # Access the history provider's stored messages from session state.
        history_state_raw = session.state.get(self.history_source_id) if session else None
        if not isinstance(history_state_raw, dict):
            return
        history_state: dict[str, Any] = history_state_raw  # type: ignore[assignment]
        raw_messages = history_state.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            return
        stored_messages: list[Message] = raw_messages  # type: ignore[assignment]

        await _run_compaction_strategy(
            stored_messages,
            strategy=self.after_strategy,
            tokenizer=self.tokenizer,
            phase="after_run",
        )

        # Keep all messages (including excluded) in storage so annotations are
        # preserved. The history provider's ``skip_excluded`` flag controls
        # whether excluded messages are loaded on the next turn.


class ContextWindowCompactionStrategy:
    """Token-budget compaction derived from a model's context window size.

    Computes an input budget from the model's context window and output token
    limits, then applies a two-phase compaction pipeline:

    1. **Tool result eviction** — collapses older tool-call groups into summaries
       when included tokens exceed ``tool_eviction_threshold`` of the input budget.
    2. **Truncation** — removes oldest non-system groups when included tokens
       exceed ``truncation_threshold`` of the input budget.

    Each phase checks its threshold explicitly. Token counts are refreshed
    after tool-result eviction before deciding whether destructive truncation
    is necessary. If protected groups still exceed the input budget after
    truncation, the strategy preserves them and emits a structured warning.

    Examples:
        .. code-block:: python

            from agent_framework import ContextWindowCompactionStrategy, CompactionProvider

            strategy = ContextWindowCompactionStrategy(
                max_context_window_tokens=128_000,
                max_output_tokens=16_384,
            )
            provider = CompactionProvider(before_strategy=strategy)
    """

    DEFAULT_TOOL_EVICTION_THRESHOLD: float = 0.5
    """Default fraction of input budget at which tool result eviction triggers."""

    DEFAULT_TRUNCATION_THRESHOLD: float = 0.8
    """Default fraction of input budget at which truncation triggers."""

    def __init__(
        self,
        *,
        max_context_window_tokens: int,
        max_output_tokens: int,
        tokenizer: TokenizerProtocol | None = None,
        tool_eviction_threshold: float = DEFAULT_TOOL_EVICTION_THRESHOLD,
        truncation_threshold: float = DEFAULT_TRUNCATION_THRESHOLD,
        keep_last_tool_call_groups: int = 4,
        preserve_first_user_group: bool = False,
        preserve_latest_user_group: bool = False,
    ) -> None:
        """Create a context-window compaction strategy.

        Keyword Args:
            max_context_window_tokens: The model's maximum context window size
                in tokens (e.g. 128,000).
            max_output_tokens: The model's maximum output tokens per response
                (e.g. 16,384).
            tokenizer: Token counter for measuring message sizes. Defaults to
                :class:`CharacterEstimatorTokenizer` (4 chars/token heuristic).
            tool_eviction_threshold: Fraction of input budget (0.0, 1.0] at
                which tool result eviction triggers. Defaults to 0.5.
            truncation_threshold: Fraction of input budget (0.0, 1.0] at which
                truncation triggers. Must be ≥ ``tool_eviction_threshold``.
                Defaults to 0.8.
            keep_last_tool_call_groups: Number of most recent tool-call groups
                to retain verbatim during tool eviction. Older groups are
                collapsed into summaries. Defaults to 4.
            preserve_first_user_group: Whether destructive truncation preserves
                the earliest user group. Defaults to False.
            preserve_latest_user_group: Whether destructive truncation preserves
                the latest user group when it is still included. Defaults to
                False.

        Raises:
            ValueError: If thresholds are out of range or inconsistent.
        """
        if max_context_window_tokens <= 0:
            raise ValueError("max_context_window_tokens must be positive.")
        if max_output_tokens < 0 or max_output_tokens >= max_context_window_tokens:
            raise ValueError("max_output_tokens must be >= 0 and < max_context_window_tokens.")
        if not (0.0 < tool_eviction_threshold <= 1.0):
            raise ValueError("tool_eviction_threshold must be in (0.0, 1.0].")
        if not (0.0 < truncation_threshold <= 1.0):
            raise ValueError("truncation_threshold must be in (0.0, 1.0].")
        if truncation_threshold < tool_eviction_threshold:
            raise ValueError("truncation_threshold must be >= tool_eviction_threshold.")

        resolved_tokenizer = tokenizer or CharacterEstimatorTokenizer()
        input_budget = max_context_window_tokens - max_output_tokens
        tool_eviction_tokens = int(input_budget * tool_eviction_threshold)
        truncation_tokens = int(input_budget * truncation_threshold)

        self.max_context_window_tokens = max_context_window_tokens
        self.max_output_tokens = max_output_tokens
        self.input_budget_tokens = input_budget
        self.tool_eviction_threshold = tool_eviction_threshold
        self.truncation_threshold = truncation_threshold
        self.tokenizer = resolved_tokenizer
        self._tool_eviction_tokens = tool_eviction_tokens
        self._truncation_tokens = truncation_tokens

        self._tool_eviction = ToolResultCompactionStrategy(
            keep_last_tool_call_groups=keep_last_tool_call_groups,
        )
        self._truncation = TruncationStrategy(
            max_n=truncation_tokens,
            compact_to=tool_eviction_tokens,
            tokenizer=resolved_tokenizer,
            preserve_first_user_group=preserve_first_user_group,
            preserve_latest_user_group=preserve_latest_user_group,
        )

    async def __call__(self, messages: list[Message]) -> bool:
        """Apply the two-phase compaction pipeline.

        Returns:
            True if compaction changed message inclusion; otherwise False.
        """
        annotate_message_groups(messages)
        annotate_token_counts(messages, tokenizer=self.tokenizer)

        changed = False
        if included_token_count(messages) > self._tool_eviction_tokens:
            changed = await self._tool_eviction(messages)
            annotate_message_groups(messages)
            annotate_token_counts(messages, tokenizer=self.tokenizer)

        if included_token_count(messages) > self._truncation_tokens:
            changed = (await self._truncation(messages)) or changed
        remaining_tokens = included_token_count(messages)
        if remaining_tokens > self.input_budget_tokens:
            logger.warning(
                "Compaction could not fit protected messages within the input budget",
                extra={
                    "compaction_strategy": type(self).__name__,
                    "compaction_included_tokens_after": remaining_tokens,
                    "compaction_input_budget_tokens": self.input_budget_tokens,
                },
            )
        return changed


__all__ = [
    "COMPACTION_STATE_KEY",
    "EXCLUDED_KEY",
    "EXCLUDE_REASON_KEY",
    "GROUP_ANNOTATION_KEY",
    "GROUP_HAS_REASONING_KEY",
    "GROUP_ID_KEY",
    "GROUP_INDEX_KEY",
    "GROUP_KIND_KEY",
    "GROUP_TOKEN_COUNT_KEY",
    "SUMMARIZED_BY_SUMMARY_ID_KEY",
    "SUMMARY_OF_GROUP_IDS_KEY",
    "SUMMARY_OF_MESSAGE_IDS_KEY",
    "AgentTriggeredCompactionStrategy",
    "CharacterEstimatorTokenizer",
    "CompactionProvider",
    "CompactionStrategy",
    "ContextWindowCompactionStrategy",
    "GroupKind",
    "SelectiveToolCallCompactionStrategy",
    "SlidingWindowStrategy",
    "SummarizationStrategy",
    "TokenBudgetComposedStrategy",
    "TokenizerProtocol",
    "ToolResultCompactionStrategy",
    "TruncationStrategy",
    "UnloadSkillsCompactionStrategy",
    "annotate_message_groups",
    "annotate_token_counts",
    "append_compaction_message",
    "apply_compaction",
    "extend_compaction_messages",
    "group_messages",
    "included_messages",
    "included_token_count",
    "project_included_messages",
]
