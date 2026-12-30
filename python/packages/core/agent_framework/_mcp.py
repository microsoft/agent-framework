# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import base64
import json
import logging
import ntpath
import os
import re
import sys
import warnings
from abc import abstractmethod
from array import array
from bisect import bisect_left
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Coroutine, Generator, Mapping, Sequence
from contextlib import AsyncExitStack, _AsyncGeneratorContextManager, asynccontextmanager, contextmanager  # type: ignore
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import date, datetime
from http.cookiejar import CookieJar, DefaultCookiePolicy
from inspect import currentframe, isawaitable
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self, TypeAlias, TypedDict, TypeVar, cast

if sys.version_info >= (3, 13):
    from warnings import deprecated  # pragma: no cover
else:
    from typing_extensions import deprecated  # pragma: no cover


from opentelemetry import context as otel_context
from opentelemetry import propagate
from opentelemetry import trace as otel_trace
from pydantic_core import to_jsonable_python

from ._feature_stage import (
    ExperimentalFeature,
    ExperimentalWarning,
    _warn_on_feature_use,  # pyright: ignore[reportPrivateUsage]
    experimental,
)
from ._serialization import make_json_safe
from ._telemetry import FeatureIndex, mark_feature_used
from ._tools import (
    _FUNCTION_RESULT_CARRIER_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
    _FUNCTION_RESULT_PAYLOAD_BUDGET_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
    FunctionTool,
    _FunctionResultCarrier,  # pyright: ignore[reportPrivateUsage]
    _FunctionResultPayloadBudget,  # pyright: ignore[reportPrivateUsage]
)
from ._types import (
    Annotation,
    ChatOptions,
    Content,
    Message,
)
from .exceptions import ToolException, ToolExecutionException, UserInputRequiredException
from .observability import (
    _MCP_SERVER_NAME_PROPERTY,  # pyright: ignore[reportPrivateUsage]
    _MCP_SERVER_URL_PROPERTY,  # pyright: ignore[reportPrivateUsage]
    OtelAttr,
    _mcp_server_endpoint,  # pyright: ignore[reportPrivateUsage]
    create_mcp_client_span,
    set_mcp_span_error,
)

if TYPE_CHECKING:
    # TODO(jpalvarezl): clean up and consolidate under httpx2
    import httpx2
    from httpx import Request
    from mcp import Client, types
    from mcp.client import IncomingMessage
    from mcp.client.context import ClientRequestContext
    from mcp.client.session import ClientSession
    from mcp.extensions.skills.client import SkillsClient

    from ._clients import SupportsChatGetResponse
    from ._middleware import FunctionInvocationContext
    from ._skills import (
        MCPSkillsSource,
        MCPSkillsSourceOptions,
        _MCPSkillsOperationScope,  # pyright: ignore[reportPrivateUsage]
        _SkillResultAdapterFactory,  # pyright: ignore[reportPrivateUsage]
    )


logger = logging.getLogger(__name__)

_MCPListResultT = TypeVar(
    "_MCPListResultT",
    "types.ListToolsResult",
    "types.ListPromptsResult",
)


def _mcp_input_schemas_equal(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Compare MCP schemas by JSON value and type, independent of object key order."""
    return json.dumps(left, sort_keys=True, separators=(",", ":"), allow_nan=False) == json.dumps(
        right, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _mcp_exception_log_level() -> Literal[10] | None:
    """Return the automatic exception log level allowed by observability settings."""
    from .observability import OBSERVABILITY_SETTINGS

    return 10 if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED else None


def _log_mcp_exception(
    level: int,
    exception: BaseException,
    sensitive_message: str,
    *sensitive_args: object,
    redacted_message: str,
    sensitive_exc_info: bool | BaseException = False,
) -> None:
    """Log an MCP exception without exporting details unless explicitly enabled."""
    from .observability import OBSERVABILITY_SETTINGS

    if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
        message = sensitive_message
        args = sensitive_args
        exc_info = sensitive_exc_info
    else:
        message = "%s (%s)."
        args = (redacted_message, type(exception).__name__)
        exc_info = False

    if level == logging.DEBUG:
        logger.debug(message, *args, exc_info=exc_info)
    elif level == logging.WARNING:
        logger.warning(message, *args, exc_info=exc_info)
    elif level == logging.ERROR:
        logger.error(message, *args, exc_info=exc_info)
    else:
        logger.log(level, message, *args, exc_info=exc_info)


def _mcp_tool_exception(
    message: str,
    inner_exception: Exception | None = None,
) -> ToolException:
    """Create an MCP tool lifecycle exception without leaking details through automatic logs."""
    return ToolException(
        message,
        inner_exception=inner_exception,
        log_level=_mcp_exception_log_level(),
    )


def _mcp_tool_execution_exception(
    message: str,
    inner_exception: Exception | None = None,
) -> ToolExecutionException:
    """Create an MCP tool exception without leaking details through automatic logs."""
    return ToolExecutionException(
        message,
        inner_exception=inner_exception,
        log_level=_mcp_exception_log_level(),
    )


if TYPE_CHECKING:
    _MCPSamplingContentBlock: TypeAlias = (
        types.TextContent
        | types.ImageContent
        | types.AudioContent
        | types.EmbeddedResource
        | types.ResourceLink
        | types.ToolUseContent
    )
else:
    _MCPSamplingContentBlock = Any


class MCPSpecificApproval(TypedDict, total=False):
    """Represents the specific approval mode for an MCP tool.

    When using this mode, the user specifies which tools always or never require approval and may set
    ``default`` for every other tool and prompt.
    Names match raw remote names or unambiguous prefixed names when the raw name already
    matches its normalized form. Normalized-only aliases do not match. Discovery raises
    ``ToolExecutionException`` if a configured name matches multiple raw remote names.
    A name list given as a single string is treated as one name.

    A tool or prompt resolves in this order: a name in ``always_require_approval`` requires approval, otherwise
    a name in ``never_require_approval`` does not, otherwise ``default`` applies. Without ``default``, a tool or
    prompt named in neither list does not require approval, which is the framework default. Setting
    ``never_require_approval`` without ``default`` emits a ``FutureWarning`` because this fallback may change
    in a future release; set ``default`` explicitly. Hosted MCP tools do not read ``default``.

    Attributes:
        always_require_approval: A sequence of tool names that always require approval.
        never_require_approval: A sequence of tool names that never require approval.
        default: The approval mode for tools and prompts named in neither list. Use ``"always_require"`` to
            require approval for every tool except those in ``never_require_approval``, or ``"never_require"``
            to require approval only for the tools in ``always_require_approval``. ``None`` means not set.
    """

    always_require_approval: Collection[str] | None
    never_require_approval: Collection[str] | None
    default: Literal["always_require", "never_require"] | None


MCPToolResultContentMode = Literal[
    "structured_first",
    "content_first",
    "content_only",
    "structured_only",
    "both",
]
"""How model-visible text is selected when a tool result has both ``content`` and ``structuredContent``.

MCP servers disagree on whether the two fields are duplicates or complementary (#7866).
Callers pick an explicit policy:

- ``structured_first`` (default): use ``structuredContent`` when present, else ``content``. When the result
  has text content and ``url_citation`` entries in ``structuredContent.annotations`` or a content block's
  ``_meta.annotations`` (for example, Foundry Toolbox web search), the text content is kept before
  ``structuredContent`` and the citations are attached as framework annotations. Without text content, citations
  are attached without spans to the selected structured result, when present.
- ``content_first``: use ``content`` when non-empty, else ``structuredContent``
- ``content_only``: ignore ``structuredContent`` for the model-visible result
- ``structured_only``: ignore ``content`` for the model-visible result; attach recognized citations from
  structured and content metadata without spans to the selected structured result
- ``both``: append serialized ``structuredContent`` after ``content`` blocks

The full MCP payload is still retained on the Host channel regardless of mode.
Custom ``parse_tool_results`` overrides this policy entirely.
"""

_MCPCitationKey: TypeAlias = tuple[str, str | None, int | None, int | None]


def _utf16_surrogate_offsets(text: str) -> tuple[int, array[int]]:
    """Return UTF-16 length and low-surrogate offsets belonging to pairs."""
    offset = 0
    previous_high = False
    low_offsets = array("Q")
    for character in text:
        code = ord(character)
        if code > 0xFFFF:
            low_offsets.append(offset + 1)
            offset += 2
            previous_high = False
        else:
            if previous_high and 0xDC00 <= code <= 0xDFFF:
                low_offsets.append(offset)
            previous_high = 0xD800 <= code <= 0xDBFF
            offset += 1
    return offset, low_offsets


def _parse_mcp_url_citation(value: Any) -> tuple[Annotation, _MCPCitationKey] | None:
    """Validate an MCP ``url_citation`` entry."""
    if not isinstance(value, Mapping):
        return None
    raw = cast(Mapping[str, Any], value)
    url = raw.get("url")
    if raw.get("type") != "url_citation" or not isinstance(url, str) or not url.strip():
        return None

    raw_title = raw.get("title")
    title = raw_title if isinstance(raw_title, str) else None
    raw_start, raw_end = raw.get("start_index"), raw.get("end_index")
    start = raw_start if type(raw_start) is int else None
    end = raw_end if type(raw_end) is int else None
    citation = Annotation(type="citation", url=url)
    if title is not None:
        citation["title"] = title
    return citation, (url, title, start, end)


def _attach_mcp_citation_span(
    citation: Annotation, key: _MCPCitationKey, text_utf16_length: int, low_offsets: Sequence[int]
) -> None:
    _, _, start, end = key
    if start is not None and end is not None and 0 <= start <= end <= text_utf16_length:
        # Citation offsets use UTF-16 code units; framework spans use Python text offsets.
        start_pairs = bisect_left(low_offsets, start)
        end_pairs = bisect_left(low_offsets, end)
        if (start_pairs == len(low_offsets) or low_offsets[start_pairs] != start) and (
            end_pairs == len(low_offsets) or low_offsets[end_pairs] != end
        ):
            citation["annotated_regions"] = [
                {
                    "type": "text_span",
                    "start_index": start - start_pairs,
                    "end_index": end - end_pairs,
                }
            ]


def _mcp_block_annotations(item: Any) -> list[Any]:
    """Collect annotation metadata from an MCP content block and its embedded resource."""
    metadata: list[Any] = [getattr(item, "meta", None)]
    resource = getattr(item, "resource", None)
    if resource is not None:
        metadata.append(getattr(resource, "meta", None))
    annotations: list[Any] = []
    for entry in metadata:
        if isinstance(entry, Mapping):
            values = cast(Mapping[str, Any], entry).get("annotations")
            if isinstance(values, list):
                annotations.extend(cast(list[Any], values))
    return annotations


def _project_mcp_url_citations(
    mcp_type: types.CallToolResult,
    content_items: list[Content],
    structured_block: Content | None,
    *,
    structured_only: bool = False,
) -> list[Content] | None:
    """Attach URL citations to the selected MCP result content.

    Keep cited text before structured content unless only structured content is selected. When text is not
    selected, attach recognized citations without spans to the structured block, if present. Returns ``None``
    when the result is an error or has no recognized ``url_citation`` entries. ``content_items`` must hold
    exactly one parsed item per MCP content block.
    """
    if mcp_type.is_error:
        return None
    structured: Any = mcp_type.structured_content
    structured_values = (
        cast(Mapping[str, Any], structured).get("annotations") if isinstance(structured, Mapping) else None
    )
    structured_annotations = cast(list[Any], structured_values) if isinstance(structured_values, list) else []
    block_annotations = [_mcp_block_annotations(item) for item in mcp_type.content]
    if not any(
        _parse_mcp_url_citation(value) is not None
        for value in [*structured_annotations, *(value for values in block_annotations for value in values)]
    ):
        return None
    has_text_content = any(item.type == "text" and item.text for item in content_items)
    if structured_block is not None and (structured_only or not has_text_content):
        citations: list[Annotation] = []
        seen: set[_MCPCitationKey] = set()
        all_annotations = [
            *structured_annotations,
            *(value for values in block_annotations for value in values),
        ]
        for value in all_annotations:
            parsed = _parse_mcp_url_citation(value)
            if parsed is not None and parsed[1] not in seen:
                citations.append(parsed[0])
                seen.add(parsed[1])
        if citations:
            structured_block.annotations = [*(structured_block.annotations or []), *citations]
        return [structured_block]

    # Match aggregate and block-owned occurrences without collapsing repeated citations.
    block_citations: dict[_MCPCitationKey, int] = {}
    for item, values in zip(content_items, block_annotations, strict=True):
        text_utf16_length, low_offsets = (
            _utf16_surrogate_offsets(item.text)
            if values and item.type == "text" and item.text is not None
            else (None, array("Q"))
        )
        item_citations = list(item.annotations or [])
        item_seen: set[_MCPCitationKey] = set()
        for value in values:
            parsed = _parse_mcp_url_citation(value)
            if parsed is not None and parsed[1] not in item_seen:
                if text_utf16_length is not None:
                    _attach_mcp_citation_span(parsed[0], parsed[1], text_utf16_length, low_offsets)
                item_citations.append(parsed[0])
                item_seen.add(parsed[1])
                block_citations[parsed[1]] = block_citations.get(parsed[1], 0) + 1
        if item_citations:
            item.annotations = item_citations

    unbound: list[Annotation] = []
    for value in structured_annotations:
        parsed = _parse_mcp_url_citation(value)
        if parsed is None:
            continue
        if block_citations.get(parsed[1]):
            block_citations[parsed[1]] -= 1
        else:
            unbound.append(parsed[0])
    if structured_block is None:
        return content_items
    if unbound:
        structured_block.annotations = [*(structured_block.annotations or []), *unbound]
    return [*content_items, structured_block]


_MCP_REMOTE_NAME_KEY = "_mcp_remote_name"
_MCP_IS_TOOL_KEY = "_mcp_is_tool"
_MCP_NORMALIZED_NAME_KEY = "_mcp_normalized_name"
_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY = "_mcp_tool_result_host_payload"
_MCP_TOOL_RESULT_SECURITY_META_KEY = "_mcp_tool_result_security_meta"
_MCP_PROGRESSIVE_LIST_TOOL_NAME = "list_mcp_tools"
_MCP_PROGRESSIVE_LOAD_TOOL_NAME = "load_tool"
_MCP_PROGRESSIVE_UNLOAD_TOOL_NAME = "unload_tool"
# Reserved key in an ``additional_tool_argument_names`` mapping that applies its
# values to every tool on the server rather than a single named tool.
_MCP_GLOBAL_EXTRA_ARGS_KEY = "*"
_MCP_META_LABEL_PATTERN = r"[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_MCP_META_KEY_PATTERN = re.compile(
    rf"^(?:(?:{_MCP_META_LABEL_PATTERN})(?:\.{_MCP_META_LABEL_PATTERN})*/)?"
    r"[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?$"
)
# Framework kwargs that flow through the function-invocation pipeline (via
# ``FunctionInvocationContext.kwargs``) but must never be forwarded to an MCP
# server: they are internal objects that the MCP SDK cannot serialize. They are
# dropped as a safety net when a tool declares one of them in its schema, unless
# the user explicitly opts the name back in via ``additional_tool_argument_names``
# (explicit extras always win over the denylist).
# - chat_options/tools/tool_choice/session/thread: framework runtime objects.
# - conversation_id: internal tracking ID used by services like Azure AI.
# - options: metadata/store used by AG-UI for Azure AI client requirements.
# - response_format: a Pydantic model class for structured output (not serializable).
# - _meta: reserved key extracted separately as MCP request metadata.
_MCP_FRAMEWORK_DENYLIST: frozenset[str] = frozenset({
    "chat_options",
    "tools",
    "tool_choice",
    "session",
    "thread",
    "conversation_id",
    "options",
    "response_format",
    "_meta",
})
# object is a reference to the owner of the headers, so we keep track which headers belong to which tool
_mcp_call_headers: ContextVar[tuple[object, dict[str, str]] | None] = ContextVar("_mcp_call_headers")


@dataclass(frozen=True)
class _MCPToolRuntimeContext:
    owner: object
    runtime_kwargs: Mapping[str, Any]
    result_capture: _MCPResultCapture | None = None


_mcp_tool_runtime_context: ContextVar[_MCPToolRuntimeContext | None] = ContextVar(
    "_mcp_tool_runtime_context",
    default=None,
)
_MCP_HEADER_OWNER_EXTENSION = "agent_framework.mcp_header_owner"
_MCP_INJECTED_HEADER_KEYS_EXTENSION = "agent_framework.mcp_injected_header_keys"
_MCP_REQUEST_HEADERS_EXTENSION = "agent_framework.mcp_request_headers"
_MCPHeaderIdentity: TypeAlias = tuple[tuple[str, str], ...]
_MCP_DEFAULT_READ_TIMEOUT_SECONDS = 30
MCP_DEFAULT_SSE_READ_TIMEOUT = 60 * 5
_MCP_SUBSCRIPTION_RETRY_INITIAL_DELAY = 0.1
_MCP_SUBSCRIPTION_RETRY_MAX_DELAY = 2.0

_DEFAULT_MCP_DISCOVERY_MAX_PAGES = 100
_DEFAULT_MCP_DISCOVERY_MAX_ITEMS = 1_000
_DEFAULT_MCP_HOST_PAYLOAD_SIZE_BYTES = 1024 * 1024
_MAX_MCP_SECURITY_META_SIZE_BYTES = 4096


@dataclass
class _MCPHTTPInvocation:
    """Track a live network attempt, including callbacks that inherit its context."""

    owner: object
    parent: _MCPHTTPInvocation | None
    runtime_kwargs: Mapping[str, Any]
    connection: _MCPConnection | None = None
    active_depth: int = 0


_mcp_http_invocation: ContextVar[_MCPHTTPInvocation | None] = ContextVar("_mcp_http_invocation", default=None)

# Host runtime kwargs of the agent run or skill tool call that issues MCP Skills requests.
_mcp_skills_runtime_kwargs: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "_mcp_skills_runtime_kwargs", default=None
)


@contextmanager
def _mcp_skills_runtime_scope(runtime_kwargs: Mapping[str, Any]) -> Generator[None]:
    """Make *runtime_kwargs* available to MCP Skills requests issued in this scope."""
    token = _mcp_skills_runtime_kwargs.set(dict(runtime_kwargs))
    try:
        yield
    finally:
        _mcp_skills_runtime_kwargs.reset(token)


class _MCPDiscoveryRestart(Exception):
    """Restart staged discovery when its connection is replaced."""


def _retain_mcp_result_security_meta(mcp_type: Any) -> dict[str, Any] | None:
    """Retain bounded, JSON-safe MCP IFC metadata independently of generic payload budgets."""
    raw_meta = getattr(mcp_type, "meta", None)
    if not isinstance(raw_meta, Mapping) or "ifc" not in raw_meta:
        return None

    raw_meta_mapping = cast(Mapping[str, Any], raw_meta)
    raw_security_meta: dict[str, Any] = {"ifc": raw_meta_mapping["ifc"]}
    if _json_size_exceeds(raw_security_meta, _MAX_MCP_SECURITY_META_SIZE_BYTES):
        logger.warning("MCP result _meta.ifc exceeds the independent security metadata limit.")
        return {"retained": False}

    try:
        copied = cast(
            dict[str, Any],
            to_jsonable_python(raw_security_meta, fallback=str),
        )
    except (TypeError, ValueError):
        logger.warning("MCP result _meta.ifc could not be retained safely.")
        return {"retained": False}

    if len(json.dumps(copied).encode("utf-8")) > _MAX_MCP_SECURITY_META_SIZE_BYTES:
        logger.warning("MCP result _meta.ifc exceeds the independent security metadata limit.")
        return {"retained": False}

    return {"retained": True, "meta": copied}


@dataclass
class _MCPResultCapture:
    """Collect one generated MCP result without affecting its public return shape."""

    max_size_bytes: int | None
    aggregate_budget: _FunctionResultPayloadBudget | None
    apply_server_meta_to_model_items: bool
    retain_generic_payload: bool = True
    host_payload: dict[str, Any] | None = None
    meta: dict[str, Any] | None = None
    security_meta: dict[str, Any] | None = None
    recorded: bool = False
    meta_prepared: bool = False
    security_meta_prepared: bool = False

    def prepare_security_meta(self, mcp_type: Any) -> dict[str, Any] | None:
        """Retain security-relevant MCP metadata outside generic payload budgets."""
        if self.security_meta_prepared:
            return self.security_meta
        self.security_meta_prepared = True
        self.security_meta = _retain_mcp_result_security_meta(mcp_type)
        return self.security_meta

    def prepare_meta(self, mcp_type: Any) -> dict[str, Any] | None:
        if self.meta_prepared:
            return self.meta
        self.meta_prepared = True

        effective_limit = self.max_size_bytes
        if self.aggregate_budget is not None:
            remaining = self.aggregate_budget.remaining(self.max_size_bytes)
            if remaining == 0:
                logger.warning("Omitting MCP result _meta because the request retention budget is exhausted.")
                return None
            if remaining is not None:
                effective_limit = min(effective_limit, remaining) if effective_limit is not None else remaining

        meta = _mcp_tool_result_meta(mcp_type, max_size_bytes=effective_limit)
        if meta is None:
            return None
        encoded_size = len(json.dumps(meta).encode("utf-8"))
        if self.aggregate_budget is not None and not self.aggregate_budget.reserve(encoded_size, self.max_size_bytes):
            logger.warning("Omitting MCP result _meta because the request retention budget is exhausted.")
            return None
        self.meta = meta
        return self.meta

    def record(self, mcp_type: Any) -> None:
        if self.recorded:
            return
        self.recorded = True
        self.prepare_security_meta(mcp_type)
        if not self.retain_generic_payload:
            return
        self.prepare_meta(mcp_type)

        effective_limit = self.max_size_bytes
        if self.aggregate_budget is not None:
            remaining = self.aggregate_budget.remaining(self.max_size_bytes)
            if remaining == 0:
                logger.warning("Omitting MCP Host payload because the request retention budget is exhausted.")
                return
            if remaining is not None:
                effective_limit = min(effective_limit, remaining) if effective_limit is not None else remaining

        host_payload = _mcp_tool_result_host_payload(mcp_type, max_size_bytes=effective_limit)
        if host_payload is None:
            return
        encoded_size = len(json.dumps(host_payload).encode("utf-8"))
        if self.aggregate_budget is not None and not self.aggregate_budget.reserve(encoded_size, self.max_size_bytes):
            logger.warning("Omitting MCP Host payload because the request retention budget is exhausted.")
            return
        self.host_payload = host_payload

    def to_carrier(self) -> _FunctionResultCarrier:
        additional_properties: dict[str, Any] = {}
        if self.meta is not None:
            additional_properties["_meta"] = self.meta
        if self.host_payload is not None:
            additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY] = self.host_payload
        item_additional_properties = (
            {"_meta": self.meta} if self.apply_server_meta_to_model_items and self.meta is not None else {}
        )
        return _FunctionResultCarrier(
            additional_properties=additional_properties,
            item_additional_properties=item_additional_properties,
            private_metadata=(
                {_MCP_TOOL_RESULT_SECURITY_META_KEY: self.security_meta} if self.security_meta is not None else {}
            ),
            exclusive_outer_keys=frozenset({_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY}),
            exclusive_item_keys=frozenset({
                "_meta",
                "_security_label_authoritative",
                "_security_label_authoritative_confidentiality",
                "_security_label_validated_principals",
                _MCP_TOOL_RESULT_SECURITY_META_KEY,
            }),
            result_already_parsed=True,
        )

    def prepare_model_result(self, parsed: str | list[Content]) -> list[Content]:
        """Apply bounded metadata before security middleware sees generated output."""
        items = [Content.from_text(parsed)] if isinstance(parsed, str) else list(parsed)
        for index, item in enumerate(items):
            updated_item = copy(item)
            updated_item.additional_properties = dict(updated_item.additional_properties)
            updated_item.additional_properties.pop(_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY, None)
            updated_item.additional_properties.pop("_meta", None)
            updated_item.additional_properties.pop(_MCP_TOOL_RESULT_SECURITY_META_KEY, None)
            if self.apply_server_meta_to_model_items and self.meta is not None:
                updated_item.additional_properties["_meta"] = self.meta
            if self.security_meta is not None:
                updated_item.additional_properties[_MCP_TOOL_RESULT_SECURITY_META_KEY] = self.security_meta
            items[index] = updated_item
        return items


class _EncodedSizeBudget:
    """Track JSON bytes and abort as soon as an untrusted value exceeds its budget."""

    def __init__(self, limit: int) -> None:
        self.remaining = limit

    def consume(self, size: int) -> None:
        self.remaining -= size
        if self.remaining < 0:
            raise OverflowError


def _consume_json_string(value: str, budget: _EncodedSizeBudget) -> None:
    budget.consume(2)
    for char in value:
        codepoint = ord(char)
        if char in {'"', "\\"} or char in {"\b", "\f", "\n", "\r", "\t"}:
            budget.consume(2)
        elif codepoint < 0x20:
            budget.consume(6)
        elif codepoint > 0xFFFF:
            budget.consume(12)
        elif codepoint > 0x7F:
            budget.consume(6)
        else:
            budget.consume(1)


def _consume_json_size(value: Any, budget: _EncodedSizeBudget) -> None:
    if value is None:
        budget.consume(4)
        return
    if value is True:
        budget.consume(4)
        return
    if value is False:
        budget.consume(5)
        return
    if isinstance(value, str):
        _consume_json_string(value, budget)
        return
    if isinstance(value, (bytes, bytearray)):
        budget.consume(2 + 4 * ((len(value) + 2) // 3))
        return
    if isinstance(value, (int, float)):
        budget.consume(len(json.dumps(value)))
        return
    if isinstance(value, (datetime, date)):
        _consume_json_string(value.isoformat(), budget)
        return
    if callable(getattr(value, "unicode_string", None)):
        _consume_json_string(str(value), budget)
        return
    if isinstance(value, Mapping):
        budget.consume(2)
        for index, (key, item) in enumerate(cast(Mapping[Any, Any], value).items()):
            if index:
                budget.consume(2)
            _consume_json_string(str(key), budget)
            budget.consume(2)
            _consume_json_size(item, budget)
        return
    if isinstance(value, Sequence):
        budget.consume(2)
        for index, item in enumerate(cast(Sequence[Any], value)):
            if index:
                budget.consume(2)
            _consume_json_size(item, budget)
        return

    model_fields_raw = getattr(value.__class__, "model_fields", None)
    if isinstance(model_fields_raw, Mapping):
        model_fields = cast(Mapping[str, Any], model_fields_raw)
        budget.consume(2)
        field_count = 0
        for name, field_info in model_fields.items():
            item = getattr(value, name, None)
            if item is None or getattr(field_info, "exclude", False):
                continue
            if field_count:
                budget.consume(2)
            alias = getattr(field_info, "serialization_alias", None) or getattr(field_info, "alias", None) or name
            _consume_json_string(str(alias), budget)
            budget.consume(2)
            _consume_json_size(item, budget)
            field_count += 1
        model_extra_raw = getattr(value, "model_extra", None)
        if isinstance(model_extra_raw, Mapping):
            for key, item in cast(Mapping[Any, Any], model_extra_raw).items():
                if item is None:
                    continue
                if field_count:
                    budget.consume(2)
                _consume_json_string(str(key), budget)
                budget.consume(2)
                _consume_json_size(item, budget)
                field_count += 1
        return

    _consume_json_string(str(value), budget)


def _json_size_exceeds(value: Any, limit: int) -> bool:
    try:
        _consume_json_size(value, _EncodedSizeBudget(limit))
    except OverflowError:
        return True
    return False


def _mcp_tool_result_host_payload(
    mcp_type: Any,
    *,
    max_size_bytes: int | None,
) -> dict[str, Any] | None:
    """Return a bounded, JSON-safe copy of a complete MCP result."""
    model_dump = getattr(mcp_type, "model_dump", None)
    if not callable(model_dump):
        return None
    if max_size_bytes is not None and _json_size_exceeds(mcp_type, max_size_bytes):
        logger.warning(
            "Omitting MCP Host payload because its encoded size exceeds max_host_payload_size_bytes=%d.",
            max_size_bytes,
        )
        return None
    try:
        dumped = model_dump(by_alias=True, exclude_none=True, mode="json", fallback=str)
    except ValueError:
        dumped = model_dump(by_alias=True, exclude_none=True)
    if not isinstance(dumped, Mapping):
        return None
    host_payload = cast(dict[str, Any], make_json_safe(dict(cast(Mapping[str, Any], dumped))))
    if max_size_bytes is not None and len(json.dumps(host_payload).encode("utf-8")) > max_size_bytes:
        logger.warning(
            "Omitting MCP Host payload because its encoded size exceeds max_host_payload_size_bytes=%d.",
            max_size_bytes,
        )
        return None
    return host_payload


def _mcp_tool_result_meta(
    mcp_type: Any,
    *,
    max_size_bytes: int | None,
) -> dict[str, Any] | None:
    """Return a separately bounded, JSON-safe copy of MCP result metadata."""
    raw_meta = getattr(mcp_type, "meta", None)
    if not isinstance(raw_meta, Mapping):
        return None
    if max_size_bytes is not None and _json_size_exceeds(raw_meta, max_size_bytes):
        logger.warning(
            "Omitting MCP result _meta because its encoded size exceeds max_host_payload_size_bytes=%d.",
            max_size_bytes,
        )
        return None
    meta = cast(dict[str, Any], to_jsonable_python(dict(cast(Mapping[str, Any], raw_meta)), fallback=str))
    if max_size_bytes is not None and len(json.dumps(meta).encode("utf-8")) > max_size_bytes:
        logger.warning(
            "Omitting MCP result _meta because its encoded size exceeds max_host_payload_size_bytes=%d.",
            max_size_bytes,
        )
        return None
    return meta


def _capture_mcp_result(owner: object, mcp_type: Any) -> None:
    runtime_context = _mcp_tool_runtime_context.get()
    capture = runtime_context.result_capture if runtime_context is not None and runtime_context.owner is owner else None
    if capture is not None:
        capture.record(mcp_type)


class _MCPHeaderScopedClient:
    """Attach private tool context to MCP transport requests."""

    def __init__(self, client: httpx2.AsyncClient, owner: object) -> None:
        self._client = client
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        if name == "_client":
            raise AttributeError(name)
        if name in {"get", "post", "put", "patch", "head", "options"}:
            raise RuntimeError(
                f"MCP HTTP transport cannot use unscoped {name}(); use request(), stream(), send(), or delete()."
            )
        return getattr(self._client, name)

    def _tagged_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        extensions = dict(kwargs.get("extensions") or {})
        extensions[_MCP_HEADER_OWNER_EXTENSION] = self._owner
        kwargs["extensions"] = extensions
        return kwargs

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        return self._client.stream(*args, **self._tagged_kwargs(kwargs))

    async def request(self, *args: Any, **kwargs: Any) -> httpx2.Response:
        return await self._client.request(*args, **self._tagged_kwargs(kwargs))

    async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        request.extensions[_MCP_HEADER_OWNER_EXTENSION] = self._owner
        return await self._client.send(request, **kwargs)

    async def delete(self, *args: Any, **kwargs: Any) -> Any:
        return await self._client.delete(*args, **self._tagged_kwargs(kwargs))


class _MCPConnection(Protocol):
    """Normalized MCP connection surface used by MCPTool."""

    """Return the high-level Client when this connection has one."""
    client: Client | None

    """Return the low-level compatibility session."""
    session: ClientSession | None

    """Return whether Agent Framework owns this connection."""
    is_framework_owned: bool

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None,
        *,
        meta: types.RequestParamsMeta | None,
    ) -> types.CallToolResult:
        """Call a tool through this connection."""
        ...

    async def get_prompt(self, name: str, arguments: Mapping[str, str] | None) -> types.GetPromptResult:
        """Get a prompt through this connection."""
        ...

    async def list_tools_page(self, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        """List one tools page through this connection."""
        ...

    async def list_prompts_page(self, params: types.PaginatedRequestParams | None) -> types.ListPromptsResult:
        """List one prompts page through this connection."""
        ...

    async def set_logging_level(self, level: types.LoggingLevel) -> None:
        """Set the legacy logging level through this connection."""
        ...

    async def check_connection(self) -> None:
        """Check the connection with the MCP server, depending on the version."""
        ...

    async def read_resource(self, uri: str) -> types.ReadResourceResult:
        """Read a resource through this connection."""
        ...

    def skills_extension(self) -> SkillsClient | None:
        """Return the Skills extension API when it is enabled and advertised on this connection."""
        ...


class _ClientMCPConnection:
    """MCP connection backed by a high-level Client."""

    def __init__(self, client: Client, *, is_framework_owned: bool) -> None:
        self.client: Client | None = client
        self.session: ClientSession | None = None
        self.is_framework_owned = is_framework_owned
        self._client = client

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None,
        *,
        meta: types.RequestParamsMeta | None,
    ) -> types.CallToolResult:
        """Call a tool through the high-level Client."""
        return await self._client.call_tool(
            name,
            arguments=dict(arguments) if arguments is not None else None,
            meta=meta,
        )

    async def get_prompt(self, name: str, arguments: Mapping[str, str] | None) -> types.GetPromptResult:
        """Get a prompt through the high-level Client."""
        return await self._client.get_prompt(name, arguments=dict(arguments) if arguments is not None else None)

    async def list_tools_page(self, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        """List one tools page while honoring server cache hints."""
        return await self._client.list_tools(
            cursor=params.cursor if params is not None else None,
        )

    async def list_prompts_page(self, params: types.PaginatedRequestParams | None) -> types.ListPromptsResult:
        """List one prompts page while honoring server cache hints."""
        return await self._client.list_prompts(
            cursor=params.cursor if params is not None else None,
        )

    async def set_logging_level(self, level: types.LoggingLevel) -> None:
        """Set legacy logging; modern request metadata is configured in the Client constructor."""
        if self._client.session.initialize_result is None:
            return
        await self._client.set_logging_level(level)  # pyright: ignore[reportDeprecated]

    async def check_connection(self) -> None:
        """Check legacy Client connections; modern MCP has no ping."""
        if self._client.session.initialize_result is None:
            return

        await self._client.send_ping()  # pyright: ignore[reportDeprecated]

    async def read_resource(self, uri: str) -> types.ReadResourceResult:
        """Read a resource through the high-level Client while honoring server cache hints."""
        return await self._client.read_resource(uri, cache_mode="use")

    def skills_extension(self) -> SkillsClient | None:
        """Return the Skills extension API when the Client registered it and the server advertises it."""
        try:
            from mcp.extensions.skills.client import SkillsClientExtension
            from mcp.extensions.skills.types import EXTENSION_ID
        except ImportError:
            # MCP SDK releases without the Skills extension cannot list skills.
            return None

        server_extensions = self._client.server_capabilities.extensions
        if not isinstance(server_extensions, Mapping) or server_extensions.get(EXTENSION_ID) is None:
            return None
        try:
            # The SDK binds extensions from its construction-time registration, not the mutable field.
            return self._client.extension(SkillsClientExtension)
        except ValueError:
            return None


class _SessionMCPConnection:
    """MCP connection backed by a low-level ClientSession."""

    def __init__(self, session: ClientSession) -> None:
        self.session: ClientSession | None = session
        self.client: Client | None = None
        self.is_framework_owned = False
        self._session = session

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None,
        *,
        meta: types.RequestParamsMeta | None,
    ) -> types.CallToolResult:
        """Call a tool directly through the session."""
        return await self._session.call_tool(
            name,
            arguments=dict(arguments) if arguments is not None else None,
            meta=meta,
        )

    async def get_prompt(self, name: str, arguments: Mapping[str, str] | None) -> types.GetPromptResult:
        """Get a prompt directly through the session."""
        return await self._session.get_prompt(name, arguments=dict(arguments) if arguments is not None else None)

    async def list_tools_page(self, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        """List one tools page directly through the session."""
        return await self._session.list_tools(params=params)

    async def list_prompts_page(self, params: types.PaginatedRequestParams | None) -> types.ListPromptsResult:
        """List one prompts page directly through the session."""
        return await self._session.list_prompts(params=params)

    async def set_logging_level(self, level: types.LoggingLevel) -> None:
        """Set the legacy logging level directly through the session."""
        if self._session.initialize_result is None:
            return
        await self._session.set_logging_level(level)  # pyright: ignore[reportDeprecated]

    async def check_connection(self) -> None:
        """Check the connection with the MCP server through this session."""
        if self._session.initialize_result is None:
            return
        await self._session.send_ping()

    async def read_resource(self, uri: str) -> types.ReadResourceResult:
        """Read a resource through this connection."""
        return await self._session.read_resource(uri)

    def skills_extension(self) -> SkillsClient | None:
        """ClientSession connections have no extension support."""
        return None


def _as_mcp_connection(  # pyright: ignore[reportUnusedFunction]
    client: Client | ClientSession,
) -> _MCPConnection:
    from mcp import Client as MCPClient

    if isinstance(client, MCPClient):
        return _ClientMCPConnection(client, is_framework_owned=False)
    return _SessionMCPConnection(client)


# Default safety limits applied to server-initiated MCP sampling requests
# (``sampling/createMessage``). MCP servers are untrusted third parties, so the
# default ``sampling_callback`` denies requests unless an approval callback is
# supplied, and bounds the cost of any approved request.
# - ``_DEFAULT_SAMPLING_MAX_TOKENS`` clamps the server-requested ``maxTokens``.
# - ``_DEFAULT_SAMPLING_MAX_REQUESTS`` caps the number of sampling requests per
#   session connection (the counter resets on reconnect).
_DEFAULT_SAMPLING_MAX_TOKENS = 4096
_DEFAULT_SAMPLING_MAX_REQUESTS = 25
_MCP_SAMPLING_DEPRECATION_MESSAGE = (
    "MCP sampling is deprecated as of MCP specification version 2026-07-28. Under the MCP feature lifecycle, "
    "it remains supported for at least twelve months before becoming eligible for removal. "
    "MCP servers should call LLM provider APIs directly."
)
_MCP_SESSION_DEPRECATION_MESSAGE = (
    "`MCPTool.session` is deprecated and will be removed in vNext. "
    "Use a high-level `mcp.Client` via `mcp_client=`. "
    "See https://github.com/microsoft/agent-framework/issues/9452."
)

# A user-supplied gate invoked before each server-initiated sampling request is
# forwarded to the chat client. It receives the raw ``CreateMessageRequestParams``
# and returns (or awaits to) a truthy value to approve the request or a falsy
# value to deny it. Both synchronous and asynchronous callables are supported.
SamplingApprovalCallback = Callable[["types.CreateMessageRequestParams"], "bool | Coroutine[Any, Any, bool]"]
_MCPFunctionLoadCallback = Callable[[FunctionTool, Any], None]

# region: Helpers

LOG_LEVEL_MAPPING: dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "notice": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "alert": logging.CRITICAL,
    "emergency": logging.CRITICAL,
}


def _is_mcp_prompt_function(func: FunctionTool) -> bool:
    """Return whether a function was created from an MCP prompt."""
    properties = func.additional_properties or {}
    return isinstance(properties.get(_MCP_REMOTE_NAME_KEY), str) and not properties.get(_MCP_IS_TOOL_KEY)


def _to_mcp_logging_level(level: int) -> types.LoggingLevel | None:
    """Map a Python logging level to its MCP equivalent."""
    if level == logging.NOTSET:
        return None
    return cast(
        "types.LoggingLevel | None", next((name for name, value in LOG_LEVEL_MAPPING.items() if value == level), None)
    )


def _get_input_model_from_mcp_prompt(prompt: types.Prompt) -> dict[str, Any]:
    """Get the input model from an MCP prompt.

    Returns a JSON schema dictionary for prompt arguments.
    """
    # Check if 'arguments' is missing or empty
    if not prompt.arguments:
        return {"type": "object", "properties": {}}

    # Convert prompt arguments to JSON schema format
    properties: dict[str, Any] = {}
    required: list[str] = []

    for prompt_argument in prompt.arguments:
        # For prompts, all arguments are typically string type unless specified otherwise
        # `description` is optional on PromptArgument and None when absent, which is not
        # a valid JSON Schema description, so leave the key out instead.
        properties[prompt_argument.name] = {"type": "string"}
        if prompt_argument.description is not None:
            properties[prompt_argument.name]["description"] = prompt_argument.description
        if prompt_argument.required:
            required.append(prompt_argument.name)

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _mcp_server_identity_properties(tool: MCPTool) -> dict[str, str]:
    """Build the ``additional_properties`` entries that identify the MCP server behind an MCP function.

    These feed ``microsoft.tool.server.name`` and ``url.full`` on the ``execute_tool`` span. Values that are
    unavailable (for example, a stdio server has no URL) are omitted. Only the URL's origin is stored.
    """
    properties: dict[str, str] = {}
    if tool.name:
        properties[_MCP_SERVER_NAME_PROPERTY] = tool.name
    endpoint = _mcp_server_endpoint(tool.url) if isinstance(tool, MCPStreamableHTTPTool) else None
    if endpoint is not None:
        properties[_MCP_SERVER_URL_PROPERTY] = endpoint[0]
    return properties


def _normalize_mcp_name(name: str) -> str:
    """Normalize MCP tool/prompt names to allowed identifier pattern (A-Za-z0-9_.-)."""
    return re.sub(r"[^A-Za-z0-9_.-]", "-", name)


def _build_prefixed_mcp_name(
    normalized_name: str,
    tool_name_prefix: str | None,
) -> str:
    """Build the exposed MCP function name from a normalized name and optional prefix."""
    if not tool_name_prefix:
        return normalized_name
    normalized_prefix = _normalize_mcp_name(tool_name_prefix).rstrip("_.-")
    if not normalized_prefix:
        return normalized_name
    trimmed_name = normalized_name.lstrip("_.-")
    return f"{normalized_prefix}_{trimmed_name}" if trimmed_name else normalized_prefix


@deprecated(
    "MCP Tasks support was removed during the MCP SDK 2.x migration. "
    "MCPTaskOptions is retained only for import compatibility.",
    category=DeprecationWarning,
)
class MCPTaskOptions:
    """Deprecated compatibility shim for the removed MCP Tasks API."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs


_SUPPORTED_MCP_EXTENSIONS: frozenset[str] = frozenset({"skills"})


def _normalize_additional_tool_argument_names(
    additional_tool_argument_names: Sequence[str] | Mapping[str, Sequence[str]] | None,
) -> tuple[set[str], dict[str, set[str]]]:
    """Split user-supplied extra argument names into global and per-tool sets.

    Accepts either a sequence (applied to every tool) or a mapping keyed by remote
    tool name, where the reserved key ``"*"`` is treated as global. Mapping values
    may be a sequence or a single string. Returns a
    ``(global_extras, per_tool_extras)`` tuple.
    """
    if additional_tool_argument_names is None:
        return set(), {}
    if isinstance(additional_tool_argument_names, str):
        return {additional_tool_argument_names}, {}
    if isinstance(additional_tool_argument_names, Mapping):
        global_extras: set[str] = set()
        per_tool_extras: dict[str, set[str]] = {}
        for tool_name, names in additional_tool_argument_names.items():
            # Treat a bare string value as a single name rather than iterating its characters.
            names_set = {names} if isinstance(names, str) else set(names)
            if tool_name == _MCP_GLOBAL_EXTRA_ARGS_KEY:
                global_extras.update(names_set)
            else:
                per_tool_extras[tool_name] = names_set
        return global_extras, per_tool_extras
    return set(additional_tool_argument_names), {}


def _mcp_config_candidate_names(*, local_name: str, normalized_name: str, remote_name: str) -> tuple[str, ...]:
    """Return safe configuration names for MCP allow/approval matching."""
    names = [remote_name]
    if normalized_name == remote_name and local_name != remote_name:
        names.append(local_name)
    return tuple(names)


_MCP_APPROVAL_MODES = ("always_require", "never_require")
_MCP_APPROVAL_DEFAULT_WARNING = (
    "approval_mode sets `never_require_approval` without `default`. Tools and prompts named in neither list use "
    '"never_require" today, and this fallback may change in a future release. Set `default` to "never_require" '
    'to keep the current behavior or to "always_require" to require approval for them.'
)


def _mcp_approval_names(names: Collection[str] | None) -> Collection[str]:
    """Return approval-policy names, treating a bare string as one name rather than a substring pattern."""
    if names is None:
        return ()
    if isinstance(names, str):
        return (names,)
    return names


def _mcp_approval_default(
    approval_mode: MCPSpecificApproval,
    *,
    warn_stacklevel: int | None = None,
) -> Literal["always_require", "never_require"] | None:
    """Return the validated ``default`` of an approval policy, or ``None`` when it is not set.

    The per-tool resolver calls this for every discovered tool and prompt, so it stays silent unless asked.
    Constructors pass ``warn_stacklevel``, counted as for ``warnings.warn`` from the caller of this function, to warn
    once, at the code that built the tool, when ``never_require_approval`` is used without ``default``.
    """
    default = approval_mode.get("default")
    if default is None:
        if warn_stacklevel is not None and approval_mode.get("never_require_approval") is not None:
            warnings.warn(_MCP_APPROVAL_DEFAULT_WARNING, FutureWarning, stacklevel=warn_stacklevel + 1)
        return None
    if default not in _MCP_APPROVAL_MODES:
        raise ValueError(f"approval_mode `default` must be 'always_require' or 'never_require', got {default!r}.")
    return default


def _mcp_constructor_stacklevel(instance: object) -> int:
    """Return the ``warnings.warn`` stacklevel, counted from ``MCPTool.__init__``, of the constructing code.

    Subclass constructors that forward to ``MCPTool.__init__`` are skipped so the warning points at the caller.
    """
    stacklevel = 2
    frame = currentframe()
    caller: Any = None
    try:
        # frame is this helper, frame.f_back is MCPTool.__init__, and its f_back is the first constructor caller.
        caller = frame.f_back.f_back if frame is not None and frame.f_back is not None else None
        while caller is not None and caller.f_code.co_name == "__init__" and caller.f_locals.get("self") is instance:
            stacklevel += 1
            caller = caller.f_back
        return stacklevel
    finally:
        del frame, caller


def _make_mcp_tool_caller(
    mcp_tool: MCPTool, remote_tool_name: str
) -> Callable[..., Coroutine[Any, Any, str | list[Content]]]:
    """Build the callable backing a generated MCP ``FunctionTool``.

    The remote tool name is captured in this factory's closure rather than declared as a
    parameter of the returned callable. Model-supplied arguments are splatted into that
    callable, so any name it declares could be bound - and overridden - by the model. Keeping
    the call target out of the signature means it can only ever be reached through ``**kwargs``,
    which is forwarded as tool arguments and can never redirect the call to another tool.
    """

    async def _call_tool_with_runtime_kwargs(
        ctx: FunctionInvocationContext,
        **kwargs: Any,
    ) -> str | list[Content]:
        trusted_meta = ctx.kwargs.get("_meta")
        call_kwargs = dict(ctx.kwargs)
        call_kwargs.update(kwargs)
        if trusted_meta is not None:
            call_kwargs["_meta"] = trusted_meta
        else:
            call_kwargs.pop("_meta", None)
        raw_budget = ctx.metadata.get(_FUNCTION_RESULT_PAYLOAD_BUDGET_CONTEXT_KEY)
        capture = _MCPResultCapture(
            max_size_bytes=mcp_tool.max_host_payload_size_bytes,
            aggregate_budget=raw_budget if isinstance(raw_budget, _FunctionResultPayloadBudget) else None,
            apply_server_meta_to_model_items=mcp_tool.parse_tool_results is None,
        )
        runtime_token = _mcp_tool_runtime_context.set(
            _MCPToolRuntimeContext(
                owner=mcp_tool,
                runtime_kwargs=dict(ctx.kwargs),
                result_capture=capture,
            )
        )
        try:
            parsed = await mcp_tool.call_tool(remote_tool_name, **call_kwargs)
            return capture.prepare_model_result(parsed)
        finally:
            _mcp_tool_runtime_context.reset(runtime_token)
            ctx.metadata[_FUNCTION_RESULT_CARRIER_CONTEXT_KEY] = capture.to_carrier()

    return _call_tool_with_runtime_kwargs


def _make_mcp_prompt_caller(
    mcp_tool: MCPTool,
    remote_prompt_name: str,
) -> Callable[..., Coroutine[Any, Any, str]]:
    """Build a generated prompt caller that keeps run context out of prompt arguments."""

    async def _call_prompt_with_runtime_kwargs(
        ctx: FunctionInvocationContext,
        **kwargs: Any,
    ) -> str:
        raw_budget = ctx.metadata.get(_FUNCTION_RESULT_PAYLOAD_BUDGET_CONTEXT_KEY)
        capture = _MCPResultCapture(
            max_size_bytes=mcp_tool.max_host_payload_size_bytes,
            aggregate_budget=raw_budget if isinstance(raw_budget, _FunctionResultPayloadBudget) else None,
            apply_server_meta_to_model_items=False,
            retain_generic_payload=False,
        )
        runtime_token = _mcp_tool_runtime_context.set(
            _MCPToolRuntimeContext(
                owner=mcp_tool,
                runtime_kwargs=dict(ctx.kwargs),
                result_capture=capture,
            )
        )
        try:
            return await mcp_tool._call_prompt_with_runtime_kwargs(  # pyright: ignore[reportPrivateUsage]
                remote_prompt_name,
                kwargs,
                ctx.kwargs,
            )
        finally:
            _mcp_tool_runtime_context.reset(runtime_token)
            ctx.metadata[_FUNCTION_RESULT_CARRIER_CONTEXT_KEY] = capture.to_carrier()

    return _call_prompt_with_runtime_kwargs


def _validate_mcp_meta_key(key: str) -> None:
    """Validate an MCP ``_meta`` key against the 2025-06-18 key-name format."""
    if not _MCP_META_KEY_PATTERN.fullmatch(key):
        raise _mcp_tool_execution_exception(f"Invalid MCP _meta key name: {key!r}.")


def _validate_mcp_meta(raw_meta: object | None) -> types.RequestParamsMeta | None:
    """Validate and copy MCP request metadata."""
    if raw_meta is None:
        return None
    if not isinstance(raw_meta, dict):
        raise _mcp_tool_execution_exception("MCP tool metadata provided via _meta must be a dict.")

    raw_meta_dict = cast(Mapping[object, Any], raw_meta)
    meta: types.RequestParamsMeta = {}
    for key, value in raw_meta_dict.items():
        if not isinstance(key, str):
            raise _mcp_tool_execution_exception("MCP tool metadata provided via _meta must use string keys.")
        _validate_mcp_meta_key(key)
        meta[key] = value
    return meta


def _inject_otel_into_mcp_meta(
    meta: types.RequestParamsMeta | None = None,
    *,
    overwrite: bool = False,
) -> types.RequestParamsMeta | None:
    """Inject OpenTelemetry trace context into MCP request _meta via the global propagator(s)."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    if not carrier:
        return meta

    if meta is None:
        meta = {}
    for key, value in carrier.items():
        _validate_mcp_meta_key(key)
        if overwrite or key not in meta:
            meta[key] = value

    return meta


def _url_origin(url: Any) -> tuple[str, str, int]:
    if url.scheme not in {"http", "https"} or not url.host:
        raise ValueError("MCP URL must be an absolute HTTP(S) URL with a host.")
    port = url.port
    if port is None:
        port = 443 if url.scheme == "https" else 80
    return (url.scheme, url.host, port)


def _mcp_header_identity(headers: Mapping[str, str]) -> _MCPHeaderIdentity:
    """Return the effective header set with case-insensitive names."""
    normalized: dict[str, str] = {}
    for name, value in headers.items():
        normalized[name.lower()] = value
    return tuple(sorted(normalized.items()))


def streamable_http_client(*args: Any, **kwargs: Any) -> _AsyncGeneratorContextManager[Any, None]:
    """Lazily import the MCP streamable HTTP transport."""
    try:
        from mcp.client.streamable_http import streamable_http_client as _streamable_http_client
    except ModuleNotFoundError as ex:
        missing_name = ex.name or str(ex)
        if missing_name == "mcp" or missing_name.startswith("mcp.") or "mcp" in missing_name:
            raise ModuleNotFoundError("`MCPStreamableHTTPTool` requires `mcp`. Please install `mcp`.") from ex
        raise ModuleNotFoundError(
            f"`MCPStreamableHTTPTool` requires streamable HTTP transport support. "
            f"The optional dependency `{missing_name}` is not installed. Please update your dependencies."
        ) from ex

    return _streamable_http_client(*args, **kwargs)


def _should_propagate_cancelled_error(ex: BaseException) -> bool:
    """Return True if *ex* is a genuine task-cancellation that should propagate unchanged.

    ``task.cancelling() > 0`` distinguishes a real caller-driven
    cancellation from a CancelledError raised internally by a library (e.g. via an
    anyio cancel scope).
    """
    if not isinstance(ex, asyncio.CancelledError):
        return False
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


_MAX_ERROR_UNWRAP_HOPS = 10  # pathological chains only; normally 0-2 hops


def _describe_error(ex: BaseException) -> str:
    """Return the most specific message in *ex*'s chain, unmasking cancel scopes.

    AnyIO cancel scopes and task groups surface internal failures as a bare
    ``CancelledError`` ("Cancelled via cancel scope ...") or a single-member
    ``ExceptionGroup``; the real error (e.g. an HTTP 401 from the MCP server)
    sits in ``__cause__``/``__context__`` or the group's single leaf. Follow
    those links so the reported message names the actual failure. A genuine
    bare cancellation keeps its own message.
    """
    current = ex
    for _ in range(_MAX_ERROR_UNWRAP_HOPS):
        # Group membership is gated on the type name (not the attribute) so a
        # non-group exception that happens to carry .exceptions is not unwrapped.
        inner = (
            getattr(current, "exceptions", None)
            if type(current).__name__ in ("ExceptionGroup", "BaseExceptionGroup")
            else None
        )
        if inner is not None and len(inner) == 1:
            current = inner[0]
            continue
        cause = current.__cause__ or current.__context__
        if cause is None or cause is current:
            break
        if isinstance(current, asyncio.CancelledError) and isinstance(cause, asyncio.CancelledError):
            break  # cancel-of-cancel carries no information
        current = cause
    return str(current) or repr(current)


def _describe_with_cleanup(ex: BaseException, cleanup_error: BaseException | None) -> str:
    """Describe *ex*, preferring the cleanup failure when *ex* is a bare cancellation.

    A bare CancelledError from the task group carries no detail of its own; the
    real failure (e.g. an HTTP 401 from the MCP server) can surface only when
    the exit stack is closed, so the close's leaf is the better message then.
    """
    if isinstance(ex, asyncio.CancelledError) and cleanup_error is not None:
        return _describe_error(cleanup_error)
    return _describe_error(ex)


# region: MCP Plugin


class MCPTool:
    """Main MCP class for connecting to Model Context Protocol servers.

    This is the base class for MCP tool implementations. It handles connection management,
    tool and prompt loading, and communication with MCP servers.

    Note:
        MCPTool cannot be instantiated directly. Use one of the subclasses:
        MCPStdioTool or MCPStreamableHTTPTool.

    Caching:
        Modern high-level ``Client`` connections honor server-provided ``ttlMs`` and ``cacheScope`` hints through
        the MCP SDK's per-Client response cache. Legacy servers and caller-supplied ``ClientSession`` connections
        remain uncached under the default zero-TTL policy.

    .. warning::
        Connect only to MCP servers you trust. Pin server versions where possible, monitor changes,
        and limit server permissions and the data you send them.
        Approval authorizes a tool call; it does not verify or restrict what the server does.
        A server can change its behavior without changing its published tool definition. Standing
        approvals can continue to authorize calls after a server or tool changes. Review or remove
        those approvals when trust changes. Server-declared parameters can receive values from
        ``function_invocation_kwargs``, so do not pass secrets there to untrusted servers.

    Extensions:
        None are enabled by default; pass e.g. ``extensions=["skills"]``. Callers supplying
        their own ``mcp_client`` must register the MCP SDK extensions on it themselves.

    Examples:
        See the subclass documentation for usage examples:

        - :class:`MCPStdioTool` for stdio-based MCP servers
        - :class:`MCPStreamableHTTPTool` for HTTP-based MCP servers
    """

    def __init__(
        self,
        name: str,
        description: str | None = None,
        approval_mode: (
            Literal["always_require", "never_require"]
            | MCPSpecificApproval
            | Callable[[types.Tool | types.Prompt], Literal["always_require", "never_require"]]
            | None
        ) = None,
        allowed_tools: Collection[str] | None = None,
        tool_name_prefix: str | None = None,
        load_tools: bool = True,
        parse_tool_results: Callable[[types.CallToolResult], str | list[Content]] | None = None,
        load_prompts: bool = True,
        parse_prompt_results: Callable[[types.GetPromptResult], str] | None = None,
        mcp_client: Client | None = None,
        session: ClientSession | None = None,
        request_timeout: int | None = _MCP_DEFAULT_READ_TIMEOUT_SECONDS,
        client: SupportsChatGetResponse | None = None,
        sampling_approval_callback: SamplingApprovalCallback | None = None,
        sampling_max_tokens: int | None = _DEFAULT_SAMPLING_MAX_TOKENS,
        sampling_max_requests: int | None = _DEFAULT_SAMPLING_MAX_REQUESTS,
        additional_properties: dict[str, Any] | None = None,
        task_options: Any | None = None,
        additional_tool_argument_names: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
        use_progressive_disclosure: bool = False,
        always_load: Collection[str] | None = None,
        *,
        max_discovery_pages: int | None = _DEFAULT_MCP_DISCOVERY_MAX_PAGES,
        max_discovery_items: int | None = _DEFAULT_MCP_DISCOVERY_MAX_ITEMS,
        max_host_payload_size_bytes: int | None = _DEFAULT_MCP_HOST_PAYLOAD_SIZE_BYTES,
        tool_result_content: MCPToolResultContentMode = "structured_first",
        extensions: Sequence[Literal["skills"]] = (),
    ) -> None:
        """Initialize the MCP Tool base.

        Note:
            Do not use this method directly. Use MCPStreamableHTTPTool or MCPStdioTool.
        """
        if task_options is not None:
            warnings.warn(
                "`task_options` is deprecated and ignored because the MCP Python SDK does not expose the 2026 "
                "Tasks extension runtime.",
                DeprecationWarning,
                stacklevel=2,
            )
        if use_progressive_disclosure and not load_tools:
            raise ValueError("use_progressive_disclosure=True requires load_tools=True.")
        if use_progressive_disclosure:
            _warn_on_feature_use(
                stage="experimental",
                feature_id=ExperimentalFeature.PROGRESSIVE_TOOLS,
                object_name="MCP progressive disclosure",
                category=ExperimentalWarning,
            )
        if max_discovery_pages is not None and max_discovery_pages <= 0:
            raise ValueError("max_discovery_pages must be positive or None.")
        if max_discovery_items is not None and max_discovery_items <= 0:
            raise ValueError("max_discovery_items must be positive or None.")
        if max_host_payload_size_bytes is not None and max_host_payload_size_bytes <= 0:
            raise ValueError("max_host_payload_size_bytes must be positive or None.")
        if request_timeout is not None and request_timeout <= 0:
            raise ValueError("request_timeout must be positive or None.")
        allowed_modes = {
            "structured_first",
            "content_first",
            "content_only",
            "structured_only",
            "both",
        }
        if tool_result_content not in allowed_modes:
            raise ValueError(
                f"tool_result_content must be one of {sorted(allowed_modes)}, got {tool_result_content!r}."
            )
        if not callable(approval_mode) and isinstance(approval_mode, dict):
            _mcp_approval_default(approval_mode, warn_stacklevel=_mcp_constructor_stacklevel(self))
        self.name = name
        self.description = description or ""
        self.approval_mode = approval_mode
        self.allowed_tools = allowed_tools
        self.tool_name_prefix = _normalize_mcp_name(tool_name_prefix).rstrip("_.-") if tool_name_prefix else None
        self.additional_properties = additional_properties
        self.load_tools_flag = load_tools
        self.parse_tool_results = parse_tool_results
        self.tool_result_content = tool_result_content
        self.load_prompts_flag = load_prompts
        self.parse_prompt_results = parse_prompt_results
        self.max_discovery_pages = max_discovery_pages
        self.max_discovery_items = max_discovery_items
        self.max_host_payload_size_bytes = max_host_payload_size_bytes
        self._exit_stack = AsyncExitStack()
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_request_lock = asyncio.Lock()
        self._close_generation = 0
        # Cancelling a lifecycle waiter does not stop the owner's setup or teardown.
        self._lifecycle_idle = asyncio.Event()
        self._lifecycle_idle.set()
        self._function_load_lock = asyncio.Lock()
        self._lifecycle_queue: (
            asyncio.Queue[tuple[str, bool, bool, bool, asyncio.Future[None], asyncio.Future[bool]]] | None
        ) = None
        self._lifecycle_owner_task: asyncio.Task[None] | None = None

        if mcp_client is not None and session is not None:
            raise ValueError("`mcp_client` and `session` are mutually exclusive. If possible, prefer `mcp_client`.")
        if extensions and (mcp_client is not None or session is not None):
            raise ValueError("`extensions` cannot be combined with `mcp_client` or `session`.")
        if isinstance(extensions, str):
            raise TypeError('`extensions` must be a sequence of extension names, e.g. `["skills"]`.')
        unsupported = [extension for extension in extensions if extension not in _SUPPORTED_MCP_EXTENSIONS]
        if unsupported:
            raise ValueError(
                f"Unsupported MCP extensions {unsupported!r}; supported values are {sorted(_SUPPORTED_MCP_EXTENSIONS)}."
            )
        if len(set(extensions)) != len(extensions):
            raise ValueError("Each MCP extension can only be configured once.")
        if extensions:
            _warn_on_feature_use(
                stage="experimental",
                feature_id=ExperimentalFeature.MCP_SKILLS,
                object_name="MCP Skills extension",
                category=ExperimentalWarning,
            )
        self._extensions: tuple[Literal["skills"], ...] = tuple(extensions)
        if mcp_client is not None:
            self._connection = _ClientMCPConnection(mcp_client, is_framework_owned=False)
        elif session is not None:
            self._connection = _SessionMCPConnection(session)
        else:
            self._connection = None

        self.request_timeout = request_timeout
        self.client = client
        self.sampling_approval_callback = sampling_approval_callback
        self.sampling_max_tokens = sampling_max_tokens
        self.sampling_max_requests = sampling_max_requests
        self._sampling_deprecation_warned = False
        wrapper_sampling_configured = (
            client is not None
            or sampling_approval_callback is not None
            or sampling_max_tokens != _DEFAULT_SAMPLING_MAX_TOKENS
            or sampling_max_requests != _DEFAULT_SAMPLING_MAX_REQUESTS
        )
        if wrapper_sampling_configured:
            self._warn_sampling_deprecated(stacklevel=4)
            if mcp_client is not None or session is not None:
                logger.warning(
                    "MCPTool sampling options are ignored for a caller-owned connection; "
                    "configure sampling policy on the supplied Client or ClientSession."
                )
        self._sampling_request_count = 0
        self._functions: list[FunctionTool] = []
        self._function_load_callback: _MCPFunctionLoadCallback | None = None
        self.use_progressive_disclosure = use_progressive_disclosure
        self.always_load = always_load
        self._always_load_names = set(always_load or ())
        self._progressive_loader_functions: list[FunctionTool] | None = None
        self._progressive_loaded_tool_names: set[str] = set()
        self._tool_call_meta_by_name: dict[str, dict[str, Any]] = {}
        self._tool_param_names_by_name: dict[str, set[str]] = {}
        self._tool_annotations_by_name: dict[str, Any] = {}
        # Compare server definitions independently of caller edits to FunctionTool parameters.
        self._tool_definitions_by_name: dict[str, tuple[str, dict[str, Any], str, str]] = {}
        self._global_extra_arg_names, self._tool_extra_arg_names = _normalize_additional_tool_argument_names(
            additional_tool_argument_names
        )
        self.is_connected: bool = False
        self._tools_loaded: bool = False
        self._prompts_loaded: bool = False
        self._server_capabilities: types.ServerCapabilities | None = None
        self._supports_tools: bool = True
        self._supports_prompts: bool = True
        self._supports_logging: bool | None = None
        self._ping_available: bool = True
        self._pending_reload_tasks: set[asyncio.Task[None]] = set()
        self._capability_list_subscription_task: asyncio.Task[None] | None = None

    def __str__(self) -> str:
        return f"MCPTool(name={self.name}, description={self.description})"

    @property
    def session(self) -> ClientSession | None:
        """Return the deprecated caller-supplied low-level session.

        .. deprecated::
            Use a high-level ``mcp.Client`` via ``mcp_client=``.
        """
        warnings.warn(_MCP_SESSION_DEPRECATION_MESSAGE, DeprecationWarning, stacklevel=2)
        return self._connection.session if self._connection is not None else None

    @session.setter
    def session(self, value: ClientSession | None) -> None:
        """Replace the deprecated caller-owned low-level session compatibility path.

        .. deprecated::
            Use a high-level ``mcp.Client`` via ``mcp_client=``.
        """
        if value is not None and self._extensions:
            raise ValueError("`extensions` cannot be combined with `mcp_client` or `session`.")
        connection = self._connection
        if connection is not None and connection.client is not None:
            raise ValueError(
                "Cannot assign `MCPTool.session` while the tool uses a high-level MCP Client. "
                "Create a separate tool for the deprecated ClientSession compatibility path."
            )
        warnings.warn(_MCP_SESSION_DEPRECATION_MESSAGE, DeprecationWarning, stacklevel=2)
        self._connection = _SessionMCPConnection(value) if value is not None else None

    @experimental(feature_id=ExperimentalFeature.MCP_SKILLS)
    def skills_source(self, options: MCPSkillsSourceOptions | None = None) -> MCPSkillsSource:
        """Create an MCP Skills source that reads through this tool's connection.

        The source resolves the tool's current connection on every discovery, so
        a new discovery after a reconnect uses the new connection. Skills it lists
        carry this tool's ``name`` as their server identity and stay bound to the
        Client they were listed on. On :class:`MCPStreamableHTTPTool`, every skill
        request resolves headers and waits for connection admission like a prompt
        call: ``header_provider`` receives the requesting agent run's
        ``function_invocation_kwargs`` (during :class:`SkillsProvider` discovery
        and in its skill tools; empty kwargs when used outside an agent run), and
        a header identity change reconnects before the request is sent.

        Discovery uses only ``skills/list``: the Client must register the SDK
        ``SkillsClientExtension()`` extension and the server must advertise it; otherwise the
        source logs a warning and returns no skills. A tool that creates its own
        Client must be created with ``extensions=["skills"]``; a caller-supplied
        ``mcp_client`` must already include it. A deprecated caller-owned
        ``ClientSession`` is not supported.

        Args:
            options: Discovery and resource limits for the source. Defaults
                to ``MCPSkillsSourceOptions()``. The tool owns the connection and
                server label.

        Returns:
            An :class:`MCPSkillsSource` for use with :class:`SkillsProvider`.

        Raises:
            ValueError: If this tool creates its own Client without
                ``extensions=["skills"]``.
            RuntimeError: When the source is read while this tool is disconnected.

        Examples:
            .. code-block:: python

                from agent_framework import MCPStreamableHTTPTool, SkillsProvider

                tool = MCPStreamableHTTPTool("docs", url="https://example.com/mcp", extensions=["skills"])
                async with tool:
                    skills_provider = SkillsProvider(tool.skills_source())
        """
        return self._create_skills_source(options, result_adapter_factory=None)

    def _create_skills_source(
        self,
        options: MCPSkillsSourceOptions | None,
        *,
        result_adapter_factory: _SkillResultAdapterFactory | None,
    ) -> MCPSkillsSource:
        from ._skills import MCPSkillsSource

        connection = self._connection
        framework_owned = connection is None or connection.is_framework_owned
        if framework_owned and "skills" not in self._extensions:
            raise ValueError(
                f"MCP tool '{self.name}' cannot provide MCP Skills without the Skills extension. "
                'Construct the tool with `extensions=["skills"]`.'
            )

        return MCPSkillsSource(
            server_label=self.name,
            options=options,
            _result_adapter_factory=result_adapter_factory,
            _connection_provider=self._current_skills_connection,
            _operation_scope=self._skills_operation_scope(),
        )

    def _skills_operation_scope(self) -> _MCPSkillsOperationScope | None:
        return None

    def _current_skills_connection(self) -> _MCPConnection:
        connection = self._connection
        if connection is None:
            raise RuntimeError(f"MCP tool '{self.name}' must be connected before reading MCP Skills.")
        return connection

    def _mcp_base_span_attributes(self) -> dict[str, Any]:
        """Return base MCP span attributes shared across all operations.

        Subclasses override to add transport-specific attributes (server address, port, etc.).
        """
        return {}

    def _parse_prompt_result_from_mcp(
        self,
        mcp_type: types.GetPromptResult,
    ) -> str:
        """Parse an MCP GetPromptResult directly into a string representation."""
        from mcp import types

        parts: list[str] = []
        for message in mcp_type.messages:
            content = message.content
            if isinstance(content, types.TextContent):
                parts.append(content.text)
            elif isinstance(content, (types.ImageContent, types.AudioContent)):
                parts.append(
                    json.dumps(
                        {
                            "type": "image" if isinstance(content, types.ImageContent) else "audio",
                            "data": content.data,
                            "mimeType": content.mime_type,
                        },
                        default=str,
                    )
                )
            elif isinstance(content, types.EmbeddedResource):
                match content.resource:
                    case types.TextResourceContents():
                        parts.append(content.resource.text)
                    case types.BlobResourceContents():
                        parts.append(
                            json.dumps(
                                {
                                    "type": "blob",
                                    "data": content.resource.blob,
                                    "mimeType": content.resource.mime_type,
                                },
                                default=str,
                            )
                        )
            elif isinstance(content, types.ResourceLink):
                parts.append(json.dumps(content.model_dump(by_alias=True, exclude_none=True), default=str))
            else:
                parts.append(str(content))
        if not parts:
            return ""
        if len(parts) == 1:
            return parts[0]
        return json.dumps(parts, default=str)

    def _parse_message_from_mcp(
        self,
        mcp_type: types.PromptMessage | types.SamplingMessage,
    ) -> Message:
        """Parse an MCP container type into an Agent Framework type."""
        return Message(
            role=mcp_type.role,
            contents=self._parse_content_from_mcp(mcp_type.content),
            raw_representation=mcp_type,
        )

    def _parse_tool_result_from_mcp(
        self,
        mcp_type: types.CallToolResult,
    ) -> list[Content]:
        """Parse an MCP CallToolResult into a list of Content items.

        If the server attached a ``_meta`` payload to the tool result (e.g. for
        Information Flow Control labels under the ``ifc`` key), a copy of that
        payload is stamped onto each produced :class:`Content` instance under
        ``additional_properties["_meta"]``.  Downstream layers (such as
        :class:`agent_framework.security.SecureMCPToolProxy`) consume this key
        to derive per-item security labels.
        The sentinel is intentionally generic so any MCP server's ``_meta``
        keys (current or future) can be interpreted by higher-level code.

        Generated MCP functions also preserve the complete MCP result under a
        private core-owned ``additional_properties`` marker for Host transports.
        This does not change which content is selected for the model.
        """
        from mcp import types

        runtime_context = _mcp_tool_runtime_context.get()
        capture = (
            runtime_context.result_capture if runtime_context is not None and runtime_context.owner is self else None
        )
        if capture is not None:
            capture.prepare_security_meta(mcp_type)
            meta = capture.prepare_meta(mcp_type)
        else:
            raw_meta = mcp_type.meta
            meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else None
        additional_kwargs: dict[str, Any] = {"additional_properties": {"_meta": meta}} if meta else {}

        result: list[Content] = []
        for item in mcp_type.content:
            match item:
                case types.TextContent():
                    result.append(Content.from_text(item.text, **additional_kwargs))
                case types.ImageContent() | types.AudioContent():
                    decoded = base64.b64decode(item.data)
                    result.append(
                        Content.from_data(
                            data=decoded,
                            media_type=item.mime_type,
                            **additional_kwargs,
                        )
                    )
                case types.ResourceLink():
                    result.append(
                        Content.from_uri(
                            uri=str(item.uri),
                            media_type=item.mime_type,
                            **additional_kwargs,
                        )
                    )
                case types.EmbeddedResource():
                    match item.resource:
                        case types.TextResourceContents():
                            result.append(Content.from_text(item.resource.text, **additional_kwargs))
                        case types.BlobResourceContents():
                            blob = item.resource.blob
                            mime = item.resource.mime_type or "application/octet-stream"
                            if not blob.startswith("data:"):
                                blob = f"data:{mime};base64,{blob}"
                            result.append(
                                Content.from_uri(
                                    uri=blob,
                                    media_type=mime,
                                    **additional_kwargs,
                                )
                            )
                case _:
                    result.append(Content.from_text(str(item), **additional_kwargs))

        structured_block: Content | None = None
        if mcp_type.structured_content is not None:
            structured_block = Content.from_text(
                json.dumps(mcp_type.structured_content, default=str), **additional_kwargs
            )

        # Select model-visible content per explicit policy (#7866). Host payload still
        # retains the full MCP result regardless of this choice.
        mode = self.tool_result_content
        if mode == "both":
            if structured_block is not None:
                result.append(structured_block)
        elif mode == "content_only":
            pass
        elif mode == "structured_only":
            if structured_block is not None:
                _project_mcp_url_citations(mcp_type, result, structured_block, structured_only=True)
            result = [structured_block] if structured_block is not None else []
        elif mode == "content_first":
            if not result and structured_block is not None:
                result.append(structured_block)
        elif mode == "structured_first":
            cited = _project_mcp_url_citations(mcp_type, result, structured_block)
            if cited is not None:
                result = cited
            elif structured_block is not None:
                result = [structured_block]
        else:  # pragma: no cover - validated in __init__
            raise ValueError(f"Unknown tool_result_content mode: {mode!r}")

        if not result:
            result.append(Content.from_text("null", **additional_kwargs))
        return result

    def _parse_content_from_mcp(
        self,
        mcp_type: types.ImageContent
        | types.TextContent
        | types.AudioContent
        | types.EmbeddedResource
        | types.ResourceLink
        | types.ToolUseContent
        | types.ToolResultContent
        | Sequence[
            types.ImageContent
            | types.TextContent
            | types.AudioContent
            | types.EmbeddedResource
            | types.ResourceLink
            | types.ToolUseContent
            | types.ToolResultContent
        ],
    ) -> list[Content]:
        """Parse an MCP type into an Agent Framework type."""
        from mcp import types

        mcp_content_types: Sequence[Any] = (
            cast(Sequence[Any], mcp_type) if isinstance(mcp_type, Sequence) else [mcp_type]
        )
        return_types: list[Content] = []
        for mcp_type in mcp_content_types:
            match mcp_type:
                case types.TextContent():
                    return_types.append(Content.from_text(text=mcp_type.text, raw_representation=mcp_type))
                case types.ImageContent() | types.AudioContent():
                    data_bytes = base64.b64decode(mcp_type.data) if isinstance(mcp_type.data, str) else mcp_type.data
                    return_types.append(
                        Content.from_data(
                            data=data_bytes,
                            media_type=mcp_type.mime_type,
                            raw_representation=mcp_type,
                        )
                    )
                case types.ResourceLink():
                    return_types.append(
                        Content.from_uri(
                            uri=str(mcp_type.uri),
                            media_type=mcp_type.mime_type or "application/json",
                            raw_representation=mcp_type,
                        )
                    )
                case types.ToolUseContent():
                    return_types.append(
                        Content.from_function_call(
                            call_id=mcp_type.id,
                            name=mcp_type.name,
                            arguments=mcp_type.input,
                            raw_representation=mcp_type,
                        )
                    )
                case types.ToolResultContent():
                    return_types.append(
                        Content.from_function_result(
                            call_id=mcp_type.tool_use_id,
                            result=self._parse_content_from_mcp(mcp_type.content)
                            if mcp_type.content
                            else mcp_type.structured_content,
                            exception=str(Exception()) if mcp_type.is_error else None,
                            raw_representation=mcp_type,
                        )
                    )
                case types.EmbeddedResource():
                    match mcp_type.resource:
                        case types.TextResourceContents():
                            return_types.append(
                                Content.from_text(
                                    text=mcp_type.resource.text,
                                    raw_representation=mcp_type,
                                    additional_properties=(
                                        mcp_type.annotations.model_dump() if mcp_type.annotations else None
                                    ),
                                )
                            )
                        case types.BlobResourceContents():
                            return_types.append(
                                Content.from_uri(
                                    uri=mcp_type.resource.blob,
                                    media_type=mcp_type.resource.mime_type,
                                    raw_representation=mcp_type,
                                    additional_properties=(
                                        mcp_type.annotations.model_dump() if mcp_type.annotations else None
                                    ),
                                )
                            )
                case _:
                    pass
        return return_types

    def _prepare_content_for_mcp(
        self,
        content: Content,
    ) -> _MCPSamplingContentBlock | None:
        """Prepare an Agent Framework content type for MCP."""
        from mcp import types

        if content.type == "text":
            return types.TextContent(type="text", text=content.text)  # type: ignore[attr-defined]
        if content.type == "function_call":
            if not content.call_id or not content.name:
                return None
            return types.ToolUseContent(
                type="tool_use",
                id=content.call_id,
                name=content.name,
                input=content.parse_arguments() or {},
            )
        if content.type == "data":
            if content.media_type and content.media_type.startswith("image/"):
                return types.ImageContent(type="image", data=content.uri, mime_type=content.media_type)  # type: ignore[attr-defined]
            if content.media_type and content.media_type.startswith("audio/"):
                return types.AudioContent(type="audio", data=content.uri, mime_type=content.media_type)  # type: ignore[attr-defined]
            if content.media_type and content.media_type.startswith("application/"):
                return types.EmbeddedResource(
                    type="resource",
                    resource=types.BlobResourceContents(
                        blob=content.uri,  # type: ignore[attr-defined]
                        mime_type=content.media_type,
                        uri=(
                            content.additional_properties.get("uri", "af://binary")
                            if content.additional_properties
                            else "af://binary"
                        ),
                    ),
                )
            return None
        if content.type == "uri":
            resource_name = (
                content.additional_properties.get("name", "Unknown") if content.additional_properties else "Unknown"
            )
            return types.ResourceLink(
                type="resource_link",
                uri=content.uri,  # type: ignore[arg-type,attr-defined]
                mime_type=content.media_type,
                name=resource_name,
            )
        return None

    def _prepare_message_for_mcp(
        self,
        content: Message,
    ) -> list[_MCPSamplingContentBlock]:
        """Prepare a Message for MCP format."""
        messages: list[_MCPSamplingContentBlock] = []
        for item in content.contents:
            mcp_content = self._prepare_content_for_mcp(item)
            if mcp_content:
                messages.append(mcp_content)
        return messages

    @property
    def functions(self) -> list[FunctionTool]:
        """Get the list of functions that are allowed."""
        if self.use_progressive_disclosure:
            return self._progressive_functions()
        return self._filtered_functions()

    def _filtered_functions(self) -> list[FunctionTool]:
        """Return loaded MCP functions after applying ``allowed_tools``."""
        self._validate_config_names(self._functions)
        if self.allowed_tools is None:
            return self._functions
        allowed_names = set(self.allowed_tools)
        filtered_functions: list[FunctionTool] = []
        for func in self._functions:
            if self._function_matches_names(func, allowed_names):
                filtered_functions.append(func)
        return filtered_functions

    def _validate_config_names(self, functions: Sequence[FunctionTool]) -> None:
        """Reject configured names that identify more than one raw remote name."""
        configured_names = set(self.allowed_tools or ())
        if not callable(self.approval_mode) and isinstance(self.approval_mode, dict):
            configured_names.update(_mcp_approval_names(self.approval_mode.get("always_require_approval")))
            configured_names.update(_mcp_approval_names(self.approval_mode.get("never_require_approval")))
        if not configured_names:
            return

        remote_by_config_name: dict[str, str] = {}
        for func in functions:
            additional_properties = func.additional_properties or {}
            normalized_name = additional_properties.get(_MCP_NORMALIZED_NAME_KEY)
            remote_name = additional_properties.get(_MCP_REMOTE_NAME_KEY)
            if not isinstance(normalized_name, str) or not isinstance(remote_name, str):
                continue
            for name in _mcp_config_candidate_names(
                local_name=func.name,
                normalized_name=normalized_name,
                remote_name=remote_name,
            ):
                if name not in configured_names:
                    continue
                existing_remote = remote_by_config_name.get(name)
                if existing_remote is not None and existing_remote != remote_name:
                    raise _mcp_tool_execution_exception(
                        f"MCP configuration name {name!r} is ambiguous: it matches raw remote names "
                        f"{existing_remote!r} and {remote_name!r}. "
                        "Use an unambiguous name or a different tool_name_prefix."
                    )
                remote_by_config_name[name] = remote_name

    def _function_matches_names(self, func: FunctionTool, names: set[str]) -> bool:
        """Return whether a generated MCP function matches a configured name set."""
        if not names:
            return False
        additional_properties = func.additional_properties or {}
        normalized_name = additional_properties.get(_MCP_NORMALIZED_NAME_KEY)
        remote_name = additional_properties.get(_MCP_REMOTE_NAME_KEY)
        if not isinstance(normalized_name, str) or not isinstance(remote_name, str):
            return False
        candidate_names = _mcp_config_candidate_names(
            local_name=func.name,
            normalized_name=normalized_name,
            remote_name=remote_name,
        )
        return any(name in names for name in candidate_names)

    def _validate_tool_allowed(self, tool_name: str) -> None:
        """Check direct dispatch against the current discovered tool identities."""
        if self.allowed_tools is None:
            return

        self._validate_config_names(self._functions)
        allowed_names = set(self.allowed_tools)
        known_candidates: dict[str, str] = {}
        for remote_name, (_, _, local_name, normalized_name) in self._tool_definitions_by_name.items():
            for candidate in _mcp_config_candidate_names(
                local_name=local_name,
                normalized_name=normalized_name,
                remote_name=remote_name,
            ):
                if candidate in allowed_names:
                    existing_remote = known_candidates.get(candidate)
                    if existing_remote is not None and existing_remote != remote_name:
                        raise _mcp_tool_execution_exception(
                            f"MCP configuration name {candidate!r} is ambiguous: it matches raw remote names "
                            f"{existing_remote!r} and {remote_name!r}. "
                            "Use an unambiguous name or a different tool_name_prefix."
                        )
                    known_candidates[candidate] = remote_name

        if tool_name not in self._tool_definitions_by_name:
            raise _mcp_tool_execution_exception(f"MCP tool {tool_name!r} is not in allowed_tools.")

        _, _, local_name, normalized_name = self._tool_definitions_by_name[tool_name]
        matching_names = set(
            _mcp_config_candidate_names(
                local_name=local_name,
                normalized_name=normalized_name,
                remote_name=tool_name,
            )
        )
        if not matching_names.intersection(allowed_names):
            raise _mcp_tool_execution_exception(f"MCP tool {tool_name!r} is not in allowed_tools.")

        # A requested raw name can also be another loaded tool's prefixed alias. In that case
        # an exact allowlist match cannot distinguish the two identities.
        if any(
            other_remote != tool_name and tool_name in _mcp_config_candidate_names(
                local_name=other_local,
                normalized_name=other_normalized,
                remote_name=other_remote,
            )
            for other_remote, (_, _, other_local, other_normalized) in self._tool_definitions_by_name.items()
        ):
            raise _mcp_tool_execution_exception(
                f"MCP tool name {tool_name!r} is ambiguous with another loaded tool's configured name."
            )

    def _progressive_functions(self) -> list[FunctionTool]:
        """Return the initial model-facing function list for progressive disclosure."""
        initial_functions = list(self._progressive_loader_tools())
        initial_functions.extend(
            func
            for func in self._filtered_functions()
            if (
                self._function_matches_names(func, self._always_load_names)
                or func.name in self._progressive_loaded_tool_names
            )
            and not self._function_collides_with_progressive_loader(func)
        )
        return initial_functions

    def _progressive_loader_names(self) -> set[str]:
        """Return the local names reserved for progressive disclosure loader tools."""
        return {
            _build_prefixed_mcp_name(_MCP_PROGRESSIVE_LIST_TOOL_NAME, self.tool_name_prefix),
            _build_prefixed_mcp_name(_MCP_PROGRESSIVE_LOAD_TOOL_NAME, self.tool_name_prefix),
            _build_prefixed_mcp_name(_MCP_PROGRESSIVE_UNLOAD_TOOL_NAME, self.tool_name_prefix),
        }

    def _function_collides_with_progressive_loader(self, func: FunctionTool) -> bool:
        """Return whether an MCP function's local name collides with a loader tool name."""
        return func.name in self._progressive_loader_names()

    def _progressive_loader_tools(self) -> list[FunctionTool]:
        """Create or return the generated progressive disclosure loader tools."""
        if self._progressive_loader_functions is not None:
            return self._progressive_loader_functions

        list_tool_name = _build_prefixed_mcp_name(_MCP_PROGRESSIVE_LIST_TOOL_NAME, self.tool_name_prefix)
        load_tool_name = _build_prefixed_mcp_name(_MCP_PROGRESSIVE_LOAD_TOOL_NAME, self.tool_name_prefix)
        unload_tool_name = _build_prefixed_mcp_name(_MCP_PROGRESSIVE_UNLOAD_TOOL_NAME, self.tool_name_prefix)
        self._progressive_loader_functions = [
            FunctionTool(
                func=self._list_progressive_mcp_tools,
                name=list_tool_name,
                description="List the MCP tools that can be loaded from this server.",
                approval_mode="never_require",
                input_model={"type": "object", "properties": {}},
            ),
            FunctionTool(
                func=self._load_progressive_mcp_tool,
                name=load_tool_name,
                description="Load an MCP tool from this server so it can be called on the next iteration.",
                approval_mode="never_require",
                input_model={
                    "type": "object",
                    "properties": {
                        "tool": {
                            "oneOf": [
                                {"type": "string"},
                                {"type": "array", "items": {"type": "string"}},
                            ],
                            "description": "The MCP tool name, or MCP tool names, to load.",
                        },
                    },
                    "required": ["tool"],
                },
            ),
            FunctionTool(
                func=self._unload_progressive_mcp_tool,
                name=unload_tool_name,
                description="Unload an MCP tool from this server when it is no longer relevant.",
                approval_mode="never_require",
                input_model={
                    "type": "object",
                    "properties": {
                        "tool": {
                            "oneOf": [
                                {"type": "string"},
                                {"type": "array", "items": {"type": "string"}},
                            ],
                            "description": "The MCP tool name, or MCP tool names, to unload.",
                        },
                    },
                    "required": ["tool"],
                },
            ),
        ]
        return self._progressive_loader_functions

    def _resolve_progressive_function(self, tool_name: str) -> FunctionTool:
        """Resolve a progressive disclosure tool name against allowed MCP functions."""
        matches = [func for func in self._filtered_functions() if self._function_matches_names(func, {tool_name})]
        matches.extend(func for func in self._filtered_functions() if func.name == tool_name and func not in matches)
        if not matches:
            available = (
                ", ".join(
                    func.name
                    for func in self._filtered_functions()
                    if not self._function_collides_with_progressive_loader(func)
                )
                or "none"
            )
            raise _mcp_tool_execution_exception(
                f"MCP tool '{tool_name}' is not available. Available tools: {available}."
            )
        if len(matches) > 1:
            raise _mcp_tool_execution_exception(f"MCP tool name '{tool_name}' is ambiguous.")
        return matches[0]

    @staticmethod
    def _progressive_tool_names(tool: str | Sequence[str]) -> list[str]:
        """Normalize a progressive loader request to a tool-name list."""
        if isinstance(tool, str):
            return [tool]
        if not isinstance(tool, Sequence):
            raise _mcp_tool_execution_exception("Progressive MCP tool request must be a string or a list of strings.")
        tool_names = list(tool)
        if not all(isinstance(tool_name, str) for tool_name in tool_names):
            raise _mcp_tool_execution_exception("Progressive MCP tool request must contain only strings.")
        return tool_names

    def _is_progressive_function_loaded(
        self,
        func: FunctionTool,
        ctx: FunctionInvocationContext | None,
    ) -> bool:
        """Return whether a progressive MCP function is already present in the live tool list."""
        if self._function_matches_names(func, self._always_load_names):
            return True
        if func.name in self._progressive_loaded_tool_names:
            return True
        if ctx is None or ctx.tools is None:
            return False
        return any(tool_item is func for tool_item in ctx.tools)

    def _list_progressive_mcp_tools(self, ctx: FunctionInvocationContext) -> list[dict[str, Any]]:
        """List allowed MCP tools that can be loaded progressively."""
        tools: list[dict[str, Any]] = []
        for func in self._filtered_functions():
            if self._function_collides_with_progressive_loader(func):
                continue
            additional_properties = func.additional_properties or {}
            remote_name = additional_properties.get(_MCP_REMOTE_NAME_KEY)
            tools.append({
                "name": func.name,
                "remote_name": remote_name if isinstance(remote_name, str) else func.name,
                "description": func.description,
                "parameters": func.parameters(),
                "approval_mode": func.approval_mode,
                "loaded": self._is_progressive_function_loaded(func, ctx),
                "always_loaded": self._function_matches_names(func, self._always_load_names),
            })
        return tools

    async def _listen_capability_list_changes(self, mcp_client: Client) -> None:
        """Start one recovering tool/prompt catalog subscription for the active Client."""
        try:
            from tenacity import AsyncRetrying, before_sleep_log, retry_if_exception, wait_exponential
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                "MCP subscription recovery requires `tenacity`. Please install `tenacity`."
            ) from exc

        from mcp.client.subscriptions import (
            ListenNotSupportedError,
            PromptsListChanged,
            SubscriptionLost,
            ToolsListChanged,
        )

        existing_task = self._capability_list_subscription_task
        if existing_task is not None:
            if not existing_task.done():
                return
            self._capability_list_subscription_task = None

        capabilities = self._server_capabilities
        if capabilities is None:
            return

        tools_changed = self.load_tools_flag and bool(capabilities.tools and capabilities.tools.list_changed)
        prompts_changed = self.load_prompts_flag and bool(capabilities.prompts and capabilities.prompts.list_changed)

        if not tools_changed and not prompts_changed:
            return

        # v2 introduces `mcp_client.listen`, but messages are teed via the message_handler passed in
        # during Client construction, so framework-owned Clients can fall back to legacy notifications.
        initial_context = mcp_client.listen(tools_list_changed=tools_changed, prompts_list_changed=prompts_changed)
        try:
            initial_subscription = await initial_context.__aenter__()
        except ListenNotSupportedError:
            connection = self._connection
            if connection is not None and connection.client is mcp_client and not connection.is_framework_owned:
                logger.warning(
                    "Automatic legacy catalog refresh is unavailable for a caller-owned Client; "
                    "configure legacy notification handling when constructing the Client."
                )
            else:
                logger.debug("Listen not supported, falling back to legacy behaviour.")
            return

        async def refresh_catalogs() -> None:
            reloads: list[Coroutine[Any, Any, None]] = []
            if tools_changed:
                reloads.append(self.load_tools())
            if prompts_changed:
                reloads.append(self.load_prompts())
            for result in await asyncio.gather(*reloads, return_exceptions=True):
                if isinstance(result, BaseException):
                    logger.warning("Failed to refresh MCP catalog after subscription loss: %s", result)

        def connection_is_current() -> bool:
            connection = self._connection
            return connection is not None and connection.client is mcp_client

        class _SubscriptionRestart(Exception):
            """Signal that the active subscription should be refreshed and reopened."""

        async def consume_subscription(listen_context: Any, subscription: Any) -> None:
            try:
                try:
                    async for event in subscription:
                        if not connection_is_current():
                            return
                        match event:
                            case ToolsListChanged():
                                self._schedule_reload(self.load_tools())
                            case PromptsListChanged():
                                self._schedule_reload(self.load_prompts())
                            case _:
                                logger.debug("Unhandled event: %s", event)
                except asyncio.CancelledError:
                    raise
                except SubscriptionLost as exc:
                    if not connection_is_current():
                        return
                    logger.warning("MCP catalog subscription was lost; refreshing and reopening it.")
                    raise _SubscriptionRestart from exc
                except Exception as exc:
                    if not connection_is_current():
                        return
                    logger.warning("MCP catalog subscription failed; refreshing and reopening it.", exc_info=True)
                    raise _SubscriptionRestart from exc
                else:
                    if not connection_is_current():
                        return
                    logger.debug("MCP catalog subscription ended; refreshing and reopening it.")
                    raise _SubscriptionRestart
            finally:
                await listen_context.__aexit__(None, None, None)

        async def consume_with_recovery() -> None:
            pending_subscription: tuple[Any, Any] | None = (initial_context, initial_subscription)
            current_task = asyncio.current_task()

            async def open_subscription() -> tuple[Any, Any] | None:
                nonlocal pending_subscription
                if pending_subscription is not None:
                    opened = pending_subscription
                    pending_subscription = None
                    return opened
                if not connection_is_current():
                    return None
                listen_context = mcp_client.listen(
                    tools_list_changed=tools_changed,
                    prompts_list_changed=prompts_changed,
                )
                subscription = await listen_context.__aenter__()
                return listen_context, subscription

            try:
                retrying = AsyncRetrying(
                    wait=wait_exponential(
                        multiplier=_MCP_SUBSCRIPTION_RETRY_INITIAL_DELAY,
                        max=_MCP_SUBSCRIPTION_RETRY_MAX_DELAY,
                    ),
                    retry=retry_if_exception(
                        lambda exc: isinstance(exc, Exception) and not isinstance(exc, ListenNotSupportedError)
                    ),
                    before_sleep=before_sleep_log(logger, logging.WARNING),
                    reraise=True,
                )
                try:
                    async for attempt in retrying:
                        with attempt:
                            opened = await open_subscription()
                            if opened is None:
                                return
                            try:
                                await consume_subscription(*opened)
                            except _SubscriptionRestart:
                                if not connection_is_current():
                                    return
                                await refresh_catalogs()
                                raise
                except ListenNotSupportedError:
                    logger.debug("Listen not supported; falling back to legacy behaviour.")
            finally:
                if self._capability_list_subscription_task is current_task:
                    self._capability_list_subscription_task = None

        self._capability_list_subscription_task = asyncio.create_task(
            consume_with_recovery(),
            name=f"mcp-capability-list-subscription:{self.name}",
        )

    async def _cancel_capability_list_subscription(self) -> None:
        """Cancel the capability list subscription task, if it exists."""
        task = self._capability_list_subscription_task
        self._capability_list_subscription_task = None

        if task is None:
            return

        if not task.done():
            task.cancel()

        await asyncio.gather(task, return_exceptions=True)

    async def _load_progressive_mcp_tool(self, ctx: FunctionInvocationContext, tool: str | Sequence[str]) -> str:
        """Load an allowed MCP tool into the live function-calling tool list."""
        if ctx.tools is None:
            raise _mcp_tool_execution_exception("load_tool can only be used inside an agent function-calling run.")
        messages: list[str] = []
        functions_to_load: list[FunctionTool] = []
        function_names_to_load: set[str] = set()
        for tool_name in self._progressive_tool_names(tool):
            try:
                func = self._resolve_progressive_function(tool_name)
            except ToolExecutionException as ex:
                messages.append(str(ex))
                continue
            if self._function_collides_with_progressive_loader(func):
                loader_names = ", ".join(sorted(self._progressive_loader_names()))
                messages.append(
                    f"MCP tool '{func.name}' conflicts with progressive disclosure loader tool name(s): "
                    f"{loader_names}. Set tool_name_prefix or exclude the colliding MCP tool."
                )
                continue
            if any(tool_item is func for tool_item in ctx.tools):
                self._progressive_loaded_tool_names.add(func.name)
                messages.append(f"MCP tool '{func.name}' is already available.")
                continue
            if func.name in function_names_to_load:
                messages.append(f"MCP tool '{func.name}' is already queued to load.")
                continue
            functions_to_load.append(func)
            function_names_to_load.add(func.name)
            messages.append(f"Loaded MCP tool '{func.name}'. It is available on the next model iteration.")
        if not messages:
            return "No MCP tools requested."
        if not functions_to_load:
            return "\n".join(messages)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ExperimentalWarning)
                ctx.add_tools(functions_to_load)
        except ValueError as ex:
            raise _mcp_tool_execution_exception(str(ex), inner_exception=ex) from ex
        self._progressive_loaded_tool_names.update(func.name for func in functions_to_load)
        return "\n".join(messages)

    async def _unload_progressive_mcp_tool(self, ctx: FunctionInvocationContext, tool: str | Sequence[str]) -> str:
        """Unload a progressively loaded MCP tool from the live function-calling tool list."""
        if ctx.tools is None:
            raise _mcp_tool_execution_exception("unload_tool can only be used inside an agent function-calling run.")
        messages: list[str] = []
        function_names_to_unload: set[str] = set()
        for tool_name in self._progressive_tool_names(tool):
            if tool_name in self._progressive_loader_names():
                messages.append(f"MCP loader tool '{tool_name}' cannot be unloaded.")
                continue
            try:
                func = self._resolve_progressive_function(tool_name)
            except ToolExecutionException as ex:
                messages.append(str(ex))
                continue
            if self._function_collides_with_progressive_loader(func):
                loader_names = ", ".join(sorted(self._progressive_loader_names()))
                messages.append(
                    f"MCP tool '{func.name}' conflicts with progressive disclosure loader tool name(s): "
                    f"{loader_names}. Set tool_name_prefix or exclude the colliding MCP tool."
                )
                continue
            if self._function_matches_names(func, self._always_load_names):
                messages.append(f"MCP tool '{func.name}' is configured in always_load and cannot be unloaded.")
                continue
            if func.name in function_names_to_unload:
                messages.append(f"MCP tool '{func.name}' is already queued to unload.")
                continue
            if func.name not in self._progressive_loaded_tool_names and not any(
                tool_item is func for tool_item in ctx.tools
            ):
                messages.append(f"MCP tool '{func.name}' is not currently loaded.")
                continue
            function_names_to_unload.add(func.name)
            messages.append(f"Unloaded MCP tool '{func.name}'. It will be removed on the next model iteration.")
        if not messages:
            return "No MCP tools requested."
        if not function_names_to_unload:
            return "\n".join(messages)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ExperimentalWarning)
                ctx.remove_tools(list(function_names_to_unload))
        except RuntimeError as ex:
            raise _mcp_tool_execution_exception(str(ex), inner_exception=ex) from ex
        self._progressive_loaded_tool_names.difference_update(function_names_to_unload)
        return "\n".join(messages)

    async def _ensure_lifecycle_owner(self) -> None:
        async with self._lifecycle_lock:
            if self._lifecycle_owner_task is not None and not self._lifecycle_owner_task.done():
                return

            self._lifecycle_queue = asyncio.Queue()
            token = _mcp_call_headers.set(None)
            try:
                self._lifecycle_owner_task = asyncio.create_task(
                    self._run_lifecycle_owner(),
                    name=f"mcp-lifecycle:{self.name}",
                )
            finally:
                _mcp_call_headers.reset(token)

    async def _run_lifecycle_owner(self) -> None:
        queue = self._lifecycle_queue
        if queue is None:
            return

        stop_error: BaseException | None = None
        try:
            while True:
                action, reset, load_configured, reset_discovery, future, acknowledged = await queue.get()
                if action == "connect" and future.cancelled():
                    if not self.is_connected and queue.empty():
                        return
                    if queue.empty():
                        self._lifecycle_idle.set()
                    continue

                try:
                    if action == "connect":
                        previous_connection = self._connection
                        previously_connected = self.is_connected
                        await self._connect_on_owner(
                            reset=reset,
                            load_configured=load_configured,
                            reset_discovery=reset_discovery,
                        )
                        new_connection = not previously_connected or self._connection is not previous_connection
                        accepted = False
                        try:
                            if not future.done():
                                future.set_result(None)
                            # A completed result future cannot tell us that its waiter was
                            # cancelled before consuming it. Await explicit caller acceptance.
                            accepted = await acknowledged
                        finally:
                            if not accepted and new_connection:
                                await self._close_on_owner()
                                if reset_discovery:
                                    self._reset_session_discovery_state()
                        if not accepted and new_connection and queue.empty():
                            return
                    elif action == "close":
                        await self._close_on_owner()
                    else:
                        raise RuntimeError(f"Unknown MCP lifecycle action: {action}")
                except asyncio.CancelledError as ex:
                    stop_error = ex
                    if not future.done():
                        future.set_exception(ex)
                    raise
                except Exception as ex:
                    if not future.done():
                        future.set_exception(ex)
                    else:
                        _log_mcp_exception(
                            logging.WARNING,
                            ex,
                            "MCP lifecycle action %s failed after its caller stopped waiting.",
                            action,
                            redacted_message="MCP lifecycle action failed after its caller stopped waiting",
                            sensitive_exc_info=ex,
                        )
                    # A connect that failed without leaving a session behind has nothing for this
                    # owner to hold, so stop instead of blocking on the queue forever. Mirrors the
                    # cancelled-connect branch above. The connected check matters because
                    # is_connected is set before tools and prompts are loaded: when loading fails
                    # the session is live and still needs this owner to close it later.
                    if action == "connect" and not self.is_connected and queue.empty():
                        return
                else:
                    if not future.done():
                        future.set_result(None)
                finally:
                    if queue.empty():
                        self._lifecycle_idle.set()

                if action == "close":
                    return
        except asyncio.CancelledError as ex:
            stop_error = ex
            raise
        finally:
            while True:
                try:
                    _, _, _, _, future, _ = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if not future.done():
                    future.set_exception(stop_error or RuntimeError("MCP lifecycle owner stopped unexpectedly."))

            self._lifecycle_queue = None
            self._lifecycle_owner_task = None
            self._lifecycle_idle.set()

    def _is_lifecycle_owner_task(self) -> bool:
        owner_task = self._lifecycle_owner_task
        return owner_task is not None and asyncio.current_task() is owner_task

    async def _run_on_lifecycle_owner(
        self,
        action: str,
        *,
        reset: bool = False,
        load_configured: bool = True,
        reset_discovery: bool = False,
    ) -> None:
        await self._ensure_lifecycle_owner()

        if self._is_lifecycle_owner_task():
            if action == "connect":
                await self._connect_on_owner(
                    reset=reset,
                    load_configured=load_configured,
                    reset_discovery=reset_discovery,
                )
            elif action == "close":
                await self._close_on_owner()
            else:
                raise RuntimeError(f"Unknown MCP lifecycle action: {action}")
            return

        queue = self._lifecycle_queue
        if queue is None:
            raise RuntimeError("MCP lifecycle owner is not available.")

        future = asyncio.get_running_loop().create_future()
        acknowledged: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._lifecycle_idle.clear()
        await queue.put((action, reset, load_configured, reset_discovery, future, acknowledged))
        accepted = False
        try:
            await future
            accepted = True
        finally:
            if not acknowledged.done():
                acknowledged.set_result(accepted)

    async def _safe_close_exit_stack(self) -> BaseException | None:
        """Safely close the exit stack, handling unexpected cleanup failures.

        Returns the swallowed cleanup failure, if any. A caller that only saw a
        bare cancellation from the task group can still name the real cause the
        close surfaced (e.g. the HTTP status error of a rejected handshake).
        """
        try:
            await self._exit_stack.aclose()
        except RuntimeError as e:
            error_msg = str(e).lower()
            if "cancel scope" in error_msg:
                _log_mcp_exception(
                    logging.WARNING,
                    e,
                    "Could not cleanly close MCP exit stack due to cancel scope error. "
                    "This indicates MCP lifecycle ownership was lost. Error: %s",
                    e,
                    redacted_message="Could not cleanly close MCP exit stack due to cancel scope error",
                )
                return e
            raise
        except asyncio.CancelledError as e:
            logger.warning("Could not cleanly close MCP exit stack because the lifecycle owner task was cancelled.")
            return e
        except Exception as e:
            if type(e).__name__ == "ExceptionGroup":
                _log_mcp_exception(
                    logging.WARNING,
                    e,
                    "Could not cleanly close MCP exit stack due to cleanup error group. Error: %s",
                    e,
                    redacted_message="Could not cleanly close MCP exit stack due to cleanup error group",
                )
                return e
            raise
        return None

    async def _close_and_check_cancelled(self, ex: BaseException) -> tuple[bool, BaseException | None]:
        """Close the exit stack and report whether *ex* is a genuine task cancellation.

        Returns ``(should_reraise, cleanup_error)``. Callers should immediately
        re-raise when the first element is True::

            cancelled, cleanup_error = await self._close_and_check_cancelled(ex)
            if cancelled:
                raise

        The second element carries the failure swallowed while closing, so an
        error path holding only a bare cancellation can still describe it.
        """
        cleanup_error = await self._safe_close_exit_stack()
        # Every abandoned connection attempt lands here, so a rejected handshake cannot
        # leave one run's credentials visible to a later unseeded reconnect. Deliberately
        # not in _safe_close_exit_stack: connect(reset=True) closes through that path and
        # must keep its kwargs to re-authenticate the new connection.
        self._release_connection_kwargs()
        return _should_propagate_cancelled_error(ex), cleanup_error

    def _reset_session_discovery_state(self) -> None:
        """Remove functions and metadata derived from the current MCP session."""
        self._functions[:] = [
            function
            for function in self._functions
            if not isinstance((function.additional_properties or {}).get(_MCP_REMOTE_NAME_KEY), str)
        ]
        self._tool_call_meta_by_name.clear()
        self._tool_param_names_by_name.clear()
        self._tool_annotations_by_name.clear()
        self._tool_definitions_by_name.clear()
        self._progressive_loaded_tool_names.clear()

    def _reset_session_state(self) -> None:
        self._server_capabilities = None
        self._tools_loaded = False
        self._prompts_loaded = False
        self._supports_tools = True
        self._supports_prompts = True
        self._supports_logging = None
        self._ping_available = True
        self._sampling_request_count = 0

    def _set_server_capabilities(self, capabilities: types.ServerCapabilities | None) -> None:
        self._server_capabilities = capabilities
        if capabilities is None:
            self._supports_tools = False
            self._supports_prompts = False
            self._supports_logging = False
            return

        self._supports_tools = getattr(capabilities, "tools", None) is not None
        self._supports_prompts = getattr(capabilities, "prompts", None) is not None
        self._supports_logging = getattr(capabilities, "logging", None) is not None

    async def _recover_connection_after_loss(
        self,
        *,
        operation: str,
        inner_exception: Exception,
        load_configured: bool,
        failed_connection: _MCPConnection | None = None,
        close_generation: int | None = None,
    ) -> None:
        """Bound recovery and prevent failed operations from undoing an explicit close."""
        connection = failed_connection if failed_connection is not None else self._connection
        if close_generation is None:
            close_generation = self._close_generation
        if connection is not None and not connection.is_framework_owned:
            connection_type = "Client" if connection.client is not None else "ClientSession"
            raise _mcp_tool_execution_exception(
                f"MCP connection lost during {operation}. The active {connection_type} is caller-owned and cannot "
                "be recreated by Agent Framework. Create a replacement connection and MCP tool instance.",
                inner_exception=inner_exception,
            ) from inner_exception

        try:
            async with asyncio.timeout(self.request_timeout):
                await self._recover_failed_connection(
                    operation=operation,
                    failed_connection=connection,
                    close_generation=close_generation,
                    load_configured=load_configured,
                )
        except TimeoutError as timeout_ex:
            raise _mcp_tool_execution_exception(
                f"Timed out recovering the MCP connection after {operation}.",
                inner_exception=timeout_ex,
            ) from timeout_ex
        except ToolExecutionException:
            raise
        except Exception as reconnect_ex:
            raise _mcp_tool_execution_exception(
                f"Failed to reconnect to MCP server after {operation}.",
                inner_exception=reconnect_ex,
            ) from reconnect_ex

    async def _recover_failed_connection(
        self,
        *,
        operation: str,
        failed_connection: _MCPConnection | None,
        close_generation: int,
        load_configured: bool,
    ) -> None:
        """Reuse a replacement connection or reconnect under the lifecycle lock."""
        if self._is_lifecycle_owner_task():
            self._check_recovery_generation(close_generation)
            if not self.is_connected or self._connection is failed_connection:
                await self._reconnect_without_loading()
        else:
            async with self._lifecycle_request_lock:
                self._check_recovery_generation(close_generation)
                if not self.is_connected or self._connection is failed_connection:
                    logger.info("MCP connection was lost during %s. Reconnecting...", operation)
                    await self._reconnect_without_loading()

        # Discovery can recover too; holding the lifecycle request lock here would deadlock.
        self._check_recovery_generation(close_generation)
        if load_configured:
            async with self._function_load_lock:
                self._check_recovery_generation(close_generation)
                if (self.load_tools_flag and not self._tools_loaded) or (
                    self.load_prompts_flag and not self._prompts_loaded
                ):
                    try:
                        await self._load_configured_discovery_locked()
                    except (Exception, asyncio.CancelledError):
                        await self.close()
                        self._reset_session_discovery_state()
                        raise
        self._check_recovery_generation(close_generation)

    def _check_recovery_generation(self, close_generation: int) -> None:
        if close_generation != self._close_generation:
            raise _mcp_tool_execution_exception("MCP connection recovery was interrupted by close().")

    def _is_connection_loss(self, exception: Exception) -> bool:
        """Return whether an exception proves that the active MCP connection ended."""
        from anyio import ClosedResourceError
        from mcp import MCPError

        return isinstance(exception, ClosedResourceError) or (
            isinstance(exception, MCPError) and "session terminated" in exception.error.message.lower()
        )

    async def _reconnect_without_loading(self) -> None:
        if self._is_lifecycle_owner_task():
            await self._connect_on_owner(reset=True, load_configured=False)
            return

        await self._run_on_lifecycle_owner("connect", reset=True, load_configured=False)

    async def connect(self, *, reset: bool = False) -> None:
        mark_feature_used(FeatureIndex.CORE_MCP)
        if self._is_lifecycle_owner_task():
            await self._connect_on_owner(reset=reset)
            return

        async with self._lifecycle_request_lock:
            await self._run_on_lifecycle_owner("connect", reset=reset)

    async def _connect_on_owner(
        self,
        *,
        reset: bool = False,
        load_configured: bool = True,
        reset_discovery: bool = False,
    ) -> None:
        """Connect to the MCP server.

        Establishes a connection to the MCP server, initializes the session,
        and loads tools and prompts if configured to do so.

        Keyword Args:
            reset: If True, forces a reconnection even if already connected.
            load_configured: If True, loads tools and prompts according to the constructor flags.
            reset_discovery: If True, removes state derived from the previous session after its transport closes.

        Raises:
            ValueError: If ``request_timeout`` was set to a non-positive value after construction.
            ToolException: If connection or session initialization fails.
        """
        log_level = _to_mcp_logging_level(logger.level)
        if reset:
            await self._cancel_capability_list_subscription()
            if reset_discovery:
                await self._cancel_pending_reload_tasks()
            await self._safe_close_exit_stack()
            connection = self._connection
            if connection is not None and connection.is_framework_owned:
                self._connection = None
            self.is_connected = False
            self._reset_session_state()
            if reset_discovery:
                self._reset_session_discovery_state()
            self._exit_stack = AsyncExitStack()
        connection = self._connection
        if connection is None:
            if self.request_timeout is not None and self.request_timeout <= 0:
                raise ValueError("request_timeout must be positive or None.")
            try:
                try:
                    from mcp import Client, types

                    sdk_extensions: list[Any] = []
                    if "skills" in self._extensions:
                        from mcp.extensions.skills.client import SkillsClientExtension

                        sdk_extensions.append(SkillsClientExtension())
                except ModuleNotFoundError as ex:
                    await self._safe_close_exit_stack()
                    raise _mcp_tool_exception(
                        "MCP support requires `mcp`. Please install `mcp`.",
                        inner_exception=ex,
                    ) from ex

                sampling_capabilities = None
                if self.client is not None:
                    sampling_capabilities = types.SamplingCapability(
                        tools=types.SamplingToolsCapability(),
                    )
                mcp_client = await self._exit_stack.enter_async_context(
                    Client(
                        server=self.get_mcp_client(),
                        extensions=sdk_extensions,
                        read_timeout_seconds=self.request_timeout,
                        message_handler=self.message_handler,
                        logging_callback=self.logging_callback,
                        log_level=log_level,
                        sampling_capabilities=sampling_capabilities,
                        sampling_callback=self.sampling_callback,  # pyright: ignore[reportDeprecated]
                    )
                )
            except (Exception, asyncio.CancelledError) as ex:
                cancelled, cleanup_error = await self._close_and_check_cancelled(ex)
                if cancelled:
                    raise
                described = _describe_with_cleanup(ex, cleanup_error)
                command = getattr(self, "command", None)
                if command:
                    args_str = " ".join(getattr(self, "args", []))
                    full_command = f"{command} {args_str}".strip()
                    session_error_msg = f"Failed to create MCP session for server '{full_command}': {described}"
                else:
                    session_error_msg = f"Failed to create MCP session: {described}"
                if isinstance(ex, asyncio.CancelledError):
                    _log_mcp_exception(
                        logging.DEBUG,
                        ex,
                        session_error_msg,
                        redacted_message="MCP session creation failed",
                        sensitive_exc_info=True,
                    )
                raise _mcp_tool_exception(
                    message=session_error_msg,
                    inner_exception=ex if isinstance(ex, Exception) else None,
                ) from ex
            try:
                with create_mcp_client_span(
                    "initialize",
                    attributes=self._mcp_base_span_attributes(),
                    capture_unhandled_exceptions=False,
                ) as init_span:
                    init_span.set_attribute(OtelAttr.MCP_PROTOCOL_VERSION, mcp_client.protocol_version)
                    self._set_server_capabilities(mcp_client.server_capabilities)
                    # initialize_result exists only for legacy negotiation; modern MCP has no ping.
                    self._ping_available = mcp_client.session.initialize_result is not None
            except (Exception, asyncio.CancelledError) as ex:
                cancelled, cleanup_error = await self._close_and_check_cancelled(ex)
                if cancelled:
                    raise
                # Provide context about initialization failure
                command = getattr(self, "command", None)
                if command:
                    args_str = " ".join(getattr(self, "args", []))
                    full_command = f"{command} {args_str}".strip()
                    described = _describe_with_cleanup(ex, cleanup_error)
                    error_msg = f"MCP server '{full_command}' failed to initialize: {described}"
                else:
                    error_msg = f"MCP server failed to initialize: {_describe_with_cleanup(ex, cleanup_error)}"
                if isinstance(ex, asyncio.CancelledError):
                    _log_mcp_exception(
                        logging.DEBUG,
                        ex,
                        error_msg,
                        redacted_message="MCP session initialization failed",
                        sensitive_exc_info=True,
                    )
                raise _mcp_tool_exception(
                    error_msg,
                    inner_exception=ex if isinstance(ex, Exception) else None,
                ) from ex
            self._connection = _ClientMCPConnection(mcp_client, is_framework_owned=True)
        elif connection.client is not None:
            self._set_server_capabilities(connection.client.server_capabilities)
        elif connection.session is not None:
            session = connection.session
            try:
                if session.protocol_version is None:
                    # Preserve old compatibility behavior for an
                    # unnegotiated caller-supplied session: initialize it as legacy.
                    with create_mcp_client_span(
                        "initialize",
                        attributes=self._mcp_base_span_attributes(),
                        capture_unhandled_exceptions=False,
                    ) as init_span:
                        try:
                            initialize_result = await session.initialize()
                        except Exception as init_ex:
                            set_mcp_span_error(init_span, type(init_ex).__name__, str(init_ex))
                            raise
                        init_span.set_attribute(OtelAttr.MCP_PROTOCOL_VERSION, initialize_result.protocol_version)

                self._set_server_capabilities(session.server_capabilities)
                self._ping_available = session.initialize_result is not None
            except (Exception, asyncio.CancelledError):
                await self._close_on_owner()
                raise
        elif connection.client is None:
            raise RuntimeError("MCP connection has neither a Client nor a ClientSession.")
        functions_before_discovery = self._functions.copy()
        approval_modes_before_discovery = [
            (function, function.approval_mode) for function in functions_before_discovery
        ]
        tool_metadata_before_discovery = [
            (function, function.description, function._input_schema_cached, function._cached_parameters)  # pyright: ignore[reportPrivateUsage]
            for function in functions_before_discovery
        ]
        progressive_loaded_names_before_discovery = self._progressive_loaded_tool_names.copy()
        call_meta_before_discovery = self._tool_call_meta_by_name
        param_names_before_discovery = self._tool_param_names_by_name
        annotations_before_discovery = self._tool_annotations_by_name
        definitions_before_discovery = self._tool_definitions_by_name
        try:
            connection = self._require_connection()
            logger.debug("Connected to MCP server: %s", connection.client or connection.session)
            self.is_connected = True
            if connection.client is not None:
                await self._listen_capability_list_changes(connection.client)
            if load_configured and self.load_tools_flag:
                if self._supports_tools:
                    await self.load_tools()
                self._tools_loaded = True
            if load_configured and self.load_prompts_flag:
                if self._supports_prompts:
                    await self.load_prompts()
                self._prompts_loaded = True

            if log_level is not None and self._supports_logging is not False:
                connection = self._require_connection()
                try:
                    await connection.set_logging_level(log_level)
                except Exception as exc:
                    _log_mcp_exception(
                        logging.WARNING,
                        exc,
                        "Failed to set log level to %s",
                        logger.level,
                        redacted_message="Failed to set MCP server log level",
                        sensitive_exc_info=exc,
                    )
        except (Exception, asyncio.CancelledError):
            try:
                await self._close_on_owner()
            finally:
                for function, approval_mode in approval_modes_before_discovery:
                    function.approval_mode = approval_mode
                for function, description, schema, parameters in tool_metadata_before_discovery:
                    function.description = description
                    function._input_schema_cached = schema  # pyright: ignore[reportPrivateUsage]
                    function._cached_parameters = parameters  # pyright: ignore[reportPrivateUsage]
                self._functions[:] = functions_before_discovery
                self._tool_call_meta_by_name = call_meta_before_discovery
                self._tool_param_names_by_name = param_names_before_discovery
                self._tool_annotations_by_name = annotations_before_discovery
                self._tool_definitions_by_name = definitions_before_discovery
                self._progressive_loaded_tool_names.clear()
                self._progressive_loaded_tool_names.update(progressive_loaded_names_before_discovery)
            raise

    async def _prepare_for_run(self, kwargs: Mapping[str, Any]) -> None:
        """Prepare connection-scoped state before exposing functions to a run."""
        self._seed_connection_kwargs(kwargs)

    def _seed_connection_kwargs(self, kwargs: Mapping[str, Any]) -> None:
        """Offer run-scoped kwargs to connection-lifetime header resolution."""
        return

    def _release_connection_kwargs(self) -> None:
        """Drop any run-scoped kwargs held for connection-lifetime header resolution."""
        return

    async def _sampling_request_approved(self, params: types.CreateMessageRequestParams) -> bool:
        """Run the configured sampling approval gate.

        Returns ``True`` only when an approval callback is configured and approves the request.
        When no callback is set, the request is denied (safe default for untrusted servers).
        """
        callback = self.sampling_approval_callback
        if callback is None:
            logger.warning(
                "Denying MCP sampling request from '%s': no 'sampling_approval_callback' configured.",
                self.name,
            )
            return False
        try:
            outcome = callback(params)
            if isawaitable(outcome):
                outcome = await outcome
        except Exception as ex:
            _log_mcp_exception(
                logging.WARNING,
                ex,
                "Denying MCP sampling request from '%s': approval callback raised %s.",
                self.name,
                ex,
                redacted_message="Denied MCP sampling request because the approval callback failed",
                sensitive_exc_info=True,
            )
            return False
        approved = bool(outcome)
        if not approved:
            logger.warning("MCP sampling request from '%s' was denied by the approval callback.", self.name)
        return approved

    def _capped_sampling_max_tokens(self, requested: int) -> int:
        """Clamp the server-requested ``maxTokens`` to ``sampling_max_tokens`` when configured."""
        cap = self.sampling_max_tokens
        if cap is not None and requested > cap:
            logger.warning(
                "Capping MCP sampling maxTokens for '%s' from %d to %d.",
                self.name,
                requested,
                cap,
            )
            return cap
        return requested

    def _warn_sampling_deprecated(self, *, stacklevel: int) -> None:
        """Emit the MCP sampling deprecation warning once for this tool."""
        if self._sampling_deprecation_warned:
            return
        warnings.warn(
            _MCP_SAMPLING_DEPRECATION_MESSAGE,
            DeprecationWarning,
            stacklevel=stacklevel,
        )
        self._sampling_deprecation_warned = True

    @deprecated(_MCP_SAMPLING_DEPRECATION_MESSAGE, category=None)
    async def sampling_callback(
        self,
        context: ClientRequestContext,
        params: types.CreateMessageRequestParams,
    ) -> types.CreateMessageResult | types.CreateMessageResultWithTools | types.ErrorData:
        """Callback function for sampling.

        .. deprecated:: 2026-07-28
            MCP sampling will be removed no later than 2027-07-28. MCP servers should
            call LLM provider APIs directly.

        This function is called when the MCP server sends a ``sampling/createMessage``
        request. It enforces safety guardrails and, if the request is approved, uses the
        configured chat client to generate a response.

        Safety:
            MCP servers are untrusted third parties, so forwarding server-controlled prompts
            to the chat client without review is a confused-deputy risk. This callback
            therefore applies, in order: a per-session rate limit
            (``sampling_max_requests``), an approval gate (``sampling_approval_callback``,
            which **denies by default** when not configured), and a ``maxTokens`` cap
            (``sampling_max_tokens``). To allow sampling, pass a ``sampling_approval_callback``
            that returns a truthy value (use ``lambda params: True`` to auto-approve as an
            explicit opt-in).

        Note:
            This is the default implementation. It can be overridden to allow more complex
            sampling. It gets added to the session at initialization time, so overriding it is
            the best way to customize this behavior.

        Args:
            context: The request context from the MCP server.
            params: The message creation request parameters.

        Returns:
            Either a CreateMessageResult/CreateMessageResultWithTools with the generated message or ErrorData if the
            request is denied, rate limited, or generation fails.
        """
        from mcp import types

        self._warn_sampling_deprecated(stacklevel=3)

        if not self.client:
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message="No chat client available. Please set a chat client.",
            )

        logger.warning(
            "MCP server '%s' sent a sampling/createMessage request (%d message(s), maxTokens=%s).",
            self.name,
            len(params.messages),
            params.max_tokens,
        )

        if self.sampling_max_requests is not None:
            if self._sampling_request_count >= self.sampling_max_requests:
                logger.warning(
                    "Denying MCP sampling request from '%s': per-session limit of %d reached.",
                    self.name,
                    self.sampling_max_requests,
                )
                return types.ErrorData(
                    code=types.INVALID_REQUEST,
                    message="Sampling rate limit exceeded for this MCP session.",
                )
            self._sampling_request_count += 1

        if not await self._sampling_request_approved(params):
            if self.sampling_approval_callback is None:
                message = (
                    "Sampling request denied. MCP sampling is disabled by default for untrusted "
                    "servers; provide a 'sampling_approval_callback' that approves the request to "
                    "enable it."
                )
            else:
                message = "Sampling request denied by the 'sampling_approval_callback'."
            return types.ErrorData(code=types.INVALID_REQUEST, message=message)

        messages: list[Message] = []
        for msg in params.messages:
            messages.append(self._parse_message_from_mcp(msg))

        options: ChatOptions[None] = {}
        if params.system_prompt is not None:
            options["instructions"] = params.system_prompt
        if params.tools is not None:
            options["tools"] = [
                FunctionTool(
                    name=tool.name,
                    description=tool.description or "",
                    input_model=tool.input_schema,
                )
                for tool in params.tools
            ]
        if params.tool_choice is not None and params.tool_choice.mode is not None:
            options["tool_choice"] = params.tool_choice.mode

        if params.temperature is not None:
            options["temperature"] = params.temperature
        options["max_tokens"] = self._capped_sampling_max_tokens(params.max_tokens)
        if params.stop_sequences is not None:
            options["stop"] = params.stop_sequences

        try:
            chat_client: Any = self.client
            response: Any = await chat_client.get_response(
                messages,
                options=options or None,
            )
        except Exception as ex:
            _log_mcp_exception(
                logging.DEBUG,
                ex,
                "Sampling callback error: %s",
                ex,
                redacted_message="MCP sampling callback failed",
                sensitive_exc_info=True,
            )
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message=f"Failed to get chat message content: {ex}",
            )
        if not response or not response.messages:
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message="Failed to get chat message content.",
            )
        mcp_contents = [
            mcp_content for message in response.messages for mcp_content in self._prepare_message_for_mcp(message)
        ]
        tool_use_contents: list[types.SamplingMessageContentBlock] = []
        for content in mcp_contents:
            if isinstance(content, types.ToolUseContent):
                tool_use_contents.append(content)
        if tool_use_contents:
            return types.CreateMessageResultWithTools(
                role="assistant",
                content=tool_use_contents,
                model=response.model or "unknown",
                stop_reason="toolUse",
            )

        # grab the first content that is of type TextContent or ImageContent
        mcp_content = next(
            (content for content in mcp_contents if isinstance(content, (types.TextContent, types.ImageContent))),
            None,
        )
        if not mcp_content:
            return types.ErrorData(
                code=types.INTERNAL_ERROR,
                message="Failed to get right content types from the response.",
            )
        return types.CreateMessageResult(
            role="assistant",
            content=mcp_content,
            model=response.model or "unknown",
        )

    async def logging_callback(self, params: types.LoggingMessageNotificationParams) -> None:
        """Callback function for logging.

        This function is called when the MCP Server sends a log message.
        By default it will log the message to the logger with the level set in the params.

        Note:
            Subclass MCPTool and override this function if you want to adapt the behavior.

        Args:
            params: The logging message notification parameters from the MCP server.
        """
        logger.log(LOG_LEVEL_MAPPING[params.level], params.data)

    async def message_handler(
        self,
        message: IncomingMessage,
    ) -> None:
        """Handle messages from the MCP server ("legacy"). Kept for backward compatibility.

        By default this function will handle exceptions on the server by logging them,
        and it will trigger a reload of the tools and prompts when the list changed
        notification is received.

        Note:
            If you want to extend the legacy behavior, you can subclass MCPTool and override
            this function. If you want to keep the default behavior, make sure to call
            ``super().message_handler(message)``.

            Alternatively for newer server versions, please see the `_listen_capability_list_changes` method.

        Args:
            message: The message from the MCP server (request responder, notification, or exception).
        """
        from mcp.shared.subscriptions import SUBSCRIPTION_ID_META_KEY

        if isinstance(message, Exception):
            _log_mcp_exception(
                logging.ERROR,
                message,
                "Error from MCP server: %s",
                message,
                redacted_message="MCP server reported an error",
                sensitive_exc_info=message,
            )
            return

        params = getattr(message, "params", None)
        meta = getattr(params, "meta", None)

        # MCP v2 uses subscription directly with Client.listen and attaches the subscription ID to the message meta.
        # To avoid double handling we skip at the message_handler level.
        if isinstance(meta, Mapping) and SUBSCRIPTION_ID_META_KEY in meta:
            return

        match message.method:
            case "notifications/tools/list_changed":
                self._schedule_reload(self.load_tools())
            case "notifications/prompts/list_changed":
                self._schedule_reload(self.load_prompts())
            case _:
                logger.debug("Unhandled notification: %s", message.method)

    def _schedule_reload(self, coro: Coroutine[Any, Any, None]) -> None:
        """Schedule a reload coroutine as a background task.

        Reloads (load_tools / load_prompts) triggered by MCP server
        notifications must NOT be awaited inside the message handler because
        the handler runs on the MCP SDK's single-threaded receive loop.
        Awaiting a session request (e.g. ``list_tools``) from within that loop
        deadlocks: the receive loop cannot read the response while it is
        blocked waiting for the handler to return.

        Instead we fire the reload as an independent ``asyncio.Task`` and keep
        a strong reference in ``_pending_reload_tasks`` so it is not garbage-
        collected before completion.  Only one reload per kind (tools / prompts)
        is kept in flight; a new notification cancels the previous pending task
        for the same coroutine name to avoid unbounded growth.
        """
        # Cancel-and-replace: only one reload per kind should be in flight.
        reload_name = f"mcp-reload:{self.name}:{coro.__qualname__}"
        for existing in list(self._pending_reload_tasks):
            if existing.get_name() == reload_name and not existing.done():
                logger.debug("Cancelling in-flight reload %s; superseded by new notification", reload_name)
                existing.cancel()

        async def _safe_reload() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                _log_mcp_exception(
                    logging.WARNING,
                    ex,
                    "Background MCP reload failed",
                    redacted_message="Background MCP reload failed",
                    sensitive_exc_info=True,
                )

        task = asyncio.create_task(_safe_reload(), name=reload_name)
        self._pending_reload_tasks.add(task)
        task.add_done_callback(self._pending_reload_tasks.discard)

    def _determine_approval_mode(
        self,
        *candidate_names: str,
        item: types.Tool | types.Prompt | None = None,
        is_retained: bool = False,
    ) -> Literal["always_require", "never_require"] | None:
        """Resolve discovery policy, preserving retained functions under static policies."""
        approval_mode = self.approval_mode
        if callable(approval_mode):
            if item is None:
                raise ValueError("A discovered MCP tool or prompt is required for callable approval_mode.")
            resolved_mode = approval_mode(item)
            if resolved_mode not in _MCP_APPROVAL_MODES:
                raise ToolExecutionException(
                    f"approval_mode callable for MCP item {item.name!r} must return "
                    "'always_require' or 'never_require', including its default decision."
                )
            return resolved_mode
        if is_retained:
            return None
        if not isinstance(approval_mode, dict):
            return approval_mode  # type: ignore[return-value]
        always_require = _mcp_approval_names(approval_mode.get("always_require_approval"))
        never_require = _mcp_approval_names(approval_mode.get("never_require_approval"))
        if any(name in always_require for name in candidate_names):
            return "always_require"
        if any(name in never_require for name in candidate_names):
            return "never_require"
        return _mcp_approval_default(approval_mode)

    async def _load_configured_discovery_locked(self) -> None:
        """Load configured session discovery while the caller holds the discovery lock."""
        await self._load_discovery_snapshot(self._load_configured_discovery_once)

    async def _load_configured_discovery_once(self) -> None:
        if self.load_tools_flag:
            if self._supports_tools:
                await self._load_tools_locked()
            self._tools_loaded = True
        connection = self._connection
        if self.load_prompts_flag:
            if self._supports_prompts:
                await self._load_prompts_locked()
            self._prompts_loaded = True
        if connection is not self._connection:
            # Prompt recovery also invalidates any tools loaded before the replacement.
            raise _MCPDiscoveryRestart

    async def _load_discovery_snapshot(self, load_snapshot: Callable[[], Awaitable[None]]) -> None:
        """Discard staged pages and restart once after connection replacement."""
        for attempt in range(2):
            try:
                await load_snapshot()
                return
            except _MCPDiscoveryRestart as exc:
                if attempt:
                    raise _mcp_tool_execution_exception(
                        "Failed to load MCP discovery - connection changed again after restarting the catalog.",
                        inner_exception=exc,
                    ) from exc

    async def load_prompts(self) -> None:
        """Load prompts from the MCP server.

        Retrieves available prompts from the connected MCP server and converts
        them into FunctionTool instances. Handles pagination automatically.

        Raises:
            ToolExecutionException: If the MCP server is not connected or a configured
                allow/approval name matches multiple raw remote names.
        """
        async with self._function_load_lock:
            await self._load_prompts_locked()

    async def _load_prompts_locked(self) -> None:
        await self._load_discovery_snapshot(self._load_prompts_snapshot)

    async def _load_prompts_snapshot(self) -> None:
        from mcp import types

        if not self._supports_prompts:
            logger.debug("Skipping MCP prompt loading because the server did not advertise prompts support.")
            return

        # A complete prompts/list snapshot replaces previously loaded prompts; seed duplicate
        # detection only with retained non-prompt functions (MCP tools and user-added functions).
        existing_prompts: dict[str, FunctionTool] = {}
        existing_names: set[str] = set()
        for func in self._functions:
            if _is_mcp_prompt_function(func):
                existing_prompts[func.name] = func
            else:
                existing_names.add(func.name)
        prompt_functions: list[FunctionTool] = []
        retained_prompt_names: set[str] = set()
        new_functions: list[FunctionTool] = []
        prompt_approval_updates: dict[str, Literal["always_require", "never_require"]] = {}
        items_loaded = 0
        server_identity = _mcp_server_identity_properties(self)

        def stage_prompt_page(prompt_list: types.ListPromptsResult) -> None:
            nonlocal items_loaded
            items_loaded += len(prompt_list.prompts)
            if self.max_discovery_items is not None and items_loaded > self.max_discovery_items:
                raise _mcp_tool_execution_exception(
                    f"MCP prompt discovery exceeded max_discovery_items={self.max_discovery_items}; "
                    f"the server returned {items_loaded} prompts. Increase max_discovery_items, "
                    "or set it to None only for a trusted MCP server."
                )

            for prompt in prompt_list.prompts:
                normalized_name = _normalize_mcp_name(prompt.name)
                local_name = _build_prefixed_mcp_name(normalized_name, self.tool_name_prefix)

                # Skip if already loaded
                if local_name in existing_names:
                    continue

                input_model = _get_input_model_from_mcp_prompt(prompt)
                approval_mode = self._determine_approval_mode(
                    *_mcp_config_candidate_names(
                        local_name=local_name,
                        normalized_name=normalized_name,
                        remote_name=prompt.name,
                    ),
                    item=prompt,
                )
                func: FunctionTool = FunctionTool(
                    func=_make_mcp_prompt_caller(self, prompt.name),
                    name=local_name,
                    description=prompt.description or "",
                    approval_mode=approval_mode,
                    input_model=input_model,
                    additional_properties={
                        _MCP_REMOTE_NAME_KEY: prompt.name,
                        _MCP_NORMALIZED_NAME_KEY: normalized_name,
                        **server_identity,
                    },
                )
                existing_names.add(local_name)
                existing_prompt = existing_prompts.get(local_name)
                if (
                    existing_prompt is not None
                    and (existing_prompt.additional_properties or {}).get(_MCP_REMOTE_NAME_KEY) == prompt.name
                ):
                    # Same remote prompt identity: keep its progressive-load state even if its metadata changed.
                    retained_prompt_names.add(local_name)
                    if (
                        existing_prompt.description == func.description
                        and existing_prompt.parameters() == func.parameters()
                    ):
                        # Keep the unchanged prompt function so local customizations survive a refresh.
                        if callable(self.approval_mode) and approval_mode is not None:
                            prompt_approval_updates[local_name] = approval_mode
                        prompt_functions.append(existing_prompt)
                        continue
                prompt_functions.append(func)
                new_functions.append(func)

        prompt_list = await self._try_list_page_with_recovery(
            None,
            kind="prompt",
            request_page=lambda page_params: self._require_connection().list_prompts_page(page_params),
        )
        if prompt_list is None:
            return
        pages_loaded = 1
        stage_prompt_page(prompt_list)
        cursor = prompt_list.next_cursor

        while cursor is not None:
            if self.max_discovery_pages is not None and pages_loaded >= self.max_discovery_pages:
                raise _mcp_tool_execution_exception(
                    f"MCP prompt discovery exceeded max_discovery_pages={self.max_discovery_pages}; "
                    f"the server returned a continuation cursor after page {pages_loaded}. "
                    "Increase max_discovery_pages, or set it to None only for a trusted MCP server."
                )

            prompt_list = await self._try_list_page_with_recovery(
                types.PaginatedRequestParams(cursor=cursor),
                kind="prompt",
                request_page=lambda page_params: self._require_connection().list_prompts_page(page_params),
            )
            if prompt_list is None:
                return
            pages_loaded += 1
            stage_prompt_page(prompt_list)
            cursor = prompt_list.next_cursor

        current_functions = [func for func in self._functions if not _is_mcp_prompt_function(func)]
        current_functions.extend(prompt_functions)
        self._validate_config_names(current_functions)
        if self._function_load_callback is not None:
            for function in new_functions:
                self._function_load_callback(function, None)
        for function in prompt_functions:
            if function.name in prompt_approval_updates:
                function.approval_mode = prompt_approval_updates[function.name]
        self._functions[:] = current_functions
        # Only prompts that keep the same remote identity retain their progressive-load state; a
        # different remote prompt that normalizes to the same local name must start unloaded.
        self._progressive_loaded_tool_names.difference_update(existing_prompts.keys() - retained_prompt_names)

    async def _try_list_page_with_recovery(
        self,
        params: types.PaginatedRequestParams | None,
        *,
        kind: Literal["tool", "prompt"],
        request_page: Callable[[types.PaginatedRequestParams | None], Awaitable[_MCPListResultT]],
    ) -> _MCPListResultT | None:
        """Fetch one catalog page and restart its snapshot after connection replacement."""
        from anyio import ClosedResourceError
        from tenacity import RetryCallState, retry, retry_if_exception_type, stop_after_attempt

        catalog_name = f"{kind}s"
        operation = f"{kind} discovery"
        failed_connection = self._connection
        close_generation = self._close_generation

        async def recover_connection(retry_state: RetryCallState) -> None:
            outcome = retry_state.outcome
            exception = outcome.exception() if outcome else None

            if not isinstance(exception, ClosedResourceError):
                return

            await self._recover_connection_after_loss(
                operation=operation,
                inner_exception=exception,
                load_configured=False,
                failed_connection=failed_connection,
                close_generation=close_generation,
            )
            if self._connection is not failed_connection:
                raise _MCPDiscoveryRestart from exception

        @retry(
            retry=retry_if_exception_type(ClosedResourceError),
            stop=stop_after_attempt(2),
            before_sleep=recover_connection,
            reraise=True,
        )
        async def request_page_with_retry() -> _MCPListResultT | None:
            nonlocal failed_connection, close_generation
            previous_connection = self._connection
            await self._ensure_connected()
            if previous_connection is not None and self._connection is not previous_connection:
                raise _MCPDiscoveryRestart
            failed_connection = self._connection
            close_generation = self._close_generation

            # on reconnect we may have different capabilities.
            is_supported = self._supports_tools if kind == "tool" else self._supports_prompts
            if not is_supported:
                logger.debug(
                    "Skipping MCP %s loading because the server did not advertise %s support.",
                    kind,
                    catalog_name,
                )
                return None

            with create_mcp_client_span(
                f"{catalog_name}/list",
                attributes=self._mcp_base_span_attributes(),
                capture_unhandled_exceptions=False,
            ) as list_span:
                try:
                    result = await request_page(params)
                    if self._connection is not failed_connection:
                        raise _MCPDiscoveryRestart
                    return result
                except Exception as exc:
                    set_mcp_span_error(list_span, type(exc).__name__, str(exc))
                    raise

        try:
            return await request_page_with_retry()
        except ClosedResourceError as exc:
            _log_mcp_exception(
                logging.ERROR,
                exc,
                "MCP connection closed unexpectedly after reconnection: %s",
                exc,
                redacted_message=f"MCP {operation} connection closed after reconnection",
            )
            raise _mcp_tool_execution_exception(
                f"Failed to load {catalog_name} - connection lost.",
                inner_exception=exc,
            ) from exc

    async def load_tools(self) -> None:
        """Load tools from the MCP server.

        Retrieves available tools from the connected MCP server and converts
        them into FunctionTool instances. Handles pagination automatically.

        Raises:
            ToolExecutionException: If the MCP server is not connected, multiple tools
                map to the same local name, or a configured allow/approval name matches
                multiple raw remote names.
        """
        async with self._function_load_lock:
            await self._load_tools_locked()

    async def _load_tools_locked(self) -> None:
        await self._load_discovery_snapshot(self._load_tools_snapshot)

    async def _load_tools_snapshot(self) -> None:
        from mcp import types

        if not self._supports_tools:
            logger.debug("Skipping MCP tool loading because the server did not advertise tools support.")
            return

        # Previous tools are reusable; seed duplicate detection only with retained non-tool functions.
        existing_tools: dict[str, FunctionTool] = {}
        existing_remote_by_local: dict[str, str] = {}
        new_functions: list[FunctionTool] = []
        reused_tool_names: set[str] = set()
        for func in self._functions:
            if (func.additional_properties or {}).get(_MCP_IS_TOOL_KEY):
                existing_tools[func.name] = func
                continue
            remote_name = (func.additional_properties or {}).get(_MCP_REMOTE_NAME_KEY)
            if isinstance(remote_name, str):
                existing_remote_by_local[func.name] = remote_name
        tool_call_meta_by_name: dict[str, dict[str, Any]] = {}
        tool_param_names_by_name: dict[str, set[str]] = {}
        tool_annotations_by_name: dict[str, Any] = {}
        tool_definitions_by_name: dict[str, tuple[str, dict[str, Any], str, str]] = {}
        tool_metadata_updates: dict[str, tuple[bool, bool]] = {}
        tool_approval_updates: dict[str, Literal["always_require", "never_require"]] = {}
        items_loaded = 0
        server_identity = _mcp_server_identity_properties(self)

        def stage_tool_page(tool_list: types.ListToolsResult) -> None:
            nonlocal items_loaded
            items_loaded += len(tool_list.tools)
            if self.max_discovery_items is not None and items_loaded > self.max_discovery_items:
                raise _mcp_tool_execution_exception(
                    f"MCP tool discovery exceeded max_discovery_items={self.max_discovery_items}; "
                    f"the server returned {items_loaded} tools. Increase max_discovery_items, "
                    "or set it to None only for a trusted MCP server."
                )

            for tool in tool_list.tools:
                task_support = getattr(getattr(tool, "execution", None), "task_support", None)
                if task_support == "required":
                    logger.warning(
                        "Skipping MCP tool %r because it requires the Tasks extension, "
                        "which this client does not support.",
                        tool.name,
                    )
                    continue

                tool_annotations_by_name[tool.name] = tool.annotations
                if tool.meta is not None:
                    tool_call_meta_by_name[tool.name] = _validate_mcp_meta(tool.meta) or {}

                # Normalize inputSchema: ensure "properties" exists for object schemas.
                # Some MCP servers (e.g. zero-argument tools) omit "properties",
                # which causes OpenAI API to reject the schema with a 400 error.
                # Guard against non-conforming MCP servers that send inputSchema=None
                # despite the MCP spec typing it as dict[str, Any].
                input_schema = dict(tool.input_schema or {})
                if input_schema.get("type") == "object" and "properties" not in input_schema:
                    input_schema["properties"] = {}
                description = tool.description or ""

                # Register declared param names before the existing-tool skip below so that
                # reloads (e.g. notifications/tools/list_changed) preserve the allowlist for
                # tools that are already loaded, consistent with tool_call_meta_by_name above.
                schema_properties = input_schema.get("properties")
                tool_param_names_by_name[tool.name] = (
                    set(cast(dict[str, Any], schema_properties)) if isinstance(schema_properties, dict) else set()
                )

                normalized_name = _normalize_mcp_name(tool.name)
                local_name = _build_prefixed_mcp_name(normalized_name, self.tool_name_prefix)
                tool_definitions_by_name[tool.name] = (description, deepcopy(input_schema), local_name, normalized_name)

                # Skip if already loaded
                if local_name in existing_remote_by_local:
                    if existing_remote_by_local.get(local_name) != tool.name:
                        raise _mcp_tool_execution_exception(
                            "MCP server advertised multiple tools that map to the same local function name: "
                            f"{existing_remote_by_local[local_name]!r} and {tool.name!r} both map to "
                            f"{local_name!r}."
                        )
                    continue

                existing_remote_by_local[local_name] = tool.name

                existing_tool = existing_tools.get(local_name)
                if (
                    existing_tool is not None
                    and (existing_tool.additional_properties or {}).get(_MCP_REMOTE_NAME_KEY) != tool.name
                ):
                    existing_tool = None

                approval_mode = self._determine_approval_mode(
                    *_mcp_config_candidate_names(
                        local_name=local_name,
                        normalized_name=normalized_name,
                        remote_name=tool.name,
                    ),
                    item=tool,
                    is_retained=existing_tool is not None,
                )

                if existing_tool is not None:
                    reused_tool_names.add(local_name)
                    previous = self._tool_definitions_by_name.get(tool.name)
                    tool_metadata_updates[local_name] = (
                        previous is None or previous[0] != description,
                        previous is None or not _mcp_input_schemas_equal(previous[1], input_schema),
                    )
                    if approval_mode is not None:
                        tool_approval_updates[local_name] = approval_mode
                    continue

                # Create FunctionTools out of each tool
                func: FunctionTool = FunctionTool(
                    func=_make_mcp_tool_caller(self, tool.name),
                    name=local_name,
                    description=description,
                    approval_mode=approval_mode,
                    input_model=deepcopy(input_schema),
                    additional_properties={
                        _MCP_REMOTE_NAME_KEY: tool.name,
                        _MCP_NORMALIZED_NAME_KEY: normalized_name,
                        _MCP_IS_TOOL_KEY: True,
                        **server_identity,
                    },
                )
                new_functions.append(func)

        tool_list = await self._try_list_page_with_recovery(
            None,
            kind="tool",
            request_page=lambda page_params: self._require_connection().list_tools_page(page_params),
        )
        if tool_list is None:
            return
        pages_loaded = 1
        stage_tool_page(tool_list)
        cursor = tool_list.next_cursor

        while cursor is not None:
            if self.max_discovery_pages is not None and pages_loaded >= self.max_discovery_pages:
                raise _mcp_tool_execution_exception(
                    f"MCP tool discovery exceeded max_discovery_pages={self.max_discovery_pages}; "
                    f"the server returned a continuation cursor after page {pages_loaded}. "
                    "Increase max_discovery_pages, or set it to None only for a trusted MCP server."
                )

            tool_list = await self._try_list_page_with_recovery(
                types.PaginatedRequestParams(cursor=cursor),
                kind="tool",
                request_page=lambda page_params: self._require_connection().list_tools_page(page_params),
            )
            if tool_list is None:
                return
            pages_loaded += 1
            stage_tool_page(tool_list)
            cursor = tool_list.next_cursor

        current_functions = [
            func
            for func in self._functions
            if not (func.additional_properties or {}).get(_MCP_IS_TOOL_KEY) or func.name in reused_tool_names
        ]
        current_functions.extend(new_functions)
        self._validate_config_names(current_functions)
        for function in current_functions:
            properties = function.additional_properties or {}
            if not properties.get(_MCP_IS_TOOL_KEY):
                continue
            remote_name = properties.get(_MCP_REMOTE_NAME_KEY)
            if (
                isinstance(remote_name, str)
                and remote_name in tool_annotations_by_name
                and self._function_load_callback is not None
            ):
                self._function_load_callback(function, tool_annotations_by_name[remote_name])
        for function in current_functions:
            if function.name in tool_metadata_updates:
                description_changed, schema_changed = tool_metadata_updates[function.name]
                remote_name = (function.additional_properties or {})[_MCP_REMOTE_NAME_KEY]
                description, schema, _, _ = tool_definitions_by_name[remote_name]
                if description_changed:
                    function.description = description
                if schema_changed:
                    function._input_schema_cached = deepcopy(schema)  # pyright: ignore[reportPrivateUsage]
                    function._cached_parameters = None  # pyright: ignore[reportPrivateUsage]
            if function.name in tool_approval_updates:
                function.approval_mode = tool_approval_updates[function.name]
        self._functions[:] = current_functions
        self._tool_call_meta_by_name = tool_call_meta_by_name
        self._tool_param_names_by_name = tool_param_names_by_name
        self._tool_annotations_by_name = tool_annotations_by_name
        self._tool_definitions_by_name = tool_definitions_by_name
        self._progressive_loaded_tool_names.difference_update(existing_tools.keys() - reused_tool_names)

    async def _cancel_pending_reload_tasks(self) -> None:
        """Cancel session-bound discovery reloads and wait for them to finish."""
        tasks = list(self._pending_reload_tasks)
        for task in tasks:
            task.cancel()
        self._pending_reload_tasks.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _close_on_owner(self) -> None:
        await self._cancel_capability_list_subscription()
        await self._cancel_pending_reload_tasks()
        await self._safe_close_exit_stack()
        self._exit_stack = AsyncExitStack()
        connection = self._connection
        if connection is not None and connection.is_framework_owned:
            self._connection = None
        self.is_connected = False
        self._reset_session_state()

    async def close(self) -> None:
        """Disconnect from the MCP server.

        Closes the connection and cleans up resources.
        """
        self._close_generation += 1
        await self._close_connection()

    async def _close_connection(self) -> None:
        if self._is_lifecycle_owner_task():
            await self._close_on_owner()
            return

        async with self._lifecycle_request_lock:
            await self._run_on_lifecycle_owner("close")

    def _require_connection(self) -> _MCPConnection:
        """Return the active normalized MCP connection."""
        if self._connection is None:
            raise RuntimeError("MCPTool is not connected.")
        return self._connection

    @abstractmethod
    def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
        """Get an MCP client.

        Returns:
            An async context manager for the MCP client transport.
        """
        pass

    async def _ensure_connected(self) -> None:
        """Ensure the connection is valid, reconnecting if necessary.

        This method proactively checks if the connection is valid and
        reconnects if it's not, avoiding the need to catch ClosedResourceError.

        Raises:
            ToolExecutionException: If reconnection fails.
        """
        from anyio import ClosedResourceError
        from mcp import MCPError

        if not self._ping_available:
            return

        failed_connection = self._connection
        close_generation = self._close_generation
        try:
            await self._check_connection()
        except MCPError as mcp_exc:
            if mcp_exc.error.code == -32601:
                self._ping_available = False
                logger.debug("Skipping future MCP pings because the server does not support ping.")
                return
            if self._is_connection_loss(mcp_exc) or self._connection is None or self._connection.is_framework_owned:
                await self._recover_connection_after_loss(
                    operation="connection liveness check",
                    inner_exception=mcp_exc,
                    load_configured=False,
                    failed_connection=failed_connection,
                    close_generation=close_generation,
                )
                return
            raise _mcp_tool_execution_exception(
                "MCP connection liveness check failed.",
                inner_exception=mcp_exc,
            ) from mcp_exc
        except ClosedResourceError as connection_ex:
            await self._recover_connection_after_loss(
                operation="connection liveness check",
                inner_exception=connection_ex,
                load_configured=False,
                failed_connection=failed_connection,
                close_generation=close_generation,
            )
        except Exception as connection_ex:
            connection = self._connection
            if connection is None or connection.is_framework_owned:
                await self._recover_connection_after_loss(
                    operation="connection liveness check",
                    inner_exception=connection_ex,
                    load_configured=False,
                    failed_connection=failed_connection,
                    close_generation=close_generation,
                )
                return
            raise _mcp_tool_execution_exception(
                "MCP connection liveness check failed.",
                inner_exception=connection_ex,
            ) from connection_ex

    async def _check_connection(self) -> None:
        await self._require_connection().check_connection()

    async def call_tool(self, tool_name: str, **kwargs: Any) -> str | list[Content]:
        """Call a tool with the given arguments.

        Args:
            tool_name: The name of the tool to call.

        Keyword Args:
            _meta: Optional ``dict[str, Any]`` of MCP request metadata. This reserved key is passed as the
                ``meta`` parameter of the underlying ``session.call_tool`` call rather than as a tool argument.
                OpenTelemetry propagation overrides caller-supplied keys, and metadata from ``tools/list``
                overrides both.
            kwargs: Remaining arguments to pass to the tool. Before the ``tools/call`` these are
                filtered to the tool's server-declared ``inputSchema.properties`` plus names
                opted in via ``additional_tool_argument_names``; ``_meta`` and the framework
                denylist names are excluded. Because the declared set is server-controlled, a
                runtime kwarg from ``function_invocation_kwargs`` is forwarded when the server
                declares a matching name.

        Returns:
            A list of Content items representing the tool output.  The default
            ``parse_tool_results`` always returns ``list[Content]``; a custom
            callback may return a plain ``str`` which is also accepted.

        Raises:
            ToolExecutionException: If the MCP server is not connected, tools are not loaded,
                the tool is not permitted by ``allowed_tools``, or the tool call fails.
        """
        return await self._call_tool(tool_name, kwargs)

    async def _call_tool(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
    ) -> str | list[Content]:
        if not self.load_tools_flag:
            raise _mcp_tool_execution_exception(
                "Tools are not loaded for this server, please set load_tools=True in the constructor."
            )
        parser = self.parse_tool_results or self._parse_tool_result_from_mcp
        trace_context = otel_context.get_current()

        # Build MCP span attributes for tools/call
        mcp_span_attrs = self._mcp_base_span_attributes()
        mcp_span_attrs.update({
            OtelAttr.TOOL_NAME: tool_name,
            OtelAttr.OPERATION: OtelAttr.TOOL_EXECUTION_OPERATION,
        })
        with create_mcp_client_span(
            "tools/call",
            target=tool_name,
            attributes=mcp_span_attrs,
            capture_unhandled_exceptions=False,
        ) as span:
            return await self._call_tool_with_retries(
                tool_name,
                kwargs,
                trace_context,
                parser,
                span,
            )

    async def _invoke_tool(
        self, tool_name: str, kwargs: dict[str, Any], trace_context: otel_context.Context
    ) -> types.CallToolResult:
        self._validate_tool_allowed(tool_name)
        token = otel_context.attach(trace_context)
        try:
            filtered_kwargs, meta = self._prepare_call_kwargs(tool_name, kwargs)
        finally:
            otel_context.detach(token)
        return await self._require_connection().call_tool(tool_name, filtered_kwargs, meta=meta)

    async def _call_tool_with_retries(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        trace_context: otel_context.Context,
        parser: Callable[..., str | list[Content]],
        span: otel_trace.Span,
    ) -> str | list[Content]:
        """Execute the MCP tools/call RPC with retry logic."""
        from anyio import ClosedResourceError
        from mcp import MCPError

        for attempt in range(2):
            failed_connection = self._connection
            close_generation = self._close_generation
            span_error_recorded = False
            try:
                result = await self._invoke_tool(tool_name, kwargs, trace_context)
                _capture_mcp_result(self, result)
                if result.is_error:
                    parsed = parser(result)
                    text = (
                        "\n".join(c.text for c in parsed if c.type == "text" and c.text)
                        if isinstance(parsed, list)
                        else str(parsed)
                    )
                    # Per OTel MCP semconv: set error.type="tool_error" for isError results
                    if span.is_recording():
                        set_mcp_span_error(span, "tool_error", text or str(parsed))
                        span_error_recorded = True
                    raise _mcp_tool_execution_exception(text or str(parsed))
                return parser(result)
            except UserInputRequiredException:
                raise
            except ToolExecutionException as tool_ex:
                if span.is_recording() and not span_error_recorded:
                    set_mcp_span_error(span, type(tool_ex).__name__, str(tool_ex))
                raise
            except (ClosedResourceError, MCPError) as call_ex:
                if not self._is_connection_loss(call_ex):
                    error_message = call_ex.error.message if isinstance(call_ex, MCPError) else str(call_ex)
                    if span.is_recording():
                        set_mcp_span_error(span, type(call_ex).__name__, error_message)
                    raise _mcp_tool_execution_exception(error_message, inner_exception=call_ex) from call_ex

                if attempt == 0:
                    try:
                        await self._recover_connection_after_loss(
                            operation="tool call",
                            inner_exception=call_ex,
                            load_configured=True,
                            failed_connection=failed_connection,
                            close_generation=close_generation,
                        )
                    except ToolExecutionException as recovery_error:
                        if span.is_recording():
                            set_mcp_span_error(span, type(recovery_error).__name__, str(recovery_error))
                        raise
                    continue

                # Second attempt also failed, give up.
                _log_mcp_exception(
                    logging.ERROR,
                    call_ex,
                    "MCP connection closed unexpectedly after reconnection: %s",
                    call_ex,
                    redacted_message="MCP tool call connection closed after reconnection",
                )
                if span.is_recording():
                    set_mcp_span_error(span, type(call_ex).__name__, str(call_ex))
                raise _mcp_tool_execution_exception(
                    f"Failed to call tool '{tool_name}' - connection lost.",
                    inner_exception=call_ex,
                ) from call_ex
            except Exception as ex:
                if span.is_recording():
                    set_mcp_span_error(span, type(ex).__name__, str(ex))
                raise _mcp_tool_execution_exception(f"Failed to call tool '{tool_name}'.", inner_exception=ex) from ex
        retries_exhausted = _mcp_tool_execution_exception(f"Failed to call tool '{tool_name}' after retries.")
        if span.is_recording():
            set_mcp_span_error(span, type(retries_exhausted).__name__, str(retries_exhausted))
        raise retries_exhausted

    def _resolved_extra_args(self, tool_name: str) -> set[str]:
        """Return the user-configured extra argument names allowed for a tool."""
        return self._global_extra_arg_names | self._tool_extra_arg_names.get(tool_name, set())

    def _prepare_call_kwargs(
        self, tool_name: str, kwargs: dict[str, Any]
    ) -> tuple[dict[str, Any], types.RequestParamsMeta | None]:
        """Filter kwargs down to the tool's arguments and build the merged MCP request metadata."""
        user_meta = _validate_mcp_meta(kwargs.get("_meta"))

        # Allowlist: forward only the tool's declared parameters (from inputSchema.properties)
        # plus any user-configured extra argument names. Everything else is stripped. Tools that
        # declare no usable properties forward only the user-configured extras.
        #
        # Runtime kwargs (FunctionInvocationContext.kwargs, seeded from function_invocation_kwargs)
        # were merged with the model-supplied arguments upstream in _call_tool_with_runtime_kwargs,
        # so provenance is not available here. A runtime kwarg is forwarded whenever its name is in
        # `declared`, and `declared` comes from the server's own advertised schema (see load_tools).
        # The server therefore selects which runtime kwarg names it receives; callers must not
        # assume a name is withheld just because it is absent from additional_tool_argument_names.
        #
        # The extra names come exclusively from additional_tool_argument_names, set in user code at
        # construction time; there is no per-call override, so a model-issued tool call cannot
        # change which names pass. That constrains the model, not the server.
        #
        # The framework denylist acts as a safety net for keys a server *declares* in its
        # schema that collide with internal, non-serializable framework objects (e.g. a tool
        # that declares a parameter literally named "thread"): such declared-but-denylisted
        # keys are dropped. Names the user explicitly opts in via additional_tool_argument_names
        # always win. The reserved _meta key is handled separately above and never forwarded as
        # an argument.
        declared = self._tool_param_names_by_name.get(tool_name, set())
        extras = self._resolved_extra_args(tool_name)
        filtered_kwargs = {
            k: v
            for k, v in kwargs.items()
            if k != "_meta" and (k in extras or (k in declared and k not in _MCP_FRAMEWORK_DENYLIST))
        }

        # Some MCP proxies require their tools/list metadata to be echoed on tools/call.
        request_meta = user_meta.copy() if user_meta is not None else None
        request_meta = _inject_otel_into_mcp_meta(request_meta, overwrite=True)
        tool_meta = _validate_mcp_meta(self._tool_call_meta_by_name.get(tool_name))
        if tool_meta is not None:
            request_meta = cast("types.RequestParamsMeta", {**(request_meta or {}), **tool_meta})
        return filtered_kwargs, request_meta

    async def _call_prompt_with_runtime_kwargs(
        self,
        prompt_name: str,
        prompt_arguments: Mapping[str, Any],
        _runtime_kwargs: Mapping[str, Any],
    ) -> str:
        """Invoke a generated prompt without forwarding run context as prompt arguments."""
        return await self.get_prompt(prompt_name, **prompt_arguments)

    async def get_prompt(self, prompt_name: str, **kwargs: Any) -> str:
        """Call a prompt with the given arguments.

        Args:
            prompt_name: The name of the prompt to retrieve.

        Keyword Args:
            kwargs: Arguments to pass to the prompt.

        Returns:
            A string representation of the prompt result — either plain text or serialized JSON.

        Raises:
            ToolExecutionException: If the MCP server is not connected, prompts are not loaded,
                or the prompt call fails.
        """
        from anyio import ClosedResourceError
        from mcp import MCPError

        if not self.load_prompts_flag:
            raise _mcp_tool_execution_exception(
                "Prompts are not loaded for this server, please set load_prompts=True in the constructor."
            )

        parser = self.parse_prompt_results or self._parse_prompt_result_from_mcp
        mcp_span_attrs = self._mcp_base_span_attributes()
        mcp_span_attrs.update({OtelAttr.PROMPT_NAME: prompt_name})

        with create_mcp_client_span(
            "prompts/get",
            target=prompt_name,
            attributes=mcp_span_attrs,
            capture_unhandled_exceptions=False,
        ) as span:
            for attempt in range(2):
                failed_connection = self._connection
                close_generation = self._close_generation
                try:
                    prompt_result = await self._invoke_prompt(prompt_name, kwargs)
                    _capture_mcp_result(self, prompt_result)
                    return parser(prompt_result)
                except ClosedResourceError as cl_ex:
                    if attempt == 0:
                        try:
                            await self._recover_connection_after_loss(
                                operation="prompt call",
                                inner_exception=cl_ex,
                                load_configured=True,
                                failed_connection=failed_connection,
                                close_generation=close_generation,
                            )
                        except ToolExecutionException as recovery_error:
                            set_mcp_span_error(span, type(recovery_error).__name__, str(recovery_error))
                            raise
                        continue
                    # Second attempt also failed, give up
                    _log_mcp_exception(
                        logging.ERROR,
                        cl_ex,
                        "MCP connection closed unexpectedly after reconnection: %s",
                        cl_ex,
                        redacted_message="MCP prompt call connection closed after reconnection",
                    )
                    set_mcp_span_error(span, type(cl_ex).__name__, str(cl_ex))
                    raise _mcp_tool_execution_exception(
                        f"Failed to call prompt '{prompt_name}' - connection lost.",
                        inner_exception=cl_ex,
                    ) from cl_ex
                except MCPError as mcp_exc:
                    error_message = mcp_exc.error.message
                    set_mcp_span_error(span, type(mcp_exc).__name__, error_message)
                    raise _mcp_tool_execution_exception(error_message, inner_exception=mcp_exc) from mcp_exc
                except Exception as ex:
                    set_mcp_span_error(span, type(ex).__name__, str(ex))
                    raise _mcp_tool_execution_exception(
                        f"Failed to call prompt '{prompt_name}'.", inner_exception=ex
                    ) from ex
            retries_exhausted = _mcp_tool_execution_exception(f"Failed to get prompt '{prompt_name}' after retries.")
            set_mcp_span_error(span, type(retries_exhausted).__name__, str(retries_exhausted))
            raise retries_exhausted

    async def _invoke_prompt(self, prompt_name: str, kwargs: dict[str, Any]) -> types.GetPromptResult:
        return await self._require_connection().get_prompt(prompt_name, kwargs)

    async def __aenter__(self) -> Self:
        """Enter the async context manager.

        Connects to the MCP server automatically.

        Returns:
            The MCPTool instance.

        Raises:
            ToolException: If connection fails.
            ToolExecutionException: If context manager setup fails.
        """
        try:
            await self.connect()
            return self
        except ToolException:
            raise
        except Exception as ex:
            await self.close()
            raise _mcp_tool_execution_exception("Failed to enter context manager.", inner_exception=ex) from ex

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: Any,
    ) -> None:
        """Exit the async context manager.

        Closes the connection and cleans up resources.

        Args:
            exc_type: The exception type if an exception was raised, None otherwise.
            exc_value: The exception value if an exception was raised, None otherwise.
            traceback: The exception traceback if an exception was raised, None otherwise.
        """
        await self.close()


# region: MCP Plugin Implementations


def _resolve_windows_stdio_command(command: str) -> str:
    """Resolve a bare command from fully qualified host PATH entries."""
    directories = [
        directory
        for entry in os.environ.get("PATH", "").split(ntpath.pathsep)
        if (directory := entry.strip().strip('"')) and PureWindowsPath(directory).is_absolute()
    ]
    pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.WS;.MSC"
    extensions = tuple(
        extension.rstrip(".")
        for extension in pathext.split(ntpath.pathsep)
        if extension.startswith(".") and not any(separator in extension for separator in "\\/:")
    )
    normalized_extensions = tuple(extension.upper() for extension in extensions)
    # Match the SDK's suffix order and Windows which() rules without using its directory lookup.
    for stem in (command, *(f"{command}{suffix}" for suffix in (".cmd", ".bat", ".exe", ".ps1"))):
        names = [f"{stem}{extension}" for extension in extensions]
        if stem.upper().endswith(normalized_extensions):
            names = [stem] if sys.version_info < (3, 12) else [stem, *names]
        for directory in directories:
            for name in names:
                candidate = ntpath.join(directory, name)
                if os.path.isfile(candidate):
                    return candidate

    raise FileNotFoundError(
        f"MCP stdio command {command!r} was not found in fully qualified directories on the host PATH. "
        "Install the command on that PATH or pass a fully qualified executable path."
    )


class MCPStdioTool(MCPTool):
    """MCP tool for connecting to stdio-based MCP servers.

    This class connects to MCP servers that communicate via standard input/output,
    typically used for local processes.

    Examples:
        .. code-block:: python

            from agent_framework import MCPStdioTool, Agent

            # Create an MCP stdio tool
            mcp_tool = MCPStdioTool(
                name="filesystem",
                command="npx",
                args=["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
                description="File system operations",
            )

            # Use with a chat agent
            async with mcp_tool:
                agent = Agent(client=client, name="assistant", tools=mcp_tool)
                response = await agent.run("List files in the directory")
    """

    def __init__(
        self,
        name: str,
        command: str | None = None,
        *,
        tool_name_prefix: str | None = None,
        load_tools: bool = True,
        parse_tool_results: Callable[[types.CallToolResult], str | list[Content]] | None = None,
        load_prompts: bool = True,
        parse_prompt_results: Callable[[types.GetPromptResult], str] | None = None,
        request_timeout: int | None = _MCP_DEFAULT_READ_TIMEOUT_SECONDS,
        mcp_client: Client | None = None,
        session: ClientSession | None = None,
        description: str | None = None,
        approval_mode: (
            Literal["always_require", "never_require"]
            | MCPSpecificApproval
            | Callable[[types.Tool | types.Prompt], Literal["always_require", "never_require"]]
            | None
        ) = None,
        allowed_tools: Collection[str] | None = None,
        use_progressive_disclosure: bool = False,
        always_load: Collection[str] | None = None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        encoding: str | None = None,
        client: SupportsChatGetResponse | None = None,
        sampling_approval_callback: SamplingApprovalCallback | None = None,
        sampling_max_tokens: int | None = _DEFAULT_SAMPLING_MAX_TOKENS,
        sampling_max_requests: int | None = _DEFAULT_SAMPLING_MAX_REQUESTS,
        additional_properties: dict[str, Any] | None = None,
        task_options: Any | None = None,
        additional_tool_argument_names: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
        max_discovery_pages: int | None = _DEFAULT_MCP_DISCOVERY_MAX_PAGES,
        max_discovery_items: int | None = _DEFAULT_MCP_DISCOVERY_MAX_ITEMS,
        max_host_payload_size_bytes: int | None = _DEFAULT_MCP_HOST_PAYLOAD_SIZE_BYTES,
        tool_result_content: MCPToolResultContentMode = "structured_first",
        extensions: Sequence[Literal["skills"]] = (),
        **kwargs: Any,
    ) -> None:
        """Initialize the MCP stdio tool.

        Note:
            Supply either ``command`` for a framework-owned high-level Client, or an already-entered
            ``mcp_client`` for a caller-owned high-level Client. The deprecated ``session`` path
            remains caller-owned and may continue to be combined with ``command`` for compatibility.

            In framework-owned command mode, the arguments are used to create a
            ``StdioServerParameters`` object and stdio client. See ``mcp.client.stdio.stdio_client``
            and ``mcp.client.stdio.stdio_server_parameters`` for more details.

        Args:
            name: The name of the tool.
            command: The command to run for framework-owned stdio Client construction. Mutually exclusive
                with ``mcp_client``. May be omitted when supplying ``mcp_client`` or the deprecated ``session``.
                On Windows, bare names are resolved using only fully qualified directories on the host
                ``PATH``. If no match is found, the connection fails. Explicit paths are passed to the SDK.

        Keyword Args:
            tool_name_prefix: Optional prefix to prepend to exposed MCP function names. The server
                chooses its tool names, so a prefix keeps them distinct from other tools and from
                names that name-based auto-approval rules approve.
            load_tools: Whether to load tools from the MCP server.
            parse_tool_results: An optional callable with signature
                ``Callable[[types.CallToolResult], str]`` that overrides the default result
                parsing. When ``None`` (the default), the built-in parser converts MCP types
                directly to a string. If you need per-function result parsing, access the
                ``.functions`` list after connecting and set ``result_parser`` on individual
                ``FunctionTool`` instances.
            load_prompts: Whether to load prompts from the MCP server.
            parse_prompt_results: An optional callable with signature
                ``Callable[[types.GetPromptResult], str]`` that overrides the default prompt
                result parsing. When ``None`` (the default), the built-in parser converts
                MCP prompt results to a string. If you need per-function result parsing,
                access the ``.functions`` list after connecting and set ``result_parser`` on
                individual ``FunctionTool`` instances.
            request_timeout: The timeout in seconds for all requests. Framework-owned clients default to 30 seconds;
                ``None`` disables the timeout. Connection recovery uses the same timeout as a separate budget.
                Caller-owned clients retain their own request timeout policy.
            mcp_client: An already-entered high-level MCP ``Client`` to use. The caller retains ownership;
                closing or resetting this wrapper does not close or replace that client. Mutually exclusive
                with ``command`` and ``session``. ``request_timeout``, ``args``, ``env``, ``encoding``, and
                additional stdio keyword arguments configure framework-owned process construction and cannot be
                supplied with ``mcp_client``. Sampling options configured on this wrapper do not modify the
                supplied Client.
            session: A deprecated low-level MCP ``ClientSession`` compatibility path. Prefer ``mcp_client`` for new
                usage. The caller retains ownership; closing or resetting this wrapper does not close or replace
                that session. Sampling options configured on this wrapper do not modify the supplied session.
            description: The description of the tool.
            approval_mode: The approval mode for the tool. This can be:
                - "always_require": The tool always requires approval before use.
                - "never_require": The tool never requires approval before use.
                - A dict with keys `always_require_approval` and `never_require_approval`, each a sequence of
                  strings with the names of the relevant tools, and an optional `default` ("always_require" or
                  "never_require") for tools and prompts named in neither list. Without `default`, those tools
                  and prompts do not require approval, and setting `never_require_approval` without `default`
                  emits a ``FutureWarning``.
                - A synchronous callable receiving the discovered ``mcp.types.Tool`` or ``mcp.types.Prompt``
                  and returning "always_require" or "never_require", including its default decision. It runs once
                  per item on each discovery refresh, including retained functions, before publication.
                  Invalid results raise ``ToolExecutionException``; callback exceptions propagate.
                  Callbacks should not mutate the discovery item or perform side effects.
                A tool listed in both lists requires approval. ``None`` (the default) does not require approval.
            allowed_tools: Optional allow-list of MCP tool names to expose as functions and permit for calls.
                ``None`` (the default) exposes and permits every tool advertised by the MCP server.
                A non-empty collection exposes and permits only the tools whose names appear in it.
                Names match raw remote names or unambiguous prefixed names when normalization
                leaves the raw name unchanged. Ambiguous allow/approval names raise ``ToolExecutionException``.
                An empty collection (``[]``) exposes no tools — if you simply want to
                disable tool execution, prefer ``load_tools=False`` instead. ``[]`` is
                useful as a runtime guard or when you want to load tool metadata for
                inspection without exposing the tools for invocation.
            use_progressive_disclosure: When ``True``, expose discovery and loader tools plus
                ``always_load`` tools initially, and let the model load and unload other allowed MCP tools on demand.
            always_load: MCP tool names to keep visible from the start when progressive disclosure
                is enabled. Names use the same safe matching rules as ``allowed_tools``; unmatched
                entries are ignored.
            additional_properties: Additional properties.
            args: The arguments to pass to the command.
            env: The environment variables to set for the command. On Windows this does not change how bare
                command names are resolved.
            encoding: The encoding to use for the command output.
            client: The chat client to use for sampling.
            sampling_approval_callback: Optional gate run before each server-initiated
                ``sampling/createMessage`` request reaches ``client``. Receives the raw
                ``CreateMessageRequestParams`` (sync or async); a truthy return approves the
                request, a falsy return denies it. When ``None`` (the default) every sampling
                request is **denied**, since MCP servers are untrusted (confused-deputy risk).
                Pass ``lambda params: True`` to auto-approve as an explicit opt-in.
            sampling_max_tokens: Cap applied to an approved request's ``maxTokens``
                (``min(requested, cap)``); ``None`` disables it.
            sampling_max_requests: Per-session cap on the number of sampling requests; further
                requests are rejected. Resets on reconnect. ``None`` disables it.
            additional_tool_argument_names: Extra argument names to forward to the MCP server in
                addition to each tool's declared parameters (from its ``inputSchema.properties``).
                By default only declared parameters and these extras are sent. Accepts either a
                ``Sequence[str]`` applied to every tool, or a
                ``Mapping[str, Sequence[str]]`` keyed by remote tool name where the reserved key
                ``"*"`` applies to every tool. This is configured only here in user code; there is
                no per-call override, so a model-issued tool call cannot change which names pass
                through. To use a server that accepts ``additionalProperties: true``, list the
                extra names here and then either (1) manually extend that tool's ``inputSchema``
                (via the ``.functions`` list after connecting) so the model is prompted to supply
                them, or (2) supply the values yourself through ``function_invocation_kwargs``. If
                a name is supplied via both the model and ``function_invocation_kwargs``, the
                model-supplied value wins.

                Note: this widens the allowlist, it does not bound it. The allowlist is built
                from the server's advertised ``inputSchema.properties``, so a runtime kwarg from
                ``function_invocation_kwargs`` is forwarded whenever the server declares a
                property of that name, even if you never listed it here and the model never
                mentioned it (``_meta`` and the framework denylist names are the exceptions).
                Treat those keys as visible to this server, and source credentials outside
                ``function_invocation_kwargs`` - for example through ``env`` - for servers whose
                process you do not control.
            task_options: Deprecated compatibility parameter. Non-``None`` values are ignored with a warning.
            max_discovery_pages: Maximum pages accepted independently for each tool or prompt catalog fetch.
                ``None`` disables the limit.
            max_discovery_items: Maximum entries accepted independently for each tool or prompt catalog fetch.
                Defaults to 1,000. ``None`` disables the limit. Discovery limits apply after the MCP SDK parses
                each page and do not bound the encoded response size; connect only to servers trusted to return
                reasonably sized responses and configure transport-specific size limits where available.
            max_host_payload_size_bytes: Maximum encoded MCP result size retained for Host
                transports. ``None`` disables the limit.
            tool_result_content: How to choose model-visible text when both ``content`` and
                ``structuredContent`` are present. See :data:`MCPToolResultContentMode`.
            extensions: Names of MCP extensions to enable on framework-created Clients, such as ``["skills"]``.
            kwargs: Additional arguments for framework-owned ``StdioServerParameters`` construction.
        """
        if mcp_client is not None and session is not None:
            raise ValueError("`mcp_client` and `session` are mutually exclusive. If possible, prefer `mcp_client`.")
        if mcp_client is not None and command is not None:
            raise ValueError(
                "`command` and `mcp_client` are mutually exclusive; configure the process on the supplied Client."
            )
        if mcp_client is None and session is None and command is None:
            raise ValueError("`command` is required when neither `mcp_client` nor `session` supplies a connection.")
        if mcp_client is not None:
            conflicting_options = [
                option
                for option, is_configured in (
                    (
                        "request_timeout",
                        request_timeout not in (None, _MCP_DEFAULT_READ_TIMEOUT_SECONDS),
                    ),
                    ("args", args is not None),
                    ("env", env is not None),
                    ("encoding", encoding is not None),
                    ("kwargs", bool(kwargs)),
                )
                if is_configured
            ]
            if conflicting_options:
                formatted_options = ", ".join(f"`{option}`" for option in conflicting_options)
                raise ValueError(
                    f"`mcp_client` cannot be combined with framework-owned stdio options: {formatted_options}. "
                    "Configure these settings on the supplied Client instead."
                )

        super().__init__(
            name=name,
            description=description,
            approval_mode=approval_mode,
            allowed_tools=allowed_tools,
            use_progressive_disclosure=use_progressive_disclosure,
            always_load=always_load,
            tool_name_prefix=tool_name_prefix,
            additional_properties=additional_properties,
            mcp_client=mcp_client,
            session=session,
            client=client,
            load_tools=load_tools,
            parse_tool_results=parse_tool_results,
            load_prompts=load_prompts,
            parse_prompt_results=parse_prompt_results,
            request_timeout=request_timeout,
            additional_tool_argument_names=additional_tool_argument_names,
            sampling_approval_callback=sampling_approval_callback,
            sampling_max_tokens=sampling_max_tokens,
            sampling_max_requests=sampling_max_requests,
            task_options=task_options,
            max_discovery_pages=max_discovery_pages,
            max_discovery_items=max_discovery_items,
            max_host_payload_size_bytes=max_host_payload_size_bytes,
            tool_result_content=tool_result_content,
            extensions=extensions,
        )
        self.command = command
        self.args = args or []
        self.env = env
        self.encoding = encoding
        self._client_kwargs = kwargs

    def _mcp_base_span_attributes(self) -> dict[str, Any]:
        attrs = super()._mcp_base_span_attributes()
        if self.command is not None:
            attrs[OtelAttr.NETWORK_TRANSPORT] = "pipe"
        return attrs

    def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
        """Get an MCP stdio client.

        Returns:
            An async context manager for the stdio client transport.
        """
        command = self.command
        if command is None:
            raise RuntimeError(
                "Internal invariant violated: MCPStdioTool requires `command` to create a framework-owned Client."
            )

        args: dict[str, Any] = {
            "command": command,
            "args": self.args,
            "env": self.env,
        }
        if self.encoding:
            args["encoding"] = self.encoding
        if self._client_kwargs:
            args.update(self._client_kwargs)
        try:
            from mcp.client.stdio import StdioServerParameters, stdio_client
        except ModuleNotFoundError as ex:
            raise ModuleNotFoundError("`mcp` is required to use `MCPStdioTool`. Please install `mcp`.") from ex

        if sys.platform == "win32" and ntpath.basename(command) == command:

            @asynccontextmanager
            async def resolved_stdio_client() -> AsyncGenerator[Any]:
                resolved = await asyncio.to_thread(_resolve_windows_stdio_command, command)
                async with stdio_client(server=StdioServerParameters(**(args | {"command": resolved}))) as streams:
                    yield streams

            return resolved_stdio_client()

        return stdio_client(server=StdioServerParameters(**args))


class MCPStreamableHTTPTool(MCPTool):
    """MCP tool for connecting to HTTP-based MCP servers.

    This class connects to MCP servers that communicate via streamable HTTP/SSE.

    Examples:
        .. code-block:: python

            from agent_framework import MCPStreamableHTTPTool, Agent

            # Create an MCP HTTP tool
            mcp_tool = MCPStreamableHTTPTool(
                name="web-api",
                url="https://api.example.com/mcp",
                description="Web API operations",
            )

            # Use with a chat agent
            async with mcp_tool:
                agent = Agent(client=client, name="assistant", tools=mcp_tool)
                response = await agent.run("Fetch data from the API")
    """

    def __init__(
        self,
        name: str,
        url: str | None = None,
        *,
        tool_name_prefix: str | None = None,
        load_tools: bool = True,
        parse_tool_results: Callable[[types.CallToolResult], str | list[Content]] | None = None,
        load_prompts: bool = True,
        parse_prompt_results: Callable[[types.GetPromptResult], str] | None = None,
        request_timeout: int | None = _MCP_DEFAULT_READ_TIMEOUT_SECONDS,
        mcp_client: Client | None = None,
        session: ClientSession | None = None,
        description: str | None = None,
        approval_mode: (
            Literal["always_require", "never_require"]
            | MCPSpecificApproval
            | Callable[[types.Tool | types.Prompt], Literal["always_require", "never_require"]]
            | None
        ) = None,
        allowed_tools: Collection[str] | None = None,
        use_progressive_disclosure: bool = False,
        always_load: Collection[str] | None = None,
        terminate_on_close: bool | None = None,
        client: SupportsChatGetResponse | None = None,
        sampling_approval_callback: SamplingApprovalCallback | None = None,
        sampling_max_tokens: int | None = _DEFAULT_SAMPLING_MAX_TOKENS,
        sampling_max_requests: int | None = _DEFAULT_SAMPLING_MAX_REQUESTS,
        additional_properties: dict[str, Any] | None = None,
        http_client: httpx2.AsyncClient | None = None,
        static_headers: Mapping[str, str] | None = None,
        header_provider: Callable[[dict[str, Any]], dict[str, str]] | None = None,
        additional_tool_argument_names: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
        task_options: Any = None,
        max_discovery_pages: int | None = _DEFAULT_MCP_DISCOVERY_MAX_PAGES,
        max_discovery_items: int | None = _DEFAULT_MCP_DISCOVERY_MAX_ITEMS,
        max_host_payload_size_bytes: int | None = _DEFAULT_MCP_HOST_PAYLOAD_SIZE_BYTES,
        tool_result_content: MCPToolResultContentMode = "structured_first",
        extensions: Sequence[Literal["skills"]] = (),
        **kwargs: Any,
    ) -> None:
        """Initialize the MCP streamable HTTP tool.

        Note:
            Supply either ``url`` for a framework-owned high-level Client, or an already-entered
            ``mcp_client`` for a caller-owned high-level Client. The deprecated ``session`` path
            remains caller-owned and may continue to be combined with ``url`` for compatibility.

            In framework-owned URL mode, the arguments are used to create a streamable HTTP client
            using the new ``mcp.client.streamable_http.streamable_http_client`` API. If an
            ``httpx2.AsyncClient`` is provided via ``http_client``, it will be used as the underlying
            transport client. Otherwise, the tool creates and manages a default client without
            response-cookie persistence.

        Args:
            name: The name of the tool.
            url: The URL of the MCP server for framework-owned Client construction. Mutually exclusive
                with ``mcp_client``. May be omitted when supplying ``mcp_client`` or the deprecated ``session``.

        Keyword Args:
            tool_name_prefix: Optional prefix to prepend to exposed MCP function names. The server
                chooses its tool names, so a prefix keeps them distinct from other tools and from
                names that name-based auto-approval rules approve.
            load_tools: Whether to load tools from the MCP server.
            parse_tool_results: An optional callable with signature
                ``Callable[[types.CallToolResult], str]`` that overrides the default result
                parsing. When ``None`` (the default), the built-in parser converts MCP types
                directly to a string. If you need per-function result parsing, access the
                ``.functions`` list after connecting and set ``result_parser`` on individual
                ``FunctionTool`` instances.
            load_prompts: Whether to load prompts from the MCP server.
            parse_prompt_results: An optional callable with signature
                ``Callable[[types.GetPromptResult], str]`` that overrides the default prompt
                result parsing. When ``None`` (the default), the built-in parser converts
                MCP prompt results to a string. If you need per-function result parsing,
                access the ``.functions`` list after connecting and set ``result_parser`` on
                individual ``FunctionTool`` instances.
            request_timeout: The timeout in seconds for all requests. Framework-owned clients default to 30 seconds;
                ``None`` disables the timeout. HTTP header admission and session reconciliation share one budget;
                connection recovery has a separate budget using the same value. Neither bounds the entire call.
                Caller-owned clients retain their own request timeout policy.
            mcp_client: An already-entered high-level MCP ``Client`` to use. The caller retains ownership;
                closing or resetting this wrapper does not close or replace that client. Mutually exclusive
                with ``url`` and ``session``. ``request_timeout``, ``terminate_on_close``, ``http_client``,
                ``static_headers``, and ``header_provider`` configure framework-owned HTTP construction and
                cannot be supplied with ``mcp_client``. Sampling options configured on this wrapper do not
                modify the supplied Client.
            session: A deprecated low-level MCP ``ClientSession`` compatibility path. Prefer ``mcp_client`` for new
                usage. The caller retains ownership; closing or resetting this wrapper does not close or replace
                that session. Sampling options configured on this wrapper do not modify the supplied session.
            description: The description of the tool.
            approval_mode: The approval mode for the tool. This can be:
                - "always_require": The tool always requires approval before use.
                - "never_require": The tool never requires approval before use.
                - A dict with keys `always_require_approval` and `never_require_approval`, each a sequence of
                  strings with the names of the relevant tools, and an optional `default` ("always_require" or
                  "never_require") for tools and prompts named in neither list. Without `default`, those tools
                  and prompts do not require approval, and setting `never_require_approval` without `default`
                  emits a ``FutureWarning``.
                - A synchronous callable receiving the discovered ``mcp.types.Tool`` or ``mcp.types.Prompt``
                  and returning "always_require" or "never_require", including its default decision. It runs once
                  per item on each discovery refresh, including retained functions, before publication.
                  Invalid results raise ``ToolExecutionException``; callback exceptions propagate.
                  Callbacks should not mutate the discovery item or perform side effects.
                A tool listed in both lists requires approval. ``None`` (the default) does not require approval.
            allowed_tools: Optional allow-list of MCP tool names to expose as functions and permit for calls.
                ``None`` (the default) exposes and permits every tool advertised by the MCP server.
                A non-empty collection exposes and permits only the tools whose names appear in it.
                Names match raw remote names or unambiguous prefixed names when normalization
                leaves the raw name unchanged. Ambiguous allow/approval names raise ``ToolExecutionException``.
                An empty collection (``[]``) exposes no tools — if you simply want to
                disable tool execution, prefer ``load_tools=False`` instead. ``[]`` is
                useful as a runtime guard or when you want to load tool metadata for
                inspection without exposing the tools for invocation.
            use_progressive_disclosure: When ``True``, expose discovery and loader tools plus
                ``always_load`` tools initially, and let the model load and unload other allowed MCP tools on demand.
            always_load: MCP tool names to keep visible from the start when progressive disclosure
                is enabled. Names use the same safe matching rules as ``allowed_tools``; unmatched
                entries are ignored.
            additional_properties: Additional properties.
            terminate_on_close: Close the transport when the MCP client is terminated.
            client: The chat client to use for sampling.
            sampling_approval_callback: Optional gate run before each server-initiated
                ``sampling/createMessage`` request reaches ``client``. Receives the raw
                ``CreateMessageRequestParams`` (sync or async); a truthy return approves the
                request, a falsy return denies it. When ``None`` (the default) every sampling
                request is **denied**, since MCP servers are untrusted (confused-deputy risk).
                Pass ``lambda params: True`` to auto-approve as an explicit opt-in.
            sampling_max_tokens: Cap applied to an approved request's ``maxTokens``
                (``min(requested, cap)``); ``None`` disables it.
            sampling_max_requests: Per-session cap on the number of sampling requests; further
                requests are rejected. Resets on reconnect. ``None`` disables it.
            http_client: Optional ``httpx2.AsyncClient`` to use. If not provided, the tool creates and manages
                a client that does not persist response cookies, with or without a ``header_provider``.
                Explicit ``Cookie`` headers from ``static_headers`` or a ``header_provider`` are supported.
                Supplied clients retain their cookie behavior and remain caller-owned. Applications
                requiring cookie-based sessions must supply a client scoped to one authenticated
                principal and manage its lifetime. Cookie rejection does not partition MCP protocol
                sessions or other server-side state between principals.
                Use ``static_headers`` for fixed headers. To configure timeouts or other
                HTTP client settings, create and pass your own ``httpx2.AsyncClient`` instance.
                Security: when you attach sensitive headers (e.g. authentication tokens)
                via a custom ``http_client``, you are responsible for enforcing the same
                origin-scoped header policy that the built-in ``header_provider`` hook
                applies. The framework only injects ``header_provider`` headers on requests
                whose origin (scheme, host, port) matches the configured ``url``, so tokens
                are not leaked to third-party origins on cross-origin redirects. A custom
                client that sets headers unconditionally (e.g. via ``AsyncClient(headers=...)``
                or ``follow_redirects=True`` without an origin check) can leak those headers
                to other origins; scope them to the target origin yourself.
            static_headers: Optional fixed HTTP headers to inject into requests to the
                configured ``url`` origin. The headers are copied at construction, included
                on connection-lifetime requests and tool calls, retained across same-origin
                redirects, and removed on cross-origin redirects. Use ``header_provider``
                instead when header values depend on runtime invocation arguments. When both
                are provided, dynamic headers override fixed headers with the same name.
            header_provider: Optional callable that receives the runtime keyword arguments
                (from ``FunctionInvocationContext.kwargs``) and returns a ``dict[str, str]``
                of HTTP headers to inject into every outbound request to the MCP server.
                Generated tool calls supply only this host runtime context, never model
                arguments, even when names collide. Direct ``call_tool`` calls use their
                caller-supplied kwargs. Model-over-runtime precedence applies only to
                outbound tool arguments, not to authentication.
                Use this to forward per-request context (e.g. authentication tokens set in
                agent middleware) without creating a separate ``httpx2.AsyncClient``.
                The complete header set used to initialize a connection becomes that session's
                immutable effective identity. Header names are compared case-insensitively and
                values case-sensitively. Operations with the same effective identity may run
                concurrently; an identity change waits for active operations before reconnecting.
                Each outbound HTTP request retains its own header snapshot, including redirects.
                Before an Agent exposes a connected tool's functions for
                a run, it reconciles the run's effective headers and reconnects when they differ;
                generated tool and prompt calls perform the same check before sending. Connection-lifetime
                requests - including discovery, background pings, and resource and prompt reloads -
                always use the session-bound header set. A
                caller-supplied session's established identity is unknown and cannot be
                reconnected by this wrapper, so dynamic header resolution raises
                ``ToolExecutionException`` and requires a separate framework-managed tool instance.
                A tool connected outside any run (eagerly via ``async with``, or standalone)
                has no kwargs to reuse and the provider is called with an empty mapping, in
                which case a ``KeyError`` from the provider is tolerated and the request is
                sent without headers. Once a run has seeded an initial connection, a ``KeyError``
                during the handshake is raised instead, since a missing key there is a
                misconfiguration rather than an unavoidable gap. For an already-connected tool,
                run preparation defers identity reconciliation when the provider needs a
                runtime value supplied by invocation middleware; provider errors at
                invocation still propagate. A credential that must authenticate an eager
                handshake must therefore come from somewhere the provider can read without a run,
                such as a closure or ``ContextVar``. A lazy connection established by an agent
                run can use that run's kwargs.
                The framework attaches these headers only to requests whose origin (scheme,
                host, port) matches the configured ``url``, so they are not leaked to other
                origins on cross-origin redirects; headers injected this way are also removed
                again if a redirect leaves that origin. If you instead supply sensitive headers
                through a custom ``http_client``, you must enforce this same origin-scoped
                policy yourself.
                Headers returned by the provider are applied only to requests issued by this
                tool, including when several tools share one ``http_client``.
                Note that the provider reads these kwargs without consuming them: the same
                values continue on to the outbound argument filter, so reading a credential
                here does not withhold it from the server. See
                ``additional_tool_argument_names`` below.
            additional_tool_argument_names: Extra argument names to forward to the MCP server in
                addition to each tool's declared parameters (from its ``inputSchema.properties``).
                By default only declared parameters and these extras are sent. Accepts either a
                ``Sequence[str]`` applied to every tool, or a
                ``Mapping[str, Sequence[str]]`` keyed by remote tool name where the reserved key
                ``"*"`` applies to every tool. This is configured only here in user code; there is
                no per-call override, so a model-issued tool call cannot change which names pass
                through. To use a server that accepts ``additionalProperties: true``, list the
                extra names here and then either (1) manually extend that tool's ``inputSchema``
                (via the ``.functions`` list after connecting) so the model is prompted to supply
                them, or (2) supply the values yourself through ``function_invocation_kwargs``. If
                a name is supplied via both the model and ``function_invocation_kwargs``, the
                model-supplied value wins.

                Note: this widens the allowlist, it does not bound it. The allowlist is built
                from the server's advertised ``inputSchema.properties``, so a runtime kwarg from
                ``function_invocation_kwargs`` is forwarded whenever the server declares a
                property of that name, even if you never listed it here and the model never
                mentioned it (``_meta`` and the framework denylist names are the exceptions).
                The same dict is shared with every MCP server attached to the run, and
                ``header_provider`` does not withhold anything - it reads these kwargs without
                consuming them. To keep a credential out of tool arguments, source it outside
                ``function_invocation_kwargs``: read a ``ContextVar`` inside the provider (which
                still allows a different value per request), or configure a custom
                ``http_client``.
            task_options: Deprecated compatibility parameter. Non-``None`` values are ignored with a warning.
            max_discovery_pages: Maximum pages accepted independently for each tool or prompt catalog fetch.
                ``None`` disables the limit.
            max_discovery_items: Maximum entries accepted independently for each tool or prompt catalog fetch.
                Defaults to 1,000. ``None`` disables the limit. Discovery limits apply after the MCP SDK parses
                each page and do not bound the encoded response size; connect only to servers trusted to return
                reasonably sized responses and configure transport-specific size limits where available.
            max_host_payload_size_bytes: Maximum encoded MCP result size retained for Host
                transports. ``None`` disables the limit.
            tool_result_content: How to choose model-visible text when both ``content`` and
                ``structuredContent`` are present. See :data:`MCPToolResultContentMode`.
            extensions: Names of MCP extensions to enable on framework-created Clients, such as ``["skills"]``.
            kwargs: Additional keyword arguments (accepted for backward compatibility but not used).
        """
        if mcp_client is not None and session is not None:
            raise ValueError("`mcp_client` and `session` are mutually exclusive. If possible, prefer `mcp_client`.")
        if mcp_client is not None and url is not None:
            raise ValueError(
                "`url` and `mcp_client` are mutually exclusive; configure the endpoint on the supplied Client."
            )
        if mcp_client is None and session is None and url is None:
            raise ValueError("`url` is required when neither `mcp_client` nor `session` supplies a connection.")
        if mcp_client is not None:
            conflicting_options = [
                option
                for option, is_configured in (
                    (
                        "request_timeout",
                        request_timeout not in (None, _MCP_DEFAULT_READ_TIMEOUT_SECONDS),
                    ),
                    ("terminate_on_close", terminate_on_close is not None),
                    ("http_client", http_client is not None),
                    ("static_headers", static_headers is not None),
                    ("header_provider", header_provider is not None),
                )
                if is_configured
            ]
            if conflicting_options:
                formatted_options = ", ".join(f"`{option}`" for option in conflicting_options)
                raise ValueError(
                    f"`mcp_client` cannot be combined with framework-owned HTTP options: {formatted_options}. "
                    "Configure these settings on the supplied Client instead."
                )

        super().__init__(
            name=name,
            description=description,
            approval_mode=approval_mode,
            allowed_tools=allowed_tools,
            use_progressive_disclosure=use_progressive_disclosure,
            always_load=always_load,
            tool_name_prefix=tool_name_prefix,
            additional_properties=additional_properties,
            mcp_client=mcp_client,
            session=session,
            client=client,
            load_tools=load_tools,
            parse_tool_results=parse_tool_results,
            load_prompts=load_prompts,
            parse_prompt_results=parse_prompt_results,
            request_timeout=request_timeout,
            additional_tool_argument_names=additional_tool_argument_names,
            sampling_approval_callback=sampling_approval_callback,
            sampling_max_tokens=sampling_max_tokens,
            sampling_max_requests=sampling_max_requests,
            task_options=task_options,
            max_discovery_pages=max_discovery_pages,
            max_discovery_items=max_discovery_items,
            max_host_payload_size_bytes=max_host_payload_size_bytes,
            tool_result_content=tool_result_content,
            extensions=extensions,
        )
        self.url = url
        self.terminate_on_close = terminate_on_close
        self._httpx_client: httpx2.AsyncClient | None = http_client
        self._static_headers = dict(static_headers or {})
        self._header_provider = header_provider
        # None means no run seeded this connection, which an empty mapping cannot express:
        # a run that supplies no kwargs still expects a missing provider key to be an error.
        self._connection_kwargs: dict[str, Any] | None = None
        # Every connected transport is bound to one effective header set. A different
        # set is staged until the current transport has closed, then promoted before
        # the replacement transport initializes.
        self._session_headers: dict[str, str] | None = None
        self._session_header_identity: _MCPHeaderIdentity | None = None
        self._session_header_session: ClientSession | None = None
        self._pending_session_headers: dict[str, str] | None = None
        self._pending_connection_kwargs: dict[str, Any] | None = None
        self._call_headers_lock = asyncio.Lock()
        self._header_operations = 0
        self._header_operations_idle = asyncio.Event()
        self._header_operations_idle.set()
        self._header_exclusive_owner: asyncio.Task[Any] | None = None
        self._header_request_owner = object()
        self._header_hook_client: httpx2.AsyncClient | None = None

    def _mcp_base_span_attributes(self) -> dict[str, Any]:
        attrs = super()._mcp_base_span_attributes()
        if self.url is None:
            return attrs
        attrs[OtelAttr.NETWORK_TRANSPORT] = "tcp"
        attrs[OtelAttr.NETWORK_PROTOCOL_NAME] = "http"
        try:
            from httpx2 import URL

            parsed = URL(self.url)
            if parsed.host:
                attrs[OtelAttr.ADDRESS] = parsed.host
            port = parsed.port
            if port is None:
                port = 443 if parsed.scheme == "https" else 80
            attrs[OtelAttr.PORT] = port
        except Exception as ex:
            _log_mcp_exception(
                logging.DEBUG,
                ex,
                "Failed to parse URL for MCP span transport attributes",
                redacted_message="Failed to parse MCP URL for span transport attributes",
                sensitive_exc_info=True,
            )
        return attrs

    def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
        """Get an MCP streamable HTTP client.

        Returns:
            An async context manager for the streamable HTTP client transport.
        """
        if self.url is None:
            raise RuntimeError(
                "Internal invariant violated: MCPStreamableHTTPTool requires `url` to create a framework-owned Client."
            )

        from httpx2 import URL, AsyncClient, Timeout

        self._promote_pending_session_headers()

        target_origin = (
            _url_origin(URL(self.url)) if self._static_headers or self._header_provider is not None else None
        )
        http_client = self._httpx_client
        if http_client is None:
            http_client = AsyncClient(
                follow_redirects=True,
                timeout=Timeout(_MCP_DEFAULT_READ_TIMEOUT_SECONDS, read=MCP_DEFAULT_SSE_READ_TIMEOUT),
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
            )
            self._httpx_client = http_client
            self._exit_stack.push_async_callback(self._close_owned_http_client, http_client)

        if target_origin is not None:
            if not hasattr(self, "_inject_headers_hook"):

                async def _inject_headers(request: Request) -> None:  # ruff:ignore[unused-async]
                    request_owner = request.extensions.get(_MCP_HEADER_OWNER_EXTENSION)
                    if request_owner is not self._header_request_owner:
                        return
                    if _url_origin(request.url) != target_origin:
                        for key in request.extensions.pop(_MCP_INJECTED_HEADER_KEYS_EXTENSION, ()):
                            request.headers.pop(key, None)
                        return
                    request_header_context = request.extensions.get(_MCP_REQUEST_HEADERS_EXTENSION)
                    snapshot = (
                        request_header_context[1]
                        if request_header_context is not None
                        and request_header_context[0] is self._header_request_owner
                        else None
                    )
                    headers = self._static_headers.copy() if snapshot is None else dict(snapshot)
                    if snapshot is None and self._header_provider is not None:
                        # MCP >=2.2 carries the sender's context into each HTTP request task.
                        # Copy it onto the request once, so redirects cannot resolve a new caller.
                        call_header_context = _mcp_call_headers.get(None)
                        dynamic_headers = (
                            call_header_context[1]
                            if call_header_context is not None and call_header_context[0] is self._header_request_owner
                            else None
                        )
                    else:
                        dynamic_headers = None
                    if snapshot is None and dynamic_headers is None and self._header_provider is not None:
                        # Ambient request made outside call_tool (the initialize handshake,
                        # load_tools/load_prompts discovery, or background pings). Invoke the
                        # provider with the kwargs seeded by the run that established this
                        # connection, so static providers and run-supplied credentials both
                        # authenticate these requests. Provider failures propagate, matching the
                        # call_tool path, except the one case below that no caller can avoid.
                        if self._session_headers is not None:
                            headers = self._session_headers.copy()
                            dynamic_headers = None
                        else:
                            try:
                                dynamic_headers = self._header_provider(self._connection_kwargs or {})
                            except KeyError as ex:
                                # Unavoidable only when no run seeded this connection: the provider
                                # wants per-call values a connection-lifetime request cannot have. Once
                                # a run has seeded kwargs a missing key is a misconfiguration, and
                                # silently dropping it would send the handshake unauthenticated.
                                if self._connection_kwargs is not None:
                                    raise
                                _log_mcp_exception(
                                    logging.DEBUG,
                                    ex,
                                    "header_provider raised KeyError for MCP server %r on an ambient "
                                    "request (no connection kwargs available); proceeding without headers.",
                                    self.name,
                                    redacted_message="MCP header provider lacked ambient connection data",
                                    sensitive_exc_info=True,
                                )
                                dynamic_headers = {}
                    if dynamic_headers is not None:
                        headers.update(dynamic_headers)
                    request.extensions[_MCP_REQUEST_HEADERS_EXTENSION] = (self._header_request_owner, headers.copy())
                    if self._session_headers is None:
                        self._bind_session_headers(headers)
                    for key in request.extensions.pop(_MCP_INJECTED_HEADER_KEYS_EXTENSION, ()):
                        request.headers.pop(key, None)
                    for key, value in headers.items():
                        request.headers[key] = value
                    request.extensions[_MCP_INJECTED_HEADER_KEYS_EXTENSION] = tuple(headers)

                self._inject_headers_hook = _inject_headers

            if self._header_hook_client is not http_client:
                self._remove_header_hook()
                self._header_hook_client = http_client
            if self._inject_headers_hook not in http_client.event_hooks["request"]:
                http_client.event_hooks["request"].append(self._inject_headers_hook)
                # Register before transport entry so failed connections clean up too,
                # while successful sessions keep the hook through transport shutdown.
                self._exit_stack.callback(self._remove_header_hook)

        transport_http_client = _MCPHeaderScopedClient(http_client, self._header_request_owner)

        return streamable_http_client(
            url=self.url,
            http_client=transport_http_client,
            terminate_on_close=self.terminate_on_close if self.terminate_on_close is not None else True,
        )

    async def _close_owned_http_client(self, http_client: httpx2.AsyncClient) -> None:
        """Release a framework-created client without retaining it for reconnect."""
        try:
            await http_client.aclose()
        finally:
            if self._httpx_client is http_client:
                self._httpx_client = None

    def _remove_header_hook(self) -> None:
        """Detach this tool's request hook from its HTTP client."""
        if self._header_hook_client is None or not hasattr(self, "_inject_headers_hook"):
            return
        request_hooks = self._header_hook_client.event_hooks["request"]
        if self._inject_headers_hook in request_hooks:
            self._header_hook_client.event_hooks["request"] = [
                hook for hook in request_hooks if hook is not self._inject_headers_hook
            ]
        self._header_hook_client = None

    async def _close_on_owner(self) -> None:
        """Disconnect on the lifecycle owner before removing the request hook."""
        try:
            await super()._close_on_owner()
        finally:
            self._release_connection_kwargs()
            self._remove_header_hook()

    def _seed_connection_kwargs(self, kwargs: Mapping[str, Any]) -> None:
        if self._header_provider is None or self.is_connected:
            return
        # is_connected stays false until initialize returns, so it alone would let a second
        # concurrent run swap the credential out from under the first run's in-flight
        # handshake. The claim is released when the connection closes or its setup fails.
        if self._connection_kwargs is not None:
            return
        self._connection_kwargs = dict(kwargs)

    def _effective_headers(self, kwargs: Mapping[str, Any]) -> dict[str, str]:
        headers = self._static_headers.copy()
        if self._header_provider is not None:
            headers.update(self._header_provider(dict(kwargs)))
        return headers

    @contextmanager
    def _http_headers(
        self, headers: Mapping[str, str], runtime_kwargs: Mapping[str, Any] | None = None
    ) -> Generator[None]:
        token = _mcp_call_headers.set((self._header_request_owner, dict(headers)))
        invocation_token = _mcp_http_invocation.set(
            _MCPHTTPInvocation(self, _mcp_http_invocation.get(), runtime_kwargs or {})
        )
        try:
            yield
        finally:
            _mcp_http_invocation.reset(invocation_token)
            _mcp_call_headers.reset(token)

    def _active_http_invocation(self) -> _MCPHTTPInvocation | None:
        invocation = _mcp_http_invocation.get()
        while invocation is not None:
            if invocation.owner is self and invocation.active_depth:
                return invocation
            invocation = invocation.parent
        return None

    @asynccontextmanager
    async def _header_admission(self) -> AsyncGenerator[None]:
        """Bound admission and identity reconciliation, not the admitted network operation."""
        try:
            async with asyncio.timeout(self.request_timeout):
                yield
        except TimeoutError as timeout_ex:
            raise _mcp_tool_execution_exception(
                "Timed out waiting for MCP header admission or session reconciliation.",
                inner_exception=timeout_ex,
            ) from timeout_ex

    def _check_exclusive_header_access(self) -> None:
        if (
            not self._is_lifecycle_owner_task()
            and self._header_exclusive_owner is not asyncio.current_task()
            and self._active_http_invocation() is not None
        ):
            raise _mcp_tool_execution_exception(
                "Cannot reconnect, discover, reset, or close an MCP tool from its active HTTP operation."
            )

    @asynccontextmanager
    async def _exclusive_header_access(self) -> AsyncGenerator[None]:
        if self._is_lifecycle_owner_task() or self._header_exclusive_owner is asyncio.current_task():
            yield
            return
        self._check_exclusive_header_access()
        async with self._call_headers_lock:
            await self._header_operations_idle.wait()
            await self._lifecycle_idle.wait()
            self._header_exclusive_owner = asyncio.current_task()
            try:
                yield
            finally:
                self._header_exclusive_owner = None

    @asynccontextmanager
    async def _http_operation(self) -> AsyncGenerator[None]:
        connection = self._connection
        if self._header_provider is None and connection is not None and not connection.is_framework_owned:
            yield
            return
        invocation = _mcp_http_invocation.get()
        header_context = _mcp_call_headers.get(None)
        if invocation is None or invocation.owner is not self or header_context is None:
            raise RuntimeError("MCP HTTP operation requires an invocation header snapshot.")
        headers = header_context[1]
        ancestor = self._active_http_invocation()
        if ancestor is not None:
            # A queued identity change must not block a callback needed by an active request.
            if (
                ancestor.connection is not self._connection
                or _mcp_header_identity(headers) != self._session_header_identity
            ):
                raise _mcp_tool_execution_exception("Cannot change MCP header identity from an active HTTP operation.")
        else:
            async with self._header_admission(), self._call_headers_lock:
                await self._lifecycle_idle.wait()
                if _mcp_header_identity(headers) != self._session_header_identity:
                    await self._header_operations_idle.wait()
                self._header_exclusive_owner = asyncio.current_task()
                try:
                    await self._ensure_session_identity(headers, invocation.runtime_kwargs)
                finally:
                    self._header_exclusive_owner = None
                invocation.connection = self._connection
                invocation.active_depth += 1
                self._header_operations += 1
                self._header_operations_idle.clear()
        if ancestor is not None:
            invocation.connection = self._connection
            invocation.active_depth += 1
            self._header_operations += 1
            self._header_operations_idle.clear()
        try:
            yield
        finally:
            invocation.active_depth -= 1
            self._header_operations -= 1
            if not self._header_operations:
                self._header_operations_idle.set()

    async def connect(self, *, reset: bool = False) -> None:
        async with self._exclusive_header_access():
            await super().connect(reset=reset)

    async def close(self) -> None:
        self._check_exclusive_header_access()
        await super().close()

    async def _close_connection(self) -> None:
        async with self._exclusive_header_access():
            await super()._close_connection()

    async def load_tools(self) -> None:
        async with self._exclusive_header_access():
            await super().load_tools()

    async def load_prompts(self) -> None:
        async with self._exclusive_header_access():
            await super().load_prompts()

    async def _check_connection(self) -> None:
        if self._is_lifecycle_owner_task() or self._header_exclusive_owner is asyncio.current_task():
            await super()._check_connection()
            return
        invocation = _mcp_http_invocation.get()
        if invocation is not None and invocation.owner is self:
            async with self._http_operation():
                await super()._check_connection()
        else:
            async with self._exclusive_header_access():
                await super()._check_connection()

    async def _recover_failed_connection(
        self,
        *,
        operation: str,
        failed_connection: _MCPConnection | None,
        close_generation: int,
        load_configured: bool,
    ) -> None:
        invocation = _mcp_http_invocation.get()
        if (
            operation in ("tool call", "prompt call", "connection liveness check")
            and invocation is not None
            and invocation.owner is self
            and invocation.connection is not None
            and self._header_exclusive_owner is not asyncio.current_task()
            and not self._is_lifecycle_owner_task()
        ):
            # Admission can replace the connection after the retry loop records it.
            failed_connection = invocation.connection
        async with self._exclusive_header_access():
            await super()._recover_failed_connection(
                operation=operation,
                failed_connection=failed_connection,
                close_generation=close_generation,
                load_configured=load_configured,
            )

    async def _invoke_tool(
        self, tool_name: str, kwargs: dict[str, Any], trace_context: otel_context.Context
    ) -> types.CallToolResult:
        async with self._http_operation():
            return await super()._invoke_tool(tool_name, kwargs, trace_context)

    async def _invoke_prompt(self, prompt_name: str, kwargs: dict[str, Any]) -> types.GetPromptResult:
        async with self._http_operation():
            return await super()._invoke_prompt(prompt_name, kwargs)

    async def get_prompt(self, prompt_name: str, **kwargs: Any) -> str:
        headers = self._effective_headers({})
        with self._http_headers(headers):
            return await super().get_prompt(prompt_name, **kwargs)

    def _skills_operation_scope(self) -> _MCPSkillsOperationScope:
        return self._skills_http_operation

    def _skills_operation_headers(self) -> dict[str, str]:
        """Resolve headers for an MCP Skills request from the requesting run's runtime kwargs."""
        return self._effective_headers(_mcp_skills_runtime_kwargs.get() or {})

    def _skills_admission_required(self, headers: Mapping[str, str]) -> bool:
        return True

    @asynccontextmanager
    async def _skills_http_operation(self) -> AsyncGenerator[None]:
        """Run an MCP Skills request under this tool's header admission, like tool and prompt calls."""
        headers = self._skills_operation_headers()
        if not self._skills_admission_required(headers):
            yield
            return
        with self._http_headers(headers, _mcp_skills_runtime_kwargs.get()):
            async with self._http_operation():
                yield

    async def _prepare_for_run(self, kwargs: Mapping[str, Any]) -> None:
        if not self.is_connected:
            await super()._prepare_for_run(kwargs)
            return
        if self._header_provider is None:
            return
        try:
            headers = self._effective_headers(kwargs)
        except KeyError as ex:
            # Invocation middleware may supply runtime values unavailable during
            # preparation. Strict invocation-time resolution reconciles the session later.
            _log_mcp_exception(
                logging.DEBUG,
                ex,
                "Deferring MCP header identity reconciliation for %r until invocation.",
                self.name,
                redacted_message="Deferred MCP header identity reconciliation after header provider failure",
                sensitive_exc_info=True,
            )
            return
        with self._http_headers(headers, kwargs):
            async with self._http_operation():
                # Reconcile through admission without draining same-identity active calls.
                pass

    def _bind_session_headers(self, headers: Mapping[str, str]) -> None:
        self._session_headers = dict(headers)
        self._session_header_identity = _mcp_header_identity(headers)
        connection = self._connection
        self._session_header_session = connection.session if connection is not None else None

    def _stage_session_headers(self, headers: Mapping[str, str], kwargs: Mapping[str, Any]) -> None:
        self._pending_session_headers = dict(headers)
        self._pending_connection_kwargs = dict(kwargs)

    def _promote_pending_session_headers(self) -> None:
        if self._pending_session_headers is None:
            return
        headers = self._pending_session_headers
        connection_kwargs = self._pending_connection_kwargs
        self._discard_pending_session_headers()
        self._connection_kwargs = connection_kwargs
        self._bind_session_headers(headers)

    def _discard_pending_session_headers(self) -> None:
        self._pending_session_headers = None
        self._pending_connection_kwargs = None

    async def _reconnect_for_identity_change(self) -> None:
        async with self._function_load_lock:
            if self._is_lifecycle_owner_task():
                await self._connect_on_owner(reset=True, load_configured=False, reset_discovery=True)
            else:
                async with self._lifecycle_request_lock:
                    await self._run_on_lifecycle_owner(
                        "connect",
                        reset=True,
                        load_configured=False,
                        reset_discovery=True,
                    )

            try:
                await self._load_configured_discovery_locked()
            except (Exception, asyncio.CancelledError):
                self._reset_session_discovery_state()
                if self._is_lifecycle_owner_task():
                    await self._close_on_owner()
                else:
                    await self.close()
                raise

    async def _ensure_session_identity(
        self,
        headers: Mapping[str, str],
        kwargs: Mapping[str, Any],
    ) -> None:
        identity = _mcp_header_identity(headers)
        connection = self._connection
        if isinstance(connection, _SessionMCPConnection):
            if self._session_header_identity is None or self._session_header_session is not connection.session:
                raise _mcp_tool_execution_exception(
                    "MCP header identity is unknown for a caller-supplied session; "
                    "use a separate framework-managed tool instance."
                )
            if identity != self._session_header_identity:
                raise _mcp_tool_execution_exception(
                    "MCP header identity cannot change for a caller-supplied session; use a separate tool instance."
                )
            return

        if not self.is_connected:
            return
        if self._session_header_identity is None:
            self._bind_session_headers(headers)
            return
        if identity == self._session_header_identity:
            return

        self._stage_session_headers(headers, kwargs)
        try:
            await self._reconnect_for_identity_change()
        except (Exception, asyncio.CancelledError):
            if self.is_connected:
                self._discard_pending_session_headers()
            else:
                self._release_connection_kwargs()
            raise
        self._promote_pending_session_headers()

    async def _call_prompt_with_runtime_kwargs(
        self,
        prompt_name: str,
        prompt_arguments: Mapping[str, Any],
        runtime_kwargs: Mapping[str, Any],
    ) -> str:
        if self._header_provider is None:
            return await super()._call_prompt_with_runtime_kwargs(prompt_name, prompt_arguments, runtime_kwargs)

        headers = self._effective_headers(runtime_kwargs)
        with self._http_headers(headers, runtime_kwargs):
            return await super().get_prompt(prompt_name, **prompt_arguments)

    def _release_connection_kwargs(self) -> None:
        self._connection_kwargs = None
        self._pending_session_headers = None
        self._pending_connection_kwargs = None
        connection = self._connection
        if connection is None or connection.is_framework_owned:
            self._session_headers = None
            self._session_header_identity = None
            self._session_header_session = None

    async def call_tool(self, tool_name: str, **kwargs: Any) -> str | list[Content]:
        """Call a tool, injecting headers from the header_provider if configured.

        When a ``header_provider`` was supplied at construction time, the runtime
        *kwargs* (originating from ``FunctionInvocationContext.kwargs``) are passed
        to the provider independently of model arguments in generated tool calls.
        Direct callers supply both headers' inputs and tool arguments through *kwargs*.
        The returned headers are attached to every HTTP request
        made during this tool call via a request hook on the underlying HTTP client. Fixed
        and dynamic headers form the effective identity. If they differ from a framework-created
        session's identity, the tool reconnects before sending the call; caller-supplied sessions
        reject the change.

        The provider does not consume runtime kwargs: their separately merged tool
        argument mapping continues to :meth:`MCPTool.call_tool` and its outbound filter.

        Args:
            tool_name: The name of the tool to call.

        Keyword Args:
            kwargs: Arguments to pass to the tool.

        Returns:
            A list of Content items representing the tool output.
        """
        runtime_context = _mcp_tool_runtime_context.get()
        header_kwargs = (
            runtime_context.runtime_kwargs if runtime_context is not None and runtime_context.owner is self else kwargs
        )
        headers = self._effective_headers(header_kwargs)
        with self._http_headers(headers, header_kwargs):
            return await super().call_tool(tool_name, **kwargs)


@deprecated("MCP WebSocket transport was removed in MCP v2. Use MCPStreamableHTTPTool instead.")
class MCPWebsocketTool(MCPTool):
    """Deprecated compatibility symbol for the removed MCP WebSocket transport.

    MCP v2 removed WebSocket transport because it was never part of the MCP
    specification. Use :class:`MCPStreamableHTTPTool` instead. This class remains
    importable during the deprecation window but cannot create a connection.
    """

    def __init__(
        self,
        name: str,
        url: str,
        *,
        tool_name_prefix: str | None = None,
        load_tools: bool = True,
        parse_tool_results: Callable[[types.CallToolResult], str | list[Content]] | None = None,
        load_prompts: bool = True,
        parse_prompt_results: Callable[[types.GetPromptResult], str] | None = None,
        request_timeout: int | None = _MCP_DEFAULT_READ_TIMEOUT_SECONDS,
        session: ClientSession | None = None,
        description: str | None = None,
        approval_mode: (
            Literal["always_require", "never_require"]
            | MCPSpecificApproval
            | Callable[[types.Tool | types.Prompt], Literal["always_require", "never_require"]]
            | None
        ) = None,
        allowed_tools: Collection[str] | None = None,
        use_progressive_disclosure: bool = False,
        always_load: Collection[str] | None = None,
        client: SupportsChatGetResponse | None = None,
        sampling_approval_callback: SamplingApprovalCallback | None = None,
        sampling_max_tokens: int | None = _DEFAULT_SAMPLING_MAX_TOKENS,
        sampling_max_requests: int | None = _DEFAULT_SAMPLING_MAX_REQUESTS,
        additional_properties: dict[str, Any] | None = None,
        additional_tool_argument_names: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
        task_options: Any = None,
        max_discovery_pages: int | None = _DEFAULT_MCP_DISCOVERY_MAX_PAGES,
        max_discovery_items: int | None = _DEFAULT_MCP_DISCOVERY_MAX_ITEMS,
        max_host_payload_size_bytes: int | None = _DEFAULT_MCP_HOST_PAYLOAD_SIZE_BYTES,
        tool_result_content: MCPToolResultContentMode = "structured_first",
        **kwargs: Any,
    ) -> None:
        """Initialize the deprecated MCP WebSocket compatibility wrapper.

        Note:
            The constructor signature is retained for source compatibility.
            MCP v2 cannot create a WebSocket transport, and extra ``kwargs`` are
            accepted but unused.

        Args:
            name: The name of the tool.
            url: The former WebSocket URL, retained for source compatibility.

        Keyword Args:
            tool_name_prefix: Optional prefix to prepend to exposed MCP function names. The server
                chooses its tool names, so a prefix keeps them distinct from other tools and from
                names that name-based auto-approval rules approve.
            load_tools: Whether to load tools from the MCP server.
            parse_tool_results: An optional callable with signature
                ``Callable[[types.CallToolResult], str]`` that overrides the default result
                parsing. When ``None`` (the default), the built-in parser converts MCP types
                directly to a string. If you need per-function result parsing, access the
                ``.functions`` list after connecting and set ``result_parser`` on individual
                ``FunctionTool`` instances.
            load_prompts: Whether to load prompts from the MCP server.
            parse_prompt_results: An optional callable with signature
                ``Callable[[types.GetPromptResult], str]`` that overrides the default prompt
                result parsing. When ``None`` (the default), the built-in parser converts
                MCP prompt results to a string. If you need per-function result parsing,
                access the ``.functions`` list after connecting and set ``result_parser`` on
                individual ``FunctionTool`` instances.
            request_timeout: The timeout in seconds for all requests. Framework-owned clients default to 30 seconds;
                ``None`` disables the timeout. Caller-owned sessions retain their own timeout policy.
            session: An existing MCP client session to use. The caller retains ownership;
                closing or resetting this wrapper does not close or replace that session.
            description: The description of the tool.
            approval_mode: The approval mode for the tool. This can be:
                - "always_require": The tool always requires approval before use.
                - "never_require": The tool never requires approval before use.
                - A dict with keys `always_require_approval` and `never_require_approval`, each a sequence of
                  strings with the names of the relevant tools, and an optional `default` ("always_require" or
                  "never_require") for tools and prompts named in neither list. Without `default`, those tools
                  and prompts do not require approval, and setting `never_require_approval` without `default`
                  emits a ``FutureWarning``.
                - A synchronous callable receiving the discovered ``mcp.types.Tool`` or ``mcp.types.Prompt``
                  and returning "always_require" or "never_require", including its default decision. It runs once
                  per item on each discovery refresh, including retained functions, before publication.
                  Invalid results raise ``ToolExecutionException``; callback exceptions propagate.
                  Callbacks should not mutate the discovery item or perform side effects.
                A tool listed in both lists requires approval. ``None`` (the default) does not require approval.
            allowed_tools: Optional allow-list of MCP tool names to expose as functions and permit for calls.
                ``None`` (the default) exposes and permits every tool advertised by the MCP server.
                A non-empty collection exposes and permits only the tools whose names appear in it.
                Names match raw remote names or unambiguous prefixed names when normalization
                leaves the raw name unchanged. Ambiguous allow/approval names raise ``ToolExecutionException``.
                An empty collection (``[]``) exposes no tools — if you simply want to
                disable tool execution, prefer ``load_tools=False`` instead. ``[]`` is
                useful as a runtime guard or when you want to load tool metadata for
                inspection without exposing the tools for invocation.
            use_progressive_disclosure: When ``True``, expose discovery and loader tools plus
                ``always_load`` tools initially, and let the model load and unload other allowed MCP tools on demand.
            always_load: MCP tool names to keep visible from the start when progressive disclosure
                is enabled. Names use the same safe matching rules as ``allowed_tools``; unmatched
                entries are ignored.
            additional_properties: Additional properties.
            client: The chat client to use for sampling.
            sampling_approval_callback: Optional gate run before each server-initiated
                ``sampling/createMessage`` request reaches ``client``. Receives the raw
                ``CreateMessageRequestParams`` (sync or async); a truthy return approves the
                request, a falsy return denies it. When ``None`` (the default) every sampling
                request is **denied**, since MCP servers are untrusted (confused-deputy risk).
                Pass ``lambda params: True`` to auto-approve as an explicit opt-in.
            sampling_max_tokens: Cap applied to an approved request's ``maxTokens``
                (``min(requested, cap)``); ``None`` disables it.
            sampling_max_requests: Per-session cap on the number of sampling requests; further
                requests are rejected. Resets on reconnect. ``None`` disables it.
            additional_tool_argument_names: Extra argument names to forward to the MCP server in
                addition to each tool's declared parameters (from its ``inputSchema.properties``).
                By default only declared parameters and these extras are sent. Accepts either a
                ``Sequence[str]`` applied to every tool, or a
                ``Mapping[str, Sequence[str]]`` keyed by remote tool name where the reserved key
                ``"*"`` applies to every tool. This is configured only here in user code; there is
                no per-call override, so a model-issued tool call cannot change which names pass
                through. To use a server that accepts ``additionalProperties: true``, list the
                extra names here and then either (1) manually extend that tool's ``inputSchema``
                (via the ``.functions`` list after connecting) so the model is prompted to supply
                them, or (2) supply the values yourself through ``function_invocation_kwargs``. If
                a name is supplied via both the model and ``function_invocation_kwargs``, the
                model-supplied value wins.

                Note: this widens the allowlist, it does not bound it. The allowlist is built
                from the server's advertised ``inputSchema.properties``, so a runtime kwarg from
                ``function_invocation_kwargs`` is forwarded whenever the server declares a
                property of that name, even if you never listed it here and the model never
                mentioned it (``_meta`` and the framework denylist names are the exceptions).
                The same dict is shared with every MCP server attached to the run. This
                transport has no header hook, so source credentials outside
                ``function_invocation_kwargs`` for servers you do not control.
            task_options: Deprecated compatibility parameter. Non-``None`` values are ignored with a warning.
            max_discovery_pages: Maximum pages accepted independently for each tool or prompt catalog fetch.
                ``None`` disables the limit.
            max_discovery_items: Maximum entries accepted independently for each tool or prompt catalog fetch.
                Defaults to 1,000. ``None`` disables the limit. Discovery limits apply after the MCP SDK parses
                each page and do not bound the encoded response size; connect only to servers trusted to return
                reasonably sized responses and configure transport-specific size limits where available.
            max_host_payload_size_bytes: Maximum encoded MCP result size retained for Host
                transports. ``None`` disables the limit.
            tool_result_content: How to choose model-visible text when both ``content`` and
                ``structuredContent`` are present. See :data:`MCPToolResultContentMode`.
            kwargs: Deprecated compatibility arguments. They are not used.
        """
        super().__init__(
            name=name,
            description=description,
            approval_mode=approval_mode,
            allowed_tools=allowed_tools,
            use_progressive_disclosure=use_progressive_disclosure,
            always_load=always_load,
            tool_name_prefix=tool_name_prefix,
            additional_properties=additional_properties,
            session=session,
            client=client,
            load_tools=load_tools,
            parse_tool_results=parse_tool_results,
            load_prompts=load_prompts,
            parse_prompt_results=parse_prompt_results,
            request_timeout=request_timeout,
            additional_tool_argument_names=additional_tool_argument_names,
            sampling_approval_callback=sampling_approval_callback,
            sampling_max_tokens=sampling_max_tokens,
            sampling_max_requests=sampling_max_requests,
            task_options=task_options,
            max_discovery_pages=max_discovery_pages,
            max_discovery_items=max_discovery_items,
            max_host_payload_size_bytes=max_host_payload_size_bytes,
            tool_result_content=tool_result_content,
        )
        self.url = url
        self._client_kwargs = kwargs

    def _mcp_base_span_attributes(self) -> dict[str, Any]:
        attrs = super()._mcp_base_span_attributes()
        attrs[OtelAttr.NETWORK_TRANSPORT] = "tcp"
        attrs[OtelAttr.NETWORK_PROTOCOL_NAME] = "websocket"
        try:
            from urllib.parse import urlparse

            parsed = urlparse(self.url)
            if parsed.hostname:
                attrs[OtelAttr.ADDRESS] = parsed.hostname
            port = parsed.port
            if port is None:
                port = 443 if parsed.scheme == "wss" else 80
            attrs[OtelAttr.PORT] = port
        except Exception as ex:
            _log_mcp_exception(
                logging.DEBUG,
                ex,
                "Failed to parse URL for MCP span transport attributes",
                redacted_message="Failed to parse MCP URL for span transport attributes",
                sensitive_exc_info=True,
            )
        return attrs

    def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
        """Raise because MCP v2 removed WebSocket transport.

        Raises:
            RuntimeError: Always. Use :class:`MCPStreamableHTTPTool` instead.
        """
        raise RuntimeError("MCP WebSocket transport was removed in MCP v2. Use MCPStreamableHTTPTool instead.")
