# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import copy
import json
import logging
import sys
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Final, Generic, Literal, TypeAlias, TypedDict, cast
from uuid import uuid4

from agent_framework import (
    Annotation,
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
    TextSpanRegion,
    UsageDetails,
    add_usage_details,
    get_namespaced_value,
    tool,
    with_namespaced_value,
)
from agent_framework._settings import SecretString, load_settings
from agent_framework._telemetry import get_user_agent, mark_feature_used
from agent_framework._tools import SHELL_TOOL_KIND_VALUE, normalize_tools
from agent_framework._types import _get_data_bytes_as_str  # type: ignore
from agent_framework.exceptions import (
    AgentFrameworkException,
    ChatClientException,
    ChatClientInvalidAuthException,
    ChatClientInvalidRequestException,
    ContentError,
    ResponseInvalidatedException,
)
from agent_framework.observability import ChatTelemetryLayer
from anthropic import APIError as AnthropicAPIError
from anthropic import AsyncAnthropic, AsyncAnthropicFoundry
from anthropic import AuthenticationError as AnthropicAuthenticationError
from anthropic import BadRequestError as AnthropicBadRequestError
from anthropic import PermissionDeniedError as AnthropicPermissionDeniedError
from anthropic.lib.bedrock import AsyncAnthropicBedrock
from anthropic.lib.vertex import AsyncAnthropicVertex
from anthropic.types.beta import (
    BetaContentBlock,
    BetaMessage,
    BetaMessageDeltaUsage,
    BetaRawContentBlockDelta,
    BetaRawMessageStreamEvent,
    BetaTextBlock,
    BetaTextBlockParam,
    BetaUsage,
)
from anthropic.types.beta.beta_bash_code_execution_tool_result_error import (
    BetaBashCodeExecutionToolResultError,
)
from anthropic.types.beta.beta_code_execution_result_block import BetaCodeExecutionResultBlock
from anthropic.types.beta.beta_code_execution_tool_result_error import (
    BetaCodeExecutionToolResultError,
)
from anthropic.types.beta.beta_encrypted_code_execution_result_block import BetaEncryptedCodeExecutionResultBlock
from pydantic import BaseModel

from ._feature_usage import FeatureIndex

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover
if sys.version_info >= (3, 12):
    from typing import override  # pragma: no cover
else:
    from typing_extensions import override  # pragma: no cover


__all__ = [
    "AnthropicChatOptions",
    "AnthropicClient",
    "RawAnthropicClient",
    "ThinkingConfig",
]

logger = logging.getLogger("agent_framework.anthropic")

ANTHROPIC_DEFAULT_MAX_TOKENS: Final[int] = 1024
BETA_FLAGS: Final[list[str]] = ["mcp-client-2025-04-04"]
UNSUPPORTED_SAMPLING_OPTIONS: Final[tuple[str, ...]] = ("temperature", "top_p", "top_k")
_ANTHROPIC_ADDITIONAL_PROPS_NAMESPACE: Final[str] = "anthropic"
_SERVER_TOOL_BLOCK_KEY: Final[str] = "server_tool_block"
_MCP_TOOL_RESULT_IS_ERROR_KEY: Final[str] = "mcp_tool_result_is_error"
_SERVER_TOOL_USE_ID_PREFIX: Final[str] = "srvtoolu_"
_SERVER_TOOL_RESULT_TYPES: Final[frozenset[str]] = frozenset({
    "web_fetch_tool_result",
    "web_search_tool_result",
})
_MAX_PAUSE_TURN_CONTINUATIONS: Final[int] = 10
# Marks text_reasoning content parsed from a native Anthropic reasoning block; the value is the
# Anthropic block type. Distinguishes native reasoning items from provider reasoning summaries
# that carry a Content.id without a protected payload.
_REASONING_BLOCK_KEY: Final[str] = "reasoning_block"
_REASONING_BLOCK_THINKING: Final[str] = "thinking"
_REASONING_BLOCK_REDACTED_THINKING: Final[str] = "redacted_thinking"
_PAUSE_TURN_REPLAYABLE_CONTENT_TYPES: Final[frozenset[str]] = frozenset({
    "text",
    "text_reasoning",
})

McpToolResultOutput: TypeAlias = str | Mapping[str, Any] | Sequence[Content | Mapping[str, Any]] | None

ResponseModelT = TypeVar("ResponseModelT", bound=BaseModel | None, default=None)
AnthropicAsyncClient = AsyncAnthropic | AsyncAnthropicBedrock | AsyncAnthropicFoundry | AsyncAnthropicVertex


def _wrap_anthropic_error(ex: Exception) -> ChatClientException:
    """Translate a raw anthropic-sdk failure into the framework's ChatClientException hierarchy.

    ``APIError`` instances are classified by HTTP status (401/403 -> auth, other 4xx ->
    invalid request), matching the Mistral client. Anything else - connection errors,
    timeouts, unexpected SDK exceptions - is still wrapped as a generic ``ChatClientException``
    so callers catching that base type never see a raw provider exception leak through.
    """
    if isinstance(ex, AnthropicAPIError):
        status = getattr(ex, "status_code", None)
        if isinstance(ex, (AnthropicAuthenticationError, AnthropicPermissionDeniedError)) or status in (401, 403):
            return ChatClientInvalidAuthException(f"Anthropic authentication failed: {ex}", inner_exception=ex)
        if isinstance(ex, AnthropicBadRequestError) or (isinstance(status, int) and 400 <= status < 500):
            return ChatClientInvalidRequestException(f"Invalid Anthropic request: {ex}", inner_exception=ex)
    return ChatClientException(f"Anthropic chat request failed: {ex}", inner_exception=ex)


def _serialize_anthropic_payload(value: Any) -> Any:
    """Convert Anthropic SDK payloads into plain persisted data."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        return {str(key): _serialize_anthropic_payload(item) for key, item in mapping.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        sequence = cast(Sequence[Any], value)
        return [_serialize_anthropic_payload(item) for item in sequence]
    return value


def _server_tool_block_metadata(content_block: Any, *, include_content: bool = False) -> dict[str, Any]:
    """Build persisted metadata needed to reconstruct an Anthropic server-tool block."""
    block: dict[str, Any] = {"type": content_block.type}
    if include_content:
        block["content"] = _serialize_anthropic_payload(content_block.content)
    caller = getattr(content_block, "caller", None)
    if isinstance(caller, (BaseModel, Mapping)):
        block["caller"] = _serialize_anthropic_payload(caller)
    return {_ANTHROPIC_ADDITIONAL_PROPS_NAMESPACE: {_SERVER_TOOL_BLOCK_KEY: block}}


# region Anthropic Chat Options TypedDict


class ThinkingConfig(TypedDict, total=False):
    """Configuration for enabling Claude's extended thinking.

    When enabled, responses include ``thinking`` content blocks showing Claude's
    thinking process before the final answer. Requires a minimum budget of 1,024
    tokens and counts towards your ``max_tokens`` limit.

    See https://docs.claude.com/en/docs/build-with-claude/extended-thinking for details.

    Keys:
        type: "enabled" to enable extended thinking, "disabled" to disable.
        budget_tokens: The token budget for thinking (minimum 1024, required when type="enabled").
    """

    type: Literal["enabled", "disabled"]
    budget_tokens: int


class AnthropicChatOptions(ChatOptions[ResponseModelT], Generic[ResponseModelT], total=False):
    """Anthropic-specific chat options.

    Extends ChatOptions with options specific to Anthropic's Messages API.
    Options that Anthropic doesn't support are typed as None to indicate they're unavailable.

    Note:
        Anthropic REQUIRES max_tokens to be specified. If not provided,
        a default of 1024 will be used.

    Keys:
        temperature: Unsupported by Anthropic SDK 1.x; ignored with a warning.
        top_p: Unsupported by Anthropic SDK 1.x; ignored with a warning.
        max_tokens: Maximum number of tokens to generate (REQUIRED).
        stop: Stop sequences,
            translates to ``stop_sequences`` in Anthropic API.
        tools: List of tools (functions) available to the model.
        tool_choice: How the model should use tools.
        response_format: Structured output schema.
        metadata: Request metadata with user_id for tracking.
        user: User identifier, translates to ``metadata.user_id`` in Anthropic API.
        instructions: System instructions for the model, translating to ``system`` in
            the Anthropic API. Use a string for generic instructions or structured
            Anthropic system blocks when you need prompt-cache ``cache_control``.
        top_k: Unsupported by Anthropic SDK 1.x; ignored with a warning.
        service_tier: Service tier ("auto" or "standard_only").
        thinking: Extended thinking configuration for Claude models.
            When enabled, responses include ``thinking`` content blocks showing Claude's
            thinking process before the final answer. Requires a minimum budget of 1,024
            tokens and counts towards your ``max_tokens`` limit.
            See https://docs.claude.com/en/docs/build-with-claude/extended-thinking for details.
        container: Container configuration for skills.
        additional_beta_flags: Additional beta flags to enable on the request.
    """

    # Anthropic-specific generation parameters
    service_tier: Literal["auto", "standard_only"]

    # Extended thinking (Claude models)
    thinking: ThinkingConfig

    # Anthropic-native structured system prompt support
    instructions: str | Sequence[BetaTextBlockParam]  # type: ignore[misc]

    # Skills
    container: dict[str, Any]

    # Beta features
    additional_beta_flags: list[str]

    # Unsupported base options (override with None to indicate not supported)
    temperature: None  # type: ignore[misc]
    top_p: None  # type: ignore[misc]
    top_k: None
    logit_bias: None  # type: ignore[misc]
    seed: None  # type: ignore[misc]
    frequency_penalty: None  # type: ignore[misc]
    presence_penalty: None  # type: ignore[misc]
    store: None  # type: ignore[misc]
    conversation_id: None  # type: ignore[misc]


AnthropicOptionsT = TypeVar(
    "AnthropicOptionsT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="AnthropicChatOptions",
    covariant=True,
)

# Translation between framework options keys and Anthropic Messages API
OPTION_TRANSLATIONS: dict[str, str] = {
    "stop": "stop_sequences",
    "instructions": "system",
}


def _apply_option_translations(options: dict[str, Any]) -> None:
    """Translate framework option keys to Anthropic request keys in-place.

    When both the old and new key are present, the new key wins and the old key
    is discarded to preserve explicit overrides.
    """
    for old_key, new_key in OPTION_TRANSLATIONS.items():
        if old_key not in options or old_key == new_key:
            continue
        old_value = options.pop(old_key)
        if old_key == "stop" and isinstance(old_value, str):
            # ChatOptions allows a single stop string; stop_sequences takes a list.
            old_value = [old_value]
        options.setdefault(new_key, old_value)


def _drop_unsupported_sampling_options(options: dict[str, Any]) -> None:
    unsupported_options = [name for name in UNSUPPORTED_SAMPLING_OPTIONS if name in options]
    if not unsupported_options:
        return

    for name in unsupported_options:
        options.pop(name)

    logger.warning(
        "Ignoring unsupported Anthropic sampling options: %s",
        ", ".join(unsupported_options),
    )


# region Role and Finish Reason Maps


ROLE_MAP: dict[str, str] = {
    "user": "user",
    "assistant": "assistant",
    "system": "user",
    "tool": "user",
}

FINISH_REASON_MAP: dict[str, FinishReasonLiteral] = {
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "end_turn": "stop",
    "refusal": "content_filter",
}


def _forbid_additional_properties(node: Any) -> None:
    """Set ``additionalProperties: false`` on every object schema in ``node``, in place.

    Anthropic structured outputs only support ``additionalProperties: false``, including on
    nested models in ``$defs``, so a missing, ``true`` or schema-valued one (a map such as
    ``dict[str, str]``) is replaced, as the Anthropic SDK's ``transform_schema`` does. Only
    schemas whose ``type`` is or includes ``object`` are closed, the same check the SDK uses: a
    fragment without a type, such as an ``allOf`` part that only constrains one property, is left
    open, because closing it would forbid the properties declared next to it. Maps of names to
    schemas (``properties``, ``$defs``) are walked as maps, so a field named ``properties`` or
    ``type`` is not mistaken for a schema.
    """
    if isinstance(node, list):
        for item in cast(list[Any], node):
            _forbid_additional_properties(item)
        return
    if not isinstance(node, dict):
        return
    schema = cast(dict[str, Any], node)
    schema_type = schema.get("type")
    if schema_type == "object" or (isinstance(schema_type, list) and "object" in schema_type):
        schema["additionalProperties"] = False
    for key, value in schema.items():
        if key in ("properties", "$defs", "definitions", "patternProperties"):
            if isinstance(value, dict):
                for sub_schema in cast(dict[str, Any], value).values():
                    _forbid_additional_properties(sub_schema)
        elif key not in ("default", "examples", "const", "enum"):
            _forbid_additional_properties(value)


def _map_finish_reason(stop_reason: str | None) -> FinishReason | None:
    """Map an Anthropic stop reason onto a framework finish reason.

    Stop reasons that are not in ``FINISH_REASON_MAP`` are passed through unchanged so that
    values added by the Anthropic API, such as ``model_context_window_exceeded``, still reach
    the caller instead of being reported as no finish reason at all.
    """
    if not stop_reason:
        return None
    return FinishReason(FINISH_REASON_MAP.get(stop_reason, stop_reason))


@dataclass
class _AnthropicRequestState:
    """Mutable parsing state scoped to one Anthropic request."""

    active_call_id: str | None = None
    active_call_content_type: str | None = None
    active_call_is_function_call: bool = False
    dropped_content_types: set[str] = field(default_factory=set[str])
    stream_stop_reason: str | None = None
    tool_name_aliases: dict[str, str] = field(default_factory=dict[str, str])


class AnthropicSettings(TypedDict, total=False):
    """Anthropic Project settings.

    Settings are resolved in this order: explicit keyword arguments, values from an
    explicitly provided .env file, then environment variables with the prefix
    'ANTHROPIC_'.

    Keys:
        api_key: The Anthropic API key.
        chat_model: The Anthropic chat model.
        base_url: Optional base URL for the Anthropic API endpoint.
    """

    api_key: SecretString | None
    chat_model: str | None
    base_url: str | None


class RawAnthropicClient(
    BaseChatClient[AnthropicOptionsT],
    Generic[AnthropicOptionsT],
):
    """Raw Anthropic chat client without middleware, telemetry, or function invocation support.

    Warning:
        **This class should not normally be used directly.** It does not include middleware,
        telemetry, or function invocation support that you most likely need. If you do use it,
        you should consider which additional layers to apply. There is a defined ordering that
        you should follow:

        1. **FunctionInvocationLayer** - Owns the tool/function calling loop and routes function middleware
        2. **ChatMiddlewareLayer** - Applies chat middleware per model call and stays outside telemetry
        3. **ChatTelemetryLayer** - Must stay inside chat middleware for correct per-call telemetry

        Use ``AnthropicClient`` instead for a fully-featured client with all layers applied.
    """

    OTEL_PROVIDER_NAME: ClassVar[str] = "anthropic"

    def __init__(
        self,
        *,
        api_key: str | SecretString | None = None,
        model: str | None = None,
        base_url: str | None = None,
        anthropic_client: AnthropicAsyncClient | None = None,
        additional_beta_flags: list[str] | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a raw Anthropic client.

        Keyword Args:
            api_key: The Anthropic API key to use for authentication.
            model: The model to use.
            base_url: Optional base URL for the Anthropic API endpoint. Useful for Foundry or
                other compatible deployments. Falls back to ``ANTHROPIC_BASE_URL`` env variable.
            anthropic_client: An existing Anthropic client to use. If not provided, one will be created.
                This can be used to further configure the client before passing it in.
                For instance if you need to set a different base_url for testing or private deployments.
            additional_beta_flags: Additional beta flags to enable on the client.
                The default flag is "mcp-client-2025-04-04".
            additional_properties: Additional properties stored on the client instance.
            env_file_path: Path to environment file for loading settings.
            env_file_encoding: Encoding of the environment file.

        Examples:
            .. code-block:: python

                from agent_framework.anthropic import RawAnthropicClient
                from azure.identity.aio import DefaultAzureCredential

                # Using environment variables
                # Set ANTHROPIC_API_KEY=your_anthropic_api_key
                # ANTHROPIC_CHAT_MODEL=claude-sonnet-4-5-20250929

                # Or passing parameters directly
                client = RawAnthropicClient(
                    model="claude-sonnet-4-5-20250929",
                    api_key="your_anthropic_api_key",
                )

                # Or with a custom base URL (e.g. for Foundry-compatible endpoints)
                client = RawAnthropicClient(
                    model="claude-sonnet-4-5-20250929",
                    api_key="your_anthropic_api_key",
                    base_url="https://custom-anthropic-endpoint.com",
                )

                # Or loading from a .env file
                client = RawAnthropicClient(env_file_path="path/to/.env")

                # Or passing in an existing client
                from anthropic import AsyncAnthropic

                anthropic_client = AsyncAnthropic(
                    api_key="your_anthropic_api_key", base_url="https://custom-anthropic-endpoint.com"
                )
                client = RawAnthropicClient(
                    model="claude-sonnet-4-5-20250929",
                    anthropic_client=anthropic_client,
                )

                # Using custom ChatOptions with type safety:
                from typing import TypedDict
                from agent_framework.anthropic import AnthropicChatOptions


                class MyOptions(AnthropicChatOptions, total=False):
                    my_custom_option: str


                client: RawAnthropicClient[MyOptions] = RawAnthropicClient(model="claude-sonnet-4-5-20250929")
                response = await client.get_response("Hello", options={"my_custom_option": "value"})

        """
        anthropic_settings = load_settings(
            AnthropicSettings,
            env_prefix="ANTHROPIC_",
            api_key=api_key,
            chat_model=model,
            base_url=base_url,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )

        api_key_secret = anthropic_settings.get("api_key")
        model_setting = anthropic_settings.get("chat_model")
        base_url_setting = anthropic_settings.get("base_url")

        owns_client = anthropic_client is None
        if anthropic_client is None:
            if api_key_secret is None:
                raise ValueError(
                    "Anthropic API key is required. Set via 'api_key' parameter "
                    "or 'ANTHROPIC_API_KEY' environment variable."
                )

            anthropic_client = AsyncAnthropic(
                api_key=api_key_secret.get_secret_value(),
                base_url=base_url_setting,
                default_headers={"User-Agent": get_user_agent()},
            )

        # Initialize parent
        super().__init__(
            additional_properties=additional_properties,
        )

        # Initialize instance variables
        self.anthropic_client = anthropic_client
        self._owns_client = owns_client
        self._client_closed = False
        self.additional_beta_flags = additional_beta_flags or []
        self.model = model_setting

    @override
    async def close(self) -> None:
        """Close the internally created SDK client, leaving supplied credentials open."""
        if self._owns_client and not self._client_closed:
            await self.anthropic_client.close()
            self._client_closed = True

    # region Static factory methods for hosted tools

    @staticmethod
    def get_code_interpreter_tool(
        *,
        type_name: str | None = None,
        name: str = "code_execution",
    ) -> dict[str, Any]:
        """Create a code interpreter tool configuration for Anthropic.

        Keyword Args:
            type_name: Override the tool type name. Defaults to "code_execution_20250825".
            name: The name for this tool. Defaults to "code_execution".

        Returns:
            A dict-based tool configuration ready to pass to an Agent.

        Examples:
            .. code-block:: python

                from agent_framework.anthropic import AnthropicClient

                tool = AnthropicClient.get_code_interpreter_tool()
                agent = AnthropicClient().as_agent(tools=[tool])
        """
        return {"type": type_name or "code_execution_20250825", "name": name}

    @staticmethod
    def get_web_search_tool(
        *,
        type_name: str | None = None,
        name: str = "web_search",
    ) -> dict[str, Any]:
        """Create a web search tool configuration for Anthropic.

        Keyword Args:
            type_name: Override the tool type name. Defaults to "web_search_20250305".
            name: The name for this tool. Defaults to "web_search".

        Returns:
            A dict-based tool configuration ready to pass to an Agent.

        Examples:
            .. code-block:: python

                from agent_framework.anthropic import AnthropicClient

                tool = AnthropicClient.get_web_search_tool()
                agent = AnthropicClient().as_agent(tools=[tool])
        """
        return {"type": type_name or "web_search_20250305", "name": name}

    @staticmethod
    def get_shell_tool(
        *,
        func: Callable[..., Any] | FunctionTool,
        description: str | None = None,
        type_name: str | None = None,
        approval_mode: Literal["always_require", "never_require"] | None = None,
    ) -> FunctionTool:
        """Create a local shell FunctionTool for Anthropic.

        This helper wraps ``func`` as a shell-enabled ``FunctionTool`` for local
        execution and configures Anthropic API declaration details via metadata.

        Anthropic always exposes this tool to the model as ``name="bash"`` and
        executes it using a ``bash_*`` tool type.

        Keyword Args:
            func: Python callable or ``FunctionTool`` that executes the requested shell command.
            description: Optional tool description shown to the model.
            type_name: Optional Anthropic shell tool type override.
                Defaults to ``"bash_20250124"`` when omitted.
            approval_mode: Optional approval mode for local execution.

        Returns:
            A shell-enabled ``FunctionTool`` suitable for ``ChatOptions.tools``.
        """
        base_tool: FunctionTool
        if isinstance(func, FunctionTool):
            base_tool = func
            if description is not None:
                base_tool.description = description
            if approval_mode is not None:
                base_tool.approval_mode = approval_mode
        else:
            base_tool = tool(
                func=func,
                description=description,
                approval_mode=approval_mode,
            )

        additional_properties: dict[str, Any] = dict(base_tool.additional_properties or {})
        if type_name:
            additional_properties["type"] = type_name

        if base_tool.func is None:
            raise ValueError("Shell tool requires an executable function.")

        base_tool.additional_properties = additional_properties
        base_tool.kind = SHELL_TOOL_KIND_VALUE
        return base_tool

    @staticmethod
    def get_mcp_tool(
        *,
        name: str,
        url: str,
        allowed_tools: list[str] | None = None,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        """Create a hosted MCP tool configuration for Anthropic.

        This configures an MCP (Model Context Protocol) server that will be called
        by Anthropic's service. The tools from this MCP server are executed remotely
        by Anthropic, not locally by your application.

        Note:
            For local MCP execution where your application calls the MCP server
            directly, use the MCP client tools instead of this method.

        Keyword Args:
            name: A label/name for the MCP server.
            url: The URL of the MCP server.
            allowed_tools: List of tool names that are allowed to be used from this MCP server.
            authorization_token: Authorization token for the MCP server (e.g., Bearer token).

        Returns:
            A dict-based tool configuration ready to pass to an Agent.

        Examples:
            .. code-block:: python

                from agent_framework.anthropic import AnthropicClient

                tool = AnthropicClient.get_mcp_tool(
                    name="GitHub",
                    url="https://api.githubcopilot.com/mcp/",
                    authorization_token="Bearer ghp_xxx",
                )
                agent = AnthropicClient().as_agent(tools=[tool])
        """
        result: dict[str, Any] = {
            "type": "mcp",
            "server_label": name.replace(" ", "_"),
            "server_url": url,
        }

        if allowed_tools:
            result["allowed_tools"] = allowed_tools

        if authorization_token:
            result["headers"] = {"authorization": authorization_token}

        return result

    # endregion

    # region Get response methods

    @override
    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        options: Mapping[str, Any],
        stream: bool = False,
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        # prepare
        request_state = _AnthropicRequestState()
        run_options = self._prepare_options(messages, options, request_state, **kwargs)

        if stream:
            # Streaming mode

            async def _stream_turn(
                turn_request_state: _AnthropicRequestState,
            ) -> AsyncIterable[ChatResponseUpdate]:
                # Anthropic streams cumulative usage snapshots (message_start seeds it,
                # each message_delta carries the running total), so thread a per-stream
                # accumulator to _process_stream_event to emit increments instead.
                # raw_usage_carry keeps last-seen input/cache components when a later
                # snapshot omits them (cache_* often only appear on message_start).
                emitted_usage: dict[str, int] = {}
                raw_usage_carry: dict[str, int] = {}
                local_function_call_started = False
                open_local_function_call_blocks: set[int] = set()
                message_stop_received = False
                try:
                    async for chunk in await self.anthropic_client.beta.messages.create(**run_options, stream=True):
                        parsed_chunk = self._process_stream_event(
                            chunk,
                            emitted_usage,
                            request_state=turn_request_state,
                            raw_usage_carry=raw_usage_carry,
                        )
                        if chunk.type == "content_block_start" and parsed_chunk is not None:
                            if any(
                                content.type == "function_call" and not content.informational_only
                                for content in parsed_chunk.contents
                            ):
                                local_function_call_started = True
                                open_local_function_call_blocks.add(chunk.index)
                        elif chunk.type == "content_block_stop":
                            open_local_function_call_blocks.discard(chunk.index)
                        elif chunk.type == "message_delta" and chunk.delta.stop_reason is not None:
                            turn_request_state.stream_stop_reason = chunk.delta.stop_reason
                        elif chunk.type == "message_stop":
                            message_stop_received = True
                            if local_function_call_started and (
                                open_local_function_call_blocks or turn_request_state.stream_stop_reason != "tool_use"
                            ):
                                raise ResponseInvalidatedException(
                                    "Anthropic invalidated partial response output; "
                                    "local function calls must not execute."
                                )
                        if parsed_chunk:
                            yield parsed_chunk
                    if local_function_call_started and not message_stop_received:
                        raise ResponseInvalidatedException(
                            "Anthropic invalidated partial response output after the response ended without "
                            "message_stop; local function calls must not execute."
                        )
                except asyncio.CancelledError:
                    raise
                except ResponseInvalidatedException:
                    raise
                except Exception as ex:
                    if local_function_call_started:
                        raise ResponseInvalidatedException(
                            "Anthropic invalidated partial response output after the response stream failed; "
                            "local function calls must not execute.",
                            inner_exception=ex,
                        ) from ex
                    if isinstance(ex, AgentFrameworkException):
                        raise
                    raise _wrap_anthropic_error(ex) from ex

            async def _stream() -> AsyncIterable[ChatResponseUpdate]:
                mark_feature_used(FeatureIndex.ANTHROPIC)
                for continuation_index in range(_MAX_PAUSE_TURN_CONTINUATIONS + 1):
                    turn_request_state = (
                        request_state
                        if continuation_index == 0
                        else _AnthropicRequestState(tool_name_aliases=dict(request_state.tool_name_aliases))
                    )
                    turn_updates: list[ChatResponseUpdate] = []
                    async for update in _stream_turn(turn_request_state):
                        turn_updates.append(update)
                        yield update
                    turn_response = self._finalize_response_updates(
                        turn_updates,
                        response_format=options.get("response_format"),
                    )
                    if (
                        turn_response.finish_reason != "pause_turn"
                        or continuation_index == _MAX_PAUSE_TURN_CONTINUATIONS
                    ):
                        return
                    if not self._append_pause_turn_messages_for_anthropic(
                        run_options,
                        turn_response.messages,
                        turn_request_state,
                    ):
                        return

            return self._build_response_stream(_stream(), response_format=options.get("response_format"))

        # Non-streaming mode
        async def _get_response() -> ChatResponse:
            mark_feature_used(FeatureIndex.ANTHROPIC)
            accumulated_messages: list[Message] = []
            aggregated_usage: UsageDetails | None = None
            raw_messages: list[BetaMessage] = []
            for continuation_index in range(_MAX_PAUSE_TURN_CONTINUATIONS + 1):
                turn_request_state = (
                    request_state
                    if continuation_index == 0
                    else _AnthropicRequestState(tool_name_aliases=dict(request_state.tool_name_aliases))
                )
                try:
                    message = await self.anthropic_client.beta.messages.create(**run_options, stream=False)
                except AgentFrameworkException:
                    raise
                except Exception as ex:
                    raise _wrap_anthropic_error(ex) from ex
                response = self._process_message(message, options, request_state=turn_request_state)
                accumulated_messages.extend(response.messages)
                aggregated_usage = add_usage_details(aggregated_usage, response.usage_details)
                raw_messages.append(message)
                should_continue = (
                    message.stop_reason == "pause_turn"
                    and continuation_index < _MAX_PAUSE_TURN_CONTINUATIONS
                    and self._append_pause_turn_messages_for_anthropic(
                        run_options,
                        response.messages,
                        turn_request_state,
                    )
                )
                if should_continue:
                    continue
                response.messages = accumulated_messages
                response.usage_details = aggregated_usage
                response.raw_representation = raw_messages if len(raw_messages) > 1 else message
                return response
            raise RuntimeError("Anthropic pause-turn continuation loop exited unexpectedly.")

        return _get_response()

    # region Prep methods

    def _append_pause_turn_messages_for_anthropic(
        self,
        run_options: dict[str, Any],
        messages: Sequence[Message],
        request_state: _AnthropicRequestState,
    ) -> bool:
        """Append faithfully replayable paused assistant content without a synthetic user turn."""
        unsupported_types = set(request_state.dropped_content_types)
        unsupported_types.update(
            content.type
            for message in messages
            for content in message.contents
            if not self._is_pause_turn_content_replayable(content)
        )
        if unsupported_types:
            # Sorting is only for deterministic diagnostics; replay behavior does not depend on type order.
            sorted_unsupported_types = sorted(unsupported_types)
            logger.warning(
                "Anthropic pause_turn content cannot be replayed faithfully; returning the paused response. "
                "Unsupported content types: %s",
                ", ".join(sorted_unsupported_types),
            )
            return False

        prepared_messages = cast(list[dict[str, Any]], run_options["messages"])
        for message in messages:
            prepared_messages.extend(self._prepare_message_groups_for_anthropic(message))
        return True

    def _is_pause_turn_content_replayable(self, content: Content) -> bool:
        """Return whether the Anthropic serializer preserves this paused content item."""
        if content.type == "text_reasoning" and self._is_redacted_thinking_content(content):
            return bool(content.protected_data)
        if content.type in _PAUSE_TURN_REPLAYABLE_CONTENT_TYPES:
            return True
        if content.type == "function_call":
            try:
                return self._prepare_server_tool_call_for_anthropic(content) is not None
            except ContentError:
                return False
        if content.type == "function_result":
            try:
                block = self._server_tool_block(content)
            except ContentError:
                return False
            return bool(block is not None and block.get("type") in _SERVER_TOOL_RESULT_TYPES and "content" in block)
        return False

    def _prepare_options(
        self,
        messages: Sequence[Message],
        options: Mapping[str, Any],
        request_state: _AnthropicRequestState | None = None,
        /,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Create run options for the Anthropic client based on messages and options.

        Args:
            messages: The list of chat messages.
            options: The options dict.
            request_state: State used to parse the response for this request.
            kwargs: Additional keyword arguments.

        Returns:
            A dictionary of run options for the Anthropic client.
        """
        request_state = request_state or _AnthropicRequestState()
        # Start with a copy of options, excluding keys we handle separately
        run_options: dict[str, Any] = {
            k: v
            for k, v in options.items()
            if v is not None and k not in {"instructions", "response_format", "additional_beta_flags"}
        }
        # Framework-level options handled elsewhere; do not forward as raw Anthropic request kwargs.
        run_options.pop("allow_multiple_tool_calls", None)
        # Stream mode is controlled explicitly at call sites.
        run_options.pop("stream", None)

        _apply_option_translations(run_options)

        # Filter out framework kwargs that should not be passed to the Anthropic API.
        # This includes underscore-prefixed internal objects (like _function_middleware_pipeline)
        # and framework kwargs like 'thread' and 'middleware'.
        filtered_kwargs = {
            k: v
            for k, v in kwargs.items()
            if not k.startswith("_") and k not in {"thread", "middleware", "additional_beta_flags"}
        }
        _apply_option_translations(filtered_kwargs)
        run_options.update(filtered_kwargs)
        _drop_unsupported_sampling_options(run_options)

        # system message - Anthropic expects system instructions as a separate request parameter
        instructions = options.get("instructions")
        if instructions is not None:
            if self._is_text_instructions(instructions):
                run_options["system"] = self._prepare_text_instructions_for_anthropic(messages, instructions)
            else:
                run_options["system"] = self._extract_structured_instructions(messages, instructions)
        elif messages and isinstance(messages[0], Message) and messages[0].role == "system":
            run_options["system"] = messages[0].text

        # model
        if not run_options.get("model"):
            if not self.model:
                raise ValueError("model must be a non-empty string")
            run_options["model"] = self.model

        # max_tokens - Anthropic requires this, default if not provided
        if not run_options.get("max_tokens"):
            run_options["max_tokens"] = ANTHROPIC_DEFAULT_MAX_TOKENS

        # messages
        run_options["messages"] = self._prepare_messages_for_anthropic(messages)

        # betas
        run_options["betas"] = self._prepare_betas(options)

        # extra headers
        run_options["extra_headers"] = {"User-Agent": get_user_agent()}

        # Handle user option -> metadata.user_id (Anthropic uses metadata.user_id instead of user)
        if user := run_options.pop("user", None):
            # Copy so the caller's metadata dict is not modified across requests.
            metadata = dict(run_options.get("metadata") or {})
            if "user_id" not in metadata:
                metadata["user_id"] = user
            run_options["metadata"] = metadata

        # tools, mcp servers and tool choice
        if tools_config := self._prepare_tools_for_anthropic(options, request_state=request_state):
            run_options.update(tools_config)

        # response_format - emit Anthropic's GA ``output_config.format`` shape.
        # The deprecated ``output_format`` parameter (gated by the
        # ``structured-outputs-2025-11-13`` beta flag) produced concatenated /
        # malformed JSON when combined with tools — the GA path does not.
        # Merge into any caller-supplied ``output_config`` so e.g. the
        # adaptive-thinking ``effort`` setting survives the transformation.
        response_format = options.get("response_format")
        if response_format is not None:
            output_config = dict(run_options.get("output_config") or {})
            output_config["format"] = self._prepare_response_format(response_format)
            run_options["output_config"] = output_config

        return run_options

    def _extract_structured_instructions(
        self,
        messages: Sequence[Message],
        instructions: Any,
    ) -> Sequence[BetaTextBlockParam] | Sequence[Mapping[str, Any]]:
        """Normalize structured instructions into Anthropic system blocks.

        Plain strings are wrapped as text blocks, which is how instructions contributed later in a run
        (by a context provider or per-run options) arrive alongside caller-supplied blocks.

        Raises:
            ValueError: If a leading system message is present, since that is a second, ambiguous
                source of system content.
        """
        if messages and isinstance(messages[0], Message) and messages[0].role == "system":
            raise ValueError("structured Anthropic instructions cannot be combined with a leading system message.")

        raw_blocks: Sequence[Any] = (
            [instructions] if isinstance(instructions, Mapping) else cast(Sequence[Any], instructions)
        )
        blocks: list[Any] = [
            {"type": "text", "text": block} if isinstance(block, str) else block for block in raw_blocks
        ]
        return cast(Sequence[BetaTextBlockParam] | Sequence[Mapping[str, Any]], blocks)

    def _prepare_text_instructions_for_anthropic(self, messages: Sequence[Message], instructions: Any) -> str:
        if isinstance(instructions, str):
            text_instructions = instructions
        else:
            text_instructions = "\n\n".join(cast(Sequence[str], instructions))

        if messages and isinstance(messages[0], Message) and messages[0].role == "system":
            return "\n\n".join(part for part in [text_instructions, messages[0].text] if part)

        return text_instructions

    def _is_text_instructions(self, instructions: Any) -> bool:
        if isinstance(instructions, str):
            return True

        if not isinstance(instructions, Sequence):
            return False

        return all(isinstance(instruction, str) for instruction in cast(Sequence[object], instructions))

    def _prepare_betas(self, options: Mapping[str, Any]) -> set[str]:
        """Prepare the beta flags for the Anthropic API request.

        Args:
            options: The options dict that may contain additional beta flags.

        Returns:
            A set of beta flag strings to include in the request.
        """
        return {
            *BETA_FLAGS,
            *self.additional_beta_flags,
            *options.get("additional_beta_flags", []),
        }

    def _prepare_response_format(self, response_format: type[BaseModel] | dict[str, Any]) -> dict[str, Any]:
        """Build the ``output_config.format`` payload for Anthropic structured outputs.

        Args:
            response_format: Either a Pydantic model class or a dict with the schema specification.
                If a dict, it can be in OpenAI-style format with "json_schema" key,
                or direct format with "schema" key, or the raw schema dict itself.

        Returns:
            A ``{"type": "json_schema", "schema": ...}`` dict — the value placed
            under ``output_config["format"]`` on the GA structured-outputs path.
        """
        if isinstance(response_format, dict):
            if "json_schema" in response_format:
                schema = response_format["json_schema"].get("schema", {})
            elif "schema" in response_format:
                schema = response_format["schema"]
            else:
                schema = response_format

            if isinstance(schema, dict):
                # Copy, so the caller's response_format is not changed for later requests.
                schema = copy.deepcopy(cast(dict[str, Any], schema))
                schema["additionalProperties"] = False
                _forbid_additional_properties(schema)

            return {
                "type": "json_schema",
                "schema": schema,
            }

        schema = response_format.model_json_schema()
        schema["additionalProperties"] = False
        _forbid_additional_properties(schema)

        return {
            "type": "json_schema",
            "schema": schema,
        }

    def _prepare_messages_for_anthropic(self, messages: Sequence[Message]) -> list[dict[str, Any]]:
        """Prepare a list of ChatMessages for the Anthropic client.

        This skips the first message if it is a system message,
        as Anthropic expects system instructions as a separate parameter.

        Anthropic's API requires that the conversation ends with a user message.
        If the last message is from the assistant, a synthetic user turn is
        appended when it will not break Anthropic tool_use/tool_result pairing.
        """
        # first system message is passed as instructions
        if messages and isinstance(messages[0], Message) and messages[0].role == "system":
            msgs = list(messages[1:])
        else:
            msgs = list(messages)

        result: list[dict[str, Any]] = []
        for msg in msgs:
            result.extend(self._prepare_message_groups_for_anthropic(msg))

        # Anthropic requires the conversation to end with a user message.
        # Append a synthetic user turn so chained agent outputs work as
        # valid context for the next agent without rewriting the assistant message.
        if result and result[-1].get("role") == "assistant" and not self._message_has_tool_use(result[-1]):
            result.append({"role": "user", "content": "Continue"})

        return result

    def _prepare_message_groups_for_anthropic(self, message: Message) -> list[dict[str, Any]]:
        """Prepare a Message and split Anthropic content blocks into valid role groups."""
        prepared_message = self._prepare_message_for_anthropic(message)
        content = prepared_message.get("content")
        if not isinstance(content, list):
            return [prepared_message]

        default_role = cast(str, prepared_message.get("role", "user"))
        result: list[dict[str, Any]] = []
        current_role: str | None = None
        current_content: list[dict[str, Any]] = []

        for content_block in cast(list[dict[str, Any]], content):
            block_role = self._role_for_anthropic_content_block(content_block, default_role)
            if current_content and current_role != block_role:
                result.append({"role": current_role, "content": current_content})
                current_content = []
            current_role = block_role
            current_content.append(content_block)

        if current_content:
            result.append({"role": current_role or default_role, "content": current_content})

        return result or [prepared_message]

    def _role_for_anthropic_content_block(self, content_block: Mapping[str, Any], default_role: str) -> str:
        """Return the Anthropic message role required for a content block."""
        match content_block:
            case {
                "type": (
                    "tool_use" | "mcp_tool_use" | "server_tool_use" | "web_fetch_tool_result" | "web_search_tool_result"
                )
            }:
                return "assistant"
            case {"type": "tool_result" | "mcp_tool_result"}:
                return "user"
            case _:
                return default_role

    def _message_has_tool_use(self, message: dict[str, Any]) -> bool:
        """Return whether an Anthropic message contains tool_use blocks."""
        content: object = message.get("content")
        if not isinstance(content, list):
            return False

        content_blocks = cast(list[object], content)
        for content_block in content_blocks:
            match content_block:
                case {"type": "tool_use" | "mcp_tool_use" | "server_tool_use"}:
                    return True
                case _:
                    pass

        return False

    @staticmethod
    def _generate_reasoning_id() -> str:
        """Return a fresh identity for one reasoning item.

        Anthropic reasoning blocks have no provider identity of their own, and response
        aggregation folds adjacent reasoning chunks without ids into one item. Giving each
        parsed reasoning block its own id keeps consecutive ``thinking`` and
        ``redacted_thinking`` blocks distinct when a streamed response is finalized.
        """
        return f"reasoning-{uuid4().hex}"

    @staticmethod
    def _native_reasoning_block_type(content: Content) -> Any:
        """Return the Anthropic native block type recorded on a reasoning item, if any."""
        return get_namespaced_value(
            content.additional_properties,
            _ANTHROPIC_ADDITIONAL_PROPS_NAMESPACE,
            _REASONING_BLOCK_KEY,
        )

    @classmethod
    def _is_redacted_thinking_content(cls, content: Content) -> bool:
        """Return whether this reasoning item carries an Anthropic redacted-thinking payload."""
        return cls._native_reasoning_block_type(content) == _REASONING_BLOCK_REDACTED_THINKING

    @classmethod
    def _is_thinking_content(cls, content: Content) -> bool:
        """Return whether this reasoning item was parsed from an Anthropic ``thinking`` block."""
        return cls._native_reasoning_block_type(content) == _REASONING_BLOCK_THINKING

    @staticmethod
    def _server_tool_block(content: Content) -> Mapping[str, Any] | None:
        """Return validated persisted Anthropic server-tool metadata."""
        block = get_namespaced_value(
            content.additional_properties,
            _ANTHROPIC_ADDITIONAL_PROPS_NAMESPACE,
            _SERVER_TOOL_BLOCK_KEY,
        )
        if block is None:
            return None
        if not isinstance(block, Mapping):
            raise ContentError("Anthropic server-tool replay metadata must be a mapping.")
        return cast(Mapping[str, Any], block)

    def _prepare_server_tool_call_for_anthropic(self, content: Content) -> dict[str, Any] | None:
        """Reconstruct an Anthropic server_tool_use block when this is a hosted call."""
        block = self._server_tool_block(content)
        is_server_tool = bool(content.call_id and content.call_id.startswith(_SERVER_TOOL_USE_ID_PREFIX))
        if block is not None:
            block_type = block.get("type")
            if block_type != "server_tool_use":
                raise ContentError(f"Unsupported Anthropic server-tool call metadata type: {block_type!r}.")
            is_server_tool = True
        if not is_server_tool:
            return None

        result: dict[str, Any] = {
            "type": "server_tool_use",
            "id": content.call_id,
            "name": content.name,
            "input": content.parse_arguments(),
        }
        if block is not None and (caller := block.get("caller")) is not None:
            if not isinstance(caller, Mapping):
                raise ContentError("Anthropic server-tool caller metadata must be a mapping.")
            result["caller"] = dict(cast(Mapping[str, Any], caller))
        return result

    def _prepare_server_tool_result_for_anthropic(self, content: Content) -> dict[str, Any] | None:
        """Reconstruct an Anthropic server-tool result block from persisted metadata."""
        block = self._server_tool_block(content)
        if block is None:
            if content.call_id and content.call_id.startswith(_SERVER_TOOL_USE_ID_PREFIX):
                raise ContentError(
                    f"Anthropic server-tool result {content.call_id!r} cannot be replayed because its provider "
                    "metadata is missing."
                )
            return None

        block_type = block.get("type")
        if block_type not in _SERVER_TOOL_RESULT_TYPES:
            raise ContentError(f"Unsupported Anthropic server-tool result metadata type: {block_type!r}.")
        if "content" not in block:
            raise ContentError("Anthropic server-tool result metadata is missing content.")

        result: dict[str, Any] = {
            "type": block_type,
            "tool_use_id": content.call_id,
            "content": block["content"],
        }
        if (caller := block.get("caller")) is not None:
            if not isinstance(caller, Mapping):
                raise ContentError("Anthropic server-tool caller metadata must be a mapping.")
            result["caller"] = dict(cast(Mapping[str, Any], caller))
        return result

    @staticmethod
    def _prepare_mcp_tool_result_content(
        output: McpToolResultOutput,
    ) -> str | list[dict[str, Any]]:
        """Render MCP tool result output as Anthropic ``mcp_tool_result`` content.

        Anthropic accepts either a string or a list of text blocks here. Parsed MCP
        results are stored as ``list[Content]``, so replaying them directly would put
        non-serializable ``Content`` objects into the request body. A top-level text
        block mapping is normalized to a one-item list; other mappings are JSON-encoded.
        """
        if output is None:
            return ""
        if isinstance(output, str):
            return output
        if isinstance(output, Mapping):
            mapping_output = output
            if mapping_output.get("type") == "text" and isinstance(mapping_output.get("text"), str):
                return [{"type": "text", "text": mapping_output["text"]}]
            try:
                return json.dumps(dict(mapping_output))
            except (TypeError, ValueError) as exc:
                raise ContentError("MCP tool result mapping is not JSON serializable.") from exc
        if isinstance(output, Sequence) and not isinstance(output, (bytes, bytearray)):
            text_blocks: list[dict[str, Any]] = []
            for item in output:
                if isinstance(item, Content):
                    if item.type == "text":
                        text_blocks.append({"type": "text", "text": item.text or ""})
                    else:
                        logger.debug(
                            "Ignoring unsupported MCP tool result content type for Anthropic replay: %s",
                            item.type,
                        )
                    continue
                if isinstance(item, Mapping):
                    mapping_item = item
                    text = mapping_item.get("text")
                    if mapping_item.get("type") == "text" and isinstance(text, str):
                        text_blocks.append({"type": "text", "text": text})
                    else:
                        logger.debug(
                            "Ignoring unsupported MCP tool result content type for Anthropic replay: %s",
                            mapping_item.get("type", type(mapping_item).__name__),
                        )
                    continue
                logger.debug(
                    "Ignoring unsupported MCP tool result content type for Anthropic replay: %s",
                    type(item).__name__,
                )
            return text_blocks or ""

        raise ContentError(f"Unsupported MCP tool result output type for Anthropic replay: {type(output).__name__}")

    def _prepare_message_for_anthropic(self, message: Message) -> dict[str, Any]:
        """Prepare a Message for the Anthropic client.

        Args:
            message: The Message to convert.

        Returns:
            A dictionary representing the message in Anthropic format.
        """
        a_content: list[dict[str, Any]] = []
        for content in message.contents:
            match content.type:
                case "text":
                    # Skip empty text content blocks - Anthropic API rejects them
                    if content.text:
                        a_content.append({"type": "text", "text": content.text})
                case "data":
                    if content.has_top_level_media_type("image"):
                        a_content.append({
                            "type": "image",
                            "source": {
                                "data": _get_data_bytes_as_str(content),
                                "media_type": content.media_type,
                                "type": "base64",
                            },
                        })
                    else:
                        logger.debug(f"Ignoring unsupported data content media type: {content.media_type} for now")
                case "uri":
                    if content.has_top_level_media_type("image"):
                        a_content.append({
                            "type": "image",
                            "source": {"type": "url", "url": content.uri},
                        })
                    else:
                        logger.debug(f"Ignoring unsupported data content media type: {content.media_type} for now")
                case "function_call":
                    if server_tool_call := self._prepare_server_tool_call_for_anthropic(content):
                        a_content.append(server_tool_call)
                    else:
                        a_content.append({
                            "type": "tool_use",
                            "id": content.call_id,
                            "name": content.name,
                            "input": content.parse_arguments(),
                        })
                case "function_result":
                    if server_tool_result := self._prepare_server_tool_result_for_anthropic(content):
                        a_content.append(server_tool_result)
                    elif content.items:
                        tool_content: list[dict[str, Any]] = []
                        for item in content.items:
                            if item.type == "text":
                                tool_content.append({"type": "text", "text": item.text or ""})
                            elif item.type == "data" and item.has_top_level_media_type("image"):
                                tool_content.append({
                                    "type": "image",
                                    "source": {
                                        "data": _get_data_bytes_as_str(item),
                                        "media_type": item.media_type,
                                        "type": "base64",
                                    },
                                })
                            elif item.type == "uri" and item.has_top_level_media_type("image"):
                                tool_content.append({
                                    "type": "image",
                                    "source": {"type": "url", "url": item.uri},
                                })
                            else:
                                logger.debug(
                                    "Ignoring unsupported rich content media type in tool result: %s",
                                    item.media_type,
                                )
                        tool_result_content = (
                            tool_content if tool_content else (content.result if content.result is not None else "")
                        )
                        a_content.append({
                            "type": "tool_result",
                            "tool_use_id": content.call_id,
                            "content": tool_result_content,
                            "is_error": content.exception is not None,
                        })
                    else:
                        a_content.append({
                            "type": "tool_result",
                            "tool_use_id": content.call_id,
                            "content": content.result if content.result is not None else "",
                            "is_error": content.exception is not None,
                        })
                case "mcp_server_tool_call":
                    mcp_call: dict[str, Any] = {
                        "type": "mcp_tool_use",
                        "id": content.call_id,
                        "name": content.tool_name,
                        "server_name": content.server_name or "",
                        "input": content.parse_arguments() or {},
                    }
                    a_content.append(mcp_call)
                case "mcp_server_tool_result":
                    mcp_result: dict[str, Any] = {
                        "type": "mcp_tool_result",
                        "tool_use_id": content.call_id,
                        "content": self._prepare_mcp_tool_result_content(content.output),
                    }
                    is_error = get_namespaced_value(
                        content.additional_properties,
                        _ANTHROPIC_ADDITIONAL_PROPS_NAMESPACE,
                        _MCP_TOOL_RESULT_IS_ERROR_KEY,
                    )
                    if isinstance(is_error, bool):
                        mcp_result["is_error"] = is_error
                    a_content.append(mcp_result)
                case "text_reasoning":
                    if self._is_redacted_thinking_content(content):
                        if not content.protected_data:
                            raise ContentError("Anthropic redacted thinking content is missing its opaque payload.")
                        a_content.append({"type": "redacted_thinking", "data": content.protected_data})
                        continue
                    if content.text is None:
                        if (
                            content.protected_data
                            and a_content
                            and a_content[-1].get("type") == "thinking"
                            and "signature" not in a_content[-1]
                        ):
                            a_content[-1]["signature"] = content.protected_data
                        continue
                    if content.id and not content.protected_data and not self._is_thinking_content(content):
                        a_content.append({"type": "text", "text": content.text})
                        continue
                    thinking_block: dict[str, Any] = {"type": "thinking", "thinking": content.text}
                    if content.protected_data:
                        thinking_block["signature"] = content.protected_data
                    a_content.append(thinking_block)
                case _:
                    logger.debug(f"Ignoring unsupported content type: {content.type} for now")

        return {
            "role": ROLE_MAP.get(message.role, "user"),
            "content": a_content,
        }

    def _prepare_tools_for_anthropic(
        self,
        options: Mapping[str, Any],
        request_state: _AnthropicRequestState | None = None,
    ) -> dict[str, Any] | None:
        """Prepare tools and tool choice configuration for the Anthropic API request.

        Converts FunctionTool to Anthropic format. MCP tools are routed to separate
        mcp_servers parameter. All other tools pass through unchanged.

        Args:
            options: The options dict containing tools and tool choice settings.
            request_state: State used to parse the response for this request.

        Returns:
            A dictionary with tools, mcp_servers, and tool_choice configuration, or None if empty.
        """
        from agent_framework._types import validate_tool_mode

        request_state = request_state or _AnthropicRequestState()
        result: dict[str, Any] = {}
        tools = options.get("tools")

        # Process tools
        if tools:
            tool_list: list[Any] = []
            mcp_server_list: list[Any] = []
            tool_name_aliases: dict[str, str] = {}
            for tool_item in normalize_tools(tools):
                if isinstance(tool_item, FunctionTool) and tool_item.kind == SHELL_TOOL_KIND_VALUE:
                    api_type = (tool_item.additional_properties or {}).get("type", "bash_20250124")
                    tool_name_aliases["bash"] = tool_item.name
                    tool_list.append({
                        "type": api_type,
                        "name": "bash",
                    })
                elif isinstance(tool_item, FunctionTool):
                    tool_list.append({
                        "type": "custom",
                        "name": tool_item.name,
                        "description": tool_item.description,
                        "input_schema": tool_item.parameters(),
                    })
                elif isinstance(tool_item, Mapping) and tool_item.get("type") == "mcp":  # type: ignore[reportUnknownMemberType]
                    # MCP servers must be routed to separate mcp_servers parameter
                    server_def: dict[str, Any] = {
                        "type": "url",
                        "name": tool_item.get("server_label", ""),  # type: ignore[reportUnknownMemberType]
                        "url": tool_item.get("server_url", ""),  # type: ignore[reportUnknownMemberType]
                    }
                    allowed_tools = tool_item.get("allowed_tools")  # type: ignore[reportUnknownMemberType]
                    if isinstance(allowed_tools, Sequence) and not isinstance(allowed_tools, str):
                        server_def["tool_configuration"] = {
                            "allowed_tools": [str(item) for item in allowed_tools]  # pyright: ignore[reportUnknownArgumentType,reportUnknownVariableType]
                        }
                    headers = tool_item.get("headers")  # type: ignore[reportUnknownMemberType]
                    authorization = headers.get("authorization") if isinstance(headers, Mapping) else None  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
                    if isinstance(authorization, str):
                        server_def["authorization_token"] = authorization
                    mcp_server_list.append(server_def)
                else:
                    # Pass through all other tools (dicts, SDK types) unchanged
                    tool_list.append(tool_item)

            if tool_list:
                result["tools"] = tool_list
            if mcp_server_list:
                result["mcp_servers"] = mcp_server_list
            request_state.tool_name_aliases = tool_name_aliases
        else:
            request_state.tool_name_aliases = {}

        # Process tool choice
        allow_multiple = options.get("allow_multiple_tool_calls")
        if options.get("tool_choice") is None:
            # Anthropic only exposes parallel tool use through tool_choice, so carry the setting
            # on its default "auto" mode (e.g. after the function loop resets tool_choice="required").
            if allow_multiple is not None and result.get("tools"):
                result["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": not allow_multiple}
            return result or None
        tool_mode = validate_tool_mode(options.get("tool_choice"))
        if tool_mode is None:
            return result or None
        if "allowed_tools" in tool_mode:
            logger.warning("allowed_tools is not supported by Anthropic; the setting will be ignored")
        match tool_mode.get("mode"):
            case "auto":
                tool_choice: dict[str, Any] = {"type": "auto"}
                if allow_multiple is not None:
                    tool_choice["disable_parallel_tool_use"] = not allow_multiple
                result["tool_choice"] = tool_choice
            case "required":
                if "required_function_name" in tool_mode:
                    required_name = tool_mode["required_function_name"]
                    api_tool_name = next(
                        (
                            api_name
                            for api_name, local_name in request_state.tool_name_aliases.items()
                            if local_name == required_name
                        ),
                        required_name,
                    )
                    tool_choice = {
                        "type": "tool",
                        "name": api_tool_name,
                    }
                else:
                    tool_choice = {"type": "any"}
                if allow_multiple is not None:
                    tool_choice["disable_parallel_tool_use"] = not allow_multiple
                result["tool_choice"] = tool_choice
            case "none":
                result["tool_choice"] = {"type": "none"}
            case _:
                logger.debug(f"Ignoring unsupported tool choice mode: {tool_mode} for now")

        return result or None

    # region Response Processing Methods

    def _process_message(
        self,
        message: BetaMessage,
        options: Mapping[str, Any],
        request_state: _AnthropicRequestState | None = None,
    ) -> ChatResponse:
        """Process the response from the Anthropic client.

        Args:
            message: The message returned by the Anthropic client.
            options: The options dict used for the request.
            request_state: State used to parse this response.

        Returns:
            A ChatResponse object containing the processed response.
        """
        contents = self._parse_contents_from_anthropic(message.content, request_state=request_state)
        if message.stop_reason != "tool_use" and any(
            content.type == "function_call" and not content.informational_only for content in contents
        ):
            raise ResponseInvalidatedException(
                "Anthropic invalidated partial response output; local function calls must not execute."
            )

        return ChatResponse(
            response_id=message.id,
            messages=[
                Message(
                    role="assistant",
                    contents=contents,
                    message_id=message.id,
                    raw_representation=message,
                )
            ],
            usage_details=self._parse_usage_from_anthropic(message.usage),
            model=message.model,
            finish_reason=_map_finish_reason(message.stop_reason),
            response_format=options.get("response_format"),
            raw_representation=message,
        )

    def _process_stream_event(
        self,
        event: BetaRawMessageStreamEvent,
        emitted_usage: dict[str, int] | None = None,
        request_state: _AnthropicRequestState | None = None,
        raw_usage_carry: dict[str, int] | None = None,
    ) -> ChatResponseUpdate | None:
        """Process a streaming event from the Anthropic client.

        Args:
            event: The streaming event returned by the Anthropic client.
            emitted_usage: Per-stream accumulator of the cumulative usage already
                emitted, used to convert Anthropic's cumulative usage snapshots into
                increments (see ``_incremental_usage``). Pass ``None`` for a one-off
                event to keep the snapshot unchanged.
            request_state: State used to parse this stream.
            raw_usage_carry: Per-stream last-seen Anthropic input/cache token
                components. Streaming deltas often omit ``cache_*`` fields that were
                only present on ``message_start``; carrying them forward keeps
                ``input_token_count`` inclusive of cache tokens across the stream.

        Returns:
            A ChatResponseUpdate object containing the processed update.
        """
        match event.type:
            case "message_start":
                usage_details: list[Content] = []
                if event.message.usage and (
                    details := self._parse_usage_from_anthropic(event.message.usage, raw_usage_carry=raw_usage_carry)
                ):
                    usage_details.append(
                        Content.from_usage(
                            usage_details=self._incremental_usage(details, emitted_usage),
                            merge_mode="append",
                        )
                    )

                return ChatResponseUpdate(
                    role="assistant",
                    response_id=event.message.id,
                    message_id=event.message.id,
                    contents=[
                        *self._parse_contents_from_anthropic(
                            event.message.content,
                            request_state=request_state,
                            streaming=True,
                        ),
                        *usage_details,
                    ],
                    model=event.message.model,
                    finish_reason=_map_finish_reason(event.message.stop_reason),
                    raw_representation=event,
                )
            case "message_delta":
                usage = self._parse_usage_from_anthropic(event.usage, raw_usage_carry=raw_usage_carry)
                return ChatResponseUpdate(
                    contents=[
                        Content.from_usage(
                            usage_details=self._incremental_usage(usage, emitted_usage),
                            merge_mode="append",
                            raw_representation=event.usage,
                        )
                    ]
                    if usage
                    else [],
                    finish_reason=_map_finish_reason(event.delta.stop_reason),
                    raw_representation=event,
                )
            case "message_stop":
                logger.debug("Received message_stop event; no content to process.")
            case "content_block_start":
                contents = self._parse_contents_from_anthropic(
                    [event.content_block],
                    request_state=request_state,
                    streaming=True,
                )
                return ChatResponseUpdate(
                    contents=contents,
                    raw_representation=event,
                )
            case "content_block_delta":
                contents = self._parse_contents_from_anthropic(
                    [event.delta],
                    request_state=request_state,
                    streaming=True,
                )
                return ChatResponseUpdate(
                    contents=contents,
                    raw_representation=event,
                )
            case "content_block_stop":
                logger.debug("Received content_block_stop event; no content to process.")
            case _:
                logger.debug(f"Ignoring unsupported event type: {event.type}")
        return None

    def _parse_usage_from_anthropic(
        self,
        usage: BetaUsage | BetaMessageDeltaUsage | None,
        *,
        raw_usage_carry: dict[str, int] | None = None,
    ) -> UsageDetails | None:
        """Parse usage details from the Anthropic message usage.

        When ``raw_usage_carry`` is provided (streaming), last-seen ``input_tokens`` /
        ``cache_*`` components are reused if the current snapshot omits them. Anthropic
        often reports cache tokens only on ``message_start``; without the carry,
        a later ``message_delta`` with a higher ``input_tokens`` and omitted cache
        fields would under-count ``input_token_count`` after incremental conversion.
        """
        if not usage:
            return None
        usage_details = UsageDetails(output_token_count=usage.output_tokens)
        # Anthropic's input_tokens excludes cache_creation and cache_read; total
        # input (and gen_ai.usage.input_tokens) must include them, matching other
        # connectors and the GenAI semconv.
        input_tokens = usage.input_tokens
        cache_creation = usage.cache_creation_input_tokens
        cache_read = usage.cache_read_input_tokens
        if raw_usage_carry is not None:
            if input_tokens is not None:
                raw_usage_carry["input_tokens"] = input_tokens
            else:
                input_tokens = raw_usage_carry.get("input_tokens")
            if cache_creation is not None:
                raw_usage_carry["cache_creation_input_tokens"] = cache_creation
            else:
                cache_creation = raw_usage_carry.get("cache_creation_input_tokens")
            if cache_read is not None:
                raw_usage_carry["cache_read_input_tokens"] = cache_read
            else:
                cache_read = raw_usage_carry.get("cache_read_input_tokens")

        input_total = input_tokens if input_tokens is not None else None
        if cache_creation is not None:
            usage_details["anthropic.cache_creation_input_tokens"] = cache_creation
            usage_details["cache_creation_input_token_count"] = cache_creation
            if input_total is not None:
                input_total += cache_creation
            else:
                input_total = cache_creation
        if cache_read is not None:
            usage_details["anthropic.cache_read_input_tokens"] = cache_read
            usage_details["cache_read_input_token_count"] = cache_read
            if input_total is not None:
                input_total += cache_read
            else:
                input_total = cache_read
        if input_total is not None:
            usage_details["input_token_count"] = input_total
        return usage_details

    @staticmethod
    def _incremental_usage(cumulative: UsageDetails, emitted: dict[str, int] | None) -> UsageDetails:
        """Convert a cumulative Anthropic usage snapshot into the increment since the last one.

        Anthropic streams cumulative usage: ``message_start`` seeds it (with an
        ``output_tokens`` placeholder of 1) and each ``message_delta`` reports the
        running total for the message, not a per-delta increment. ``ChatResponse.from_updates``
        sums every usage ``Content``, so emitting the raw snapshots inflates the total by
        the earlier ones (e.g. the seed makes ``output_token_count`` land at 26 when the
        API reported 25). Emitting the increment over what has already been emitted makes
        that summation reconstruct the final cumulative usage instead.

        ``emitted`` accumulates the last-seen cumulative value per key and is mutated in
        place; it is threaded across a single stream. When it is ``None`` (e.g. a direct,
        single-event call) the snapshot is returned unchanged.
        """
        if emitted is None:
            return cumulative
        # The increment is cumulative minus what was already emitted, restricted to
        # the keys this snapshot reports (a delta event may carry only a subset).
        # add_usage_details sums int values and skips anything else, so negating the
        # emitted totals and adding them yields exactly that increment.
        negated = UsageDetails()
        for key in cumulative:
            emitted_value = emitted.get(key)
            if isinstance(emitted_value, int):
                negated[key] = -emitted_value
        delta = add_usage_details(cumulative, negated)
        emitted.clear()
        for key, value in cumulative.items():
            if isinstance(value, int):
                emitted[key] = value
        return delta

    def _parse_contents_from_anthropic(
        self,
        content: Sequence[BetaContentBlock | BetaRawContentBlockDelta | BetaTextBlock],
        request_state: _AnthropicRequestState | None = None,
        *,
        streaming: bool = False,
    ) -> list[Content]:
        """Parse contents from the Anthropic message.

        Anthropic does not supply Agent Framework merge modes. Streaming context selects the
        type-specific mapping: text and function-call deltas append, while complete streamed
        code-execution result snapshots replace.
        """
        request_state = request_state or _AnthropicRequestState()
        contents: list[Content] = []
        for content_block in content:
            match content_block.type:
                case "text" | "text_delta":
                    contents.append(
                        Content.from_text(
                            text=content_block.text,
                            merge_mode="append" if streaming else None,
                            raw_representation=content_block,
                            annotations=self._parse_citations_from_anthropic(content_block),
                        )
                    )
                case "citations_delta":
                    # Streaming delivers each citation as its own delta on the open text block;
                    # surface it as an empty appended text so the annotation merges into that text.
                    contents.append(
                        Content.from_text(
                            text="",
                            merge_mode="append" if streaming else None,
                            raw_representation=content_block,
                            annotations=self._parse_citations_from_anthropic(content_block),
                        )
                    )
                case "tool_use" | "mcp_tool_use" | "server_tool_use":
                    request_state.active_call_id = content_block.id
                    request_state.active_call_content_type = content_block.type
                    request_state.active_call_is_function_call = False
                    if content_block.type == "mcp_tool_use":
                        contents.append(
                            Content.from_mcp_server_tool_call(
                                call_id=content_block.id,
                                tool_name=content_block.name,
                                server_name=getattr(content_block, "server_name", None),
                                arguments=content_block.input,
                                raw_representation=content_block,
                            )
                        )
                    elif "code_execution" in (content_block.name or ""):
                        contents.append(
                            Content.from_code_interpreter_tool_call(
                                call_id=content_block.id,
                                inputs=[
                                    Content.from_text(
                                        text=str(content_block.input),
                                        raw_representation=content_block,
                                    )
                                ],
                                merge_mode="append" if streaming else None,
                                raw_representation=content_block,
                            )
                        )
                    else:
                        request_state.active_call_is_function_call = True
                        resolved_tool_name = request_state.tool_name_aliases.get(content_block.name, content_block.name)
                        contents.append(
                            Content.from_function_call(
                                call_id=content_block.id,
                                name=resolved_tool_name,
                                arguments=content_block.input,
                                informational_only=content_block.type == "server_tool_use",
                                hosted=content_block.type == "server_tool_use",
                                merge_mode="append" if streaming else None,
                                additional_properties=(
                                    _server_tool_block_metadata(content_block)
                                    if content_block.type == "server_tool_use"
                                    else None
                                ),
                                raw_representation=content_block,
                            )
                        )
                case "mcp_tool_result":
                    parsed_output: list[Content] | None = None
                    if content_block.content:
                        if isinstance(content_block.content, list):
                            parsed_output = self._parse_contents_from_anthropic(
                                content_block.content,
                                request_state,
                                streaming=streaming,
                            )
                        elif isinstance(content_block.content, (str, bytes)):
                            parsed_output = [
                                Content.from_text(
                                    text=str(content_block.content),
                                    raw_representation=content_block,
                                )
                            ]
                        else:
                            parsed_output = self._parse_contents_from_anthropic(
                                [content_block.content],
                                request_state,
                                streaming=streaming,
                            )
                    is_error = getattr(content_block, "is_error", None)
                    additional_properties = (
                        with_namespaced_value(
                            None,
                            _ANTHROPIC_ADDITIONAL_PROPS_NAMESPACE,
                            _MCP_TOOL_RESULT_IS_ERROR_KEY,
                            is_error,
                        )
                        if isinstance(is_error, bool)
                        else None
                    )
                    contents.append(
                        Content.from_mcp_server_tool_result(
                            call_id=content_block.tool_use_id,
                            output=parsed_output,
                            additional_properties=additional_properties,
                            raw_representation=content_block,
                        )
                    )
                case "web_search_tool_result" | "web_fetch_tool_result":
                    contents.append(
                        Content.from_function_result(
                            call_id=content_block.tool_use_id,
                            result=content_block.content,
                            additional_properties=_server_tool_block_metadata(content_block, include_content=True),
                            raw_representation=content_block,
                        )
                    )
                case "code_execution_tool_result":
                    code_outputs: list[Content] = []
                    if content_block.content:
                        if isinstance(content_block.content, BetaCodeExecutionToolResultError):
                            code_outputs.append(
                                Content.from_error(
                                    message=content_block.content.error_code,
                                    raw_representation=content_block.content,
                                )
                            )
                        else:
                            if (
                                isinstance(content_block.content, BetaCodeExecutionResultBlock)
                                and content_block.content.stdout
                            ):
                                code_outputs.append(
                                    Content.from_text(
                                        text=content_block.content.stdout,
                                        raw_representation=content_block.content,
                                    )
                                )
                            if (
                                isinstance(content_block.content, BetaEncryptedCodeExecutionResultBlock)
                                and content_block.content.encrypted_stdout
                            ):
                                code_outputs.append(
                                    Content.from_text(
                                        text=content_block.content.encrypted_stdout,
                                        raw_representation=content_block.content,
                                    )
                                )
                            if content_block.content.stderr:
                                code_outputs.append(
                                    Content.from_error(
                                        message=content_block.content.stderr,
                                        raw_representation=content_block.content,
                                    )
                                )
                            for code_file_content in content_block.content.content:
                                code_outputs.append(
                                    Content.from_hosted_file(
                                        file_id=code_file_content.file_id,
                                        raw_representation=code_file_content,
                                    )
                                )
                    contents.append(
                        Content.from_code_interpreter_tool_result(
                            call_id=content_block.tool_use_id,
                            raw_representation=content_block,
                            outputs=code_outputs,
                            merge_mode="replace" if streaming else None,
                        )
                    )
                case "bash_code_execution_tool_result":
                    shell_outputs: list[Content] = []
                    if content_block.content:
                        if isinstance(
                            content_block.content,
                            BetaBashCodeExecutionToolResultError,
                        ):
                            shell_outputs.append(
                                Content.from_shell_command_output(
                                    stderr=content_block.content.error_code,
                                    timed_out=content_block.content.error_code == "execution_time_exceeded",
                                    raw_representation=content_block.content,
                                )
                            )
                        else:
                            shell_outputs.append(
                                Content.from_shell_command_output(
                                    stdout=content_block.content.stdout or None,
                                    stderr=content_block.content.stderr or None,
                                    exit_code=int(content_block.content.return_code),
                                    timed_out=False,
                                    raw_representation=content_block.content,
                                )
                            )
                            for bash_file_content in content_block.content.content:
                                shell_outputs.append(
                                    Content.from_hosted_file(
                                        file_id=bash_file_content.file_id,
                                        raw_representation=bash_file_content,
                                    )
                                )
                    contents.append(
                        Content.from_shell_tool_result(
                            call_id=content_block.tool_use_id,
                            outputs=shell_outputs,
                            raw_representation=content_block,
                        )
                    )
                case "text_editor_code_execution_tool_result":
                    text_editor_outputs: list[Content] = []
                    match content_block.content.type:
                        case "text_editor_code_execution_tool_result_error":
                            text_editor_outputs.append(
                                Content.from_error(
                                    message=content_block.content.error_code
                                    and getattr(content_block.content, "error_message", ""),
                                    raw_representation=content_block.content,
                                )
                            )
                        case "text_editor_code_execution_view_result":
                            annotations = (
                                [
                                    Annotation(
                                        type="citation",
                                        raw_representation=content_block.content,
                                        annotated_regions=[
                                            TextSpanRegion(
                                                type="text_span",
                                                start_index=content_block.content.start_line,
                                                end_index=content_block.content.start_line
                                                + (content_block.content.num_lines or 0),
                                            )
                                        ],
                                    )
                                ]
                                if content_block.content.num_lines is not None
                                and content_block.content.start_line is not None
                                else None
                            )
                            text_editor_outputs.append(
                                Content.from_text(
                                    text=content_block.content.content,
                                    annotations=annotations,
                                    raw_representation=content_block.content,
                                )
                            )
                        case "text_editor_code_execution_str_replace_result":
                            old_annotation = (
                                Annotation(
                                    type="citation",
                                    raw_representation=content_block.content,
                                    annotated_regions=[
                                        TextSpanRegion(
                                            type="text_span",
                                            start_index=content_block.content.old_start or 0,
                                            end_index=(
                                                (content_block.content.old_start or 0)
                                                + (content_block.content.old_lines or 0)
                                            ),
                                        )
                                    ],
                                )
                                if content_block.content.old_lines is not None
                                and content_block.content.old_start is not None
                                else None
                            )
                            new_annotation = (
                                Annotation(
                                    type="citation",
                                    raw_representation=content_block.content,
                                    snippet="\n".join(content_block.content.lines)  # type: ignore[typeddict-item]
                                    if content_block.content.lines
                                    else None,
                                    annotated_regions=[
                                        TextSpanRegion(
                                            type="text_span",
                                            start_index=content_block.content.new_start or 0,
                                            end_index=(
                                                (content_block.content.new_start or 0)
                                                + (content_block.content.new_lines or 0)
                                            ),
                                        )
                                    ],
                                )
                                if content_block.content.new_lines is not None
                                and content_block.content.new_start is not None
                                else None
                            )
                            annotations = [ann for ann in [old_annotation, new_annotation] if ann is not None]

                            text_editor_outputs.append(
                                Content.from_text(
                                    text=(
                                        "\n".join(content_block.content.lines) if content_block.content.lines else ""
                                    ),
                                    annotations=annotations or None,
                                    raw_representation=content_block.content,
                                )
                            )
                        case "text_editor_code_execution_create_result":
                            text_editor_outputs.append(
                                Content.from_text(
                                    text=f"File update: {content_block.content.is_file_update}",
                                    raw_representation=content_block.content,
                                )
                            )
                    contents.append(
                        Content.from_function_result(
                            call_id=content_block.tool_use_id,
                            result=text_editor_outputs,
                            raw_representation=content_block,
                        )
                    )
                case "input_json_delta":
                    if not request_state.active_call_is_function_call:
                        pass
                    else:
                        call_id = request_state.active_call_id or ""
                        hosted = request_state.active_call_content_type == "server_tool_use"
                        contents.append(
                            Content.from_function_call(
                                call_id=call_id,
                                name="",
                                arguments=content_block.partial_json,
                                informational_only=hosted,
                                hosted=hosted,
                                merge_mode="append" if streaming else None,
                                raw_representation=content_block,
                            )
                        )
                case "redacted_thinking":
                    # Redacted reasoning is opaque provider state. Anthropic requires it to be replayed
                    # unchanged while tool use continues, so keep it as its own reasoning item.
                    contents.append(
                        Content.from_text_reasoning(
                            id=self._generate_reasoning_id(),
                            protected_data=content_block.data,
                            additional_properties={
                                _ANTHROPIC_ADDITIONAL_PROPS_NAMESPACE: {
                                    _REASONING_BLOCK_KEY: _REASONING_BLOCK_REDACTED_THINKING
                                }
                            },
                            merge_mode="replace" if streaming else None,
                            raw_representation=content_block,
                        )
                    )
                case "thinking" | "thinking_delta":
                    contents.append(
                        Content.from_text_reasoning(
                            id=self._generate_reasoning_id() if content_block.type == "thinking" else None,
                            text=content_block.thinking,
                            protected_data=getattr(content_block, "signature", None),
                            additional_properties=(
                                {
                                    _ANTHROPIC_ADDITIONAL_PROPS_NAMESPACE: {
                                        _REASONING_BLOCK_KEY: _REASONING_BLOCK_THINKING
                                    }
                                }
                                if content_block.type == "thinking"
                                else None
                            ),
                            merge_mode="append" if streaming else None,
                            raw_representation=content_block,
                        )
                    )
                case "signature_delta":
                    contents.append(
                        Content.from_text_reasoning(
                            text=None,
                            protected_data=content_block.signature,
                            merge_mode="append" if streaming else None,
                            raw_representation=content_block,
                        )
                    )
                case _:
                    request_state.dropped_content_types.add(content_block.type)
                    logger.debug(f"Ignoring unsupported content type: {content_block.type} for now")
        return contents

    def _parse_citations_from_anthropic(
        self, content_block: BetaContentBlock | BetaRawContentBlockDelta | BetaTextBlock
    ) -> list[Annotation] | None:
        """Parse Anthropic citations into annotations.

        Note:
            Document and search-result citations retain their source coordinates in ``annotated_regions``.
            Their ``annotated_regions_coordinate_space`` is ``"source"`` to distinguish these locations from
            generated-content character offsets. Protocol adapters do not emit these regions as output-text spans.
        """
        content_blocks: Any = getattr(content_block, "citations", None)
        if content_block.type == "citations_delta":
            content_blocks = [content_block.citation]
        if not content_blocks:
            return None
        annotations: list[Annotation] = []
        for citation in content_blocks:
            cit = Annotation(type="citation", raw_representation=citation)
            match citation.type:
                case "char_location":
                    cit["title"] = citation.document_title
                    cit["snippet"] = citation.cited_text
                    if citation.file_id:
                        cit["file_id"] = citation.file_id
                    cit.setdefault("annotated_regions", [])
                    cit["annotated_regions"].append(  # type: ignore[attr-defined]
                        TextSpanRegion(
                            type="text_span",
                            start_index=citation.start_char_index,
                            end_index=citation.end_char_index,
                        )
                    )
                case "page_location":
                    cit["title"] = citation.document_title
                    cit["snippet"] = citation.cited_text
                    if citation.file_id:
                        cit["file_id"] = citation.file_id
                    cit.setdefault("annotated_regions", [])
                    cit["annotated_regions"].append(  # type: ignore[attr-defined]
                        TextSpanRegion(
                            type="text_span",
                            start_index=citation.start_page_number,
                            end_index=citation.end_page_number,
                        )
                    )
                case "content_block_location":
                    cit["title"] = citation.document_title
                    cit["snippet"] = citation.cited_text
                    if citation.file_id:
                        cit["file_id"] = citation.file_id
                    cit.setdefault("annotated_regions", [])
                    cit["annotated_regions"].append(  # type: ignore[attr-defined]
                        TextSpanRegion(
                            type="text_span",
                            start_index=citation.start_block_index,
                            end_index=citation.end_block_index,
                        )
                    )
                case "web_search_result_location":
                    cit["title"] = citation.title
                    cit["snippet"] = citation.cited_text
                    cit["url"] = citation.url
                case "search_result_location":
                    cit["title"] = citation.title
                    cit["snippet"] = citation.cited_text
                    cit["url"] = citation.source
                    cit.setdefault("annotated_regions", [])
                    cit["annotated_regions"].append(  # type: ignore[attr-defined]
                        TextSpanRegion(
                            type="text_span",
                            start_index=citation.start_block_index,
                            end_index=citation.end_block_index,
                        )
                    )
                case _:
                    logger.debug(f"Unknown citation type encountered: {citation.type}")
            if cit.get("annotated_regions"):
                cit["annotated_regions_coordinate_space"] = "source"
            annotations.append(cit)
        return annotations or None

    def service_url(self) -> str:
        """Get the service URL for the chat client.

        Returns:
            The service URL for the chat client, or None if not set.
        """
        return str(self.anthropic_client.base_url)


class AnthropicClient(
    FunctionInvocationLayer[AnthropicOptionsT],
    ChatMiddlewareLayer[AnthropicOptionsT],
    ChatTelemetryLayer[AnthropicOptionsT],
    RawAnthropicClient[AnthropicOptionsT],
    Generic[AnthropicOptionsT],
):
    """Anthropic chat client with middleware, telemetry, and function invocation support."""

    def __init__(
        self,
        *,
        api_key: str | SecretString | None = None,
        model: str | None = None,
        base_url: str | None = None,
        anthropic_client: AnthropicAsyncClient | None = None,
        additional_beta_flags: list[str] | None = None,
        additional_properties: dict[str, Any] | None = None,
        middleware: Sequence[ChatAndFunctionMiddlewareTypes] | None = None,
        function_invocation_configuration: FunctionInvocationConfiguration | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize an Anthropic client.

        Keyword Args:
            api_key: The Anthropic API key to use for authentication.
            model: The model to use.
            base_url: Optional base URL for the Anthropic API endpoint. Useful for Foundry or
                other compatible deployments. Falls back to ``ANTHROPIC_BASE_URL`` env variable.
            anthropic_client: An existing Anthropic client to use. If not provided, one will be created.
                This can be used to further configure the client before passing it in.
                For instance if you need to set a different base_url for testing or private deployments.
            additional_beta_flags: Additional beta flags to enable on the client.
                The default flag is "mcp-client-2025-04-04".
            additional_properties: Additional properties stored on the client instance.
            middleware: Optional middleware to apply to the client.
            function_invocation_configuration: Optional function invocation configuration override.
            env_file_path: Path to environment file for loading settings.
            env_file_encoding: Encoding of the environment file.

        Examples:
            .. code-block:: python

                from agent_framework.anthropic import AnthropicClient

                # Using environment variables
                # Set ANTHROPIC_API_KEY=your_anthropic_api_key
                # ANTHROPIC_CHAT_MODEL=claude-sonnet-4-5-20250929

                # Or passing parameters directly
                client = AnthropicClient(
                    model="claude-sonnet-4-5-20250929",
                    api_key="your_anthropic_api_key",
                )

                # Or with a custom base URL (e.g. for Foundry-compatible endpoints)
                client = AnthropicClient(
                    model="claude-sonnet-4-5-20250929",
                    api_key="your_anthropic_api_key",
                    base_url="https://custom-anthropic-endpoint.com",
                )

                # Or loading from a .env file
                client = AnthropicClient(env_file_path="path/to/.env")

                # Or passing in an existing client
                from anthropic import AsyncAnthropic

                anthropic_client = AsyncAnthropic(
                    api_key="your_anthropic_api_key", base_url="https://custom-anthropic-endpoint.com"
                )
                client = AnthropicClient(
                    model="claude-sonnet-4-5-20250929",
                    anthropic_client=anthropic_client,
                )

                # Using custom ChatOptions with type safety:
                from typing import TypedDict
                from agent_framework.anthropic import AnthropicChatOptions


                class MyOptions(AnthropicChatOptions, total=False):
                    my_custom_option: str


                client: AnthropicClient[MyOptions] = AnthropicClient(model="claude-sonnet-4-5-20250929")
                response = await client.get_response("Hello", options={"my_custom_option": "value"})
        """
        super().__init__(
            api_key=api_key,
            model=model,
            base_url=base_url,
            anthropic_client=anthropic_client,
            additional_beta_flags=additional_beta_flags,
            additional_properties=additional_properties,
            middleware=middleware,
            function_invocation_configuration=function_invocation_configuration,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
