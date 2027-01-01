# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import base64
import contextlib
import json
import logging
import re
import sys
import warnings
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    MutableMapping,
    Sequence,
    Sized,
)
from copy import copy as shallow_copy
from copy import deepcopy
from datetime import datetime
from inspect import isasyncgen, isawaitable, ismethod
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Final,
    Generic,
    Literal,
    NamedTuple,
    NewType,
    Required,
    TypeAlias,
    cast,
    get_args,
    overload,
)

from typing_extensions import TypedDict

from ._feature_stage import ExperimentalFeature, experimental
from ._serialization import SerializationMixin, get_pickle_state, restore_pickle_state
from .exceptions import AdditionItemMismatch, ContentError

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover

logger = logging.getLogger("agent_framework")

_SERIALIZED_EXCEPTION_MARKER: Final[str] = "FunctionInvocationError"
_OperationState: TypeAlias = Literal["in_progress", "terminal"]
_OPERATION_STATE_SERIALIZATION_KEY: Final[str] = "_operation_state"
_EVALUATION_TOOLS_METADATA_KEY: Final[str] = "agent_framework.evaluation"

if TYPE_CHECKING:
    from pydantic import BaseModel

    from ._tools import ToolTypes


def _capture_evaluation_tools(  # pyright: ignore[reportUnusedFunction]
    captured: dict[str, dict[str, Any]], tools: Any
) -> None:
    """Retain exposed declarations and flag same-name schema changes."""
    from ._tools import FunctionTool, normalize_tools

    for tool in normalize_tools(tools or []):
        if not isinstance(tool, FunctionTool):
            continue
        captured[tool.name] = _merge_evaluation_tool_definition(
            captured.get(tool.name),
            {
                "description": tool.description,
                "input_schema": json.loads(json.dumps(tool.parameters(), allow_nan=False)),
            },
        )


def _merge_evaluation_tool_definition(
    previous: Mapping[str, Any] | None, incoming: Mapping[str, Any]
) -> dict[str, Any]:
    definition = dict(incoming)
    if previous is not None and (
        previous.get("schema_changed") is True
        or json.dumps(previous.get("input_schema"), sort_keys=True, allow_nan=False)
        != json.dumps(incoming.get("input_schema"), sort_keys=True, allow_nan=False)
    ):
        definition["schema_changed"] = True
    return definition


# region Content Parsing Utilities


def _parse_content_list(contents_data: Sequence[Any]) -> list[Content]:
    """Parse a list of content data into appropriate Content objects.

    Args:
        contents_data: List of content data (strings, dicts, or already constructed objects).
            A single string is treated as one text item.

    Returns:
        List of Content objects with unknown types logged and ignored
    """
    if isinstance(contents_data, str):
        # A string is itself a sequence of strings, so iterating it would create one text
        # content per character.
        contents_data = [contents_data]
    contents: list[Content] = []
    for content_data in contents_data:
        if content_data is None:
            continue
        if isinstance(content_data, Content):
            contents.append(content_data)
            continue
        if isinstance(content_data, str):
            contents.append(Content.from_text(text=content_data))
            continue
        try:
            contents.append(Content.from_dict(content_data))
        except ContentError as exc:
            logger.warning(f"Skipping unknown content type or invalid content: {exc}")

    return contents


# region Internal Helper functions for unified Content


class _ParsedDataUri(NamedTuple):
    """The parts of an RFC 2397 data URI."""

    media_type: str
    is_base64: bool
    payload: str


def _parse_data_uri(uri: str) -> _ParsedDataUri:
    """Parse a ``data:`` URI once, so every caller reads it the same way.

    RFC 2397: ``data:[<media-type>][;parameter[=value]]...[;base64],<data>``. The media type is
    everything between ``data:`` and the first ``;`` and defaults to ``text/plain`` when empty.
    ``base64`` is the only encoding marker and is only valid once, as the last parameter; other
    parameters such as ``charset=utf-8`` are metadata. Only the metadata before the first comma
    is inspected, so a ``;base64,`` sequence inside the payload is never treated as a marker.

    Raises:
        ContentError: If the URI has no comma or carries an unsupported encoding marker.
    """
    if "," not in uri:
        raise ContentError("Data URI must contain a comma separating metadata and data")
    prefix, payload = uri.split(",", 1)
    parts = prefix.split(";")
    parameters = parts[1:]
    for index, parameter in enumerate(parameters):
        if parameter == "base64":
            if index != len(parameters) - 1:
                raise ContentError("Data URI 'base64' marker must be the last parameter")
        elif parameter and "=" not in parameter:
            raise ContentError(f"Unsupported data URI encoding: {parameter}")
    return _ParsedDataUri(
        media_type=parts[0][5:] or "text/plain",  # Remove 'data:'
        is_base64=bool(parameters) and parameters[-1] == "base64",
        payload=payload,
    )


def detect_media_type_from_base64(
    *,
    data_bytes: bytes | None = None,
    data_str: str | None = None,
    data_uri: str | None = None,
) -> str | None:
    """Detect media type from base64-encoded data by examining magic bytes.

    This function examines the binary signature (magic bytes) at the start of the data
    to identify common media types. It's reliable for binary formats like images, audio,
    video, and documents, but cannot detect text-based formats like JSON or plain text.

    Args:
        data_bytes: Raw binary data.
        data_str: Base64-encoded data (without data URI prefix).
        data_uri: Full data URI string (e.g., "data:image/png;base64,iVBORw0KGgo=").
            This will look at the actual data to determine the media_type and not at the URI prefix.
            Will also not compare those two values.

    Returns:
        The detected media type (e.g., 'image/png', 'audio/wav', 'application/pdf')
        or None if the format is not recognized.

    Raises:
        ValueError: If not exactly 1 of data_bytes, data_str, or data_uri is provided, or if base64 decoding fails.

    Examples:
        .. code-block:: python

            from agent_framework import detect_media_type_from_base64

            # Detect from the base64-encoded PNG signature
            base64_data = "iVBORw0KGgo="
            media_type = detect_media_type_from_base64(data_str=base64_data)
            # Returns: "image/png"

            # Works with data URIs too
            data_uri = "data:image/png;base64,iVBORw0KGgo="
            media_type = detect_media_type_from_base64(data_uri=data_uri)
            # Returns: "image/png"
    """
    data: bytes | None = None
    if data_bytes is not None:
        data = data_bytes
    if data_uri is not None:
        # The conflict check has to run before the URI payload is rebound into data_str,
        # otherwise a caller-supplied data_str disappears instead of being rejected.
        if data is not None or data_str is not None:
            raise ValueError("Provide exactly one of data_bytes, data_str, or data_uri.")
        # Remove data URI prefix if present
        if not data_uri.startswith("data:") or "," not in data_uri:
            raise ValueError("Invalid data URI format.")
        try:
            parsed = _parse_data_uri(data_uri)
        except ContentError as exc:
            raise ValueError(str(exc)) from exc
        if not parsed.is_base64:
            raise ValueError("Data URI must use base64 encoding.")
        data_str = parsed.payload
    if data_str is not None:
        if data is not None:
            raise ValueError("Provide exactly one of data_bytes, data_str, or data_uri.")
        try:
            data = base64.b64decode(data_str, validate=True)
        except Exception as exc:
            raise ValueError("Invalid base64 data provided.") from exc
    if data is None:
        raise ValueError("Provide exactly one of data_bytes, data_str, or data_uri.")

    # Check magic bytes for common formats
    # Images
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data.startswith(b"RIFF") and len(data) > 11 and data[8:12] == b"WEBP":
        return "image/webp"
    if (
        data.startswith(b"BM")
        and len(data) >= 18
        and int.from_bytes(data[14:18], "little") in (12, 40, 52, 56, 64, 108, 124)
    ):
        return "image/bmp"
    head = data[:512].lstrip()
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:].lstrip()
    if re.match(rb"<svg(?=[\s/>])", head) or (head.startswith(b"<?xml") and re.search(rb"<svg(?=[\s/>])", head)):
        return "image/svg+xml"

    # Documents
    if data.startswith(b"%PDF-"):
        return "application/pdf"

    # Audio
    if data.startswith(b"RIFF") and len(data) > 11 and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"ID3") or (
        len(data) >= 2
        and data[0] == 0xFF
        and (data[1] & 0xE0) == 0xE0
        and (data[1] & 0x18) != 0x08  # MPEG version 01 is reserved.
        and (data[1] & 0x06) != 0  # Layer 00 is reserved.
    ):
        return "audio/mpeg"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"

    return None


def _get_data_bytes_as_str(content: Content) -> str | None:
    """Extract base64 data string from data URI.

    Args:
        content: The Content instance to extract data from.

    Returns:
        The base64-encoded data as a string, or None if not a data content type.

    Raises:
        ContentError: If the URI is not a valid data URI.
    """
    if content.type not in ("data", "uri"):
        return None

    uri = getattr(content, "uri", None)
    if not uri:
        return None

    if not uri.startswith("data:"):
        return None

    parsed = _parse_data_uri(uri)
    if not parsed.is_base64:
        raise ContentError("Data URI must use base64 encoding")
    return parsed.payload


def _get_data_bytes(content: Content) -> bytes | None:  # pyright: ignore[reportUnusedFunction]
    """Extract and decode binary data from data URI.

    Args:
        content: The Content instance to extract data from.

    Returns:
        The decoded binary data, or None if not a data content type.

    Raises:
        ContentError: If the URI is not a valid data URI or decoding fails.
    """
    data_str = _get_data_bytes_as_str(content)
    if data_str is None:
        return None

    try:
        return base64.b64decode(data_str)
    except Exception as e:
        raise ContentError(f"Failed to decode base64 data: {e}") from e


KNOWN_URI_SCHEMAS: Final[set[str]] = {"http", "https", "ftp", "ftps", "file", "s3", "gs", "azure", "blob"}


def _validate_uri(uri: str, media_type: str | None) -> dict[str, Any]:
    """Validate URI format and return validation result.

    Args:
        uri: The URI to validate.
        media_type: Optional media type associated with the URI.

    Returns:
        If valid, returns a dict, with "type" key indicating "data" or "uri", along with the uri and media_type.
    """
    if not uri:
        raise ContentError("URI cannot be empty")

    # Check for data URI
    if uri.startswith("data:"):
        parsed = _parse_data_uri(uri)
        if media_type is None:
            media_type = parsed.media_type
        return {"type": "data", "uri": uri, "media_type": media_type}

    # Check for common URI schemes
    if ":" in uri:
        scheme = uri.split(":", 1)[0].lower()
        if not media_type:
            logger.warning("Using URI without media type is not recommended.")
        if scheme not in KNOWN_URI_SCHEMAS:
            logger.info(f"Unknown URI scheme: {scheme}, allowed schemes are {KNOWN_URI_SCHEMAS}.")
        return {"type": "uri", "uri": uri, "media_type": media_type}

    # No scheme found
    raise ContentError("URI must contain a scheme (e.g., http://, data:, file://)")


def _serialize_value(value: Any, exclude_none: bool, *, redact_exception: bool = True) -> Any:
    """Recursively serialize a value for to_dict."""
    if value is None:
        return None
    if isinstance(value, Content):
        return value._to_dict(  # pyright: ignore[reportPrivateUsage]
            exclude_none=exclude_none, redact_exception=redact_exception
        )
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [
            _serialize_value(item, exclude_none, redact_exception=redact_exception)
            for item in cast(Iterable[Any], value)
        ]
    if isinstance(value, Mapping):
        return {
            k: _serialize_value(v, exclude_none, redact_exception=redact_exception)
            for k, v in cast(Mapping[Any, Any], value).items()
        }
    if hasattr(value, "to_dict"):
        return value.to_dict()  # type: ignore[call-arg]
    return value


def _restore_compaction_annotation_in_additional_properties(
    additional_properties: MutableMapping[str, Any] | None,
    *,
    allow_none: bool = False,
) -> dict[str, Any] | None:
    if additional_properties is None:
        return None if allow_none else {}

    return dict(additional_properties)


# endregion

# region Constants and types
_T = TypeVar("_T")
EmbeddingT = TypeVar("EmbeddingT", default="list[float]")
EmbeddingInputT = TypeVar("EmbeddingInputT", default="str")
ChatResponseT = TypeVar("ChatResponseT", bound="ChatResponse")
ToolModeT = TypeVar("ToolModeT", bound="ToolMode")
AgentResponseT = TypeVar("AgentResponseT", bound="AgentResponse")
if TYPE_CHECKING:
    ResponseModelT = TypeVar("ResponseModelT", bound=BaseModel | None, default=None, covariant=True)
    ResponseModelBoundT = TypeVar("ResponseModelBoundT", bound=BaseModel)
    StructuredResponseFormat = type[BaseModel] | Mapping[str, Any] | None
else:
    ResponseModelT = TypeVar("ResponseModelT", bound=Any, default=None, covariant=True)
    ResponseModelBoundT = TypeVar("ResponseModelBoundT", bound=Any)
    StructuredResponseFormat = type[Any] | Mapping[str, Any] | None

CreatedAtT = str  # Use a datetimeoffset type? Or a more specific type like datetime.datetime?

KNOWN_MEDIA_TYPES = [
    "application/json",
    "application/octet-stream",
    "application/pdf",
    "application/xml",
    "audio/mpeg",
    "audio/mp3",
    "audio/ogg",
    "audio/wav",
    "image/apng",
    "image/avif",
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/svg+xml",
    "image/tiff",
    "image/webp",
    "text/css",
    "text/csv",
    "text/html",
    "text/javascript",
    "text/plain",
    "text/plain;charset=UTF-8",
    "text/xml",
]

# region Unified Content Types

ContentType = Literal[
    "text",
    "text_reasoning",
    "data",
    "uri",
    "error",
    "function_call",
    "function_result",
    "usage",
    "hosted_file",
    "hosted_vector_store",
    "code_interpreter_tool_call",
    "code_interpreter_tool_result",
    "image_generation_tool_call",
    "image_generation_tool_result",
    "mcp_server_tool_call",
    "mcp_server_tool_result",
    "search_tool_call",
    "search_tool_result",
    "shell_tool_call",
    "shell_tool_result",
    "shell_command_output",
    "computer_tool_call",
    "computer_tool_result",
    "function_approval_request",
    "function_approval_response",
    "oauth_consent_request",
]
_MERGEABLE_CONTENT_TYPES: Final[frozenset[str]] = frozenset({
    "text",
    "text_reasoning",
    "function_call",
    "usage",
    "code_interpreter_tool_call",
    "code_interpreter_tool_result",
})
_APPROVAL_REJECTION_RESULT_KEY = "_approval_rejection_result"
SKILL_CONTEXT_NAME_KEY = "_skill_context_name"

_CONTENT_TYPES: Final[frozenset[str]] = frozenset(get_args(ContentType))


class TextSpanRegion(TypedDict, total=False):
    """TypedDict representation of a text span region annotation."""

    type: Literal["text_span"]
    start_index: int
    end_index: int


class Annotation(TypedDict, total=False):
    """TypedDict representation of an annotation."""

    type: Literal["citation"]
    title: str
    url: str
    file_id: str
    tool_name: str
    snippet: str
    annotated_regions: Sequence[TextSpanRegion]
    annotated_regions_coordinate_space: Literal["content", "source"]
    additional_properties: dict[str, Any]
    raw_representation: Any


class _ValidatedTextSpanRegion(TypedDict):
    type: Literal["text_span"]
    start_index: int
    end_index: int


def _get_annotation_text_span_regions(  # pyright: ignore[reportUnusedFunction]
    annotation: Mapping[str, Any],
    *,
    coordinate_space: Literal["content", "source"] = "content",
) -> list[_ValidatedTextSpanRegion]:
    """Return validated text spans in the requested coordinate space.

    An absent coordinate space retains the legacy meaning that regions refer to the
    annotated ``Content.text``. Source-coordinate regions refer to the cited source
    and must not be interpreted as generated-content offsets.
    """
    if annotation.get("annotated_regions_coordinate_space", "content") != coordinate_space:
        return []

    raw_regions = annotation.get("annotated_regions")
    if not isinstance(raw_regions, Sequence) or isinstance(raw_regions, (str, bytes, bytearray)):
        return []

    regions: list[_ValidatedTextSpanRegion] = []
    for raw_region in cast(Sequence[Any], raw_regions):
        if not isinstance(raw_region, Mapping):
            continue
        region = cast(Mapping[str, Any], raw_region)
        if region.get("type") != "text_span":
            continue
        start_index = region.get("start_index")
        end_index = region.get("end_index")
        if type(start_index) is not int or type(end_index) is not int or start_index < 0 or end_index < start_index:
            continue
        regions.append(
            _ValidatedTextSpanRegion(
                type="text_span",
                start_index=start_index,
                end_index=end_index,
            )
        )
    return regions


@experimental(feature_id=ExperimentalFeature.COMPUTER_USE)
class ComputerSafetyCheck(TypedDict, total=False):
    """A provider warning that must be reviewed before running computer actions."""

    id: Required[str]
    code: str
    message: str


ContentT = TypeVar("ContentT", bound="Content")
_MODEL_OUTPUT_KIND_KEY = "model_output_kind"
_MODEL_OUTPUT_REFUSAL = "refusal"
_REASONING_TEXT_KEY = "reasoning_text"

# endregion


class UsageDetails(TypedDict, total=False, extra_items=int):
    """A dictionary representing usage details.

    This is a non-closed dictionary, so any specific provider fields can be added as needed.
    Whenever they can be mapped to standard fields, they will be.

    Keys:
        input_token_count: The number of input tokens used.
        output_token_count: The number of output tokens generated.
        total_token_count: The total number of tokens (input + output).
        cache_creation_input_token_count: The number of input tokens written to a provider-managed cache.
        cache_read_input_token_count: The number of input tokens served from a provider-managed cache.
        reasoning_output_token_count: The number of output tokens used for reasoning.

    """

    input_token_count: int | None
    output_token_count: int | None
    total_token_count: int | None
    cache_creation_input_token_count: int | None
    cache_read_input_token_count: int | None
    reasoning_output_token_count: int | None


def get_namespaced_value(
    additional_properties: Mapping[str, Any] | None,
    namespace: str,
    key: str,
    default: Any = None,
) -> Any:
    """Read one value from a namespaced additional-properties mapping."""
    if not additional_properties:
        return default
    namespace_values = additional_properties.get(namespace)
    if not isinstance(namespace_values, Mapping):
        return default
    return cast("Mapping[str, Any]", namespace_values).get(key, default)


def with_namespaced_value(
    additional_properties: Mapping[str, Any] | None,
    namespace: str,
    key: str,
    value: Any,
) -> dict[str, Any]:
    """Return a copy with one namespaced additional-properties value updated."""
    updated = dict(additional_properties or {})
    namespace_values = updated.get(namespace)
    updated_namespace = (
        dict(cast("Mapping[str, Any]", namespace_values)) if isinstance(namespace_values, Mapping) else {}
    )
    updated_namespace[key] = value
    updated[namespace] = updated_namespace
    return updated


def merge_additional_properties(
    existing: Mapping[str, Any] | None,
    incoming: Mapping[str, Any] | None,
    *,
    incoming_wins: bool = True,
) -> dict[str, Any]:
    """Merge additional properties one level deep while preserving the site's conflict rule."""
    first, second = (existing, incoming) if incoming_wins else (incoming, existing)
    merged = _copy_additional_properties(first)
    for key, value in (second or {}).items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            current = cast("Mapping[str, Any]", current)
            value = cast("Mapping[str, Any]", value)
            namespace = {**current, **value}
            if key == _EVALUATION_TOOLS_METADATA_KEY:
                for name, definition in value.items():
                    previous = current.get(name)
                    if isinstance(previous, Mapping) and isinstance(definition, Mapping):
                        namespace[name] = _merge_evaluation_tool_definition(
                            cast("Mapping[str, Any]", previous), cast("Mapping[str, Any]", definition)
                        )
            merged[key] = namespace
        else:
            merged[key] = dict(cast("Mapping[str, Any]", value)) if isinstance(value, Mapping) else value
    return merged


def _copy_additional_properties(additional_properties: Mapping[str, Any] | None) -> dict[str, Any]:
    """Copy an additional-properties mapping and its top-level mapping values."""
    copied = dict(additional_properties or {})
    for key, value in copied.items():
        if isinstance(value, Mapping):
            copied[key] = dict(cast("Mapping[str, Any]", value))
    return copied


def _model_output_kind(additional_properties: Mapping[str, Any]) -> Any:
    """Read the canonical model-output kind with legacy flat-key compatibility."""
    return get_namespaced_value(
        additional_properties,
        "core",
        _MODEL_OUTPUT_KIND_KEY,
        additional_properties.get(_MODEL_OUTPUT_KIND_KEY),
    )


def _has_reasoning_text_marker(additional_properties: Mapping[str, Any]) -> bool:
    """Check the canonical OpenAI reasoning-text marker and its legacy location."""
    if _REASONING_TEXT_KEY in additional_properties:
        return True
    openai_properties = additional_properties.get("openai")
    return isinstance(openai_properties, Mapping) and _REASONING_TEXT_KEY in openai_properties


def add_usage_details(usage1: UsageDetails | None, usage2: UsageDetails | None) -> UsageDetails:
    """Add two UsageDetails dictionaries by summing all numeric values.

    Missing keys and ``None`` values contribute zero. If either dictionary contains
    a non-integer value other than ``None`` for a key, that key is skipped even if
    the other value is an integer. Boolean values are also skipped.

    Args:
        usage1: First usage details dictionary.
        usage2: Second usage details dictionary.

    Returns:
        A new UsageDetails dictionary with summed values.

    Examples:
        .. code-block:: python

            from agent_framework import UsageDetails, add_usage_details

            usage1 = UsageDetails(input_token_count=5, output_token_count=10)
            usage2 = UsageDetails(input_token_count=3, output_token_count=6)
            combined = add_usage_details(usage1, usage2)
            # Result: {'input_token_count': 8, 'output_token_count': 16}
    """
    u1 = usage1 or UsageDetails()
    u2 = usage2 or UsageDetails()

    result = UsageDetails()
    # Combine all keys from both dictionaries
    all_keys = set(u1.keys()) | set(u2.keys())
    for key in all_keys:
        val1 = u1.get(key, 0)
        val2 = u2.get(key, 0)
        if (
            isinstance(val1, bool)
            or isinstance(val2, bool)
            or not isinstance(val1, (int, type(None)))
            or not isinstance(val2, (int, type(None)))
        ):
            logger.warning("Non `int` value found in usage details, skipping.")
            continue
        result[key] = (val1 or 0) + (val2 or 0)
    return result


# region Content Class


class Content:
    """Unified content container covering all content variants.

    This class provides a single unified type that handles all content variants.
    Use the class methods like `Content.from_text()`, `Content.from_data()`,
    `Content.from_uri()`, etc. to create instances.

    The ``exception`` field is host-internal diagnostic state. Its value may originate from a tool, middleware,
    provider, or caller and must always be treated as potentially sensitive. Dictionary serialization replaces it
    with a fixed marker that preserves failure state; channel-visible error information belongs in the public result.
    """

    _SHALLOW_COPY_FIELDS: ClassVar[set[str]] = {"raw_representation"}
    _PICKLE_OMIT_FIELDS: ClassVar[set[str]] = {"raw_representation"}

    def __init__(
        self,
        type: ContentType,
        *,
        # Text content fields
        text: str | None = None,
        protected_data: str | None = None,
        # Data/URI content fields
        uri: str | None = None,
        media_type: str | None = None,
        # Error content fields
        message: str | None = None,
        error_code: str | None = None,
        error_details: str | None = None,
        # Usage content fields
        usage_details: UsageDetails | None = None,
        # Function call/result fields
        call_id: str | None = None,
        name: str | None = None,
        arguments: str | Mapping[str, Any] | None = None,
        exception: str | None = None,
        informational_only: bool = False,
        result: Any = None,
        items: Sequence[Content] | None = None,
        # Hosted file/vector store fields
        file_id: str | None = None,
        vector_store_id: str | None = None,
        # Code interpreter tool fields
        inputs: list[Content] | None = None,
        outputs: list[Content] | Any | None = None,
        # Image generation tool fields
        image_id: str | None = None,
        # Shell tool fields
        commands: list[str] | None = None,
        timeout_ms: int | None = None,
        max_output_length: int | None = None,
        status: str | None = None,
        # Computer tool fields
        actions: list[dict[str, Any]] | None = None,
        screenshot: Content | None = None,
        pending_safety_checks: list[ComputerSafetyCheck] | None = None,
        acknowledged_safety_checks: list[ComputerSafetyCheck] | None = None,
        # Shell command output fields
        stdout: str | None = None,
        stderr: str | None = None,
        exit_code: int | None = None,
        timed_out: bool | None = None,
        # MCP server tool fields
        tool_name: str | None = None,
        server_name: str | None = None,
        output: Any = None,
        hosted: bool | None = None,
        # Function approval fields
        id: str | None = None,
        function_call: Content | None = None,
        user_input_request: bool | None = None,
        approved: bool | None = None,
        # OAuth consent fields
        consent_link: str | None = None,
        # Common fields
        merge_mode: Literal["append", "replace"] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any | None = None,
    ) -> None:
        """Create a content instance.

        Prefer using the classmethod constructors like `Content.from_text()` instead of calling __init__ directly.
        """
        if merge_mode not in (None, "append", "replace"):
            raise ValueError(f"Invalid merge mode: {merge_mode!r}")
        if merge_mode is not None and type not in _MERGEABLE_CONTENT_TYPES:
            raise ValueError(f"Content type {type!r} does not support merge_mode.")

        restored_properties = _restore_compaction_annotation_in_additional_properties(additional_properties)
        copied_properties = _copy_additional_properties(restored_properties)
        legacy_server_label = copied_properties.get("server_label")
        if legacy_server_label is not None and not isinstance(legacy_server_label, str):
            raise ValueError("Legacy function-call server_label must be a string or None.")
        if type == "function_call":
            if hosted is not None and not isinstance(hosted, bool):
                raise ValueError("Function-call hosted must be true or false.")
            if hosted is None:
                hosted = bool(legacy_server_label)
                if hosted:
                    warnings.warn(
                        "Function-call content inferred hosted=True from legacy additional_properties['server_label']. "
                        "Set hosted explicitly; the legacy inference will be removed in a future release.",
                        FutureWarning,
                        stacklevel=2,  # Report the constructor caller rather than this migration shim.
                    )
            if server_name is None and legacy_server_label:
                server_name = legacy_server_label
            elif server_name is not None and legacy_server_label is not None and server_name != legacy_server_label:
                raise ValueError("Function-call server_name conflicts with legacy server_label.")
        elif hosted is not None:
            raise ValueError("hosted is only valid for function_call content.")

        self.type = type
        self.annotations = annotations
        self.additional_properties = copied_properties
        self.raw_representation = raw_representation
        self.merge_mode: Literal["append", "replace"] | None = merge_mode

        # Set all content-specific attributes. A text content always carries a string, so
        # concatenation and `Message.text` never see None.
        self.text = (text or "") if type == "text" else text
        self.protected_data = protected_data
        self.uri = uri
        self.media_type = media_type
        self.message = message
        self.error_code = error_code
        self.error_details = error_details
        self.usage_details = usage_details
        self.call_id = call_id
        self.name = name
        self.arguments = arguments
        self.exception = exception
        self.informational_only = informational_only or type == "mcp_server_tool_call"
        self.result = result
        self.items = items
        self.file_id = file_id
        self.vector_store_id = vector_store_id
        self.inputs = inputs
        self.outputs = outputs
        self.image_id = image_id
        self.commands = commands
        self.timeout_ms = timeout_ms
        self.max_output_length = max_output_length
        self.status = status
        self.actions = actions
        self.screenshot = screenshot
        self.pending_safety_checks = pending_safety_checks
        self.acknowledged_safety_checks = acknowledged_safety_checks
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.tool_name = tool_name
        self.server_name = server_name
        self.output = output
        self.hosted = hosted
        self.id = id
        self.function_call = function_call
        self.user_input_request = user_input_request
        self.approved = approved
        self.consent_link = consent_link

    def __deepcopy__(self, memo: dict[int, Any]) -> Content:
        """Create a deep copy, discarding non-``None`` ``_SHALLOW_COPY_FIELDS``.

        Fields listed in ``_SHALLOW_COPY_FIELDS`` may contain LLM SDK objects
        (e.g., proto/gRPC responses) that are not safe to deep-copy or share.
        """
        cls = type(self)
        result = cls.__new__(cls)
        memo[id(self)] = result
        shallow = cls._SHALLOW_COPY_FIELDS
        for k, v in self.__dict__.items():
            if k in shallow:
                if v is not None:
                    logger.debug("Discarding field '%s' while deep-copying Content.", k)
                object.__setattr__(result, k, None)
            else:
                object.__setattr__(result, k, deepcopy(v, memo))
        return result

    def __copy__(self) -> Content:
        """Create a shallow copy while preserving provider runtime fields."""
        cls = type(self)
        result = cls.__new__(cls)
        for field_name, value in self.__dict__.items():
            object.__setattr__(result, field_name, value)
        return result

    def __getstate__(self) -> dict[str, Any]:
        """Return pickle state without runtime-only shallow-copy fields."""
        state = get_pickle_state(self, self._PICKLE_OMIT_FIELDS)
        if self.annotations is not None:
            state["annotations"] = [
                {key: value for key, value in annotation.items() if key != "raw_representation"}
                for annotation in self.annotations
            ]
        return state

    def __setstate__(self, state: dict[str, Any] | tuple[dict[str, Any], dict[str, Any]]) -> None:
        """Restore pickle state and reset runtime-only shallow-copy fields."""
        restore_pickle_state(self, state, self._PICKLE_OMIT_FIELDS)
        if not hasattr(self, "merge_mode"):
            self.merge_mode = None
        if self.type != "function_call":
            if not hasattr(self, "hosted"):
                self.hosted = None
            return
        legacy_server_label = self.additional_properties.get("server_label")
        if legacy_server_label is not None and not isinstance(legacy_server_label, str):
            raise ValueError("Legacy function-call server_label must be a string or None.")
        if not hasattr(self, "hosted"):
            self.hosted = bool(legacy_server_label)
            if self.hosted:
                warnings.warn(
                    "Function-call content inferred hosted=True from legacy additional_properties['server_label']. "
                    "Set hosted explicitly; the legacy inference will be removed in a future release.",
                    FutureWarning,
                    stacklevel=2,  # Report the unpickle caller rather than this migration shim.
                )
        elif type(self.hosted) is not bool:
            raise ValueError("Function-call hosted must be true or false.")
        if self.server_name is None and legacy_server_label:
            self.server_name = legacy_server_label
        elif (
            self.server_name is not None and legacy_server_label is not None and self.server_name != legacy_server_label
        ):
            raise ValueError("Function-call server_name conflicts with legacy server_label.")

    @classmethod
    def from_text(
        cls: type[ContentT],
        text: str,
        *,
        merge_mode: Literal["append", "replace"] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create text content."""
        return cls(
            "text",
            text=text,
            merge_mode=merge_mode,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_text_reasoning(
        cls: type[ContentT],
        *,
        id: str | None = None,
        text: str | None = None,
        protected_data: str | None = None,
        status: str | None = None,
        merge_mode: Literal["append", "replace"] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create text reasoning content."""
        return cls(
            "text_reasoning",
            id=id,
            text=text,
            protected_data=protected_data,
            status=status,
            merge_mode=merge_mode,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_data(
        cls: type[ContentT],
        data: bytes,
        media_type: str,
        *,
        name: str | None = None,
        file_id: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        r"""Create data content from raw binary data.

        Use this to create content from binary data (images, audio, documents, etc.).
        The data will be automatically base64-encoded into a data URI.

        Args:
            data: Raw binary data as bytes. This should be the actual binary data,
                not a base64-encoded string. If you have a base64 string,
                decode it first: base64.b64decode(base64_string)
            media_type: The MIME type of the data (e.g., "image/png", "application/pdf").
                If you don't know the media type and have base64 data, you can detect it in some cases:

                .. code-block:: python

                    from agent_framework import detect_media_type_from_base64, Content

                    media_type = detect_media_type_from_base64(data_str=base64_string)
                    if media_type is None:
                        raise ValueError("Could not detect media type")
                    data_bytes = base64.b64decode(base64_string)
                    content = Content.from_data(data=data_bytes, media_type=media_type)

        Keyword Args:
            name: Optional filename or display name for the data.
            file_id: Optional provider file identifier associated with the data.
            annotations: Optional annotations associated with the content.
            additional_properties: Optional additional properties.
            raw_representation: Optional raw representation from an underlying implementation.

        Returns:
            A Content instance with type="data".

        Raises:
            TypeError: If data is not bytes.

        Examples:
            .. code-block:: python

                from agent_framework import Content, detect_media_type_from_base64
                import base64

                # Create from raw binary data with known media type
                image_bytes = b"\x89PNG\r\n\x1a\n..."
                content = Content.from_data(data=image_bytes, media_type="image/png")

                # If you have a base64 string and need to detect media type
                base64_string = "iVBORw0KGgo="
                media_type = detect_media_type_from_base64(data_str=base64_string)
                if media_type is None:
                    raise ValueError("Unknown media type")
                image_bytes = base64.b64decode(base64_string)
                content = Content.from_data(data=image_bytes, media_type=media_type)
        """
        try:
            encoded_data = base64.b64encode(data).decode("utf-8")
        except TypeError as e:
            raise TypeError(
                "Could not encode data to base64. Ensure 'data' is of type bytes.Or another b64encode compatible type."
            ) from e
        return cls(
            "data",
            uri=f"data:{media_type};base64,{encoded_data}",
            media_type=media_type,
            name=name,
            file_id=file_id,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_uri(
        cls: type[ContentT],
        uri: str,
        *,
        media_type: str | None = None,
        name: str | None = None,
        file_id: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create content from a URI, can be both data URI or external URI.

        Use this when you already have a properly formed data URI
        (e.g., "data:image/png;base64,iVBORw0KGgo=").
        Or when you receive a link to a online resource (e.g., "https://example.com/image.png").

        Args:
            uri: A URI string,
                that either includes the media type and base64-encoded data,
                or a valid URL to an external resource.

        Keyword Args:
            media_type: The MIME type of the data (e.g., "image/png", "application/pdf").
                This is optional but recommended for external URIs.
            name: Optional filename or display name for the resource.
            file_id: Optional provider file identifier associated with the resource.
            annotations: Optional annotations associated with the content.
            additional_properties: Optional additional properties.
            raw_representation: Optional raw representation from an underlying implementation.

        Returns:
            A Content instance with type="data" for data URIs or type="uri" for external URIs.

        Raises:
            ContentError: If the URI is not valid.

        Examples:
            .. code-block:: python

                from agent_framework import Content, detect_media_type_from_base64

                # Create from a data URI
                content = Content.from_uri(uri="data:image/png;base64,iVBORw0KGgo=", media_type="image/png")
                assert content.type == "data"

                # Create from an external URI
                content = Content.from_uri(uri="https://example.com/image.png", media_type="image/png")
                assert content.type == "uri"

                # When receiving a raw already encode data string, you can do this:
                raw_base64_string = "iVBORw0KGgo="
                media_type = detect_media_type_from_base64(data_str=raw_base64_string) or "image/png"
                content = Content.from_uri(uri=f"data:{media_type};base64,{raw_base64_string}")
        """
        return cls(
            **_validate_uri(uri, media_type),
            name=name,
            file_id=file_id,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_error(
        cls: type[ContentT],
        *,
        message: str | None = None,
        error_code: str | None = None,
        error_details: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create error content."""
        return cls(
            "error",
            message=message,
            error_code=error_code,
            error_details=error_details,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_function_call(
        cls: type[ContentT],
        call_id: str,
        name: str,
        *,
        arguments: str | Mapping[str, Any] | None = None,
        exception: str | None = None,
        informational_only: bool = False,
        id: str | None = None,
        hosted: bool | None = None,
        server_name: str | None = None,
        status: str | None = None,
        merge_mode: Literal["append", "replace"] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create function call content.

        Args:
            call_id: The model- or service-provided identifier for this function call. Function results use the
                same ID to indicate which call they answer.
            name: The function name requested by the model or service.

        Keyword Args:
            arguments: The arguments for the requested function call. May be a JSON string, a mapping that can be
                serialized as arguments, or None when no arguments were provided.
            exception: Host-internal diagnostic information when the provider returned the call in an error state.
                Treat it as potentially sensitive regardless of its source; serialization replaces it with a marker.
            informational_only: Whether the function call is present only for transcript fidelity and should not be
                executed by Agent Framework function invocation.
            id: Stable Agent Framework identity for this occurrence. When omitted, the function invocation layer
                assigns one before a locally actionable call is processed.
            hosted: Whether the provider or service, rather than Agent Framework, executes this call.
            server_name: Descriptive server boundary. Supplying it does not mark the call as hosted; set
                ``hosted=True`` separately when the provider or service executes the call.
            status: Provider-reported function-call status.
            merge_mode: How this streaming update combines with an earlier update for the same occurrence.
            annotations: Optional annotations attached to this content item.
            additional_properties: Extra provider-specific properties to preserve with the content item.
            raw_representation: The original provider-specific object or payload this content item was created from.

        Returns:
            Function call content.
        """
        return cls(
            "function_call",
            call_id=call_id,
            name=name,
            arguments=arguments,
            exception=exception,
            informational_only=informational_only,
            id=id,
            hosted=hosted,
            server_name=server_name,
            status=status,
            merge_mode=merge_mode,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_function_result(
        cls: type[ContentT],
        call_id: str,
        *,
        id: str | None = None,
        result: Any = None,
        exception: str | None = None,
        status: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create function result content.

        All tool output is represented uniformly as Content items in the
        ``items`` field.  The ``result`` field is populated with the concatenated
        text from text items for backwards compatibility.

        Args:
            call_id: The ID of the function call this result corresponds to.

        Keyword Args:
            result: The tool output.  Accepts a ``list[Content]`` (the canonical
                form produced by :meth:`~FunctionTool.parse_result`), a plain
                ``str``, or any other value (which is stringified).
            id: Stable Agent Framework identity of the function-call occurrence this result settles.
            exception: Host-internal diagnostic information when the function call failed. Treat it as potentially
                sensitive regardless of whether it came from a tool, middleware, provider, or caller. Serialization
                replaces it with a fixed failure marker; use ``result`` for channel-visible error text.
            status: Provider-reported function-result status.
            annotations: Optional annotations for the content.
            additional_properties: Optional additional properties.
            raw_representation: Optional raw representation from the provider.
        """
        if isinstance(result, list):
            if all(isinstance(c, Content) for c in result):  # type: ignore[reportUnknownVariableType]
                items_list: list[Content] = list(result)  # type: ignore[reportUnknownArgumentType]
            else:
                items_list = [Content.from_text(str(result))]  # type: ignore[reportUnknownArgumentType]
        elif isinstance(result, str):
            items_list = [Content.from_text(result)]
        elif result is not None:
            try:
                text = json.dumps(result, default=str)
            except (TypeError, ValueError):
                text = str(result)
            items_list = [Content.from_text(text)]
        else:
            items_list = [Content.from_text("")]

        text_parts = [c.text for c in items_list if c.type == "text" and c.text]
        text_result = "\n".join(text_parts) if text_parts else ""

        return cls(
            "function_result",
            id=id,
            call_id=call_id,
            result=text_result,
            items=items_list,
            exception=exception,
            status=status,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_search_tool_call(
        cls: type[ContentT],
        call_id: str,
        *,
        tool_name: str,
        arguments: str | Mapping[str, Any] | None = None,
        status: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create search tool call content."""
        return cls(
            "search_tool_call",
            call_id=call_id,
            tool_name=tool_name,
            arguments=arguments,
            status=status,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_search_tool_result(
        cls: type[ContentT],
        call_id: str,
        *,
        tool_name: str,
        result: Any = None,
        items: Sequence[Content] | None = None,
        status: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create search tool result content."""
        return cls(
            "search_tool_result",
            call_id=call_id,
            tool_name=tool_name,
            result=result,
            items=list(items) if items is not None else None,
            status=status,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_usage(
        cls: type[ContentT],
        usage_details: UsageDetails,
        *,
        merge_mode: Literal["append", "replace"] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create usage content."""
        return cls(
            "usage",
            usage_details=usage_details,
            merge_mode=merge_mode,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_hosted_file(
        cls: type[ContentT],
        file_id: str,
        *,
        media_type: str | None = None,
        name: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create hosted file content."""
        return cls(
            "hosted_file",
            file_id=file_id,
            media_type=media_type,
            name=name,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_hosted_vector_store(
        cls: type[ContentT],
        vector_store_id: str,
        *,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create hosted vector store content."""
        return cls(
            "hosted_vector_store",
            vector_store_id=vector_store_id,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_code_interpreter_tool_call(
        cls: type[ContentT],
        *,
        call_id: str | None = None,
        inputs: Sequence[Content] | None = None,
        status: str | None = None,
        merge_mode: Literal["append", "replace"] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create code interpreter tool call content."""
        return cls(
            "code_interpreter_tool_call",
            call_id=call_id,
            inputs=list(inputs) if inputs is not None else None,
            status=status,
            merge_mode=merge_mode,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_code_interpreter_tool_result(
        cls: type[ContentT],
        *,
        call_id: str | None = None,
        outputs: Sequence[Content] | None = None,
        status: str | None = None,
        merge_mode: Literal["append", "replace"] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create code interpreter tool result content."""
        return cls(
            "code_interpreter_tool_result",
            call_id=call_id,
            outputs=list(outputs) if outputs is not None else None,
            status=status,
            merge_mode=merge_mode,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_image_generation_tool_call(
        cls: type[ContentT],
        *,
        image_id: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create image generation tool call content."""
        return cls(
            "image_generation_tool_call",
            image_id=image_id,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_image_generation_tool_result(
        cls: type[ContentT],
        *,
        image_id: str | None = None,
        outputs: Any = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create image generation tool result content."""
        return cls(
            "image_generation_tool_result",
            image_id=image_id,
            outputs=outputs,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_shell_tool_call(
        cls: type[ContentT],
        *,
        call_id: str | None = None,
        commands: list[str] | None = None,
        timeout_ms: int | None = None,
        max_output_length: int | None = None,
        status: str | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create shell tool call content.

        This content represents the model's request to run one or more shell
        commands. It is request metadata, not command output.

        Keyword Args:
            call_id: The unique identifier for this tool call.
            commands: The list of commands to execute.
            timeout_ms: The timeout in milliseconds for the shell command execution.
            max_output_length: The maximum output length in characters.
            status: The status of the shell call (e.g., "in_progress", "completed", "incomplete").
            annotations: Optional annotations for this content.
            additional_properties: Optional additional properties.
            raw_representation: The raw provider-specific representation.
        """
        return cls(
            "shell_tool_call",
            call_id=call_id,
            commands=commands,
            timeout_ms=timeout_ms,
            max_output_length=max_output_length,
            status=status,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_shell_tool_result(
        cls: type[ContentT],
        *,
        call_id: str | None = None,
        outputs: Sequence[Content] | None = None,
        max_output_length: int | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create shell tool result content.

        This content represents the aggregate result for a shell tool call.
        Use :meth:`from_shell_command_output` to build each per-command output
        item and pass those objects via ``outputs``.

        Keyword Args:
            call_id: The function call ID for which this is the result.
            outputs: The list of shell command output Content objects.
            max_output_length: The maximum output length in characters.
            annotations: Optional annotations for this content.
            additional_properties: Optional additional properties.
            raw_representation: The raw provider-specific representation.
        """
        return cls(
            "shell_tool_result",
            call_id=call_id,
            outputs=list(outputs) if outputs is not None else None,
            max_output_length=max_output_length,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_shell_command_output(
        cls: type[ContentT],
        *,
        stdout: str | None = None,
        stderr: str | None = None,
        exit_code: int | None = None,
        timed_out: bool | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create shell command output content for one command execution.

        Keyword Args:
            stdout: The standard output of the command.
            stderr: The standard error output of the command.
            exit_code: The exit code of the command, or None if the command timed out.
            timed_out: Whether the command execution timed out.
            additional_properties: Optional additional properties.
            raw_representation: The raw provider-specific representation.
        """
        return cls(
            "shell_command_output",
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            timed_out=timed_out,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    @experimental(feature_id=ExperimentalFeature.COMPUTER_USE)
    def from_computer_tool_call(
        cls: type[ContentT],
        *,
        id: str,
        call_id: str,
        actions: Sequence[Mapping[str, Any]],
        status: str | None = None,
        pending_safety_checks: Sequence[ComputerSafetyCheck] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create an actionable computer request with ordered actions and provider safety warnings.

        The application must review any pending safety checks and supply its own
        acknowledgments with the result; they are never acknowledged automatically.
        """
        if not id or not call_id or not actions:
            raise ValueError("A computer tool call requires an id, call_id, and at least one action.")
        return cls(
            "computer_tool_call",
            id=id,
            call_id=call_id,
            actions=[dict(action) for action in actions],
            status=status,
            pending_safety_checks=list(pending_safety_checks) if pending_safety_checks is not None else None,
            user_input_request=True,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    @experimental(feature_id=ExperimentalFeature.COMPUTER_USE)
    def from_computer_tool_result(
        cls: type[ContentT],
        *,
        call_id: str,
        screenshot: Content | None = None,
        id: str | None = None,
        status: str | None = None,
        acknowledged_safety_checks: Sequence[ComputerSafetyCheck] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create the result for a computer call after the application executes its actions.

        A screenshot is optional in shared content; connectors that require one validate it
        when sending the result. If supplied, it may be ``Content.from_data``,
        ``Content.from_uri``, or ``Content.from_hosted_file``. Pass only safety checks
        explicitly acknowledged by the application.
        """
        if not call_id:
            raise ValueError("A computer tool result requires a call_id.")
        if screenshot is not None and (
            not isinstance(screenshot, Content) or screenshot.type not in ("data", "uri", "hosted_file")
        ):
            raise ValueError("A computer screenshot must be image data, a URI, or a hosted file Content.")
        return cls(
            "computer_tool_result",
            id=id,
            call_id=call_id,
            status=status,
            screenshot=screenshot,
            acknowledged_safety_checks=(
                list(acknowledged_safety_checks) if acknowledged_safety_checks is not None else None
            ),
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_mcp_server_tool_call(
        cls: type[ContentT],
        call_id: str,
        tool_name: str,
        *,
        server_name: str | None = None,
        arguments: str | Mapping[str, Any] | None = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create MCP server tool call content.

        MCP server tool calls are provider-hosted tool calls that the model/service
        already routed to a remote MCP server. They are recorded for transcript
        fidelity and for matching provider-returned MCP tool results, but they are
        not local function invocation requests. The returned content is always
        marked ``informational_only=True``.

        Args:
            call_id: The model- or service-provided identifier for this MCP tool call.
            tool_name: The remote MCP tool name that was called.

        Keyword Args:
            server_name: The remote MCP server label or name, when provided by the service.
            arguments: The arguments sent to the remote MCP tool. May be a JSON string,
                a mapping, or None when no arguments were provided.
            annotations: Optional annotations attached to this content item.
            additional_properties: Extra provider-specific properties to preserve with the content item.
            raw_representation: The original provider-specific object or payload this content item was created from.

        Returns:
            MCP server tool call content.
        """
        return cls(
            "mcp_server_tool_call",
            call_id=call_id,
            tool_name=tool_name,
            server_name=server_name,
            arguments=arguments,
            informational_only=True,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_mcp_server_tool_result(
        cls: type[ContentT],
        call_id: str,
        *,
        output: Any = None,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create MCP server tool result content."""
        return cls(
            "mcp_server_tool_result",
            call_id=call_id,
            output=output,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_function_approval_request(
        cls: type[ContentT],
        id: str,
        function_call: Content,
        *,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create function approval request content."""
        if (
            function_call.type == "function_call"
            and function_call.id is not None
            and id != function_call.id
            and not function_call.hosted
            and not (additional_properties or {}).get("_replacement_approval_request", False)
        ):
            warnings.warn(
                "Creating a local function_approval_request whose id differs from function_call.id uses the legacy "
                "provider call_id binding. Use function_call.id as the approval request id; legacy binding support "
                "will be removed in a future release.",
                FutureWarning,
                stacklevel=2,
            )
        return cls(
            "function_approval_request",
            id=id,
            function_call=function_call,
            user_input_request=True,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_function_approval_response(
        cls: type[ContentT],
        approved: bool,
        id: str,
        function_call: Content,
        *,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create function approval response content."""
        return cls(
            "function_approval_response",
            approved=approved if type(approved) is bool else False,
            id=id,
            function_call=function_call,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    @classmethod
    def from_oauth_consent_request(
        cls: type[ContentT],
        consent_link: str,
        *,
        annotations: Sequence[Annotation] | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any = None,
    ) -> ContentT:
        """Create OAuth consent request content.

        Args:
            consent_link: The URL the user must visit to complete OAuth consent.

        Keyword Args:
            annotations: Optional annotations.
            additional_properties: Optional additional properties.
            raw_representation: Optional raw representation from the provider.

        Returns:
            A new Content instance with type ``oauth_consent_request``.
        """
        return cls(
            "oauth_consent_request",
            consent_link=consent_link,
            user_input_request=True,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
        )

    def to_function_approval_response(
        self,
        approved: bool,
    ) -> Content:
        """Convert a function approval request content to a function approval response content."""
        if self.type != "function_approval_request":
            raise ContentError(
                "Can only convert 'function_approval_request' content to 'function_approval_response' content."
            )
        return Content.from_function_approval_response(
            approved=approved,
            id=self.id,  # type: ignore[attr-defined, arg-type]
            function_call=self.function_call,  # type: ignore[attr-defined, arg-type]
            annotations=self.annotations,
            additional_properties=self.additional_properties,
            raw_representation=self.raw_representation,
        )

    def to_dict(self, *, exclude_none: bool = True, exclude: set[str] | None = None) -> dict[str, Any]:
        """Serialize content without host-internal exception diagnostics.

        Exception diagnostics are replaced with a fixed marker regardless of their source because they may contain
        sensitive information. The marker preserves failure status across persistence round-trips.
        """
        return self._to_dict(exclude_none=exclude_none, exclude=exclude, redact_exception=True)

    def _to_dict(
        self,
        *,
        exclude_none: bool,
        exclude: set[str] | None = None,
        redact_exception: bool,
    ) -> dict[str, Any]:
        """Serialize content with explicit control over internal exception redaction."""
        fields_to_capture = (
            "text",
            "protected_data",
            "uri",
            "media_type",
            "message",
            "error_code",
            "error_details",
            "usage_details",
            "call_id",
            "name",
            "arguments",
            "exception",
            "informational_only",
            "result",
            "items",
            "file_id",
            "vector_store_id",
            "inputs",
            "outputs",
            "image_id",
            "commands",
            "timeout_ms",
            "max_output_length",
            "status",
            "actions",
            "screenshot",
            "pending_safety_checks",
            "acknowledged_safety_checks",
            "stdout",
            "stderr",
            "exit_code",
            "timed_out",
            "tool_name",
            "server_name",
            "output",
            "hosted",
            "function_call",
            "user_input_request",
            "approved",
            "id",
            "consent_link",
            "merge_mode",
            "additional_properties",
        )

        exclude = exclude or set()
        result: dict[str, Any] = {"type": self.type}

        for field in fields_to_capture:
            value = getattr(self, field, None)
            if field in exclude:
                continue
            if field == "exception" and value is not None and redact_exception:
                value = _SERIALIZED_EXCEPTION_MARKER
            if field == "informational_only" and (
                self.type not in ("function_call", "computer_tool_call") or not value
            ):
                continue
            if exclude_none and value is None:
                continue
            result[field] = _serialize_value(value, exclude_none, redact_exception=redact_exception)

        if "annotations" not in exclude and self.annotations is not None:
            result["annotations"] = [dict(annotation) for annotation in self.annotations]

        return result

    def __eq__(self, other: object) -> bool:
        """Check if two Content instances are equal by comparing their dict representations."""
        if not isinstance(other, Content):
            return False
        return self._to_dict(exclude_none=False, redact_exception=False) == other._to_dict(
            exclude_none=False,
            redact_exception=False,
        )

    def __str__(self) -> str:
        """Return a string representation of the Content."""
        if self.type == "error":
            if self.error_code:
                return f"Error {self.error_code}: {self.message or ''}"
            return self.message or "Unknown error"
        if self.type == "text":
            return self.text or ""
        return f"Content(type={self.type})"

    @classmethod
    def from_dict(cls: type[ContentT], data: Mapping[str, Any]) -> ContentT:
        """Create a Content instance from a mapping."""
        if not (content_type := data.get("type")):
            raise ValueError("Content mapping requires 'type'")
        remaining = dict(data)
        remaining.pop("type", None)
        annotations = remaining.pop("annotations", None)
        additional_properties = remaining.pop("additional_properties", None)
        raw_representation = remaining.pop("raw_representation", None)
        if content_type == "function_call" and "hosted" in remaining and remaining["hosted"] is None:
            raise ValueError("Function-call hosted must be true or false.")

        # Special handling for DataContent with data and media_type
        if content_type == "data" and "data" in remaining and "media_type" in remaining:
            # Use from_data() to properly create the DataContent with URI. The three
            # fields popped above are passed on explicitly: this branch returns before
            # the constructor below, so leaving them out dropped on a data content what
            # every other content type keeps.
            return cls.from_data(
                remaining["data"],
                remaining["media_type"],
                name=remaining.get("name"),
                file_id=remaining.get("file_id"),
                annotations=annotations,
                additional_properties=additional_properties,
                raw_representation=raw_representation,
            )

        # Handle nested Content objects (e.g., function_call in function_approval_request)
        if (function_call := remaining.get("function_call")) and isinstance(function_call, dict):
            remaining["function_call"] = cls.from_dict(function_call)  # type: ignore[reportUnknownArgumentType]
        if (screenshot := remaining.get("screenshot")) and isinstance(screenshot, dict):
            remaining["screenshot"] = cls.from_dict(screenshot)  # type: ignore[reportUnknownArgumentType]

        if content_type == "function_approval_response" and type(remaining.get("approved")) is not bool:
            remaining["approved"] = False

        # Handle list of Content objects (e.g., inputs in code_interpreter_tool_call)
        if (input_items := remaining.get("inputs")) and isinstance(input_items, list):
            remaining["inputs"] = [cls.from_dict(item) if isinstance(item, dict) else item for item in input_items]  # type: ignore[reportUnknownVariableType]
        if (output_items := remaining.get("outputs")) and isinstance(output_items, list):
            remaining["outputs"] = [cls.from_dict(item) if isinstance(item, dict) else item for item in output_items]  # type: ignore[reportUnknownVariableType]
        if (content_items := remaining.get("items")) and isinstance(content_items, list):
            remaining["items"] = [cls.from_dict(item) if isinstance(item, dict) else item for item in content_items]  # type: ignore[reportUnknownVariableType]
        # A single nested Content (e.g., outputs in image_generation_tool_result) and Content items in a tool output
        # (e.g., output in mcp_server_tool_result). These fields can also hold plain values such as tool JSON.
        # A list in outputs was converted above and passes through unchanged.
        if (single_output := remaining.get("outputs")) is not None:
            remaining["outputs"] = cls._from_serialized_value(single_output)
        if (tool_output := remaining.get("output")) and isinstance(tool_output, list):
            remaining["output"] = [cls._from_serialized_value(item) for item in cast(list[Any], tool_output)]
        elif isinstance(tool_output, dict):
            remaining["output"] = cls._from_serialized_value(tool_output)

        return cls(
            type=content_type,
            annotations=annotations,
            additional_properties=additional_properties,
            raw_representation=raw_representation,
            **remaining,
        )

    @classmethod
    def _from_serialized_value(cls: type[ContentT], value: Any) -> Any:
        """Rebuild a Content from its serialized mapping, or return the value unchanged.

        A mapping is rebuilt only when it has a known content type and the rebuilt Content serializes back to the
        same mapping, with or without ``None`` values. Any other value, such as tool JSON that only shares a
        content type name, is kept as it is. A mapping identical to a serialized Content (including its
        ``additional_properties``) cannot be told apart from one and is rebuilt.
        """
        if not isinstance(value, dict):
            return value
        mapping = cast(dict[str, Any], value)
        content_type = mapping.get("type")
        if not isinstance(content_type, str) or content_type not in _CONTENT_TYPES:
            return mapping
        try:
            content = cls.from_dict(mapping)
            if content.to_dict() == mapping or content.to_dict(exclude_none=False) == mapping:
                return content
        except Exception:
            # The mapping is not a serialized Content (for example tool JSON with other fields), so keep it.
            return mapping
        return mapping

    def __add__(self, other: Content) -> Content:
        """Concatenate or merge two Content instances."""
        if not isinstance(other, Content):
            raise TypeError(f"Incompatible type: Cannot add Content with {type(other).__name__}")

        if self.type != other.type:
            raise TypeError(f"Cannot add Content of type '{self.type}' with type '{other.type}'")

        if self.type == "text":
            return self._add_text_content(other)
        if self.type == "text_reasoning":
            return self._add_text_reasoning_content(other)
        if self.type == "function_call":
            return self._add_function_call_content(other)
        if self.type == "usage":
            return self._add_usage_content(other)
        if self.type in ("code_interpreter_tool_call", "code_interpreter_tool_result"):
            merged = deepcopy(self)
            _merge_code_interpreter_content(merged, other)
            return merged
        raise ContentError(f"Addition not supported for content type: {self.type}")

    def _add_text_content(self, other: Content) -> Content:
        """Add two TextContent instances, adjusting right-side local citation coordinates.

        Direct addition concatenates independent contents, so spans within the right text
        move by the left text length when they use content coordinates. Streaming producers
        can already provide accumulated coordinates, so ``_merge_content_run`` intentionally
        does not apply this adjustment.
        """
        right_annotations = other.annotations
        if other.merge_mode != "replace" and right_annotations is not None and self.text and other.text:
            right_annotations = _offset_content_annotations(right_annotations, len(self.text), len(other.text))

        return Content(
            "text",
            text=other.text if other.merge_mode == "replace" else self.text + other.text,  # type: ignore[attr-defined, operator]
            merge_mode=other.merge_mode,
            annotations=_combine_annotations(self.annotations, right_annotations),
            additional_properties=_combine_additional_props(self.additional_properties, other.additional_properties),
            raw_representation=_combine_raw_representations(self.raw_representation, other.raw_representation),
        )

    def _add_text_reasoning_content(self, other: Content) -> Content:
        """Add two TextReasoningContent instances.

        Keep the mismatch checks and merge rules here in sync with
        ``_coalesce_text_content`` / ``_merge_content_run``, which fold a run of
        chunks in one pass without calling ``__add__``.
        """
        # Ensure we do not silently merge contents with conflicting ids
        if self.id and other.id and self.id != other.id:
            raise AdditionItemMismatch(
                f"Cannot add text_reasoning content with different ids: {self.id!r} != {other.id!r}"
            )
        combined_id = self.id or other.id

        # Concatenate text, handling None values.
        # Preserve empty string "" as distinct from None. Anthropic can emit a thinking
        # block with thinking="" followed by a signature_delta; collapsing "" to None
        # makes a real empty signed thinking block look like an orphan signature and
        # gets dropped on replay (see microsoft/agent-framework#8168).
        self_text = self.text or ""
        other_text = other.text or ""
        if (
            self_text
            and other_text
            and _has_reasoning_text_marker(self.additional_properties)
            != _has_reasoning_text_marker(other.additional_properties)
        ):
            raise AdditionItemMismatch("Cannot merge reasoning text with a reasoning summary")
        if other.merge_mode == "replace":
            combined_text = other.text
        elif self.text is None and other.text is None:
            combined_text = None
        else:
            combined_text = self_text + other_text

        # Handle protected_data replacement
        protected_data = (
            other.protected_data
            if other.merge_mode == "replace" or other.protected_data is not None
            else self.protected_data
        )

        return Content(
            "text_reasoning",
            id=combined_id,
            text=combined_text,
            protected_data=protected_data,
            status=other.status if other.status is not None else self.status,
            merge_mode=other.merge_mode,
            annotations=_combine_annotations(self.annotations, other.annotations),
            additional_properties=_combine_additional_props(self.additional_properties, other.additional_properties),
            raw_representation=_combine_raw_representations(self.raw_representation, other.raw_representation),
        )

    def _add_function_call_content(self, other: Content) -> Content:
        """Add two FunctionCallContent instances."""
        if self.id and other.id and self.id != other.id:
            raise AdditionItemMismatch("Cannot merge function calls with different ids")
        other_call_id = getattr(other, "call_id", None)
        self_call_id = getattr(self, "call_id", None)
        if self_call_id and other_call_id and self_call_id != other_call_id:
            raise ContentError("Cannot add function calls with different call_ids")

        self_arguments = getattr(self, "arguments", None)
        other_arguments = getattr(other, "arguments", None)

        if other.merge_mode == "replace":
            arguments = other_arguments
        elif not self_arguments:
            arguments: str | Mapping[str, Any] | None = other_arguments
        elif not other_arguments:
            arguments = self_arguments
        elif isinstance(self_arguments, str) and isinstance(other_arguments, str):
            arguments = self_arguments + other_arguments
        elif isinstance(self_arguments, dict) and isinstance(other_arguments, dict):
            arguments = {**self_arguments, **other_arguments}
        else:
            raise TypeError("Incompatible argument types")

        self_server_name = getattr(self, "server_name", None)
        other_server_name = getattr(other, "server_name", None)
        if self_server_name and other_server_name and self_server_name != other_server_name:
            raise AdditionItemMismatch("Cannot merge function calls from different servers")

        self_name = getattr(self, "name", None)
        other_name = getattr(other, "name", None)
        return Content(
            "function_call",
            call_id=self_call_id or other_call_id,
            name=other_name if other.merge_mode == "replace" else self_name or other_name,
            arguments=arguments,
            id=self.id or other.id,
            hosted=bool(self.hosted or other.hosted),
            server_name=self_server_name or other_server_name,
            status=other.status if other.status is not None else self.status,
            merge_mode=other.merge_mode,
            user_input_request=self.user_input_request or other.user_input_request,
            exception=other.exception if other.exception is not None else self.exception,
            informational_only=getattr(self, "informational_only", False)
            or getattr(other, "informational_only", False),
            annotations=_combine_annotations(self.annotations, other.annotations),
            additional_properties=_combine_additional_props(self.additional_properties, other.additional_properties),
            raw_representation=_combine_raw_representations(self.raw_representation, other.raw_representation),
        )

    def _add_usage_content(self, other: Content) -> Content:
        """Add two UsageContent instances by combining their usage details."""
        return Content(
            "usage",
            usage_details=(
                deepcopy(other.usage_details)
                if other.merge_mode == "replace"
                else add_usage_details(self.usage_details, other.usage_details)
            ),
            merge_mode=other.merge_mode,
            annotations=_combine_annotations(self.annotations, other.annotations),
            additional_properties=_combine_additional_props(self.additional_properties, other.additional_properties),
            raw_representation=_combine_raw_representations(self.raw_representation, other.raw_representation),
        )

    def has_top_level_media_type(self, top_level_media_type: Literal["application", "audio", "image", "text"]) -> bool:
        """Check if content has a specific top-level media type.

        Works with data, uri, and hosted_file content types.

        Args:
            top_level_media_type: The top-level media type to check for.

        Returns:
            True if the content's media type matches the specified top-level type.

        Raises:
            ContentError: If the content type doesn't support media types.

        Examples:
            .. code-block:: python

                from agent_framework import Content

                image = Content.from_uri(uri="data:image/png;base64,abc123", media_type="image/png")
                print(image.has_top_level_media_type("image"))  # True
                print(image.has_top_level_media_type("audio"))  # False
        """
        if self.media_type is None:
            raise ContentError("no media_type found")

        slash_index = self.media_type.find("/")
        span = self.media_type[:slash_index] if slash_index >= 0 else self.media_type
        span = span.strip()
        return span.lower() == top_level_media_type.lower()

    def parse_arguments(self) -> dict[str, Any | None] | None:
        """Parse arguments from function_call, mcp_server_tool_call, or search_tool_call content.

        If arguments cannot be parsed as JSON or the result is not a dict,
        they are returned as a dictionary with a single key "raw".

        Returns:
            Parsed arguments as a dictionary, or None if no arguments.

        Raises:
            ContentError: If the content type doesn't support arguments.

        Examples:
            .. code-block:: python

                from agent_framework import Content

                func_call = Content.from_function_call(
                    call_id="call_123",
                    name="send_email",
                    arguments='{"to": "user@example.com"}',
                )
                args = func_call.parse_arguments()
                print(args)  # {"to": "user@example.com"}
        """
        if self.arguments is None:
            return None

        if not self.arguments:
            return {}

        if isinstance(self.arguments, str):
            # If arguments are a string, try to parse it as JSON
            try:
                loaded = json.loads(self.arguments)
                if isinstance(loaded, dict):
                    return loaded  # type: ignore[return-value]
                return {"raw": loaded}
            except (json.JSONDecodeError, TypeError):
                return {"raw": self.arguments}
        return self.arguments  # type: ignore[return-value]


def _with_unreported_counts(usage: UsageDetails, unmeasured: set[str]) -> UsageDetails:
    """Return ``usage`` with the never-reported counts in ``unmeasured`` restored to ``None``."""
    if not unmeasured.intersection(usage):
        return usage
    return cast(UsageDetails, {key: None if key in unmeasured else value for key, value in usage.items()})


def _add_usage_with_provenance(
    previous: UsageDetails | None,
    unmeasured: set[str],
    incoming: UsageDetails | None,
) -> UsageDetails:
    """Add usage like ``add_usage_details`` and update which counts were never reported.

    ``add_usage_details`` turns unreported (``None``) counts into zero. ``unmeasured`` keeps keys
    whose combined value is incomplete because at least one addend explicitly reported ``None``, so
    metering can fall back to input and output counts rather than treating a partial total as complete.
    """
    previous_usage = previous or UsageDetails()
    incoming_usage = incoming or UsageDetails()
    combined = add_usage_details(previous_usage, incoming_usage)
    unmeasured.intersection_update(combined)
    for key in combined:
        if key in unmeasured or (
            (key in previous_usage and previous_usage.get(key) is None)
            or (key in incoming_usage and incoming_usage.get(key) is None)
        ):
            unmeasured.add(key)
        else:
            unmeasured.discard(key)
    return combined


def _combine_additional_props(
    self_additional_properties: dict[str, Any], other_additional_properties: dict[str, Any]
) -> dict[str, Any]:
    """Combine additional properties for addition operations."""
    return merge_additional_properties(
        self_additional_properties,
        other_additional_properties,
        incoming_wins=False,
    )


def _combine_raw_representations(
    self_repr: Any,
    other_repr: Any,
) -> Any:
    """Combine raw representations for addition operations."""
    if self_repr is None:
        return other_repr
    if other_repr is None:
        return self_repr
    self_list = self_repr if isinstance(self_repr, list) else [self_repr]  # type: ignore[reportUnknownVariableType]
    other_list = other_repr if isinstance(other_repr, list) else [other_repr]  # type: ignore[reportUnknownVariableType]
    return self_list + other_list  # type: ignore[reportUnknownVariableType]


def _combine_annotations(
    self_annotations: Sequence[Annotation] | None,
    other_annotations: Sequence[Annotation] | None,
) -> Sequence[Annotation] | None:
    """Combine annotations for addition operations."""
    if self_annotations is None:
        return other_annotations
    if other_annotations is None:
        return self_annotations
    return [*self_annotations, *other_annotations]


def _offset_content_annotations(
    annotations: Sequence[Annotation],
    offset: int,
    text_length: int,
) -> Sequence[Annotation]:
    """Shift local spans within the right operand without mutating its annotations."""
    shifted_annotations: list[Annotation] = []
    for annotation in annotations:
        if annotation.get("annotated_regions_coordinate_space", "content") != "content":
            shifted_annotations.append(annotation)
            continue

        shifted_annotation = dict(annotation)
        regions = shifted_annotation.get("annotated_regions")
        if isinstance(regions, Sequence) and not isinstance(regions, (str, bytes, bytearray)):
            region_values = cast(Sequence[Any], regions)
            shifted_regions: list[Any] = list(region_values)
            regions_shifted = False
            for index, raw_region in enumerate(region_values):
                if not isinstance(raw_region, Mapping):
                    continue
                region = cast(Mapping[str, Any], raw_region)
                if region.get("type") != "text_span":
                    continue
                start_index = region.get("start_index")
                end_index = region.get("end_index")
                if type(start_index) is int and type(end_index) is int and 0 <= start_index <= end_index <= text_length:
                    shifted_regions[index] = {
                        **region,
                        "start_index": start_index + offset,
                        "end_index": end_index + offset,
                    }
                    regions_shifted = True
            if regions_shifted:
                shifted_annotation["annotated_regions"] = shifted_regions
        shifted_annotations.append(cast(Annotation, shifted_annotation))
    return shifted_annotations


# endregion


# region Chat Response constants

RoleLiteral = Literal["system", "user", "assistant", "tool"]
"""Literal type for known role values. Accepts any string for extensibility."""

Role = NewType("Role", str)
"""Type for chat message roles. Use string values directly (e.g., "user", "assistant").

Known values: "system", "user", "assistant", "tool"

Examples:
    .. code-block:: python

        from agent_framework import Message

        # Use string values directly
        user_msg = Message("user", ["Hello"])
        assistant_msg = Message("assistant", ["Hi there!"])

        # Custom roles are also supported
        custom_msg = Message("custom", ["Custom role message"])

        # Compare roles directly as strings
        if user_msg.role == "user":
            print("This is a user message")
"""

FinishReasonLiteral = Literal["stop", "length", "tool_calls", "content_filter"]
"""Literal type for known finish reason values. Accepts any string for extensibility."""

FinishReason = NewType("FinishReason", str)
"""Type for chat response finish reasons. Use string values directly.

Known values:
    - "stop": Normal completion
    - "length": Max tokens reached
    - "tool_calls": Tool calls triggered
    - "content_filter": Content filter triggered

Examples:
    .. code-block:: python

        from agent_framework import ChatResponse

        response = ChatResponse(messages=[...], finish_reason="stop")

        # Check finish reason directly as string
        if response.finish_reason == "stop":
            print("Response completed normally")
        elif response.finish_reason == "tool_calls":
            print("Tool calls need to be processed")
"""


# region Message


class Message(SerializationMixin):
    """Represents a chat message.

    Attributes:
        role: The role of the author of the message.
        contents: The chat message content items.
        author_name: The name of the author of the message.
        message_id: The ID of the chat message.
        additional_properties: Any additional properties associated with the chat message.
            Additional properties are used within Agent Framework, they are not sent to services.
        raw_representation: The raw representation of the chat message from an underlying implementation.

    Examples:
        .. code-block:: python

            from agent_framework import Message, Content

            # Create a message with text content
            user_msg = Message("user", ["What's the weather?"])
            print(user_msg.text)  # "What's the weather?"

            # Create a system message
            system_msg = Message("system", ["You are a helpful assistant."])

            # Create a message with mixed content types
            assistant_msg = Message(
                "assistant",
                ["The weather is sunny!", Content.from_uri("https://example.com/image.png", media_type="image/png")],
            )
            print(assistant_msg.text)  # "The weather is sunny!"

            # Serialization - to_dict and from_dict
            msg_dict = user_msg.to_dict()
            # {'type': 'chat_message', 'role': 'user',
            #  'contents': [{'type': 'text', 'text': "What's the weather?"}], 'additional_properties': {}}
            restored_msg = Message.from_dict(msg_dict)
            print(restored_msg.text)  # "What's the weather?"

            # Serialization - to_json and from_json
            msg_json = user_msg.to_json()
            # '{"type": "chat_message", "role": "user", "contents": [...], ...}'
            restored_from_json = Message.from_json(msg_json)
            print(restored_from_json.role)  # "user"

    """

    DEFAULT_EXCLUDE: ClassVar[set[str]] = {"raw_representation"}

    def __init__(
        self,
        role: RoleLiteral | str,
        contents: Sequence[Content | str | Mapping[str, Any]] | None = None,
        *,
        author_name: str | None = None,
        message_id: str | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        raw_representation: Any | None = None,
    ) -> None:
        """Initialize Message.

        Args:
            role: The role of the author of the message (e.g., "user", "assistant", "system", "tool").
            contents: A sequence of content items. Can be Content objects, strings (auto-converted
                to TextContent), or dicts (parsed via Content.from_dict). A single string is
                treated as one text item. Defaults to empty list.

        Keyword Args:
            author_name: Optional name of the author of the message.
            message_id: Optional ID of the chat message.
            additional_properties: Optional additional properties associated with the chat message.
                Additional properties are used within Agent Framework, they are not sent to services.
            raw_representation: Optional raw representation of the chat message.
        """
        parsed_contents = [] if contents is None else _parse_content_list(contents)

        self.role: str = role
        self.contents = parsed_contents
        self.author_name = author_name
        self.message_id = message_id
        self.additional_properties = _copy_additional_properties(
            _restore_compaction_annotation_in_additional_properties(additional_properties)
        )
        self.raw_representation = raw_representation

    def __copy__(self) -> Message:
        """Shallow-copy all runtime fields without scanning for slots on plain messages."""
        # Message stores all fields in __dict__, but subclasses can add slots that the mixin must copy.
        # Keep provider objects by reference; callers detach the mutable containers they modify.
        if type(self) is not Message:
            return cast(Message, super().__copy__())
        result = Message.__new__(Message)
        result.__dict__ = self.__dict__.copy()
        return result

    @property
    def text(self) -> str:
        """Returns the text content of the message.

        Remarks:
            This property concatenates the text of all TextContent objects in Content.
        """
        return " ".join(content.text for content in self.contents if content.type == "text")  # type: ignore[misc]


AgentRunInputs = str | Content | Message | Sequence[str | Content | Message]


def normalize_messages(
    messages: AgentRunInputs | None = None,
) -> list[Message]:
    """Normalize message inputs to a list of Message objects.

    Args:
        messages: The input messages in various supported formats. Can be:
            - None (returns empty list)
            - A string (converted to a user message)
            - A Content object (wrapped in a user Message)
            - A Message object
            - A sequence containing any mix of the above

    Returns:
        A list of Message objects.
    """
    if messages is None:
        return []

    if isinstance(messages, str):
        return [Message("user", [messages])]

    if isinstance(messages, Content):
        return [Message("user", [messages])]

    if isinstance(messages, Message):
        return [messages]

    result: list[Message] = []
    for msg in messages:
        if isinstance(msg, (str, Content)):
            result.append(Message("user", [msg]))
        else:
            result.append(msg)
    return result


def prepend_instructions_to_messages(
    messages: list[Message],
    instructions: str | Sequence[str] | None,
    role: RoleLiteral | str = "system",
) -> list[Message]:
    """Prepend instructions to a list of messages with a specified role.

    This is a helper method for chat clients that need to add instructions
    from options as messages. Different providers support different roles for
    instructions (e.g., OpenAI uses "system", some providers might use "user").

    Args:
        messages: The existing list of Message objects.
        instructions: The instructions to prepend. Can be a single string or a sequence of strings.
        role: The role to use for the instruction messages. Defaults to "system".

    Returns:
        A new list with instruction messages prepended.

    Examples:
        .. code-block:: python

            from agent_framework import prepend_instructions_to_messages, Message

            messages = [Message("user", ["Hello"])]
            instructions = "You are a helpful assistant"

            # Prepend as system message (default)
            messages_with_instructions = prepend_instructions_to_messages(messages, instructions)

            # Or use a different role
            messages_with_user_instructions = prepend_instructions_to_messages(messages, instructions, role="user")
    """
    if instructions is None:
        return messages

    if isinstance(instructions, str):
        instructions = [instructions]

    # An empty instruction list (or all-empty strings) adds nothing; without
    # this a caller that passes an unset options default of "" gets a
    # contentless system message injected ahead of the real conversation.
    instructions = [part for part in instructions if part.strip()]
    if not instructions:
        return messages

    # Skip instructions that are already present as the leading messages with the
    # same role and text.  This prevents duplicate system messages when
    # instructions are injected by multiple layers (e.g. Agent + chat client).
    # Only a *prefix* of instructions can be deduplicated: once an instruction
    # does not match, any remaining instructions must keep their relative order.
    # Prepending the non-matching remainder in front of the matched messages
    # would invert the instruction order (e.g. ["First", "Second"] with a
    # leading "First" message becoming ["Second", "First", ...]), so the
    # remainder is inserted right after the matched prefix instead.
    matched_count = 0
    for idx, instr in enumerate(instructions):
        if idx < len(messages) and messages[idx].role == role and messages[idx].text == instr:
            matched_count += 1
        else:
            break

    if matched_count == len(instructions):
        return messages

    instruction_messages = [Message(role, [instr]) for instr in instructions[matched_count:]]
    return [*messages[:matched_count], *instruction_messages, *messages[matched_count:]]


# region ChatResponse


def _process_update(response: ChatResponse | AgentResponse, update: ChatResponseUpdate | AgentResponseUpdate) -> None:
    """Merge an update, creating a message only when it carries message-level data."""
    if (
        update.contents
        or update.role is not None
        or update.author_name is not None
        or update.message_id is not None
        or update.merge_mode == "replace"
    ):
        is_new_message = False
        if (
            not response.messages
            or (
                update.message_id
                and response.messages[-1].message_id
                and response.messages[-1].message_id != update.message_id
            )
            or (
                update.author_name
                and response.messages[-1].author_name
                and response.messages[-1].author_name != update.author_name
            )
            or (update.role and response.messages[-1].role != update.role)
        ):
            is_new_message = True

        if is_new_message:
            message = Message("assistant", [])
            response.messages.append(message)
        else:
            message = response.messages[-1]
        if update.merge_mode == "replace":
            message.contents.clear()
        # Incorporate the update's properties into the message.
        if update.author_name is not None:
            message.author_name = update.author_name
        if update.role is not None:
            message.role = update.role
        if update.message_id:
            message.message_id = update.message_id
        for content in update.contents:
            # Fast path: get type attribute (most content will have it)
            content_type = getattr(content, "type", None)
            # Slow path: only check for dict if type is None
            if content_type is None and isinstance(content, (dict, MutableMapping)):
                try:
                    content = Content.from_dict(content)
                    content_type = content.type
                except ContentError as exc:
                    logger.warning(f"Skipping unknown content type or invalid content: {exc}")
                    continue
            match content_type:
                case "function_call":
                    _merge_function_call_content(message, content)
                case "usage":
                    if content.merge_mode == "replace":
                        response.usage_details = deepcopy(content.usage_details)
                        response._unmeasured_usage_counts.clear()  # pyright: ignore[reportPrivateUsage]
                    else:
                        # Keep metering provenance without changing the public usage totals.
                        response.usage_details = _add_usage_with_provenance(
                            response.usage_details,
                            response._unmeasured_usage_counts,  # pyright: ignore[reportPrivateUsage]
                            content.usage_details,
                        )
                case _:
                    message.contents.append(content)
    # Incorporate the update's properties into the response.
    if update.response_id:
        response.response_id = update.response_id
    if update.created_at is not None:
        response.created_at = update.created_at
    if update.model is not None:
        response.model = update.model
    if update.additional_properties is not None:
        response.additional_properties = merge_additional_properties(
            response.additional_properties,
            update.additional_properties,
            incoming_wins=True,
        )
    if response.raw_representation is None:
        response.raw_representation = []
    if not isinstance(response.raw_representation, list):
        response.raw_representation = [response.raw_representation]
    raw_representation_value = cast(Any, getattr(response, "raw_representation", None))
    raw_representation_list = cast(list[Any], raw_representation_value)
    raw_representation_list.append(update.raw_representation)
    if isinstance(response, ChatResponse) and isinstance(update, ChatResponseUpdate):
        if update.conversation_id is not None:
            response.conversation_id = update.conversation_id
        if update.finish_reason is not None:
            response.finish_reason = update.finish_reason
    if isinstance(response, AgentResponse) and isinstance(update, AgentResponseUpdate) and update.agent_id is not None:
        response.agent_id = update.agent_id
    if (
        isinstance(response, AgentResponse)
        and isinstance(update, AgentResponseUpdate)
        and update.finish_reason is not None
    ):
        response.finish_reason = update.finish_reason
    operation_state = _get_operation_state(update)
    _copy_operation_state(update, response)
    if operation_state == "terminal":
        response.continuation_token = None
    elif operation_state == "in_progress":
        if update.continuation_token is not None:
            response.continuation_token = update.continuation_token
    else:
        response.continuation_token = update.continuation_token


def _get_operation_state(
    value: ChatResponse[Any] | ChatResponseUpdate | AgentResponse[Any] | AgentResponseUpdate,
) -> _OperationState | None:
    """Get framework-internal resumable-operation state."""
    return value._operation_state  # pyright: ignore[reportPrivateUsage]


def _set_operation_state(
    value: ChatResponse[Any] | ChatResponseUpdate | AgentResponse[Any] | AgentResponseUpdate,
    state: _OperationState | None,
) -> None:
    """Set framework-internal resumable-operation state."""
    value._operation_state = state  # pyright: ignore[reportPrivateUsage]


def _serialize_operation_state(
    value: ChatResponseUpdate | AgentResponseUpdate,
    data: dict[str, Any],
    exclude: set[str] | None,
) -> dict[str, Any]:
    """Add explicitly set operation state to an update's serialized representation."""
    if (not exclude or _OPERATION_STATE_SERIALIZATION_KEY not in exclude) and (
        operation_state := _get_operation_state(value)
    ):
        data[_OPERATION_STATE_SERIALIZATION_KEY] = operation_state
    return data


def _deserialize_operation_state(value: MutableMapping[str, Any]) -> tuple[dict[str, Any], _OperationState | None]:
    """Remove and validate operation state from an update's serialized representation."""
    data = dict(value)
    operation_state = data.pop(_OPERATION_STATE_SERIALIZATION_KEY, None)
    if operation_state not in (None, "in_progress", "terminal"):
        raise ValueError(f"Invalid operation state: {operation_state!r}")
    return data, operation_state


def _copy_operation_state(
    source: ChatResponse[Any] | ChatResponseUpdate | AgentResponse[Any] | AgentResponseUpdate,
    target: ChatResponse[Any] | ChatResponseUpdate | AgentResponse[Any] | AgentResponseUpdate,
) -> None:
    """Copy framework-internal resumable-operation state."""
    _set_operation_state(target, _get_operation_state(source))


def _apply_response_tail_to_update(
    response: ChatResponse[Any] | AgentResponse[Any],
    update: ChatResponseUpdate | AgentResponseUpdate,
) -> None:
    """Carry the response-level fields that belong on the final update of a stream.

    ``finish_reason``, ``continuation_token``, ``additional_properties`` and usage are properties
    of the response as a whole rather than of any single message, so they ride on the last update.
    This mirrors how :func:`_process_update` reads them back.
    """
    update.finish_reason = response.finish_reason
    update.continuation_token = response.continuation_token
    _copy_operation_state(response, update)
    if response.additional_properties:
        update.additional_properties = merge_additional_properties(
            update.additional_properties,
            response.additional_properties,
            incoming_wins=True,
        )
    if response.usage_details is not None:
        update.contents.append(Content.from_usage(response.usage_details))


def _merge_function_call_content(message: Message, content: Content) -> None:
    """Merge a streamed function_call chunk into the in-progress call it belongs to.

    Providers can stream multiple tool calls in parallel, so the next function_call
    chunk is not necessarily a continuation of the most recently appended one; a chunk
    with a call_id is matched against existing contents by that id first. Chunks with
    no call_id (continuation deltas some providers only stamp on the first chunk) fall
    back to merging with the trailing function_call item, preserving prior behavior.
    """
    call_id = getattr(content, "call_id", None)
    content_id = getattr(content, "id", None)
    if call_id:
        for index in range(len(message.contents) - 1, -1, -1):
            existing = message.contents[index]
            if existing.type != "function_call" or getattr(existing, "call_id", None) != call_id:
                continue
            if existing.id is not None and content_id is None:
                # existing already has a stable occurrence id from its client (e.g. the
                # Chat Completions client stamps one on every chunk); an untagged chunk
                # that merely happens to share its call_id isn't proof it's a continuation
                # of that specific occurrence - a provider could reuse a call_id for a
                # later, unrelated call. Keep scanning rather than merge on a hunch.
                continue
            try:
                message.contents[index] = existing + content
            except (AdditionItemMismatch, ContentError):
                break
            return
        # A tagged chunk that matches no in-progress call is a new call, not a
        # continuation - an untagged trailing item would silently absorb it otherwise.
        message.contents.append(content)
        return
    if message.contents and message.contents[-1].type == "function_call":
        try:
            message.contents[-1] += content
            return
        except (AdditionItemMismatch, ContentError):
            pass
    message.contents.append(content)


def _merge_content_run(run: list[Content], type_str: Literal["text", "text_reasoning"]) -> Content:
    """Fold a collected run of same-type contents in one pass.

    The earliest chunk wins per additional-property key, annotations concatenate
    in order, and raw representations flatten into one list (left untouched when
    a single chunk carries the only value). For text content, streamed span
    annotations already use coordinates in the accumulated text, so this fold
    does not shift them as direct ``Content.__add__`` does for independent
    operands. The run head's own raw representation is dropped, matching the old
    path whose initial ``deepcopy`` discards it (``_SHALLOW_COPY_FIELDS``). The
    head's nested values are deep-copied for the same reason, so mutating the
    source head after the fold cannot leak into the aggregate.
    """
    head = run[0]
    merged_props: dict[str, Any] = deepcopy(head.additional_properties)
    for content in run[1:]:
        for key, value in content.additional_properties.items():
            current = merged_props.get(key)
            if isinstance(current, dict) and isinstance(value, Mapping):
                current_mapping = cast("dict[str, Any]", current)
                for nested_key, nested_value in cast("Mapping[str, Any]", value).items():
                    current_mapping.setdefault(nested_key, nested_value)
            elif key not in merged_props:
                merged_props[key] = dict(cast("Mapping[str, Any]", value)) if isinstance(value, Mapping) else value
    annotation_seqs = [
        deepcopy(c.annotations) if c is head else c.annotations for c in run if c.annotations is not None
    ]
    annotations = [a for seq in annotation_seqs for a in seq] if annotation_seqs else None
    non_null_raws = [c.raw_representation for c in run[1:] if c.raw_representation is not None]
    raw_representation: Any
    if not non_null_raws:
        raw_representation = None
    elif len(non_null_raws) == 1:
        raw_representation = non_null_raws[0]
    else:
        raw_representation = []
        for raw in non_null_raws:
            raw_representation.extend(raw if isinstance(raw, list) else [raw])
    if type_str == "text":
        text = ""
        for content in run:
            text = (content.text or "") if content.merge_mode == "replace" else text + (content.text or "")
        return Content(
            "text",
            text=text,
            merge_mode=run[-1].merge_mode,
            annotations=annotations,
            additional_properties=merged_props,
            raw_representation=raw_representation,
        )
    text: str | None = None
    protected_data: str | None = None
    for content in run:
        if content.merge_mode == "replace":
            text = content.text
            protected_data = content.protected_data
            continue
        if content.text is not None:
            text = (text or "") + content.text
        if content.protected_data is not None:
            protected_data = content.protected_data
    return Content(
        "text_reasoning",
        id=next((c.id for c in run if c.id), run[-1].id),
        text=text,
        protected_data=protected_data,
        status=next((c.status for c in reversed(run) if c.status is not None), None),
        merge_mode=run[-1].merge_mode,
        annotations=annotations,
        additional_properties=merged_props,
        raw_representation=raw_representation,
    )


def _coalesce_text_content(contents: list[Content], type_str: Literal["text", "text_reasoning"]) -> None:
    """Take any subsequence Text or TextReasoningContent items and coalesce them into a single item.

    Mergeable runs are collected and folded in a single pass, so aggregating n
    chunks costs O(n) instead of the O(n^2) of repeated ``+=``.
    """
    if not contents:
        return
    coalesced_contents: list[Content | list[Content]] = []
    part_runs: dict[str, list[Content]] = {}
    last_reasoning_part: dict[str, list[Content]] = {}
    run: list[Content] = []
    run_id: str | None = None
    run_has_text = False
    run_has_reasoning_text = False

    def flush() -> None:
        nonlocal run, run_id, run_has_text, run_has_reasoning_text
        if run:
            coalesced_contents.append(run)
            run = []
        run_id = None
        run_has_text = run_has_reasoning_text = False

    for content in contents:
        if content.type != type_str:
            flush()
            part_runs.clear()
            last_reasoning_part.clear()
            coalesced_contents.append(content)
            continue
        props = content.additional_properties
        part_id = get_namespaced_value(props, "core", "stream_part_id")
        if isinstance(part_id, str) and part_id:
            reasoning_id = content.id if type_str == "text_reasoning" else None
            marker_updates: list[Content] = []
            if reasoning_id and run_id == reasoning_id and not run_has_text:
                marker_updates, run = run, []
            flush()
            if part_id not in part_runs:
                part_runs[part_id] = marker_updates
                coalesced_contents.append(part_runs[part_id])
            else:
                part_runs[part_id].extend(marker_updates)
            part_runs[part_id].append(content)
            if reasoning_id:
                last_reasoning_part[reasoning_id] = part_runs[part_id]
        else:
            if (
                type_str == "text_reasoning"
                and content.id
                and not content.text
                and content.merge_mode != "replace"
                and (reasoning_part := last_reasoning_part.get(content.id)) is not None
            ):
                # Preserve the item-level marker on existing reasoning content, not as a blank part.
                reasoning_part.append(content)
                continue
            if run:
                if type_str == "text":
                    if _model_output_kind(run[0].additional_properties) != _model_output_kind(props):
                        flush()
                else:
                    other_id: str | None = getattr(content, "id", None)
                    if (run_id and other_id and run_id != other_id) or (
                        run_has_text
                        and getattr(content, "text", None)
                        and (run_has_reasoning_text != _has_reasoning_text_marker(props))
                    ):
                        flush()
            run.append(content)
            if type_str == "text_reasoning":
                run_id = run_id or getattr(content, "id", None)
                run_has_text = run_has_text or bool(getattr(content, "text", None))
                run_has_reasoning_text = run_has_reasoning_text or _has_reasoning_text_marker(props)
    flush()
    contents.clear()
    for entry in coalesced_contents:
        if isinstance(entry, Content):
            contents.append(entry)
        else:
            contents.append(deepcopy(entry[0]) if len(entry) == 1 else _merge_content_run(entry, type_str))


def _content_items_text(items: Any) -> str | None:
    """Return concatenated text when a content item list only contains text."""
    if not isinstance(items, list):
        return None
    text_parts: list[str] = []
    content_items = cast(list[object], items)
    for item in content_items:
        if not isinstance(item, Content) or item.type != "text":
            return None
        text_parts.append(item.text or "")
    return "".join(text_parts)


def _merge_content_item_lists(existing: Any, incoming: Any, *, replace: bool) -> Any:
    """Merge streamed nested content lists.

    Incremental values append. A content update with ``merge_mode="replace"``
    supplies an authoritative snapshot.
    """
    if replace:
        return deepcopy(incoming)
    if incoming is None:
        return existing
    if existing is None:
        return deepcopy(incoming)

    # Empty accumulation (e.g. initial outputs=[]) keeps the first real payload.
    if isinstance(existing, list) and len(cast(list[object], existing)) == 0:
        return deepcopy(incoming)

    existing_text = _content_items_text(existing)
    incoming_text = _content_items_text(incoming)
    if existing_text is not None and incoming_text is not None:
        text_items = [*cast(list[Content], existing), *cast(list[Content], incoming)]
        return [_merge_content_run(text_items, "text")]

    if isinstance(existing, list) and isinstance(incoming, list):
        existing_list = cast(list[object], existing)
        incoming_list = cast(list[object], incoming)
        return [*existing_list, *deepcopy(incoming_list)]
    return deepcopy(incoming)


def _merge_code_interpreter_content(existing: Content, incoming: Content) -> None:
    """Merge two code interpreter content items for the same logical call."""
    if existing.call_id and incoming.call_id and existing.call_id != incoming.call_id:
        raise AdditionItemMismatch("Cannot merge code interpreter content with different call_ids")
    replace = incoming.merge_mode == "replace"
    existing.call_id = existing.call_id or incoming.call_id
    existing.inputs = _merge_content_item_lists(existing.inputs, incoming.inputs, replace=replace)
    existing.outputs = _merge_content_item_lists(existing.outputs, incoming.outputs, replace=replace)
    existing.status = incoming.status if incoming.status is not None else existing.status
    existing.merge_mode = incoming.merge_mode
    existing.annotations = _combine_annotations(existing.annotations, incoming.annotations)
    existing.additional_properties = merge_additional_properties(
        existing.additional_properties,
        incoming.additional_properties,
        incoming_wins=True,
    )
    existing.raw_representation = _combine_raw_representations(existing.raw_representation, incoming.raw_representation)


def _code_interpreter_key(content: Content) -> tuple[str, str] | None:
    """Return the aggregation key for code interpreter call/result content."""
    if content.type not in {"code_interpreter_tool_call", "code_interpreter_tool_result"}:
        return None
    call_id = content.call_id or get_namespaced_value(
        content.additional_properties,
        "openai",
        "item_id",
        content.additional_properties.get("item_id"),
    )
    if not isinstance(call_id, str) or not call_id:
        return None
    return content.type, call_id


def _coalesce_code_interpreter_content(contents: list[Content]) -> None:
    """Coalesce streaming code interpreter chunks by call id."""
    if not contents:
        return

    coalesced_contents: list[Content] = []
    seen: dict[tuple[str, str], Content] = {}
    for content in contents:
        key = _code_interpreter_key(content)
        if key is None:
            coalesced_contents.append(content)
            continue

        existing = seen.get(key)
        if existing is None:
            copied = deepcopy(content)
            seen[key] = copied
            coalesced_contents.append(copied)
            continue

        _merge_code_interpreter_content(existing, content)

    contents.clear()
    contents.extend(coalesced_contents)


def _finalize_response(response: ChatResponse | AgentResponse) -> None:
    """Finalizes the response by performing any necessary post-processing."""
    for msg in response.messages:
        _coalesce_text_content(msg.contents, "text")
        _coalesce_text_content(msg.contents, "text_reasoning")
        _coalesce_code_interpreter_content(msg.contents)
    _coalesce_function_call_occurrences(response)
    for message in response.messages:
        for content in message.contents:
            _clear_merge_mode(content)


def _clear_merge_mode(content: Content) -> None:
    """Clear update-only merge state from finalized response content."""
    content.merge_mode = None
    for value in (content.items, content.inputs, content.outputs):
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for item in cast("Sequence[Any]", value):
                if isinstance(item, Content):
                    _clear_merge_mode(item)
    if isinstance(content.function_call, Content):
        _clear_merge_mode(content.function_call)
    if isinstance(content.screenshot, Content):
        _clear_merge_mode(content.screenshot)


def _coalesce_function_call_occurrences(response: ChatResponse | AgentResponse) -> None:
    """Merge streamed function-call fragments that share a stable occurrence id."""
    occurrences: dict[str, tuple[list[Content], int, Content]] = {}
    for message in response.messages:
        original_contents = message.contents
        coalesced_contents: list[Content] = []
        message.contents = coalesced_contents
        for content in original_contents:
            if content.type != "function_call" or content.id is None:
                coalesced_contents.append(content)
                continue
            existing = occurrences.get(content.id)
            if existing is None:
                coalesced_contents.append(content)
                occurrences[content.id] = (coalesced_contents, len(coalesced_contents) - 1, content)
                continue
            contents, index, accumulated = existing
            merged = accumulated + content
            contents[index] = merged
            occurrences[content.id] = (contents, index, merged)
    response.messages[:] = [message for message in response.messages if message.contents]


# region ContinuationToken


class ContinuationToken(TypedDict):
    """Opaque token for resuming long-running agent operations.

    A JSON-serializable dict used to poll for completion or resume a
    streaming response.  Presence on a response indicates the operation
    is still in progress; ``None`` means the operation is complete.

    Each provider subclasses this with its own fields; consumers should
    treat the token as opaque and simply pass it back to the same agent.

    Examples:
        .. code-block:: python

            import json

            # Persist token across restarts
            token_json = json.dumps(response.continuation_token)

            # Restore and resume
            token = json.loads(token_json)
            response = await agent.run(
                session=session,
                options={"continuation_token": token},
            )
    """


# endregion


def _validate_structured_json(model: Any, text: str) -> Any:
    """Validate JSON against ``model`` with alias validation enabled.

    Providers are asked for alias-keyed output (the model's JSON schema uses aliases), so aliases are
    always accepted, even for a model configured with ``validate_by_alias=False``. The model's own
    ``validate_by_name`` / ``populate_by_name`` setting is preserved. Overriding ``by_alias`` needs
    pydantic 2.11; earlier versions use the model's own settings.
    """
    from pydantic import VERSION

    if tuple(int(part) for part in VERSION.split(".")[:2]) >= (2, 11):
        return model.model_validate_json(text, by_alias=True)
    return model.model_validate_json(text)


def _parse_structured_response_value(text: str, response_format: Any | None) -> Any | None:
    if response_format is None:
        return None
    if not text:
        return None
    if isinstance(response_format, type):
        from pydantic import BaseModel

        if issubclass(response_format, BaseModel):
            return _validate_structured_json(response_format, text)
    if isinstance(response_format, Mapping):
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Response text is not valid JSON: {exc}") from exc
    logger.warning(
        "Unable to parse structured response value, use either a Pydantic model or a dict defining the schema, "
        "received response_format type: %s",
        type(response_format),  # type: ignore[reportUnknownArgumentType]
    )
    return None


def _last_non_empty_assistant_message_text(messages: Sequence[Message]) -> str:
    for message in reversed(messages):
        if message.role != "assistant":
            continue
        if any(
            content.type == "text" and _model_output_kind(content.additional_properties) == _MODEL_OUTPUT_REFUSAL
            for content in message.contents
        ):
            return ""
        text = "".join(
            (content.text or "")
            for content in message.contents
            if content.type == "text" and _model_output_kind(content.additional_properties) != _MODEL_OUTPUT_REFUSAL
        )
        if text.strip():
            return text
    return ""


class ChatResponse(SerializationMixin, Generic[ResponseModelT]):
    """Represents the response to a chat request.

    Attributes:
        messages: The list of chat messages in the response.
        response_id: The ID of the chat response.
        conversation_id: An identifier for the state of the conversation.
        model: The model used in the creation of the chat response.
        created_at: A timestamp for the chat response.
        finish_reason: The reason for the chat response.
        usage_details: The usage details for the chat response.
        structured_output: The structured output of the chat response, if applicable.
        additional_properties: Any additional properties associated with the chat response.
        raw_representation: The raw representation of the chat response from an underlying implementation.

    Note:
        The `author_name` attribute is available on the `Message` objects inside `messages`,
        not on the `ChatResponse` itself. Use `response.messages[0].author_name` to access
        the author name of individual messages.

    Examples:
        .. code-block:: python

            from agent_framework import ChatResponse, ChatResponseUpdate, Content, Message

            # Create a response with messages
            msg = Message("assistant", ["The weather is sunny."])
            response = ChatResponse(
                messages=[msg],
                finish_reason="stop",
                model="gpt-4",
            )
            print(response.text)  # "The weather is sunny."

            # Combine streaming updates
            updates = [
                ChatResponseUpdate(
                    contents=[Content.from_text("The weather is sunny.")],
                    role="assistant",
                    finish_reason="stop",
                    model="gpt-4",
                )
            ]
            response = ChatResponse.from_updates(updates)

            # Serialization - to_dict and from_dict
            response_dict = response.to_dict()
            # {'type': 'chat_response', 'messages': [...], 'model': 'gpt-4', 'finish_reason': 'stop'}
            restored_response = ChatResponse.from_dict(response_dict)
            print(restored_response.model)  # "gpt-4"

            # Serialization - to_json and from_json
            response_json = response.to_json()
            # '{"type": "chat_response", "messages": [...], "model": "gpt-4", ...}'
            restored_from_json = ChatResponse.from_json(response_json)
            print(restored_from_json.text)  # "The weather is sunny."
    """

    DEFAULT_EXCLUDE: ClassVar[set[str]] = {"raw_representation", "additional_properties"}
    _INTERNAL_CONVERSATION_ID_KEY: ClassVar[str] = "_agent_framework_internal_conversation_id"

    def __init__(
        self,
        *,
        messages: Message | Sequence[Message] | None = None,
        response_id: str | None = None,
        conversation_id: str | None = None,
        model: str | None = None,
        created_at: CreatedAtT | None = None,
        finish_reason: FinishReasonLiteral | FinishReason | None = None,
        usage_details: UsageDetails | None = None,
        value: ResponseModelT | None = None,
        response_format: StructuredResponseFormat = None,
        continuation_token: ContinuationToken | None = None,
        additional_properties: dict[str, Any] | None = None,
        raw_representation: Any | None = None,
    ) -> None:
        """Initializes a ChatResponse with the provided parameters.

        Keyword Args:
            messages: A single Message or sequence of Message objects to include in the response.
            response_id: Optional ID of the chat response.
            conversation_id: Optional identifier for the state of the conversation.
            model: Optional model used in the creation of the chat response.
            created_at: Optional timestamp for when the response was created.
            finish_reason: Optional reason for the chat response (e.g., "stop", "length", "tool_calls").
            usage_details: Optional usage details for the chat response.
            value: Optional value of the structured output.
            response_format: Optional response format for the chat response.
            continuation_token: Optional token for resuming a long-running background operation.
                When present, indicates the operation is still in progress.
            additional_properties: Optional additional properties associated with the chat response.
            raw_representation: Optional raw representation of the chat response from an underlying implementation.
        """
        if messages is None:
            self.messages: list[Message] = []
        elif isinstance(messages, Message):
            self.messages = [messages]
        else:
            # Handle both Message objects and dicts (for from_dict support)
            processed_messages: list[Message] = []
            for msg in messages:
                if isinstance(msg, Message):
                    processed_messages.append(msg)
                elif isinstance(msg, dict):
                    processed_messages.append(Message.from_dict(msg))
                else:
                    processed_messages.append(msg)
            self.messages = processed_messages
        self.response_id = response_id
        self.conversation_id = conversation_id
        self.model = model
        self.created_at = created_at
        self.finish_reason = finish_reason
        self.usage_details = usage_details
        self._value: ResponseModelT | None = value
        self._unmeasured_usage_counts: set[str] = set()
        self._response_format: StructuredResponseFormat = response_format
        self._value_parsed: bool = value is not None
        self.additional_properties = (
            _restore_compaction_annotation_in_additional_properties(additional_properties) or {}
        )
        self.continuation_token = continuation_token
        self._operation_state: _OperationState | None = None
        self.raw_representation: Any | list[Any] | None = raw_representation

    def mark_internal_conversation_id(self) -> None:
        """Mark the current conversation_id as internal control-flow state."""
        self.additional_properties[self._INTERNAL_CONVERSATION_ID_KEY] = True

    def clear_internal_conversation_id(self) -> None:
        """Remove the internal conversation-id marker."""
        self.additional_properties.pop(self._INTERNAL_CONVERSATION_ID_KEY, None)

    def has_internal_conversation_id(self) -> bool:
        """Return whether conversation_id is internal control-flow state."""
        return bool(self.additional_properties.get(self._INTERNAL_CONVERSATION_ID_KEY, False))

    @overload
    @classmethod
    def from_updates(
        cls: type[ChatResponse[Any]],
        updates: Sequence[ChatResponseUpdate],
        *,
        output_format_type: type[ResponseModelBoundT],
    ) -> ChatResponse[ResponseModelBoundT]: ...

    @overload
    @classmethod
    def from_updates(
        cls: type[ChatResponse[Any]],
        updates: Sequence[ChatResponseUpdate],
        *,
        output_format_type: Mapping[str, Any],
    ) -> ChatResponse[Any]: ...

    @overload
    @classmethod
    def from_updates(
        cls: type[ChatResponse[Any]],
        updates: Sequence[ChatResponseUpdate],
        *,
        output_format_type: None = None,
    ) -> ChatResponse[Any]: ...

    @classmethod
    def from_updates(
        cls: type[ChatResponseT],
        updates: Sequence[ChatResponseUpdate],
        *,
        output_format_type: StructuredResponseFormat = None,
    ) -> ChatResponseT:
        """Joins multiple updates into a single ChatResponse.

        Example:
            .. code-block:: python

                from agent_framework import ChatResponse, ChatResponseUpdate, Content

                # Create some response updates
                updates = [
                    ChatResponseUpdate(contents=[Content.from_text(text="Hello")], role="assistant"),
                    ChatResponseUpdate(contents=[Content.from_text(text=" How can I help you?")]),
                ]

                # Combine updates into a single ChatResponse
                response = ChatResponse.from_updates(updates)
                print(response.text)  # "Hello How can I help you?"

        Args:
            updates: A sequence of ChatResponseUpdate objects to combine.

        Keyword Args:
            output_format_type: Optional Pydantic model type or JSON schema mapping used to parse the
                final non-empty assistant message text into structured data.
        """
        msg = cls(messages=[], response_format=output_format_type)
        for update in updates:
            _process_update(msg, update)
        _finalize_response(msg)
        return msg

    @overload
    @classmethod
    async def from_update_generator(
        cls: type[ChatResponse[Any]],
        updates: AsyncIterable[ChatResponseUpdate],
        *,
        output_format_type: type[ResponseModelBoundT],
    ) -> ChatResponse[ResponseModelBoundT]: ...

    @overload
    @classmethod
    async def from_update_generator(
        cls: type[ChatResponse[Any]],
        updates: AsyncIterable[ChatResponseUpdate],
        *,
        output_format_type: Mapping[str, Any],
    ) -> ChatResponse[Any]: ...

    @overload
    @classmethod
    async def from_update_generator(
        cls: type[ChatResponse[Any]],
        updates: AsyncIterable[ChatResponseUpdate],
        *,
        output_format_type: None = None,
    ) -> ChatResponse[Any]: ...

    @classmethod
    async def from_update_generator(
        cls: type[ChatResponseT],
        updates: AsyncIterable[ChatResponseUpdate],
        *,
        output_format_type: StructuredResponseFormat = None,
    ) -> ChatResponseT:
        """Joins multiple updates into a single ChatResponse.

        Example:
            .. code-block:: python

                from agent_framework import ChatResponse, ChatResponseUpdate, Content


                async def updates():
                    yield ChatResponseUpdate(contents=[Content.from_text(text="Hello")], role="assistant")
                    yield ChatResponseUpdate(contents=[Content.from_text(text=" How can I help you?")])


                response = await ChatResponse.from_update_generator(updates())
                print(response.text)  # "Hello How can I help you?"

        Args:
            updates: An async iterable of ChatResponseUpdate objects to combine.

        Keyword Args:
            output_format_type: Optional Pydantic model type or JSON schema mapping used to parse the
                final non-empty assistant message text into structured data.
        """
        msg = cls(messages=[], response_format=output_format_type)
        async for update in updates:
            _process_update(msg, update)
        _finalize_response(msg)
        return msg

    def to_updates(self) -> list[ChatResponseUpdate]:
        """Split this response into the stream updates it would have been assembled from.

        This is the inverse of :meth:`from_updates`: each message becomes one update, and the
        response-level fields are carried on those updates so that re-assembling them reproduces
        this response. Usage is carried as usage content on the final update, because
        :meth:`from_updates` reads usage from an update's contents rather than from a field.

        This is useful where a complete response has to be emitted as a stream, for example when
        middleware buffers a stream, decides on the complete content, and then releases it.

        Returns:
            The updates representing this response; always at least one.

        Example:
            .. code-block:: python

                from agent_framework import ChatResponse, Message

                response = ChatResponse(messages=[Message("assistant", ["Hello"])])
                assert response.text == ChatResponse.from_updates(response.to_updates()).text
        """
        updates = [
            ChatResponseUpdate(
                contents=list(message.contents),
                role=cast(Any, message.role),
                author_name=message.author_name,
                message_id=message.message_id,
                response_id=self.response_id,
                conversation_id=self.conversation_id,
                model=self.model,
                created_at=self.created_at,
            )
            for message in self.messages
        ]
        if not updates:
            updates = [
                ChatResponseUpdate(
                    role="assistant",
                    response_id=self.response_id,
                    conversation_id=self.conversation_id,
                    model=self.model,
                    created_at=self.created_at,
                )
            ]
        _apply_response_tail_to_update(self, updates[-1])
        return updates

    @property
    def text(self) -> str:
        """Returns the concatenated text of all messages in the response."""
        return ("\n".join(message.text for message in self.messages if isinstance(message, Message))).strip()

    @property
    def value(self) -> ResponseModelT | None:
        """Get the parsed structured output value.

        If a response_format was provided and parsing hasn't been attempted yet,
        this will attempt to parse the last non-empty assistant message text into the specified type.

        Raises:
            ValidationError: If the assistant message text doesn't match the expected schema.
            ValueError: If the assistant message text is not valid JSON for a non-Pydantic structured format.
        """
        if self._value_parsed:
            return self._value
        if self._response_format is not None:
            self._value = cast(
                ResponseModelT,
                _parse_structured_response_value(
                    _last_non_empty_assistant_message_text(self.messages),
                    self._response_format,
                ),
            )
            self._value_parsed = True
        return self._value

    def __str__(self) -> str:
        return self.text


# region ChatResponseUpdate


class ChatResponseUpdate(SerializationMixin):
    """Represents a single streaming response chunk from a `ChatClient`.

    Attributes:
        contents: The chat response update content items.
        role: The role of the author of the response update.
        author_name: The name of the author of the response update. This is primarily used in
            multi-agent scenarios to identify which agent or participant generated the response.
            When updates are combined into a `ChatResponse`, the `author_name` is propagated
            to the resulting `Message` objects.
        response_id: The ID of the response of which this update is a part.
        message_id: The ID of the message of which this update is a part.
        merge_mode: Whether this update appends to or replaces the current logical message contents.
        conversation_id: An identifier for the state of the conversation of which this update is a part.
        model: The model associated with this response update.
        created_at: A timestamp for the chat response update.
        finish_reason: The finish reason for the operation.
        additional_properties: Any additional properties associated with the chat response update.
        raw_representation: The raw representation of the chat response update from an underlying implementation.

    Examples:
        .. code-block:: python

            from agent_framework import ChatResponseUpdate, Content

            # Create a response update with text content
            update = ChatResponseUpdate(
                contents=[Content.from_text(text="Hello")],
                role="assistant",
                message_id="msg_123",
            )
            print(update.text)  # "Hello"

            # Serialization - to_dict and from_dict
            update_dict = update.to_dict()
            # {'type': 'chat_response_update', 'contents': [{'type': 'text', 'text': 'Hello'}],
            #  'role': 'assistant', 'message_id': 'msg_123'}
            restored_update = ChatResponseUpdate.from_dict(update_dict)
            print(restored_update.text)  # "Hello"

            # Serialization - to_json and from_json
            update_json = update.to_json()
            # '{"type": "chat_response_update", "contents": [{"type": "text", "text": "Hello"}], ...}'
            restored_from_json = ChatResponseUpdate.from_json(update_json)
            print(restored_from_json.message_id)  # "msg_123"

    """

    DEFAULT_EXCLUDE: ClassVar[set[str]] = {"raw_representation"}

    def __init__(
        self,
        *,
        contents: Sequence[Content] | None = None,
        role: RoleLiteral | Role | None = None,
        author_name: str | None = None,
        response_id: str | None = None,
        message_id: str | None = None,
        merge_mode: Literal["append", "replace"] | None = None,
        conversation_id: str | None = None,
        model: str | None = None,
        created_at: CreatedAtT | None = None,
        finish_reason: FinishReasonLiteral | FinishReason | None = None,
        continuation_token: ContinuationToken | None = None,
        additional_properties: dict[str, Any] | None = None,
        raw_representation: Any | None = None,
    ) -> None:
        """Initializes a ChatResponseUpdate with the provided parameters.

        Keyword Args:
            contents: Optional list of Content items to include in the update.
            role: Optional role of the author of the response update (e.g., "user", "assistant").
            author_name: Optional name of the author of the response update.
            response_id: Optional ID of the response of which this update is a part.
            message_id: Optional ID of the message of which this update is a part.
            merge_mode: Whether this update appends to or replaces the current logical message contents.
            conversation_id: Optional identifier for the state of the conversation of which this update is a part
            model: Optional model associated with this response update.
            created_at: Optional timestamp for the chat response update.
            finish_reason: Optional finish reason for the operation.
            continuation_token: Optional token for resuming a long-running background operation.
                When present, indicates the operation is still in progress.
            additional_properties: Optional additional properties associated with the chat response update.
            raw_representation: Optional raw representation of the chat response update
                from an underlying implementation.

        """
        if merge_mode not in (None, "append", "replace"):
            raise ValueError(f"Invalid merge mode: {merge_mode!r}")

        # Handle contents - support dict conversion for from_dict
        if contents is None:
            self.contents: list[Content] = []
        else:
            processed_contents: list[Content] = []
            for c in contents:
                if isinstance(c, Content):
                    processed_contents.append(c)
                elif isinstance(c, dict):
                    processed_contents.append(Content.from_dict(c))
                else:
                    processed_contents.append(c)
            self.contents = processed_contents

        self.role = role
        self.author_name = author_name
        self.response_id = response_id
        self.message_id = message_id
        self.merge_mode: Literal["append", "replace"] | None = merge_mode
        self.conversation_id = conversation_id
        self.model = model
        self.created_at = created_at
        self.finish_reason = finish_reason
        self.continuation_token = continuation_token
        self._operation_state: _OperationState | None = None
        self.additional_properties = _restore_compaction_annotation_in_additional_properties(
            additional_properties,
            allow_none=True,
        )
        self.raw_representation = raw_representation

    def to_dict(self, *, exclude: set[str] | None = None, exclude_none: bool = True) -> dict[str, Any]:
        """Serialize the update, including framework-internal operation state when set."""
        return _serialize_operation_state(
            self,
            super().to_dict(exclude=exclude, exclude_none=exclude_none),
            exclude,
        )

    @classmethod
    def from_dict(
        cls,
        value: MutableMapping[str, Any],
        /,
        *,
        dependencies: MutableMapping[str, Any] | None = None,
    ) -> ChatResponseUpdate:
        """Deserialize an update and restore framework-internal operation state."""
        data, operation_state = _deserialize_operation_state(value)
        update = super().from_dict(data, dependencies=dependencies)
        _set_operation_state(update, operation_state)
        return update

    @property
    def text(self) -> str:
        """Returns the concatenated text of all contents in the update."""
        return "".join(content.text for content in self.contents if content.type == "text")  # type: ignore[misc]

    def __str__(self) -> str:
        return self.text


# region AgentResponse


class AgentResponse(SerializationMixin, Generic[ResponseModelT]):
    """Represents the response to an Agent run request.

    Provides one or more response messages and metadata about the response.
    A typical response will contain a single message, but may contain multiple
    messages in scenarios involving function calls, RAG retrievals, or complex logic.

    Note:
        The `author_name` attribute is available on the `Message` objects inside `messages`,
        not on the `AgentResponse` itself. Use `response.messages[0].author_name` to access
        the author name of individual messages.

        Agent runs retain schema-only tool snapshots, keyed by tool name, under
        ``additional_properties["agent_framework.evaluation"]``. These snapshots survive
        JSON and pickle serialization and contain no executable implementations.

    Examples:
        .. code-block:: python

            from agent_framework import AgentResponse, AgentResponseUpdate, Content, Message

            # Create agent response
            msg = Message("assistant", ["Task completed successfully."])
            response = AgentResponse(messages=[msg], response_id="run_123")
            print(response.text)  # "Task completed successfully."

            # Access user input requests
            user_requests = response.user_input_requests
            print(len(user_requests))  # 0

            # Combine streaming updates
            updates = [
                AgentResponseUpdate(
                    contents=[Content.from_text("Task completed successfully.")],
                    role="assistant",
                    response_id="run_123",
                )
            ]
            response = AgentResponse.from_updates(updates)

            # Serialization - to_dict and from_dict
            response_dict = response.to_dict()
            # {'type': 'agent_response', 'messages': [...], 'response_id': 'run_123',
            #  'additional_properties': {}}
            restored_response = AgentResponse.from_dict(response_dict)
            print(restored_response.response_id)  # "run_123"

            # Serialization - to_json and from_json
            response_json = response.to_json()
            # '{"type": "agent_response", "messages": [...], "response_id": "run_123", ...}'
            restored_from_json = AgentResponse.from_json(response_json)
            print(restored_from_json.text)  # "Task completed successfully."
    """

    DEFAULT_EXCLUDE: ClassVar[set[str]] = {"raw_representation"}

    def __init__(
        self,
        *,
        messages: Message | Sequence[Message] | None = None,
        response_id: str | None = None,
        agent_id: str | None = None,
        model: str | None = None,
        created_at: CreatedAtT | None = None,
        finish_reason: FinishReasonLiteral | FinishReason | None = None,
        usage_details: UsageDetails | None = None,
        value: ResponseModelT | None = None,
        response_format: StructuredResponseFormat = None,
        continuation_token: ContinuationToken | None = None,
        raw_representation: Any | None = None,
        additional_properties: dict[str, Any] | None = None,
    ) -> None:
        """Initialize an AgentResponse.

        Keyword Args:
            messages: A single Message or sequence of Message objects to include in the response.
            response_id: The ID of the chat response.
            agent_id: The identifier of the agent that produced this response. Useful in multi-agent
                scenarios to track which agent generated the response.
            model: The provider-reported model, if available. It does not attribute usage
                to individual models when the response aggregates several model requests.
            created_at: A timestamp for the chat response.
            finish_reason: The reason the model stopped generating. Common values include
                ``"stop"`` (natural completion), ``"length"`` (token limit), and
                ``"tool_calls"`` (the model invoked a tool).
            usage_details: The usage details for the chat response.
            value: The structured output of the agent run response, if applicable.
            response_format: Optional response format for the agent response.
            continuation_token: Optional token for resuming a long-running background operation.
                When present, indicates the operation is still in progress.
            additional_properties: Any additional properties associated with the chat response.
            raw_representation: The raw representation of the chat response from an underlying implementation.
        """
        if messages is None:
            self.messages: list[Message] = []
        elif isinstance(messages, Message):
            self.messages = [messages]
        else:
            # Handle both Message objects and dicts (for from_dict support)
            processed_messages: list[Message] = []
            for msg in messages:
                if isinstance(msg, Message):
                    processed_messages.append(msg)
                elif isinstance(msg, dict):
                    processed_messages.append(Message.from_dict(msg))
                else:
                    processed_messages.append(msg)
            self.messages = processed_messages
        self.response_id = response_id
        self.agent_id = agent_id
        self.model = model
        self.created_at = created_at
        self.finish_reason = finish_reason
        self.usage_details = usage_details
        self._value: ResponseModelT | None = value
        self._unmeasured_usage_counts: set[str] = set()
        self._response_format: type[BaseModel] | Mapping[str, Any] | None = response_format
        self._value_parsed: bool = value is not None
        self.additional_properties = (
            _restore_compaction_annotation_in_additional_properties(additional_properties) or {}
        )
        self.continuation_token = continuation_token
        self._operation_state: _OperationState | None = None
        self.raw_representation = raw_representation

    @property
    def text(self) -> str:
        """Get the concatenated text of all messages, with a newline between non-empty message texts."""
        return "\n".join(text for msg in self.messages if (text := msg.text))

    @property
    def value(self) -> ResponseModelT | None:
        """Get the parsed structured output value.

        If a response_format was provided and parsing hasn't been attempted yet,
        this will attempt to parse the last non-empty assistant message text into the specified type.

        Raises:
            ValidationError: If the assistant message text doesn't match the expected schema.
            ValueError: If the assistant message text is not valid JSON for a non-Pydantic structured format.
        """
        if self._value_parsed:
            return self._value
        if self._response_format is not None:
            self._value = cast(
                ResponseModelT,
                _parse_structured_response_value(
                    _last_non_empty_assistant_message_text(self.messages),
                    self._response_format,
                ),
            )
            self._value_parsed = True
        return self._value

    @property
    def user_input_requests(self) -> list[Content]:
        """Get all BaseUserInputRequest messages from the response."""
        return [
            content
            for msg in self.messages
            for content in msg.contents
            if isinstance(content, Content) and content.user_input_request
        ]

    @overload
    @classmethod
    def from_updates(
        cls: type[AgentResponse[Any]],
        updates: Sequence[AgentResponseUpdate],
        *,
        output_format_type: type[ResponseModelBoundT],
        value: Any | None = None,
    ) -> AgentResponse[ResponseModelBoundT]: ...

    @overload
    @classmethod
    def from_updates(
        cls: type[AgentResponse[Any]],
        updates: Sequence[AgentResponseUpdate],
        *,
        output_format_type: Mapping[str, Any],
        value: Any | None = None,
    ) -> AgentResponse[Any]: ...

    @overload
    @classmethod
    def from_updates(
        cls: type[AgentResponse[Any]],
        updates: Sequence[AgentResponseUpdate],
        *,
        output_format_type: None = None,
        value: Any | None = None,
    ) -> AgentResponse[Any]: ...

    @classmethod
    def from_updates(
        cls: type[AgentResponseT],
        updates: Sequence[AgentResponseUpdate],
        *,
        output_format_type: StructuredResponseFormat = None,
        value: Any | None = None,
    ) -> AgentResponseT:
        """Joins multiple updates into a single AgentResponse.

        Args:
            updates: A sequence of AgentResponseUpdate objects to combine.

        Keyword Args:
            output_format_type: Optional Pydantic model type or JSON schema mapping used to parse the
                final non-empty assistant message text into structured data.
            value: Optional pre-parsed structured output value to set directly on the response.
        """
        msg = cls(messages=[], response_format=output_format_type, value=value)
        for update in updates:
            _process_update(msg, update)
        _finalize_response(msg)
        return msg

    @overload
    @classmethod
    async def from_update_generator(
        cls: type[AgentResponse[Any]],
        updates: AsyncIterable[AgentResponseUpdate],
        *,
        output_format_type: type[ResponseModelBoundT],
    ) -> AgentResponse[ResponseModelBoundT]: ...

    @overload
    @classmethod
    async def from_update_generator(
        cls: type[AgentResponse[Any]],
        updates: AsyncIterable[AgentResponseUpdate],
        *,
        output_format_type: Mapping[str, Any],
    ) -> AgentResponse[Any]: ...

    @overload
    @classmethod
    async def from_update_generator(
        cls: type[AgentResponse[Any]],
        updates: AsyncIterable[AgentResponseUpdate],
        *,
        output_format_type: None = None,
    ) -> AgentResponse[Any]: ...

    @classmethod
    async def from_update_generator(
        cls: type[AgentResponseT],
        updates: AsyncIterable[AgentResponseUpdate],
        *,
        output_format_type: StructuredResponseFormat = None,
    ) -> AgentResponseT:
        """Joins multiple updates into a single AgentResponse.

        Args:
            updates: An async iterable of AgentResponseUpdate objects to combine.

        Keyword Args:
            output_format_type: Optional Pydantic model type or JSON schema mapping used to parse the
                final non-empty assistant message text into structured data.
        """
        msg = cls(messages=[], response_format=output_format_type)
        async for update in updates:
            _process_update(msg, update)
        _finalize_response(msg)
        return msg

    def to_updates(self) -> list[AgentResponseUpdate]:
        """Split this response into the stream updates it would have been assembled from.

        This is the inverse of :meth:`from_updates`: each message becomes one update, and the
        response-level fields are carried on those updates so that re-assembling them reproduces
        this response. Usage is carried as usage content on the final update, because
        :meth:`from_updates` reads usage from an update's contents rather than from a field.

        This is useful where a complete response has to be emitted as a stream, for example when
        middleware buffers a stream, decides on the complete content, and then releases it.

        Returns:
            The updates representing this response; always at least one.

        Example:
            .. code-block:: python

                from agent_framework import AgentResponse, Message

                response = AgentResponse(messages=[Message("assistant", ["Hello"])])
                assert response.text == AgentResponse.from_updates(response.to_updates()).text
        """
        updates = [
            AgentResponseUpdate(
                contents=list(message.contents),
                role=message.role,
                author_name=message.author_name,
                message_id=message.message_id,
                response_id=self.response_id,
                agent_id=self.agent_id,
                model=self.model,
                created_at=self.created_at,
            )
            for message in self.messages
        ]
        if not updates:
            updates = [
                AgentResponseUpdate(
                    role="assistant",
                    response_id=self.response_id,
                    agent_id=self.agent_id,
                    model=self.model,
                    created_at=self.created_at,
                )
            ]
        _apply_response_tail_to_update(self, updates[-1])
        return updates

    def __str__(self) -> str:
        return self.text


def _build_agent_response_from_chat_response(  # pyright: ignore[reportUnusedFunction]
    response: ChatResponse[Any],
    *,
    response_format: StructuredResponseFormat = None,
    suppress_response_id: bool = False,
) -> AgentResponse[Any]:
    """Build the AgentResponse wrapper for a completed ChatResponse."""
    agent_response = AgentResponse(
        messages=response.messages,
        response_id=None if suppress_response_id else response.response_id,
        model=response.model,
        created_at=response.created_at,
        finish_reason=cast(FinishReasonLiteral | FinishReason | None, response.finish_reason),
        usage_details=response.usage_details,
        response_format=None if response.finish_reason == "content_filter" else response_format,
        continuation_token=response.continuation_token,
        raw_representation=response,
        additional_properties=response.additional_properties,
    )
    if response._value_parsed:  # pyright: ignore[reportPrivateUsage]
        agent_response._value = response._value  # pyright: ignore[reportPrivateUsage]
        agent_response._value_parsed = True  # pyright: ignore[reportPrivateUsage]
    agent_response._unmeasured_usage_counts = set(response._unmeasured_usage_counts)  # pyright: ignore[reportPrivateUsage]
    _copy_operation_state(response, agent_response)
    return agent_response


# region AgentResponseUpdate


class AgentResponseUpdate(SerializationMixin):
    """Represents a single streaming response chunk from an Agent.

    Attributes:
        contents: The content items in this update.
        role: The role of the author of the response update.
        author_name: The name of the author of the response update. In multi-agent scenarios,
            this identifies which agent generated this update. When updates are combined into
            an `AgentResponse`, the `author_name` is propagated to the resulting `Message` objects.
        agent_id: The identifier of the agent that produced this update. Useful in multi-agent
            scenarios to track which agent generated specific parts of the response.
        response_id: The ID of the response of which this update is a part.
        model: The provider-reported model, if available.
        message_id: The ID of the message of which this update is a part.
        merge_mode: Whether this update appends to or replaces the current logical message contents.
        created_at: A timestamp for the response update.
        additional_properties: Any additional properties associated with the update.
        raw_representation: The raw representation from an underlying implementation.

    Examples:
        .. code-block:: python

            from agent_framework import AgentResponseUpdate, Content

            # Create an agent run update
            update = AgentResponseUpdate(
                contents=[Content.from_text(text="Processing...")],
                role="assistant",
                response_id="run_123",
            )
            print(update.text)  # "Processing..."

            # Check for user input requests
            user_requests = update.user_input_requests

            # Serialization - to_dict and from_dict
            update_dict = update.to_dict()
            # {'type': 'agent_response_update', 'contents': [{'type': 'text', 'text': 'Processing...'}],
            #  'role': 'assistant', 'response_id': 'run_123'}
            restored_update = AgentResponseUpdate.from_dict(update_dict)
            print(restored_update.response_id)  # "run_123"

            # Serialization - to_json and from_json
            update_json = update.to_json()
            # '{"type": "agent_response_update", "contents": [{"type": "text", "text": "Processing..."}], ...}'
            restored_from_json = AgentResponseUpdate.from_json(update_json)
            print(restored_from_json.text)  # "Processing..."
    """

    DEFAULT_EXCLUDE: ClassVar[set[str]] = {"raw_representation"}

    def __init__(
        self,
        *,
        contents: Sequence[Content] | None = None,
        role: RoleLiteral | str | None = None,
        author_name: str | None = None,
        agent_id: str | None = None,
        response_id: str | None = None,
        model: str | None = None,
        message_id: str | None = None,
        merge_mode: Literal["append", "replace"] | None = None,
        created_at: CreatedAtT | None = None,
        finish_reason: FinishReasonLiteral | FinishReason | None = None,
        continuation_token: ContinuationToken | None = None,
        additional_properties: dict[str, Any] | None = None,
        raw_representation: Any | None = None,
    ) -> None:
        """Initialize an AgentResponseUpdate.

        Keyword Args:
            contents: Optional list of Content items to include in the update.
            role: The role of the author of the response update (e.g., "user", "assistant").
            author_name: Optional name of the author of the response update. Used in multi-agent
                scenarios to identify which agent generated this update.
            agent_id: Optional identifier of the agent that produced this update.
            response_id: Optional ID of the response of which this update is a part.
            model: The provider-reported model, if available.
            message_id: Optional ID of the message of which this update is a part.
            merge_mode: Whether this update appends to or replaces the current logical message contents.
            created_at: Optional timestamp for the chat response update.
            finish_reason: The reason the model stopped generating. Common values include
                ``"stop"`` (natural completion), ``"length"`` (token limit), and
                ``"tool_calls"`` (the model invoked a tool).
            continuation_token: Optional token for resuming a long-running background operation.
                When present, indicates the operation is still in progress.
            additional_properties: Optional additional properties associated with the chat response update.
            raw_representation: Optional raw representation of the chat response update.

        """
        if merge_mode not in (None, "append", "replace"):
            raise ValueError(f"Invalid merge mode: {merge_mode!r}")

        # Handle contents - support dict conversion for from_dict
        if contents is None:
            self.contents: list[Content] = []
        else:
            processed_contents: list[Content] = []
            for c in contents:
                if isinstance(c, Content):
                    processed_contents.append(c)
                elif isinstance(c, dict):
                    processed_contents.append(Content.from_dict(c))
                else:
                    processed_contents.append(c)
            self.contents = processed_contents

        self.role: str | None = role
        self.author_name = author_name
        self.agent_id = agent_id
        self.response_id = response_id
        self.model = model
        self.message_id = message_id
        self.merge_mode: Literal["append", "replace"] | None = merge_mode
        self.created_at = created_at
        self.finish_reason = finish_reason
        self.continuation_token = continuation_token
        self._operation_state: _OperationState | None = None
        self.additional_properties = _restore_compaction_annotation_in_additional_properties(
            additional_properties,
            allow_none=True,
        )
        self.raw_representation: Any | list[Any] | None = raw_representation

    def to_dict(self, *, exclude: set[str] | None = None, exclude_none: bool = True) -> dict[str, Any]:
        """Serialize the update, including framework-internal operation state when set."""
        return _serialize_operation_state(
            self,
            super().to_dict(exclude=exclude, exclude_none=exclude_none),
            exclude,
        )

    @classmethod
    def from_dict(
        cls,
        value: MutableMapping[str, Any],
        /,
        *,
        dependencies: MutableMapping[str, Any] | None = None,
    ) -> AgentResponseUpdate:
        """Deserialize an update and restore framework-internal operation state."""
        data, operation_state = _deserialize_operation_state(value)
        update = super().from_dict(data, dependencies=dependencies)
        _set_operation_state(update, operation_state)
        return update

    @property
    def text(self) -> str:
        """Get the concatenated text of all TextContent objects in contents."""
        return "".join(content.text for content in self.contents if content.type == "text") if self.contents else ""  # type: ignore[misc]

    @property
    def user_input_requests(self) -> list[Content]:
        """Get all BaseUserInputRequest messages from the response."""
        return [content for content in self.contents if isinstance(content, Content) and content.user_input_request]

    def __str__(self) -> str:
        return self.text


# region ResponseStream


def map_chat_to_agent_update(update: ChatResponseUpdate, agent_name: str | None) -> AgentResponseUpdate:
    agent_update = AgentResponseUpdate(
        contents=update.contents,
        role=update.role,
        author_name=update.author_name or agent_name,
        response_id=update.response_id,
        model=update.model,
        message_id=update.message_id,
        merge_mode=getattr(update, "merge_mode", None),
        created_at=update.created_at,
        finish_reason=update.finish_reason,  # type: ignore[arg-type]
        continuation_token=update.continuation_token,
        additional_properties=update.additional_properties,
        raw_representation=update,
    )
    _copy_operation_state(update, agent_update)
    return agent_update


_UsageUpdateT = TypeVar("_UsageUpdateT", AgentResponseUpdate, ChatResponseUpdate)


class _CumulativeUsageProjector:  # pyright: ignore[reportUnusedClass]
    """Project usage of consecutive inner streams as cumulative usage of one outer stream.

    Each inner stream (for example one agent run) restarts its cumulative ``replace`` usage snapshots. Once an
    inner stream completes, later ``replace`` snapshots are rebased onto the usage of the completed inner streams,
    so a consumer that honors ``replace`` keeps that earlier usage. Append usage is converted to cumulative
    ``replace`` usage after earlier inner streams have completed, while the first inner stream is unchanged.

    Call ``project`` for every update the outer stream yields and ``complete_inner_stream`` after each inner stream.
    """

    def __init__(self) -> None:
        self._completed_usage: UsageDetails | None = None
        self._completed_unmeasured_counts: set[str] = set()
        self._inner_replace_usage: UsageDetails | None = None
        self._inner_replace_unmeasured_counts: set[str] = set()
        self._inner_append_usage: UsageDetails | None = None
        self._inner_append_unmeasured_counts: set[str] = set()

    def project(self, update: _UsageUpdateT) -> _UsageUpdateT:
        """Return ``update`` with its ``replace`` usage rebased onto completed inner streams, without mutating it."""
        projected_contents: list[Content] | None = None
        for index, content in enumerate(update.contents):
            if content.type != "usage":
                continue
            if content.merge_mode == "replace":
                self._inner_replace_usage = deepcopy(content.usage_details)
                self._inner_replace_unmeasured_counts = {
                    key for key, value in (content.usage_details or {}).items() if value is None
                }
                self._inner_append_usage = None
                self._inner_append_unmeasured_counts.clear()
            else:
                previous_append_usage = (
                    _with_unreported_counts(
                        self._inner_append_usage,
                        self._inner_append_unmeasured_counts,
                    )
                    if self._inner_append_usage is not None
                    else None
                )
                self._inner_append_usage = _add_usage_with_provenance(
                    previous_append_usage, self._inner_append_unmeasured_counts, content.usage_details
                )
            if self._completed_usage is None:
                continue
            completed_usage = _with_unreported_counts(self._completed_usage, set(self._completed_unmeasured_counts))
            if content.merge_mode == "replace":
                if projected_contents is None:
                    projected_contents = list(update.contents)
                projected_content = shallow_copy(content)
                projected_unmeasured_counts = set(self._completed_unmeasured_counts)
                projected_usage = _add_usage_with_provenance(
                    completed_usage, projected_unmeasured_counts, content.usage_details
                )
                projected_content.usage_details = _with_unreported_counts(projected_usage, projected_unmeasured_counts)
                projected_contents[index] = projected_content
            else:
                if self._inner_replace_usage is None:
                    cumulative_inner_usage = (
                        _with_unreported_counts(
                            self._inner_append_usage,
                            set(self._inner_append_unmeasured_counts),
                        )
                        if self._inner_append_usage is not None
                        else None
                    )
                else:
                    cumulative_inner_unmeasured_counts = set(self._inner_replace_unmeasured_counts)
                    append_usage = (
                        _with_unreported_counts(
                            self._inner_append_usage,
                            set(self._inner_append_unmeasured_counts),
                        )
                        if self._inner_append_usage is not None
                        else None
                    )
                    cumulative_inner_usage = _add_usage_with_provenance(
                        self._inner_replace_usage,
                        cumulative_inner_unmeasured_counts,
                        append_usage,
                    )
                    cumulative_inner_usage = _with_unreported_counts(
                        cumulative_inner_usage, cumulative_inner_unmeasured_counts
                    )
                projected_unmeasured_counts = set(self._completed_unmeasured_counts)
                projected_usage = _add_usage_with_provenance(
                    completed_usage, projected_unmeasured_counts, cumulative_inner_usage
                )
                if projected_contents is None:
                    projected_contents = list(update.contents)
                projected_content = shallow_copy(content)
                projected_content.merge_mode = "replace"
                projected_content.usage_details = _with_unreported_counts(projected_usage, projected_unmeasured_counts)
                projected_contents[index] = projected_content
        if projected_contents is None:
            return update
        projected_update = shallow_copy(update)
        projected_update.contents = projected_contents
        return projected_update

    def complete_inner_stream(self) -> None:
        """Fold the usage of the current inner stream into the completed usage."""
        if self._inner_replace_usage is None:
            inner_usage = self._inner_append_usage
            inner_unmeasured_counts = set(self._inner_append_unmeasured_counts)
        else:
            inner_unmeasured_counts = set(self._inner_replace_unmeasured_counts)
            append_usage = (
                _with_unreported_counts(
                    self._inner_append_usage,
                    set(self._inner_append_unmeasured_counts),
                )
                if self._inner_append_usage is not None
                else None
            )
            inner_usage = _add_usage_with_provenance(self._inner_replace_usage, inner_unmeasured_counts, append_usage)
        if inner_usage is not None:
            completed_usage = (
                _with_unreported_counts(self._completed_usage, set(self._completed_unmeasured_counts))
                if self._completed_usage is not None
                else None
            )
            inner_usage = _with_unreported_counts(inner_usage, inner_unmeasured_counts)
            self._completed_usage = _add_usage_with_provenance(
                completed_usage, self._completed_unmeasured_counts, inner_usage
            )
        self._inner_replace_usage = None
        self._inner_replace_unmeasured_counts.clear()
        self._inner_append_usage = None
        self._inner_append_unmeasured_counts.clear()


# Type variables for ResponseStream
UpdateT = TypeVar("UpdateT")
FinalT = TypeVar("FinalT")
OuterUpdateT = TypeVar("OuterUpdateT")
OuterFinalT = TypeVar("OuterFinalT")


class ResponseStream(AsyncIterable[UpdateT], Generic[UpdateT, FinalT]):
    """Async stream wrapper that supports iteration and deferred finalization."""

    def __init__(
        self,
        stream: AsyncIterable[UpdateT] | Awaitable[AsyncIterable[UpdateT]],
        *,
        finalizer: Callable[[Sequence[UpdateT]], FinalT | Awaitable[FinalT]] | None = None,
        transform_hooks: Sequence[Callable[[UpdateT], UpdateT | Awaitable[UpdateT | None] | None]] | None = None,
        cleanup_hooks: Sequence[Callable[[], Awaitable[None] | None]] | None = None,
        result_hooks: Sequence[Callable[[FinalT], FinalT | Awaitable[FinalT | None] | None]] | None = None,
        update_gates: Mapping[
            Literal["before_transform", "after_transform"],
            Sequence[Callable[[UpdateT], object]],
        ]
        | None = None,
        result_gates: Mapping[
            Literal["before_transform", "after_transform"],
            Sequence[Callable[[FinalT], object]],
        ]
        | None = None,
        update_transforms: Sequence[Callable[[UpdateT], UpdateT | Awaitable[UpdateT | None] | None]] | None = None,
        result_transforms: Sequence[Callable[[FinalT], FinalT | Awaitable[FinalT | None] | None]] | None = None,
        stream_updates: bool = True,
        result_to_updates: Callable[[FinalT], Sequence[UpdateT]] | None = None,
    ) -> None:
        """A Async Iterable stream of updates.

        Args:
            stream: An async iterable or awaitable that resolves to an async iterable of updates.

        Keyword Args:
            finalizer: An optional callable that takes the list of all updates and produces a final result.
            transform_hooks: Optional list of callables that transform each update as it is yielded.
            cleanup_hooks: Optional list of callables that run after the stream is fully consumed (before finalizer).
            result_hooks: Optional list of callables that transform the final result (after finalizer).
            update_gates: Optional update gates grouped by whether they run before or after update transforms.
                Gates return ``None`` to permit the update and raise to block it.
            result_gates: Optional final-result gates grouped by whether they run before or after result transforms.
                Gates return ``None`` to permit the result and raise to block it.
            update_transforms: Preferred alias for ``transform_hooks``. Both cannot be supplied.
            result_transforms: Preferred alias for ``result_hooks``. Both cannot be supplied.
            stream_updates: Whether processed updates are yielded as they arrive. When ``False``, updates are held
                until the stream has finalized and every gate has passed.
            result_to_updates: Rebuilds buffered updates from a transformed final result. Only valid when
                ``stream_updates`` is ``False`` and required when a result transform returns a replacement.

        """
        if transform_hooks is not None and update_transforms is not None:
            raise ValueError("Cannot specify both transform_hooks and update_transforms.")
        if result_hooks is not None and result_transforms is not None:
            raise ValueError("Cannot specify both result_hooks and result_transforms.")
        if stream_updates and result_to_updates is not None:
            raise ValueError("result_to_updates is only valid when stream_updates is False.")

        update_gate_keys = set(update_gates or ())
        unknown_update_gate_keys = update_gate_keys - {"before_transform", "after_transform"}
        if unknown_update_gate_keys:
            formatted = ", ".join(sorted(unknown_update_gate_keys))
            raise ValueError(f"Unknown update_gates phase(s): {formatted}.")
        result_gate_keys = set(result_gates or ())
        unknown_result_gate_keys = result_gate_keys - {"before_transform", "after_transform"}
        if unknown_result_gate_keys:
            formatted = ", ".join(sorted(unknown_result_gate_keys))
            raise ValueError(f"Unknown result_gates phase(s): {formatted}.")

        self._stream_source = stream
        self._finalizer = finalizer
        self._stream: AsyncIterable[UpdateT] | None = None
        self._iterator: AsyncIterator[UpdateT] | None = None
        self._updates: list[UpdateT] = []
        self._consumed: bool = False
        self._result_prepared: bool = False
        self._finalized: bool = False
        self._final_result: FinalT | None = None
        self._transform_hooks: list[Callable[[UpdateT], UpdateT | Awaitable[UpdateT | None] | None]] = list(
            update_transforms if update_transforms is not None else transform_hooks or ()
        )
        self._result_hooks: list[Callable[[FinalT], FinalT | Awaitable[FinalT | None] | None]] = list(
            result_transforms if result_transforms is not None else result_hooks or ()
        )
        self._update_gates_before: list[Callable[[UpdateT], object]] = list(
            (update_gates or {}).get("before_transform", ())
        )
        self._update_gates_after: list[Callable[[UpdateT], object]] = list(
            (update_gates or {}).get("after_transform", ())
        )
        self._result_gates_before: list[Callable[[FinalT], object]] = list(
            (result_gates or {}).get("before_transform", ())
        )
        self._result_gates_after: list[Callable[[FinalT], object]] = list(
            (result_gates or {}).get("after_transform", ())
        )
        self._cleanup_hooks: list[Callable[[], Awaitable[None] | None]] = list(cleanup_hooks or ())
        self._cleanup_run: bool = False
        self._stream_error: BaseException | None = None
        self._closing_error: BaseException | None = None
        self._stream_updates = stream_updates
        self._result_to_updates = result_to_updates
        self._terminal_result_to_updates: Callable[[FinalT], Sequence[UpdateT]] | None = None
        self._terminal_result_is_authoritative = False
        self._result_was_transformed = False
        self._terminal_result_transforms: list[Callable[[FinalT], FinalT | Awaitable[FinalT | None] | None]] = []
        self._terminal_result_gates: list[Callable[[FinalT], object]] = []
        self._release_hooks: list[Callable[[], Awaitable[None] | None]] = []
        self._release_error_hooks: list[Callable[[BaseException], Awaitable[None] | None]] = []
        self._released_updates: list[UpdateT] = []
        self._buffered_candidate_updates: list[UpdateT] = []
        self._buffered_output_updates: list[UpdateT] = []
        self._buffered_output_index = 0
        self._buffered_materialized = False
        self._buffered_materializing = False
        self._buffered_materialization_error: BaseException | None = None
        self._return_final_after_buffer_release_error = False
        self._content_pipeline_started = False
        self._content_hooks_sealed = False
        self._inner_stream: ResponseStream[Any, Any] | None = None
        self._inner_stream_source: ResponseStream[Any, Any] | Awaitable[ResponseStream[Any, Any]] | None = None
        self._wrap_inner: bool = False
        self._map_update: Callable[[Any], UpdateT | Awaitable[UpdateT]] | None = None
        self._flat_map_update: Callable[[Any], Iterable[UpdateT] | Awaitable[Iterable[UpdateT]]] | None = None
        self._pending_mapped_updates: list[UpdateT] = []
        self._pull_context_manager_factories: list[Callable[[], contextlib.AbstractContextManager[Any]]] = []
        self._consumption_context_manager_factories: list[
            Callable[
                [],
                contextlib.AbstractContextManager[Any] | contextlib.AbstractAsyncContextManager[Any],
            ]
        ] = []

    def map(
        self,
        transform: Callable[[UpdateT], OuterUpdateT | Awaitable[OuterUpdateT]],
        finalizer: Callable[[Sequence[OuterUpdateT]], OuterFinalT | Awaitable[OuterFinalT]],
    ) -> ResponseStream[OuterUpdateT, OuterFinalT]:
        """Create a new stream that transforms each update.

        The returned stream delegates iteration to this stream, ensuring single consumption.
        Each update is transformed by the provided function before being yielded.

        Since the update type changes, a new finalizer MUST be provided that works with
        the transformed update type. The inner stream's finalizer cannot be used as it
        expects the original update type.

        When ``get_final_response()`` is called on the mapped stream:
        1. The inner stream's finalizer runs first (on the original updates)
        2. The inner stream's result_hooks run (on the inner final result)
        3. The outer stream's finalizer runs (on the transformed updates)
        4. The outer stream's result_hooks run (on the outer final result)

        This ensures that post-processing hooks registered on the inner stream (e.g.,
        context provider notifications, telemetry) are still executed.

        Args:
            transform: Function to transform each update to a new type.
            finalizer: Function to convert collected (transformed) updates to the final type.
                This is required because the inner stream's finalizer won't work with
                the new update type.

        Returns:
            A new ResponseStream with transformed update and final types.

        Example:
            >>> chat_stream.map(
            ...     lambda u: AgentResponseUpdate(...),
            ...     AgentResponse.from_updates,
            ... )
        """
        stream: ResponseStream[OuterUpdateT, OuterFinalT] = ResponseStream(self, finalizer=finalizer)
        stream._inner_stream_source = self
        stream._wrap_inner = True
        stream._map_update = transform
        return stream

    def flat_map(
        self,
        transform: Callable[[UpdateT], Iterable[OuterUpdateT] | Awaitable[Iterable[OuterUpdateT]]],
        finalizer: Callable[[Sequence[OuterUpdateT]], OuterFinalT | Awaitable[OuterFinalT]],
    ) -> ResponseStream[OuterUpdateT, OuterFinalT]:
        """Create a new stream that transforms each update into zero or more updates.

        Like :meth:`map`, the returned stream delegates iteration to this stream,
        preserving single consumption and inner finalization/result hooks. Use this
        when one upstream update naturally expands into multiple wire-protocol events.
        """
        stream: ResponseStream[OuterUpdateT, OuterFinalT] = ResponseStream(self, finalizer=finalizer)
        stream._inner_stream_source = self
        stream._wrap_inner = True
        stream._flat_map_update = transform
        return stream

    def with_finalizer(
        self,
        finalizer: Callable[[Sequence[UpdateT]], OuterFinalT | Awaitable[OuterFinalT]],
    ) -> ResponseStream[UpdateT, OuterFinalT]:
        """Create a new stream with a different finalizer.

        The returned stream delegates iteration to this stream, ensuring single consumption.
        When `get_final_response()` is called, the new finalizer is used instead of any
        existing finalizer.

        **IMPORTANT**: The inner stream's finalizer and result_hooks are NOT called when
        a new finalizer is provided via this method.

        Args:
            finalizer: Function to convert collected updates to the final response type.

        Returns:
            A new ResponseStream with the new final type.

        Example:
            >>> stream.with_finalizer(AgentResponse.from_updates)
        """
        stream: ResponseStream[UpdateT, OuterFinalT] = ResponseStream(self, finalizer=finalizer)
        stream._inner_stream_source = self
        stream._wrap_inner = True
        return stream

    @classmethod
    def from_awaitable(
        cls,
        awaitable: Awaitable[ResponseStream[UpdateT, FinalT]],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Create a ResponseStream from an awaitable that resolves to a ResponseStream.

        This is useful when you have an async function that returns a ResponseStream
        and you want to wrap it to add hooks or use it in a pipeline.

        The returned stream delegates to the inner stream once it resolves, using the
        inner stream's finalizer if no new finalizer is provided.

        Args:
            awaitable: An awaitable that resolves to a ResponseStream.

        Returns:
            A new ResponseStream that wraps the awaitable.

        Example:
            >>> async def get_stream() -> ResponseStream[Update, Response]: ...
            >>> stream = ResponseStream.from_awaitable(get_stream())
        """
        stream: ResponseStream[UpdateT, FinalT] = cls(cast(Awaitable[AsyncIterable[UpdateT]], awaitable))
        stream._inner_stream_source = awaitable
        stream._wrap_inner = True
        return stream

    @classmethod
    @experimental(feature_id=ExperimentalFeature.AGENT_HOOKS)
    def buffered_and_gated(
        cls,
        consume: Callable[[], Awaitable[tuple[Sequence[UpdateT], FinalT]]],
        gate: Callable[[list[UpdateT], FinalT], Awaitable[tuple[FinalT, bool]]],
        rederive: Callable[[FinalT], Sequence[UpdateT]],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Create a fully buffered stream whose content is finalized by a legacy gate.

        .. deprecated::
            Configure ``update_gates``, ``result_gates``, transforms, and
            ``stream_updates=False`` on :class:`ResponseStream` instead.

        This compatibility adapter preserves the previous combined gate/transform
        contract. New gates should only return ``None`` or raise; content replacement
        belongs in transforms.

        1. On the first pull, ``consume`` runs and produces the buffered updates and
           the finalized result. Nothing has egressed yet.
        2. Every transform/result/cleanup hook registered on the *returned* stream so
           far (for example hooks attached by middleware pipelines after they unwind)
           is applied to the buffered updates and result now — **before** the gate —
           so the gate's verdict covers their effect. The hooks are consumed: they are
           not applied again during replay. Because they run ahead of the verdict,
           these hooks also *see* pre-verdict content: they are rewriters inside the
           enforcement boundary. A host-facing observer must consume the released
           stream instead of registering a hook here.
        3. ``gate`` receives the post-hook updates and the post-hook result. It
           returns the result to release and whether it transformed that result (it
           may raise to block egress entirely).
        4. The combinator owns the no-divergence rule: whenever pending hooks were
           applied or the gate reports a transform, the released updates are
           re-derived from the gated result via ``rederive``, so streamed egress can
           never diverge from the verdicted content. Otherwise the buffered updates
           are replayed as-is.
        5. The stream is then sealed: the released updates and result are replayed
           verbatim, and registering further transform or result hooks raises
           ``RuntimeError`` — nothing can rewrite content past the gate.

        Args:
            consume: Produces the buffered updates and finalized result. Runs inside
                the caller's context (the caller owns any context-variable scoping).
            gate: Receives ``(updates, final)`` after pending hooks are applied;
                returns ``(final, transformed)`` — the result to release and whether
                the gate changed it.
            rederive: Rebuilds the released updates from the gated result; applied by
                the combinator whenever hooks ran or the gate transformed, so no
                caller can accidentally egress un-verdicted updates.

        Returns:
            A sealed, fully buffered ResponseStream.
        """
        warnings.warn(
            "ResponseStream.buffered_and_gated() is deprecated; configure update_gates, result_gates, transforms, "
            "and stream_updates=False on ResponseStream instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return cls._buffered_and_gated(consume, gate, rederive)

    @classmethod
    def _buffered_and_gated(
        cls,
        consume: Callable[[], Awaitable[tuple[Sequence[UpdateT], FinalT]]],
        gate: Callable[[list[UpdateT], FinalT], Awaitable[tuple[FinalT, bool]]],
        rederive: Callable[[FinalT], Sequence[UpdateT]],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Translate the legacy combined gate contract onto a normal ResponseStream."""
        holder: dict[str, Any] = {}

        async def _source() -> AsyncGenerator[UpdateT]:
            stream = cast("ResponseStream[UpdateT, FinalT]", holder["stream"])
            hooks_applied = bool(stream._transform_hooks or stream._result_hooks)

            async def _legacy_gate_transform(final: FinalT) -> FinalT | None:
                gated_final, gate_transformed = await gate(list(stream._buffered_candidate_updates), final)
                if hooks_applied or gate_transformed:
                    stream._result_to_updates = rederive
                    return gated_final
                return None

            # This runs after every transform registered before the first pull,
            # matching the legacy hook-before-gate ordering.
            stream._result_hooks.append(_legacy_gate_transform)
            updates, final = await consume()
            holder["final"] = final
            for update in updates:
                yield update

        def _finalizer(_: Sequence[UpdateT]) -> FinalT:
            return cast(FinalT, holder["final"])

        stream: ResponseStream[UpdateT, FinalT] = cls(
            _source(),
            finalizer=_finalizer,
            stream_updates=False,
        )
        stream._return_final_after_buffer_release_error = True
        holder["stream"] = stream
        return stream

    async def _get_stream(self) -> AsyncIterable[UpdateT]:
        if self._stream is None:
            if hasattr(self._stream_source, "__aiter__"):
                self._stream = self._stream_source  # type: ignore[assignment]
            else:
                if not isawaitable(self._stream_source):
                    self._stream = self._stream_source
                else:
                    self._stream = await self._stream_source
            if isinstance(self._stream, ResponseStream) and self._wrap_inner:
                self._inner_stream = self._stream  # type: ignore[assignment]
                return self._inner_stream
        return self._stream  # type: ignore[return-value]

    def __aiter__(self) -> ResponseStream[UpdateT, FinalT]:
        return self

    async def __aenter__(self) -> ResponseStream[UpdateT, FinalT]:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Close the stream on block exit, including an early consumer break."""
        try:
            await self.close()
        except Exception:
            # GeneratorExit also represents an explicit close(), whose failure must be reported.
            if exc is None or isinstance(exc, GeneratorExit):
                raise
            logger.warning("Stream cleanup failed while handling an existing exception.", exc_info=True)

    def _start_content_pipeline(self) -> None:
        if self._content_pipeline_started:
            return
        self._content_pipeline_started = True
        if (
            not self._stream_updates
            or self._update_gates_before
            or self._update_gates_after
            or self._result_gates_before
            or self._result_gates_after
        ):
            self._content_hooks_sealed = True

    async def _run_gates(
        self,
        gates: Sequence[Callable[[Any], object]],
        value: Any,
        *,
        target: str,
    ) -> None:
        for gate in gates:
            gate_result = gate(value)
            if isawaitable(gate_result):
                gate_result = await gate_result
            if gate_result is not None:
                raise TypeError(
                    f"ResponseStream {target} gates must return None or raise; use a {target} transform "
                    "to replace content."
                )

    async def _apply_transforms(
        self,
        transforms: Sequence[Callable[[Any], Any | Awaitable[Any | None] | None]],
        value: Any,
    ) -> tuple[Any, bool]:
        transformed = False
        for transform in transforms:
            transformed_value = transform(value)
            if isawaitable(transformed_value):
                transformed_value = await transformed_value
            if transformed_value is not None:
                value = transformed_value
                transformed = True
        return value, transformed

    async def _record_update(self, update: UpdateT, *, run_after_gates: bool) -> UpdateT:
        if self._update_gates_before:
            await self._run_gates(
                cast(Sequence[Callable[[Any], object]], self._update_gates_before),
                update,
                target="update",
            )
        self._updates.append(update)
        for transform in self._transform_hooks:
            transformed_update = transform(update)
            if isawaitable(transformed_update):
                transformed_update = await transformed_update
            if transformed_update is not None:
                update = cast(UpdateT, transformed_update)
        if run_after_gates and self._update_gates_after:
            await self._run_gates(
                cast(Sequence[Callable[[Any], object]], self._update_gates_after),
                update,
                target="update",
            )
        return update

    async def _pull_next_update(self, *, run_after_gates: bool) -> UpdateT:
        while True:
            if self._pending_mapped_updates:
                return await self._record_update(
                    self._pending_mapped_updates.pop(0),
                    run_after_gates=run_after_gates,
                )

            context_factories = self._pull_context_manager_factories
            update: UpdateT
            if not context_factories:
                if self._iterator is None:
                    stream = await self._get_stream()
                    self._iterator = stream.__aiter__()
                update = await self._iterator.__anext__()
            elif len(context_factories) == 1:
                with context_factories[0]():
                    if len(context_factories) == 1:
                        if self._iterator is None:
                            stream = await self._get_stream()
                            self._iterator = stream.__aiter__()
                        update = await self._iterator.__anext__()
                    else:
                        with contextlib.ExitStack() as stack:
                            context_index = 1
                            while context_index < len(context_factories):
                                stack.enter_context(context_factories[context_index]())
                                context_index += 1
                            if self._iterator is None:
                                stream = await self._get_stream()
                                self._iterator = stream.__aiter__()
                            update = await self._iterator.__anext__()
            else:
                with contextlib.ExitStack() as stack:
                    for factory in context_factories:
                        stack.enter_context(factory())
                    # Resolve the underlying stream inside the pull contexts so that any
                    # spans/contexts created during stream resolution (e.g. inner chat
                    # completion spans created on the first pull of a wrapped agent stream)
                    # inherit the active context (e.g. an outer agent invoke span).
                    if self._iterator is None:
                        stream = await self._get_stream()
                        self._iterator = stream.__aiter__()
                    update = await self._iterator.__anext__()
            if self._flat_map_update is not None:
                mapped_updates = self._flat_map_update(update)
                if isawaitable(mapped_updates):
                    mapped_updates = await mapped_updates
                self._pending_mapped_updates.extend(mapped_updates)
                continue
            if self._map_update is not None:
                update = self._map_update(update)  # type: ignore[assignment]
                if isawaitable(update):
                    update = await update
            return await self._record_update(update, run_after_gates=run_after_gates)

    async def _handle_stream_error(self, exc: BaseException) -> None:
        self._stream_error = exc
        try:
            await self._run_cleanup_hooks()
        finally:
            self._stream_error = None

    async def _run_release_hooks(self) -> None:
        for hook in self._release_hooks:
            result = hook()
            if isawaitable(result):
                await result

    async def _run_release_error_hooks(self, exc: BaseException) -> None:
        for hook in self._release_error_hooks:
            result = hook(exc)
            if isawaitable(result):
                await result

    async def _abort_buffered_materialization(self, exc: BaseException) -> None:
        self._stream_error = exc
        try:
            # close() also runs the hooks if releasing the iterator fails.
            await self.close(exc)
        finally:
            self._stream_error = None

    async def _prepare_final_result(self) -> None:
        if self._result_prepared:
            return

        inner_result: Any = None
        if self._wrap_inner:
            if self._inner_stream is None:
                await self._resolve_stream_with_pull_contexts()
            if self._inner_stream is None:
                raise RuntimeError("Inner stream not available")
            inner_result = await self._inner_stream.get_final_response()

        result: Any
        if self._finalizer is not None:
            result = self._finalizer(self._updates)
            if isawaitable(result):
                result = await result
        elif self._wrap_inner:
            result = inner_result
        else:
            result = list(self._updates)

        if self._result_gates_before:
            await self._run_gates(
                cast(Sequence[Callable[[Any], object]], self._result_gates_before),
                result,
                target="result",
            )
        if self._result_hooks:
            result, self._result_was_transformed = await self._apply_transforms(
                cast(Sequence[Callable[[Any], Any | Awaitable[Any | None] | None]], self._result_hooks),
                result,
            )
        else:
            self._result_was_transformed = False
        self._final_result = result
        self._result_prepared = True

    async def _complete_final_result(self) -> None:
        if self._finalized:
            return
        await self._prepare_final_result()
        if self._result_gates_after:
            await self._run_gates(
                cast(Sequence[Callable[[Any], object]], self._result_gates_after),
                self._final_result,
                target="result",
            )
        if self._terminal_result_transforms:
            terminal_result, transformed = await self._apply_transforms(
                cast(
                    Sequence[Callable[[Any], Any | Awaitable[Any | None] | None]],
                    self._terminal_result_transforms,
                ),
                self._final_result,
            )
            self._final_result = terminal_result
            self._result_was_transformed = self._result_was_transformed or transformed
        if self._terminal_result_gates:
            await self._run_gates(
                cast(Sequence[Callable[[Any], object]], self._terminal_result_gates),
                self._final_result,
                target="result",
            )
        self._finalized = True

    async def _finish_consumption(self) -> None:
        if not self._consumed:
            self._consumed = True
            await self._run_cleanup_hooks()
        await self._complete_final_result()

    async def _ensure_buffered_materialized(self) -> None:
        self._start_content_pipeline()
        if self._buffered_materialized:
            return
        if self._buffered_materialization_error is not None:
            raise self._buffered_materialization_error
        if self._buffered_materializing:
            raise RuntimeError("ResponseStream does not support concurrent buffered consumption.")

        self._buffered_materializing = True
        release_phase_started = False
        try:
            async with contextlib.AsyncExitStack() as stack:
                for factory in self._consumption_context_manager_factories:
                    manager = factory()
                    if isinstance(manager, contextlib.AbstractAsyncContextManager):
                        await stack.enter_async_context(manager)
                    else:
                        stack.enter_context(manager)

                self._buffered_candidate_updates = []
                while True:
                    try:
                        self._buffered_candidate_updates.append(await self._pull_next_update(run_after_gates=True))
                    except StopAsyncIteration:
                        break

                if not self._consumed:
                    self._consumed = True
                    await self._run_cleanup_hooks()
                await self._prepare_final_result()

            release_phase_started = True
            await self._complete_final_result()
            released_updates: list[UpdateT]
            needs_rederive = self._result_was_transformed or self._terminal_result_is_authoritative
            result_to_updates = self._terminal_result_to_updates or self._result_to_updates
            if needs_rederive:
                if result_to_updates is None:
                    raise RuntimeError(
                        "A buffered ResponseStream transform returned a replacement, but result_to_updates "
                        "was not configured."
                    )
                released_updates = list(result_to_updates(cast(FinalT, self._final_result)))
                for update in released_updates:
                    await self._run_gates(
                        cast(Sequence[Callable[[Any], object]], self._update_gates_after),
                        update,
                        target="update",
                    )
            else:
                released_updates = self._buffered_candidate_updates

            await self._run_release_hooks()
            self._buffered_output_updates = released_updates
            self._buffered_materialized = True
        except BaseException as exc:
            try:
                try:
                    if release_phase_started:
                        await self._run_release_error_hooks(exc)
                except Exception:
                    logger.warning("Stream error hook failed while handling an existing exception.", exc_info=True)
                finally:
                    try:
                        await self._abort_buffered_materialization(exc)
                    except Exception:
                        logger.warning(
                            "Buffered stream cleanup failed while handling an existing exception.", exc_info=True
                        )
            except BaseException as cleanup_exc:
                self._buffered_materialization_error = cleanup_exc
                raise
            self._buffered_materialization_error = exc
            raise
        finally:
            self._buffered_materializing = False

    def _close_target(self) -> AsyncIterable[UpdateT] | None:
        return self._iterator if self._iterator is not None else self._stream

    def _is_concurrent_access_error(self, exc: BaseException) -> bool:
        """A busy async generator rejects anext() and aclose() without terminating."""
        if not isinstance(exc, RuntimeError):
            return False
        # A RuntimeError from the generator's own finally block is terminal.
        # Follow mapped streams to check the generator itself.
        source: AsyncIterable[Any] | None = self._close_target()
        while isinstance(source, ResponseStream):
            source = source._close_target()
        return isasyncgen(source) and source.ag_running

    async def __anext__(self) -> UpdateT:
        self._start_content_pipeline()
        if not self._stream_updates:
            await self._ensure_buffered_materialized()
            if self._buffered_output_index >= len(self._buffered_output_updates):
                raise StopAsyncIteration
            update = self._buffered_output_updates[self._buffered_output_index]
            self._buffered_output_index += 1
            return update

        try:
            update = await self._pull_next_update(run_after_gates=True)
            if self._update_gates_before or self._update_gates_after:
                self._released_updates.append(update)
            return update
        except StopAsyncIteration:
            await self._finish_consumption()
            raise
        except BaseException as exc:
            # A competing get_final_response() must leave cleanup to the active pull.
            if self._is_concurrent_access_error(exc):
                raise
            # CancelledError must reach close() too: a cancel landing in an
            # async map/flat_map transform, hook, or gate otherwise leaves the
            # provider stream suspended until GC. Hooks run first because they
            # read self._stream_error, and close() would consume the one-shot
            # cleanup run without it. close() stays in finally so the provider
            # stream is released even when a hook raises. Ordinary cleanup
            # errors must not replace this failure; a new cancellation still propagates.
            try:
                await self._handle_stream_error(exc)
            except Exception:
                logger.warning("Stream cleanup hook failed while handling an existing exception.", exc_info=True)
            finally:
                try:
                    await self.close(exc)
                except Exception:
                    logger.warning("Stream cleanup failed while handling an existing exception.", exc_info=True)
            raise

    async def close(self, exc: BaseException | None = None) -> None:
        """Close the active iterator and run cleanup hooks.

        This method is idempotent and also closes nested ``ResponseStream`` wrappers.

        Args:
            exc: The error that ended the stream, recorded on this and nested streams while cleanup hooks run.
        """
        close_error: BaseException | None = None
        # A source that owns nested streams reads this while it closes, so it can forward the failure.
        previous_error = self._closing_error
        self._closing_error = exc
        try:
            source = self._close_target()
            if source is not None:
                if isinstance(source, ResponseStream):
                    await cast(ResponseStream[UpdateT, Any], source).close(exc)
                else:
                    close = getattr(source, "aclose", None)
                    if close is not None:
                        await close()
        except BaseException as error:
            close_error = error
            raise
        finally:
            self._closing_error = previous_error
            if close_error is None or not self._is_concurrent_access_error(close_error):
                try:
                    await self._finish_close(exc)
                except Exception:
                    if close_error is None:
                        raise
                    logger.warning("Stream cleanup hook failed after iterator close failed.", exc_info=True)

    async def _finish_close(self, exc: BaseException | None) -> None:
        self._consumed = True
        self._pending_mapped_updates.clear()
        if exc is None:
            await self._run_cleanup_hooks()
        else:
            await self._handle_stream_error(exc)

    async def _resolve_stream_with_pull_contexts(self) -> AsyncIterable[UpdateT]:
        """Resolve the underlying stream while activating any registered pull context managers.

        Used by ``__await__`` and ``get_final_response`` so that any spans/contexts created
        during stream resolution (e.g. when the source is an Awaitable that internally
        creates child telemetry spans) inherit the same active context as iterator pulls.
        ``__anext__`` resolves the stream inside its own ExitStack and so calls ``_get_stream``
        directly.
        """
        if self._stream is not None:
            return await self._get_stream()
        with contextlib.ExitStack() as stack:
            for factory in self._pull_context_manager_factories:
                stack.enter_context(factory())
            return await self._get_stream()

    def __await__(self) -> Any:
        async def _wrap() -> ResponseStream[UpdateT, FinalT]:
            await self._resolve_stream_with_pull_contexts()
            return self

        return _wrap().__await__()

    async def get_final_response(self) -> FinalT:
        """Get the final response by applying the finalizer to all collected updates.

        If a finalizer is configured, it receives the list of updates and returns the final type.
        Result hooks are then applied in order to transform the result.

        If no finalizer is configured, returns the collected updates as Sequence[UpdateT].

        For wrapped streams (created via .map() or .from_awaitable()):
        - The inner stream's finalizer is called first to produce the inner final result.
        - The inner stream's result_hooks are then applied to that inner result.
        - The outer stream's finalizer is called to convert the outer (mapped) updates to the final type.
        - The outer stream's result_hooks are then applied to transform the outer result.

        This ensures that post-processing hooks registered on the inner stream (e.g., context
        provider notifications) are still executed even when the stream is wrapped/mapped.
        """
        if not self._stream_updates:
            if self._buffered_materializing and self._consumed:
                await self._prepare_final_result()
                return self._final_result  # type: ignore[return-value]
            try:
                await self._ensure_buffered_materialized()
            except Exception:
                if not self._return_final_after_buffer_release_error or not self._finalized:
                    raise
            return self._final_result  # type: ignore[return-value]

        if not self._finalized and not self._consumed:
            async for _ in self:
                pass

        if not self._finalized:
            await self._complete_final_result()
        return self._final_result  # type: ignore[return-value]

    def _ensure_content_configuration_mutable(self) -> None:
        if self._content_pipeline_started:
            raise RuntimeError("Cannot change ResponseStream gates or buffering after consumption has started.")

    @staticmethod
    def _validate_gate_phase(phase: Literal["before_transform", "after_transform"]) -> None:
        if phase not in {"before_transform", "after_transform"}:
            raise ValueError(f"Unknown gate phase: {phase}.")

    def with_update_gate(
        self,
        gate: Callable[[UpdateT], object],
        *,
        phase: Literal["before_transform", "after_transform"] = "after_transform",
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a blocking gate for streamed updates."""
        self._ensure_content_configuration_mutable()
        self._validate_gate_phase(phase)
        gates = self._update_gates_before if phase == "before_transform" else self._update_gates_after
        gates.append(gate)
        return self

    def with_result_gate(
        self,
        gate: Callable[[FinalT], object],
        *,
        phase: Literal["before_transform", "after_transform"] = "after_transform",
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a blocking gate for the finalized result.

        The gate runs at finalization. On a stream that is not buffered the consumer has
        already received the updates by then, so a gate that raises cannot hold them back;
        call ``buffer_updates()`` to hold updates until the gates pass.
        """
        self._ensure_content_configuration_mutable()
        self._validate_gate_phase(phase)
        gates = self._result_gates_before if phase == "before_transform" else self._result_gates_after
        gates.append(gate)
        return self

    def with_update_transform(
        self,
        hook: Callable[[UpdateT], UpdateT | Awaitable[UpdateT | None] | None],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a transform executed for each update during iteration."""
        if self._content_hooks_sealed:
            raise RuntimeError(
                "Cannot register an update transform: content is sealed after gated or buffered consumption starts."
            )
        self._transform_hooks.append(hook)
        return self

    def with_result_transform(
        self,
        hook: Callable[[FinalT], FinalT | Awaitable[FinalT | None] | None],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a transform executed after finalization."""
        if self._content_hooks_sealed:
            raise RuntimeError(
                "Cannot register a result transform: content is sealed after gated or buffered consumption starts."
            )
        self._result_hooks.append(hook)
        self._result_prepared = False
        self._finalized = False
        self._final_result = None
        return self

    def with_transform_hook(
        self,
        hook: Callable[[UpdateT], UpdateT | Awaitable[UpdateT | None] | None],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register an update transform using the legacy hook name."""
        return self.with_update_transform(hook)

    def with_result_hook(
        self,
        hook: Callable[[FinalT], FinalT | Awaitable[FinalT | None] | None],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a result transform using the legacy hook name."""
        return self.with_result_transform(hook)

    def buffer_updates(
        self,
        *,
        result_to_updates: Callable[[FinalT], Sequence[UpdateT]] | None = None,
    ) -> ResponseStream[UpdateT, FinalT]:
        """Hold updates until finalization and all configured gates succeed."""
        self._ensure_content_configuration_mutable()
        self._stream_updates = False
        if result_to_updates is not None:
            self._result_to_updates = result_to_updates
        return self

    def with_cleanup_hook(
        self,
        hook: Callable[[], Awaitable[None] | None],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a cleanup hook executed after stream consumption (before finalizer)."""
        self._cleanup_hooks.append(hook)
        return self

    def with_pull_context_manager(
        self,
        cm_factory: Callable[[], contextlib.AbstractContextManager[Any]],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a context manager factory invoked around each underlying iterator pull.

        The factory is called once per ``__anext__`` and the returned context manager wraps
        the await of the underlying iterator. This is useful for state that needs to be
        active while the inner async work runs - for example, attaching an OpenTelemetry
        span to the current context so child spans created by inner code (HTTP clients,
        tool execution) are correctly parented.

        Because the context manager is entered and exited within the same ``__anext__``
        invocation, attach/detach style operations remain symmetric in the same async
        context regardless of where the stream is iterated.
        """
        self._pull_context_manager_factories.append(cm_factory)
        return self

    def with_consumption_context_manager(
        self,
        cm_factory: Callable[
            [],
            contextlib.AbstractContextManager[Any] | contextlib.AbstractAsyncContextManager[Any],
        ],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a context manager around complete buffered consumption and finalization."""
        self._ensure_content_configuration_mutable()
        self._consumption_context_manager_factories.append(cm_factory)
        return self

    def _with_terminal_result_transform(
        self,
        transform: Callable[[FinalT], FinalT | Awaitable[FinalT | None] | None],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a framework-owned transform after all composable result stages."""
        self._ensure_content_configuration_mutable()
        self._terminal_result_transforms.append(transform)
        return self

    def _with_terminal_result_gate(
        self,
        gate: Callable[[FinalT], object],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a framework-owned gate after terminal result transforms."""
        self._ensure_content_configuration_mutable()
        self._terminal_result_gates.append(gate)
        return self

    def _with_terminal_result_to_updates(
        self,
        result_to_updates: Callable[[FinalT], Sequence[UpdateT]],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Bind the trusted converter used after terminal enforcement transforms content."""
        self._ensure_content_configuration_mutable()
        self._terminal_result_to_updates = result_to_updates
        return self

    def _with_authoritative_terminal_result(self) -> ResponseStream[UpdateT, FinalT]:
        """Require buffered release updates to be derived from the terminal result."""
        self._ensure_content_configuration_mutable()
        self._terminal_result_is_authoritative = True
        return self

    def _with_release_hook(
        self,
        hook: Callable[[], Awaitable[None] | None],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a framework-owned hook after release updates pass every gate."""
        self._ensure_content_configuration_mutable()
        self._release_hooks.append(hook)
        return self

    def _with_release_error_hook(
        self,
        hook: Callable[[BaseException], Awaitable[None] | None],
    ) -> ResponseStream[UpdateT, FinalT]:
        """Register a framework-owned hook for terminal enforcement or release failures."""
        self._ensure_content_configuration_mutable()
        self._release_error_hooks.append(hook)
        return self

    async def _run_cleanup_hooks(self) -> None:
        if self._cleanup_run:
            return
        self._cleanup_run = True
        for hook in self._cleanup_hooks:
            result = hook()
            if isawaitable(result):
                await result

    @property
    def updates(self) -> Sequence[UpdateT]:
        if not self._stream_updates:
            return self._buffered_output_updates
        if self._update_gates_before or self._update_gates_after:
            return self._released_updates
        return self._updates


# region ChatOptions


class ToolMode(TypedDict, total=False):
    """Tool choice mode for the chat options.

    Fields:
        mode: One of "auto", "required", or "none".
        required_function_name: Optional function name when `mode == "required"`.
        allowed_tools: Optional list of tool names when `mode` is `"auto"` or `"required"`.
    """

    mode: Literal["auto", "required", "none"]
    required_function_name: str
    allowed_tools: list[str]


# region TypedDict-based Chat Options


class _ChatOptionsBase(TypedDict, total=False):
    """Common request settings for AI services as a TypedDict.

    All fields are optional (total=False) to allow partial specification.
    Provider-specific TypedDicts extend this with additional options.

    These options represent the common denominator across chat providers.
    Individual implementations may raise errors for unsupported options.

    Examples:
        .. code-block:: python

            from agent_framework import ChatOptions, ToolMode

            # Type-safe options
            options: ChatOptions = {
                "temperature": 0.7,
                "max_tokens": 1000,
                "model": "gpt-4",
            }

            # With tools
            options_with_tools: ChatOptions = {
                "model": "gpt-4",
                "tool_choice": "auto",
                "temperature": 0.7,
            }

            # Used with Unpack for function signatures
            # async def get_response(self, **options: Unpack[ChatOptions]) -> ChatResponse:
    """

    # Model selection
    model: str
    # Generation parameters
    temperature: float
    top_p: float
    max_tokens: int
    stop: str | Sequence[str]
    seed: int
    logit_bias: dict[str | int, float]

    # Penalty parameters
    frequency_penalty: float
    presence_penalty: float

    # Tool configuration (forward reference to avoid circular import)
    tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None
    tool_choice: ToolMode | Literal["auto", "required", "none"]
    allow_multiple_tool_calls: bool

    # Response configuration
    response_format: type[BaseModel] | Mapping[str, Any] | None

    # Metadata
    metadata: dict[str, Any]
    user: str
    store: bool
    conversation_id: str

    # System/instructions
    instructions: str


if TYPE_CHECKING:

    class ChatOptions(_ChatOptionsBase, Generic[ResponseModelT], total=False):
        response_format: type[ResponseModelT] | Mapping[str, Any] | None  # type: ignore[misc]

else:
    ChatOptions = _ChatOptionsBase


# region Chat Options Utility Functions


async def validate_chat_options(options: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize chat options dictionary.

    Validates numeric constraints and converts types as needed.

    Args:
        options: The options dictionary to validate.

    Returns:
        The validated and normalized options dictionary.

    Raises:
        ValueError: If any option value is invalid.

    Examples:
        .. code-block:: python

            from agent_framework import validate_chat_options

            options = await validate_chat_options({
                "temperature": 0.7,
                "max_tokens": 1000,
            })
    """
    result = dict(options)  # Make a copy

    # Validate numeric constraints
    if (freq_pen := result.get("frequency_penalty")) is not None:
        if not (-2.0 <= freq_pen <= 2.0):
            raise ValueError("frequency_penalty must be between -2.0 and 2.0")
        result["frequency_penalty"] = float(freq_pen)

    if (pres_pen := result.get("presence_penalty")) is not None:
        if not (-2.0 <= pres_pen <= 2.0):
            raise ValueError("presence_penalty must be between -2.0 and 2.0")
        result["presence_penalty"] = float(pres_pen)

    if (temp := result.get("temperature")) is not None:
        if not (0.0 <= temp <= 2.0):
            raise ValueError("temperature must be between 0.0 and 2.0")
        result["temperature"] = float(temp)

    if (top_p := result.get("top_p")) is not None:
        if not (0.0 <= top_p <= 1.0):
            raise ValueError("top_p must be between 0.0 and 1.0")
        result["top_p"] = float(top_p)

    if (max_tokens := result.get("max_tokens")) is not None and max_tokens <= 0:
        raise ValueError("max_tokens must be greater than 0")

    # Validate and normalize tools
    if "tools" in result:
        result["tools"] = await validate_tools(result["tools"])

    return result


def normalize_tools(
    tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None,
) -> list[ToolTypes]:
    """Normalize tools into a list.

    Converts callables to FunctionTool objects and preserves existing tool objects.

    Args:
        tools: Tools to normalize - can be a single tool, callable, or sequence.

    Returns:
        Normalized list of tools.

    Examples:
        .. code-block:: python

            from agent_framework import normalize_tools, tool


            @tool
            def my_tool(x: int) -> int:
                return x * 2


            # Single tool
            tools = normalize_tools(my_tool)

            # List of tools
            tools = normalize_tools([my_tool])
    """
    from ._tools import normalize_tools as _normalize_tools

    return _normalize_tools(tools)


async def validate_tools(
    tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None,
) -> list[ToolTypes]:
    """Validate and normalize tools into a list.

    Converts callables to FunctionTool objects, expands MCP tools to their constituent
    functions (connecting them if needed), while preserving non-callable tool objects.

    Args:
        tools: Tools to validate - can be a single tool, callable, or sequence.

    Returns:
        Normalized list of tools, or None if no tools provided.

    Examples:
        .. code-block:: python

            from agent_framework import validate_tools, tool


            @tool
            def my_tool(x: int) -> int:
                return x * 2


            # Single tool
            tools = await validate_tools(my_tool)

            # List of tools
            tools = await validate_tools([my_tool])
    """
    # Use normalize_tools for common sync logic (converts callables to FunctionTool)
    normalized = normalize_tools(tools)

    # Handle MCP tool expansion (async-only)
    final_tools: list[ToolTypes] = []
    for tool_ in normalized:
        # Import MCPTool here to avoid circular imports
        from ._mcp import MCPTool

        if isinstance(tool_, MCPTool):
            # Expand MCP tools to their constituent functions
            if not tool_.is_connected:
                await tool_.connect()
            final_tools.extend(tool_.functions)
        else:
            final_tools.append(tool_)

    return final_tools


def validate_tool_mode(
    tool_choice: ToolMode | Literal["auto", "required", "none"] | None,
) -> ToolMode | None:
    """Validate and normalize tool_choice to a ToolMode dict.

    Args:
        tool_choice: The tool choice value to validate.

    Returns:
        A ToolMode dict (contains keys: "mode", and optionally
        "required_function_name" or "allowed_tools"), or ``None`` when not provided.

    Raises:
        ContentError: If the tool_choice string is invalid.
    """
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        if tool_choice not in ("auto", "required", "none"):
            raise ContentError(f"Invalid tool choice: {tool_choice}")
        return {"mode": tool_choice}
    if "mode" not in tool_choice:
        raise ContentError("tool_choice dict must contain 'mode' key")
    if tool_choice["mode"] not in ("auto", "required", "none"):
        raise ContentError(f"Invalid tool choice: {tool_choice['mode']}")
    if tool_choice["mode"] != "required" and "required_function_name" in tool_choice:
        raise ContentError("tool_choice with mode other than 'required' cannot have 'required_function_name'")
    if tool_choice["mode"] not in ("auto", "required") and "allowed_tools" in tool_choice:
        raise ContentError("tool_choice 'allowed_tools' is only valid when mode is 'auto' or 'required'")
    if "allowed_tools" in tool_choice:
        allowed_tools = tool_choice["allowed_tools"]
        if isinstance(allowed_tools, str) or not isinstance(allowed_tools, Sequence):
            raise ContentError("tool_choice 'allowed_tools' must be a non-string sequence of strings")
        if not all(isinstance(tool_name, str) for tool_name in allowed_tools):
            raise ContentError("tool_choice 'allowed_tools' must contain only strings")
        normalized_tool_choice = dict(tool_choice)
        normalized_tool_choice["allowed_tools"] = list(allowed_tools)
        return cast(ToolMode, normalized_tool_choice)
    return tool_choice


def _append_instructions(
    base: str | Mapping[str, Any] | Sequence[Any] | None,
    addition: str | Mapping[str, Any] | Sequence[Any] | None,
) -> str | Mapping[str, Any] | Sequence[Any] | None:
    """Append instructions to existing instructions without discarding their structure.

    ``instructions`` is declared as ``str`` on :class:`ChatOptions`, but chat clients may widen it to a
    provider-native structured form, such as a sequence of typed instruction blocks. Combining such a
    value with string formatting would coerce it to its ``repr``, silently turning structured metadata
    into literal text, so a non-string base is extended element-wise instead.

    The addition is always placed after the existing instructions, so the leading portion stays
    unchanged for providers that treat it as a stable, structure-sensitive prefix.

    Args:
        base: The existing instructions, if any.
        addition: The instructions to append, if any.

    Returns:
        The combined instructions, preserving the structure of ``base`` when it is not a string.
    """
    if not base:
        return addition
    if not addition:
        return base
    if isinstance(base, str) and isinstance(addition, str):
        return f"{base}\n{addition}"
    combined: list[Any] = [base] if isinstance(base, (str, Mapping)) else list(base)
    combined.extend([addition] if isinstance(addition, (str, Mapping)) else addition)
    return combined


def _wrap_plain_callables_once(tools: Any, wrapped: dict[object, Any]) -> Any:
    """Wrap each plain callable in ``tools`` in a FunctionTool, reusing the wrapper for a repeated callable."""
    from ._mcp import MCPTool
    from ._tools import FunctionTool
    from ._tools import tool as make_tool

    if isinstance(tools, (str, bytes, bytearray, Mapping)) or not isinstance(tools, Sequence):
        tools = [tools]
    items: list[Any] = []
    for item in cast(Sequence[Any], tools):
        if callable(item) and not isinstance(item, (FunctionTool, MCPTool, dict)):
            # Every `obj.method` access is a new object, so key bound methods by instance and function
            key = (id(item.__self__), id(item.__func__)) if ismethod(item) else id(item)
            if key not in wrapped:
                wrapped[key] = make_tool(item)
            item = wrapped[key]
        items.append(item)
    return items


def merge_chat_options(
    base: dict[str, Any] | None,
    override: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge two chat options dictionaries.

    Values from override take precedence over base.
    Lists and dicts are combined (not replaced).
    Instructions are concatenated with newlines.

    Args:
        base: The base options dictionary.
        override: The override options dictionary.

    Returns:
        A new merged options dictionary.

    Examples:
        .. code-block:: python

            from agent_framework import merge_chat_options

            base = {"temperature": 0.5, "model": "gpt-4"}
            override = {"temperature": 0.7, "max_tokens": 1000}
            merged = merge_chat_options(base, override)
            # {"temperature": 0.7, "model": "gpt-4", "max_tokens": 1000}
    """
    if not base:
        return dict(override) if override else {}
    if not override:
        return dict(base)

    result: dict[str, Any] = {}

    # Copy base values (shallow copy for simple values, dict copy for dicts)
    for key, value in base.items():
        if isinstance(value, dict):
            result[key] = dict(value)  # type: ignore[reportUnknownArgumentType]
        elif isinstance(value, list):
            result[key] = list(value)  # type: ignore[reportUnknownArgumentType]
        else:
            result[key] = value

    # Apply overrides
    for key, value in override.items():
        if value is None:
            continue

        if key == "instructions":
            # Concatenate instructions, preserving provider-native structured values
            result["instructions"] = _append_instructions(result.get("instructions"), value)
        elif key == "tools":
            # Merge tools lists
            base_tools = result.get("tools")
            if base_tools and value:
                # Add tools that aren't already present. normalize_tools wraps a plain
                # callable in a new FunctionTool each time, so wrap each plain function
                # once here and the same function given on both sides is one tool.
                wrapped: dict[object, Any] = {}
                merged_tools = normalize_tools(_wrap_plain_callables_once(base_tools, wrapped))
                for tool in normalize_tools(_wrap_plain_callables_once(value, wrapped)):
                    if tool not in merged_tools:
                        merged_tools.append(tool)
                result["tools"] = merged_tools
            elif value:
                result["tools"] = value if isinstance(value, list) else [value]
        elif key in ("logit_bias", "metadata", "additional_properties"):
            # Merge dicts
            base_dict = result.get(key)
            if base_dict and isinstance(base_dict, dict) and isinstance(value, dict):
                result[key] = {**base_dict, **value}
            elif value:
                result[key] = dict(cast(Mapping[Any, Any], value)) if isinstance(value, dict) else value
        elif key == "tool_choice":
            # tool_choice from override takes precedence
            result["tool_choice"] = value if value else result.get("tool_choice")
        elif key == "response_format":
            # response_format from override takes precedence if set
            result["response_format"] = value
        else:
            # Simple override
            result[key] = value

    return result


# region Embedding Types


class EmbeddingGenerationOptions(TypedDict, total=False):
    """Common request settings for embedding generation.

    All fields are optional (total=False) to allow partial specification.
    Provider-specific TypedDicts extend this with additional options.

    Examples:
        .. code-block:: python

            from agent_framework import EmbeddingGenerationOptions

            options: EmbeddingGenerationOptions = {
                "model": "text-embedding-3-small",
                "dimensions": 1536,
            }
    """

    model: str
    dimensions: int


class Embedding(Generic[EmbeddingT]):
    """A single embedding vector with metadata.

    Generic over the embedding vector type, e.g. ``Embedding[list[float]]``,
    ``Embedding[list[int]]``, or ``Embedding[bytes]``.

    Args:
        vector: The embedding vector data.
        model: The model used to generate this embedding.
        dimensions: Explicit dimension count (computed from vector length if omitted).
        created_at: Timestamp of when the embedding was generated.
        additional_properties: Additional metadata.

    Examples:
        .. code-block:: python

            from agent_framework import Embedding

            embedding = Embedding(
                vector=[0.1, 0.2, 0.3],
                model="text-embedding-3-small",
            )
            assert embedding.dimensions == 3
    """

    def __init__(
        self,
        vector: EmbeddingT,
        *,
        model: str | None = None,
        dimensions: int | None = None,
        created_at: datetime | None = None,
        additional_properties: dict[str, Any] | None = None,
    ) -> None:
        self.vector = vector
        self._dimensions = dimensions
        self.model = model
        self.created_at = created_at
        self.additional_properties = (
            _restore_compaction_annotation_in_additional_properties(additional_properties) or {}
        )

    @property
    def dimensions(self) -> int | None:
        """Return the number of dimensions in the embedding vector.

        Uses the explicitly provided value if set, otherwise computes from vector length.
        """
        if self._dimensions is not None:
            return self._dimensions
        if isinstance(self.vector, Sized) and not isinstance(self.vector, str):
            return len(cast(Sized, self.vector))
        return None


EmbeddingOptionsT = TypeVar(
    "EmbeddingOptionsT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="EmbeddingGenerationOptions",
)


class GeneratedEmbeddings(list[Embedding[EmbeddingT]], Generic[EmbeddingT, EmbeddingOptionsT]):
    """A list of generated embeddings with usage metadata.

    Extends list for direct iteration and indexing.
    Generic over both the embedding vector type and the options type used for generation.

    Args:
        embeddings: Sequence of Embedding objects.
        options: The options used to generate these embeddings.
        usage: Token usage information (e.g. prompt_tokens, total_tokens).
        additional_properties: Additional metadata.

    Examples:
        .. code-block:: python

            from agent_framework import Embedding, GeneratedEmbeddings

            embeddings = GeneratedEmbeddings(
                [Embedding(vector=[0.1, 0.2]), Embedding(vector=[0.3, 0.4])],
                usage={"prompt_tokens": 10, "total_tokens": 10},
            )
            assert len(embeddings) == 2
            assert embeddings.usage["prompt_tokens"] == 10
    """

    def __init__(
        self,
        embeddings: Iterable[Embedding[EmbeddingT]] | None = None,
        *,
        options: EmbeddingOptionsT | None = None,
        usage: UsageDetails | None = None,
        additional_properties: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(embeddings or [])
        self.options = options
        self.usage = usage
        self.additional_properties = (
            _restore_compaction_annotation_in_additional_properties(additional_properties) or {}
        )


# endregion
