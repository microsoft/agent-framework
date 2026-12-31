# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import base64
import binascii
import json
import logging
import mimetypes
import shlex
import sys
from collections import deque
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    Awaitable,
    Callable,
    Mapping,
    MutableMapping,
    Sequence,
)
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import partial
from inspect import signature
from itertools import chain
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Final,
    Generic,
    Literal,
    NoReturn,
    TypeAlias,
    TypedDict,
    cast,
    overload,
)

from agent_framework._clients import BaseChatClient
from agent_framework._compaction import (
    GROUP_ANNOTATION_KEY,
    GROUP_HAS_REASONING_KEY,
    GROUP_ID_KEY,
    CompactionStrategy,
    TokenizerProtocol,
)
from agent_framework._middleware import ChatAndFunctionMiddlewareTypes, ChatMiddlewareLayer
from agent_framework._settings import SecretString
from agent_framework._telemetry import USER_AGENT_KEY, mark_feature_used
from agent_framework._tools import (
    _LOCAL_TOOL_RESULT_KEY,  # pyright: ignore[reportPrivateUsage]
    SHELL_TOOL_KIND_VALUE,
    FunctionInvocationConfiguration,
    FunctionInvocationLayer,
    FunctionTool,
    ToolTypes,
    _is_hosted_tool_approval,  # pyright: ignore[reportPrivateUsage]
    normalize_tools,
    tool,
)
from agent_framework._types import (
    AgentResponse,
    AgentResponseUpdate,
    Annotation,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    ComputerSafetyCheck,
    Content,
    ContinuationToken,
    FinishReason,
    Message,
    ResponseStream,
    Role,
    TextSpanRegion,
    UsageDetails,
    _get_annotation_text_span_regions,  # pyright: ignore[reportPrivateUsage]
    _set_operation_state,  # pyright: ignore[reportPrivateUsage]
    detect_media_type_from_base64,
    get_namespaced_value,
    merge_additional_properties,
    validate_tool_mode,
)
from agent_framework.exceptions import (
    ChatClientException,
    ChatClientInvalidRequestException,
    ResponseInvalidatedException,
)
from agent_framework.observability import ChatTelemetryLayer
from openai import AsyncAzureOpenAI, AsyncOpenAI, BadRequestError, Omit
from openai.types.responses import (
    FunctionShellToolParam,
    ResponseCustomToolCall,
    ResponseErrorEvent,
    ResponseFunctionShellToolCall,
    ResponseFunctionShellToolCallOutput,
    ResponseFunctionToolCallOutputItem,
    ResponseInputFile,
    ResponseInputImage,
    ResponseInputText,
    ResponseToolSearchCall,
    response_create_params,
)
from openai.types.responses.file_search_tool_param import FileSearchToolParam
from openai.types.responses.function_tool_param import FunctionToolParam
from openai.types.responses.parsed_response import (
    ParsedResponse,
)
from openai.types.responses.response import Response as OpenAIResponse
from openai.types.responses.response_input_item_param import LocalShellCall
from openai.types.responses.response_stream_event import (
    ResponseStreamEvent as OpenAIResponseStreamEvent,
)
from openai.types.responses.response_usage import ResponseUsage
from openai.types.responses.tool_param import (
    CodeInterpreter,
    CodeInterpreterContainerCodeInterpreterToolAuto,
    ImageGeneration,
    Mcp,
    McpRequireApprovalMcpToolApprovalFilter,
    McpRequireApprovalMcpToolApprovalFilterAlways,
    McpRequireApprovalMcpToolApprovalFilterNever,
)
from openai.types.responses.web_search_tool_param import WebSearchToolParam
from pydantic import BaseModel, TypeAdapter, ValidationError

from ._exceptions import OpenAIContentFilterException
from ._feature_usage import FeatureIndex
from ._shared import (
    AzureTokenProvider,
    _attach_prompt_cache_breakpoint,  # pyright: ignore[reportPrivateUsage]
    _get_openai_metadata,  # pyright: ignore[reportPrivateUsage]
    _is_mp3_media_type,  # pyright: ignore[reportPrivateUsage]
    _openai_additional_properties,  # pyright: ignore[reportPrivateUsage]
    load_openai_service_settings,
    maybe_append_azure_endpoint_guidance,
)

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover
if sys.version_info >= (3, 12):
    from typing import override  # pragma: no cover
else:
    from typing_extensions import override  # pragma: no cover

_prompt_cache_options_supported = hasattr(response_create_params, "PromptCacheOptions")


class _PromptCacheOptions(TypedDict, total=False):
    mode: Literal["implicit", "explicit"]
    ttl: Literal["30m"]


if TYPE_CHECKING:
    from agent_framework._sessions import AgentSession
    from azure.core.credentials import TokenCredential
    from azure.core.credentials_async import AsyncTokenCredential

    AzureCredentialTypes = TokenCredential | AsyncTokenCredential

logger = logging.getLogger("agent_framework.openai")

_MODEL_OUTPUT_KIND_KEY = "model_output_kind"
_MODEL_OUTPUT_REFUSAL = "refusal"
_TERMINAL_RESPONSE_STATUSES: Final[frozenset[str]] = frozenset({"completed", "failed", "incomplete", "cancelled"})
_TERMINAL_RESPONSE_EVENT_TYPES: Final[frozenset[str]] = frozenset({
    "response.completed",
    "response.incomplete",
    "response.failed",
})


def _has_local_function_call(contents: Sequence[Content]) -> bool:
    return any(
        content.type == "function_call" and not content.informational_only and not content.hosted
        for content in contents
    )


def _has_blocked_azure_content_filter(response: Any) -> bool:
    """Return whether an Azure Responses extension explicitly marks a filter result blocked."""
    content_filters: Any = getattr(response, "content_filters", None)
    if not isinstance(content_filters, Sequence) or isinstance(content_filters, (str, bytes, bytearray)):
        model_extra = getattr(response, "model_extra", None)
        content_filters = None
        if isinstance(model_extra, Mapping):
            content_filters = cast(Mapping[str, Any], model_extra).get("content_filters")
    if not isinstance(content_filters, Sequence) or isinstance(content_filters, (str, bytes, bytearray)):
        return False

    for content_filter in cast(Sequence[Any], content_filters):
        if isinstance(content_filter, Mapping):
            blocked: Any = cast(Mapping[str, Any], content_filter).get("blocked")
        else:
            blocked = getattr(content_filter, "blocked", None)
        if blocked is True:
            return True
    return False


def _responses_invalidation_reason(response: Any) -> str | None:
    """Return why a terminal Responses API response invalidates its local calls, if it does.

    A ``failed`` or ``cancelled`` response did not finish, and a function call item that is still ``in_progress`` or
    ``incomplete`` was cut off. Shell call items are not checked here because their status reports whether the command
    ran, not whether the call is complete. A content filter stop, including an explicit Azure blocked entry, is
    treated as invalidation by policy because the protocol does not say which earlier output items the filter allowed.
    Other ``incomplete`` responses, such as an output token limit, keep their completed calls.
    """
    status = getattr(response, "status", None)
    if status in ("failed", "cancelled"):
        return f"the response {status}"
    if getattr(getattr(response, "incomplete_details", None), "reason", None) == "content_filter":
        return "a content filter stopped the response"
    if _has_blocked_azure_content_filter(response):
        return "an Azure content filter blocked the response"
    for item in getattr(response, "output", None) or ():
        item_status = getattr(item, "status", None)
        if getattr(item, "type", None) == "function_call" and item_status in ("in_progress", "incomplete"):
            return f"a function call item is {item_status}"
    return None


class _ResponsesStreamInvalidationGuard:
    """Raise ``ResponseInvalidatedException`` when a stream invalidates local calls it already exposed."""

    def __init__(self) -> None:
        self._local_call_exposed = False
        self._terminal_seen = False

    def observe(self, event: Any, update: ChatResponseUpdate) -> None:
        if _has_local_function_call(update.contents):
            self._local_call_exposed = True
        event_type = getattr(event, "type", None)
        if event_type in _TERMINAL_RESPONSE_EVENT_TYPES or (
            event_type == "response.created" and event.response.status in _TERMINAL_RESPONSE_STATUSES
        ):
            self._terminal_seen = True
            if self._local_call_exposed and (reason := _responses_invalidation_reason(event.response)) is not None:
                raise ResponseInvalidatedException(
                    f"OpenAI invalidated partial response output because {reason}; "
                    "local function calls must not execute."
                )

    def finish(self) -> None:
        if self._local_call_exposed and not self._terminal_seen:
            raise ResponseInvalidatedException(
                "OpenAI invalidated partial response output because the stream ended without a terminal event; "
                "local function calls must not execute."
            )


def _raise_if_response_invalidated(response: Any, chat_response: ChatResponse) -> None:
    if response.status not in _TERMINAL_RESPONSE_STATUSES:
        return
    if not any(_has_local_function_call(message.contents) for message in chat_response.messages):
        return
    if (reason := _responses_invalidation_reason(response)) is not None:
        raise ResponseInvalidatedException(
            f"OpenAI invalidated partial response output because {reason}; local function calls must not execute."
        )


class _OpenAIResponseStreamError(RuntimeError):
    """Retain the provider metadata from a flat Responses API error event."""

    def __init__(self, event: ResponseErrorEvent) -> None:
        self.event = event
        self.code = event.code
        self.message = event.message
        self.param = event.param
        error_details = event.message
        if event.code:
            error_details = f"{event.code}: {error_details}"
        if event.param:
            error_details = f"{error_details} (parameter: {event.param})"
        super().__init__(f"OpenAI streaming error: {error_details}")

    def __reduce__(self) -> tuple[type[_OpenAIResponseStreamError], tuple[ResponseErrorEvent], dict[str, Any]]:
        return type(self), (self.event,), self.__dict__


def _is_refusal_text_content(content: Content) -> bool:
    return (
        content.type == "text"
        and get_namespaced_value(
            content.additional_properties,
            "core",
            _MODEL_OUTPUT_KIND_KEY,
            content.additional_properties.get(_MODEL_OUTPUT_KIND_KEY),
        )
        == _MODEL_OUTPUT_REFUSAL
    )


def _refusal_additional_properties() -> dict[str, Any]:
    """Return the generic refusal marker plus its legacy compatibility form."""
    return {
        "core": {_MODEL_OUTPUT_KIND_KEY: _MODEL_OUTPUT_REFUSAL},
        _MODEL_OUTPUT_KIND_KEY: _MODEL_OUTPUT_REFUSAL,
    }


DEFAULT_AZURE_OPENAI_RESPONSES_API_VERSION = "preview"

OPENAI_SHELL_ENVIRONMENT_KEY = "openai.responses.shell.environment"
OPENAI_SHELL_OUTPUT_TYPE_KEY = "openai.responses.shell.output_type"
OPENAI_LOCAL_SHELL_CALL_ITEM_ID_KEY = "openai.responses.local_shell.call_item_id"
OPENAI_LOCAL_SHELL_COMMAND_PARTS_KEY = "openai.local_shell_command_parts"
OPENAI_SHELL_OUTPUT_TYPE_SHELL_CALL = "shell_call_output"
OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL = "local_shell_call_output"
_OPENAI_COMPUTER_ACTION_FORMAT_KEY = "computer_action_format"
_OPENAI_CONTENT_TYPE_KEY = "content_type"
_OPENAI_IMAGE_DETAIL_KEY = "image_detail"
_OPENAI_ITEM_ID_KEY = "item_id"
_OPENAI_LOGPROBS_KEY = "logprobs"
_OPENAI_REASONING_TEXT_KEY = "reasoning_text"
_OPENAI_SEARCH_QUERIES_KEY = "search_queries"
_OPENAI_SHELL_ENVIRONMENT_NAMESPACE_KEY = "shell_environment"
_OPENAI_SHELL_OUTPUT_TYPE_NAMESPACE_KEY = "shell_output_type"
_OPENAI_LOCAL_SHELL_CALL_ITEM_ID_NAMESPACE_KEY = "local_shell_call_item_id"
_OPENAI_LOCAL_SHELL_COMMAND_PARTS_NAMESPACE_KEY = "local_shell_command_parts"
_AZURE_AI_SEARCH_CALL_OUTPUT_TYPE = "azure_ai_search_call_output"
_AZURE_AI_SEARCH_OUTPUT_EVENT_TYPES = {"response.output_item.added", "response.output_item.done"}
_AZURE_AI_SEARCH_OUTPUT_EVENT_PREFIX = "response.azure_ai_search_call_output."


def _set_responses_stream_part_ids(contents: Sequence[Content]) -> None:
    """Translate Responses wire coordinates into opaque core merge keys."""
    for content in contents:
        if content.type not in ("text", "text_reasoning"):
            continue
        properties = content.additional_properties
        item_id = get_namespaced_value(properties, "openai", _OPENAI_ITEM_ID_KEY)
        if not isinstance(item_id, str) or not item_id:
            continue
        for index_key in ("summary_index", "content_index"):
            part_index = get_namespaced_value(properties, "openai", index_key)
            if type(part_index) is int:
                properties["core"] = {
                    **properties.get("core", {}),
                    "stream_part_id": json.dumps(("openai", item_id, index_key, part_index), separators=(",", ":")),
                }
                break


def _provider_status(value: Any) -> str | None:
    """Return a provider status only when the SDK supplied a concrete string."""
    return value if isinstance(value, str) else None


# Internal marker emitted by `_prepare_content_for_openai` for an
# `mcp_server_tool_result` Content. The Responses API expects an `mcp_call`
# input item to carry both arguments and output as one item, so result
# Contents cannot be serialized standalone. `_prepare_messages_for_openai`
# coalesces these markers into the most recent matching `mcp_call` input
# item before returning, dropping any that are unmatched.
_AF_MCP_PENDING_OUTPUT_KEY = "__af_pending_mcp_result__"
_AF_SEARCH_CONTENT_KEY = "__af_search_content__"
_SEARCH_ITEM_TYPES = {"file_search": "file_search_call", "web_search": "web_search_call"}
_SEARCH_ITEM_STATUSES = frozenset({"in_progress", "searching", "completed", "incomplete", "failed"})


class OpenAIContinuationToken(ContinuationToken):
    """Continuation token for OpenAI Responses API background operations."""

    response_id: str
    """OpenAI Responses API response ID."""


# region OpenAI Responses Options TypedDict


class ReasoningOptions(TypedDict, total=False):
    """Configuration options for reasoning models (gpt-5, o-series).

    See: https://platform.openai.com/docs/guides/reasoning
    """

    effort: Literal["none", "low", "medium", "high", "xhigh", "max"]
    """The effort level for reasoning. Higher effort means more reasoning tokens."""

    summary: Literal["auto", "concise", "detailed"]
    """How to summarize reasoning in the response."""


class StreamOptions(TypedDict, total=False):
    """Options for streaming responses."""

    include_usage: bool
    """Whether to include usage statistics in stream events."""


ResponseFormatT = TypeVar("ResponseFormatT", bound=BaseModel | None, default=None)


class OpenAIChatOptions(ChatOptions[ResponseFormatT], Generic[ResponseFormatT], total=False):
    """OpenAI Responses API-specific chat options.

    Extends ChatOptions with options specific to OpenAI's Responses API.
    These options provide fine-grained control over response generation,
    reasoning, and API behavior.

    See: https://platform.openai.com/docs/api-reference/responses/create
    """

    # Responses API-specific parameters

    include: list[str]
    """Additional output data to include in the response.
    Supported values include:
    - 'web_search_call.action.sources'
    - 'code_interpreter_call.outputs'
    - 'file_search_call.results'
    - 'message.input_image.image_url'
    - 'message.output_text.logprobs'
    - 'reasoning.encrypted_content'
    """

    max_tool_calls: int
    """Maximum number of total calls to built-in tools in a response."""

    prompt: dict[str, Any]
    """Reference to a prompt template and its variables.
    Learn more: https://platform.openai.com/docs/guides/text#reusable-prompts"""

    prompt_cache_key: str
    """Used by OpenAI to cache responses for similar requests.
    Replaces the deprecated 'user' field for caching purposes."""

    prompt_cache_retention: Literal["24h"]
    """Retention policy for prompt cache. Set to '24h' for extended caching."""

    prompt_cache_options: _PromptCacheOptions
    """Request-wide prompt cache policy for GPT-5.6 and later models.
    Set mode to 'explicit' to use only the breakpoints set on content parts via
    ``Content.additional_properties["prompt_cache_breakpoint"]``.
    Sending this option requires openai 2.45.0 or later.
    See: https://developers.openai.com/api/docs/guides/prompt-caching#prompt-cache-breakpoints"""

    reasoning: ReasoningOptions
    """Configuration for reasoning models (gpt-5, o-series).
    See: https://platform.openai.com/docs/guides/reasoning"""

    verbosity: Literal["low", "medium", "high"]
    """Output verbosity for GPT-5 family models. Lower values yield shorter responses.
    Translated to ``text.verbosity`` when sent to the Responses API.
    See: https://developers.openai.com/cookbook/examples/gpt-5/gpt-5_new_params_and_tools#1-verbosity-parameter"""

    safety_identifier: str
    """A stable identifier for detecting policy violations.
    Recommend hashing username/email to avoid sending identifying info."""

    service_tier: Literal["auto", "default", "flex", "priority"]
    """Processing type for serving the request.
    - 'auto': Use project settings
    - 'default': Standard pricing/performance
    - 'flex': Flexible processing
    - 'priority': Priority processing"""

    stream_options: StreamOptions
    """Options for streaming responses. Only set when stream=True."""

    top_logprobs: int
    """Number of most likely tokens (0-20) to return at each position."""

    truncation: Literal["auto", "disabled"]
    """Truncation strategy for model response.
    - 'auto': Truncate from beginning if exceeds context
    - 'disabled': Fail with 400 error if exceeds context"""

    background: bool
    """Whether to run the model response in the background.
    When True, the response returns immediately with a continuation token
    that can be used to poll for the result.
    See: https://platform.openai.com/docs/guides/background"""

    continuation_token: OpenAIContinuationToken
    """Token for resuming or polling a long-running background operation.
    Pass the ``continuation_token`` from a previous response to poll for
    completion or resume a streaming response."""


OpenAIChatOptionsT = TypeVar(
    "OpenAIChatOptionsT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="OpenAIChatOptions",
    covariant=True,
)


# endregion


# region Helpers


@asynccontextmanager
async def _open_event_stream(raw_response: Any) -> AsyncGenerator[Any]:
    """Yield the event stream for a raw streaming response.

    Normally ``raw_response`` is the SDK's raw-response wrapper, whose ``.parse()``
    returns the event stream as an async context manager so the underlying socket is
    closed deterministically.

    A telemetry instrumentor can replace that wrapper with one of its own that is
    itself the async iterator and exposes neither ``.parse()`` nor ``.headers`` -- for
    example the ``AsyncStreamWrapper`` installed by ``azure-ai-projects`` when
    ``AZURE_EXPERIMENTAL_ENABLE_GENAI_TRACING`` is enabled. That wrapper still holds
    the unparsed raw response (its ``stream_async_iter``), because
    ``with_raw_response.create()`` routes through the instrumented ``create``.

    Parse that inner raw response and hand it back to the wrapper, so the wrapper
    stays in the iteration path and keeps recording telemetry while we iterate real
    events. Iterating the wrapper as-is would fail, since the unparsed raw response
    is not an async iterator.

    Args:
        raw_response: The object returned by a ``with_raw_response`` streaming call.

    Yields:
        The object to iterate for streaming events.
    """
    parse = getattr(raw_response, "parse", None)
    if callable(parse):
        async with cast("Any", parse()) as stream:
            yield stream
        return

    # Telemetry wrapper: parse the raw response it wraps, in place.
    inner = getattr(raw_response, "stream_async_iter", None)
    inner_parse = getattr(inner, "parse", None)
    if callable(inner_parse):
        async with cast("Any", inner_parse()) as stream:
            raw_response.stream_async_iter = stream
            yield raw_response
        return

    # Already an event stream (or an unrecognized wrapper): iterate it directly.
    yield raw_response


# The three input-content parts a `function_call_output.output` list can carry. Named so the
# mapper takes a concrete type rather than `Any`.
ResponseFunctionCallOutputPart: TypeAlias = ResponseInputText | ResponseInputImage | ResponseInputFile


def _output_part_field(part: ResponseFunctionCallOutputPart | Mapping[str, Any], name: str) -> Any:
    """Read a field from an output part, which may be an SDK model or a plain mapping."""
    if isinstance(part, Mapping):
        return part.get(name)
    return getattr(part, name, None)


def _media_type_from_uri(uri: str) -> str | None:
    """Best-effort media type for a URI part, so `from_uri` is not left untyped."""
    if uri.startswith("data:"):
        declared = uri[5:].split(";", 1)[0].split(",", 1)[0]
        return declared or None
    guessed, _ = mimetypes.guess_type(uri.split("?", 1)[0])
    return guessed


def _decode_base64_file_data(file_data: str) -> bytes | None:
    """Decode a base64 ``file_data`` payload, tolerating a data-URI prefix."""
    payload = file_data.split(",", 1)[1] if file_data.startswith("data:") else file_data
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        logger.debug("function_call_output file_data was not valid base64; keeping it as text.")
        return None


def _guess_media_type(filename: str | None, fallback: str | None = "application/octet-stream") -> str | None:
    """Best-effort media type from a filename.

    ``from_data`` requires one, so inline payloads keep the octet-stream fallback. A hosted-file
    reference does not, so that caller passes ``fallback=None`` rather than assert a type it
    does not know.
    """
    if filename:
        guessed, _ = mimetypes.guess_type(filename)
        if guessed:
            return guessed
    return fallback


# Per-request dedup state for output items and text annotations, carried in the parse `options` mapping
# rather than on `_parse_chunk_from_openai`'s signature.
#
# Adding a parameter would break released `agent-framework-foundry` wheels: they pin
# `agent-framework-openai>=1.14.2,<2` and implement the older signature, so a user who upgrades
# only this package would hit `TypeError` on every streaming request. Raising the Foundry floor
# cannot retract a constraint that already shipped, so the signature has to stay byte-identical.
# `options` here is the validated *parse* context, not the outbound request body -- the request is
# built from a separate `run_options` dict -- so a private key cannot leak to the service.
_SEEN_FUNCTION_CALL_OUTPUT_IDS_OPTION = "__agent_framework_seen_function_call_output_ids"
_SEEN_TEXT_ANNOTATION_KEYS_OPTION = "__agent_framework_seen_text_annotation_keys"
_VALIDATE_RESPONSE_FORMAT_OPTION = "__agent_framework_validate_response_format"


def _pairable_function_call_output_call_id(item: ResponseFunctionToolCallOutputItem) -> str | None:
    """Return the ``call_id`` this item can be paired on, or ``None`` when it has no usable result.

    Explicitly in-progress outputs must not claim the deduplication id, even when they carry empty
    or partial output. Completed empty outputs remain valid. Blank ``call_id`` values are also rejected:
    unpairable results are dropped by transports or re-sent as invalid ``function_call_output`` input
    items on the next turn.

    Returning the id rather than a bool threads the validated value to the parse instead of making
    it re-derive one. ``call_id`` is ``Optional[str]`` on the SDK model, so re-reading it there
    would need a narrowing this function has already done.
    """
    # Typed as required on the SDK model, but an in-progress `.added` item can arrive without
    # it populated, so it is treated as optional at runtime.
    if item.status == "in_progress" or cast("object | None", item.output) is None:
        return None
    call_id = item.call_id
    if not call_id:
        logger.debug("Skipping function_call_output with no call_id: item_id=%s", getattr(item, "id", None))
        return None
    return call_id


def _claim_function_call_output(seen_item_ids: set[str] | None, item: Any) -> bool:
    """Claim a ``function_call_output`` item for emission; return ``False`` if already claimed.

    The Responses stream can surface the same output item on both ``response.output_item.added``
    and ``response.output_item.done``. Whichever event first carries an eligible ``output`` emits
    the result, and this test-and-set keeps the other from producing a duplicate one. Keyed on the
    item id rather than ``call_id``, which is not guaranteed to be unique forever. When no set is
    supplied the item is always claimable, so a single event parsed on its own still yields output.
    """
    if seen_item_ids is None:
        return True
    item_id = getattr(item, "id", None)
    if not isinstance(item_id, str) or not item_id:
        return True
    if item_id in seen_item_ids:
        return False
    seen_item_ids.add(item_id)
    return True


def _annotations_to_output_text(annotations: Sequence[Annotation] | None) -> list[dict[str, Any]]:
    """Convert framework `Annotation` objects to Responses API `output_text` annotation dicts.

    Citations from `file_search`, `code_interpreter` file paths, and url citations all collapse
    to `Annotation(type="citation", ...)` in the framework. The original API form is recovered
    here so assistant messages roundtrip cleanly through history forwarding.

    Each Responses API annotation dict carries at most one `start_index`/`end_index` pair, so an
    `Annotation` with multiple `annotated_regions` is fanned out into one entry per region.
    Regions missing valid integer span bounds are skipped. Source-coordinate regions
    are retained on the framework annotation but are not emitted as generated-text spans.
    """
    if not annotations:
        return []
    out: list[dict[str, Any]] = []
    for annotation in annotations:
        if annotation.get("type") != "citation":
            continue
        props = annotation.get("additional_properties") or {}
        regions = _get_annotation_text_span_regions(annotation)
        file_id = annotation.get("file_id")
        url = annotation.get("url")
        title = annotation.get("title")
        container_id = props.get("container_id")

        if container_id and file_id:
            for region in regions:
                start = region.get("start_index")
                end = region.get("end_index")
                if not (isinstance(start, int) and isinstance(end, int)):
                    continue
                entry: dict[str, Any] = {
                    "type": "container_file_citation",
                    "container_id": container_id,
                    "file_id": file_id,
                    "start_index": start,
                    "end_index": end,
                }
                if url:
                    entry["filename"] = url
                out.append(entry)
        elif url and not file_id and regions:
            for region in regions:
                start = region.get("start_index")
                end = region.get("end_index")
                if not (isinstance(start, int) and isinstance(end, int)):
                    continue
                out.append({
                    "type": "url_citation",
                    "url": url,
                    "title": title or "",
                    "start_index": start,
                    "end_index": end,
                })
        elif file_id and url:
            entry = {
                "type": "file_citation",
                "file_id": file_id,
                "filename": url,
            }
            if (idx := props.get("index")) is not None:
                entry["index"] = idx
            out.append(entry)
        elif file_id:
            entry = {
                "type": "file_path",
                "file_id": file_id,
            }
            if (idx := props.get("index")) is not None:
                entry["index"] = idx
            out.append(entry)
    return out


# endregion


# region ResponsesClient


class RawOpenAIChatClient(
    BaseChatClient[OpenAIChatOptionsT],
    Generic[OpenAIChatOptionsT],
):
    """Raw OpenAI Responses client without middleware, telemetry, or function invocation.

    Warning:
        **This class should not normally be used directly.** It does not include middleware,
        telemetry, or function invocation support that you most likely need. If you do use it,
        you should consider which additional layers to apply. There is a defined ordering that
        you should follow:

        1. **FunctionInvocationLayer** - Owns the tool/function calling loop and routes function middleware
        2. **ChatMiddlewareLayer** - Applies chat middleware per model call and stays outside telemetry
        3. **ChatTelemetryLayer** - Must stay inside chat middleware for correct per-call telemetry

        Use ``OpenAIChatClient`` instead for a fully-featured client with all layers applied.
    """

    INJECTABLE: ClassVar[set[str]] = {"client"}
    STORES_BY_DEFAULT: ClassVar[bool] = True
    SERVICE_CONTINUATION_OPTION_NAMES: ClassVar[tuple[str, ...]] = (
        "conversation_id",
        "previous_response_id",
        "conversation",
        "continuation_token",
    )
    SUPPORTS_RICH_FUNCTION_OUTPUT: ClassVar[bool] = True
    _FEATURE_USAGE_INDEX: ClassVar[int | None] = FeatureIndex.OPENAI

    # Azure OpenAI Responses API may include this header in responses naming the actual model that
    # served the request (e.g. ``gpt-5-nano-2025-08-07``), which can differ from the deployment alias
    # that the request was addressed to and that ``response.model`` reports. When present, we use it
    # as the value of ``ChatResponse.model`` / ``ChatResponseUpdate.model`` so telemetry and callers
    # see the actually served model. (Chat Completions API already returns the snapshot in
    # ``response.model``, so this header only matters for the Responses API.)
    SERVED_MODEL_HEADER: ClassVar[str] = "x-ms-served-model"

    FILE_SEARCH_MAX_RESULTS: int = 50

    @overload
    def __init__(
        self,
        model: str | None = None,
        *,
        api_key: str | SecretString | Callable[[], str | Awaitable[str]] | None = None,
        org_id: str | None = None,
        base_url: str | None = None,
        default_headers: Mapping[str, str] | None = None,
        async_client: AsyncOpenAI | None = None,
        instruction_role: str | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
        timeout: float | None = None,
    ) -> None:
        """Initialize a raw OpenAI Chat client.

        Keyword Args:
            model: Model identifier to use for the request. When not provided, the constructor
                reads ``OPENAI_CHAT_MODEL`` and then ``OPENAI_MODEL``.
            api_key: API key. When not provided explicitly, the constructor reads
                ``OPENAI_API_KEY``. A callable API key is also supported.
            org_id: OpenAI organization ID. When not provided explicitly, the constructor reads
                ``OPENAI_ORG_ID``.
            base_url: Base URL override. When not provided explicitly, the constructor reads
                ``OPENAI_BASE_URL``.
            default_headers: Additional HTTP headers.
            async_client: Pre-configured OpenAI client.
            instruction_role: Role for instruction messages (for example ``"system"``).
            compaction_strategy: Optional per-client compaction override.
            tokenizer: Optional tokenizer for compaction strategies.
            additional_properties: Additional properties stored on the client instance.
            env_file_path: Optional ``.env`` file that is checked before the process environment
                for ``OPENAI_*`` values.
            env_file_encoding: Encoding for the ``.env`` file.
            timeout: Optional timeout in seconds for requests.
        """
        ...

    @overload
    def __init__(
        self,
        model: str | None = None,
        *,
        azure_endpoint: str,
        credential: AzureCredentialTypes | AzureTokenProvider | None = None,
        api_version: str | None = None,
        api_key: str | SecretString | Callable[[], str | Awaitable[str]] | None = None,
        base_url: str | None = None,
        default_headers: Mapping[str, str] | None = None,
        async_client: AsyncAzureOpenAI | AsyncOpenAI | None = None,
        instruction_role: str | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
        timeout: float | None = None,
    ) -> None:
        """Initialize a raw OpenAI Chat client.

        Keyword Args:
            model: Model identifier to use for the request. When not provided, the constructor
                reads ``AZURE_OPENAI_CHAT_MODEL`` and then
                ``AZURE_OPENAI_MODEL``.
            azure_endpoint: Azure resource endpoint. When not provided explicitly, the constructor
                reads ``AZURE_OPENAI_ENDPOINT``.
            credential: Azure credential or token provider for Entra auth.
            api_version: Azure API version. When not provided explicitly, the constructor reads
                ``AZURE_OPENAI_API_VERSION`` and then uses the Responses default.
            api_key: API key. For Azure this can be used instead of ``AZURE_OPENAI_API_KEY`` for key
                auth. A callable token provider is also accepted,
                but ``credential`` is the preferred Azure auth surface.
            base_url: Base URL override. When not provided explicitly, the constructor reads
                ``AZURE_OPENAI_BASE_URL``. Use this instead of ``azure_endpoint`` when you want
                to pass the full ``.../openai/v1`` base URL directly.
            default_headers: Additional HTTP headers.
            async_client: Pre-configured client. Passing ``AsyncAzureOpenAI`` keeps the client on
                Azure; passing ``AsyncOpenAI`` keeps the client on OpenAI and bypasses env lookup.
            instruction_role: Role for instruction messages (for example ``"system"``).
            compaction_strategy: Optional per-client compaction override.
            tokenizer: Optional tokenizer for compaction strategies.
            additional_properties: Additional properties stored on the client instance.
            env_file_path: Optional ``.env`` file that is checked before process environment
                variables for ``AZURE_OPENAI_*`` values.
            env_file_encoding: Encoding for the ``.env`` file.
            timeout: Optional timeout in seconds for requests.
        """
        ...

    def __init__(
        self,
        model: str | None = None,
        *,
        api_key: str | SecretString | Callable[[], str | Awaitable[str]] | None = None,
        credential: AzureCredentialTypes | AzureTokenProvider | None = None,
        org_id: str | None = None,
        base_url: str | None = None,
        azure_endpoint: str | None = None,
        api_version: str | None = None,
        default_headers: Mapping[str, str] | None = None,
        async_client: AsyncOpenAI | None = None,
        instruction_role: str | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
        timeout: float | None = None,
    ) -> None:
        """Initialize a raw OpenAI Chat client.

        Keyword Args:
            model: Model identifier to use for the request. An explicit value wins over an
                injected ``AsyncAzureOpenAI`` deployment, which wins over environment variables.
                Otherwise the constructor reads ``OPENAI_CHAT_MODEL`` and then ``OPENAI_MODEL``
                for OpenAI, or ``AZURE_OPENAI_CHAT_MODEL`` and then ``AZURE_OPENAI_MODEL`` for
                Azure. An injected ``AsyncOpenAI`` client has no deployment, so the OpenAI
                variables still apply.
            api_key: API key override. For OpenAI this maps to ``OPENAI_API_KEY``.
                For Azure this can be used instead of ``AZURE_OPENAI_API_KEY`` for key
                auth. A callable token provider is also accepted for backwards compatibility,
                but ``credential`` is the preferred Azure auth surface.
            credential: Azure credential or token provider for Azure OpenAI auth. Passing this
                is an explicit Azure signal, even when ``OPENAI_API_KEY`` is also configured.
                Credential objects require the optional ``azure-identity`` package.
            org_id: OpenAI organization ID. Used only for OpenAI and resolved from
                ``OPENAI_ORG_ID`` when not provided.
            base_url: Base URL override. For OpenAI this maps to ``OPENAI_BASE_URL``.
                For Azure this may be used instead of ``azure_endpoint`` when you want
                to pass the full ``.../openai/v1`` base URL directly.
            azure_endpoint: Azure resource endpoint. When not provided explicitly, Azure
                falls back to ``AZURE_OPENAI_ENDPOINT``.
            api_version: Azure API version to use once Azure routing is selected. When
                not provided explicitly, Azure routing falls back to
                ``AZURE_OPENAI_API_VERSION`` and then the Responses default.
            default_headers: Additional HTTP headers.
            async_client: Pre-configured client. Passing ``AsyncAzureOpenAI`` keeps the client on
                Azure; passing ``AsyncOpenAI`` keeps the client on OpenAI and bypasses env lookup.
            instruction_role: Role for instruction messages (for example ``"system"``).
            compaction_strategy: Optional per-client compaction override.
            tokenizer: Optional tokenizer for compaction strategies.
            additional_properties: Additional properties stored on the client instance.
            env_file_path: Optional ``.env`` file that is checked before process environment
                variables. The same file is used for both ``OPENAI_*`` and ``AZURE_OPENAI_*``
                lookups.
            env_file_encoding: Encoding for the ``.env`` file.
            timeout: HTTP timeout in seconds for requests. When not provided, the
                OpenAI SDK default is used (connect: 5s, total: 600s).

        Notes:
            Environment resolution and routing precedence are:

            1. Explicit Azure inputs (``azure_endpoint`` or ``credential``)
            2. Explicit OpenAI API key or ``OPENAI_API_KEY``
            3. Azure environment fallback

            OpenAI routing reads ``OPENAI_API_KEY``, ``OPENAI_CHAT_MODEL``,
            ``OPENAI_MODEL``, ``OPENAI_ORG_ID``, and ``OPENAI_BASE_URL``. Azure routing
            reads ``AZURE_OPENAI_ENDPOINT``, ``AZURE_OPENAI_BASE_URL``,
            ``AZURE_OPENAI_API_KEY``, ``AZURE_OPENAI_CHAT_MODEL``,
            ``AZURE_OPENAI_MODEL``, and ``AZURE_OPENAI_API_VERSION``.
        """
        settings, client, use_azure_client = load_openai_service_settings(
            model=model,
            api_key=api_key,
            credential=credential,
            org_id=org_id,
            base_url=base_url,
            endpoint=azure_endpoint,
            api_version=api_version,
            default_azure_api_version=DEFAULT_AZURE_OPENAI_RESPONSES_API_VERSION,
            default_headers=default_headers,
            client=async_client,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
            openai_model_fields=("chat_model", "model"),
            azure_model_fields=("chat_model", "model"),
            responses_mode=True,
            timeout=timeout,
        )

        self.client = client
        self._owns_client = async_client is None
        self._client_closed = False
        self.model: str = settings.get("model") or ""

        # Store configuration for serialization
        self.org_id = settings.get("org_id") if async_client is None else None
        self.base_url = settings.get("base_url") if async_client is None else None
        self._azure_endpoint_for_error_guidance = settings.get("endpoint")
        self.azure_endpoint = settings.get("endpoint") if async_client is None else None
        self.api_version = settings.get("api_version") if async_client is None else None
        if async_client is not None:
            self.default_headers = None
        elif default_headers:
            self.default_headers: dict[str, Any] | None = {
                k: v for k, v in default_headers.items() if k != USER_AGENT_KEY
            }
        else:
            self.default_headers = None
        self.instruction_role = instruction_role
        if use_azure_client:
            self.OTEL_PROVIDER_NAME = "azure.ai.openai"  # type: ignore[misc]

        super().__init__(
            compaction_strategy=compaction_strategy,
            tokenizer=tokenizer,
            additional_properties=additional_properties,
        )

    # region Inner Methods

    async def _prepare_request(
        self,
        messages: Sequence[Message],
        options: Mapping[str, Any],
    ) -> tuple[AsyncOpenAI, dict[str, Any], dict[str, Any]]:
        """Validate options and prepare the request.

        Returns:
            Tuple of (client, run_options, validated_options).
        """
        client = self.client
        if self._FEATURE_USAGE_INDEX is not None:
            mark_feature_used(self._FEATURE_USAGE_INDEX)
        validated_options = await self._validate_options(options)
        run_options = await self._prepare_options(messages, validated_options)
        return client, run_options, validated_options

    def _handle_request_error(self, ex: Exception) -> NoReturn:
        """Convert exceptions to appropriate service exceptions. Always raises."""
        if isinstance(ex, ChatClientException):
            raise ex
        if isinstance(ex, BadRequestError) and ex.code == "content_filter":
            raise OpenAIContentFilterException(
                f"{type(self)} service encountered a content error: {ex}",
                inner_exception=ex,
            ) from ex
        raise ChatClientException(
            maybe_append_azure_endpoint_guidance(
                f"{type(self)} service failed to complete the prompt: {ex}",
                azure_endpoint=self._azure_endpoint_for_error_guidance,
            ),
            inner_exception=ex,
        ) from ex

    @override
    async def close(self) -> None:
        """Close the connector-owned SDK connection, not caller-supplied credentials."""
        if self._owns_client and not self._client_closed:
            await self.client.close()
            self._client_closed = True

    @override
    def service_url(self) -> str:
        """Get the URL of the service.

        Returns:
            The base URL of the underlying OpenAI client, or ``"Unknown"`` if there is no client.
        """
        return str(self.client.base_url) if self.client else "Unknown"

    @override
    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        options: Mapping[str, Any],
        stream: bool = False,
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        continuation_token: OpenAIContinuationToken | None = options.get("continuation_token")
        extra_headers = cast("Mapping[str, Any] | None", kwargs.get("extra_headers"))

        if stream:
            function_call_ids: dict[int, tuple[str, str]] = {}
            seen_function_call_output_ids: set[str] = set()
            seen_text_annotation_keys: set[tuple[str, int, int]] = set()
            validated_options: dict[str, Any] | None = None
            # Captured once request options are validated/prepared so the streaming finalizer can
            # still parse the aggregated response into structured output after the stream completes.
            response_format: Any | None = None

            def _finalize_with_captured_format(updates: Sequence[ChatResponseUpdate]) -> ChatResponse[Any]:
                # ResponseStream only calls the finalizer after iterating or draining `_stream()`,
                # so `response_format` has already been populated from the validated request state
                # unless request setup failed before streaming began.
                return self._finalize_response_updates(updates, response_format=response_format)

            async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                nonlocal response_format, validated_options
                invalidation_guard = _ResponsesStreamInvalidationGuard()
                if continuation_token is not None:
                    # Resume a background streaming response by retrieving with stream=True
                    client = self.client
                    if self._FEATURE_USAGE_INDEX is not None:
                        mark_feature_used(self._FEATURE_USAGE_INDEX)
                    validated_options = await self._validate_options(options)
                    validated_options[_SEEN_FUNCTION_CALL_OUTPUT_IDS_OPTION] = seen_function_call_output_ids
                    validated_options[_SEEN_TEXT_ANNOTATION_KEYS_OPTION] = seen_text_annotation_keys
                    response_format = validated_options.get("response_format")
                    try:
                        raw_stream_response = await client.responses.with_raw_response.retrieve(
                            continuation_token["response_id"],
                            stream=True,
                            extra_headers=extra_headers,
                        )
                        # Read headers defensively: telemetry instrumentors (e.g. azure-ai-projects
                        # experimental tracing) wrap the streaming response in objects that do not
                        # proxy ``.headers``. Degrade gracefully so the served-model surfacing is
                        # best-effort instead of crashing the whole call.
                        served_model = self._extract_served_model(getattr(raw_stream_response, "headers", None))
                        async with _open_event_stream(raw_stream_response) as stream_response:
                            async for chunk in stream_response:
                                if isinstance(options, dict) and (
                                    chunk.type
                                    in (
                                        "error",
                                        "response.completed",
                                        "response.incomplete",
                                        "response.failed",
                                    )
                                    or (
                                        chunk.type == "response.created"
                                        and chunk.response.status in _TERMINAL_RESPONSE_STATUSES
                                    )
                                ):
                                    # Clear the caller-owned resume token before parsing because
                                    # error parsing raises and response.created may itself be terminal.
                                    options.pop("continuation_token", None)
                                update = self._parse_chunk_from_openai(
                                    chunk,
                                    options=validated_options,
                                    function_call_ids=function_call_ids,
                                )
                                if served_model is not None:
                                    update.model = served_model
                                invalidation_guard.observe(chunk, update)
                                yield update
                        invalidation_guard.finish()
                    except Exception as ex:
                        self._handle_request_error(ex)
                else:
                    (
                        client,
                        run_options,
                        validated_options,
                    ) = await self._prepare_request(messages, options)
                    validated_options[_SEEN_FUNCTION_CALL_OUTPUT_IDS_OPTION] = seen_function_call_output_ids
                    validated_options[_SEEN_TEXT_ANNOTATION_KEYS_OPTION] = seen_text_annotation_keys
                    if extra_headers is not None:
                        run_options["extra_headers"] = dict(extra_headers)
                    used_pydantic_format = self._prepare_response_format_for_raw_request(run_options)
                    response_format = validated_options.get("response_format")
                    try:
                        raw_create_response = await client.responses.with_raw_response.create(
                            stream=True, **run_options
                        )
                        # See note above on ``raw_stream_response.headers``.
                        # Preserve the existing structured-stream model-name behavior: the SDK's former
                        # ``responses.stream(text_format=...)`` path did not expose the served-model header.
                        served_model = (
                            None
                            if used_pydantic_format
                            else self._extract_served_model(getattr(raw_create_response, "headers", None))
                        )
                        async with _open_event_stream(raw_create_response) as stream_response:
                            async for chunk in stream_response:
                                update = self._parse_chunk_from_openai(
                                    chunk,
                                    options=validated_options,
                                    function_call_ids=function_call_ids,
                                )
                                if served_model is not None:
                                    update.model = served_model
                                invalidation_guard.observe(chunk, update)
                                yield update
                        invalidation_guard.finish()
                    except Exception as ex:
                        self._handle_request_error(ex)

            return ResponseStream(_stream(), finalizer=_finalize_with_captured_format)

        # Non-streaming
        async def _get_response() -> ChatResponse:
            if continuation_token is not None:
                # Poll a background response by retrieving without stream
                client = self.client
                if self._FEATURE_USAGE_INDEX is not None:
                    mark_feature_used(self._FEATURE_USAGE_INDEX)
                validated_options = await self._validate_options(options)
                try:
                    raw_response = await client.responses.with_raw_response.retrieve(
                        continuation_token["response_id"],
                        extra_headers=extra_headers,
                    )
                    response = raw_response.parse()
                except Exception as ex:
                    self._handle_request_error(ex)
                validated_options[_VALIDATE_RESPONSE_FORMAT_OPTION] = False
                chat_response = self._parse_response_from_openai(response, validated_options)
                _raise_if_response_invalidated(response, chat_response)
                # See note above on ``raw_stream_response.headers``.
                served_model = self._extract_served_model(getattr(raw_response, "headers", None))
                if served_model is not None:
                    chat_response.model = served_model
                # Once the background response completes, drop the continuation_token from
                # the caller's options dict. FunctionInvocationLayer reuses the same dict
                # across tool-loop iterations, so leaving it in place makes the next iteration
                # retrieve the same completed response again instead of POSTing tool results
                # (issue #5394). Keep `background` so subsequent iterations still create
                # background responses.
                if chat_response.continuation_token is None and isinstance(options, dict):
                    options.pop("continuation_token", None)
                return chat_response
            client, run_options, validated_options = await self._prepare_request(messages, options)
            if extra_headers is not None:
                run_options["extra_headers"] = dict(extra_headers)
            self._prepare_response_format_for_raw_request(run_options)
            try:
                raw_response = await client.responses.with_raw_response.create(stream=False, **run_options)
                response = raw_response.parse()
            except Exception as ex:
                self._handle_request_error(ex)
            chat_response = self._parse_response_from_openai(response, options=validated_options)
            _raise_if_response_invalidated(response, chat_response)
            # See note above on ``raw_stream_response.headers``.
            served_model = self._extract_served_model(getattr(raw_response, "headers", None))
            if served_model is not None:
                chat_response.model = served_model
            return chat_response

        return _get_response()

    @override
    def _finalize_response_updates(
        self,
        updates: Sequence[ChatResponseUpdate],
        *,
        response_format: Any | None = None,
    ) -> ChatResponse[Any]:
        """Finalize streamed updates and add post-stream Azure AI Search citation metadata."""
        self._enrich_streamed_azure_ai_search_citations(updates)
        self._enrich_mcp_search_citations([content for update in updates for content in update.contents])
        # A filtered response can contain intentionally truncated JSON. Preserve its terminal
        # outcome rather than parsing the text as structured output.
        final_finish_reason = next(
            (update.finish_reason for update in reversed(updates) if update.finish_reason is not None),
            None,
        )
        has_content_filter = final_finish_reason == "content_filter"
        pydantic_response_format: type[BaseModel] | None = None
        if isinstance(response_format, type) and issubclass(response_format, BaseModel):
            pydantic_response_format = response_format
        parsed_response: ParsedResponse[BaseModel] | None = None
        if pydantic_response_format is not None and not has_content_filter:
            try:
                parsed_response = self._parse_terminal_response_from_updates(updates, pydantic_response_format)
            except Exception as ex:
                self._handle_request_error(ex)
        has_no_sdk_structured_value = parsed_response is not None and parsed_response.output_parsed is None
        response_format_for_finalization = cast(
            "type[BaseModel] | Mapping[str, Any] | None",
            None
            if pydantic_response_format is not None and (has_content_filter or has_no_sdk_structured_value)
            else response_format,
        )
        try:
            response = super()._finalize_response_updates(
                updates,
                response_format=response_format_for_finalization,
            )
        except Exception as ex:
            if pydantic_response_format is not None:
                self._handle_request_error(ex)
            raise
        if pydantic_response_format is not None and not has_content_filter:
            if parsed_response is not None:
                response = self._retain_parsed_response_value(response, parsed_response, pydantic_response_format)
            elif not self._is_incomplete_terminal_update(self._get_terminal_response_update(updates)):
                try:
                    # Preserve eager validation for stream fixtures without a terminal response snapshot.
                    _ = response.value
                except Exception as ex:
                    self._handle_request_error(ex)
        self._mark_completed_computer_calls([content for message in response.messages for content in message.contents])
        message_logprobs: list[list[Any]] = []
        current_message_id: str | None = None
        current_author_name: str | None = None
        current_role: str | None = None
        for update in updates:
            is_new_message = (
                not message_logprobs
                or (update.message_id and current_message_id and current_message_id != update.message_id)
                or (update.author_name and current_author_name and current_author_name != update.author_name)
                or (update.role and current_role != update.role)
            )
            if is_new_message:
                message_logprobs.append([])
                current_message_id = None
                current_author_name = None
                current_role = "assistant"
            if update.message_id:
                current_message_id = update.message_id
            if update.author_name is not None:
                current_author_name = update.author_name
            if update.role is not None:
                current_role = update.role
            for content in update.contents:
                if content.type != "text":
                    continue
                content_logprobs = _get_openai_metadata(
                    content.additional_properties,
                    _OPENAI_LOGPROBS_KEY,
                    "logprobs",
                    default=[],
                )
                if isinstance(content_logprobs, list):
                    message_logprobs[-1].extend(cast("list[Any]", content_logprobs))
        for message, logprobs in zip(response.messages, message_logprobs):
            if not logprobs or message.role != "assistant":
                continue
            assistant_text = next(
                (
                    content
                    for content in message.contents
                    if content.type == "text" and not _is_refusal_text_content(content)
                ),
                None,
            )
            if assistant_text is not None:
                assistant_text.additional_properties = merge_additional_properties(
                    assistant_text.additional_properties,
                    _openai_additional_properties(
                        {_OPENAI_LOGPROBS_KEY: logprobs},
                        legacy={"logprobs": logprobs},
                    ),
                )
        return response

    @classmethod
    def _extract_served_model(cls, headers: Any) -> str | None:
        """Return the Azure OpenAI ``x-ms-served-model`` response header value when present.

        Azure OpenAI Responses API returns the deployment alias in ``response.model`` but the actual
        snapshot served via the ``x-ms-served-model`` response header (e.g. ``gpt-5-nano-2025-08-07``
        vs deployment alias ``gpt-5-nano``). When present, the served snapshot is the source of truth
        for observability and downstream callers. Empty/whitespace-only header values are rejected
        here so every caller can simply check ``if served_model is not None``.
        """
        if headers is None:
            return None
        served_model = headers.get(cls.SERVED_MODEL_HEADER)
        if isinstance(served_model, str):
            stripped = served_model.strip()
            if stripped:
                return stripped
        return None

    def _prepare_response_and_text_format(
        self,
        *,
        response_format: Any,
        text_config: MutableMapping[str, Any] | None,
    ) -> tuple[type[BaseModel] | None, dict[str, Any] | None]:
        """Normalize response_format into Responses text configuration and parse target."""
        if text_config is not None and not isinstance(text_config, MutableMapping):
            raise ChatClientInvalidRequestException("text must be a mapping when provided.")
        text_config = cast(dict[str, Any], text_config) if isinstance(text_config, MutableMapping) else None

        if response_format is None:
            return None, text_config

        if isinstance(response_format, type) and issubclass(response_format, BaseModel):
            if text_config and "format" in text_config:
                raise ChatClientInvalidRequestException("response_format cannot be combined with explicit text.format.")
            return response_format, text_config

        if isinstance(response_format, Mapping):
            format_config = self._convert_response_format(cast("Mapping[str, Any]", response_format))
            if text_config is None:
                text_config = {}
            elif "format" in text_config and text_config["format"] != format_config:
                raise ChatClientInvalidRequestException("Conflicting response_format definitions detected.")
            text_config["format"] = format_config
            return None, text_config

        raise ChatClientInvalidRequestException("response_format must be a Pydantic model or mapping.")

    def _prepare_response_format_for_raw_request(self, run_options: dict[str, Any]) -> bool:
        """Move the SDK's Pydantic format into the request schema without eager parsing."""
        if (text_format := run_options.pop("text_format", None)) is None:
            return False

        # Keep the request schema identical to the one used by responses.parse/stream, but let
        # the client inspect the terminal response before validating structured output.
        from openai.lib._parsing._responses import type_to_text_format_param

        text_config = dict(run_options.get("text") or {})
        text_config["format"] = type_to_text_format_param(text_format)
        run_options["text"] = text_config
        return True

    def _parse_response_with_format(
        self,
        response: OpenAIResponse,
        response_format: type[BaseModel],
    ) -> ParsedResponse[BaseModel]:
        """Use the SDK parser so its selected model and parsed content are retained."""
        from openai.lib._parsing._responses import parse_response, parse_text

        if "phase" in signature(parse_text).parameters:
            return parse_response(text_format=response_format, input_tools=None, response=response)

        # Older supported SDKs lack phase-aware parsing. Exclude commentary-only messages
        # while parsing, then merge the parsed outputs back into the complete response.
        original_outputs = response.output or []
        parseable_outputs = [
            output
            for output in original_outputs
            if output.type != "message" or getattr(output, "phase", None) in (None, "final_answer")
        ]
        if len(parseable_outputs) == len(original_outputs):
            return parse_response(text_format=response_format, input_tools=None, response=response)

        unparsed_outputs = [
            output
            for output in original_outputs
            if output.type == "message" and getattr(output, "phase", None) not in (None, "final_answer")
        ]
        parsed_response = parse_response(
            text_format=response_format,
            input_tools=None,
            response=response.model_copy(update={"output": parseable_outputs}),
        )
        parsed_outputs = iter(parsed_response.output)
        unparsed_response = parse_response(
            text_format=Omit(),
            input_tools=None,
            response=response.model_copy(update={"output": unparsed_outputs}),
        )
        unparsed_output_items = iter(unparsed_response.output)
        merged_outputs = [
            next(parsed_outputs)
            if output.type != "message" or getattr(output, "phase", None) in (None, "final_answer")
            else next(unparsed_output_items)
            for output in original_outputs
        ]
        return parsed_response.model_copy(update={"output": merged_outputs})

    @staticmethod
    def _retain_parsed_response_value(
        response: ChatResponse[Any],
        parsed_response: ParsedResponse[BaseModel],
        response_format: type[BaseModel],
    ) -> ChatResponse[Any]:
        """Keep the SDK-selected model instead of lazily parsing concatenated stream text."""
        parsed_value = parsed_response.output_parsed
        if parsed_value is None:
            return response
        response._value = parsed_value  # pyright: ignore[reportPrivateUsage]  # Retain aggregation state on this response.
        response._value_parsed = True  # pyright: ignore[reportPrivateUsage]
        response._response_format = response_format  # pyright: ignore[reportPrivateUsage]
        return response

    @staticmethod
    def _get_terminal_response_update(updates: Sequence[ChatResponseUpdate]) -> ChatResponseUpdate | None:
        """Get the last update that carries a terminal Responses API event."""
        return next(
            (
                update
                for update in reversed(updates)
                if getattr(update.raw_representation, "type", None)
                in ("response.completed", "response.incomplete", "response.failed")
            ),
            None,
        )

    @staticmethod
    def _is_incomplete_terminal_update(update: ChatResponseUpdate | None) -> bool:
        """Check whether the response was cut off, so its structured output may be truncated."""
        return update is not None and getattr(update.raw_representation, "type", None) == "response.incomplete"

    def _parse_terminal_response_from_updates(
        self,
        updates: Sequence[ChatResponseUpdate],
        response_format: type[BaseModel],
    ) -> ParsedResponse[BaseModel] | None:
        """Parse and retain the terminal SDK response on its event for outer finalizers.

        An incomplete response can hold truncated JSON. If it does not validate, return ``None`` so the
        error is raised when the caller reads ``value`` instead of discarding the partial response.
        """
        terminal_update = self._get_terminal_response_update(updates)
        if terminal_update is None:
            return None

        terminal_event = terminal_update.raw_representation
        terminal_response = getattr(terminal_event, "response", None)
        if isinstance(terminal_response, ParsedResponse):
            return cast("ParsedResponse[BaseModel]", terminal_response)
        if not isinstance(terminal_response, OpenAIResponse):
            return None

        try:
            parsed_response = self._parse_response_with_format(terminal_response, response_format)
        except ValidationError:
            if self._is_incomplete_terminal_update(terminal_update):
                return None
            raise
        if isinstance(terminal_event, BaseModel):
            terminal_update.raw_representation = terminal_event.model_copy(update={"response": parsed_response})
        return parsed_response

    def _convert_response_format(self, response_format: Mapping[str, Any]) -> dict[str, Any]:
        """Convert Chat style response_format into Responses text format config."""
        if "format" in response_format and isinstance(response_format["format"], Mapping):
            return dict(cast("Mapping[str, Any]", response_format["format"]))

        format_type = response_format.get("type")
        if format_type == "json_schema":
            schema_section = response_format.get("json_schema", response_format)
            if not isinstance(schema_section, Mapping):
                raise ChatClientInvalidRequestException("json_schema response_format must be a mapping.")
            schema_section_typed = cast("Mapping[str, Any]", schema_section)
            schema: Any = schema_section_typed.get("schema")
            if schema is None:
                raise ChatClientInvalidRequestException("json_schema response_format requires a schema.")
            name: str = str(
                schema_section_typed.get("name")
                or schema_section_typed.get("title")
                or (cast("Mapping[str, Any]", schema).get("title") if isinstance(schema, Mapping) else None)
                or "response"
            )
            format_config: dict[str, Any] = {
                "type": "json_schema",
                "name": name,
                "schema": schema,
            }
            if "strict" in schema_section:
                format_config["strict"] = schema_section["strict"]
            if "description" in schema_section and schema_section["description"] is not None:
                format_config["description"] = schema_section["description"]
            return format_config

        if format_type in {"json_object", "text"}:
            return {"type": format_type}

        # Handle raw JSON schemas (e.g. {"type": "object", "properties": {...}})
        # by wrapping them in the expected json_schema envelope.
        # Detect by checking for JSON Schema primitive types or known schema keywords.
        json_schema_keywords = {"properties", "anyOf", "oneOf", "allOf", "$ref", "$defs"}
        json_schema_primitive_types = {"object", "array", "string", "number", "integer", "boolean", "null"}
        if format_type in json_schema_primitive_types or (
            format_type is None and any(k in response_format for k in json_schema_keywords)
        ):
            schema = dict(response_format)
            if schema.get("type") == "object" and "additionalProperties" not in schema:
                schema["additionalProperties"] = False
            # Pop title from schema since OpenAI strict mode rejects unknown keys;
            # use it as the schema name in the envelope instead.
            name = str(schema.pop("title", None) or "response")
            return {
                "type": "json_schema",
                "name": name,
                "schema": schema,
                "strict": True,
            }

        raise ChatClientInvalidRequestException("Unsupported response_format provided for Responses client.")

    def _get_conversation_id(
        self, response: OpenAIResponse | ParsedResponse[BaseModel], store: bool | None
    ) -> str | None:
        """Get the conversation ID from the response if store is True."""
        if store is False:
            return None
        # If conversation ID exists, it means that we operate with conversation
        # so we use conversation ID as input and output.
        if response.conversation and response.conversation.id:
            return response.conversation.id
        # If conversation ID doesn't exist, we operate with responses
        # so we use response ID as input and output.
        return response.id

    # region Prep methods

    def _prepare_tools_for_openai(
        self,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None,
    ) -> list[Any]:
        """Prepare tools for the OpenAI Responses API.

        Converts FunctionTool to Responses API format. Shell-enabled FunctionTools
        with explicit shell environment metadata are mapped to OpenAI shell tools.
        All other tools pass through unchanged.

        Args:
            tools: A single tool or sequence of tools to prepare.

        Returns:
            List of tool parameters ready for the OpenAI API.
        """
        tools_list = normalize_tools(tools)
        if not tools_list:
            return []
        response_tools: list[Any] = []
        for tool_item in tools_list:
            if isinstance(tool_item, FunctionTool) and tool_item.kind == SHELL_TOOL_KIND_VALUE:
                shell_env = _get_openai_metadata(
                    tool_item.additional_properties,
                    _OPENAI_SHELL_ENVIRONMENT_NAMESPACE_KEY,
                    OPENAI_SHELL_ENVIRONMENT_KEY,
                )
                response_tools.append(
                    FunctionShellToolParam(
                        type="shell",
                        environment=shell_env,
                    )
                )
                continue
            if isinstance(tool_item, FunctionTool):
                params = tool_item.parameters()
                params["additionalProperties"] = False
                response_tools.append(
                    FunctionToolParam(
                        name=tool_item.name,
                        parameters=params,
                        strict=False,
                        type="function",
                        description=tool_item.description,
                    )
                )
            else:
                # Pass through all other tools (dicts, SDK types) unchanged
                response_tools.append(tool_item)
        return response_tools

    def _get_local_shell_tool_name(
        self,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None,
    ) -> str | None:
        """Return the name of the configured local shell tool function, if any."""
        for tool_item in normalize_tools(tools):
            if not isinstance(tool_item, FunctionTool):
                continue
            if tool_item.kind != SHELL_TOOL_KIND_VALUE:
                continue
            shell_env = _get_openai_metadata(
                tool_item.additional_properties,
                _OPENAI_SHELL_ENVIRONMENT_NAMESPACE_KEY,
                OPENAI_SHELL_ENVIRONMENT_KEY,
            )
            if isinstance(shell_env, Mapping) and shell_env.get("type") == "local":  # type: ignore[typeddict-item]
                return tool_item.name
        return None

    # region Hosted Tool Factory Methods

    @staticmethod
    def get_computer_tool() -> dict[str, Literal["computer"]]:
        """Create a computer tool configuration for the Responses API.

        The application executes the returned actions and sends a
        ``Content.from_computer_tool_result`` with a screenshot. Safety checks
        must be reviewed and acknowledged explicitly before execution.
        """
        return {"type": "computer"}

    @staticmethod
    def get_code_interpreter_tool(
        *,
        file_ids: list[str] | None = None,
        container: Literal["auto"] | CodeInterpreterContainerCodeInterpreterToolAuto = "auto",
    ) -> Any:
        """Create a code interpreter tool configuration for the Responses API.

        Keyword Args:
            file_ids: List of file IDs to make available to the code interpreter.
            container: Container configuration. Use "auto" for automatic container management,
                or provide a TypedDict with custom container settings.

        Returns:
            A CodeInterpreter tool parameter ready to pass to an Agent.

        Examples:
            .. code-block:: python

                from agent_framework import Agent
                from agent_framework.openai import OpenAIChatClient

                # Basic code interpreter
                tool = OpenAIChatClient.get_code_interpreter_tool()

                # With file access
                tool = OpenAIChatClient.get_code_interpreter_tool(file_ids=["file-abc123"])

                # Use with agent
                agent = Agent(client=OpenAIChatClient(), tools=[tool])
        """
        container_config: CodeInterpreterContainerCodeInterpreterToolAuto = (
            container if isinstance(container, dict) else {"type": "auto"}
        )

        if file_ids:
            container_config["file_ids"] = file_ids

        return CodeInterpreter(type="code_interpreter", container=container_config)

    @staticmethod
    def get_web_search_tool(
        *,
        user_location: dict[str, str] | None = None,
        search_context_size: Literal["low", "medium", "high"] | None = None,
        filters: dict[str, Any] | None = None,
    ) -> Any:
        """Create a web search tool configuration for the Responses API.

        Keyword Args:
            user_location: Location context for search results. Dict with keys like
                "city", "country", "region", "timezone".
            search_context_size: Amount of context to include from search results.
                One of "low", "medium", or "high".
            filters: Additional search filters.

        Returns:
            A WebSearchToolParam dict ready to pass to an Agent.

        Examples:
            .. code-block:: python

                from agent_framework import Agent
                from agent_framework.openai import OpenAIChatClient

                # Basic web search
                tool = OpenAIChatClient.get_web_search_tool()

                # With location context
                tool = OpenAIChatClient.get_web_search_tool(
                    user_location={"city": "Seattle", "country": "US"},
                    search_context_size="medium",
                )

                agent = Agent(client=OpenAIChatClient(), tools=[tool])
        """
        web_search_tool = WebSearchToolParam(type="web_search")

        if user_location:
            web_search_tool["user_location"] = {
                "type": "approximate",
                "city": user_location.get("city"),
                "country": user_location.get("country"),
                "region": user_location.get("region"),
                "timezone": user_location.get("timezone"),
            }

        if search_context_size:
            web_search_tool["search_context_size"] = search_context_size

        if filters:
            web_search_tool["filters"] = filters  # type: ignore[typeddict-item]

        return web_search_tool

    @staticmethod
    def get_image_generation_tool(
        *,
        size: Literal["1024x1024", "1024x1536", "1536x1024", "auto"] | None = None,
        output_format: Literal["png", "jpeg", "webp"] | None = None,
        model: Literal["gpt-image-1", "gpt-image-1-mini"] | str | None = None,
        quality: Literal["low", "medium", "high", "auto"] | None = None,
        partial_images: int | None = None,
        background: Literal["transparent", "opaque", "auto"] | None = None,
        moderation: Literal["auto", "low"] | None = None,
        output_compression: int | None = None,
    ) -> Any:
        """Create an image generation tool configuration for the Responses API.

        Keyword Args:
            size: Image dimensions. One of "1024x1024", "1024x1536", "1536x1024", or "auto".
            output_format: Output image format. One of "png", "jpeg", or "webp".
            model: Model to use for image generation. One of "gpt-image-1" or "gpt-image-1-mini".
            quality: Image quality level. One of "low", "medium", "high", or "auto".
            partial_images: Number of partial images to stream during generation.
            background: Background type. One of "transparent", "opaque", or "auto".
            moderation: Moderation level. One of "auto" or "low".
            output_compression: Compression level for output (0-100).

        Returns:
            An ImageGeneration tool parameter dict ready to pass to an Agent.

        Examples:
            .. code-block:: python

                from agent_framework import Agent
                from agent_framework.openai import OpenAIChatClient

                # Basic image generation
                tool = OpenAIChatClient.get_image_generation_tool()

                # High quality large image
                tool = OpenAIChatClient.get_image_generation_tool(
                    size="1536x1024",
                    quality="high",
                    output_format="png",
                )

                agent = Agent(client=OpenAIChatClient(), tools=[tool])
        """
        tool: ImageGeneration = {"type": "image_generation"}

        if size:
            tool["size"] = size
        if output_format:
            tool["output_format"] = output_format
        if model:
            tool["model"] = model
        if quality:
            tool["quality"] = quality
        if partial_images is not None:
            tool["partial_images"] = partial_images
        if background:
            tool["background"] = background
        if moderation:
            tool["moderation"] = moderation
        if output_compression is not None:
            tool["output_compression"] = output_compression

        return tool

    @staticmethod
    def get_shell_tool(
        *,
        func: Callable[..., Any] | FunctionTool | None = None,
        environment: Literal["auto"] | dict[str, Any] | None = "auto",
        name: str | None = None,
        description: str | None = None,
        approval_mode: Literal["always_require", "never_require"] | None = None,
    ) -> Any:
        """Create a shell tool for the Responses API.

        - When ``func`` is ``None`` (default), returns an OpenAI hosted shell
          tool declaration.
        - When ``func`` is provided, returns a local FunctionTool that is
          declared to OpenAI as a local shell tool and executed via the function
          invocation layer.

        Keyword Args:
            func: Optional local shell function or ``FunctionTool``.
            environment: Container environment configuration.
                Used only when ``func`` is ``None``.
                Use ``"auto"`` (default) for managed containers, or provide a
                dict with explicit hosted container settings.
            name: Optional local tool name when ``func`` is provided.
            description: Optional local tool description when ``func`` is provided.
            approval_mode: Optional local tool approval mode.

        Returns:
            A hosted shell declaration or a local shell FunctionTool.

        Examples:
            .. code-block:: python

                from agent_framework.openai import OpenAIChatClient

                # Hosted shell (OpenAI container)
                tool = OpenAIChatClient.get_shell_tool()

                # Hosted shell with custom environment
                tool = OpenAIChatClient.get_shell_tool(environment={"type": "container_auto", "file_ids": ["file-abc"]})

                # Local shell execution
                tool = OpenAIChatClient.get_shell_tool(
                    func=my_shell_func,
                )
        """
        if func is None:
            env_config: dict[str, Any] = (
                dict(environment) if isinstance(environment, dict) else {"type": "container_auto"}
            )
            if env_config.get("type") == "local":
                raise ValueError("Local shell requires func. Provide func for local execution.")
            return FunctionShellToolParam(type="shell", environment=env_config)  # type: ignore[typeddict-item]

        if isinstance(environment, dict):
            raise ValueError("When func is provided, environment config is not supported.")
        local_env = {"type": "local"}

        base_tool: FunctionTool
        if isinstance(func, FunctionTool):
            base_tool = func
            if name is not None:
                base_tool.name = name
            if description is not None:
                base_tool.description = description
            if approval_mode is not None:
                base_tool.approval_mode = approval_mode
        else:
            base_tool = tool(
                func=func,
                name=name,
                description=description,
                approval_mode=approval_mode,
            )

        if base_tool.func is None:
            raise ValueError("Shell tool requires an executable function.")

        additional_properties = _openai_additional_properties(
            {_OPENAI_SHELL_ENVIRONMENT_NAMESPACE_KEY: local_env},
            legacy={OPENAI_SHELL_ENVIRONMENT_KEY: local_env},
        )
        additional_properties = merge_additional_properties(base_tool.additional_properties, additional_properties)
        base_tool.additional_properties = additional_properties
        base_tool.kind = SHELL_TOOL_KIND_VALUE
        return base_tool

    @staticmethod
    def get_mcp_tool(
        *,
        name: str,
        url: str,
        description: str | None = None,
        approval_mode: Literal["always_require", "never_require"] | dict[str, list[str]] | None = None,
        allowed_tools: list[str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Create a hosted MCP (Model Context Protocol) tool configuration for the Responses API.

        This configures an MCP server that will be called by OpenAI's service.
        The tools from this MCP server are executed remotely by OpenAI,
        not locally by your application.

        Note:
            For local MCP execution where your application calls the MCP server
            directly, use the MCP client tools instead of this method.

        Keyword Args:
            name: A label/name for the MCP server.
            url: The URL of the MCP server.
            description: A description of what the MCP server provides.
            approval_mode: Tool approval mode. Use "always_require" or "never_require" for all tools,
                or provide a dict with "always_require_approval" and/or "never_require_approval"
                keys mapping to lists of tool names.
            allowed_tools: List of tool names that are allowed to be used from this MCP server.
                None omits the filter; an empty list is sent unchanged.
            headers: HTTP headers to include in requests to the MCP server.

        Returns:
            An Mcp tool parameter dict ready to pass to an Agent.

        Examples:
            .. code-block:: python

                from agent_framework import Agent
                from agent_framework.openai import OpenAIChatClient

                # Basic MCP tool
                tool = OpenAIChatClient.get_mcp_tool(
                    name="my_mcp",
                    url="https://mcp.example.com",
                )

                # With approval settings
                tool = OpenAIChatClient.get_mcp_tool(
                    name="github_mcp",
                    url="https://mcp.github.com",
                    description="GitHub MCP server",
                    approval_mode="always_require",
                    headers={"Authorization": "Bearer token"},
                )

                # With specific tool approvals
                tool = OpenAIChatClient.get_mcp_tool(
                    name="tools_mcp",
                    url="https://tools.example.com",
                    approval_mode={
                        "always_require_approval": ["dangerous_tool"],
                        "never_require_approval": ["safe_tool"],
                    },
                )

                agent = Agent(client=OpenAIChatClient(), tools=[tool])
        """
        mcp: Mcp = {
            "type": "mcp",
            "server_label": name.replace(" ", "_"),
            "server_url": url,
        }

        if description:
            mcp["server_description"] = description

        if headers:
            mcp["headers"] = headers

        if allowed_tools is not None:
            mcp["allowed_tools"] = allowed_tools

        if approval_mode:
            if isinstance(approval_mode, str):
                mcp["require_approval"] = "always" if approval_mode == "always_require" else "never"
            else:
                # Both keys can be supplied together ("and/or" per the docstring), so build
                # one combined mapping instead of letting the second assignment overwrite
                # the first, which silently dropped the always-approval tool list.
                require_approval = McpRequireApprovalMcpToolApprovalFilter()
                if always_require := approval_mode.get("always_require_approval"):
                    require_approval["always"] = McpRequireApprovalMcpToolApprovalFilterAlways(
                        tool_names=always_require
                    )
                if never_require := approval_mode.get("never_require_approval"):
                    require_approval["never"] = McpRequireApprovalMcpToolApprovalFilterNever(tool_names=never_require)
                if require_approval:
                    mcp["require_approval"] = require_approval

        return mcp

    @staticmethod
    def get_file_search_tool(
        *,
        vector_store_ids: list[str],
        max_num_results: int | None = None,
    ) -> Any:
        """Create a file search tool configuration for the Responses API.

        Keyword Args:
            vector_store_ids: List of vector store IDs to search within.
            max_num_results: Maximum number of results to return. Defaults to 50 if not specified.

        Returns:
            A FileSearchToolParam dict ready to pass to an Agent.

        Examples:
            .. code-block:: python

                from agent_framework import Agent
                from agent_framework.openai import OpenAIChatClient

                # Basic file search
                tool = OpenAIChatClient.get_file_search_tool(
                    vector_store_ids=["vs_abc123"],
                )

                # With result limit
                tool = OpenAIChatClient.get_file_search_tool(
                    vector_store_ids=["vs_abc123", "vs_def456"],
                    max_num_results=10,
                )

                agent = Agent(client=OpenAIChatClient(), tools=[tool])
        """
        tool = FileSearchToolParam(
            type="file_search",
            vector_store_ids=vector_store_ids,
        )

        if max_num_results is not None:
            tool["max_num_results"] = max_num_results

        return tool

    # endregion

    async def _prepare_options(
        self,
        messages: Sequence[Message],
        options: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Take options dict and create the specific options for Responses API."""
        # Exclude keys that are not supported or handled separately
        exclude_keys = {
            "type",
            "presence_penalty",  # not supported
            "frequency_penalty",  # not supported
            "logit_bias",  # not supported
            "seed",  # not supported
            "stop",  # not supported
            "response_format",  # handled separately
            "conversation_id",  # handled separately
            "tool_choice",  # handled separately
            "continuation_token",  # handled separately in _inner_get_response
        }
        run_options: dict[str, Any] = {k: v for k, v in options.items() if k not in exclude_keys and v is not None}

        if run_options.get("prompt_cache_options") is not None and not _prompt_cache_options_supported:
            raise ChatClientInvalidRequestException(
                "prompt_cache_options requires openai>=2.45.0; upgrade the openai package to use it."
            )
        request_uses_service_side_storage = False
        for key in ("conversation_id", "previous_response_id", "conversation"):
            value = options.get(key)
            continuation_id = (
                cast(Mapping[str, Any], value).get("id")
                if key == "conversation" and isinstance(value, Mapping)
                else value
            )
            if isinstance(continuation_id, str) and continuation_id:
                request_uses_service_side_storage = True
                break
        if not request_uses_service_side_storage:
            include = list(run_options.get("include", []))
            if "reasoning.encrypted_content" not in include:
                include.append("reasoning.encrypted_content")
            run_options["include"] = include

        request_input = self._prepare_messages_for_openai(
            messages,
            request_uses_service_side_storage=request_uses_service_side_storage,
        )
        if not request_input:
            raise ChatClientInvalidRequestException("Messages are required for chat completions")
        conversation_id = options.get("conversation_id")
        run_options["input"] = request_input

        # model id
        self._check_model_presence(run_options)

        # translations between options and Responses API
        translations = {
            "allow_multiple_tool_calls": "parallel_tool_calls",
            "conversation_id": "previous_response_id",
            "max_tokens": "max_output_tokens",
        }
        for old_key, new_key in translations.items():
            if old_key in run_options and old_key != new_key:
                run_options[new_key] = run_options.pop(old_key)

        # Handle different conversation ID formats
        if conversation_id := options.get("conversation_id"):
            if conversation_id.startswith("resp_"):
                # For response IDs, set previous_response_id and remove conversation property
                run_options["previous_response_id"] = conversation_id
            elif conversation_id.startswith("conv_"):
                # For conversation IDs, set conversation and remove previous_response_id property
                run_options["conversation"] = conversation_id
            else:
                # If the format is unrecognized, default to previous_response_id
                run_options["previous_response_id"] = conversation_id

        # tools
        if tools := self._prepare_tools_for_openai(options.get("tools")):
            run_options["tools"] = tools
            # tool_choice: convert ToolMode to appropriate format
            if tool_choice := options.get("tool_choice"):
                tool_mode = validate_tool_mode(tool_choice)
                if tool_mode is not None:
                    if (mode := tool_mode.get("mode")) == "required" and (
                        func_name := tool_mode.get("required_function_name")
                    ) is not None:
                        run_options["tool_choice"] = {
                            "type": "function",
                            "name": func_name,
                        }
                    elif mode in ("auto", "required") and (allowed := tool_mode.get("allowed_tools")) is not None:
                        run_options["tool_choice"] = {
                            "type": "allowed_tools",
                            "mode": mode,
                            "tools": [{"type": "function", "name": name} for name in allowed],
                        }
                    else:
                        run_options["tool_choice"] = mode
        else:
            run_options.pop("parallel_tool_calls", None)
            run_options.pop("tool_choice", None)

        # response format and text config
        response_format = options.get("response_format")
        text_config = run_options.pop("text", None)
        response_format, text_config = self._prepare_response_and_text_format(
            response_format=response_format, text_config=text_config
        )
        # The Responses API nests verbosity under ``text.verbosity``; surface it as a
        # top-level option for parity with ``reasoning`` and translate here.
        if (verbosity := run_options.pop("verbosity", None)) is not None:
            text_config = dict(text_config) if text_config else {}
            text_config["verbosity"] = verbosity
        if text_config:
            run_options["text"] = text_config
        if response_format:
            run_options["text_format"] = response_format

        return run_options

    def _check_model_presence(self, options: dict[str, Any]) -> None:
        """Check if the 'model' param is present, and if not raise a Error.

        Subclasses can override this when they populate the model through a different option field.
        """
        if not options.get("model"):
            if not self.model:
                raise ValueError("model must be a non-empty string")
            options["model"] = self.model

    def _prepare_messages_for_openai(
        self,
        chat_messages: Sequence[Message],
        *,
        request_uses_service_side_storage: bool = True,
    ) -> list[dict[str, Any]]:
        """Prepare the chat messages for a request.

        Allowing customization of the key names for role/author, and optionally overriding the role.

        "tool" messages need to be formatted different than system/user/assistant messages:
            They require a "tool_call_id" and (function) "name" key, and the "metadata" key should
            be removed. The "encoding" key should also be removed.

        Override this method to customize the formatting of the chat history for a request.

        Args:
            chat_messages: The chat history to prepare.
            request_uses_service_side_storage: Whether this request continues a service-managed
                response/conversation and can safely reference service-scoped response items.

        Returns:
            The prepared chat messages for a request.
        """
        reasoning_items: dict[str, dict[str, Any]] = {}
        if not request_uses_service_side_storage:
            reasoning_items = self._prepare_reasoning_items_for_openai(chat_messages)
            replayable_search_calls = {
                (content.tool_name, content.call_id)
                for message in chat_messages
                for content in message.contents
                if content.type in {"search_tool_call", "search_tool_result"}
                and content.call_id
                and (content.tool_name != "web_search" or self._has_replayable_web_search_action(content))
            }
            self._validate_reasoning_groups_for_stateless_replay(
                chat_messages,
                replayable_reasoning_ids=set(reasoning_items),
                replayable_search_calls=replayable_search_calls,
            )
        serialized_reasoning_ids: set[str] = set()

        list_of_list = [
            self._prepare_message_for_openai(
                message,
                request_uses_service_side_storage=request_uses_service_side_storage,
                reasoning_items=reasoning_items,
                serialized_reasoning_ids=serialized_reasoning_ids,
            )
            for message in chat_messages
        ]
        # Flatten the list of lists into a single list
        flat = list(chain.from_iterable(list_of_list))
        # Coalesce hosted-MCP result markers onto matching mcp_call input
        # items (drop unmatched). See `_AF_MCP_PENDING_OUTPUT_KEY`.
        return self._coalesce_search_items(self._coalesce_pending_mcp_results(flat))

    def _coalesce_search_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Combine native search calls and results while retaining the call's position."""
        output: list[dict[str, Any]] = []
        pending: dict[tuple[str, str], int] = {}
        seen: set[tuple[str, str]] = set()
        dropped: set[int] = set()
        for item in items:
            content = item.get(_AF_SEARCH_CONTENT_KEY)
            if not isinstance(content, Content):
                output.append(item)
                continue
            if not content.call_id or content.tool_name not in _SEARCH_ITEM_TYPES:
                raise ChatClientInvalidRequestException("Native search replay requires a tool name and call ID.")
            key = (content.tool_name, content.call_id)
            if content.type == "search_tool_call":
                if key in seen:
                    raise ChatClientInvalidRequestException(
                        f"Native search replay has a duplicate {content.tool_name} call ID {content.call_id!r}."
                    )
                seen.add(key)
                pending[key] = len(output)
                output.append(item)
            else:
                call_index = pending.pop(key, None)
                if call_index is None:
                    if key in seen:
                        raise ChatClientInvalidRequestException(
                            f"Native search replay has a duplicate {content.tool_name} result ID {content.call_id!r}."
                        )
                    seen.add(key)
                    prepared = self._prepare_search_item_for_openai(None, content)
                    if prepared is not None:
                        output.append(prepared)
                else:
                    call = cast(Content, output[call_index][_AF_SEARCH_CONTENT_KEY])
                    prepared = self._prepare_search_item_for_openai(call, content)
                    if prepared is None:
                        dropped.add(call_index)
                    else:
                        output[call_index] = prepared
        for call_index in pending.values():
            call = cast(Content, output[call_index][_AF_SEARCH_CONTENT_KEY])
            prepared = self._prepare_search_item_for_openai(call, None)
            if prepared is None:
                dropped.add(call_index)
            else:
                output[call_index] = prepared
        return [item for index, item in enumerate(output) if index not in dropped]

    def _has_replayable_web_search_action(self, content: Content) -> bool:
        """Check whether one web-search content item carries a valid action."""
        if content.type == "search_tool_call":
            action = self._search_call_arguments(content, allow_malformed=True)
        else:
            result = self._serialize_provider_payload(content.result)
            result_payload: Mapping[str, Any] = cast(Mapping[str, Any], result) if isinstance(result, Mapping) else {}
            action = result_payload.get("action")
        return self._is_valid_web_search_action(action) or self._is_valid_web_search_action(
            self._raw_web_search_action(content)
        )

    def _search_call_arguments(self, call: Content | None, *, allow_malformed: bool) -> Mapping[str, Any]:
        arguments = self._serialize_provider_payload(call.arguments) if call is not None else None
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError as exc:
                if not allow_malformed:
                    raise ChatClientInvalidRequestException(
                        "Native search call arguments must be a JSON object."
                    ) from exc
                return {}
        return cast(Mapping[str, Any], arguments) if isinstance(arguments, Mapping) else {}

    def _raw_web_search_action(self, content: Content) -> Any:
        raw = content.raw_representation
        action = (
            cast(Mapping[str, Any], raw).get("action") if isinstance(raw, Mapping) else getattr(raw, "action", None)
        )
        return self._serialize_provider_payload(action)

    @staticmethod
    def _is_valid_web_search_action(action: Any) -> bool:
        if not isinstance(action, Mapping):
            return False
        action_fields = cast(Mapping[str, Any], action)
        action_type: Any = action_fields.get("type")
        return (
            isinstance(action_type, str)
            and action_type in {"search", "open_page", "find_in_page"}
            and (
                action_type != "find_in_page"
                or (isinstance(action_fields.get("pattern"), str) and isinstance(action_fields.get("url"), str))
            )
        )

    def _prepare_search_item_for_openai(self, call: Content | None, result: Content | None) -> dict[str, Any] | None:
        """Reconstruct search history without requiring a stored provider item."""
        source = result or call
        if source is None or not source.call_id or source.tool_name not in _SEARCH_ITEM_TYPES:
            raise ChatClientInvalidRequestException("Native search replay requires a tool name and call ID.")
        raw = self._serialize_provider_payload(source.raw_representation)
        raw_item: Mapping[str, Any] = cast(Mapping[str, Any], raw) if isinstance(raw, Mapping) else {}
        call_payload = self._search_call_arguments(call, allow_malformed=source.tool_name == "web_search")
        result_value: Any = self._serialize_provider_payload(result.result) if result is not None else {}
        result_payload: Mapping[str, Any] = (
            cast(Mapping[str, Any], result_value) if isinstance(result_value, Mapping) else {}
        )
        status: Any = (result.status if result is not None else None) or (call.status if call is not None else None)
        status = status or raw_item.get("status") or ("completed" if result is not None else "incomplete")
        if not isinstance(status, str) or status not in _SEARCH_ITEM_STATUSES:
            raise ChatClientInvalidRequestException(f"Native search replay has an unsupported status: {status!r}.")
        item: dict[str, Any] = {
            "type": _SEARCH_ITEM_TYPES[source.tool_name],
            "id": source.call_id,
            "status": status,
        }
        if source.tool_name == "file_search":
            queries: list[str] = []
            found_queries = False
            for candidate in (
                _get_openai_metadata(result.additional_properties, _OPENAI_SEARCH_QUERIES_KEY)
                if result is not None
                else None,
                result_payload.get("queries"),
                raw_item.get("queries"),
                call_payload.get("queries"),
            ):
                if candidate is None:
                    continue
                if not isinstance(candidate, list) or not all(
                    isinstance(query, str) for query in cast(list[Any], candidate)
                ):
                    raise ChatClientInvalidRequestException(
                        "Stateless file search replay requires valid original queries."
                    )
                candidate_queries = cast(list[str], candidate)
                found_queries = True
                if candidate_queries:
                    queries = candidate_queries
                    break
            if not found_queries:
                raise ChatClientInvalidRequestException(
                    "Stateless file search replay requires the original queries. "
                    "Use service-side continuation or preserve the search call."
                )
            item["queries"] = queries
            if "results" in result_payload:
                item["results"] = result_payload["results"]
            elif "results" in raw_item:
                item["results"] = raw_item["results"]
            if item.get("results") is None:
                # Without results, the provider treats this native item as a stored-item lookup.
                # Retain the known metadata as context rather than inventing empty search results.
                return {
                    "type": "message",
                    "role": "assistant",
                    "content": json.dumps(item),
                }
        else:
            candidates = (
                result_payload.get("action"),
                raw_item.get("action") if result is not None else None,
                call_payload,
            )
            action = next((candidate for candidate in candidates if self._is_valid_web_search_action(candidate)), None)
            if action is None and call is not None:
                if result is None:
                    action = raw_item.get("action")
                elif call.raw_representation is not source.raw_representation:
                    action = self._raw_web_search_action(call)
            if not self._is_valid_web_search_action(action):
                return None
            item["action"] = dict(cast(Mapping[str, Any], action))
        return item

    def _validate_reasoning_groups_for_stateless_replay(
        self,
        chat_messages: Sequence[Message],
        *,
        replayable_reasoning_ids: set[str],
        replayable_search_calls: set[tuple[str | None, str]],
    ) -> None:
        """Reject reasoning-bound tool groups that cannot be reconstructed."""
        group_reasoning_contents: dict[str, list[Content]] = {}
        group_call_ids: dict[str, list[str]] = {}
        groups_with_reasoning: list[str] = []
        seen_reasoning_groups: set[str] = set()
        pending_reasoning_group: str | None = None
        active_tool_group: str | None = None

        for index, message in enumerate(chat_messages):
            raw_annotation = message.additional_properties.get(GROUP_ANNOTATION_KEY)
            annotation = cast("Mapping[str, Any]", raw_annotation) if isinstance(raw_annotation, Mapping) else None
            annotated_group_id = annotation.get(GROUP_ID_KEY) if annotation is not None else None
            reasoning_contents = [content for content in message.contents if content.type == "text_reasoning"]
            call_ids = [
                content.call_id
                for content in message.contents
                if content.type
                in {
                    "function_call",
                    "function_result",
                    "computer_tool_call",
                    "computer_tool_result",
                    "mcp_server_tool_call",
                    "mcp_server_tool_result",
                    "search_tool_call",
                    "search_tool_result",
                }
                and content.call_id
                and (
                    content.type not in {"search_tool_call", "search_tool_result"}
                    or (content.tool_name, content.call_id) in replayable_search_calls
                )
            ]

            if isinstance(annotated_group_id, str):
                group_id = annotated_group_id
            elif message.role == "assistant" and reasoning_contents and not call_ids:
                group_id = pending_reasoning_group or f"message_{index}"
                pending_reasoning_group = group_id
            elif message.role == "assistant" and call_ids:
                group_id = pending_reasoning_group or f"message_{index}"
                pending_reasoning_group = None
                active_tool_group = group_id
            elif message.role == "tool" and active_tool_group:
                group_id = active_tool_group
            else:
                group_id = f"message_{index}"
                pending_reasoning_group = None
                active_tool_group = None

            if (
                reasoning_contents or (annotation is not None and annotation.get(GROUP_HAS_REASONING_KEY) is True)
            ) and group_id not in seen_reasoning_groups:
                groups_with_reasoning.append(group_id)
                seen_reasoning_groups.add(group_id)
            group_reasoning_contents.setdefault(group_id, []).extend(reasoning_contents)
            group_call_ids.setdefault(group_id, []).extend(call_ids)

        invalid_groups: list[str] = []
        reasoning_id_groups: dict[str, set[str]] = {}
        for group_id, reasoning_contents in group_reasoning_contents.items():
            for content in reasoning_contents:
                if content.id:
                    reasoning_id_groups.setdefault(content.id, set()).add(group_id)
        reasoning_ids_reused_across_groups = {
            reasoning_id for reasoning_id, group_ids in reasoning_id_groups.items() if len(group_ids) > 1
        }

        for group_id in groups_with_reasoning:
            call_ids = list(dict.fromkeys(group_call_ids.get(group_id, [])))
            if not call_ids:
                continue
            reasoning_contents = group_reasoning_contents.get(group_id, [])
            missing_reasoning_ids = list(
                dict.fromkeys(
                    content.id or "<missing provider reasoning id>"
                    for content in reasoning_contents
                    if not content.id
                    or content.id not in replayable_reasoning_ids
                    or content.id in reasoning_ids_reused_across_groups
                )
            )
            if not reasoning_contents:
                missing_reasoning_ids.append(f"<reasoning item from compacted group {group_id}>")
            if missing_reasoning_ids:
                invalid_groups.append(
                    f"reasoning item(s) {', '.join(missing_reasoning_ids)} for call(s) {', '.join(call_ids)}"
                )

        if invalid_groups:
            raise ChatClientInvalidRequestException(
                f"Stateless replay cannot reconstruct {'; '.join(invalid_groups)} because required reasoning replay "
                "data is missing or invalid. Keep the encrypted reasoning content of each reasoning item in the "
                "saved history, use service-side continuation, or use explicitly configured atomic compaction to "
                "exclude each complete reasoning/tool-call group."
            )

    def _prepare_message_for_openai(
        self,
        message: Message,
        *,
        request_uses_service_side_storage: bool = True,
        reasoning_items: Mapping[str, dict[str, Any]] | None = None,
        serialized_reasoning_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Prepare a chat message for the OpenAI Responses API format."""
        all_messages: list[dict[str, Any]] = []
        args: dict[str, Any] = {
            "type": "message",
            "role": message.role,
        }
        additional_properties = message.additional_properties
        replays_local_storage = "_attribution" in additional_properties
        # Server-issued response item identities (function_call fc_*, reasoning rs_*, approval IDs,
        # local-shell-call IDs) must not be re-sent inline when the request carries
        # previous_response_id / conversation_id / conversation: the server already has them via
        # the prior response and rejects duplicates with "Duplicate item found with id ...".
        # function_result keeps its call_id and the server pairs it to the prior function_call via
        # that key. See microsoft/agent-framework#3295. The strip is gated on the request-level
        # flag, not a message-level one: HistoryProvider-attributed messages
        # (replays_local_storage) still need stripping when the request also carries a continuation
        # marker, since the server-stored items would otherwise duplicate the inline ones. Without
        # storage, replayable reasoning items are reconstructed from their encrypted payload and
        # emitted once per provider reasoning id by `_prepare_messages_for_openai`.
        reasoning_items = reasoning_items or {}
        serialized_reasoning_ids = serialized_reasoning_ids if serialized_reasoning_ids is not None else set()
        for content in message.contents:
            match content.type:
                case "text_reasoning":
                    if request_uses_service_side_storage or not content.id or content.id in serialized_reasoning_ids:
                        continue
                    if reasoning_item := reasoning_items.get(content.id):
                        all_messages.append(reasoning_item)
                        serialized_reasoning_ids.add(content.id)
                    continue
                case "function_result":
                    new_args: dict[str, Any] = {}
                    new_args.update(
                        self._prepare_content_for_openai(
                            message.role,
                            content,
                            replays_local_storage=replays_local_storage,
                        )
                    )
                    if new_args:
                        all_messages.append(new_args)
                case "function_call":
                    if request_uses_service_side_storage:
                        continue
                    function_call = self._prepare_content_for_openai(
                        message.role,
                        content,
                        replays_local_storage=replays_local_storage,
                    )
                    if function_call:
                        if function_call.get("type") in {"shell_call", "local_shell_call"} and (
                            "content" in args or "tool_calls" in args
                        ):
                            all_messages.append(args)
                            args = {"type": "message", "role": message.role}
                        all_messages.append(function_call)
                case "shell_tool_call" | "shell_tool_result":
                    if request_uses_service_side_storage and not (
                        content.type == "shell_tool_result"
                        and content.additional_properties.get(_LOCAL_TOOL_RESULT_KEY) is True
                    ):
                        continue
                    if "content" in args or "tool_calls" in args:
                        all_messages.append(args)
                        args = {"type": "message", "role": message.role}
                    all_messages.append(
                        self._prepare_content_for_openai(
                            message.role,
                            content,
                            replays_local_storage=replays_local_storage,
                        )
                    )
                case "computer_tool_call" | "computer_tool_result":
                    if content.type == "computer_tool_call" and request_uses_service_side_storage:
                        # Skip only outbound replay: the call remains in response/history for audit.
                        # It is still actionable, so informational_only would be misleading here.
                        continue
                    if "content" in args or "tool_calls" in args:
                        all_messages.append(args)
                        args = {"type": "message", "role": message.role}
                    all_messages.append(
                        self._prepare_content_for_openai(
                            message.role,
                            content,
                            replays_local_storage=replays_local_storage,
                        )
                    )
                case "search_tool_call" | "search_tool_result":
                    if request_uses_service_side_storage or content.tool_name not in _SEARCH_ITEM_TYPES:
                        continue
                    if "content" in args or "tool_calls" in args:
                        all_messages.append(args)
                        args = {"type": "message", "role": message.role}
                    all_messages.append({_AF_SEARCH_CONTENT_KEY: content})
                case "function_approval_request":
                    # Service-stored hosted requests are already present remotely, and local approvals
                    # are resolved in-process; neither should be serialized as an MCP input item.
                    if request_uses_service_side_storage or not _is_hosted_tool_approval(content):
                        continue
                    prepared = self._prepare_content_for_openai(
                        message.role,
                        content,
                        replays_local_storage=replays_local_storage,
                    )
                    if prepared:
                        all_messages.append(prepared)
                case "function_approval_response":
                    # Local approvals are resolved in-process; only hosted decisions have a matching
                    # MCP approval request on the provider and should be serialized.
                    if not _is_hosted_tool_approval(content):
                        continue
                    prepared = self._prepare_content_for_openai(
                        message.role,
                        content,
                        replays_local_storage=replays_local_storage,
                    )
                    if prepared:
                        all_messages.append(prepared)
                case "mcp_server_tool_call" | "mcp_server_tool_result":
                    # Hosted MCP call/result contents serialize as a single
                    # top-level mcp_call input item; the result side emits an
                    # internal marker that `_prepare_messages_for_openai`
                    # coalesces onto the matching call (or drops if unmatched).
                    # The mcp_call item carries the model-emitted call_id as its
                    # server-side `id`, so under continuation it would duplicate
                    # the prior response's items (#3295). Drop the call here; the
                    # orphan result is dropped by the coalesce step that follows.
                    #
                    if request_uses_service_side_storage:
                        continue
                    prepared_mcp = self._prepare_content_for_openai(
                        message.role,
                        content,
                        replays_local_storage=replays_local_storage,
                    )
                    if prepared_mcp:
                        all_messages.append(prepared_mcp)
                case _:
                    prepared_content = self._prepare_content_for_openai(
                        message.role,
                        content,
                        replays_local_storage=replays_local_storage,
                    )
                    if prepared_content:
                        if "content" not in args:
                            args["content"] = []
                        args["content"].append(prepared_content)  # type: ignore[reportUnknownMemberType]
        if "content" in args or "tool_calls" in args:
            all_messages.append(args)
        return all_messages

    def _prepare_reasoning_items_for_openai(
        self,
        chat_messages: Sequence[Message],
    ) -> dict[str, dict[str, Any]]:
        """Reconstruct one replayable Responses reasoning item per provider id."""
        grouped_contents: dict[str, list[Content]] = {}
        for message in chat_messages:
            for content in message.contents:
                if content.type == "text_reasoning" and content.id:
                    grouped_contents.setdefault(content.id, []).append(content)

        reasoning_items: dict[str, dict[str, Any]] = {}
        for reasoning_id, contents in grouped_contents.items():
            encrypted_content = next(
                (
                    content.protected_data or content.additional_properties.get("encrypted_content")
                    for content in contents
                    if content.protected_data or content.additional_properties.get("encrypted_content")
                ),
                None,
            )
            if not encrypted_content:
                if provider_item := self._prepare_provider_reasoning_item_for_openai(reasoning_id, contents):
                    reasoning_items[reasoning_id] = provider_item
                continue

            item: dict[str, Any] = {
                "type": "reasoning",
                "id": reasoning_id,
                "summary": [],
                "encrypted_content": encrypted_content,
            }
            reasoning_texts: list[dict[str, str]] = []
            for content in contents:
                props = content.additional_properties
                if status := content.status or props.get("status"):
                    item["status"] = status
                if reasoning_text_marker := _get_openai_metadata(
                    props,
                    _OPENAI_REASONING_TEXT_KEY,
                    "reasoning_text",
                ):
                    reasoning_text = content.text if reasoning_text_marker is True else reasoning_text_marker
                    if isinstance(reasoning_text, str) and reasoning_text:
                        reasoning_texts.append({"type": "reasoning_text", "text": reasoning_text})
                elif content.text:
                    item["summary"].append({"type": "summary_text", "text": content.text})
            if reasoning_texts:
                item["content"] = reasoning_texts
            reasoning_items[reasoning_id] = item
        return reasoning_items

    def _prepare_provider_reasoning_item_for_openai(
        self,
        reasoning_id: str,
        contents: Sequence[Content],
    ) -> dict[str, Any] | None:
        """Return a provider-native reasoning item for stateless replay, when supported."""
        return None

    def _prepare_content_for_openai(
        self,
        role: Role | str,
        content: Content,
        *,
        replays_local_storage: bool = False,
    ) -> dict[str, Any]:
        """Prepare content for the OpenAI Responses API format."""
        role = Role(role)
        match content.type:
            case "text":
                if role == "assistant" and _is_refusal_text_content(content):
                    return {
                        "type": "refusal",
                        "refusal": content.text,
                    }
                if role == "assistant":
                    # Assistant history is represented as output text items; Azure validation
                    # requires `annotations` to be present for this type.
                    output_text = {
                        "type": "output_text",
                        "text": content.text,
                        "annotations": _annotations_to_output_text(getattr(content, "annotations", None)),
                    }
                    logprobs = _get_openai_metadata(
                        content.additional_properties,
                        _OPENAI_LOGPROBS_KEY,
                        "logprobs",
                    )
                    if logprobs is not None:
                        output_text["logprobs"] = self._serialize_provider_payload(logprobs)
                    return output_text
                return _attach_prompt_cache_breakpoint(
                    {
                        "type": "input_text",
                        "text": content.text,
                    },
                    content,
                )
            case "text_reasoning":
                ret: dict[str, Any] = {"type": "reasoning", "summary": []}
                if content.id:
                    ret["id"] = content.id
                props: dict[str, Any] | None = getattr(content, "additional_properties", None)
                reasoning_text_marker: Any = None
                if props:
                    if status := content.status or props.get("status"):
                        ret["status"] = status
                    if reasoning_text_marker := _get_openai_metadata(
                        props,
                        _OPENAI_REASONING_TEXT_KEY,
                        "reasoning_text",
                    ):
                        reasoning_text = content.text if reasoning_text_marker is True else reasoning_text_marker
                        if isinstance(reasoning_text, str) and reasoning_text:
                            ret["content"] = [{"type": "reasoning_text", "text": reasoning_text}]
                    if encrypted_content := props.get("encrypted_content"):
                        ret["encrypted_content"] = encrypted_content
                if content.text and reasoning_text_marker is not True:
                    ret["summary"].append({"type": "summary_text", "text": content.text})
                return ret
            case "data" | "uri":
                openai_content_type = _get_openai_metadata(
                    content.additional_properties,
                    _OPENAI_CONTENT_TYPE_KEY,
                    "openai_content_type",
                )
                if openai_content_type == "input_file":
                    filename = content.name or content.additional_properties.get("filename")
                    file_field = "file_url" if content.uri and not content.uri.startswith("data:") else "file_data"
                    file_obj = {
                        "type": "input_file",
                        file_field: content.uri,
                    }
                    if filename:
                        file_obj["filename"] = filename
                    return _attach_prompt_cache_breakpoint(file_obj, content)
                if openai_content_type == "input_image" or (
                    openai_content_type is None and content.has_top_level_media_type("image")
                ):
                    result: dict[str, Any] = {
                        "type": "input_image",
                        "image_url": content.uri,
                        "detail": _get_openai_metadata(
                            content.additional_properties,
                            _OPENAI_IMAGE_DETAIL_KEY,
                            "detail",
                            default="auto",
                        ),
                    }
                    file_id = content.file_id or content.additional_properties.get("file_id")
                    if file_id is not None:
                        result["file_id"] = file_id
                    return _attach_prompt_cache_breakpoint(result, content)
                if content.has_top_level_media_type("audio"):
                    if content.media_type and "wav" in content.media_type:
                        format = "wav"
                    elif _is_mp3_media_type(content.media_type):
                        format = "mp3"
                    else:
                        logger.warning("Unsupported audio media type: %s", content.media_type)
                        return {}
                    return {
                        "type": "input_audio",
                        "input_audio": {
                            "data": content.uri,
                            "format": format,
                        },
                    }
                if content.has_top_level_media_type("application"):
                    filename = content.name or (
                        content.additional_properties.get("filename")
                        if hasattr(content, "additional_properties") and content.additional_properties
                        else None
                    )
                    file_obj = {
                        "type": "input_file",
                        "file_data": content.uri,
                    }
                    if filename:
                        file_obj["filename"] = filename
                    return _attach_prompt_cache_breakpoint(file_obj, content)
                return {}
            case "function_call":
                shell_output_type = _get_openai_metadata(
                    content.additional_properties,
                    _OPENAI_SHELL_OUTPUT_TYPE_NAMESPACE_KEY,
                    OPENAI_SHELL_OUTPUT_TYPE_KEY,
                )
                if shell_output_type == OPENAI_SHELL_OUTPUT_TYPE_SHELL_CALL:
                    return self._prepare_shell_transcript_item_for_openai(content, expected_type="shell_call")
                if shell_output_type == OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL:
                    return self._prepare_shell_transcript_item_for_openai(content, expected_type="local_shell_call")
                if not content.call_id:
                    logger.warning(f"FunctionCallContent missing call_id for function '{content.name}'")
                    return {}
                fc_id = content.call_id
                if not replays_local_storage and content.additional_properties:
                    live_fc_id = _get_openai_metadata(
                        content.additional_properties,
                        _OPENAI_ITEM_ID_KEY,
                        "fc_id",
                    )
                    if isinstance(live_fc_id, str) and live_fc_id:
                        fc_id = live_fc_id
                # OpenAI Responses API requires IDs to start with `fc_`
                if not fc_id.startswith("fc_"):
                    fc_id = f"fc_{fc_id}"

                function_call_obj = {
                    "call_id": content.call_id,
                    "id": fc_id,
                    "type": "function_call",
                    "name": content.name,
                    "arguments": content.arguments,
                }
                if status := content.status or content.additional_properties.get("status"):
                    function_call_obj["status"] = status
                return function_call_obj
            case "shell_tool_call":
                return self._prepare_shell_transcript_item_for_openai(content, expected_type="shell_call")
            case "shell_tool_result":
                return self._prepare_shell_transcript_item_for_openai(content, expected_type="shell_call_output")
            case "computer_tool_call":
                if not content.id or not content.call_id or not content.actions:
                    raise ChatClientInvalidRequestException("Computer calls require an id, call_id, and actions.")
                computer_call_item: dict[str, Any] = {
                    "type": "computer_call",
                    "id": content.id,
                    "call_id": content.call_id,
                }
                if (
                    _get_openai_metadata(
                        content.additional_properties,
                        _OPENAI_COMPUTER_ACTION_FORMAT_KEY,
                        "computer_action_format",
                    )
                    == "single"
                ):
                    if len(content.actions) != 1:
                        raise ChatClientInvalidRequestException("A preview computer call must contain one action.")
                    computer_call_item["action"] = content.actions[0]
                else:
                    computer_call_item["actions"] = content.actions
                if content.status is not None:
                    computer_call_item["status"] = content.status
                if content.pending_safety_checks is not None:
                    computer_call_item["pending_safety_checks"] = content.pending_safety_checks
                return computer_call_item
            case "computer_tool_result":
                screenshot = content.screenshot
                if not content.call_id or screenshot is None:
                    raise ChatClientInvalidRequestException("Computer results require a call_id and screenshot.")
                screenshot_output: dict[str, Any] = {"type": "computer_screenshot"}
                if screenshot.type in ("data", "uri") and screenshot.uri:
                    screenshot_output["image_url"] = screenshot.uri
                    if file_id := screenshot.file_id or screenshot.additional_properties.get("file_id"):
                        screenshot_output["file_id"] = file_id
                elif screenshot.type == "hosted_file" and screenshot.file_id:
                    screenshot_output["file_id"] = screenshot.file_id
                    if image_url := screenshot.additional_properties.get("image_url"):
                        screenshot_output["image_url"] = image_url
                else:
                    raise ChatClientInvalidRequestException("A computer screenshot must have an image URL or file ID.")
                if detail := _get_openai_metadata(
                    screenshot.additional_properties,
                    _OPENAI_IMAGE_DETAIL_KEY,
                    "detail",
                ):
                    screenshot_output["detail"] = detail
                computer_output_item: dict[str, Any] = {
                    "type": "computer_call_output",
                    "call_id": content.call_id,
                    "output": screenshot_output,
                }
                if content.id is not None:
                    computer_output_item["id"] = content.id
                if content.status is not None:
                    computer_output_item["status"] = content.status
                if content.acknowledged_safety_checks is not None:
                    computer_output_item["acknowledged_safety_checks"] = content.acknowledged_safety_checks
                return computer_output_item
            case "function_result":
                shell_output_type = _get_openai_metadata(
                    content.additional_properties,
                    _OPENAI_SHELL_OUTPUT_TYPE_NAMESPACE_KEY,
                    OPENAI_SHELL_OUTPUT_TYPE_KEY,
                )
                if shell_output_type == OPENAI_SHELL_OUTPUT_TYPE_SHELL_CALL:
                    return {
                        "call_id": content.call_id,
                        "type": OPENAI_SHELL_OUTPUT_TYPE_SHELL_CALL,
                        "output": self._to_shell_call_output_payload(content),
                    }
                local_shell_call_item_id = _get_openai_metadata(
                    content.additional_properties,
                    _OPENAI_LOCAL_SHELL_CALL_ITEM_ID_NAMESPACE_KEY,
                    OPENAI_LOCAL_SHELL_CALL_ITEM_ID_KEY,
                )
                if shell_output_type == OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL and local_shell_call_item_id:
                    return {
                        "id": local_shell_call_item_id,
                        "type": OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL,
                        "output": self._to_local_shell_output_payload(content),
                    }
                # call_id for the result needs to be the same as the call_id for the function call
                raw_result: Any = content.result
                if isinstance(raw_result, str):
                    output: str | list[Any] = raw_result
                elif isinstance(raw_result, list) and self.SUPPORTS_RICH_FUNCTION_OUTPUT:
                    output = cast("list[Any]", raw_result)
                elif raw_result is None or (
                    isinstance(raw_result, list) and not self.SUPPORTS_RICH_FUNCTION_OUTPUT and not raw_result
                ):
                    output = ""
                else:
                    try:
                        output = json.dumps(cast("Any", raw_result), default=str)
                    except (TypeError, ValueError):
                        output = str(cast("Any", raw_result))
                if (
                    self.SUPPORTS_RICH_FUNCTION_OUTPUT
                    and content.items
                    and any(item.type in ("data", "uri", "hosted_file") for item in content.items)
                ):
                    output_parts: list[dict[str, Any]] = []
                    for item in content.items:
                        if item.type == "text":
                            output_parts.append({"type": "input_text", "text": item.text or ""})
                        else:
                            part = self._prepare_content_for_openai("user", item)
                            if part:
                                output_parts.append(part)
                    if output_parts:
                        output = output_parts
                return {
                    "call_id": content.call_id,
                    "type": "function_call_output",
                    "output": output,
                }
            case "function_approval_request":
                return {
                    "type": "mcp_approval_request",
                    "id": content.id,
                    "arguments": content.function_call.arguments,  # type: ignore[union-attr]
                    "name": content.function_call.name,  # type: ignore[union-attr]
                    "server_label": content.function_call.server_name,  # type: ignore[union-attr]
                }
            case "function_approval_response":
                return {
                    "type": "mcp_approval_response",
                    "approval_request_id": content.id,
                    "approve": content.approved,
                }
            case "mcp_server_tool_call":
                if not content.call_id:
                    return {}
                mcp_call: dict[str, Any] = {
                    "type": "mcp_call",
                    "id": content.call_id,
                    "server_label": content.server_name or "",
                    "name": content.tool_name or "",
                    "arguments": self._stringify_mcp_arguments(content.arguments),
                }
                approval_request_id = (content.additional_properties or {}).get("approval_request_id")
                if not isinstance(approval_request_id, str):
                    raw = content.raw_representation
                    approval_request_id = (
                        cast(Mapping[str, Any], raw).get("approval_request_id")
                        if isinstance(raw, Mapping)
                        else getattr(raw, "approval_request_id", None)
                    )
                if isinstance(approval_request_id, str) and approval_request_id:
                    mcp_call["approval_request_id"] = approval_request_id
                return mcp_call
            case "mcp_server_tool_result":
                if not content.call_id:
                    return {}
                return {
                    _AF_MCP_PENDING_OUTPUT_KEY: True,
                    "call_id": content.call_id,
                    "output": self._stringify_mcp_output(content.output),
                }
            case "hosted_file":
                # `input_file` is an input-only content type in the Responses API and is rejected
                # inside an assistant message. Hosted-file content on an assistant message
                # represents a citation produced by a hosted tool (e.g., file_search) and cannot be
                # meaningfully replayed as input — drop it. The accompanying text annotations carry
                # the citation context for round-tripping.
                if role == "assistant":
                    return {}
                openai_content_type = _get_openai_metadata(
                    content.additional_properties,
                    _OPENAI_CONTENT_TYPE_KEY,
                    "openai_content_type",
                )
                if openai_content_type == "input_image" or (
                    openai_content_type is None and content.media_type and content.has_top_level_media_type("image")
                ):
                    return {
                        "type": "input_image",
                        "file_id": content.file_id,
                        "detail": _get_openai_metadata(
                            content.additional_properties,
                            _OPENAI_IMAGE_DETAIL_KEY,
                            "detail",
                            default="auto",
                        ),
                    }
                return {
                    "type": "input_file",
                    "file_id": content.file_id,
                }
            case _:  # should catch UsageDetails and ErrorContent and HostedVectorStoreContent
                logger.debug("Unsupported content type passed (type: %s)", content.type)
                return {}

    @staticmethod
    def _shell_output_payloads_from_items(content: Content) -> list[dict[str, Any]] | None:
        """Extract structured shell output carried by canonical function-result items."""
        if not content.items:
            return None

        if all(item.type == "shell_command_output" for item in content.items):
            payloads: list[dict[str, Any]] = []
            for item in content.items:
                payload: dict[str, Any] = {
                    "stdout": item.stdout or "",
                    "stderr": item.stderr or "",
                    "timed_out": item.timed_out is True,
                }
                if item.exit_code is not None:
                    payload["exit_code"] = item.exit_code
                payloads.append(payload)
            return payloads

        if len(content.items) != 1 or content.items[0].type != "text":
            return None

        properties = content.items[0].additional_properties
        stdout = properties.get("stdout")
        stderr = properties.get("stderr")
        exit_code = properties.get("exit_code")
        truncated = properties.get("truncated", False)
        timed_out = properties.get("timed_out")
        if (
            isinstance(stdout, str)
            and isinstance(stderr, str)
            and type(exit_code) is int
            and type(truncated) is bool
            and type(timed_out) is bool
        ):
            if truncated:
                stdout = f"{stdout}\n[output truncated]" if stdout else "[output truncated]"
            return [
                {
                    "stdout": stdout,
                    "stderr": stderr,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                }
            ]
        return None

    @staticmethod
    def _to_local_shell_output_payload(content: Content) -> str:
        """Convert function tool output to the local shell JSON payload format."""
        payload: dict[str, Any]
        if isinstance(content.result, Mapping):
            payload = dict(content.result)  # type: ignore[assignment]
        elif structured_payloads := RawOpenAIChatClient._shell_output_payloads_from_items(content):
            payload = structured_payloads[0] if len(structured_payloads) == 1 else {"output": structured_payloads}
        else:
            payload = {
                "stdout": "" if content.result is None else str(content.result),
            }
        if "exit_code" not in payload and not bool(payload.get("timed_out", False)):
            payload["exit_code"] = 1 if content.exception is not None else 0
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _to_shell_call_output_payload(content: Content) -> list[dict[str, Any]]:
        """Convert function tool output to shell_call_output payload format."""
        payloads: list[dict[str, Any]]
        if isinstance(content.result, Mapping):
            mapped_payload: dict[str, Any] = dict(content.result)  # type: ignore[assignment]
            payloads = [mapped_payload]
        elif structured_payloads := RawOpenAIChatClient._shell_output_payloads_from_items(content):
            payloads = structured_payloads
        else:
            payloads = [{"stdout": "" if content.result is None else str(content.result)}]

        # Pass through native payload shape when tool already returns shell output entries.
        if len(payloads) == 1:
            direct_output = payloads[0].get("output")
            if isinstance(direct_output, list) and all(isinstance(item, Mapping) for item in direct_output):  # type: ignore[reportUnknownMemberType]
                return [dict(item) for item in direct_output]  # type: ignore[reportUnknownMemberType]

        output: list[dict[str, Any]] = []
        for payload in payloads:
            stdout = str(payload.get("stdout", ""))
            stderr = str(payload.get("stderr", ""))
            timed_out = bool(payload.get("timed_out", False))
            if timed_out:
                outcome: dict[str, Any] = {"type": "timeout"}
            else:
                exit_code_raw = payload.get("exit_code")
                try:
                    exit_code = (
                        int(exit_code_raw) if exit_code_raw is not None else (1 if content.exception is not None else 0)
                    )
                except (TypeError, ValueError):
                    exit_code = 1 if content.exception is not None else 0
                outcome = {"type": "exit", "exit_code": exit_code}
            output.append({
                "stdout": stdout,
                "stderr": stderr,
                "outcome": outcome,
            })
        return output

    def _image_generation_item_to_contents(self, item: Any) -> list[Content]:
        """Convert a completed ``image_generation_call`` output item into framework ``Content`` objects.

        Used by both the non-streaming parser and the streaming
        ``response.output_item.done`` handler. With the default ``partial_images=0``
        no ``response.image_generation_call.partial_image`` events are emitted, so the
        completed item is the only place the final base64 image is delivered.
        """
        image_output: Content | None = None
        image_result = getattr(item, "result", None)
        if image_result is not None:
            # item.result contains raw base64 string
            # so we call detect_media_type_from_base64 to get the media type and fallback to image/png
            image_output = Content.from_uri(
                uri=f"data:{detect_media_type_from_base64(data_str=image_result) or 'image/png'};base64,{image_result}",
                raw_representation=image_result,
            )
        image_id = getattr(item, "id", None)
        return [
            Content.from_image_generation_tool_call(
                image_id=image_id,
                raw_representation=item,
            ),
            Content.from_image_generation_tool_result(
                image_id=image_id,
                outputs=image_output,
                raw_representation=item,
            ),
        ]

    def _shell_item_to_contents(self, item: Any, local_shell_tool_name: str | None) -> list[Content]:
        """Convert a shell output item into framework ``Content`` objects.

        Handles ``shell_call``, ``local_shell_call``, and ``shell_call_output`` items.
        Used by both the non-streaming parser and the streaming
        ``response.output_item.done`` handler, where the item carries the fully
        populated ``action`` (commands are not available on the earlier
        ``response.output_item.added`` event, and there are no shell-specific
        streaming delta events).
        """
        contents: list[Content] = []
        item_type = getattr(item, "type", None)
        if item_type == "shell_call":
            raw_shell_call_id = getattr(item, "call_id", None)
            shell_call_id = raw_shell_call_id if isinstance(raw_shell_call_id, str) else ""
            raw_shell_call_item_id = getattr(item, "id", None)
            shell_call_item_id = raw_shell_call_item_id if isinstance(raw_shell_call_item_id, str) else ""
            action = getattr(item, "action", None)
            raw_shell_commands = getattr(action, "commands", None)
            shell_commands: list[str] = (
                cast("list[str]", raw_shell_commands)
                if isinstance(raw_shell_commands, list)
                and raw_shell_commands
                and all(isinstance(command, str) for command in cast("list[object]", raw_shell_commands))
                else []
            )
            shell_timeout_ms = getattr(action, "timeout_ms", None)
            shell_max_output = getattr(action, "max_output_length", None)
            item_environment: object = getattr(item, "environment", None)
            env_type: object = (
                cast("Mapping[str, object]", item_environment).get("type")
                if isinstance(item_environment, Mapping)
                else getattr(item_environment, "type", None)
            )
            is_local_environment: bool = bool(
                env_type == "local" or (item_environment is None and local_shell_tool_name is not None)
            )
            if (
                local_shell_tool_name
                and is_local_environment
                and shell_call_id
                and shell_call_item_id
                and shell_commands
            ):
                contents.append(
                    Content.from_function_call(
                        call_id=shell_call_id,
                        name=local_shell_tool_name,
                        arguments=json.dumps({"command": "\n".join(shell_commands).strip()}),
                        additional_properties=_openai_additional_properties(
                            {
                                _OPENAI_SHELL_OUTPUT_TYPE_NAMESPACE_KEY: OPENAI_SHELL_OUTPUT_TYPE_SHELL_CALL,
                                _OPENAI_LOCAL_SHELL_COMMAND_PARTS_NAMESPACE_KEY: shell_commands,
                            },
                            legacy={
                                OPENAI_SHELL_OUTPUT_TYPE_KEY: OPENAI_SHELL_OUTPUT_TYPE_SHELL_CALL,
                                OPENAI_LOCAL_SHELL_COMMAND_PARTS_KEY: shell_commands,
                            },
                        ),
                        raw_representation=item,
                    )
                )
            else:
                contents.append(
                    Content.from_shell_tool_call(
                        call_id=shell_call_id,
                        commands=shell_commands,
                        timeout_ms=shell_timeout_ms,
                        max_output_length=shell_max_output,
                        status=_provider_status(getattr(item, "status", None)),
                        raw_representation=item,
                    )
                )
                if (
                    local_shell_tool_name
                    and is_local_environment
                    and shell_call_id
                    and shell_call_item_id
                    and isinstance(raw_shell_commands, list)
                    and not raw_shell_commands
                ):
                    contents.append(
                        Content.from_shell_tool_result(
                            call_id=shell_call_id,
                            outputs=[],
                            max_output_length=shell_max_output,
                            additional_properties={_LOCAL_TOOL_RESULT_KEY: True},
                        )
                    )
        elif item_type == "local_shell_call":
            raw_local_call_id = getattr(item, "call_id", None)
            local_call_id = raw_local_call_id if isinstance(raw_local_call_id, str) else ""
            raw_local_call_item_id = getattr(item, "id", None)
            local_call_item_id = raw_local_call_item_id if isinstance(raw_local_call_item_id, str) else ""
            raw_local_command_parts = getattr(getattr(item, "action", None), "command", None)
            local_command_parts: list[str] = (
                cast("list[str]", raw_local_command_parts)
                if isinstance(raw_local_command_parts, list)
                and raw_local_command_parts
                and all(isinstance(part, str) for part in cast("list[object]", raw_local_command_parts))
                else []
            )
            local_command = shlex.join(local_command_parts) if local_command_parts else ""
            if local_shell_tool_name and local_call_id and local_call_item_id and local_command_parts:
                contents.append(
                    Content.from_function_call(
                        call_id=local_call_id,
                        name=local_shell_tool_name,
                        arguments=json.dumps({"command": local_command}),
                        additional_properties=_openai_additional_properties(
                            {
                                _OPENAI_SHELL_OUTPUT_TYPE_NAMESPACE_KEY: OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL,
                                _OPENAI_LOCAL_SHELL_CALL_ITEM_ID_NAMESPACE_KEY: local_call_item_id,
                                _OPENAI_LOCAL_SHELL_COMMAND_PARTS_NAMESPACE_KEY: local_command_parts,
                            },
                            legacy={
                                OPENAI_SHELL_OUTPUT_TYPE_KEY: OPENAI_SHELL_OUTPUT_TYPE_LOCAL_SHELL_CALL,
                                OPENAI_LOCAL_SHELL_CALL_ITEM_ID_KEY: local_call_item_id,
                                OPENAI_LOCAL_SHELL_COMMAND_PARTS_KEY: local_command_parts,
                            },
                        ),
                        raw_representation=item,
                    )
                )
            else:
                contents.append(
                    Content.from_shell_tool_call(
                        call_id=local_call_id,
                        commands=[local_command] if local_command else [],
                        timeout_ms=getattr(getattr(item, "action", None), "timeout_ms", None),
                        status=_provider_status(getattr(item, "status", None)),
                        raw_representation=item,
                    )
                )
        elif item_type == "shell_call_output":
            shell_output_call_id = getattr(item, "call_id", None) or ""
            shell_outputs: list[Content] = []
            for shell_out in getattr(item, "output", []) or []:
                s_exit_code: int | None = None
                s_timed_out: bool | None = None
                if outcome := getattr(shell_out, "outcome", None):
                    if getattr(outcome, "type", None) == "exit":
                        s_exit_code = getattr(outcome, "exit_code", None)
                        s_timed_out = False
                    elif getattr(outcome, "type", None) == "timeout":
                        s_timed_out = True
                shell_outputs.append(
                    Content.from_shell_command_output(
                        stdout=getattr(shell_out, "stdout", None),
                        stderr=getattr(shell_out, "stderr", None),
                        exit_code=s_exit_code,
                        timed_out=s_timed_out,
                        raw_representation=shell_out,
                    )
                )
            contents.append(
                Content.from_shell_tool_result(
                    call_id=shell_output_call_id,
                    outputs=shell_outputs,
                    max_output_length=getattr(item, "max_output_length", None),
                    raw_representation=item,
                )
            )
        return contents

    @staticmethod
    def _stringify_mcp_arguments(arguments: Any) -> str:
        """Render hosted-MCP tool-call arguments as a JSON string for the Responses API."""
        if arguments is None:
            return ""
        if isinstance(arguments, str):
            return arguments
        try:
            return json.dumps(arguments)
        except (TypeError, ValueError):
            return str(arguments)

    @staticmethod
    def _function_call_output_result(
        output: str | Sequence[ResponseFunctionCallOutputPart | Mapping[str, Any]],
    ) -> str | list[Content]:
        """Map a ``function_call_output`` result to framework content.

        ``output`` is either a string or a list of input-content parts. Returning the parts as a
        ``list[Content]`` is the shape `Content.from_function_result` documents as canonical. This
        preserves rich parts for framework consumers and OpenAI replay. The flat ``result`` still
        contains only text; transports such as the ordinary AG-UI result emitter read that field,
        not the rich items. String-shaped output remains unchanged.

        Parts are read field-by-field rather than through `isinstance`, because the field is typed
        as SDK models but transports and test doubles also deliver plain mappings, and the previous
        behaviour extracted text from those. A part carrying none of the payload fields, or a type
        this SDK version does not know, degrades to its JSON instead of disappearing.
        """
        if isinstance(output, str):
            return output

        parts: list[Content] = []
        for part in output:
            try:
                parts.append(RawOpenAIChatClient._output_part_content(part))
            except Exception:
                # A content factory validates its input, so odd provider data could otherwise
                # raise out of a streaming parse and fail the whole request. The part still
                # degrades to its JSON, which is the same promise the unknown-type path makes.
                logger.debug("Falling back to JSON for a function_call_output part.", exc_info=True)
                parts.append(RawOpenAIChatClient._output_part_as_text(part))
        return parts

    @staticmethod
    def _output_part_as_text(part: ResponseFunctionCallOutputPart | Mapping[str, Any]) -> Content:
        """Render a part as JSON text -- the degrade path, never a drop."""
        return Content.from_text(
            RawOpenAIChatClient._stringify_mcp_output(RawOpenAIChatClient._serialize_provider_payload(part)),
            raw_representation=part,
        )

    @staticmethod
    def _output_part_content(part: ResponseFunctionCallOutputPart | Mapping[str, Any]) -> Content:
        """Map one output part to framework content.

        Dispatched on the payload fields rather than on `type`, so a part shape a later SDK adds
        still maps if it carries a field we understand, and otherwise degrades through the caller.
        """
        field = partial(_output_part_field, part)
        detail = field("detail")
        openai_values: dict[str, Any] = {_OPENAI_IMAGE_DETAIL_KEY: detail} if detail else {}
        legacy_values: dict[str, Any] = {"detail": detail} if detail else {}
        if (part_type := field("type")) in ("input_image", "input_file"):
            openai_values[_OPENAI_CONTENT_TYPE_KEY] = part_type
            legacy_values["openai_content_type"] = part_type
        if filename := field("filename"):
            legacy_values["filename"] = filename
        extra = (
            _openai_additional_properties(openai_values, legacy=legacy_values)
            if openai_values or legacy_values
            else None
        )

        if part_type == "input_text" and isinstance(text := field("text"), str):
            return Content.from_text(text, raw_representation=part)

        if uri := (field("image_url") or field("file_url")):
            # Media type inferred from the URI so the content is not left untyped; a data URI
            # declares its own, and an unrecognised extension simply stays unset.
            return Content.from_uri(
                uri,
                media_type=_media_type_from_uri(uri),
                name=filename if isinstance(filename, str) else None,
                additional_properties=extra,
                raw_representation=part,
            )

        if file_id := field("file_id"):
            # Kept as a hosted-file reference rather than flattened to text. It is only resolvable
            # by the provider that issued it, but staying addressable lets a consumer decide that;
            # text would destroy the information.
            return Content.from_hosted_file(
                file_id,
                # Only when the filename yields one: a hosted reference whose type we do not
                # know is better left unset than asserted as octet-stream.
                media_type=_guess_media_type(field("filename"), fallback=None),
                name=field("filename"),
                additional_properties=extra,
                raw_representation=part,
            )

        if (
            isinstance(file_data := field("file_data"), str)
            and (decoded := _decode_base64_file_data(file_data)) is not None
        ):
            return Content.from_data(
                decoded,
                _guess_media_type(field("filename")) or "application/octet-stream",
                additional_properties=extra or None,
                raw_representation=part,
            )

        return RawOpenAIChatClient._output_part_as_text(part)

    @staticmethod
    def _stringify_mcp_output(output: Any) -> str:
        """Render a hosted-MCP tool-call result into the string `mcp_call.output` field.

        Accepts a string, a list of text-bearing Content objects (the form
        the chat client produces when parsing an `mcp_call` Responses item),
        or any other value. List entries that are dicts with the canonical
        MCP text-content shape (`{"text": "..."}`) are unwrapped to their
        text. Anything else falls back to JSON encoding rather than Python
        `repr`, so the wire payload stays parseable for downstream callers.
        """
        if output is None:
            return ""
        if isinstance(output, str):
            return output
        if isinstance(output, Sequence) and not isinstance(output, (str, bytes, bytearray)):
            # cast is for pyright (reportUnknownVariableType); mypy considers
            # it redundant after the isinstance narrowing.
            entries = cast(Sequence[Any], output)
            parts: list[str] = []
            for entry in entries:
                if isinstance(entry, str):
                    parts.append(entry)
                    continue
                text = getattr(entry, "text", None)
                if isinstance(text, str):
                    parts.append(text)
                    continue
                if isinstance(entry, Mapping):
                    mapping_text = cast(Any, entry).get("text")
                    if isinstance(mapping_text, str):
                        parts.append(mapping_text)
                        continue
                parts.append(json.dumps(entry, default=str))
            return "".join(parts)
        return json.dumps(output, default=str)

    @staticmethod
    def _coalesce_pending_mcp_results(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Merge pending hosted-MCP result markers onto matching mcp_call input items.

        See `_AF_MCP_PENDING_OUTPUT_KEY`. The Responses API expects a single
        `mcp_call` input item carrying both `arguments` and `output`, so a
        result Content cannot be its own input item. Any unmatched markers
        are dropped (debug-logged); surfacing them as standalone items
        would produce the orphan `function_call_output` / `mcp_call_output`
        the API rejects.
        """
        out: list[dict[str, Any]] = []
        for item in items:
            if item.get(_AF_MCP_PENDING_OUTPUT_KEY):
                target_call_id = item.get("call_id")
                target = next(
                    (
                        existing
                        for existing in reversed(out)
                        if existing.get("type") == "mcp_call" and existing.get("id") == target_call_id
                    ),
                    None,
                )
                if target is not None:
                    if target.get("output") is None:
                        target["output"] = item.get("output")
                else:
                    logger.debug(
                        "Dropping orphan mcp_server_tool_result for call_id=%s; "
                        "no matching mcp_call appeared in input.",
                        target_call_id,
                    )
                continue
            out.append(item)
        return out

    @classmethod
    def _prepare_shell_transcript_item_for_openai(
        cls,
        content: Content,
        *,
        expected_type: Literal["shell_call", "shell_call_output", "local_shell_call"],
    ) -> dict[str, Any]:
        """Restore a provider-issued shell transcript item for stateless replay."""
        if (
            expected_type == "shell_call_output"
            and content.raw_representation is None
            and content.call_id
            and content.outputs == []
        ):
            output: dict[str, Any] = {"type": "shell_call_output", "call_id": content.call_id, "output": []}
            if content.max_output_length is not None:
                output["max_output_length"] = content.max_output_length
            return output
        payload = cls._serialize_provider_payload(content.raw_representation)
        if isinstance(payload, Mapping):
            typed_payload = cast("Mapping[str, Any]", payload)
            raw_call_id = typed_payload.get("call_id")
            try:
                if expected_type == "shell_call":
                    ResponseFunctionShellToolCall.model_validate(typed_payload)
                elif expected_type == "shell_call_output":
                    ResponseFunctionShellToolCallOutput.model_validate(typed_payload)
                else:
                    TypeAdapter(LocalShellCall).validate_python(typed_payload)
            except ValidationError:
                pass
            else:
                if isinstance(raw_call_id, str) and raw_call_id and raw_call_id == content.call_id:
                    return dict(typed_payload)
        raise ChatClientInvalidRequestException(
            f"Stateless replay cannot reconstruct {expected_type} for shell call {content.call_id!r}. "
            "Use service-side continuation or preserve the original provider response item."
        )

    @staticmethod
    def _serialize_provider_payload(value: Any) -> Any:
        """Convert OpenAI SDK objects into JSON-serializable Python values."""
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json", exclude_none=True)
        if isinstance(value, Mapping):
            return {str(key): RawOpenAIChatClient._serialize_provider_payload(item) for key, item in value.items()}  # type: ignore[reportUnknownVariableType]
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return [RawOpenAIChatClient._serialize_provider_payload(item) for item in value]  # type: ignore[reportUnknownVariableType]
        return value

    def _parse_computer_safety_checks(self, value: Any) -> list[ComputerSafetyCheck] | None:
        if value is None:
            return None
        serialized = self._serialize_provider_payload(value)
        if not isinstance(serialized, list):
            raise ChatClientInvalidRequestException("Computer safety checks must be a list.")
        checks: list[ComputerSafetyCheck] = []
        for check in cast("list[object]", serialized):
            if not isinstance(check, Mapping):
                raise ChatClientInvalidRequestException("Computer safety checks require an id.")
            check_fields = cast("Mapping[str, object]", check)
            check_id = check_fields.get("id")
            if not isinstance(check_id, str) or not check_id:
                raise ChatClientInvalidRequestException("Computer safety checks require an id.")
            parsed: ComputerSafetyCheck = {"id": check_id}
            code = check_fields.get("code")
            if code is not None:
                if not isinstance(code, str):
                    raise ChatClientInvalidRequestException("Computer safety check code must be a string.")
                parsed["code"] = code
            message = check_fields.get("message")
            if message is not None:
                if not isinstance(message, str):
                    raise ChatClientInvalidRequestException("Computer safety check message must be a string.")
                parsed["message"] = message
            checks.append(parsed)
        return checks

    def _parse_computer_tool_call_content(self, item: Any) -> Content:
        actions = getattr(item, "actions", None)
        singular_action = getattr(item, "action", None)
        is_preview = actions is None and singular_action is not None
        serialized = self._serialize_provider_payload([singular_action] if is_preview else actions)
        if not isinstance(serialized, list) or not serialized:
            raise ChatClientInvalidRequestException("Computer call is missing its ordered actions.")
        parsed_actions: list[dict[str, Any]] = []
        for action in cast("list[object]", serialized):
            if not isinstance(action, Mapping):
                raise ChatClientInvalidRequestException("Computer call actions must be objects.")
            parsed_actions.append(dict(cast("Mapping[str, Any]", action)))
        item_id = getattr(item, "id", None)
        call_id = getattr(item, "call_id", None)
        if not isinstance(item_id, str) or not isinstance(call_id, str):
            raise ChatClientInvalidRequestException("Computer call is missing its item id or call_id.")
        additional_properties = (
            _openai_additional_properties(
                {_OPENAI_COMPUTER_ACTION_FORMAT_KEY: "single"},
                legacy={"computer_action_format": "single"},
            )
            if is_preview
            else None
        )
        return Content.from_computer_tool_call(
            id=item_id,
            call_id=call_id,
            actions=parsed_actions,
            status=_provider_status(getattr(item, "status", None)),
            pending_safety_checks=self._parse_computer_safety_checks(getattr(item, "pending_safety_checks", None)),
            additional_properties=additional_properties,
            raw_representation=item,
        )

    def _parse_computer_tool_result_content(self, item: Any) -> Content:
        raw_output = self._serialize_provider_payload(getattr(item, "output", None))
        if not isinstance(raw_output, Mapping):
            raise ChatClientInvalidRequestException("Computer call output must contain a computer screenshot.")
        output = cast("Mapping[str, object]", raw_output)
        if output.get("type") != "computer_screenshot":
            raise ChatClientInvalidRequestException("Computer call output must contain a computer screenshot.")
        image_url = output.get("image_url")
        file_id = output.get("file_id")
        detail = output.get("detail")
        openai_screenshot_properties: dict[str, Any] = {}
        legacy_screenshot_properties: dict[str, Any] = {}
        if detail is not None:
            openai_screenshot_properties[_OPENAI_IMAGE_DETAIL_KEY] = detail
            legacy_screenshot_properties["detail"] = detail
        if isinstance(image_url, str) and image_url:
            screenshot = Content.from_uri(
                image_url,
                file_id=file_id if isinstance(file_id, str) else None,
                additional_properties=_openai_additional_properties(
                    openai_screenshot_properties,
                    legacy={
                        **legacy_screenshot_properties,
                        **({"file_id": file_id} if isinstance(file_id, str) else {}),
                    },
                ),
            )
        elif isinstance(file_id, str) and file_id:
            if isinstance(image_url, str) and image_url:
                openai_screenshot_properties["image_url"] = image_url
                legacy_screenshot_properties["image_url"] = image_url
            screenshot = Content.from_hosted_file(
                file_id=file_id,
                additional_properties=_openai_additional_properties(
                    openai_screenshot_properties,
                    legacy=legacy_screenshot_properties,
                ),
            )
        else:
            raise ChatClientInvalidRequestException("Computer screenshot is missing its image URL or file ID.")
        call_id = getattr(item, "call_id", None)
        if not isinstance(call_id, str) or not call_id:
            raise ChatClientInvalidRequestException("Computer call output is missing its call_id.")
        return Content.from_computer_tool_result(
            id=getattr(item, "id", None),
            call_id=call_id,
            screenshot=screenshot,
            status=_provider_status(getattr(item, "status", None)),
            acknowledged_safety_checks=self._parse_computer_safety_checks(
                getattr(item, "acknowledged_safety_checks", None)
            ),
            raw_representation=item,
        )

    @staticmethod
    def _mark_completed_computer_calls(contents: Sequence[Content]) -> None:
        """Pair completed outputs with preceding calls without hiding either transcript item."""
        open_calls: dict[str, deque[Content]] = {}
        for content in contents:
            if content.type == "computer_tool_call" and content.user_input_request and content.call_id:
                open_calls.setdefault(content.call_id, deque()).append(content)
            elif (
                content.type == "computer_tool_result"
                and content.call_id
                and content.status in (None, "completed")
                and (calls := open_calls.get(content.call_id))
            ):
                call = calls.popleft()
                call.user_input_request = False
                call.informational_only = True

    @staticmethod
    def _parse_azure_ai_search_output_payload(output: Any) -> Mapping[str, Any] | None:
        """Parse an Azure AI Search tool output payload from a streamed Responses event."""
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except json.JSONDecodeError:
                logger.debug("Unable to parse Azure AI Search call output JSON.", exc_info=True)
                return None

        output = RawOpenAIChatClient._serialize_provider_payload(output)
        if isinstance(output, Mapping):
            return cast("Mapping[str, Any]", output)
        return None

    @staticmethod
    def _extract_azure_ai_search_output_payload(event: Any) -> Mapping[str, Any] | None:
        """Return Azure AI Search output payload from either a top-level event or its nested item."""
        payload = RawOpenAIChatClient._parse_azure_ai_search_output_payload(getattr(event, "output", None))
        if payload is not None:
            return payload

        item = getattr(event, "item", None)
        if getattr(item, "type", None) == _AZURE_AI_SEARCH_CALL_OUTPUT_TYPE:
            return RawOpenAIChatClient._parse_azure_ai_search_output_payload(getattr(item, "output", None))
        return None

    @staticmethod
    def _extract_azure_ai_search_get_urls(event: Any) -> list[str]:
        """Extract per-document Azure AI Search REST URLs from a streamed Responses event."""
        event_type = getattr(event, "type", None)
        if event_type not in _AZURE_AI_SEARCH_OUTPUT_EVENT_TYPES and not (
            isinstance(event_type, str) and event_type.startswith(_AZURE_AI_SEARCH_OUTPUT_EVENT_PREFIX)
        ):
            return []

        payload = RawOpenAIChatClient._extract_azure_ai_search_output_payload(event)
        if payload is None:
            return []

        get_urls = payload.get("get_urls")
        if not isinstance(get_urls, Sequence) or isinstance(get_urls, (str, bytes, bytearray)):
            return []

        urls: list[str] = []
        for url in cast("Sequence[object]", get_urls):
            if isinstance(url, str) and url:
                urls.append(url)
        return urls

    @staticmethod
    def _azure_ai_search_doc_index(annotation: Annotation) -> int | None:
        """Return the document index encoded in a Foundry Azure AI Search `doc_N` citation title."""
        title = annotation.get("title")
        if not isinstance(title, str) or not title.startswith("doc_"):
            return None
        index_text = title.removeprefix("doc_")
        if not index_text.isdigit():
            return None
        return int(index_text)

    @classmethod
    def _enrich_streamed_azure_ai_search_citations(cls, updates: Sequence[ChatResponseUpdate]) -> None:
        """Enrich streamed Azure AI Search citation annotations with per-document REST URLs."""
        # Azure AI Search citations are numbered with global `doc_N` ordinals across the
        # whole streamed response, so concatenate `get_urls` in event order before resolving them.
        get_urls: list[str] = []
        for update in updates:
            get_urls.extend(cls._extract_azure_ai_search_get_urls(update.raw_representation))
        if not get_urls:
            return

        for update in updates:
            for content in update.contents:
                if content.type != "text" or not content.annotations:
                    continue
                for annotation in content.annotations:
                    if annotation.get("type") != "citation" or annotation.get("file_id"):
                        continue

                    doc_index = cls._azure_ai_search_doc_index(annotation)
                    if doc_index is None or doc_index >= len(get_urls):
                        continue

                    additional_properties = annotation.get("additional_properties")
                    if not isinstance(additional_properties, dict):
                        additional_properties = {}
                        annotation["additional_properties"] = additional_properties
                    if "get_url" in additional_properties:
                        continue

                    additional_properties["get_url"] = get_urls[doc_index]

    @staticmethod
    def _extract_mcp_search_documents_from_text(text: str) -> dict[str, Mapping[str, Any]]:
        """Extract MCP search-index document metadata JSON objects from hosted-MCP output text."""
        documents: dict[str, Mapping[str, Any]] = {}
        decoder = json.JSONDecoder()
        start = 0
        while True:
            object_start = text.find("{", start)
            if object_start < 0:
                return documents
            try:
                value, offset = decoder.raw_decode(text[object_start:])
            except json.JSONDecodeError:
                start = object_start + 1
                continue
            if isinstance(value, Mapping):
                document = cast("Mapping[str, Any]", value)
                document_id = document.get("id")
                if isinstance(document_id, str) and document_id:
                    documents[document_id] = document
            start = object_start + offset

    @classmethod
    def _extract_mcp_search_documents_from_content(cls, content: Content) -> dict[str, Mapping[str, Any]]:
        """Extract MCP search-index document metadata from an MCP tool-result content item."""
        documents: dict[str, Mapping[str, Any]] = {}
        if content.type != "mcp_server_tool_result":
            return documents

        def _add_from_output(output: Any) -> None:
            if isinstance(output, str):
                documents.update(cls._extract_mcp_search_documents_from_text(output))
                return
            if isinstance(output, Content):
                if output.type == "text" and isinstance(output.text, str):
                    documents.update(cls._extract_mcp_search_documents_from_text(output.text))
                return
            if isinstance(output, Sequence) and not isinstance(output, (str, bytes, bytearray)):
                for item in cast("Sequence[object]", output):
                    _add_from_output(item)

        _add_from_output(content.output)
        raw_output = getattr(content.raw_representation, "output", None)
        _add_from_output(raw_output)
        return documents

    @staticmethod
    def _mcp_search_document_id(annotation: Annotation) -> str | None:
        """Return the document id encoded in an `mcp://searchindex/<id>` citation."""
        for key in ("url", "title"):
            value = annotation.get(key)
            if isinstance(value, str) and value.startswith("mcp://searchindex/"):
                return value.removeprefix("mcp://searchindex/").split("?", 1)[0].split("#", 1)[0]
        return None

    @classmethod
    def _enrich_mcp_search_citations(cls, contents: Sequence[Content]) -> None:
        """Add MCP search-index document metadata to matching citation annotations."""
        documents: dict[str, Mapping[str, Any]] = {}
        for content in contents:
            documents.update(cls._extract_mcp_search_documents_from_content(content))
        if not documents:
            return

        for content in contents:
            if content.type != "text" or not content.annotations:
                continue
            for annotation in content.annotations:
                document_id = cls._mcp_search_document_id(annotation)
                if document_id is None:
                    continue
                document = documents.get(document_id)
                if document is None:
                    continue
                additional_properties = annotation.setdefault("additional_properties", {})
                additional_properties.setdefault("mcp_document_id", document_id)
                document_title = document.get("title")
                if isinstance(document_title, str) and document_title:
                    additional_properties.setdefault("document_title", document_title)
                source = document.get("source")
                if isinstance(source, str) and source:
                    additional_properties.setdefault("source", source)

    @staticmethod
    def _get_search_tool_name(item_type: str) -> str:
        """Map OpenAI search output item types to unified content tool names."""
        return "web_search" if item_type == "web_search_call" else "file_search"

    def _parse_search_tool_call_content(self, item: Any) -> Content:
        """Create unified search tool call content from an OpenAI search output item."""
        item_type = getattr(item, "type", "")
        call_id = getattr(item, "id", None) or getattr(item, "call_id", None) or ""
        if item_type == "web_search_call":
            arguments = self._serialize_provider_payload(getattr(item, "action", None))
        else:
            arguments = {"queries": list(getattr(item, "queries", []) or [])}
        return Content.from_search_tool_call(
            call_id=call_id,
            tool_name=self._get_search_tool_name(item_type),
            arguments=arguments,
            status=_provider_status(getattr(item, "status", None)),
            raw_representation=item,
        )

    def _parse_search_tool_result_content(self, item: Any) -> Content:
        """Create unified search tool result content from an OpenAI search output item."""
        item_type = getattr(item, "type", "")
        call_id = getattr(item, "id", None) or getattr(item, "call_id", None) or ""
        if item_type == "web_search_call":
            result = {"action": self._serialize_provider_payload(getattr(item, "action", None))}
            additional_properties = None
        else:
            result = {"results": self._serialize_provider_payload(getattr(item, "results", None))}
            queries = self._serialize_provider_payload(getattr(item, "queries", None))
            additional_properties = _openai_additional_properties({_OPENAI_SEARCH_QUERIES_KEY: queries})
        return Content.from_search_tool_result(
            call_id=call_id,
            tool_name=self._get_search_tool_name(item_type),
            result=result,
            status=_provider_status(getattr(item, "status", None)),
            additional_properties=additional_properties,
            raw_representation=item,
        )

    def _parse_hosted_function_call_content(
        self,
        item: ResponseCustomToolCall | ResponseToolSearchCall,
        *,
        name: str,
        arguments: Any = None,
    ) -> Content:
        """Create informational-only function call content for hosted Responses items."""
        openai_properties: dict[str, Any] = {"item_type": item.type}
        legacy_properties: dict[str, Any] = {"item_type": item.type}
        match item.type:
            case "custom_tool_call":
                call_id = item.call_id
                if item.id:
                    openai_properties[_OPENAI_ITEM_ID_KEY] = item.id
                    legacy_properties["item_id"] = item.id
                if item.namespace:
                    openai_properties["namespace"] = item.namespace
                    legacy_properties["namespace"] = item.namespace
            case "tool_search_call":
                call_id = item.call_id or item.id
                openai_properties[_OPENAI_ITEM_ID_KEY] = item.id
                legacy_properties["item_id"] = item.id
                openai_properties["execution"] = item.execution
                legacy_properties["execution"] = item.execution
                if item.created_by:
                    openai_properties["created_by"] = item.created_by
                    legacy_properties["created_by"] = item.created_by
        return Content.from_function_call(
            call_id=call_id,
            name=name,
            arguments=self._serialize_provider_payload(arguments),
            informational_only=True,
            hosted=True,
            status=_provider_status(getattr(item, "status", None)),
            additional_properties=_openai_additional_properties(openai_properties, legacy=legacy_properties),
            raw_representation=item,
        )

    def _parse_function_call_output_content(self, item: ResponseFunctionToolCallOutputItem, call_id: str) -> Content:
        """Create function result content for a Responses ``function_call_output`` item.

        A hosted tool that executes server-side -- for example a Foundry Toolbox dispatching
        through its generic ``call_tool`` wrapper -- returns its result as a standalone
        ``function_call_output`` item rather than on the originating call item. Parsing it keeps
        the call/result pair intact for transports such as AG-UI, which otherwise sees a tool call
        with no result and falls back to treating it as declaration-only (issue #8068).

        ``output`` is either a string or a list of input-content parts. The list form is mapped to
        canonical ``Content`` items by :meth:`_function_call_output_result`, so a returned image or
        file stays addressable instead of arriving as JSON inside a text item.
        """
        openai_properties: dict[str, Any] = {"item_type": item.type}
        legacy_properties: dict[str, Any] = {"item_type": item.type, "status": item.status}
        if item.id:
            openai_properties[_OPENAI_ITEM_ID_KEY] = item.id
            legacy_properties["item_id"] = item.id
        # `name` (and the other caller-attribution fields) only exist on newer openai SDKs; the
        # declared floor of 2.25.0 ships only call_id/id/output/status/type.
        if tool_name := getattr(item, "name", None):
            openai_properties["name"] = tool_name
            legacy_properties["name"] = tool_name
        return Content.from_function_result(
            call_id=call_id,
            result=self._function_call_output_result(item.output),
            status=item.status,
            additional_properties=_openai_additional_properties(openai_properties, legacy=legacy_properties),
            raw_representation=item,
        )

    # region Parse methods
    def _get_finish_reason_from_openai_response(self, response: Any) -> FinishReason | None:
        """Get the framework finish reason from a terminal Responses API response."""
        incomplete_reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        if incomplete_reason == "content_filter":
            return FinishReason("content_filter")
        if incomplete_reason == "max_output_tokens":
            return FinishReason("length")
        if getattr(response, "status", None) != "completed":
            return None
        if _has_blocked_azure_content_filter(response):
            return FinishReason("content_filter")
        if any(
            getattr(item, "type", None) in ("function_call", "computer_call")
            for item in getattr(response, "output", ())
        ):
            return FinishReason("tool_calls")
        return FinishReason("stop")

    def _parse_response_from_openai(
        self,
        response: OpenAIResponse | ParsedResponse[BaseModel],
        options: dict[str, Any],
    ) -> ChatResponse:
        """Parse an OpenAI Responses API response into a ChatResponse."""
        response_format = options.get("response_format")
        pydantic_response_format = (
            response_format if isinstance(response_format, type) and issubclass(response_format, BaseModel) else None
        )
        finish_reason = self._get_finish_reason_from_openai_response(response)
        if (
            options.get(_VALIDATE_RESPONSE_FORMAT_OPTION, True)
            and pydantic_response_format is not None
            and getattr(response, "output_parsed", None) is None
            and finish_reason != "content_filter"
            and getattr(response, "status", None) not in ("in_progress", "queued")
        ):
            try:
                response = self._parse_response_with_format(response, pydantic_response_format)
            except Exception as ex:
                self._handle_request_error(ex)

        structured_response = cast("BaseModel | None", getattr(response, "output_parsed", None))

        metadata: dict[str, Any] = response.metadata or {}
        messages: list[Message] = []
        local_shell_tool_name = self._get_local_shell_tool_name(options.get("tools"))

        def contents_for_message(message_id: str | None = None) -> list[Content]:
            if not messages or (message_id and messages[-1].message_id and messages[-1].message_id != message_id):
                messages.append(Message(role="assistant", contents=[], message_id=message_id))
            elif message_id:
                messages[-1].message_id = message_id
            return messages[-1].contents

        try:
            response_outputs = response.output
        except AttributeError:
            response_outputs = []
        for item in response_outputs:
            message_id = cast(Any, item).id if item.type == "message" else None
            contents = contents_for_message(message_id if isinstance(message_id, str) else None)
            match item.type:
                # types:
                # ParsedResponseOutputMessage[Unknown] |
                # ParsedResponseFunctionToolCall |
                # ResponseFileSearchToolCall |
                # ResponseFunctionWebSearch |
                # ResponseComputerToolCall |
                # ResponseReasoningItem |
                # MCPCall |
                # MCPApprovalRequest |
                # ImageGenerationCall |
                # LocalShellCall |
                # LocalShellCallAction |
                # MCPListTools |
                # ResponseCodeInterpreterToolCall |
                # ResponseCustomToolCall |
                # ParsedResponseOutputMessage[BaseModel] |
                # ResponseOutputMessage |
                # ResponseFunctionToolCall
                case "message":  # ResponseOutputMessage
                    for message_content in item.content:
                        match message_content.type:
                            case "output_text":
                                logprobs = getattr(cast(Any, message_content), "logprobs", None)
                                text_content = Content.from_text(
                                    text=message_content.text,
                                    additional_properties=(
                                        _openai_additional_properties(
                                            {_OPENAI_LOGPROBS_KEY: self._serialize_provider_payload(logprobs)},
                                            legacy={"logprobs": self._serialize_provider_payload(logprobs)},
                                        )
                                        if logprobs is not None
                                        else None
                                    ),
                                    raw_representation=message_content,
                                )
                                metadata.update(self._get_metadata_from_response(message_content))
                                if message_content.annotations:
                                    text_content.annotations = []
                                    for annotation in message_content.annotations:
                                        match annotation.type:
                                            case "file_path":
                                                text_content.annotations.append(  # pyright: ignore[reportUnknownMemberType]
                                                    Annotation(
                                                        type="citation",
                                                        file_id=annotation.file_id,
                                                        additional_properties={
                                                            "index": annotation.index,
                                                        },
                                                        raw_representation=annotation,
                                                    )
                                                )
                                            case "file_citation":
                                                text_content.annotations.append(  # pyright: ignore[reportUnknownMemberType]
                                                    Annotation(
                                                        type="citation",
                                                        url=annotation.filename,
                                                        file_id=annotation.file_id,
                                                        raw_representation=annotation,
                                                        additional_properties={
                                                            "index": annotation.index,
                                                        },
                                                    )
                                                )
                                            case "url_citation":
                                                text_content.annotations.append(  # pyright: ignore[reportUnknownMemberType]
                                                    Annotation(
                                                        type="citation",
                                                        title=annotation.title,
                                                        url=annotation.url,
                                                        annotated_regions=[
                                                            TextSpanRegion(
                                                                type="text_span",
                                                                start_index=annotation.start_index,
                                                                end_index=annotation.end_index,
                                                            )
                                                        ],
                                                        raw_representation=annotation,
                                                    )
                                                )
                                            case "container_file_citation":
                                                text_content.annotations.append(  # pyright: ignore[reportUnknownMemberType]
                                                    Annotation(
                                                        type="citation",
                                                        file_id=annotation.file_id,
                                                        url=annotation.filename,
                                                        additional_properties={
                                                            "container_id": annotation.container_id,
                                                        },
                                                        annotated_regions=[
                                                            TextSpanRegion(
                                                                type="text_span",
                                                                start_index=annotation.start_index,
                                                                end_index=annotation.end_index,
                                                            )
                                                        ],
                                                        raw_representation=annotation,
                                                    )
                                                )
                                            case _:
                                                logger.debug(
                                                    "Unparsed annotation type: %s",
                                                    annotation.type,
                                                )
                                contents.append(text_content)
                            case "refusal":
                                contents.append(
                                    Content.from_text(
                                        text=message_content.refusal,
                                        additional_properties=_refusal_additional_properties(),
                                        raw_representation=message_content,
                                    )
                                )
                case "reasoning":  # ResponseOutputReasoning
                    added_reasoning = False
                    encrypted_content = getattr(item, "encrypted_content", None)
                    if item_content := getattr(item, "content", None):
                        for index, reasoning_content in enumerate(item_content):
                            additional_properties = _openai_additional_properties(
                                {
                                    _OPENAI_REASONING_TEXT_KEY: True,
                                    _OPENAI_ITEM_ID_KEY: item.id,
                                    "content_index": index,
                                },
                                legacy={"reasoning_text": True},
                            )
                            if hasattr(item, "summary") and item.summary and index < len(item.summary):
                                additional_properties["openai"]["summary"] = self._serialize_provider_payload(
                                    item.summary[index]
                                )
                                additional_properties["summary"] = item.summary[index]
                            contents.append(
                                Content.from_text_reasoning(
                                    id=item.id,
                                    text=reasoning_content.text,
                                    protected_data=encrypted_content if not added_reasoning else None,
                                    status=_provider_status(getattr(item, "status", None)),
                                    raw_representation=reasoning_content,
                                    additional_properties=additional_properties or None,
                                )
                            )
                            added_reasoning = True
                    if item_summary := getattr(item, "summary", None):
                        for index, summary in enumerate(item_summary):
                            contents.append(
                                Content.from_text_reasoning(
                                    id=item.id,
                                    text=summary.text,
                                    protected_data=encrypted_content if not added_reasoning else None,
                                    status=_provider_status(getattr(item, "status", None)),
                                    raw_representation=summary,
                                    additional_properties=_openai_additional_properties({
                                        _OPENAI_ITEM_ID_KEY: item.id,
                                        "summary_index": index,
                                    }),
                                )
                            )
                            added_reasoning = True
                    if not added_reasoning:
                        # Reasoning item with no visible text (e.g. encrypted reasoning).
                        # Always emit an empty marker so co-occurrence detection can be done
                        additional_properties_empty: dict[str, Any] = {}
                        contents.append(
                            Content.from_text_reasoning(
                                id=item.id,
                                text="",
                                protected_data=encrypted_content,
                                status=_provider_status(getattr(item, "status", None)),
                                raw_representation=item,
                                additional_properties=additional_properties_empty or None,
                            )
                        )
                case "code_interpreter_call":  # ResponseOutputCodeInterpreterCall
                    call_id = getattr(item, "call_id", None) or getattr(item, "id", None)
                    outputs: list[Content] = []
                    if item_outputs := getattr(item, "outputs", None):
                        for code_output in item_outputs:
                            if getattr(code_output, "type", None) == "logs":
                                outputs.append(
                                    Content.from_text(
                                        text=code_output.logs,
                                        raw_representation=code_output,
                                    )
                                )
                            elif getattr(code_output, "type", None) == "image":
                                outputs.append(
                                    Content.from_uri(
                                        uri=code_output.url,
                                        raw_representation=code_output,
                                        media_type="image",
                                    )
                                )
                    if code := getattr(item, "code", None):
                        contents.append(
                            Content.from_code_interpreter_tool_call(
                                call_id=call_id,
                                inputs=[Content.from_text(text=code, raw_representation=item)],
                                status=_provider_status(getattr(item, "status", None)),
                                raw_representation=item,
                            )
                        )
                    contents.append(
                        Content.from_code_interpreter_tool_result(
                            call_id=call_id,
                            outputs=outputs,
                            status=_provider_status(getattr(item, "status", None)),
                            raw_representation=item,
                        )
                    )
                case "function_call":  # ResponseOutputFunctionCall
                    contents.append(
                        Content.from_function_call(
                            call_id=item.call_id,
                            name=item.name,
                            arguments=item.arguments,
                            informational_only=item.name == local_shell_tool_name,
                            status=item.status,
                            additional_properties=_openai_additional_properties(
                                {_OPENAI_ITEM_ID_KEY: item.id},
                                legacy={"fc_id": item.id, "status": item.status},
                            ),
                            raw_representation=item,
                        )
                    )
                case "computer_call":
                    contents.append(self._parse_computer_tool_call_content(item))
                case _ if getattr(item, "type", None) == "computer_call_output":
                    # The 2.25 SDK omits this model from the response output union.
                    contents.append(self._parse_computer_tool_result_content(item))
                case _ if getattr(item, "type", None) == "function_call_output":
                    # The 2.25 SDK exposes this model but omits it from the response output union.
                    output_item = cast(ResponseFunctionToolCallOutputItem, item)
                    if (output_call_id := _pairable_function_call_output_call_id(output_item)) is not None:
                        contents.append(self._parse_function_call_output_content(output_item, output_call_id))
                case "custom_tool_call":
                    contents.append(
                        self._parse_hosted_function_call_content(item, name=item.name, arguments=item.input)
                    )
                case "tool_search_call":
                    contents.append(
                        self._parse_hosted_function_call_content(
                            item,
                            name="tool_search",
                            arguments=item.arguments,
                        )
                    )
                case "web_search_call" | "file_search_call":
                    contents.append(self._parse_search_tool_call_content(item))
                    contents.append(self._parse_search_tool_result_content(item))
                case "mcp_approval_request":  # ResponseOutputMcpApprovalRequest
                    contents.append(
                        Content.from_function_approval_request(
                            id=item.id,
                            function_call=Content.from_function_call(
                                call_id=item.id,
                                name=item.name,
                                arguments=item.arguments,
                                hosted=True,
                                server_name=item.server_label,
                                additional_properties={"server_label": item.server_label},
                                raw_representation=item,
                            ),
                        )
                    )
                case "mcp_call":
                    call_id = getattr(item, "id", None) or getattr(item, "call_id", None) or ""
                    contents.append(
                        Content.from_mcp_server_tool_call(
                            call_id=call_id,
                            tool_name=item.name,
                            server_name=item.server_label,
                            arguments=item.arguments,
                            raw_representation=item,
                        )
                    )
                    if item.output is not None:
                        contents.append(
                            Content.from_mcp_server_tool_result(
                                call_id=call_id,
                                output=[Content.from_text(text=item.output)],
                                raw_representation=item,
                            )
                        )
                case "image_generation_call":  # ResponseOutputImageGenerationCall
                    contents.extend(self._image_generation_item_to_contents(item))
                case "shell_call" | "local_shell_call" | "shell_call_output":
                    contents.extend(self._shell_item_to_contents(item, local_shell_tool_name))
                case _:
                    logger.debug("Unparsed output of type: %s: %s", item.type, item)
        if not messages:
            messages.append(Message(role="assistant", contents=[]))
        all_contents = [content for message in messages for content in message.contents]
        self._mark_completed_computer_calls(all_contents)
        args: dict[str, Any] = {
            "response_id": response.id,
            "created_at": datetime.fromtimestamp(response.created_at, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            ),
            "messages": messages,
            "model": response.model,
            "additional_properties": metadata,
            "raw_representation": response,
        }

        if conversation_id := self._get_conversation_id(response, options.get("store")):
            args["conversation_id"] = conversation_id
        if response.usage and (usage_details := self._parse_usage_from_openai(response.usage)):
            args["usage_details"] = usage_details
        if finish_reason:
            args["finish_reason"] = finish_reason
        is_pydantic_response_format = pydantic_response_format is not None
        if structured_response is not None:
            args["value"] = structured_response
        elif response_format and (
            not is_pydantic_response_format
            or (not isinstance(response, ParsedResponse) and args.get("finish_reason") != "content_filter")
        ):
            args["response_format"] = response_format
        # Set continuation_token when background operation is still in progress
        if response.status and response.status in ("in_progress", "queued"):
            args["continuation_token"] = OpenAIContinuationToken(response_id=response.id)
        chat_response = ChatResponse(**args)
        for message in chat_response.messages:
            _set_responses_stream_part_ids(message.contents)
        self._enrich_mcp_search_citations(all_contents)
        return chat_response

    def _parse_annotation_from_openai(self, annotation: Any, annotation_index: int) -> Annotation | None:
        """Parse a text annotation from an SDK object or streaming annotation dictionary."""

        def get_value(key: str) -> Any:
            if isinstance(annotation, dict):
                return cast("dict[str, Any]", annotation).get(key)
            return getattr(annotation, key, None)

        annotation_type = get_value("type")
        properties: dict[str, Any] = {"annotation_index": annotation_index}
        if annotation_type in ("file_path", "file_citation", "container_file_citation"):
            file_id = get_value("file_id")
            if not file_id:
                logger.debug("Skipping %s annotation without a file_id", annotation_type)
                return None
            parsed = Annotation(
                type="citation",
                file_id=str(file_id),
                additional_properties=properties,
                raw_representation=annotation,
            )
            if annotation_type == "container_file_citation":
                properties["container_id"] = get_value("container_id")
            else:
                properties["index"] = get_value("index")
            if annotation_type != "file_path":
                parsed["url"] = get_value("filename")
        elif annotation_type == "url_citation":
            url = get_value("url")
            if not url:
                logger.debug("Skipping url_citation annotation without a url")
                return None
            parsed = Annotation(
                type="citation",
                title=get_value("title") or "",
                url=str(url),
                additional_properties=properties,
                raw_representation=annotation,
            )
            get_url = get_value("get_url")
            if get_url is not None:
                properties["get_url"] = get_url
        else:
            logger.debug("Unparsed annotation type in streaming: %s", annotation_type)
            return None

        if annotation_type in ("url_citation", "container_file_citation"):
            start_index = get_value("start_index")
            end_index = get_value("end_index")
            if start_index is not None and end_index is not None:
                parsed["annotated_regions"] = [
                    TextSpanRegion(type="text_span", start_index=start_index, end_index=end_index)
                ]
        return parsed

    def _parse_chunk_from_openai(
        self,
        event: OpenAIResponseStreamEvent,
        options: dict[str, Any],
        function_call_ids: dict[int, tuple[str, str]],
        seen_reasoning_delta_item_ids: set[str] | None = None,
    ) -> ChatResponseUpdate:
        """Parse an OpenAI Responses API streaming event into a ChatResponseUpdate."""
        del seen_reasoning_delta_item_ids
        # Read from `options` rather than a parameter; see
        # `_SEEN_FUNCTION_CALL_OUTPUT_IDS_OPTION` for why the signature must not grow.
        seen_function_call_output_ids = cast("set[str] | None", options.get(_SEEN_FUNCTION_CALL_OUTPUT_IDS_OPTION))
        seen_text_annotation_keys = cast(
            "set[tuple[str, int, int]] | None", options.get(_SEEN_TEXT_ANNOTATION_KEYS_OPTION)
        )
        metadata: dict[str, Any] = {}
        contents: list[Content] = []
        local_shell_tool_name = self._get_local_shell_tool_name(options.get("tools"))
        conversation_id: str | None = None
        response_id: str | None = None
        created_at: str | None = None
        continuation_token: OpenAIContinuationToken | None = None
        finish_reason: FinishReason | None = None
        operation_state: Literal["in_progress", "terminal"] = "in_progress"
        model = self.model

        def part_properties(
            item_id: str,
            content_index: int,
            *,
            refusal: bool = False,
            output: Any = None,
        ) -> dict[str, Any]:
            properties = (
                _openai_additional_properties({_OPENAI_ITEM_ID_KEY: item_id, "content_index": content_index})
                if isinstance(item_id, str) and type(content_index) is int
                else {}
            )
            if refusal:
                properties.update(_refusal_additional_properties())
            logprobs = getattr(output, "logprobs", None)
            if logprobs is None:
                return properties
            serialized = self._serialize_provider_payload(logprobs)
            if isinstance(serialized, list):
                properties.setdefault("openai", {})[_OPENAI_LOGPROBS_KEY] = serialized
                properties["logprobs"] = serialized
            return properties

        def parse_annotations(
            annotations: Sequence[Any],
            item_id: str,
            content_index: int,
            *,
            annotation_index: int = 0,
        ) -> list[Annotation]:
            parsed_annotations: list[Annotation] = []
            for index, annotation in enumerate(annotations, start=annotation_index):
                key = (item_id, content_index, index)
                can_deduplicate = isinstance(item_id, str) and bool(item_id) and isinstance(content_index, int)
                if seen_text_annotation_keys is not None and can_deduplicate and key in seen_text_annotation_keys:
                    continue
                parsed = self._parse_annotation_from_openai(annotation, index)
                if parsed is not None:
                    parsed_annotations.append(parsed)
                    if seen_text_annotation_keys is not None and can_deduplicate:
                        seen_text_annotation_keys.add(key)
            return parsed_annotations

        match event.type:
            # types:
            # ResponseAudioDeltaEvent,
            # ResponseAudioDoneEvent,
            # ResponseAudioTranscriptDeltaEvent,
            # ResponseAudioTranscriptDoneEvent,
            # ResponseCodeInterpreterCallCodeDeltaEvent,
            # ResponseCodeInterpreterCallCodeDoneEvent,
            # ResponseCodeInterpreterCallCompletedEvent,
            # ResponseCodeInterpreterCallInProgressEvent,
            # ResponseCodeInterpreterCallInterpretingEvent,
            # ResponseCompletedEvent,
            # ResponseContentPartAddedEvent,
            # ResponseContentPartDoneEvent,
            # ResponseCreatedEvent,
            # ResponseErrorEvent,
            # ResponseFileSearchCallCompletedEvent,
            # ResponseFileSearchCallInProgressEvent,
            # ResponseFileSearchCallSearchingEvent,
            # ResponseFunctionCallArgumentsDeltaEvent,
            # ResponseFunctionCallArgumentsDoneEvent,
            # ResponseInProgressEvent,
            # ResponseFailedEvent,
            # ResponseIncompleteEvent,
            # ResponseOutputItemAddedEvent,
            # ResponseOutputItemDoneEvent,
            # ResponseReasoningSummaryPartAddedEvent,
            # ResponseReasoningSummaryPartDoneEvent,
            # ResponseReasoningSummaryTextDeltaEvent,
            # ResponseReasoningSummaryTextDoneEvent,
            # ResponseReasoningTextDeltaEvent,
            # ResponseReasoningTextDoneEvent,
            # ResponseRefusalDeltaEvent,
            # ResponseRefusalDoneEvent,
            # ResponseTextDeltaEvent,
            # ResponseTextDoneEvent,
            # ResponseWebSearchCallCompletedEvent,
            # ResponseWebSearchCallInProgressEvent,
            # ResponseWebSearchCallSearchingEvent,
            # ResponseImageGenCallCompletedEvent,
            # ResponseImageGenCallGeneratingEvent,
            # ResponseImageGenCallInProgressEvent,
            # ResponseImageGenCallPartialImageEvent,
            # ResponseMcpCallArgumentsDeltaEvent,
            # ResponseMcpCallArgumentsDoneEvent,
            # ResponseMcpCallCompletedEvent,
            # ResponseMcpCallFailedEvent,
            # ResponseMcpCallInProgressEvent,
            # ResponseMcpListToolsCompletedEvent,
            # ResponseMcpListToolsFailedEvent,
            # ResponseMcpListToolsInProgressEvent,
            # ResponseOutputTextAnnotationAddedEvent,
            # ResponseQueuedEvent,
            # ResponseCustomToolCallInputDeltaEvent,
            # ResponseCustomToolCallInputDoneEvent,
            case "error":
                self._handle_request_error(_OpenAIResponseStreamError(event))
            case "response.content_part.added":
                event_part = event.part
                match event_part.type:
                    case "output_text":
                        annotations = parse_annotations(event_part.annotations, event.item_id, event.content_index)
                        contents.append(
                            Content.from_text(
                                text=event_part.text,
                                merge_mode="append",
                                annotations=annotations or None,
                                additional_properties=part_properties(
                                    event.item_id, event.content_index, output=event_part
                                ),
                                raw_representation=event,
                            )
                        )
                        metadata.update(self._get_metadata_from_response(event_part))
                    case "refusal":
                        contents.append(
                            Content.from_text(
                                text=event_part.refusal,
                                merge_mode="append",
                                additional_properties=part_properties(event.item_id, event.content_index, refusal=True),
                                raw_representation=event,
                            )
                        )
                    case _:
                        pass
            case "response.content_part.done":
                event_part = event.part
                if event_part.type == "output_text":
                    annotations = parse_annotations(event_part.annotations, event.item_id, event.content_index)
                    if annotations:
                        contents.append(
                            Content.from_text(
                                text="",
                                merge_mode="append",
                                annotations=annotations,
                                additional_properties=part_properties(event.item_id, event.content_index),
                                raw_representation=event,
                            )
                        )
            case "response.output_text.delta":
                contents.append(
                    Content.from_text(
                        text=event.delta,
                        merge_mode="append",
                        additional_properties=part_properties(event.item_id, event.content_index, output=event),
                        raw_representation=event,
                    )
                )
                metadata.update(self._get_metadata_from_response(event))
            case "response.output_text.done":
                contents.append(
                    Content.from_text(
                        text=event.text,
                        merge_mode="replace",
                        additional_properties=part_properties(event.item_id, event.content_index, output=event),
                        raw_representation=event,
                    )
                )
                metadata.update(self._get_metadata_from_response(event))
            case "response.refusal.delta":
                contents.append(
                    Content.from_text(
                        text=event.delta,
                        merge_mode="append",
                        additional_properties=part_properties(event.item_id, event.content_index, refusal=True),
                        raw_representation=event,
                    )
                )
            case "response.refusal.done":
                contents.append(
                    Content.from_text(
                        text=event.refusal,
                        merge_mode="replace",
                        additional_properties=part_properties(event.item_id, event.content_index, refusal=True),
                        raw_representation=event,
                    )
                )
            case "response.reasoning_text.delta":
                contents.append(
                    Content.from_text_reasoning(
                        id=event.item_id,
                        text=event.delta,
                        merge_mode="append",
                        raw_representation=event,
                        additional_properties=_openai_additional_properties(
                            {
                                _OPENAI_REASONING_TEXT_KEY: True,
                                _OPENAI_ITEM_ID_KEY: event.item_id,
                                "content_index": event.content_index,
                            },
                            legacy={"reasoning_text": True},
                        ),
                    )
                )
                metadata.update(self._get_metadata_from_response(event))
            case "response.reasoning_text.done":
                contents.append(
                    Content.from_text_reasoning(
                        id=event.item_id,
                        text=event.text,
                        merge_mode="replace",
                        raw_representation=event,
                        additional_properties=_openai_additional_properties(
                            {
                                _OPENAI_REASONING_TEXT_KEY: True,
                                _OPENAI_ITEM_ID_KEY: event.item_id,
                                "content_index": event.content_index,
                            },
                            legacy={"reasoning_text": True},
                        ),
                    )
                )
                metadata.update(self._get_metadata_from_response(event))
            case "response.reasoning_summary_text.delta":
                contents.append(
                    Content.from_text_reasoning(
                        id=event.item_id,
                        text=event.delta,
                        merge_mode="append",
                        raw_representation=event,
                        additional_properties=_openai_additional_properties({
                            _OPENAI_ITEM_ID_KEY: event.item_id,
                            "summary_index": event.summary_index,
                        }),
                    )
                )
                metadata.update(self._get_metadata_from_response(event))
            case "response.reasoning_summary_text.done":
                contents.append(
                    Content.from_text_reasoning(
                        id=event.item_id,
                        text=event.text,
                        merge_mode="replace",
                        raw_representation=event,
                        additional_properties=_openai_additional_properties({
                            _OPENAI_ITEM_ID_KEY: event.item_id,
                            "summary_index": event.summary_index,
                        }),
                    )
                )
                metadata.update(self._get_metadata_from_response(event))
            case "response.code_interpreter_call_code.delta":
                call_id = getattr(event, "call_id", None) or getattr(event, "id", None) or event.item_id
                ci_additional_properties = _openai_additional_properties(
                    {
                        "output_index": event.output_index,
                        "sequence_number": event.sequence_number,
                        _OPENAI_ITEM_ID_KEY: event.item_id,
                    },
                    legacy={
                        "output_index": event.output_index,
                        "sequence_number": event.sequence_number,
                        "item_id": event.item_id,
                    },
                )
                contents.append(
                    Content.from_code_interpreter_tool_call(
                        call_id=call_id,
                        inputs=[
                            Content.from_text(
                                text=event.delta,
                                merge_mode="append",
                                raw_representation=event,
                                additional_properties=ci_additional_properties,
                            )
                        ],
                        merge_mode="append",
                        raw_representation=event,
                        additional_properties=ci_additional_properties,
                    )
                )
                metadata.update(self._get_metadata_from_response(event))
                # NOTE: Unlike reasoning done events, code_interpreter done events always
                # emit content because downstream consumers do not accumulate
                # code_interpreter deltas the same way.
            case "response.code_interpreter_call_code.done":
                call_id = getattr(event, "call_id", None) or getattr(event, "id", None) or event.item_id
                ci_additional_properties = _openai_additional_properties(
                    {
                        "output_index": event.output_index,
                        "sequence_number": event.sequence_number,
                        _OPENAI_ITEM_ID_KEY: event.item_id,
                    },
                    legacy={
                        "output_index": event.output_index,
                        "sequence_number": event.sequence_number,
                        "item_id": event.item_id,
                    },
                )
                contents.append(
                    Content.from_code_interpreter_tool_call(
                        call_id=call_id,
                        inputs=[
                            Content.from_text(
                                text=event.code,
                                merge_mode="replace",
                                raw_representation=event,
                                additional_properties=ci_additional_properties,
                            )
                        ],
                        merge_mode="replace",
                        raw_representation=event,
                        additional_properties=ci_additional_properties,
                    )
                )
                metadata.update(self._get_metadata_from_response(event))
            case "response.created":
                response_id = event.response.id
                conversation_id = self._get_conversation_id(event.response, options.get("store"))
                if event.response.status in _TERMINAL_RESPONSE_STATUSES:
                    operation_state = "terminal"
                elif event.response.status in ("in_progress", "queued"):
                    continuation_token = OpenAIContinuationToken(response_id=event.response.id)
            case "response.in_progress":
                response_id = event.response.id
                conversation_id = self._get_conversation_id(event.response, options.get("store"))
                continuation_token = OpenAIContinuationToken(response_id=event.response.id)
            case "response.completed" | "response.incomplete" | "response.failed":
                operation_state = "terminal"
                response_id = event.response.id
                conversation_id = self._get_conversation_id(event.response, options.get("store"))
                model = event.response.model
                created_at = datetime.fromtimestamp(event.response.created_at, tz=timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ"
                )
                finish_reason = self._get_finish_reason_from_openai_response(event.response)
                if event.response.usage:
                    usage = self._parse_usage_from_openai(event.response.usage)
                    if usage:
                        contents.append(
                            Content.from_usage(
                                usage_details=usage,
                                merge_mode="replace",
                                raw_representation=event,
                            )
                        )
            case "response.output_item.added":
                event_item = event.item
                match event_item.type:
                    # types:
                    # ResponseOutputMessage,
                    # ResponseFileSearchToolCall,
                    # ResponseFunctionToolCall,
                    # ResponseFunctionWebSearch,
                    # ResponseComputerToolCall,
                    # ResponseReasoningItem,
                    # ImageGenerationCall,
                    # ResponseCodeInterpreterToolCall,
                    # LocalShellCall,
                    # McpCall,
                    # McpListTools,
                    # McpApprovalRequest,
                    # ResponseCustomToolCall,
                    case "function_call":
                        function_call_ids[event.output_index] = (
                            event_item.call_id,
                            event_item.name,
                        )
                    case "mcp_approval_request":
                        contents.append(
                            Content.from_function_approval_request(
                                id=event_item.id,
                                function_call=Content.from_function_call(
                                    call_id=event_item.id,
                                    name=event_item.name,
                                    arguments=event_item.arguments,
                                    hosted=True,
                                    server_name=event_item.server_label,
                                    additional_properties={"server_label": event_item.server_label},
                                    raw_representation=event_item,
                                ),
                            )
                        )
                    case "mcp_call":
                        call_id = getattr(event_item, "id", None) or getattr(event_item, "call_id", None) or ""
                        contents.append(
                            Content.from_mcp_server_tool_call(
                                call_id=call_id,
                                tool_name=getattr(event_item, "name", "") or "",
                                server_name=getattr(event_item, "server_label", None),
                                arguments=getattr(event_item, "arguments", None),
                                raw_representation=event_item,
                            )
                        )
                        # Result deferred to response.output_item.done
                    case "code_interpreter_call":  # ResponseOutputCodeInterpreterCall
                        call_id = getattr(event_item, "call_id", None) or getattr(event_item, "id", None)
                        outputs: list[Content] = []
                        if hasattr(event_item, "outputs") and event_item.outputs:
                            for code_output in event_item.outputs:
                                if getattr(code_output, "type", None) == "logs":
                                    outputs.append(
                                        Content.from_text(
                                            text=cast(Any, code_output).logs,
                                            raw_representation=code_output,
                                        )
                                    )
                                elif getattr(code_output, "type", None) == "image":
                                    outputs.append(
                                        Content.from_uri(
                                            uri=cast(Any, code_output).url,
                                            raw_representation=code_output,
                                            media_type="image",
                                        )
                                    )
                        if hasattr(event_item, "code") and event_item.code:
                            contents.append(
                                Content.from_code_interpreter_tool_call(
                                    call_id=call_id,
                                    inputs=[
                                        Content.from_text(
                                            text=event_item.code,
                                            merge_mode="append",
                                            raw_representation=event_item,
                                        )
                                    ],
                                    status=_provider_status(getattr(event_item, "status", None)),
                                    merge_mode="append",
                                    raw_representation=event_item,
                                )
                            )
                        contents.append(
                            Content.from_code_interpreter_tool_result(
                                call_id=call_id,
                                outputs=outputs,
                                status=_provider_status(getattr(event_item, "status", None)),
                                merge_mode="append",
                                raw_representation=event_item,
                            )
                        )
                    case (
                        "shell_call"
                        | "local_shell_call"
                        | "shell_call_output"
                        | "computer_call"
                        | "computer_call_output"
                    ):
                        # These items carry their full actions or output only on the
                        # `response.output_item.done` event.
                        pass
                    case "reasoning":  # ResponseOutputReasoning
                        reasoning_id = getattr(event_item, "id", None)
                        added_reasoning = False
                        if hasattr(event_item, "content") and event_item.content:
                            for index, reasoning_content in enumerate(event_item.content):
                                additional_properties = _openai_additional_properties(
                                    {
                                        _OPENAI_REASONING_TEXT_KEY: True,
                                        _OPENAI_ITEM_ID_KEY: reasoning_id,
                                        "content_index": index,
                                    },
                                    legacy={"reasoning_text": True},
                                )
                                if (
                                    hasattr(event_item, "summary")
                                    and event_item.summary
                                    and index < len(event_item.summary)
                                ):
                                    additional_properties["openai"]["summary"] = self._serialize_provider_payload(
                                        event_item.summary[index]
                                    )
                                    additional_properties["summary"] = event_item.summary[index]
                                contents.append(
                                    Content.from_text_reasoning(
                                        id=reasoning_id or None,
                                        text=reasoning_content.text,
                                        protected_data=getattr(event_item, "encrypted_content", None),
                                        status=_provider_status(getattr(event_item, "status", None)),
                                        merge_mode="append",
                                        raw_representation=reasoning_content,
                                        additional_properties=additional_properties or None,
                                    )
                                )
                                added_reasoning = True
                        if not added_reasoning:
                            # Reasoning item with no visible text (e.g. encrypted reasoning).
                            # Always emit an empty marker so co-occurrence detection can occur.
                            contents.append(
                                Content.from_text_reasoning(
                                    id=reasoning_id or None,
                                    text="",
                                    protected_data=getattr(event_item, "encrypted_content", None),
                                    status=_provider_status(getattr(event_item, "status", None)),
                                    merge_mode="append",
                                    raw_representation=event_item,
                                )
                            )
                    case "web_search_call" | "file_search_call":
                        contents.append(self._parse_search_tool_call_content(event_item))
                    case _ if getattr(event_item, "type", None) == "function_call_output":
                        # Emitted from whichever of `.added` / `.done` first carries an eligible
                        # `output`; the item id is recorded so the other event cannot emit a second
                        # result for the same item (issue #8068).
                        output_item = cast(ResponseFunctionToolCallOutputItem, event_item)
                        added_call_id = _pairable_function_call_output_call_id(output_item)
                        if added_call_id is not None and _claim_function_call_output(
                            seen_function_call_output_ids, output_item
                        ):
                            contents.append(self._parse_function_call_output_content(output_item, added_call_id))
                    case _:
                        if getattr(event_item, "type", None) != _AZURE_AI_SEARCH_CALL_OUTPUT_TYPE:
                            logger.debug("Unparsed event of type: %s: %s", event.type, event)
            case (
                "response.web_search_call.in_progress"
                | "response.web_search_call.searching"
                | "response.web_search_call.completed"
                | "response.file_search_call.in_progress"
                | "response.file_search_call.searching"
                | "response.file_search_call.completed"
            ):
                pass
            case "response.function_call_arguments.delta":
                call_id, name = function_call_ids.get(event.output_index, (None, None))
                if call_id and name:
                    contents.append(
                        Content.from_function_call(
                            call_id=call_id,
                            name=name,
                            arguments=event.delta,
                            informational_only=name == local_shell_tool_name,
                            merge_mode="append",
                            additional_properties=_openai_additional_properties(
                                {
                                    "output_index": event.output_index,
                                    _OPENAI_ITEM_ID_KEY: event.item_id,
                                },
                                legacy={
                                    "output_index": event.output_index,
                                    "fc_id": event.item_id,
                                },
                            ),
                            raw_representation=event,
                        )
                    )
            case "response.function_call_arguments.done":
                call_id, name = function_call_ids.get(event.output_index, (None, None))
                if call_id and name:
                    contents.append(
                        Content.from_function_call(
                            call_id=call_id,
                            name=name,
                            arguments=event.arguments,
                            informational_only=name == local_shell_tool_name,
                            merge_mode="replace",
                            additional_properties=_openai_additional_properties(
                                {
                                    "output_index": event.output_index,
                                    _OPENAI_ITEM_ID_KEY: event.item_id,
                                },
                                legacy={
                                    "output_index": event.output_index,
                                    "fc_id": event.item_id,
                                },
                            ),
                            raw_representation=event,
                        )
                    )
            case "response.image_generation_call.partial_image":
                # Handle streaming partial image generation
                image_base64 = event.partial_image_b64
                partial_index = event.partial_image_index
                image_output = Content.from_uri(
                    uri=f"data:{detect_media_type_from_base64(data_str=image_base64) or 'image/png'}"
                    f";base64,{image_base64}",
                    additional_properties={
                        "partial_image_index": partial_index,
                        "is_partial_image": True,
                    },
                    raw_representation=event,
                )

                image_id = getattr(event, "item_id", None)
                contents.append(
                    Content.from_image_generation_tool_call(
                        image_id=image_id,
                        raw_representation=event,
                    )
                )
                contents.append(
                    Content.from_image_generation_tool_result(
                        image_id=image_id,
                        outputs=image_output,
                        raw_representation=event,
                    )
                )
            case "response.output_text.annotation.added":
                annotations = parse_annotations(
                    [event.annotation],
                    event.item_id,
                    event.content_index,
                    annotation_index=event.annotation_index,
                )
                if annotations:
                    contents.append(
                        Content.from_text(
                            text="",
                            merge_mode="append",
                            annotations=annotations,
                            additional_properties=part_properties(event.item_id, event.content_index),
                            raw_representation=event,
                        )
                    )
            case "response.output_item.done":
                done_item = event.item
                if getattr(done_item, "type", None) == "reasoning":
                    encrypted_content = getattr(done_item, "encrypted_content", None)
                    if encrypted_content:
                        contents.append(
                            Content.from_text_reasoning(
                                id=getattr(done_item, "id", None),
                                text="",
                                protected_data=encrypted_content,
                                merge_mode="append",
                                raw_representation=done_item,
                            )
                        )
                elif done_item.type == "message":
                    for content_index, part in enumerate(done_item.content):
                        if part.type == "output_text":
                            annotations = parse_annotations(part.annotations, done_item.id, content_index)
                            if annotations:
                                contents.append(
                                    Content.from_text(
                                        text="",
                                        merge_mode="append",
                                        annotations=annotations,
                                        additional_properties=part_properties(done_item.id, content_index),
                                        raw_representation=event,
                                    )
                                )
                elif getattr(done_item, "type", None) == "mcp_call":
                    call_id = getattr(done_item, "id", None) or getattr(done_item, "call_id", None) or ""
                    output_text = getattr(done_item, "output", None)
                    parsed_output: list[Content] | None = (
                        [Content.from_text(text=output_text)] if isinstance(output_text, str) else None
                    )
                    contents.append(
                        Content.from_mcp_server_tool_result(
                            call_id=call_id,
                            output=parsed_output,
                            raw_representation=done_item,
                        )
                    )
                elif getattr(done_item, "type", None) in ("web_search_call", "file_search_call"):
                    contents.append(self._parse_search_tool_result_content(done_item))
                elif getattr(done_item, "type", None) in ("shell_call", "local_shell_call", "shell_call_output"):
                    # Shell items are parsed here (not on `response.output_item.added`) because the
                    # command/output is only populated on the completed item.
                    contents.extend(self._shell_item_to_contents(done_item, local_shell_tool_name))
                elif getattr(done_item, "type", None) == "computer_call":
                    contents.append(self._parse_computer_tool_call_content(done_item))
                elif getattr(done_item, "type", None) == "computer_call_output":
                    contents.append(self._parse_computer_tool_result_content(done_item))
                elif getattr(done_item, "type", None) == "image_generation_call":
                    # The final image is only delivered on the completed item; with the default
                    # `partial_images=0` there are no `partial_image` events at all.
                    contents.extend(self._image_generation_item_to_contents(done_item))
                elif getattr(done_item, "type", None) == "custom_tool_call":
                    custom_tool_call = cast(ResponseCustomToolCall, done_item)
                    contents.append(
                        self._parse_hosted_function_call_content(
                            custom_tool_call,
                            name=custom_tool_call.name,
                            arguments=custom_tool_call.input,
                        )
                    )
                elif getattr(done_item, "type", None) == "tool_search_call":
                    tool_search_call = cast(ResponseToolSearchCall, done_item)
                    contents.append(
                        self._parse_hosted_function_call_content(
                            tool_search_call,
                            name="tool_search",
                            arguments=tool_search_call.arguments,
                        )
                    )
                elif getattr(done_item, "type", None) == "function_call_output":
                    # Counterpart to the `response.output_item.added` branch: whichever event first
                    # carries an eligible `output` emits the result, and the shared seen-id set
                    # keeps the other from duplicating it (issue #8068).
                    output_item = cast(ResponseFunctionToolCallOutputItem, done_item)
                    done_call_id = _pairable_function_call_output_call_id(output_item)
                    if done_call_id is not None and _claim_function_call_output(
                        seen_function_call_output_ids, done_item
                    ):
                        contents.append(self._parse_function_call_output_content(output_item, done_call_id))
                elif getattr(done_item, "type", None) == "code_interpreter_call":
                    # The completed item is the only place `outputs` (logs/images) are ever
                    # delivered during streaming - there is no incremental outputs event for them -
                    # and its `code` is the authoritative final value, so both are tagged `replace`
                    # even though `code_interpreter_call_code.done` (above) usually already set the code.
                    call_id = getattr(done_item, "call_id", None) or getattr(done_item, "id", None)
                    outputs: list[Content] = []
                    if done_item_outputs := getattr(done_item, "outputs", None):
                        for code_output in done_item_outputs:
                            if getattr(code_output, "type", None) == "logs":
                                outputs.append(
                                    Content.from_text(
                                        text=code_output.logs,
                                        raw_representation=code_output,
                                    )
                                )
                            elif getattr(code_output, "type", None) == "image":
                                outputs.append(
                                    Content.from_uri(
                                        uri=code_output.url,
                                        raw_representation=code_output,
                                        media_type="image",
                                    )
                                )
                    if done_item_code := getattr(done_item, "code", None):
                        contents.append(
                            Content.from_code_interpreter_tool_call(
                                call_id=call_id,
                                inputs=[
                                    Content.from_text(
                                        text=done_item_code,
                                        merge_mode="replace",
                                        raw_representation=done_item,
                                    )
                                ],
                                status=_provider_status(getattr(done_item, "status", None)),
                                merge_mode="replace",
                                raw_representation=done_item,
                            )
                        )
                    contents.append(
                        Content.from_code_interpreter_tool_result(
                            call_id=call_id,
                            outputs=outputs,
                            status=_provider_status(getattr(done_item, "status", None)),
                            merge_mode="replace",
                            raw_representation=done_item,
                        )
                    )
                elif getattr(done_item, "type", None) == _AZURE_AI_SEARCH_CALL_OUTPUT_TYPE:
                    pass
            case _:
                if not isinstance(event.type, str) or not event.type.startswith(_AZURE_AI_SEARCH_OUTPUT_EVENT_PREFIX):
                    logger.debug("Unparsed event of type: %s: %s", event.type, event)

        message_id: str | None = None
        _set_responses_stream_part_ids(contents)
        if any(content.type == "text" for content in contents):
            item_id = getattr(event, "item_id", None)
            if event.type == "response.output_item.done":
                item_id = event.item.id
            if isinstance(item_id, str):
                message_id = item_id

        update = ChatResponseUpdate(
            contents=contents,
            message_id=message_id,
            conversation_id=conversation_id,
            response_id=response_id,
            role="assistant",
            model=model,
            created_at=created_at,
            continuation_token=continuation_token,
            finish_reason=finish_reason,
            additional_properties=metadata,
            raw_representation=event,
        )
        _set_operation_state(update, operation_state)
        return update

    def _parse_usage_from_openai(self, usage: ResponseUsage) -> UsageDetails | None:
        details = UsageDetails(
            input_token_count=usage.input_tokens,
            output_token_count=usage.output_tokens,
            total_token_count=usage.total_tokens,
        )
        if usage.input_tokens_details:
            cache_write_tokens = cast("int | None", getattr(usage.input_tokens_details, "cache_write_tokens", None))
            if cache_write_tokens is not None:
                details["openai.cache_write_tokens"] = cache_write_tokens
                details["cache_creation_input_token_count"] = cache_write_tokens
            cached_tokens = cast("int | None", getattr(usage.input_tokens_details, "cached_tokens", None))
            if cached_tokens is not None:
                details["openai.cached_input_tokens"] = cached_tokens
                details["cache_read_input_token_count"] = cached_tokens
        if usage.output_tokens_details:
            reasoning_tokens = cast("int | None", getattr(usage.output_tokens_details, "reasoning_tokens", None))
            if reasoning_tokens is not None:
                details["openai.reasoning_tokens"] = reasoning_tokens
                details["reasoning_output_token_count"] = reasoning_tokens
        return details

    def _get_metadata_from_response(self, output: Any) -> dict[str, Any]:
        """Get metadata from a chat choice."""
        if logprobs := getattr(output, "logprobs", None):
            return {
                "logprobs": logprobs,
            }
        return {}


class OpenAIChatClient(
    FunctionInvocationLayer[OpenAIChatOptionsT],
    ChatMiddlewareLayer[OpenAIChatOptionsT],
    ChatTelemetryLayer[OpenAIChatOptionsT],
    RawOpenAIChatClient[OpenAIChatOptionsT],
    Generic[OpenAIChatOptionsT],
):
    """OpenAI Responses client class with middleware, telemetry, and function invocation support.

    Note:
        One client instance can be shared by concurrent asynchronous calls on the same event loop,
        including any combination of streaming and non-streaming calls. Each call must use its own
        ``Agent``, ``AgentSession``, messages, and options. User-supplied mutable extensions, such as
        middleware, tools, and callbacks, are safe only if their implementations support concurrent use.
        Sharing a client across OS threads or event loops, or mutating its configuration while calls are
        active, is not supported.
    """

    OTEL_PROVIDER_NAME: ClassVar[str] = "openai"

    def _finalize_function_invocation_updates(
        self,
        updates: Sequence[ChatResponseUpdate],
        *,
        response_format: Any | None = None,
    ) -> ChatResponse[Any]:
        """Do not parse filtered output when aggregating the function-invocation stream."""
        final_finish_reason = next(
            (update.finish_reason for update in reversed(updates) if update.finish_reason is not None),
            None,
        )
        pydantic_response_format = (
            response_format if isinstance(response_format, type) and issubclass(response_format, BaseModel) else None
        )
        parsed_response: ParsedResponse[BaseModel] | None = None
        if final_finish_reason == "content_filter":
            response_format = None
        elif pydantic_response_format is not None:
            try:
                parsed_response = self._parse_terminal_response_from_updates(updates, pydantic_response_format)
            except Exception as ex:
                self._handle_request_error(ex)
            if parsed_response is not None and parsed_response.output_parsed is None:
                response_format = None

        response = super()._finalize_function_invocation_updates(
            updates,
            response_format=cast("type[BaseModel] | Mapping[str, Any] | None", response_format),
        )
        if (
            parsed_response is not None
            and parsed_response.output_parsed is not None
            and pydantic_response_format is not None
        ):
            response = self._retain_parsed_response_value(response, parsed_response, pydantic_response_format)
        return response

    def _finalize_agent_response_updates(
        self,
        updates: Sequence[AgentResponseUpdate],
        *,
        response_format: Any | None = None,
    ) -> AgentResponse[Any]:
        """Retain the SDK-parsed value when Agent.run aggregates a streamed response."""
        pydantic_response_format = (
            response_format if isinstance(response_format, type) and issubclass(response_format, BaseModel) else None
        )
        if pydantic_response_format is not None:
            chat_updates = [
                update.raw_representation
                for update in updates
                if isinstance(update.raw_representation, ChatResponseUpdate)
            ]
            try:
                parsed_response = self._parse_terminal_response_from_updates(
                    chat_updates,
                    pydantic_response_format,
                )
            except Exception as ex:
                self._handle_request_error(ex)
            if parsed_response is not None and parsed_response.output_parsed is not None:
                return AgentResponse.from_updates(
                    updates,
                    output_format_type=None,
                    value=parsed_response.output_parsed,
                )

        return super()._finalize_agent_response_updates(
            updates,
            response_format=cast("type[BaseModel] | Mapping[str, Any] | None", response_format),
        )

    @overload
    def __init__(
        self,
        model: str | None = None,
        *,
        api_key: str | SecretString | Callable[[], str | Awaitable[str]] | None = None,
        org_id: str | None = None,
        base_url: str | None = None,
        default_headers: Mapping[str, str] | None = None,
        async_client: AsyncOpenAI | None = None,
        instruction_role: str | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        function_invocation_configuration: FunctionInvocationConfiguration | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize an OpenAI Responses client.

        Keyword Args:
            model: Model identifier to use for the request. When not provided, the constructor
                reads ``OPENAI_CHAT_MODEL`` and then ``OPENAI_MODEL``.
            api_key: API key. When not provided explicitly, the constructor reads
                ``OPENAI_API_KEY``. A callable API key is also supported.
            org_id: OpenAI organization ID. When not provided explicitly, the constructor reads
                ``OPENAI_ORG_ID``.
            base_url: Base URL override. When not provided explicitly, the constructor reads
                ``OPENAI_BASE_URL``.
            default_headers: Additional HTTP headers.
            async_client: Pre-configured OpenAI client.
            instruction_role: Role for instruction messages (for example ``"system"``).
            compaction_strategy: Optional per-client compaction override.
            tokenizer: Optional tokenizer for compaction strategies.
            middleware: Optional middleware to apply to the client.
            function_invocation_configuration: Optional function invocation configuration override.
            additional_properties: Optional additional properties to include on all requests.
            env_file_path: Optional ``.env`` file that is checked before the process environment
                for ``OPENAI_*`` values.
            env_file_encoding: Encoding for the ``.env`` file.
        """
        ...

    @overload
    def __init__(
        self,
        model: str | None = None,
        *,
        azure_endpoint: str | None = None,
        credential: AzureCredentialTypes | AzureTokenProvider | None = None,
        api_version: str | None = None,
        api_key: str | SecretString | Callable[[], str | Awaitable[str]] | None = None,
        base_url: str | None = None,
        default_headers: Mapping[str, str] | None = None,
        async_client: AsyncAzureOpenAI | AsyncOpenAI | None = None,
        instruction_role: str | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        function_invocation_configuration: FunctionInvocationConfiguration | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize an OpenAI Responses client.

        Keyword Args:
            model: Model identifier to use for the request. When not provided, the constructor
                reads ``AZURE_OPENAI_CHAT_MODEL`` and then
                ``AZURE_OPENAI_MODEL``.
            azure_endpoint: Azure resource endpoint. When not provided explicitly, the constructor
                reads ``AZURE_OPENAI_ENDPOINT``.
            credential: Azure credential or token provider for Entra auth.
            api_version: Azure API version. When not provided explicitly, the constructor reads
                ``AZURE_OPENAI_API_VERSION`` and then uses the Responses default.
            api_key: API key. For Azure this can be used instead of ``AZURE_OPENAI_API_KEY`` for key
                auth. A callable token provider is also accepted, but ``credential`` is the preferred
                Azure auth surface.
            base_url: Base URL override. When not provided explicitly, the constructor reads
                ``AZURE_OPENAI_BASE_URL``. Use this instead of ``azure_endpoint`` when you want
                to pass the full ``.../openai/v1`` base URL directly.
            default_headers: Additional HTTP headers.
            async_client: Pre-configured client. Passing ``AsyncAzureOpenAI`` keeps the client on
                Azure; passing ``AsyncOpenAI`` keeps the client on OpenAI and bypasses env lookup.
            instruction_role: Role for instruction messages (for example ``"system"``).
            compaction_strategy: Optional per-client compaction override.
            tokenizer: Optional tokenizer for compaction strategies.
            middleware: Optional middleware to apply to the client.
            function_invocation_configuration: Optional function invocation configuration override.
            additional_properties: Optional additional properties to include on all requests.
            env_file_path: Optional ``.env`` file that is checked before process environment
                variables for ``AZURE_OPENAI_*`` values.
            env_file_encoding: Encoding for the ``.env`` file.
        """
        ...

    def __init__(
        self,
        model: str | None = None,
        *,
        api_key: str | SecretString | Callable[[], str | Awaitable[str]] | None = None,
        credential: AzureCredentialTypes | AzureTokenProvider | None = None,
        org_id: str | None = None,
        base_url: str | None = None,
        azure_endpoint: str | None = None,
        api_version: str | None = None,
        default_headers: Mapping[str, str] | None = None,
        async_client: AsyncOpenAI | None = None,
        instruction_role: str | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        function_invocation_configuration: FunctionInvocationConfiguration | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize an OpenAI Responses client.

        Keyword Args:
            model: Model identifier to use for the request. An explicit value wins over an
                injected ``AsyncAzureOpenAI`` deployment, which wins over environment variables.
                Otherwise the constructor reads ``OPENAI_CHAT_MODEL`` and then ``OPENAI_MODEL``
                for OpenAI routing, or ``AZURE_OPENAI_CHAT_MODEL`` and then ``AZURE_OPENAI_MODEL``
                for Azure routing. An injected ``AsyncOpenAI`` client has no deployment, so the
                OpenAI variables still apply.
            api_key: API key override. For OpenAI routing this maps to ``OPENAI_API_KEY``.
                For Azure routing this can be used instead of ``AZURE_OPENAI_API_KEY`` for key
                auth. A callable token provider is also accepted for backwards compatibility,
                but ``credential`` is the preferred Azure auth surface.
            credential: Azure credential or token provider for Azure OpenAI auth. Passing this
                is an explicit Azure signal, even when ``OPENAI_API_KEY`` is also configured.
                Credential objects require the optional ``azure-identity`` package.
            org_id: OpenAI organization ID. Used only for OpenAI routing and resolved from
                ``OPENAI_ORG_ID`` when not provided.
            base_url: Base URL override. For OpenAI routing this maps to ``OPENAI_BASE_URL``.
                For Azure routing this may be used instead of ``azure_endpoint`` when you want
                to pass the full ``.../openai/v1`` base URL directly.
            azure_endpoint: Azure resource endpoint. When not provided explicitly, Azure routing
                falls back to ``AZURE_OPENAI_ENDPOINT``.
            api_version: Azure API version to use once Azure routing is selected. When
                not provided explicitly, Azure routing falls back to
                ``AZURE_OPENAI_API_VERSION`` and then the Responses default.
            default_headers: Default HTTP headers that are merged into each request.
            async_client: Pre-configured client. Passing ``AsyncAzureOpenAI`` keeps the client on
                Azure; passing ``AsyncOpenAI`` keeps the client on OpenAI and bypasses env lookup.
            instruction_role: Role to use for instruction messages (for example ``"system"``).
            compaction_strategy: Optional per-client compaction override.
            tokenizer: Optional tokenizer for compaction strategies.
            middleware: Optional middleware to apply to the client.
            function_invocation_configuration: Optional function invocation configuration override.
            additional_properties: Additional properties stored on the client instance.
            env_file_path: Optional ``.env`` file that is checked before process environment
                variables. The same file is used for both ``OPENAI_*`` and ``AZURE_OPENAI_*``
                lookups.
            env_file_encoding: Encoding for the ``.env`` file.

        Notes:
            Environment resolution and routing precedence are:

            1. Explicit Azure inputs (``azure_endpoint`` or ``credential``)
            2. Explicit OpenAI API key or ``OPENAI_API_KEY``
            3. Azure environment fallback

            OpenAI routing reads ``OPENAI_API_KEY``, ``OPENAI_CHAT_MODEL``,
            ``OPENAI_MODEL``, ``OPENAI_ORG_ID``, and ``OPENAI_BASE_URL``. Azure routing
            reads ``AZURE_OPENAI_ENDPOINT``, ``AZURE_OPENAI_BASE_URL``,
            ``AZURE_OPENAI_API_KEY``, ``AZURE_OPENAI_CHAT_MODEL``,
            ``AZURE_OPENAI_MODEL``, and ``AZURE_OPENAI_API_VERSION``.

        Examples:
            .. code-block:: python

                from agent_framework.openai import OpenAIChatClient

                # Using environment variables
                # Set OPENAI_API_KEY=sk-...
                # Set OPENAI_MODEL=gpt-4o
                client = OpenAIChatClient()

                # Or passing parameters directly
                client = OpenAIChatClient(model="gpt-4o", api_key="sk-...")

                # Or loading from a .env file
                client = OpenAIChatClient(env_file_path="path/to/.env")

                # Using custom ChatOptions with type safety:
                from typing import TypedDict
                from agent_framework.openai import OpenAIChatOptions


                class MyOptions(OpenAIChatOptions, total=False):
                    my_custom_option: str


                client: OpenAIChatClient[MyOptions] = OpenAIChatClient(model="gpt-4o")
                response = await client.get_response("Hello", options={"my_custom_option": "value"})
        """
        super().__init__(
            model=model,
            api_key=api_key,
            credential=credential,
            org_id=org_id,
            base_url=base_url,
            azure_endpoint=azure_endpoint,
            api_version=api_version,
            default_headers=default_headers,
            async_client=async_client,
            instruction_role=instruction_role,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
            middleware=middleware,
            function_invocation_configuration=function_invocation_configuration,
            compaction_strategy=compaction_strategy,
            tokenizer=tokenizer,
            additional_properties=additional_properties,
        )

    @override
    def _update_function_invocation_continuation_state(
        self,
        kwargs: dict[str, Any],
        response: ChatResponse[Any],
        *,
        session: AgentSession | None,
        options: dict[str, Any] | None = None,
    ) -> None:
        super()._update_function_invocation_continuation_state(kwargs, response, session=session, options=options)
        # _inner_get_response drops the token from the options that reached the service call, which
        # chat middleware may have replaced. Drop it from the function loop's own options as well once
        # the background response has finished, or the next iteration retrieves it again.
        if options is not None and response.continuation_token is None:
            options.pop("continuation_token", None)


def _apply_openai_chat_client_docstrings() -> None:
    """Align OpenAI Responses client docstrings with the raw implementation."""
    from agent_framework._clients import BaseChatClient
    from agent_framework._docstrings import apply_layered_docstring

    apply_layered_docstring(RawOpenAIChatClient.get_response, BaseChatClient.get_response)
    apply_layered_docstring(
        OpenAIChatClient.get_response,
        RawOpenAIChatClient.get_response,
        extra_keyword_args={
            "middleware": """
                Optional per-call chat and function middleware.
                This is merged with any middleware configured on the client for the current request.
            """,
        },
    )


_apply_openai_chat_client_docstrings()
