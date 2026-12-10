# Copyright (c) Microsoft. All rights reserved.

"""Host session-owned agents through the Invocations protocol."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from contextvars import Token
from copy import copy
from typing import Any, Literal, cast

from agent_framework import (
    AgentSession,
    Content,
    Message,
    RawAgent,
    ResponseStream,
    SessionStore,
    SupportsAgentRun,
    normalize_messages,
)
from agent_framework._telemetry import mark_feature_used
from agent_framework._tools import _load_pending_approval_requests  # pyright: ignore[reportPrivateUsage]
from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    get_request_context,
    reset_request_context,
    set_request_context,
)
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from typing_extensions import Sentinel

from ._approvals import (
    _ApprovalOutputError,  # pyright: ignore[reportPrivateUsage]
    bind_approval_replies,
    issue_approval_requests,
    prune_approval_aliases,
    unanswered_approval_requests,
)
from ._feature_usage import FeatureIndex
from ._invocations_shared import (
    INVALID_JSON_MESSAGE,
    PREPARATION_FAILED_MESSAGE,
    _AgentOutputError,  # pyright: ignore[reportPrivateUsage]
    _invocation_failure,  # pyright: ignore[reportPrivateUsage]
    _InvocationStreamingResponse,  # pyright: ignore[reportPrivateUsage]
    _PreparationError,  # pyright: ignore[reportPrivateUsage]
    _sse,  # pyright: ignore[reportPrivateUsage]
    _workflow_output,  # pyright: ignore[reportPrivateUsage]
    _WorkflowOutputError,  # pyright: ignore[reportPrivateUsage]
    invocation_error_event,
    invocation_error_response,
    invocation_partition_key,
    invocation_request_scope,
    log_invocation_failure,
    log_preparation_failure,
    preparation_failure,
    session_locked_response,
)
from ._request_fields import INVOCATIONS_ALLOWED_REQUEST_FIELDS
from ._shared import (
    AgentSessionStoreProvider,
    AgentSource,
    ExtraFieldsPolicy,
    FoundryRequestScope,
    InvalidHostedRequest,
    ParsedHostedAgentRequest,
    StoreProvider,
    _FactoryFailure,  # pyright: ignore[reportPrivateUsage]
    _InvalidContinuationError,  # pyright: ignore[reportPrivateUsage]
    _InvalidTurnError,  # pyright: ignore[reportPrivateUsage]
    _ParserContractError,  # pyright: ignore[reportPrivateUsage]
    _RunningTurns,  # pyright: ignore[reportPrivateUsage]
    _ShutdownChain,  # pyright: ignore[reportPrivateUsage]
    apply_extra_fields_policy,
    invocations_shutdown_kwargs,
    is_agent,
    parse_agent_turn,
    resolve_agent,
    validate_agent_source,
    validate_extra_fields_policy,
    validate_sse_keep_alive_interval,
)
from ._toolbox import (
    ConsentError,
    _is_allowed_oauth_consent_link,  # pyright: ignore[reportPrivateUsage]
    _normalize_allowed_oauth_consent_origins,  # pyright: ignore[reportPrivateUsage]
    consent_url_from_error,
)

logger = logging.getLogger(__name__)

_NO_TEXT_RUN = Sentinel("_NO_TEXT_RUN")
# The host's default provider shares the `agent_sessions` store with the Responses agent host, whose keys
# are response and conversation IDs. This prefix keeps the two protocols' keys apart in that store.
_DEFAULT_STORE_KEY_PREFIX = "invocations/"
_CALLER_RUN_TOOL_WITHOUT_PARSER_MESSAGE = (
    "The agent asked the caller to run a tool, but this host accepts a tool result from the caller only "
    "with parse_input. Supply parse_input to InvocationsHostServer to host tools that the caller runs."
)


class _TurnRequests:
    """The requests of one turn that the caller must act on, in the order in which the agent made them.

    These are approval requests, OAuth consent requests, and calls of tools that the caller runs.
    """

    def __init__(self) -> None:
        self._requests: list[Content] = []

    def add(self, contents: Iterable[Content]) -> None:
        for content in contents:
            if content.type.endswith("_result") and content.call_id is not None:
                # The agent ran this call itself after all, so it is not a request for the caller.
                self._requests = [
                    request
                    for request in self._requests
                    if request.type in ("function_approval_request", "oauth_consent_request")
                    or request.call_id != content.call_id
                ]
            elif content.user_input_request and not any(
                content.type == "oauth_consent_request" and request.consent_link == content.consent_link
                for request in self._requests
            ):
                self._requests.append(content)

    def contents(self) -> list[Content]:
        return list(self._requests)


def _model_output_kind(content: Content) -> object:
    core_properties = content.additional_properties.get("core")
    if isinstance(core_properties, Mapping):
        return cast(Mapping[str, Any], core_properties).get("model_output_kind")
    return None


def _text_content_runs(contents: Sequence[Content]) -> list[tuple[object, list[Content] | None]]:
    runs: list[tuple[object, list[Content] | None]] = []
    active_kind: object = _NO_TEXT_RUN
    active_run: list[Content] | None = None
    for content in contents:
        if content.type == "usage":
            continue
        if content.type != "text":
            active_kind = _NO_TEXT_RUN
            active_run = None
            runs.append((_NO_TEXT_RUN, None))
            continue

        output_kind = _model_output_kind(content)
        if active_run is None or output_kind != active_kind:
            active_kind = output_kind
            active_run = []
            runs.append((output_kind, active_run))
        active_run.append(content)
    return runs


def _normalize_text_run(contents: Sequence[Content]) -> str:
    parts: list[str] = []
    for content in contents:
        if content.merge_mode == "replace":
            parts[:] = [content.text or ""]
        elif content.text is not None:
            parts.append(content.text)
    return "".join(parts)


def _normalize_text_snapshot(contents: Sequence[Content]) -> tuple[str, str | None, object]:
    snapshot_parts: list[str] = []
    active_run: str | None = None
    active_kind: object = _NO_TEXT_RUN
    for output_kind, run in _text_content_runs(contents):
        if run is None:
            active_run = None
            active_kind = _NO_TEXT_RUN
            continue
        active_run = _normalize_text_run(run)
        active_kind = output_kind
        snapshot_parts.append(active_run)
    return "".join(snapshot_parts), active_run, active_kind


def _validate_invocations_agent_defaults(agent: SupportsAgentRun) -> None:
    if not isinstance(agent, RawAgent):
        return
    if agent.default_options.get("background") is True:
        raise ValueError(
            "Invocations agent hosting does not support background execution; "
            "remove `background=True` from the agent's default_options."
        )


def _default_message(value: object) -> str | Message | Content:
    """Convert one default-parser message; every rejection is the caller's and carries the host's text."""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        item = cast(Mapping[str, Any], value)
        if "role" in item:
            if item.get("role") != "user":
                raise InvalidHostedRequest("Default messages must have the user role; use parse_input for other roles.")
            if "content" in item:
                raise InvalidHostedRequest(
                    "Use 'contents' for serialized messages, or supply parse_input for other shapes."
                )
            try:
                message = Message.from_dict(dict(item))
            except Exception as exc:
                # The deserializer's text describes framework internals, not the caller's mistake.
                raise InvalidHostedRequest("messages contains an invalid serialized message.") from exc
            if any(content.type != "text" or not isinstance(content.text, str) for content in message.contents):
                raise InvalidHostedRequest("Default messages support text only; use parse_input for other content.")
            return Message("user", [cast(str, content.text) for content in message.contents])
        if "type" in item:
            if item.get("type") != "text":
                raise InvalidHostedRequest("Default messages support text only; use parse_input for other content.")
            try:
                content = Content.from_dict(dict(item))
            except Exception as exc:
                raise InvalidHostedRequest("messages contains an invalid serialized content object.") from exc
            if not isinstance(content.text, str):
                raise InvalidHostedRequest("Default text content must contain a string.")
            return Content.from_text(content.text)
    raise InvalidHostedRequest("messages must be a string, a message or content object, or a list of them.")


def _default_approval_replies(value: object) -> list[Message]:
    """Convert the default body's ``responses`` object into approval replies; the host binds them to the session."""
    if not isinstance(value, Mapping) or not value:
        raise InvalidHostedRequest("responses must be a non-empty object keyed by pending request IDs.")
    replies: list[Content] = []
    for request_id, raw_decision in cast(Mapping[object, object], value).items():
        if not isinstance(request_id, str) or not request_id:
            raise InvalidHostedRequest("Each response needs a non-empty request ID.")
        decision: Mapping[object, object] = (
            cast(Mapping[object, object], raw_decision) if isinstance(raw_decision, Mapping) else {}
        )
        approved = decision.get("approved")
        if set(decision) != {"approved"} or not isinstance(approved, bool):
            raise InvalidHostedRequest("Each response must contain exactly one boolean approved field.")
        replies.append(Content("function_approval_response", id=request_id, approved=approved))
    return [Message("user", replies)]


def _default_messages(value: object) -> str | list[str | Message | Content]:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        items = cast(list[object], value)
        if not items:
            raise InvalidHostedRequest("messages must not be empty.")
        return [_default_message(item) for item in items]
    return [_default_message(value)]


class InvocationsHostServer(InvocationAgentServerHost):
    """Host an agent with application-defined Invocations turns."""

    _shutdown_chain: _ShutdownChain | None = None
    _sdk_shutdown_handler: Callable[[], Awaitable[None]] | None = None

    def __init__(
        self,
        agent: AgentSource[Request],
        *,
        openapi_spec: dict[str, Any] | None = None,
        agent_session_store_provider: StoreProvider[SessionStore] | None = None,
        allowed_oauth_consent_origins: Sequence[str] | None = None,
        parse_input: Callable[[Request], ParsedHostedAgentRequest[Any] | Awaitable[ParsedHostedAgentRequest[Any]]]
        | None = None,
        extra_fields: ExtraFieldsPolicy = "warn",
        sse_keep_alive_interval_seconds: int | None = None,
        shutdown_grace_period_seconds: int | None = None,
        on_shutdown: Callable[[], Awaitable[None] | None] | None = None,
        log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None,
        agent_server_kwargs: Mapping[str, Any] | None = None,
    ) -> None:
        """Create an agent host with session-backed application turns.

        Args:
            agent: Agent instance or sync/async factory called once per request. A factory receives the
                Starlette `Request`: by keyword when it has a parameter named `request`, otherwise as its
                first positional parameter. Other parameters must have defaults. The factory may ignore the request.
                Factories run after request parsing. Use a factory when mutable state
                is not session-scoped. The host enters and closes factory-owned
                context-managed agents; injected instances remain application-owned. `WorkflowAgent` is
                rejected; use `InvocationsWorkflowHostServer` with a native workflow factory instead.

        Keyword Args:
            openapi_spec: Application OpenAPI specification forwarded to AgentServer.
            agent_session_store_provider: Conversation session storage. Defaults to an
                `AgentSessionStoreProvider` with the `agent_sessions` store: Foundry storage when hosted and
                file-backed storage locally. With this default the host prefixes its storage keys with
                `invocations/`, because `ResponsesHostServer` uses the same store name. A supplied provider
                keeps unprefixed keys. Default stores expire 30 days after the last write.
            allowed_oauth_consent_origins: HTTPS origins allowed for OAuth consent links in the requests
                that the host sends to the caller. Omission allows only the known Foundry consent origins in
                `DEFAULT_OAUTH_CONSENT_ORIGINS`; a provided sequence replaces them, and an empty sequence
                rejects all origins. Entries are origins such as `"https://auth.example.com"`, or
                `"https://*.example.com"` for any subdomain. A consent request with another link fails the turn.
            parse_input: Sync or async parser receiving the Starlette `Request` and returning a
                `ParsedHostedAgentRequest`. Without a parser, accept a JSON object with either `messages`
                (a string, a serialized Microsoft Agent Framework
                user message or text content object, or a list of them) or `responses` (an object that maps
                each pending approval request ID to `{"approved": true}` or `{"approved": false}`), and
                optional boolean `stream` and `background` (which must be false). A custom parser returns
                approval replies as `function_approval_response` content whose `id` is the request ID; the
                host reads only that ID and the decision. Run options
                are never read from the request by default; return them in `ParsedHostedAgentRequest.options` from a
                custom parser; they override the agent's `default_options` key by key. The parser runs before
                the agent for each request. `InvalidHostedRequest` returns HTTP 400 with its message; other
                parser exceptions return HTTP 500 with a generic message. Background execution is not
                supported by the Invocations protocol: `ParsedHostedAgentRequest.background=True` is rejected,
                and `background=True` in the returned options fails the request before the agent runs.
            extra_fields: Policy for request fields the default parser does not consume: `"warn"` logs and
                ignores them, `"ignore"` drops them silently, and `"error"` rejects the request with 400.
                It has no effect when `parse_input` is supplied.
            sse_keep_alive_interval_seconds: Positive streaming heartbeat interval in seconds.
                `None` inherits `SSE_KEEPALIVE_INTERVAL` or the installed AgentServer SDK default.
                Set `SSE_KEEPALIVE_INTERVAL=0` to disable heartbeats.
                Zero and negative explicit values are invalid. This is not a request or inference timeout.
            shutdown_grace_period_seconds: Positive shutdown wait in seconds, passed to the AgentServer SDK
                as `graceful_shutdown_timeout`. It limits the shutdown handlers and the server's drain of
                open connections. `None` keeps the SDK default or
                `AGENTSERVER_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS`. Not a request timeout.
            on_shutdown: Optional sync or async callable run during graceful shutdown, before hosting
                closes its default session store provider. Handlers registered later with
                `shutdown_handler` run after it. A failing handler is logged and does not prevent later
                handlers or host cleanup.
            log_level: Logging level forwarded unchanged to AgentServer. `None` preserves the SDK default.
            agent_server_kwargs: Caller-owned settings expanded into the AgentServer SDK constructor.
                Hosting does not validate their contents or mutate the mapping. SDK errors propagate.

        Raises:
            TypeError: If the agent source, parser, shutdown hook, heartbeat type, or shutdown wait type
                is invalid.
            ValueError: If the heartbeat interval or shutdown wait is nonpositive, the extra-fields
                policy is invalid, or a consent origin is invalid.
        """
        validate_agent_source(agent)
        if is_agent(agent):
            _validate_invocations_agent_defaults(agent)
        if parse_input is not None and not callable(parse_input):
            raise TypeError("parse_input must be a callable.")
        validate_sse_keep_alive_interval(sse_keep_alive_interval_seconds)
        shutdown_kwargs = invocations_shutdown_kwargs(shutdown_grace_period_seconds, on_shutdown)
        extra_fields = validate_extra_fields_policy(extra_fields)
        allowed_origins = _normalize_allowed_oauth_consent_origins(allowed_oauth_consent_origins)
        super().__init__(
            openapi_spec=openapi_spec,
            log_level=log_level,
            **shutdown_kwargs,
            **({} if agent_server_kwargs is None else agent_server_kwargs),
        )
        if sse_keep_alive_interval_seconds is not None:
            self.config.sse_keepalive_interval = sse_keep_alive_interval_seconds
        self._agent_source = agent
        self._owns_request_agent = not is_agent(agent)
        self._parse_input = parse_input
        self._extra_fields: ExtraFieldsPolicy = extra_fields
        self._allowed_oauth_consent_origins = allowed_origins
        self._agent_session_store_provider = (
            AgentSessionStoreProvider() if agent_session_store_provider is None else agent_session_store_provider
        )
        self._owned_agent_session_store_provider = (
            self._agent_session_store_provider if agent_session_store_provider is None else None
        )
        self._running_turns = _RunningTurns()
        self._shutdown_chain = _ShutdownChain(
            sdk_handler=self._sdk_shutdown_handler,
            on_shutdown=on_shutdown,
            cleanup=self._close_session_store_provider,
        )
        super().shutdown_handler(self._shutdown_chain.run)
        self.invoke_handler(self._handle_invoke)
        mark_feature_used(FeatureIndex.FOUNDRY_HOSTING)

    def shutdown_handler(self, fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Add a graceful shutdown handler without replacing hosting cleanup."""
        if self._shutdown_chain is None:
            self._sdk_shutdown_handler = fn
            return super().shutdown_handler(fn)
        self._shutdown_chain.add(fn)
        return fn

    async def _close_session_store_provider(self) -> None:
        provider = self._owned_agent_session_store_provider
        if isinstance(provider, AgentSessionStoreProvider):
            await provider.aclose()

    @asynccontextmanager
    async def _request_agent(self, request: Request) -> AsyncGenerator[SupportsAgentRun]:
        try:
            agent = await resolve_agent(self._agent_source, request)
        except InvalidHostedRequest:
            raise
        except Exception as exc:
            raise _FactoryFailure("The agent factory failed.") from exc
        try:
            _validate_invocations_agent_defaults(agent)
        except ValueError as exc:
            # The host's own text names the setting to change; the Responses agent host reports it too.
            raise _PreparationError(str(exc), public=True) from None
        async with AsyncExitStack() as resources:
            if self._owns_request_agent and isinstance(agent, AbstractAsyncContextManager):
                await resources.enter_async_context(agent)
            yield agent

    @asynccontextmanager
    async def _consent_pause(self, frames: list[dict[str, Any]]) -> AsyncGenerator[None]:
        """Turn a Foundry consent error from entering or running the agent into consent frames for the caller."""
        try:
            yield
        except Exception as exc:
            consent_frames = self._consent_frames(exc)
            if consent_frames is None:
                raise
            # The agent did not finish, so requests that it collected before the error are not sent.
            frames[:] = consent_frames

    @asynccontextmanager
    async def _request_session(
        self,
        partition_key: str | tuple[str, str],
        context: FoundryAgentRequestContext,
        *,
        hosted_scope: FoundryRequestScope | None = None,
    ) -> AsyncGenerator[AgentSession]:
        session_id = (
            json.dumps(partition_key, separators=(",", ":")) if isinstance(partition_key, tuple) else partition_key
        )
        # A provider that the developer supplies keeps its keys, so its existing sessions stay readable.
        storage_key = (
            f"{_DEFAULT_STORE_KEY_PREFIX}{session_id}"
            if self._owned_agent_session_store_provider is not None
            else session_id
        )
        try:
            provider = self._agent_session_store_provider
            if (
                hosted_scope is not None
                and not self.config.session_id
                and isinstance(provider, AgentSessionStoreProvider)
            ):
                # Without a configured platform session ID, `get_store` cannot derive the sandbox. Only
                # this host holds the scope that it verified against the routed query.
                session_store = provider.get_store_for_scope(scope=hosted_scope, platform_context=context)
            else:
                session_store = provider.get_store(config=self.config, platform_context=context)
            session = await session_store.get(storage_key)
            if session is None:
                session = AgentSession(session_id=session_id)
        except Exception:
            log_invocation_failure(logger, "Failed to load invocation session")
            raise
        try:
            yield session
        except (_InvalidTurnError, _InvalidContinuationError):
            # The host rejected the turn before the agent ran. A rejected turn changes nothing.
            raise
        except _AgentOutputError:
            # The host cannot send what the agent asks of the caller. A session that recorded that pause
            # would wait for an answer that no caller can give, so the turn is not recorded.
            raise
        except BaseException as failure:
            try:
                await session_store.set(storage_key, session)
            except Exception as exc:
                log_invocation_failure(logger, "Failed to persist invocation session")
                if isinstance(failure, Exception):
                    raise RuntimeError(
                        f"Invocation failed: {str(failure) or type(failure).__name__}; "
                        f"session persistence also failed: {str(exc) or type(exc).__name__}"
                    ) from exc
            raise
        else:
            try:
                await session_store.set(storage_key, session)
            except Exception:
                log_invocation_failure(logger, "Failed to persist invocation session")
                raise

    async def _parse_turn(self, request: Request) -> ParsedHostedAgentRequest[Any]:
        if self._parse_input is not None:
            turn = await parse_agent_turn(self._parse_input, request)
        else:
            try:
                payload = await request.json()
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise InvalidHostedRequest(INVALID_JSON_MESSAGE) from exc
            if not isinstance(payload, dict):
                raise InvalidHostedRequest("The invocation must be a JSON object.")
            body = cast(Mapping[str, Any], payload)
            if "messages" in body and "responses" in body:
                raise InvalidHostedRequest("Send messages or responses, not both.")
            if "messages" not in body and "responses" not in body:
                raise InvalidHostedRequest("messages is required.")
            stream = body.get("stream", False)
            background = body.get("background", False)
            if not isinstance(stream, bool):
                raise InvalidHostedRequest("stream must be a boolean.")
            if not isinstance(background, bool):
                raise InvalidHostedRequest("background must be a boolean.")
            try:
                apply_extra_fields_policy(
                    self._extra_fields,
                    (key for key in body if key not in INVOCATIONS_ALLOWED_REQUEST_FIELDS),
                    protocol="Invocations",
                )
            except ValueError as exc:
                raise InvalidHostedRequest(str(exc)) from None
            messages = (
                _default_approval_replies(body["responses"])
                if "responses" in body
                else _default_messages(body["messages"])
            )
            turn = ParsedHostedAgentRequest(messages=messages, options={}, stream=stream, background=background)
        if turn.background:
            raise InvalidHostedRequest("Invocations agent hosting does not support background execution.")
        if turn.options.get("background"):
            # A forwarded provider-background option starts a job that this host never polls.
            raise _ParserContractError(
                "Provider background cannot be enabled: Invocations agent hosting does not support background "
                "execution; remove `background=True` from the parse_input options."
            )
        return turn

    @staticmethod
    def _agent_kwargs(options: dict[str, Any]) -> dict[str, Any]:
        if not options:
            return {}
        return {"options": options}

    @staticmethod
    def _bind_turn_input(messages: Any, session: AgentSession) -> Any:
        """Check the turn's approval replies and tool results against the session's pending approvals.

        Approvals are host authority with either parser: the caller sends the decision, and the host takes
        the call from the session. The check runs before the agent, and a turn that it rejects changes nothing.
        """
        if isinstance(messages, str):
            return messages
        normalized = normalize_messages(messages)
        contents = [content for message in normalized for content in message.contents]
        result_call_ids = {
            content.call_id for content in contents if content.call_id is not None and content.type.endswith("_result")
        }
        if result_call_ids and any(
            pending.function_call is not None and pending.function_call.call_id in result_call_ids
            for pending in _load_pending_approval_requests(session).values()
        ):
            raise _InvalidContinuationError(
                "A tool call that waits for approval cannot be answered with a tool result."
            )
        replies = [content for content in contents if content.type == "function_approval_response"]
        if not replies:
            return messages
        # A batch can hold the result of a tool that the caller runs beside the decisions. Anything else is new input.
        if any(
            content.type != "function_approval_response"
            and not (content.call_id is not None and content.type.endswith("_result"))
            for content in contents
        ):
            raise _InvalidContinuationError("Pending approval replies cannot be mixed with new input.")
        decisions = iter(bind_approval_replies(session, replies))
        bound: list[Message] = []
        for message in normalized:
            rebuilt = copy(message)
            rebuilt.contents = [
                next(decisions) if content.type == "function_approval_response" else content
                for content in message.contents
            ]
            bound.append(rebuilt)
        return bound

    def _request_frames(self, requests: Sequence[Content], session: AgentSession | None) -> list[dict[str, Any]]:
        """Build the ``request_info`` frames for what the agent asks of the caller.

        An approval request gets a new request ID, which the session records. Call this before the session
        is saved, and send the frames after the save.

        Raises:
            _AgentOutputError: If a request cannot be sent to the caller.
        """
        approvals = [content for content in requests if content.type == "function_approval_request"]
        if session is not None:
            prune_approval_aliases(session)
        try:
            issued = iter(issue_approval_requests(session, approvals) if approvals and session is not None else ())
        except _ApprovalOutputError as exc:
            raise _AgentOutputError(str(exc)) from None
        frames: list[dict[str, Any]] = []
        if session is not None and not approvals:
            # The turn left earlier approvals pending, for example after a reply to only a part of a batch.
            # The caller gets them again, with the IDs that it already holds.
            frames.extend(
                {"type": "request_info", "request_id": approval.id, "data": approval}
                for approval in unanswered_approval_requests(session)
            )
        for content in requests:
            if content.type == "function_approval_request":
                approval = next(issued, None)
                if approval is None:
                    raise _AgentOutputError("An approval request needs a stored agent session.")
                frames.append({"type": "request_info", "request_id": approval.id, "data": approval})
            elif content.type == "oauth_consent_request":
                if not _is_allowed_oauth_consent_link(content.consent_link, self._allowed_oauth_consent_origins):
                    raise _AgentOutputError(
                        "OAuth consent request content must include an allowed safe HTTPS consent link."
                    )
                # Consent takes no reply: the user completes it in the browser, then the caller sends a new turn.
                frames.append({"type": "request_info", "data": content})
            elif self._parse_input is None:
                raise _AgentOutputError(_CALLER_RUN_TOOL_WITHOUT_PARSER_MESSAGE)
            else:
                frames.append({"type": "request_info", "request_id": content.call_id, "data": content})
        try:
            return [cast(dict[str, Any], _workflow_output(frame)) for frame in frames]
        except _WorkflowOutputError as exc:
            raise _AgentOutputError("A request of the agent for the caller is not JSON-serializable.") from exc

    def _consent_frames(self, exc: BaseException) -> list[dict[str, Any]] | None:
        """Turn a Foundry consent error from the agent or its tools into request frames; ``None`` for other errors."""
        requirements: list[ConsentError] | None = consent_url_from_error(exc)
        if not requirements:
            return None
        requests = _TurnRequests()
        requests.add(
            Content.from_oauth_consent_request(
                requirement.consent_url, additional_properties={"openai": {"server_label": requirement.name}}
            )
            for requirement in requirements
        )
        return self._request_frames(requests.contents(), None)

    @staticmethod
    async def _close_interrupted_stream(stream: object) -> None:
        if isinstance(stream, ResponseStream):
            close = getattr(cast(object, stream), "close", None)
            if close is None:
                logger.warning("The installed core cannot close an interrupted agent stream.")
                return
        else:
            close = getattr(stream, "aclose", None)
        if close is not None:
            await close()

    async def _handle_invoke(self, request: Request) -> Response:
        """Invoke the configured agent with a trusted request."""
        context = get_request_context()
        try:
            hosted_scope = invocation_request_scope(self.config, request, context)
            partition_key = invocation_partition_key(self.config, context=context, scope=hosted_scope)
        except RuntimeError as exc:
            logger.error("Failed to resolve Invocations session: %s", exc)
            return invocation_error_response(str(exc), 500, "request_preparation_failed")

        try:
            turn = await self._parse_turn(request)
            options = dict(turn.options)
        except Exception as exc:
            message, status, code = preparation_failure(exc, turn_code="invalid_agent_turn") or (
                PREPARATION_FAILED_MESSAGE,
                500,
                "request_preparation_failed",
            )
            log_preparation_failure(logger, exc, status)
            return invocation_error_response(message, status, code)

        slot = self._running_turns.start(partition_key)
        if slot is None:
            return session_locked_response()

        if turn.stream:

            async def stream_response() -> AsyncGenerator[str]:
                token: Token[FoundryAgentRequestContext] | None = set_request_context(context)
                requests = _TurnRequests()
                frames: list[dict[str, Any]] = []
                try:
                    # The session is free again before ``done`` or ``error`` reaches the caller.
                    async with slot, self._consent_pause(frames), self._request_agent(request) as agent:
                        run_kwargs = self._agent_kwargs(options)
                        async with self._request_session(partition_key, context, hosted_scope=hosted_scope) as session:
                            messages = self._bind_turn_input(turn.messages, session)
                            stream = agent.run(messages, session=session, stream=True, **run_kwargs)
                            completed = False
                            message_text: list[str] = []
                            text_run: list[str] = []
                            text_run_kind: object = _NO_TEXT_RUN
                            message_started = False
                            message_id: str | None = None
                            author_name: str | None = None
                            role = "assistant"
                            try:
                                async for update in stream:
                                    requests.add(update.contents)
                                    new_message = (
                                        not message_started
                                        or (update.message_id and message_id and update.message_id != message_id)
                                        or (update.author_name and author_name and update.author_name != author_name)
                                        or (update.role and update.role != role)
                                    )
                                    if new_message:
                                        message_text.clear()
                                        text_run.clear()
                                        text_run_kind = _NO_TEXT_RUN
                                        message_id = None
                                        author_name = None
                                        role = "assistant"
                                    message_started = True
                                    if update.message_id:
                                        message_id = update.message_id
                                    if update.author_name is not None:
                                        author_name = update.author_name
                                    if update.role is not None:
                                        role = update.role

                                    if update.merge_mode == "replace":
                                        snapshot, snapshot_run, snapshot_run_kind = _normalize_text_snapshot(
                                            update.contents
                                        )
                                        previous = "".join(message_text)
                                        if not snapshot.startswith(previous):
                                            raise RuntimeError(
                                                "Cannot project a divergent replacement text snapshot "
                                                "onto an append-only Invocations stream."
                                            )
                                        delta = snapshot[len(previous) :]
                                        message_text[:] = [snapshot]
                                        if snapshot_run is None:
                                            text_run.clear()
                                            text_run_kind = _NO_TEXT_RUN
                                        else:
                                            text_run[:] = snapshot_run
                                            text_run_kind = snapshot_run_kind
                                    else:
                                        delta_parts: list[str] = []
                                        for output_kind, run in _text_content_runs(update.contents):
                                            if run is None:
                                                text_run.clear()
                                                text_run_kind = _NO_TEXT_RUN
                                                continue
                                            if text_run_kind is _NO_TEXT_RUN or output_kind != text_run_kind:
                                                text_run.clear()
                                                text_run_kind = output_kind
                                            if any(content.merge_mode == "replace" for content in run):
                                                text = _normalize_text_run(run)
                                                previous = "".join(text_run)
                                                if not text.startswith(previous):
                                                    raise RuntimeError(
                                                        "Cannot project a divergent replacement text snapshot "
                                                        "onto an append-only Invocations stream."
                                                    )
                                                delta = text[len(previous) :]
                                                text_run[:] = [text]
                                                if delta:
                                                    delta_parts.append(delta)
                                                    message_text.append(delta)
                                            else:
                                                for content in run:
                                                    if content.text is None:
                                                        continue
                                                    delta_parts.append(content.text)
                                                    message_text.append(content.text)
                                                    text_run.append(content.text)
                                        delta = "".join(delta_parts)
                                    if not delta:
                                        continue
                                    frame = _sse("delta", {"text": delta})
                                    # The SDK may close a suspended generator from another task.
                                    reset_request_context(token)
                                    token = None
                                    yield frame
                                    token = set_request_context(context)
                                if isinstance(stream, ResponseStream):
                                    await stream.get_final_response()
                                completed = True
                            finally:
                                if not completed:
                                    if token is None:
                                        token = set_request_context(context)
                                    try:
                                        await self._close_interrupted_stream(stream)
                                    except Exception:
                                        log_invocation_failure(
                                            logger, "Failed to close interrupted Invocations agent stream"
                                        )
                            frames.extend(self._request_frames(requests.contents(), session))
                    session_id = partition_key[0] if isinstance(partition_key, tuple) else partition_key
                    if token is not None:
                        reset_request_context(token)
                        token = None
                    # The session is saved, so each request ID refers to durable state.
                    for frame in frames:
                        yield _sse("request_info", frame)
                    yield _sse("done", {"session_id": session_id})
                except Exception as exc:
                    log_invocation_failure(logger, "Invocations agent stream failed")
                    message, status, code = _invocation_failure(exc)
                    if token is not None:
                        reset_request_context(token)
                        token = None
                    yield invocation_error_event(message, status, code)
                finally:
                    slot.release()
                    if token is not None:
                        reset_request_context(token)

            return _InvocationStreamingResponse(stream_response(), on_close=slot.release)

        try:
            requests = _TurnRequests()
            frames: list[dict[str, Any]] = []
            text = ""
            async with slot, self._consent_pause(frames), self._request_agent(request) as agent:
                run_kwargs = self._agent_kwargs(options)
                async with self._request_session(partition_key, context, hosted_scope=hosted_scope) as session:
                    messages = self._bind_turn_input(turn.messages, session)
                    response = await agent.run(messages, session=session, **run_kwargs)
                    for message in response.messages:
                        requests.add(message.contents)
                    frames.extend(self._request_frames(requests.contents(), session))
                    text = response.text
            # ``requests`` is present only when the agent paused, so a turn without a pause keeps its body.
            return JSONResponse({"response": text, "requests": frames} if frames else {"response": text})
        except Exception as exc:
            log_invocation_failure(logger, "Invocations agent request failed")
            message, status, code = _invocation_failure(exc)
            return invocation_error_response(message, status, code)
