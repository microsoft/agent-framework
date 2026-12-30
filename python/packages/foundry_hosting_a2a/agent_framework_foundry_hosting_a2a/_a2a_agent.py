# Copyright (c) Microsoft. All rights reserved.

"""Host session-owned agents through the A2A protocol on Foundry Hosted Agents."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, suppress
from typing import Any, Final, Literal, cast

from a2a.helpers import new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import AgentCard, Part, TaskState
from a2a.types import Message as A2AMessage
from a2a.utils.errors import A2AError, InternalError, InvalidParamsError, InvalidRequestError
from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    Content,
    Message,
    ResponseStream,
    SessionStore,
    SupportsAgentRun,
    normalize_messages,
)
from agent_framework._types import _parse_data_uri  # pyright: ignore[reportPrivateUsage]
from agent_framework.exceptions import ContentError
from agent_framework_foundry_hosting._agents_shared import (
    AgentSessionStoreProvider,
    AgentSource,
    _ApprovalOutputError,  # pyright: ignore[reportPrivateUsage]
    bind_approval_replies,
    is_agent,
    issue_approval_requests,
    prune_approval_aliases,
    resolve_agent,
    unanswered_approval_requests,
    validate_agent_source,
)
from agent_framework_foundry_hosting._consent import (
    consent_url_from_error,
    is_allowed_oauth_consent_link,
    normalize_allowed_oauth_consent_origins,
)
from agent_framework_foundry_hosting._shared import (
    DEFAULT_ALLOWED_URI_SCHEMES,
    FoundryRequestScope,
    InvalidHostedRequest,
    StoreProvider,
    _is_allowed_attachment_uri,  # pyright: ignore[reportPrivateUsage]
    _RunningTurns,  # pyright: ignore[reportPrivateUsage]
    _validate_uri_scheme_filter,  # pyright: ignore[reportPrivateUsage]
)
from agent_framework_hosting_a2a import a2a_from_run, a2a_to_run
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext, get_request_context
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Value

from ._a2a_shared import (
    CONTEXT_BUSY_MESSAGE,
    FAILURE_MESSAGE,
    INTERRUPTED_STATES,
    _FoundryA2AHost,  # pyright: ignore[reportPrivateUsage]
    _RunningExecutions,  # pyright: ignore[reportPrivateUsage]
    context_key,
    log_a2a_failure,
    reemit_interrupted_status,
    task_owner,
    validate_agent_card,
)

# The default provider shares the `agent_sessions` store with the other Foundry agent hosts.
_DEFAULT_STORE_KEY_PREFIX: Final[str] = "a2a/"
_DEFAULT_A2A_URI_SCHEMES: Final[frozenset[str]] = DEFAULT_ALLOWED_URI_SCHEMES - {"file"}
# Private session state: the task that issued the pending approval batch, which only that task may answer.
_APPROVAL_TASK_KEY: Final[str] = "_foundry_a2a_approval_task"
_ARTIFACT_FLUSH_INTERVAL_SECONDS: Final[float] = 0.25
_VISIBLE_CONTENT_TYPES: Final[frozenset[str]] = frozenset({"text", "uri", "data"})
_APPROVAL_REPLY_HELP: Final[str] = (
    'Answer with one data part {"responses": {"<request_id>": {"approved": true}}} that decides every pending request.'
)
_CONSENT_HELP: Final[str] = "Complete the OAuth consent, then send the request again on this task."
_PROVIDER_CONTINUATION_UNSUPPORTED: Final[str] = "A2A hosting cannot resume an unfinished provider operation."


class _ContinuationRejected(Exception):
    """The message cannot continue the interrupted task; the task stays interrupted. The message is host-authored."""


class _AgentOutputError(RuntimeError):
    """The agent asked the caller for something that this host cannot send. The message is host-authored."""


class _TurnRequests:
    """Collect what the agent asks of the caller, in the order in which the agent asked."""

    def __init__(self) -> None:
        self._requests: list[Content] = []

    def add(self, contents: Iterable[Content]) -> None:
        for content in contents:
            if content.type.endswith("_result"):
                self._settle(content)
            elif content.user_input_request and not any(
                content.type == "oauth_consent_request" and request.consent_link == content.consent_link
                for request in self._requests
            ):
                self._requests.append(content)

    def _settle(self, result: Content) -> None:
        call_type = f"{result.type.removesuffix('_result')}_call"
        # A computer result's ID can identify the provider output item, not the call.
        occurrence_id = result.id if result.type == "function_result" else None
        matching = [
            index
            for index, request in enumerate(self._requests)
            if request.type == call_type
            and (
                request.id == occurrence_id
                if occurrence_id is not None
                else result.call_id is not None and request.call_id == result.call_id
            )
        ]
        if len(matching) == 1:
            del self._requests[matching[0]]

    def contents(self) -> list[Content]:
        return list(self._requests)


def _text_mode_allowed(modes: Sequence[str]) -> bool:
    return any(mode.strip().lower() == "text" for mode in modes)


def _data_part(value: Mapping[str, Any]) -> Part:
    data = Value()
    data.struct_value.update(dict(value))
    return Part(data=data)


def _function_call_payload(request: Content) -> dict[str, Any]:
    call = request.function_call
    if call is None:
        return {}
    arguments: Any = call.arguments
    if isinstance(arguments, str):
        with suppress(json.JSONDecodeError):
            arguments = json.loads(arguments)
    return {"name": call.name, "arguments": arguments}


class _ArtifactStream:
    """Publish one artifact per execution as replacing snapshots, at most every flush interval.

    Each publication saves the whole task, so token-sized chunks would write the task store per token.
    Replacing snapshots (``append=False`` with one artifact ID) also keep text replacements correct.
    """

    def __init__(self, updater: TaskUpdater, output_modes: Sequence[str]) -> None:
        self._updater = updater
        self._output_modes = tuple(output_modes)
        self._incremental = _text_mode_allowed(output_modes)
        self._artifact_id = uuid.uuid4().hex
        self._updates: list[AgentResponseUpdate] = []
        self._published: list[Part] = []
        self._artifact_published = False
        self._final = False
        self._last_flush = 0.0

    async def add(self, update: AgentResponseUpdate) -> None:
        visible = [content for content in update.contents if content.type in _VISIBLE_CONTENT_TYPES]
        if update.role == "user" or (not visible and update.merge_mode != "replace"):
            return
        self._updates.append(
            AgentResponseUpdate(
                contents=visible,
                role=update.role,
                author_name=update.author_name,
                message_id=update.message_id,
                merge_mode=update.merge_mode,
            )
        )
        now = asyncio.get_running_loop().time()
        if self._incremental and now - self._last_flush >= _ARTIFACT_FLUSH_INTERVAL_SECONDS:
            self._last_flush = now
            await self.flush(last_chunk=False)

    async def flush(self, *, last_chunk: bool) -> None:
        if not self._updates or self._final:
            return
        parts = a2a_from_run(AgentResponse.from_updates(self._updates), output_modes=self._output_modes)
        # An unchanged snapshot is republished once to mark it as the last chunk.
        if (not parts and not self._artifact_published) or (parts == self._published and not last_chunk):
            return
        await self._updater.add_artifact(parts, artifact_id=self._artifact_id, append=False, last_chunk=last_chunk)
        self._published = parts
        self._artifact_published = True
        self._final = last_chunk


def _approval_replies(message: A2AMessage) -> list[Content]:
    """Read the caller's decisions; the host binds them to the pending requests stored in the session."""
    decisions: dict[str, bool] = {}
    for part in message.parts:
        if part.WhichOneof("content") != "data":
            raise _ContinuationRejected(f"The task is waiting for approval decisions. {_APPROVAL_REPLY_HELP}")
        value: object = MessageToDict(part.data)
        responses = cast(Mapping[str, Any], value).get("responses") if isinstance(value, Mapping) else None
        if not isinstance(responses, Mapping) or set(cast(Mapping[str, Any], value)) != {"responses"}:
            raise _ContinuationRejected(_APPROVAL_REPLY_HELP)
        for request_id, raw_decision in cast(Mapping[str, Any], responses).items():
            decision: Mapping[str, Any] = (
                cast(Mapping[str, Any], raw_decision) if isinstance(raw_decision, Mapping) else {}
            )
            approved = decision.get("approved")
            if not request_id or set(decision) != {"approved"} or not isinstance(approved, bool):
                raise _ContinuationRejected(_APPROVAL_REPLY_HELP)
            if request_id in decisions:
                raise _ContinuationRejected("Duplicate approval replies are not allowed.")
            decisions[request_id] = approved
    if not decisions:
        raise _ContinuationRejected(_APPROVAL_REPLY_HELP)
    return [
        Content("function_approval_response", id=request_id, approved=approved)
        for request_id, approved in decisions.items()
    ]


def _validate_input_attachments(parts: Iterable[Part], allowed_uri_schemes: frozenset[str]) -> None:
    for part in parts:
        if part.WhichOneof("content") != "url":
            continue
        if not _is_allowed_attachment_uri(part.url, allowed_uri_schemes):
            raise ValueError("An A2A attachment URI is invalid or uses a disallowed scheme.")
        if not part.url.startswith("data:"):
            continue
        try:
            embedded_media_type = _parse_data_uri(part.url).media_type
        except ContentError as exc:
            raise ValueError("An A2A data URI has invalid metadata.") from exc
        if part.media_type and part.media_type.partition(";")[0].strip().lower() != embedded_media_type.lower():
            raise ValueError("An A2A data URI media type does not match the declared media type.")


class _AgentExecutor(AgentExecutor):
    """Run one Agent Framework agent turn for each A2A request."""

    def __init__(
        self,
        agent: AgentSource[RequestContext],
        *,
        agent_card: AgentCard,
        session_store_provider: StoreProvider[SessionStore],
        prefix_keys: bool,
        allowed_oauth_consent_origins: frozenset[str] | None,
        allowed_uri_schemes: frozenset[str],
        running: _RunningExecutions,
        config: Callable[[], AgentConfig],
    ) -> None:
        self._agent_source = agent
        self._owns_request_agent = not is_agent(agent)
        self._input_modes = tuple(agent_card.default_input_modes)
        self._output_modes = tuple(agent_card.default_output_modes)
        self._session_store_provider = session_store_provider
        self._prefix_keys = prefix_keys
        self._allowed_oauth_consent_origins = allowed_oauth_consent_origins
        self._allowed_uri_schemes = allowed_uri_schemes
        self._running = running
        self._config = config
        self._turns = _RunningTurns()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        # The SDK cancels the running execution next and records the cancellation once it has stopped.
        # Publishing here could race a status that the execution publishes before it stops.
        return

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        self._running.add_current(context.task_id, event_queue)
        try:
            await self._execute(context, event_queue)
        except (A2AError, asyncio.CancelledError):
            raise
        except Exception:
            # The SDK reports an exception's text to the caller, so only host-authored errors may leave.
            log_a2a_failure("A2A agent execution failed")
            raise InternalError(message=FAILURE_MESSAGE) from None

    async def _execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        current = context.current_task
        task_id = context.task_id
        context_id = current.context_id if current is not None else context.context_id
        if message is None or task_id is None or not context_id:
            raise InvalidParamsError(message="An A2A message is required.")
        interrupted = current is not None and current.status.state in INTERRUPTED_STATES
        config = self._config()
        platform = get_request_context()
        try:
            owner = task_owner(config, platform, context.call_context)
        except PermissionError as exc:
            raise InvalidRequestError(message=str(exc)) from None

        run_messages: list[Message] | None = None
        if current is None or current.status.state != TaskState.TASK_STATE_INPUT_REQUIRED:
            try:
                _validate_input_attachments(message.parts, self._allowed_uri_schemes)
                run_messages = normalize_messages(a2a_to_run(message, input_modes=self._input_modes)["messages"])
            except ValueError as exc:
                if interrupted and current is not None:
                    await reemit_interrupted_status(TaskUpdater(event_queue, task_id, context_id), current, str(exc))
                    return
                raise InvalidParamsError(message=str(exc)) from None

        updater = TaskUpdater(event_queue, task_id, context_id)
        slot = self._turns.start((owner, context_id))
        if slot is None:
            if interrupted and current is not None:
                await reemit_interrupted_status(updater, current, CONTEXT_BUSY_MESSAGE)
                return
            raise InvalidRequestError(message=CONTEXT_BUSY_MESSAGE)

        if current is None:
            await event_queue.enqueue_event(
                new_task(task_id, context_id, TaskState.TASK_STATE_SUBMITTED, history=[message])
            )
        try:
            async with slot:
                state, parts = await self._run_turn(
                    context, updater, owner, platform, config, context_id=context_id, run_messages=run_messages
                )
        except _ContinuationRejected as exc:
            if current is None:
                raise InvalidParamsError(message=str(exc)) from None
            await reemit_interrupted_status(updater, current, str(exc))
            return
        except (InvalidParamsError, InvalidRequestError):
            raise
        except asyncio.CancelledError:
            raise
        except Exception:
            log_a2a_failure("A2A agent turn failed")
            await updater.failed(message=updater.new_agent_message([Part(text=FAILURE_MESSAGE)]))
            return
        # The context is free again before the caller learns the outcome.
        if state == TaskState.TASK_STATE_COMPLETED:
            await updater.complete()
        else:
            await updater.update_status(state, message=updater.new_agent_message(parts))

    async def _run_turn(
        self,
        context: RequestContext,
        updater: TaskUpdater,
        owner: str,
        platform: FoundryAgentRequestContext,
        config: AgentConfig,
        *,
        context_id: str,
        run_messages: list[Message] | None,
    ) -> tuple[TaskState, list[Part]]:
        task_id = cast(str, context.task_id)
        artifacts = _ArtifactStream(updater, self._output_modes)
        requests = _TurnRequests()
        try:
            async with (
                self._request_agent(context) as agent,
                self._request_session(owner, context_id, platform, config) as session,
            ):
                if run_messages is None:
                    run_messages = self._bind_approval_replies(cast(A2AMessage, context.message), task_id, session)
                else:
                    # New input supersedes approvals issued by an earlier task, even if this turn issues none.
                    session.state.pop(_APPROVAL_TASK_KEY, None)
                await updater.start_work()
                stream = agent.run(run_messages, session=session, stream=True)
                completed = False
                unfinished = False
                try:
                    async for update in stream:
                        requests.add(update.contents)
                        await artifacts.add(update)
                    if isinstance(stream, ResponseStream):
                        final_response = await stream.get_final_response()
                        unfinished = final_response.continuation_token is not None
                    completed = True
                finally:
                    if not completed:
                        await self._close_interrupted_stream(stream)
                state, parts = self._turn_outcome(requests.contents(), session, task_id)
                if unfinished and state == TaskState.TASK_STATE_COMPLETED:
                    return TaskState.TASK_STATE_FAILED, [Part(text=_PROVIDER_CONTINUATION_UNSUPPORTED)]
                await artifacts.flush(last_chunk=True)
                return state, parts
        except Exception as exc:
            consent = self._consent_outcome(exc)
            if consent is None:
                raise
            await artifacts.flush(last_chunk=True)
            return consent

    @asynccontextmanager
    async def _request_agent(self, context: RequestContext) -> AsyncGenerator[SupportsAgentRun]:
        agent = await resolve_agent(self._agent_source, context)
        async with AsyncExitStack() as resources:
            if self._owns_request_agent and isinstance(agent, AbstractAsyncContextManager):
                await resources.enter_async_context(agent)
            yield agent

    @asynccontextmanager
    async def _request_session(
        self, owner: str, context_id: str, platform: FoundryAgentRequestContext, config: AgentConfig
    ) -> AsyncGenerator[AgentSession]:
        key = context_key(owner, context_id)
        storage_key = f"{_DEFAULT_STORE_KEY_PREFIX}{key}" if self._prefix_keys else key
        provider = self._session_store_provider
        if config.is_hosted and isinstance(provider, AgentSessionStoreProvider):
            # A2A contexts belong to the task owner, not to the platform sandbox that serves one request.
            scope = FoundryRequestScope(
                session_id=owner, user_id=platform.user_id, call_id=platform.call_id, is_hosted=True
            )
            session_store = provider.get_store_for_scope(scope=scope, platform_context=platform)
        else:
            session_store = provider.get_store(config=config, platform_context=platform)
        session = await session_store.get(storage_key)
        if session is None:
            session = AgentSession(session_id=key)
        try:
            yield session
        except (_ContinuationRejected, InvalidHostedRequest, InvalidRequestError, _AgentOutputError):
            # The host rejected the turn, or cannot send what the agent asked; recording it would strand the context.
            raise
        except asyncio.CancelledError:
            try:
                await session_store.set(storage_key, session)
            except Exception:
                log_a2a_failure("Failed to persist A2A agent session after a failed turn")
            raise
        except Exception:
            await session_store.set(storage_key, session)
            raise
        else:
            await session_store.set(storage_key, session)

    @staticmethod
    def _bind_approval_replies(message: A2AMessage, task_id: str, session: AgentSession) -> list[Message]:
        if session.state.get(_APPROVAL_TASK_KEY) != task_id or not unanswered_approval_requests(session):
            raise InvalidRequestError(
                message="This task's approval requests were superseded by a later task in the same context."
            )
        try:
            decisions = bind_approval_replies(session, _approval_replies(message))
        except InvalidHostedRequest as exc:
            raise _ContinuationRejected(f"{exc} {_APPROVAL_REPLY_HELP}") from None
        return [Message("user", decisions)]

    def _turn_outcome(
        self, requests: Sequence[Content], session: AgentSession, task_id: str
    ) -> tuple[TaskState, list[Part]]:
        approvals = [content for content in requests if content.type == "function_approval_request"]
        consents = [content for content in requests if content.type == "oauth_consent_request"]
        if len(approvals) + len(consents) != len(requests):
            raise _AgentOutputError("The agent asked the caller to run a tool; A2A hosting cannot send tool calls.")
        prune_approval_aliases(session)
        consent_parts = self._consent_parts(consents)
        if approvals:
            try:
                issued = issue_approval_requests(session, approvals)
            except _ApprovalOutputError as exc:
                raise _AgentOutputError(str(exc)) from None
            session.state[_APPROVAL_TASK_KEY] = task_id
            parts = [Part(text=f"The agent needs approval to continue. {_APPROVAL_REPLY_HELP}")]
            parts.extend(
                _data_part({
                    "type": "function_approval_request",
                    "request_id": approval.id,
                    "function_call": _function_call_payload(approval),
                })
                for approval in issued
            )
            return TaskState.TASK_STATE_INPUT_REQUIRED, [*parts, *consent_parts]
        if consent_parts:
            return TaskState.TASK_STATE_AUTH_REQUIRED, [Part(text=_CONSENT_HELP), *consent_parts]
        return TaskState.TASK_STATE_COMPLETED, []

    def _consent_parts(self, consents: Sequence[Content]) -> list[Part]:
        parts: list[Part] = []
        for consent in consents:
            if not is_allowed_oauth_consent_link(consent.consent_link, self._allowed_oauth_consent_origins):
                raise _AgentOutputError(
                    "OAuth consent request content must include an allowed safe HTTPS consent link."
                )
            openai = consent.additional_properties.get("openai")
            label = cast(Mapping[str, Any], openai).get("server_label") if isinstance(openai, Mapping) else None
            payload: dict[str, Any] = {"type": "oauth_consent_request", "consent_link": consent.consent_link}
            if isinstance(label, str):
                payload["server_label"] = label
            parts.append(_data_part(payload))
        return parts

    def _consent_outcome(self, exc: BaseException) -> tuple[TaskState, list[Part]] | None:
        requirements = consent_url_from_error(exc)
        if not requirements:
            return None
        consents = [
            Content.from_oauth_consent_request(
                requirement.consent_url, additional_properties={"openai": {"server_label": requirement.name}}
            )
            for requirement in requirements
        ]
        return TaskState.TASK_STATE_AUTH_REQUIRED, [Part(text=_CONSENT_HELP), *self._consent_parts(consents)]

    @staticmethod
    async def _close_interrupted_stream(stream: object) -> None:
        name = "close" if isinstance(stream, ResponseStream) else "aclose"
        close = cast(Callable[[], Awaitable[object]] | None, getattr(cast(object, stream), name, None))
        if close is None:
            return
        try:
            await close()
        except Exception:
            log_a2a_failure("Failed to close an interrupted A2A agent stream")


class A2AHostServer(_FoundryA2AHost):
    """Host an Agent Framework agent with the A2A protocol on Foundry Hosted Agents.

    Experimental: this host and its package are in the alpha stage and may change or be removed.
    """

    def __init__(
        self,
        agent: AgentSource[RequestContext],
        *,
        agent_card: AgentCard,
        agent_session_store_provider: StoreProvider[SessionStore] | None = None,
        task_store: TaskStore | None = None,
        interrupted_task_timeout_seconds: float | None = None,
        allowed_oauth_consent_origins: Sequence[str] | None = None,
        allowed_uri_schemes: Collection[str] = _DEFAULT_A2A_URI_SCHEMES,
        shutdown_grace_period_seconds: int | None = None,
        on_shutdown: Callable[[], Awaitable[None] | None] | None = None,
        log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None,
        agent_server_kwargs: Mapping[str, Any] | None = None,
    ) -> None:
        """Create an A2A agent host whose contexts keep an agent session.

        Each A2A context keeps one ``AgentSession``. A task that needs a tool approval becomes ``input-required``;
        the caller answers on the same task with one data part
        ``{"responses": {"<request_id>": {"approved": true}}}`` that decides every pending request. A Foundry
        OAuth consent request makes the task ``auth-required``; after consent, the caller sends the request again
        on that task.

        Args:
            agent: Agent instance or sync/async factory called once per request to construct or configure the same
                logical agent. A factory receives the native A2A ``RequestContext``: by keyword when it has a
                parameter named ``request``, otherwise as its first positional parameter. The host enters and closes
                factory-owned context-managed agents; injected instances remain application-owned. Routing among
                multiple logical agents is not supported or detected. If a factory returns different logical agents,
                the application must isolate their session storage. ``WorkflowAgent`` is rejected; use
                ``A2AWorkflowHostServer``.

        Keyword Args:
            agent_card: Native A2A v1.0 agent card. Its public interface URL depends on the deployment, so the
                application owns it. Its default input and output modes are enforced on every message. Push
                notifications and the authenticated extended card are not supported.
            agent_session_store_provider: Context session storage. Defaults to an ``AgentSessionStoreProvider``
                with the ``agent_sessions`` store; the host then prefixes its keys with ``a2a/``. Sessions are scoped
                to the task owner, as native tasks are. The default namespace is not isolated by Foundry agent
                identity. Applications that share the same backing store across hosted agents must provide
                agent-specific session storage.
            task_store: Native A2A task store. Defaults to Foundry task storage when hosted and in-memory storage
                locally. A supplied store remains application-owned.
            interrupted_task_timeout_seconds: Seconds after which the SDK releases the in-process state of a task
                that waits in ``input-required`` or ``auth-required``. A later message reloads the task from storage.
                ``None`` keeps it until shutdown.
            allowed_oauth_consent_origins: HTTPS origins allowed for OAuth consent links sent to the caller.
                Omission allows only ``DEFAULT_OAUTH_CONSENT_ORIGINS``; an empty sequence rejects all origins.
            allowed_uri_schemes: Schemes permitted in inbound A2A URL attachments. Defaults to ``https`` and
                ``data``. An empty collection rejects all URL attachments. Only enable ``file`` for trusted
                callers with access to local files.
            shutdown_grace_period_seconds: Positive shutdown wait in seconds, passed to AgentServer as
                ``graceful_shutdown_timeout``. Running turns may use most of it to finish before the SDK closes.
            on_shutdown: Optional sync or async callable run during graceful shutdown, before hosting closes its
                default session store provider.
            log_level: Logging level forwarded unchanged to AgentServer.
            agent_server_kwargs: Caller-owned settings expanded into the AgentServer SDK constructor.

        Raises:
            TypeError: If the agent source, agent card, shutdown hook, or a setting type is invalid.
            ValueError: If the agent card enables unsupported features, a consent origin or URI scheme is
                invalid, or a timeout is not positive.
        """
        validate_agent_source(agent)
        validate_agent_card(agent_card)
        allowed_origins = normalize_allowed_oauth_consent_origins(allowed_oauth_consent_origins)
        allowed_schemes = _validate_uri_scheme_filter(allowed_uri_schemes)
        provider = AgentSessionStoreProvider() if agent_session_store_provider is None else agent_session_store_provider
        self._owned_agent_session_store_provider = provider if agent_session_store_provider is None else None
        running = _RunningExecutions()
        executor = _AgentExecutor(
            agent,
            agent_card=agent_card,
            session_store_provider=provider,
            prefix_keys=agent_session_store_provider is None,
            allowed_oauth_consent_origins=allowed_origins,
            allowed_uri_schemes=allowed_schemes,
            running=running,
            config=lambda: self.config,
        )
        super().__init__(
            executor,
            agent_card=agent_card,
            task_store=task_store,
            interrupted_task_timeout_seconds=interrupted_task_timeout_seconds,
            shutdown_grace_period_seconds=shutdown_grace_period_seconds,
            on_shutdown=on_shutdown,
            cleanup=self._close_session_store_provider,
            running=running,
            log_level=log_level,
            agent_server_kwargs=agent_server_kwargs,
        )

    async def _close_session_store_provider(self) -> None:
        provider = self._owned_agent_session_store_provider
        if isinstance(provider, AgentSessionStoreProvider):
            await provider.aclose()
