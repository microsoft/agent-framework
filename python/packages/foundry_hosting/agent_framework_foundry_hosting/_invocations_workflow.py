# Copyright (c) Microsoft. All rights reserved.

"""Host checkpoint-owned native workflows through the Invocations protocol."""

from __future__ import annotations

import logging
import sys
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from contextvars import Token
from typing import Any, Literal

from agent_framework import CheckpointStorage, Workflow
from agent_framework._telemetry import mark_feature_used
from anyio import CancelScope
from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    get_request_context,
    reset_request_context,
    set_request_context,
)
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ._feature_usage import FeatureIndex
from ._invocations_shared import (
    _PreparationError,  # pyright: ignore[reportPrivateUsage]
    _sse,  # pyright: ignore[reportPrivateUsage]
    _workflow_failure,  # pyright: ignore[reportPrivateUsage]
    _workflow_frame,  # pyright: ignore[reportPrivateUsage]
    _workflow_snapshot_frames,  # pyright: ignore[reportPrivateUsage]
    _WorkflowFrameBuffer,  # pyright: ignore[reportPrivateUsage]
    _WorkflowOutputError,  # pyright: ignore[reportPrivateUsage]
    _WorkflowStreamingResponse,  # pyright: ignore[reportPrivateUsage]
    invocation_error_event,
    invocation_error_response,
    invocation_partition_key,
    invocation_request_scope,
    log_invocation_failure,
    log_preparation_failure,
    session_locked_response,
)
from ._shared import (
    ContextScopedStoreProvider,
    FoundryRequestScope,
    InvalidHostedRequest,
    _FactoryFailure,  # pyright: ignore[reportPrivateUsage]
    _RunningTurns,  # pyright: ignore[reportPrivateUsage]
    _ShutdownChain,  # pyright: ignore[reportPrivateUsage]
    _TurnSlot,  # pyright: ignore[reportPrivateUsage]
    invocations_shutdown_kwargs,
    validate_sse_keep_alive_interval,
)
from ._toolbox import _normalize_allowed_oauth_consent_origins  # pyright: ignore[reportPrivateUsage]
from ._workflows_shared import (
    DEFAULT_MAX_STORED_OUTPUT_BYTES,
    OUTPUT_OMITTED_KEY,
    CheckpointStoreProvider,
    HostedWorkflowRun,
    WorkflowConflictError,
    WorkflowResolver,
    WorkflowSource,
    WorkflowTurn,
    parse_workflow_turn,
    validate_max_stored_output_bytes,
    validate_reclaim_superseded_state,
    validate_turn_checkpoint_types,
    workflow_agents,
)

logger = logging.getLogger(__name__)


class InvocationsWorkflowHostServer(InvocationAgentServerHost):
    """Host a native, checkpoint-owned workflow with application-defined Invocations turns."""

    _shutdown_chain: _ShutdownChain | None = None
    _sdk_shutdown_handler: Callable[[], Awaitable[None]] | None = None

    def __init__(
        self,
        workflow: WorkflowSource[Request],
        *,
        parse_input: Callable[[Request], WorkflowTurn[Any] | Awaitable[WorkflowTurn[Any]]],
        openapi_spec: dict[str, Any] | None = None,
        checkpoint_store_provider: ContextScopedStoreProvider[CheckpointStorage] | None = None,
        reclaim_superseded_state: bool = False,
        max_stored_output_bytes: int = DEFAULT_MAX_STORED_OUTPUT_BYTES,
        allowed_oauth_consent_origins: Sequence[str] | None = None,
        sse_keep_alive_interval_seconds: int | None = None,
        shutdown_grace_period_seconds: int | None = None,
        on_shutdown: Callable[[], Awaitable[None] | None] | None = None,
        log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = None,
        agent_server_kwargs: Mapping[str, Any] | None = None,
    ) -> None:
        """Create a native workflow host with explicit parsing and checkpoint ownership.

        Args:
            workflow: Sync or async request-aware factory, called for each request. It receives the Starlette
                `Request`: by keyword when it has a parameter named `request`, otherwise as its first
                positional parameter. Build fresh workflows,
                executors, agents, clients, providers, and mutable tools inside the factory. Keep workflow
                and executor IDs stable for checkpoint restoration. The host enters and closes context-managed
                agents; applications own other resource cleanup. Known shared execution resources are rejected.
                Construct tool objects inside the factory. A module-level `@tool` creates a shared wrapper,
                which the ownership guard rejects even for a pure function. A function defined elsewhere can
                be wrapped with `tool(function)` inside the factory; applications still own any captured state.

        Keyword Args:
            parse_input: Sync or async parser returning typed `WorkflowTurn` input or a complete pending
                reply batch. The application validates the request and explicitly supplies workflow kwargs.
            openapi_spec: Application OpenAPI specification forwarded to AgentServer.
            checkpoint_store_provider: Scoped checkpoint storage. Defaults to `CheckpointStoreProvider`.
                Native workflow history and pending replies are checkpoint-owned, not agent-session-owned.
            reclaim_superseded_state: Delete the workflow records and checkpoints of earlier turns, defaulting
                to `False`. With `False` every turn's state stays until the store's expiry, so the state of
                one sandbox grows with each turn. With `True` each turn deletes the state of turns older
                than the one it continues from; a retry of an older call ID can then no longer replay its
                stored output. Each claim then lists the stored checkpoints.
            max_stored_output_bytes: Positive limit, in UTF-8 bytes, on the output frames that one turn
                stores for replay, defaulting to 4 MiB. Adjacent frames that only append text to one
                streamed message are stored as one frame. A turn that passes the limit still completes
                and the caller receives its full output; the host then stores only the `request_info`
                frames and the frames after them, or nothing, and a retry of a call ID without stored
                frames gets HTTP 409 `replay_unavailable`. The frames from the first `request_info` on
                are held until the turn is committed; when they pass the limit on their own, the turn fails.
            allowed_oauth_consent_origins: HTTPS origins allowed for OAuth consent links in workflow output
                and request frames. Omission allows only the known Foundry consent origins in
                `DEFAULT_OAUTH_CONSENT_ORIGINS`; a provided sequence replaces them, and an empty sequence
                rejects all origins. A frame carrying another link fails the turn.
            sse_keep_alive_interval_seconds: Positive streaming heartbeat interval in seconds.
                `None` inherits `SSE_KEEPALIVE_INTERVAL` or the installed AgentServer SDK default.
                Set `SSE_KEEPALIVE_INTERVAL=0` to disable heartbeats.
                Zero and negative explicit values are invalid. This is not a request or inference timeout.
            shutdown_grace_period_seconds: Positive shutdown wait in seconds, passed to the AgentServer SDK
                as `graceful_shutdown_timeout`. It limits the shutdown handlers and the server's drain of
                open connections. `None` keeps the SDK default or
                `AGENTSERVER_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS`. Not a request timeout.
            on_shutdown: Optional sync or async callable run during graceful shutdown. Handlers registered
                later with `shutdown_handler` run after it. A failing handler is logged and does not
                prevent later handlers.
            log_level: Logging level forwarded unchanged to AgentServer. `None` preserves the SDK default.
            agent_server_kwargs: Caller-owned settings expanded into the AgentServer SDK constructor.
                Hosting does not validate their contents or mutate the mapping. SDK errors propagate.

        Raises:
            TypeError: If the workflow is not a request-aware factory, the parser or shutdown hook is
                invalid, or the heartbeat, shutdown wait, reclaim setting or output limit type is invalid.
            ValueError: If the heartbeat interval, shutdown wait or output limit is nonpositive, or a
                consent origin is invalid.
        """
        self._workflow_resolver = WorkflowResolver(workflow)
        if not callable(parse_input):
            raise TypeError("parse_input must be a callable.")
        validate_sse_keep_alive_interval(sse_keep_alive_interval_seconds)
        self._reclaim_superseded_state = validate_reclaim_superseded_state(reclaim_superseded_state)
        self._max_stored_output_bytes = validate_max_stored_output_bytes(max_stored_output_bytes)
        shutdown_kwargs = invocations_shutdown_kwargs(shutdown_grace_period_seconds, on_shutdown)
        allowed_origins = _normalize_allowed_oauth_consent_origins(allowed_oauth_consent_origins)
        super().__init__(
            openapi_spec=openapi_spec,
            log_level=log_level,
            **shutdown_kwargs,
            **({} if agent_server_kwargs is None else agent_server_kwargs),
        )
        if sse_keep_alive_interval_seconds is not None:
            self.config.sse_keepalive_interval = sse_keep_alive_interval_seconds
        self._parse_input = parse_input
        self._allowed_oauth_consent_origins = allowed_origins
        self._checkpoint_store_provider = (
            CheckpointStoreProvider() if checkpoint_store_provider is None else checkpoint_store_provider
        )
        self._running_turns = _RunningTurns()
        self._shutdown_chain = _ShutdownChain(sdk_handler=self._sdk_shutdown_handler, on_shutdown=on_shutdown)
        super().shutdown_handler(self._shutdown_chain.run)
        self.invoke_handler(self._handle_invoke)
        mark_feature_used(FeatureIndex.FOUNDRY_HOSTING)

    def shutdown_handler(self, fn: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Add a graceful shutdown handler without replacing earlier handlers."""
        if self._shutdown_chain is None:
            self._sdk_shutdown_handler = fn
            return super().shutdown_handler(fn)
        self._shutdown_chain.add(fn)
        return fn

    async def _parse_turn(self, request: Request) -> WorkflowTurn[Any]:
        return await parse_workflow_turn(self._parse_input, request)

    async def _handle_invoke(self, request: Request) -> Response:
        """Invoke the native workflow with a trusted request."""
        context = get_request_context()
        try:
            hosted_scope = invocation_request_scope(self.config, request, context)
            partition_key = invocation_partition_key(self.config, context=context, scope=hosted_scope)
        except RuntimeError as exc:
            logger.error("Failed to resolve Invocations session: %s", exc)
            return invocation_error_response(str(exc), 500, "request_preparation_failed")

        slot = self._running_turns.start(partition_key)
        if slot is None:
            return session_locked_response()

        scope = hosted_scope or FoundryRequestScope.from_context(self.config, context)
        # The same order as the Responses workflow host: the factory, the stored state, then the parser.
        # The parser selects JSON or SSE, so a failure up to here is always a JSON error.
        try:
            workflow, run = await self._prepare_run(request, scope, context)
            turn = await self._parse_turn(request)
        except Exception as exc:
            slot.release()
            message, status, code = _workflow_failure(exc)
            log_preparation_failure(logger, exc, status)
            return invocation_error_response(message, status, code)
        except BaseException:
            slot.release()
            raise

        if turn.stream:

            async def stream_response() -> AsyncGenerator[str]:
                token: Token[FoundryAgentRequestContext] | None = set_request_context(context)
                events = self._run_workflow(turn, workflow, run, slot)
                try:
                    async for frame in events:
                        wire_frame = _sse(frame["type"], frame)
                        reset_request_context(token)
                        token = None
                        yield wire_frame
                        token = set_request_context(context)
                    reset_request_context(token)
                    token = None
                    yield _sse("done", {"session_id": scope.session_id})
                except Exception as exc:
                    log_invocation_failure(logger, "Invocations workflow stream failed")
                    message, status, code = _workflow_failure(exc)
                    if token is not None:
                        reset_request_context(token)
                        token = None
                    yield invocation_error_event(message, status, code)
                finally:
                    if token is None:
                        token = set_request_context(context)
                    try:
                        with CancelScope(shield=True):
                            await events.aclose()
                    finally:
                        slot.release()
                        reset_request_context(token)

            return _WorkflowStreamingResponse(
                stream_response(), keep_alive=self.config.sse_keepalive_interval > 0, on_close=slot.release
            )

        try:
            frames = [frame async for frame in self._run_workflow(turn, workflow, run, slot)]
            return JSONResponse({"output": frames})
        except Exception as exc:
            log_invocation_failure(logger, "Invocations workflow request failed")
            message, status, code = _workflow_failure(exc)
            return invocation_error_response(message, status, code)
        finally:
            slot.release()

    async def _prepare_run(
        self, request: Request, scope: FoundryRequestScope, context: FoundryAgentRequestContext
    ) -> tuple[Workflow, HostedWorkflowRun]:
        """Build this request's workflow and read its stored state. Nothing is claimed, entered or run."""
        try:
            workflow = await self._workflow_resolver.resolve(request)
        except InvalidHostedRequest:
            raise
        except Exception as exc:
            raise _FactoryFailure("The workflow factory failed.") from exc
        run = await HostedWorkflowRun.prepare(
            workflow,
            scope=scope,
            response_id=context.call_id or uuid.uuid4().hex,
            config=self.config,
            platform_context=context,
            checkpoint_store_provider=self._checkpoint_store_provider,
            lineage_id="invocations",
            stored=True,
            replay_completed=True,
            fresh_factory=True,
            reclaim_superseded=self._reclaim_superseded_state,
        )
        return workflow, run

    async def _run_workflow(
        self,
        turn: WorkflowTurn[Any],
        workflow: Workflow,
        run: HostedWorkflowRun,
        slot: _TurnSlot,
    ) -> AsyncGenerator[dict[str, Any]]:
        # ``stored`` is the replay copy of the turn. ``held`` are the frames from the first pending request
        # on, which wait for the commit. Past the limit, ``stored`` is dropped; ``held`` cannot be.
        stored = _WorkflowFrameBuffer(self._max_stored_output_bytes)
        held = _WorkflowFrameBuffer(self._max_stored_output_bytes)
        held_frames: list[dict[str, Any]] = []
        defer = False
        async with slot:
            if run.has_completed_output:
                for frame in _workflow_snapshot_frames(run.snapshot):
                    yield frame
                return
            try:
                turn = run.validate_turn(turn)
                validate_turn_checkpoint_types(self._checkpoint_store_provider, turn, stored=run.stored)
            except (InvalidHostedRequest, WorkflowConflictError):
                raise
            except (TypeError, ValueError, RuntimeError) as exc:
                # The parser's kwargs or the factory's agents do not fit this host: a setup error.
                raise _PreparationError("The workflow turn could not be prepared.") from exc
            committed = False
            resources = AsyncExitStack()
            try:
                try:
                    # A failed open must leave the lineage unclaimed, so agents are entered before the claim.
                    entered: set[int] = set()
                    for agent in workflow_agents(workflow):
                        if id(agent) not in entered and isinstance(agent, AbstractAsyncContextManager):
                            entered.add(id(agent))
                            await resources.enter_async_context(agent)
                    await run.claim()
                    events = run.events(turn)
                    resources.push_async_callback(events.aclose)
                    async for event in events:
                        frame = _workflow_frame(event, self._allowed_oauth_consent_origins)
                        if frame is None:
                            continue
                        stored.add(frame)
                        defer = defer or event.type == "request_info"
                        if not defer:
                            yield frame
                        elif not held.add(frame):
                            raise _WorkflowOutputError(
                                "Workflow output after a pending request exceeds max_stored_output_bytes; "
                                "the host must hold it until the turn is committed."
                            )
                finally:
                    # Starlette cancellation must not interrupt core/resource cleanup.
                    with CancelScope(shield=True):
                        await resources.__aexit__(*sys.exc_info())
                held_frames = held.frames()
                await run.commit(
                    {"output": held_frames, OUTPUT_OMITTED_KEY: True}
                    if stored.exceeded
                    else {"output": stored.frames()}
                )
                committed = True
            finally:
                if not committed:
                    failure = sys.exc_info()[1]
                    try:
                        with CancelScope(shield=True):
                            await run.abort()
                    except Exception as exc:
                        log_invocation_failure(logger, "Failed to persist interrupted Invocations workflow state")
                        if failure is None:
                            raise
                        if isinstance(failure, Exception):
                            raise RuntimeError(
                                "Workflow invocation failed and its interrupted state could not be persisted."
                            ) from exc
        # Pending reply authority is durable, and the session is free: a reply can arrive at once.
        for frame in held_frames:
            yield frame
