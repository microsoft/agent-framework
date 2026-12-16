# Copyright (c) Microsoft. All rights reserved.

"""Adapt Responses requests and AgentServer Responses settings for Foundry hosts."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from copy import deepcopy
from types import MappingProxyType
from typing import Any, Literal, cast

from agent_framework import ChatOptions, Message
from agent_framework_foundry_hosting._shared import (
    DEFAULT_ALLOWED_URI_SCHEMES,
    FoundryRequestScope,
    InvalidHostedRequest,
    _filter_input_uri_schemes,  # pyright: ignore[reportPrivateUsage]
    validate_sse_keep_alive_interval,
)
from azure.ai.agentserver.responses import ResponseContext, ResponsesServerOptions
from azure.ai.agentserver.responses.models import CreateResponse, Item

from . import RESPONSES_ALLOWED_REQUEST_FIELDS

logger = logging.getLogger(__name__)


def response_extra_fields(request: CreateResponse) -> list[str]:
    """Name caller-supplied Responses fields that the default agent parser does not consume."""
    return sorted(
        name for name, value in request.items() if value is not None and name not in RESPONSES_ALLOWED_REQUEST_FIELDS
    )


def build_response_server_options(
    *,
    max_history_items: int | None = None,
    sse_keep_alive_interval_seconds: int | None = None,
    shutdown_grace_period_seconds: int = 10,
    background_recovery: bool = False,
) -> ResponsesServerOptions:
    """Build supported SDK settings, leaving an omitted history limit at its SDK default."""
    validate_sse_keep_alive_interval(sse_keep_alive_interval_seconds)
    if isinstance(shutdown_grace_period_seconds, bool) or not isinstance(shutdown_grace_period_seconds, int):
        raise TypeError("shutdown_grace_period_seconds must be an integer.")
    if shutdown_grace_period_seconds <= 0:
        raise ValueError("shutdown_grace_period_seconds must be positive.")
    if not isinstance(background_recovery, bool):
        raise TypeError("background_recovery must be a boolean.")
    history_options: dict[str, Any] = {}
    if max_history_items is not None:
        if isinstance(max_history_items, bool) or not isinstance(max_history_items, int):
            raise TypeError("max_history_items must be an integer or None.")
        if max_history_items <= 0:
            raise ValueError("max_history_items must be positive when supplied.")
        history_options["default_fetch_history_count"] = max_history_items
    return ResponsesServerOptions(
        sse_keep_alive_interval_seconds=sse_keep_alive_interval_seconds,
        shutdown_grace_period_seconds=shutdown_grace_period_seconds,
        resilient_background=background_recovery,
        steerable_conversations=False,
        **history_options,
    )


def _responses_chat_options(request: CreateResponse) -> ChatOptions:
    """Translate common option names and preserve unconsumed caller settings."""
    host_fields = (RESPONSES_ALLOWED_REQUEST_FIELDS - {"model", "metadata"}) | {"messages", "stream_options"}
    options: dict[str, Any] = {
        key: value for key, value in request.items() if key not in host_fields and value is not None
    }
    for source, target in (
        ("max_output_tokens", "max_tokens"),
        ("parallel_tool_calls", "allow_multiple_tool_calls"),
    ):
        if source in options:
            if target in options and options[target] != options[source]:
                raise InvalidHostedRequest(f"{source} conflicts with {target}.")
            options[target] = options.pop(source)
    if (choice := request.get("tool_choice")) is not None:
        if isinstance(choice, str):
            options["tool_choice"] = choice
        elif choice["type"] == "function":
            options["tool_choice"] = {"mode": "required", "required_function_name": choice["name"]}
        elif choice["type"] == "allowed_tools":
            names: list[str] = []
            for selection in choice["tools"]:
                name = selection.get("name")
                if selection.get("type") != "function" or not isinstance(name, str):
                    raise InvalidHostedRequest(
                        "This tool_choice cannot be represented by ChatOptions; parse raw_request explicitly."
                    )
                names.append(name)
            options["tool_choice"] = {"mode": choice["mode"], "allowed_tools": names}
        else:
            raise InvalidHostedRequest(
                "This tool_choice cannot be represented by ChatOptions; parse raw_request explicitly."
            )
    if (text := request.get("text")) is not None and (response_format := text.get("format")) is not None:
        remaining_text = {key: value for key, value in text.items() if key != "format"}
        if remaining_text:
            options["text"] = remaining_text
        else:
            options.pop("text")
        if response_format["type"] == "json_schema":
            normalized_format: dict[str, Any] = {
                "type": "json_schema",
                "json_schema": {key: value for key, value in response_format.items() if key != "type"},
            }
        else:
            normalized_format = dict(response_format)
        if "response_format" in options and options["response_format"] != normalized_format:
            raise InvalidHostedRequest("text.format conflicts with response_format.")
        options["response_format"] = normalized_format
    return cast(ChatOptions, options)


class ResponsesRequest:
    """Expose generic inference options, the raw payload, trusted scope, and prepared input.

    Responses hosts pass this to ``parse_input`` and request-aware factories. ``client_headers`` holds the
    forwarded ``x-client-*`` headers and ``is_recovery`` reports a crash-recovered background response. The
    native workflow host skips ``parse_input`` on recovery, but its factory still receives the request.
    """

    def __init__(
        self,
        request: CreateResponse,
        context: ResponseContext,
        scope: FoundryRequestScope,
        *,
        input_items: Sequence[Item],
    ) -> None:
        self.raw_request: Mapping[str, Any] = MappingProxyType(deepcopy(dict(request)))
        self.scope = scope
        self.response_id = context.response_id
        self.conversation_id = context.conversation_id
        self.client_headers: Mapping[str, str] = MappingProxyType(dict(context.client_headers))
        self.is_recovery = context.is_recovery
        self._input_items = deepcopy(list(input_items))
        self._workflow_responses: Callable[[Collection[str] | None], dict[str, Any]] | None = None
        self._options: ChatOptions | None = None
        self._options_error: InvalidHostedRequest | None = None
        try:
            self._options = _responses_chat_options(cast(CreateResponse, deepcopy(dict(request))))
        except InvalidHostedRequest as exc:
            # Parsers that ignore options must still accept the request.
            self._options_error = exc

    @classmethod
    async def from_context(
        cls, request: CreateResponse, context: ResponseContext, scope: FoundryRequestScope
    ) -> ResponsesRequest:
        """Resolve this turn's item references before invoking a developer callback."""
        return cls(request, context, scope, input_items=await context.get_input_items())

    @property
    def options(self) -> ChatOptions:
        """Caller inference settings, normalized to ``ChatOptions`` and never applied automatically.

        Only host input, transport, storage, and continuation fields are excluded.
        Other caller settings, including model, instructions, tools, metadata, and
        provider-specific fields, are retained. Common option names are translated
        to ``ChatOptions`` names; provider-specific fields keep their original names.

        Do not blindly pass this dictionary to ``ParsedHostedAgentRequest.options``:
        callers could replace your model, instructions, tools, or provider settings.
        Explicitly select or validate the options your application permits.

        ``tool_choice`` is converted when it is ``"auto"``, ``"none"``, or
        ``"required"``, a named function choice, or an ``allowed_tools`` choice
        listing only named functions. Other forms cannot be represented by
        ``ChatOptions`` and accessing ``options`` raises ``InvalidHostedRequest``.
        If your agent's client supports one of those forms, read it from
        ``raw_request`` and pass it through using that client's API; otherwise,
        reject it with your parser's validation error. The raw request preserves
        the original value, so you do not need to reconstruct it.
        Options are prepared when the request is created. A normalization error is
        raised only on access, so parsers that ignore options still accept the request.
        Each access returns a new copy.
        """
        if self._options_error is not None:
            raise self._options_error
        return cast(ChatOptions, deepcopy(self._options))

    def get_input_items(self) -> list[Item]:
        """Read only this turn's input items, not earlier conversation history."""
        return list(self._input_items)

    def get_input_text(self) -> str:
        """Join this turn's input text, returning an empty string when it has none.

        Use ``get_input_messages`` when the parser needs richer input content.
        """
        texts: list[str] = []
        for item in self._input_items:
            if item["type"] == "message":
                content = item["content"]
                if isinstance(content, str):
                    texts.append(content)
                else:
                    texts.extend(part["text"] for part in content if part["type"] == "input_text")
        return "\n".join(texts)

    @staticmethod
    def _validate_filter(values: Collection[str] | None, name: str) -> frozenset[str] | None:
        if values is None:
            return None
        if isinstance(values, str) or not isinstance(values, Collection):
            raise TypeError(f"{name} must be a collection of strings or None.")
        if any(not isinstance(value, str) for value in values):
            raise TypeError(f"{name} must contain only strings.")
        return frozenset(values)

    def get_input_messages(
        self,
        *,
        allowed_roles: Collection[str] | None = None,
        allowed_content_types: Collection[str] | None = None,
        allowed_uri_schemes: Collection[str] | None = DEFAULT_ALLOWED_URI_SCHEMES,
        on_disallowed: Literal["raise", "warn"] = "raise",
    ) -> list[Message]:
        """Convert current input to messages, excluding native approval controls.

        Agent hosts validate and restore approval controls independently. Native
        workflow parsers should use ``get_workflow_responses`` for pending replies.

        ``allowed_roles`` and ``allowed_content_types`` filter converted messages and
        their content. Disallowed input raises ``InvalidHostedRequest`` by default.
        With ``on_disallowed="warn"``, it is removed and a warning reports only counts.
        ``allowed_uri_schemes`` defaults to ``https``, ``data``, and ``file``. Set an
        application-specific scheme collection to accept other attachment references;
        explicitly pass ``None`` to disable URI filtering for trusted callers.
        """
        if on_disallowed not in ("raise", "warn"):
            raise ValueError("on_disallowed must be 'raise' or 'warn'.")

        role_filter = self._validate_filter(allowed_roles, "allowed_roles")
        content_filter = self._validate_filter(allowed_content_types, "allowed_content_types")
        from ._responses_shared import _items_to_messages  # pyright: ignore[reportPrivateUsage]

        items, _ = _filter_input_uri_schemes(
            self.get_input_items(),
            allowed_uri_schemes,
            on_disallowed=on_disallowed,
        )
        messages = _items_to_messages([
            item for item in items if item["type"] not in ("mcp_approval_request", "mcp_approval_response")
        ])
        if role_filter is None and content_filter is None:
            return messages

        filtered_messages: list[Message] = []
        removed_messages = 0
        removed_content_items = 0
        for message in messages:
            if role_filter is not None and message.role not in role_filter:
                if on_disallowed == "raise":
                    raise InvalidHostedRequest("Input contains a message role that is not accepted.")
                removed_messages += 1
                continue

            if content_filter is not None:
                allowed_contents = [content for content in message.contents if content.type in content_filter]
                removed_count = len(message.contents) - len(allowed_contents)
                if removed_count:
                    if on_disallowed == "raise":
                        raise InvalidHostedRequest("Input contains content that is not accepted.")
                    removed_content_items += removed_count
                    if not allowed_contents:
                        continue
                    message = Message(
                        role=message.role,
                        contents=allowed_contents,
                        author_name=message.author_name,
                        message_id=message.message_id,
                        additional_properties=message.additional_properties,
                        raw_representation=message.raw_representation,
                    )
            filtered_messages.append(message)

        if removed_messages or removed_content_items:
            logger.warning(
                "Responses input filtering removed messages=%d, content_items=%d.",
                removed_messages,
                removed_content_items,
            )
        return filtered_messages

    def get_workflow_responses(
        self, *, allowed_uri_schemes: Collection[str] | None = DEFAULT_ALLOWED_URI_SCHEMES
    ) -> dict[str, Any]:
        """Decode replies against this turn's exact scoped workflow checkpoint.

        Use this explicitly in ``parse_input`` to resume a native workflow.
        Unknown, duplicate, stale, and incomplete reply batches are rejected before
        the host claims the workflow or executes any response handler. Typed attachment
        replies accept ``https``, ``data``, and ``file`` schemes by default; pass an
        application-specific collection to change that policy, or ``None`` to disable
        URI filtering for trusted callers.
        """
        if self._workflow_responses is None:
            raise RuntimeError("Workflow replies require a native workflow host and a pending stored checkpoint.")
        return self._workflow_responses(allowed_uri_schemes)

    def _set_workflow_responses(self, loader: Callable[[Collection[str] | None], dict[str, Any]]) -> None:
        self._workflow_responses = loader
