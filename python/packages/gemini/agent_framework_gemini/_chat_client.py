# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import base64
import json
import logging
import sys
from collections import OrderedDict
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping, Sequence
from typing import Any, ClassVar, Generic, TypedDict, cast
from uuid import uuid4

from agent_framework import (
    BaseChatClient,
    ChatAndFunctionMiddlewareTypes,
    ChatMiddlewareLayer,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    FinishReason,
    FinishReasonLiteral,
    FunctionInvocationConfiguration,
    FunctionInvocationLayer,
    FunctionTool,
    Message,
    ResponseStream,
    UsageDetails,
    detect_media_type_from_base64,
    validate_tool_mode,
)
from agent_framework._settings import SecretString
from agent_framework._telemetry import mark_feature_used
from agent_framework._types import _get_data_bytes, _get_data_bytes_as_str  # type: ignore[reportPrivateUsage]
from agent_framework.exceptions import (
    AgentFrameworkException,
    ChatClientException,
    ChatClientInvalidAuthException,
    ChatClientInvalidRequestException,
    ContentError,
    ResponseInvalidatedException,
)
from agent_framework.observability import ChatTelemetryLayer
from google import genai
from google.auth.credentials import Credentials
from google.genai import types
from google.genai.errors import APIError as GenAIAPIError
from pydantic import BaseModel

from ._feature_usage import FeatureIndex
from ._sdk_client import (
    GoogleGeminiSettings,
    create_genai_client,
    load_gemini_settings,
)

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover

if sys.version_info >= (3, 12):
    from typing import override  # pragma: no cover
else:
    from typing_extensions import override  # pragma: no cover


logger = logging.getLogger("agent_framework.gemini")

__all__ = [
    "GeminiChatClient",
    "GeminiChatOptions",
    "GoogleGeminiSettings",
    "RawGeminiChatClient",
    "ThinkingConfig",
]

ResponseModelT = TypeVar("ResponseModelT", bound=BaseModel | None, default=None)


def _wrap_gemini_error(ex: Exception) -> ChatClientException:
    """Translate a raw google-genai failure into the framework's ChatClientException hierarchy.

    google-genai ``APIError`` instances are classified by HTTP status (401/403 -> auth, other
    4xx -> invalid request), matching the Mistral client. Anything else - transport errors,
    Vertex credential-refresh failures, unexpected SDK exceptions - is still wrapped as a
    generic ``ChatClientException`` so callers catching that base type never see a raw
    provider exception leak through.
    """
    if isinstance(ex, GenAIAPIError):
        code = getattr(ex, "code", None)
        if code in (401, 403):
            return ChatClientInvalidAuthException(f"Gemini authentication failed: {ex}", inner_exception=ex)
        if isinstance(code, int) and 400 <= code < 500:
            return ChatClientInvalidRequestException(f"Invalid Gemini request: {ex}", inner_exception=ex)
    return ChatClientException(f"Gemini chat request failed: {ex}", inner_exception=ex)


def _supports_multimodal_function_responses(model: str | None) -> bool:
    """Return whether the configured Gemini model documents multimodal function responses."""
    model_name = (model or "").rsplit("/", 1)[-1].casefold()
    if not model_name.startswith("gemini-"):
        return False

    major_version = model_name.removeprefix("gemini-").split("-", 1)[0].split(".", 1)[0]
    return major_version.isdecimal() and int(major_version) >= 3


_GEMINI_FUNCTION_RESPONSE_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})


# region Options & Settings


class ThinkingConfig(TypedDict, total=False):
    """Extended thinking configuration for Gemini models.

    Attributes:
        include_thoughts: Whether to include thought summaries in the response. Thought summaries
            are condensed representations of the model's internal reasoning and appear as response
            parts where ``part.thought`` is ``True``. When set, the framework surfaces these parts
            as ``text_reasoning`` content in ``ChatResponse.contents``.
        thinking_budget: Token budget for Gemini 2.5 models. Set to ``0`` to disable
            thinking or ``-1`` to enable a dynamic budget.
        thinking_level: Thinking level for Gemini 2.5 models and later. One of
            ``ThinkingLevel.THINKING_LEVEL_UNSPECIFIED`` (default), ``ThinkingLevel.MINIMAL``,
            ``ThinkingLevel.LOW``, ``ThinkingLevel.MEDIUM``, or ``ThinkingLevel.HIGH``.
    """

    include_thoughts: bool
    thinking_budget: int
    thinking_level: types.ThinkingLevel


class GeminiChatOptions(ChatOptions[ResponseModelT], Generic[ResponseModelT], total=False):
    """Google Gemini API-specific chat options.

    Extends ``ChatOptions`` with Gemini-specific fields. Standard options are mapped to their
    ``GenerateContentConfig`` equivalents; Gemini-specific fields are declared below.

    Only text output is supported for now. Other modalities may be added later.

    See: https://ai.google.dev/api/generate-content#generationconfig

    Inherited fields from ``ChatOptions``:
        model: Model to use for this call (e.g. ``"gemini-2.5-flash"``).
        temperature: Controls randomness. Higher values produce more varied output.
        max_tokens: Maximum number of tokens to generate (``maxOutputTokens``).
        top_p: Nucleus sampling cutoff. Only tokens within the top-p probability mass are considered.
        stop: One or more sequences that stop generation when encountered (``stopSequences``).
        seed: Fixed seed for reproducible outputs.
        frequency_penalty: Reduces repetition by penalising tokens that appear frequently.
        presence_penalty: Reduces repetition by penalising tokens that have already appeared.
        tools: Function tools the model may call. Accepts ``FunctionTool`` instances, plain callables,
            or ``types.Tool`` objects returned by ``get_code_interpreter_tool``, ``get_web_search_tool``,
            ``get_mcp_tool``, ``get_file_search_tool``, or ``get_maps_grounding_tool``.
        tool_choice: How the model picks a tool. One of ``'auto'``, ``'none'``, or ``'required'``.
        response_format: Pydantic model type or JSON schema mapping for structured JSON output.
            The response text is parsed and exposed via ``ChatResponse.value``.
        instructions: Extra system-level instructions prepended to the system message.

    Not supported, and passing these raises a type error:
        - ``logit_bias``
        - ``allow_multiple_tool_calls``
        - ``store``
        - ``user``
        - ``metadata``
        - ``conversation_id``
    """

    # Gemini's GenerationConfig options
    response_schema: dict[str, Any]
    """Raw JSON schema dict for structured output (alternative to ``response_format``).
    Sets ``response_mime_type`` to ``'application/json'`` and passes the schema directly."""

    top_k: int
    """Top-K sampling: limits token selection to the K most probable tokens."""

    thinking_config: ThinkingConfig
    """Extended thinking configuration. See ``ThinkingConfig`` for available fields."""

    # Unsupported base options. Override with None to indicate not supported
    logit_bias: None  # type: ignore[misc]
    """Not supported in the Gemini API."""

    allow_multiple_tool_calls: None  # type: ignore[misc]
    """Not supported. Gemini handles parallel tool calls automatically."""

    store: None  # type: ignore[misc]
    """Not supported in the Gemini API."""

    user: None  # type: ignore[misc]
    """Not supported in the Gemini API."""

    metadata: None  # type: ignore[misc]
    """Not supported in the Gemini API."""

    conversation_id: None  # type: ignore[misc]
    """Not supported in the Gemini API."""


GeminiChatOptionsT = TypeVar("GeminiChatOptionsT", bound=TypedDict, default="GeminiChatOptions", covariant=True)  # type: ignore[valid-type]


# endregion


_DEFAULT_MAX_THOUGHT_SIGNATURES = 256


# Keys mapping to a different GenerateContentConfig field name
_OPTION_TRANSLATIONS: dict[str, str] = {
    "max_tokens": "max_output_tokens",
    "stop": "stop_sequences",
}

# Keys handled with dedicated logic, not via the generic passthrough
_OPTION_EXPLICIT_KEYS: frozenset[str] = frozenset({
    "tools",
    "tool_choice",
    "response_format",
    "response_schema",
    "thinking_config",
})

# Keys consumed upstream and not forwarded to GenerateContentConfig
_OPTION_CONSUMED_KEYS: frozenset[str] = frozenset({
    "model",
    "instructions",
})

_OPTION_EXCLUDE_KEYS: frozenset[str] = _OPTION_EXPLICIT_KEYS | _OPTION_CONSUMED_KEYS

_JSON_SCHEMA_TYPES: frozenset[str] = frozenset({
    "array",
    "boolean",
    "integer",
    "null",
    "number",
    "object",
    "string",
})

_JSON_SCHEMA_KEYWORDS: frozenset[str] = frozenset({
    "$defs",
    "additionalProperties",
    "allOf",
    "anyOf",
    "enum",
    "items",
    "oneOf",
    "properties",
    "required",
    "type",
})

_FINISH_REASON_MAP: dict[str, FinishReasonLiteral] = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "LANGUAGE": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "IMAGE_SAFETY": "content_filter",
    "IMAGE_PROHIBITED_CONTENT": "content_filter",
    "IMAGE_RECITATION": "content_filter",
    "MALFORMED_FUNCTION_CALL": "tool_calls",
    "UNEXPECTED_TOOL_CALL": "tool_calls",
}

# Gemini finish reasons that flag the candidate content or report it as malformed. Local function calls from such a
# candidate must not execute.
_INVALIDATING_FINISH_REASONS: frozenset[str] = frozenset({
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "MALFORMED_FUNCTION_CALL",
    "MALFORMED_RESPONSE",
})


def _has_local_function_call(contents: Sequence[Content]) -> bool:
    return any(
        content.type == "function_call" and not content.informational_only and not content.hosted
        for content in contents
    )


def _raise_for_invalidating_response(response: types.GenerateContentResponse) -> None:
    candidate = response.candidates[0] if response.candidates else None
    finish_reason = candidate.finish_reason.name if candidate and candidate.finish_reason else None
    if finish_reason in _INVALIDATING_FINISH_REASONS:
        raise ResponseInvalidatedException(
            f"Gemini invalidated partial response output with finish reason {finish_reason!r}; "
            "local function calls must not execute."
        )
    # A blocked continuation can keep an earlier candidate without a finish reason, or arrive without a candidate.
    if finish_reason is None and response.prompt_feedback and response.prompt_feedback.block_reason:
        block_reason = response.prompt_feedback.block_reason
        block_reason_name = getattr(block_reason, "name", block_reason)
        raise ResponseInvalidatedException(
            f"Gemini blocked the prompt with block reason {block_reason_name!r}; local function calls must not execute."
        )


class RawGeminiChatClient(
    BaseChatClient[GeminiChatOptionsT],
    Generic[GeminiChatOptionsT],
):
    """A raw Gemini chat client for Gemini Developer API or Vertex AI.

    Use this when you want full control over the request pipeline. For instance, to opt out of
    telemetry, use custom middleware, or compose your own layers. If you want the full-featured
    client with batteries included, use `GeminiChatClient` instead.
    """

    OTEL_PROVIDER_NAME: ClassVar[str] = "gcp.gemini"

    def __init__(
        self,
        *,
        api_key: str | SecretString | None = None,
        model: str | None = None,
        enterprise: bool | None = None,
        vertexai: bool | None = None,
        project: str | None = None,
        location: str | None = None,
        credentials: Credentials | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
        client: genai.Client | None = None,
        additional_properties: dict[str, Any] | None = None,
        max_tracked_thought_signatures: int = _DEFAULT_MAX_THOUGHT_SIGNATURES,
    ) -> None:
        """Create a raw Gemini chat client.

        Args:
            api_key: Gemini Developer API key. Falls back to ``GOOGLE_API_KEY``.
            model: Default model identifier. Falls back to ``GOOGLE_MODEL``.
            enterprise: Whether to use Gemini Enterprise Agent Platform. Falls back to
                ``GOOGLE_GENAI_USE_ENTERPRISE``.
            vertexai: Legacy alias for ``enterprise``. Falls back to
                ``GOOGLE_GENAI_USE_VERTEXAI`` when not passed explicitly.
            project: Google Cloud project ID for Vertex AI. Falls back to environment settings,
                using ``GOOGLE_CLOUD_PROJECT`` when not passed explicitly.
            location: Vertex AI location. Falls back to environment settings, preferring
                using ``GOOGLE_CLOUD_LOCATION`` when not passed explicitly.
            credentials: Google Cloud credentials for Vertex AI. When omitted, the SDK can use
                Application Default Credentials.
            env_file_path: Path to a ``.env`` file for credential loading.
            env_file_encoding: Encoding for the ``.env`` file.
            client: Pre-built ``genai.Client`` instance. When provided, it is used as-is: the API key,
                project, and location arguments and connection environment settings are not read.
                ``GOOGLE_MODEL`` still applies. Explicit mode arguments only apply when the client does not
                expose its own mode.
            additional_properties: Extra properties stored on the client instance.
            max_tracked_thought_signatures: Maximum number of Gemini 3 thought signatures retained
                for replay, keyed by call ID. Least-recently-used entries are evicted beyond this.

        Raises:
            ValueError: If ``max_tracked_thought_signatures`` is less than 1.
        """
        if max_tracked_thought_signatures < 1:
            raise ValueError("max_tracked_thought_signatures must be greater than 0.")
        google_settings = load_gemini_settings(
            client=client,
            api_key=api_key,
            model=model,
            genai_use_enterprise=enterprise,
            genai_use_vertexai=vertexai,
            cloud_project=project,
            cloud_location=location,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )

        configured_enterprise = google_settings.get("genai_use_enterprise")
        configured_vertexai = google_settings.get("genai_use_vertexai")
        self._genai_client, self._vertexai, self._service_url = create_genai_client(
            client=client,
            api_key=google_settings.get("api_key"),
            enterprise=configured_enterprise,
            vertexai=configured_vertexai,
            project=google_settings.get("cloud_project"),
            location=google_settings.get("cloud_location"),
            credentials=credentials,
        )
        self._owns_client = client is None
        self._client_closed = False

        self.model = google_settings.get("model")
        self.max_tracked_thought_signatures = max_tracked_thought_signatures
        self._thought_signature_cache: OrderedDict[str, bytes] = OrderedDict()

        super().__init__(additional_properties=additional_properties)

    @override
    async def close(self) -> None:
        """Close both owned SDK transports, leaving caller-supplied credentials open."""
        if self._owns_client and not self._client_closed:
            try:
                await self._genai_client.aio.aclose()
            finally:
                self._genai_client.close()
            self._client_closed = True

    @staticmethod
    def get_code_interpreter_tool() -> types.Tool:
        """Create a code execution tool.

        Pass the returned tool to the ``tools`` list of an agent or ``ChatOptions``.

        Returns:
            A ``types.Tool`` configured for sandboxed code execution.
        """
        return types.Tool(code_execution=types.ToolCodeExecution())

    @staticmethod
    def get_web_search_tool(
        *,
        search_types: types.SearchTypes | None = None,
        blocking_confidence: types.PhishBlockThreshold | None = None,
        exclude_domains: list[str] | None = None,
        time_range_filter: types.Interval | None = None,
    ) -> types.Tool:
        """Create a Google Search grounding tool.

        Pass the returned tool to the ``tools`` list of an agent or ``ChatOptions``.

        Args:
            search_types: Controls which search types are enabled (web search, image search).
            blocking_confidence: Block sites at or above this phishing confidence level.
                Not supported in Gemini API.
            exclude_domains: List of domains to exclude from search results. Not supported in Gemini API.
            time_range_filter: Restrict results to a specific time range. Not supported in Vertex AI.

        Returns:
            A ``types.Tool`` configured for Google Search grounding.
        """
        return types.Tool(
            google_search=types.GoogleSearch(
                search_types=search_types,
                blocking_confidence=blocking_confidence,
                exclude_domains=exclude_domains,
                time_range_filter=time_range_filter,
            )
        )

    @staticmethod
    def get_mcp_tool(url: str, *, name: str | None = None, **kwargs: Any) -> types.Tool:
        """Create an MCP (Model Context Protocol) server tool.

        Pass the returned tool to the ``tools`` list of an agent or ``ChatOptions``.

        Args:
            url: The URL of the MCP server's streamable HTTP endpoint.
            name: Optional display name for the MCP server.
            **kwargs: Additional kwargs passed to ``StreamableHttpTransport``. Supported fields
                include ``headers``, ``timeout``, ``sse_read_timeout``, and ``terminate_on_close``.

        Returns:
            A ``types.Tool`` configured for the given MCP server.
        """
        return types.Tool(
            mcp_servers=[
                types.McpServer(
                    name=name,
                    streamable_http_transport=types.StreamableHttpTransport(url=url, **kwargs),
                )
            ]
        )

    @staticmethod
    def get_file_search_tool(
        *,
        file_search_store_names: list[str] | None = None,
        top_k: int | None = None,
        metadata_filter: str | None = None,
    ) -> types.Tool:
        """Create a file search tool backed by a Gemini file search store.

        Pass the returned tool to the ``tools`` list of an agent or ``ChatOptions``.

        Args:
            file_search_store_names: Resource names of the file search stores to query.
                Example: ``["fileSearchStores/my-file-search-store-123"]``.
            top_k: Maximum number of retrieval chunks to return.
            metadata_filter: CEL expression to filter retrieval results by metadata.
                See https://google.aip.dev/160 for syntax.

        Returns:
            A ``types.Tool`` configured for file search retrieval.
        """
        return types.Tool(
            file_search=types.FileSearch(
                file_search_store_names=file_search_store_names,
                top_k=top_k,
                metadata_filter=metadata_filter,
            )
        )

    @staticmethod
    def get_maps_grounding_tool(
        *,
        enable_widget: bool | None = None,
        auth_config: types.AuthConfig | None = None,
    ) -> types.Tool:
        """Create a Google Maps grounding tool.

        Pass the returned tool to the ``tools`` list of an agent or ``ChatOptions``.

        Args:
            enable_widget: Return a widget context token in ``GroundingMetadata`` so callers
                can render a Google Maps widget with geospatial context.
            auth_config: Authentication config to access the Maps API. Only API key is
                supported. Not supported in Gemini API.

        Returns:
            A ``types.Tool`` configured for Google Maps grounding.
        """
        return types.Tool(google_maps=types.GoogleMaps(enable_widget=enable_widget, auth_config=auth_config))

    @override
    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        options: Mapping[str, Any],
        stream: bool = False,
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        if stream:

            async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                validated = await self._validate_options(options)
                model, contents, config = self._prepare_request(messages, validated)
                mark_feature_used(FeatureIndex.GEMINI)
                generate_content_stream = cast(
                    Callable[..., Awaitable[AsyncIterable[types.GenerateContentResponse]]],
                    cast(Any, self._genai_client.aio.models).generate_content_stream,
                )
                try:
                    response_stream = await generate_content_stream(
                        model=model,
                        contents=contents,
                        config=config,
                    )
                    # The SDK stream owns the HTTP response; close it as soon as the consumer stops early
                    # instead of leaving the response open until the generator is garbage collected.
                    try:
                        # Once the server names a version, later chunks that omit it keep that version
                        # instead of reverting to the requested alias.
                        fallback_model = model
                        local_call_exposed = False
                        async for chunk in response_stream:
                            if chunk.model_version:
                                fallback_model = chunk.model_version
                            update = self._process_chunk(chunk, fallback_model)
                            if _has_local_function_call(update.contents):
                                local_call_exposed = True
                            if local_call_exposed:
                                _raise_for_invalidating_response(chunk)
                            yield update
                    finally:
                        aclose = getattr(response_stream, "aclose", None)
                        if aclose is not None:
                            await aclose()
                except AgentFrameworkException:
                    raise
                except Exception as ex:
                    raise _wrap_gemini_error(ex) from ex

            return self._build_response_stream(_stream(), response_format=options.get("response_format"))

        async def _get_response() -> ChatResponse:
            validated = await self._validate_options(options)
            model, contents, config = self._prepare_request(messages, validated)
            mark_feature_used(FeatureIndex.GEMINI)
            generate_content = cast(
                Callable[..., Awaitable[types.GenerateContentResponse]],
                cast(Any, self._genai_client.aio.models).generate_content,
            )
            try:
                raw = await generate_content(model=model, contents=contents, config=config)
            except AgentFrameworkException:
                raise
            except Exception as ex:
                raise _wrap_gemini_error(ex) from ex
            return self._process_generate_response(raw, model=model, response_format=validated.get("response_format"))

        return _get_response()

    @override
    def service_url(self) -> str:
        """Return the base URL of the configured Gemini or Vertex AI service.

        Returns:
            The resolved service base URL.
        """
        return self._service_url

    # region Request preparation

    def _prepare_request(
        self,
        messages: Sequence[Message],
        options: Mapping[str, Any],
    ) -> tuple[str, list[types.Content], types.GenerateContentConfig]:
        """Resolve the model ID, convert messages to Gemini contents, and build the generation config.

        Call this after awaiting ``_validate_options`` so that tools and other options are
        fully normalized before the request is assembled.

        Args:
            messages: The conversation history as framework Message objects.
            options: Validated and normalized chat options.

        Returns:
            A tuple of the resolved model, the Gemini contents list, and the generation config.

        Raises:
            ValueError: If no model is set on the options or the client instance.
        """
        model = options.get("model") or self.model
        if not model:
            raise ValueError("Gemini model is required. Set via model parameter or GOOGLE_MODEL environment variable.")

        system_instruction, contents = self._prepare_gemini_messages(messages, model=model)
        if call_instructions := options.get("instructions"):
            system_instruction = (
                f"{call_instructions}\n{system_instruction}" if system_instruction else call_instructions
            )

        return model, contents, self._prepare_config(options, system_instruction)

    def _prepare_gemini_messages(
        self, messages: Sequence[Message], *, model: str | None = None
    ) -> tuple[str | None, list[types.Content]]:
        """Convert framework messages to Gemini contents and extract system instruction.

        Args:
            messages: The full conversation history as framework Message objects.
            model: The resolved model for this request, or None to use the client default.

        Returns:
            A tuple of (system_instruction_text, contents_list). System messages are extracted
            into the instruction string; tool results are grouped into user-role content blocks.
        """
        model = model if model is not None else self.model
        system_parts: list[str] = []
        contents: list[types.Content] = []
        # Maps call_id to function name so function_result parts can include the required name field.
        call_id_to_name: dict[str, str] = {}
        # Accumulated functionResponse parts from consecutive tool messages.
        pending_tool_parts: list[types.Part] = []

        def flush_pending_tool_parts() -> None:
            if pending_tool_parts:
                contents.append(types.Content(role="user", parts=list(pending_tool_parts)))
                pending_tool_parts.clear()

        for message in messages:
            if message.role == "system":
                if message.text:
                    system_parts.append(message.text)
                continue

            if message.role == "tool":
                for content in message.contents:
                    part = self._convert_function_result(content, call_id_to_name, model)
                    if part is not None:
                        pending_tool_parts.append(part)
                continue

            # Non-tool message — flush any accumulated tool parts first.
            flush_pending_tool_parts()

            parts = self._convert_message_contents(message.contents, call_id_to_name)
            if not parts:
                continue

            role = "model" if message.role == "assistant" else "user"
            contents.append(types.Content(role=role, parts=parts))

        flush_pending_tool_parts()

        system_instruction = "\n".join(system_parts) if system_parts else None
        return system_instruction, contents

    def _convert_message_contents(
        self,
        message_contents: Sequence[Content],
        call_id_to_name: dict[str, str],
    ) -> list[types.Part]:
        """Convert framework Content objects to Gemini Part objects, tracking function call IDs.

        Args:
            message_contents: The content items of a single framework message.
            call_id_to_name: Mutable mapping updated with any function call ID-to-name pairs found.

        Returns:
            A list of Gemini Part objects representing the message contents.
        """
        parts: list[types.Part] = []
        pending_signature: bytes | None = None
        for content in message_contents:
            if content.type == "text_reasoning":
                # Gemini 3's thought_signature travels as base64 protected_data on reasoning content;
                # hold it for the function call it precedes (reasoning is not sent back as a Part).
                # Reasoning without protected_data (a thought summary) must not clear a held
                # signature, otherwise the pairing breaks on ordering alone.
                encoded_signature = content.protected_data
                if isinstance(encoded_signature, str) and encoded_signature:
                    pending_signature = None
                    try:
                        pending_signature = base64.b64decode(encoded_signature, validate=True)
                    except ValueError:
                        logger.warning("Ignoring malformed thought_signature on reasoning content")
                continue
            thought_signature: bytes | None = None
            if content.type == "function_call":
                # A held signature belongs to the next function call in the message.
                thought_signature = pending_signature
                pending_signature = None
            elif content.type in ("text", "function_result", "data", "uri"):
                # Content that emits its own Part breaks the reasoning-to-call pairing. Content that
                # emits nothing (approval requests and responses) is left transparent.
                pending_signature = None
            match content.type:
                case "text":
                    parts.append(types.Part(text=content.text or ""))
                case "function_call":
                    call_id = content.call_id or self._generate_tool_call_id()
                    raw_part = content.raw_representation
                    if thought_signature is None:
                        # No adjacent carrier: fall back to the signature recorded for this call at
                        # parse time. Covers replays where the carrier was dropped in transit.
                        thought_signature = self._recall_thought_signature(call_id)
                    if content.informational_only:
                        if isinstance(raw_part, types.Part) and raw_part.tool_call is not None:
                            tool_call = raw_part.tool_call.model_copy(
                                update={
                                    "id": call_id,
                                    "args": content.parse_arguments() or {},
                                },
                                deep=True,
                            )
                            parts.append(raw_part.model_copy(update={"tool_call": tool_call}, deep=True))
                            continue
                        if content.name not in {tool_type.value for tool_type in types.ToolType}:
                            raise ContentError(
                                f"Gemini hosted tool-call replay requires a supported tool name, got {content.name!r}."
                            )
                        try:
                            resolved_tool_type = types.ToolType(content.name or "")
                        except ValueError as exc:
                            raise ContentError(
                                f"Gemini hosted tool-call replay requires a supported tool name, got {content.name!r}."
                            ) from exc
                        parts.append(
                            types.Part(
                                tool_call=types.ToolCall(
                                    id=call_id,
                                    tool_type=resolved_tool_type,
                                    args=content.parse_arguments() or {},
                                )
                            )
                        )
                        continue
                    if content.name:
                        call_id_to_name[call_id] = content.name
                    function_call = types.FunctionCall(
                        id=call_id,
                        name=content.name or "",
                        args=content.parse_arguments() or {},
                    )
                    # Echo the signature from the preceding reasoning content, backfilling only when
                    # the raw Part lacks one.
                    if isinstance(raw_part, types.Part) and raw_part.function_call is not None:
                        replayed_part = raw_part.model_copy(update={"function_call": function_call}, deep=True)
                        if replayed_part.thought_signature is None and thought_signature is not None:
                            replayed_part.thought_signature = thought_signature
                        parts.append(replayed_part)
                    else:
                        parts.append(types.Part(function_call=function_call, thought_signature=thought_signature))
                case "function_result":
                    raw_part = content.raw_representation
                    if isinstance(raw_part, types.Part) and raw_part.tool_response is not None:
                        tool_response = raw_part.tool_response.model_copy(
                            update={
                                "id": content.call_id or self._generate_tool_call_id(),
                                "response": content.result,
                            },
                            deep=True,
                        )
                        parts.append(raw_part.model_copy(update={"tool_response": tool_response}, deep=True))
                    else:
                        logger.debug("Skipping unsupported content type for Gemini: %s", content.type)
                case "data" | "uri":
                    part = self._convert_data_or_uri_content(content)
                    if part is not None:
                        parts.append(part)
                case _:
                    logger.debug("Skipping unsupported content type for Gemini: %s", content.type)
        return parts

    def _convert_data_or_uri_content(self, content: Content) -> types.Part | None:
        """Convert a ``data`` or ``uri`` Content to a Gemini Part.

        Data URIs (``type="data"``) become ``inline_data`` Parts with the decoded bytes.
        External URIs (``type="uri"``) become ``file_data`` Parts referencing the resource.

        Args:
            content: The framework Content object, expected to be of type ``data`` or ``uri``.

        Returns:
            A Gemini Part carrying the multimodal content, or None if the content cannot be
            converted (e.g. missing URI, non-base64 data URI, or undecodable data).
        """
        uri = content.uri
        if not uri:
            logger.warning("Skipping %s content for Gemini: missing uri", content.type)
            return None

        if uri.startswith("data:"):
            try:
                raw_bytes = _get_data_bytes(content)
            except ContentError:
                logger.warning("Skipping data content for Gemini: data URI is not valid base64")
                return None
            if not raw_bytes:
                logger.warning("Skipping data content for Gemini: no data found in URI")
                return None
            mime_type = content.media_type or detect_media_type_from_base64(data_bytes=raw_bytes)
            if not mime_type:
                logger.warning("Skipping data content for Gemini: missing media_type")
                return None
            return types.Part.from_bytes(data=raw_bytes, mime_type=mime_type)

        try:
            return types.Part.from_uri(file_uri=uri, mime_type=content.media_type)
        except ValueError:
            # from_uri raises when no media_type is given and one cannot be inferred from the URI
            # (e.g. presigned URLs or API endpoints without an extension). Pass the URI through
            # without a mime type rather than dropping the content or raising.
            logger.warning("Could not determine media_type for URI content; sending to Gemini without one: %s", uri)
            return types.Part(file_data=types.FileData(file_uri=uri, mime_type=None))

    def _convert_function_result(
        self,
        content: Content,
        call_id_to_name: dict[str, str],
        model: str | None,
    ) -> types.Part | None:
        """Convert a function_result Content to a Gemini FunctionResponse Part.

        Args:
            content: The framework Content object, expected to be of type ``function_result``.
            call_id_to_name: Mapping of call IDs to function names, used to resolve the required name field.
            model: The resolved model for the request, used to check native media support.

        Returns:
            A Gemini Part containing a FunctionResponse, or None if the content type is not
            ``function_result`` or the call ID cannot be resolved.
        """
        if content.type != "function_result":
            return None

        raw_part = content.raw_representation
        if isinstance(raw_part, types.Part) and raw_part.tool_response is not None:
            tool_response = raw_part.tool_response.model_copy(
                update={
                    "id": content.call_id or self._generate_tool_call_id(),
                    "response": content.result,
                },
                deep=True,
            )
            return raw_part.model_copy(update={"tool_response": tool_response}, deep=True)

        name = call_id_to_name.get(content.call_id or "")
        if not name:
            logger.warning(
                "Skipping function_result: no matching function_call found for call_id=%r",
                content.call_id,
            )
            return None

        response = self._coerce_to_dict(content.result)
        response_parts: list[types.FunctionResponsePart] = []
        for item in content.items or ():
            if item.type == "text":
                continue
            if item.type not in ("data", "uri"):
                logger.warning("Skipping unsupported function-result content for Gemini")
                continue
            if not _supports_multimodal_function_responses(model):
                logger.warning(
                    "Skipping function-result media for Gemini: the configured model does not support "
                    "multimodal function responses"
                )
                continue

            try:
                encoded_data = _get_data_bytes_as_str(item)
                raw_bytes = base64.b64decode(encoded_data, validate=True) if encoded_data else None
            except (ContentError, ValueError):
                logger.warning("Skipping function-result media for Gemini: inline data is not valid base64")
                continue
            if not raw_bytes:
                logger.warning("Skipping function-result media for Gemini: only inline data is supported")
                continue

            media_type = item.media_type or detect_media_type_from_base64(data_bytes=raw_bytes)
            if not media_type:
                logger.warning("Skipping function-result media for Gemini: media type could not be determined")
                continue
            media_type = media_type.split(";", 1)[0].strip().lower()
            if not (media_type in _GEMINI_FUNCTION_RESPONSE_IMAGE_MIME_TYPES or media_type == "application/pdf"):
                logger.warning(
                    "Skipping function-result media for Gemini: only supported inline images and PDFs are supported"
                )
                continue

            response_parts.append(
                types.FunctionResponsePart(inline_data=types.FunctionResponseBlob(mime_type=media_type, data=raw_bytes))
            )

        return types.Part(
            function_response=types.FunctionResponse(
                id=content.call_id,
                name=name,
                response=response,
                parts=response_parts or None,
            )
        )

    @staticmethod
    def _coerce_to_dict(value: Any) -> dict[str, Any]:
        """Ensure a tool result value is a dict as required by Gemini's FunctionResponse.

        Args:
            value: The raw tool result. May be a dict, JSON string, plain string, None, or any other value.

        Returns:
            A dict representation of the value. JSON strings are parsed; all other non-dict values
            are wrapped as ``{"result": <str(value)>}``.
        """
        if isinstance(value, dict):
            return cast(dict[str, Any], value)
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict):
                    return cast(dict[str, Any], parsed)
            except (json.JSONDecodeError, ValueError):
                pass
            return {"result": value}
        if value is None:
            return {"result": ""}
        return {"result": str(value)}

    def _prepare_config(
        self,
        options: Mapping[str, Any],
        system_instruction: str | None,
    ) -> types.GenerateContentConfig:
        """Build a ``types.GenerateContentConfig`` from the resolved chat options.

        Note: ``_OPTION_TRANSLATIONS`` keys are renamed, ``_OPTION_EXCLUDE_KEYS`` are skipped, and all
        remaining keys are forwarded as-is, allowing new Gemini parameters to be adopted without
        framework changes.

        Args:
            options: Resolved chat options mapping, typically a ``GeminiChatOptions`` dict.
            system_instruction: Combined system instruction text, or None if absent.

        Returns:
            A fully populated ``GenerateContentConfig`` ready to pass to the Gemini API.
        """
        kwargs: dict[str, Any] = {}

        if system_instruction:
            kwargs["system_instruction"] = system_instruction

        for key, value in options.items():
            if key in _OPTION_EXCLUDE_KEYS or value is None:
                continue
            if key == "stop" and isinstance(value, str):
                # ChatOptions allows a single stop string; stop_sequences takes a list.
                value = [value]
            if key == "candidate_count":
                # Both the streaming and non-streaming parsers read candidates[0] only,
                # so any count other than one is billed while every candidate but the
                # first is silently dropped. The default should be to not pass the
                # option at all; if passed, it needs to be 1 (including the stringified
                # form some config paths produce, which is normalized here).
                if value not in (1, "1"):
                    raise ChatClientInvalidRequestException(
                        "Gemini chat client supports a single candidate. Remove "
                        "candidate_count or set it to 1; candidate_count="
                        f"{value!r} would silently drop every candidate but the first."
                    )
                value = 1
            kwargs[_OPTION_TRANSLATIONS.get(key, key)] = value

        response_format = options.get("response_format")
        response_schema = options.get("response_schema")
        if response_format is not None or response_schema is not None:
            kwargs["response_mime_type"] = "application/json"
        if response_schema is not None:
            kwargs["response_schema"] = response_schema
        elif (schema := self._extract_response_schema(response_format)) is not None:
            kwargs["response_json_schema"] = schema
        tools = self._prepare_tools(options)
        if tools:
            kwargs["tools"] = tools
        tool_config = self._prepare_tool_config(options.get("tool_choice"))
        if tools and not self._vertexai and self._requires_server_side_tool_invocations(tools):
            tool_config = tool_config or types.ToolConfig()
            tool_config.include_server_side_tool_invocations = True
        if tool_config:
            kwargs["tool_config"] = tool_config
        if thinking_config := options.get("thinking_config"):
            thinking_config_kwargs = {k: v for k, v in thinking_config.items() if v is not None}
            if thinking_config_kwargs:
                kwargs["thinking_config"] = types.ThinkingConfig(**thinking_config_kwargs)

        return types.GenerateContentConfig(**kwargs)

    @staticmethod
    def _extract_response_schema(response_format: Any) -> dict[str, Any] | None:
        """Extract a Gemini response schema from supported response_format shapes.

        Handles a Pydantic model class and, for mappings, a ``format`` envelope
        (unwrapped recursively), a ``json_schema`` envelope, a bare ``schema``
        envelope, and a raw JSON schema mapping. Anything else returns ``None``.
        """
        if isinstance(response_format, type) and issubclass(response_format, BaseModel):
            return response_format.model_json_schema()

        if not isinstance(response_format, Mapping):
            return None
        mapping = cast("Mapping[str, Any]", response_format)

        if (nested := RawGeminiChatClient._extract_response_schema(mapping.get("format"))) is not None:
            return nested

        json_schema = mapping.get("json_schema")
        if isinstance(json_schema, Mapping):
            schema = cast("Mapping[str, Any]", json_schema).get("schema")
            if isinstance(schema, Mapping):
                return dict(cast("Mapping[str, Any]", schema))

        schema = mapping.get("schema")
        if isinstance(schema, Mapping):
            return dict(cast("Mapping[str, Any]", schema))

        if RawGeminiChatClient._is_json_schema_mapping(mapping):
            return dict(mapping)

        return None

    @staticmethod
    def _is_json_schema_mapping(value: Mapping[str, Any]) -> bool:
        """Return True when a mapping appears to be a JSON Schema rather than a response-format envelope."""
        if not any(keyword in value for keyword in _JSON_SCHEMA_KEYWORDS):
            return False

        schema_type = value.get("type")
        if schema_type is None:
            return True
        if isinstance(schema_type, str):
            return schema_type in _JSON_SCHEMA_TYPES
        if isinstance(schema_type, Sequence) and not isinstance(schema_type, (str, bytes)):
            entries = cast("Sequence[object]", schema_type)
            return all(isinstance(item, str) and item in _JSON_SCHEMA_TYPES for item in entries)

        return False

    def _prepare_tools(self, options: Mapping[str, Any]) -> list[types.Tool] | None:
        """Translate the framework tool list into Gemini API tool objects.

        The Gemini API does not accept framework ``FunctionTool`` objects directly.
        This method acts as the translation boundary between the two type systems.
        It handles two kinds of entries in ``options["tools"]``:

        - ``FunctionTool``: a framework abstraction for a callable with a name,
          description, and JSON schema. Translated to ``types.FunctionDeclaration``
          (Gemini's equivalent) and grouped into a single ``types.Tool``, which is
          how the Gemini API expects function declarations to be passed.
        - ``types.Tool``: already in Gemini's native format (e.g. built-in tools
          such as search or code execution). Passed through unchanged. Use the
          ``get_*_tool`` factory methods on this class to produce these.

        Args:
            options: Resolved chat options whose ``tools`` entry may contain
                ``FunctionTool`` instances, plain callables, or ``types.Tool`` objects.

        Returns:
            A non-empty list of ``types.Tool`` objects ready for the Gemini API,
            or ``None`` if no tools are configured.
        """
        tools_option: list[Any] = options.get("tools") or []

        result: list[types.Tool] = []

        # Translate framework FunctionTool objects to Gemini API FunctionDeclaration objects
        declarations = [
            types.FunctionDeclaration(
                name=tool.name,
                description=tool.description or "",
                parameters_json_schema=tool.parameters(),
            )
            for tool in tools_option
            if isinstance(tool, FunctionTool)
        ]
        if declarations:
            result.append(types.Tool(function_declarations=declarations))

        # Objects of type types.Tool are already in Gemini's native format
        result.extend(tool for tool in tools_option if isinstance(tool, types.Tool))

        return result or None

    @staticmethod
    def _requires_server_side_tool_invocations(tools: Sequence[types.Tool]) -> bool:
        """Return whether Gemini Developer API requires server-side tool invocation reporting."""
        has_function_declarations = any(tool.function_declarations for tool in tools)
        return has_function_declarations and any(RawGeminiChatClient._has_server_side_tool(tool) for tool in tools)

    @staticmethod
    def _has_server_side_tool(tool: types.Tool) -> bool:
        """Return whether the Gemini tool declares a native server-side tool."""
        return any(
            field_name != "function_declarations" and getattr(tool, field_name, None) is not None
            for field_name in type(tool).model_fields
        )

    def _prepare_tool_config(self, tool_choice: Any) -> types.ToolConfig | None:
        """Build a Gemini ``ToolConfig`` from the framework ``tool_choice`` value.

        Args:
            tool_choice: Raw ``tool_choice`` value from options (string, dict, or None).

        Returns:
            A ``types.ToolConfig`` with the appropriate ``FunctionCallingConfig``, or None
            if no ``tool_choice`` is set or the mode is unsupported.
        """
        tool_mode = validate_tool_mode(tool_choice)
        if not tool_mode:
            return None

        match tool_mode.get("mode"):
            case "auto":
                if "allowed_tools" in tool_mode:
                    function_calling_mode = types.FunctionCallingConfigMode.VALIDATED
                    allowed_names = list(tool_mode["allowed_tools"])
                else:
                    function_calling_mode, allowed_names = types.FunctionCallingConfigMode.AUTO, None
            case "none":
                function_calling_mode, allowed_names = types.FunctionCallingConfigMode.NONE, None
            case "required":
                function_calling_mode = types.FunctionCallingConfigMode.ANY
                name = tool_mode.get("required_function_name")
                if name:
                    allowed_names = [name]
                elif "allowed_tools" in tool_mode:
                    allowed_names = list(tool_mode["allowed_tools"])
                else:
                    allowed_names = None
            case unknown_mode:
                logger.warning("Unsupported tool_choice mode for Gemini: %s", unknown_mode)
                return None

        function_calling_kwargs: dict[str, Any] = {"mode": function_calling_mode}
        if allowed_names is not None:
            function_calling_kwargs["allowed_function_names"] = allowed_names

        return types.ToolConfig(function_calling_config=types.FunctionCallingConfig(**function_calling_kwargs))

    # endregion

    # region Response parsing

    def _process_generate_response(
        self,
        response: types.GenerateContentResponse,
        *,
        model: str | None = None,
        response_format: type[BaseModel] | None = None,
    ) -> ChatResponse:
        """Convert a Gemini generate_content response to a framework ChatResponse.

        Args:
            response: The raw ``GenerateContentResponse`` from the Gemini API.
            model: The model the request was sent to, reported when the response carries no model version.
            response_format: Optional Pydantic model type for structured output parsing.
                When provided, the response text is parsed into the given model and
                made available via ``ChatResponse.value``.

        Returns:
            A ``ChatResponse`` with parsed messages, usage details, finish reason, and model ID.
        """
        candidate = response.candidates[0] if response.candidates else None
        parts: list[types.Part] = (candidate.content.parts or []) if candidate and candidate.content else []
        contents = self._parse_parts(parts)
        if _has_local_function_call(contents):
            _raise_for_invalidating_response(response)
        return ChatResponse(
            response_id=None,
            messages=[Message(role="assistant", contents=contents, raw_representation=candidate)],
            usage_details=self._parse_usage(response.usage_metadata),
            model=response.model_version or model or self.model,
            finish_reason=self._response_finish_reason(response, candidate),
            response_format=response_format,
            raw_representation=response,
        )

    def _process_chunk(self, chunk: types.GenerateContentResponse, model: str) -> ChatResponseUpdate:
        """Convert a single streaming chunk to a framework ChatResponseUpdate.

        Usage details are attached only to the final chunk, identified by a non-None finish reason.

        Args:
            chunk: A streaming ``GenerateContentResponse`` chunk from the Gemini API.
            model: The model to report when the chunk carries no model version: the last version the
                server reported in this stream, or the model resolved for this request.

        Returns:
            An assistant ``ChatResponseUpdate`` with parsed contents, finish reason, and model ID.
        """
        candidate = chunk.candidates[0] if chunk.candidates else None
        parts: list[types.Part] = (candidate.content.parts or []) if candidate and candidate.content else []
        contents = self._parse_parts(parts, streaming=True)

        finish_reason = self._response_finish_reason(chunk, candidate)

        # Attach usage to the final chunk only (when finish_reason is set).
        if finish_reason and (usage := self._parse_usage(chunk.usage_metadata)):
            contents.append(Content.from_usage(usage_details=usage, merge_mode="replace"))

        return ChatResponseUpdate(
            role="assistant",
            contents=contents,
            model=chunk.model_version or model,
            finish_reason=finish_reason,
            raw_representation=chunk,
        )

    def _parse_parts(self, parts: Sequence[types.Part], *, streaming: bool = False) -> list[Content]:
        """Convert Gemini response parts to framework Content objects.

        Args:
            parts: Sequence of ``types.Part`` objects from a Gemini response candidate.
            streaming: Whether the parts came from a streaming response chunk.

        Returns:
            A list of framework ``Content`` objects (text_reasoning, text, function_call, or
            function_result).
        """
        contents: list[Content] = []
        for part in parts:
            if part.thought:
                if part.text:
                    contents.append(
                        Content.from_text_reasoning(
                            text=part.text,
                            merge_mode="append" if streaming else None,
                            raw_representation=part,
                        )
                    )
                continue
            if part.text is not None:
                contents.append(
                    Content.from_text(
                        text=part.text,
                        merge_mode="append" if streaming else None,
                        raw_representation=part,
                    )
                )
            elif part.tool_call is not None:
                tool_call = part.tool_call
                if tool_call.id:
                    call_id = tool_call.id
                else:
                    call_id = self._generate_tool_call_id()
                    logger.debug("tool_call missing id; generated fallback call_id=%r", call_id)
                if isinstance(tool_call.tool_type, types.ToolType):
                    tool_name = tool_call.tool_type.value
                else:
                    tool_name = str(tool_call.tool_type or "tool_call")
                contents.append(
                    Content.from_function_call(
                        call_id=call_id,
                        name=tool_name,
                        arguments=tool_call.args or {},
                        informational_only=True,
                        hosted=True,
                        merge_mode="replace" if streaming else None,
                        raw_representation=part,
                    )
                )
            elif part.tool_response is not None:
                tool_response = part.tool_response
                contents.append(
                    Content.from_function_result(
                        call_id=tool_response.id or self._generate_tool_call_id(),
                        result=tool_response.response,
                        raw_representation=part,
                    )
                )
            elif part.function_call is not None:
                function_call = part.function_call
                if function_call.id:
                    call_id = function_call.id
                else:
                    call_id = self._generate_tool_call_id()
                    logger.debug("function_call missing id; generated fallback call_id=%r", call_id)
                # Surface Gemini 3's thought_signature as reasoning content preceding the call so it
                # survives when the call is later reconstructed without its raw Part.
                if part.thought_signature is not None:
                    contents.append(
                        Content.from_text_reasoning(
                            protected_data=base64.b64encode(part.thought_signature).decode("utf-8"),
                            merge_mode="append" if streaming else None,
                        )
                    )
                    # Also key it by the resolved call_id so the signature survives surfaces that
                    # drop the reasoning carrier. Captured here, not from the raw Part, because the
                    # raw part's id may be absent and replaced by a generated fallback above.
                    self._remember_thought_signature(call_id, part.thought_signature)
                contents.append(
                    Content.from_function_call(
                        call_id=call_id,
                        name=function_call.name or "",
                        arguments=function_call.args or {},
                        merge_mode="replace" if streaming else None,
                        raw_representation=part,
                    )
                )
            elif part.function_response is not None:
                function_response = part.function_response
                contents.append(
                    Content.from_function_result(
                        call_id=function_response.id or self._generate_tool_call_id(),
                        result=function_response.response,
                        raw_representation=part,
                    )
                )
            elif part.executable_code is not None:
                if part.executable_code.code:
                    contents.append(
                        Content.from_text(
                            text=part.executable_code.code,
                            merge_mode="append" if streaming else None,
                            raw_representation=part,
                        )
                    )
            elif part.code_execution_result is not None:
                if part.code_execution_result.output:
                    contents.append(
                        Content.from_text(
                            text=part.code_execution_result.output,
                            merge_mode="append" if streaming else None,
                            raw_representation=part,
                        )
                    )
            else:
                logger.debug("Skipping unsupported response part from Gemini")
        return contents

    def _parse_usage(self, usage: types.GenerateContentResponseUsageMetadata | None) -> UsageDetails | None:
        """Extract token usage counts from Gemini usage metadata.

        Args:
            usage: The ``GenerateContentResponseUsageMetadata`` from the API response, or None.

        Returns:
            A ``UsageDetails`` dict with available token counts, or None if no usage data is present.
        """
        if not usage:
            return None
        details: UsageDetails = {}
        # Gemini reports tool-use prompt tokens and thinking tokens outside prompt_token_count and
        # candidates_token_count (total = prompt + tool_use_prompt + candidates + thoughts). Fold them
        # in so input/output are full totals, as in the other connectors and the GenAI semconv.
        tool_use_prompt_tokens = usage.tool_use_prompt_token_count
        thoughts_tokens = usage.thoughts_token_count
        if (v := usage.prompt_token_count) is not None or tool_use_prompt_tokens is not None:
            details["input_token_count"] = (v or 0) + (tool_use_prompt_tokens or 0)
        if (v := usage.candidates_token_count) is not None or thoughts_tokens is not None:
            details["output_token_count"] = (v or 0) + (thoughts_tokens or 0)
        if (v := usage.total_token_count) is not None:
            details["total_token_count"] = v
        if (v := usage.cached_content_token_count) is not None:
            details["cache_read_input_token_count"] = v
        if thoughts_tokens is not None:
            details["reasoning_output_token_count"] = thoughts_tokens
        return details or None

    def _response_finish_reason(
        self, response: types.GenerateContentResponse, candidate: types.Candidate | None
    ) -> FinishReasonLiteral | FinishReason | None:
        """Return the finish reason for a response or streaming chunk.

        Args:
            response: The ``GenerateContentResponse`` (or streaming chunk) from the Gemini API.
            candidate: The first candidate of ``response``, or None if it has none.

        Returns:
            The mapped candidate finish reason, ``"content_filter"`` when Gemini blocked the prompt
            itself, or None.
        """
        if candidate and candidate.finish_reason:
            return self._map_finish_reason(candidate.finish_reason.name)
        # A blocked prompt sets prompt_feedback.block_reason. There are usually no candidates, but when
        # a later automatic-continuation hop is blocked, the SDK keeps the earlier candidate with its
        # finish_reason cleared.
        if response.prompt_feedback and response.prompt_feedback.block_reason:
            return "content_filter"
        return None

    def _map_finish_reason(self, reason: str | None) -> FinishReasonLiteral | FinishReason | None:
        """Map a Gemini finish reason string to the framework's FinishReasonLiteral.

        Args:
            reason: The finish reason name from the Gemini API (e.g. ``"STOP"``), or None.

        Returns:
            The corresponding ``FinishReasonLiteral`` for known reasons, the raw reason string for
            values not yet mapped (so callers still see that the response terminated abnormally
            instead of losing it), or None if the reason is absent or ``FINISH_REASON_UNSPECIFIED``.
        """
        if not reason or reason == "FINISH_REASON_UNSPECIFIED":
            return None
        return _FINISH_REASON_MAP.get(reason, FinishReason(reason))

    # endregion

    @staticmethod
    def _generate_tool_call_id() -> str:
        """Generate a unique fallback ID for tool calls that lack one.

        Returns:
            A unique string in the format ``tool-call-<uuid_hex>``.
        """
        return f"tool-call-{uuid4().hex}"

    # region Thought signature tracking

    def _remember_thought_signature(self, call_id: str, signature: bytes) -> None:
        """Record a thought signature so a later replay of the same call can be re-signed.

        Correlating by ``call_id`` keeps the signature recoverable when the reasoning content that
        carries it is dropped by a surface (for example an approval round trip through a client).

        Args:
            call_id: The resolved framework call ID of the function call the signature belongs to.
            signature: The opaque Gemini thought signature bytes.
        """
        cache = self._thought_signature_cache
        cache[call_id] = signature
        cache.move_to_end(call_id)
        while len(cache) > self.max_tracked_thought_signatures:
            cache.popitem(last=False)

    def _recall_thought_signature(self, call_id: str) -> bytes | None:
        """Look up a previously recorded thought signature for a function call.

        Args:
            call_id: The framework call ID of the function call being serialized.

        Returns:
            The recorded signature bytes, or ``None`` when nothing was recorded for this call.
        """
        return self._thought_signature_cache.get(call_id)

    # endregion


class GeminiChatClient(
    FunctionInvocationLayer[GeminiChatOptionsT],
    ChatMiddlewareLayer[GeminiChatOptionsT],
    ChatTelemetryLayer[GeminiChatOptionsT],
    RawGeminiChatClient[GeminiChatOptionsT],
    Generic[GeminiChatOptionsT],
):
    """Gemini chat client for Gemini Developer API or Vertex AI with function invocation, middleware, and telemetry.

    This is the recommended client for most use cases. It builds on ``RawGeminiChatClient``
    and adds:

    - **Function invocation**: automatically calls ``FunctionTool`` implementations and feeds
      results back to the model until it produces a final text response.
    - **Middleware**: a composable chain for cross-cutting concerns (logging, retries, etc.).
    - **Telemetry**: OpenTelemetry traces and metrics emitted for every request.

    Use ``RawGeminiChatClient`` instead when you need full control over the request pipeline
    and want to opt out of one or more of these layers.
    """

    def __init__(
        self,
        *,
        api_key: str | SecretString | None = None,
        model: str | None = None,
        enterprise: bool | None = None,
        vertexai: bool | None = None,
        project: str | None = None,
        location: str | None = None,
        credentials: Credentials | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
        client: genai.Client | None = None,
        additional_properties: dict[str, Any] | None = None,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        function_invocation_configuration: FunctionInvocationConfiguration | None = None,
        max_tracked_thought_signatures: int = _DEFAULT_MAX_THOUGHT_SIGNATURES,
    ) -> None:
        """Create a Gemini chat client.

        Args:
            api_key: Gemini Developer API key. Falls back to ``GOOGLE_API_KEY``.
            model: Default model identifier. Falls back to ``GOOGLE_MODEL``.
            enterprise: Whether to use Gemini Enterprise Agent Platform. Falls back to
                ``GOOGLE_GENAI_USE_ENTERPRISE``.
            vertexai: Legacy alias for ``enterprise``. Falls back to ``GOOGLE_GENAI_USE_VERTEXAI``.
            project: Google Cloud project ID for Vertex AI. Falls back to ``GOOGLE_CLOUD_PROJECT``.
            location: Vertex AI location. Falls back to ``GOOGLE_CLOUD_LOCATION``.
            credentials: Google Cloud credentials for Vertex AI. When omitted, the SDK can use
                Application Default Credentials.
            env_file_path: Path to a ``.env`` file for credential loading.
            env_file_encoding: Encoding for the ``.env`` file.
            client: Pre-built ``genai.Client`` instance. When provided, it is used as-is: the API key,
                project, and location arguments and connection environment settings are not read.
                ``GOOGLE_MODEL`` still applies. Explicit mode arguments only apply when the client does not
                expose its own mode.
            additional_properties: Extra properties stored on the client instance.
            middleware: Optional middleware chain applied to every call.
            function_invocation_configuration: Optional configuration for the function invocation loop.
            max_tracked_thought_signatures: Maximum number of Gemini 3 thought signatures retained
                for replay, keyed by call ID. Least-recently-used entries are evicted beyond this.

        Raises:
            ValueError: If ``max_tracked_thought_signatures`` is less than 1.
        """
        super().__init__(
            api_key=api_key,
            model=model,
            enterprise=enterprise,
            vertexai=vertexai,
            project=project,
            location=location,
            credentials=credentials,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
            client=client,
            additional_properties=additional_properties,
            middleware=middleware,
            function_invocation_configuration=function_invocation_configuration,
            max_tracked_thought_signatures=max_tracked_thought_signatures,
        )
