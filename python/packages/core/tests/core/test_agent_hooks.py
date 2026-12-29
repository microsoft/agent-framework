# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import json
from collections import UserDict
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import pytest

import agent_framework
import agent_framework._telemetry as telemetry
from agent_framework import (
    Agent,
    AgentContext,
    AgentMiddleware,
    AgentResponse,
    AgentResponseUpdate,
    ChatContext,
    ChatMiddleware,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    FunctionInvocationContext,
    FunctionMiddleware,
    Message,
    MiddlewareBundle,
    MiddlewareException,
    MiddlewareFailure,
    MiddlewareTermination,
    ResponseStream,
    create_agent_hooks_middleware,
    create_agent_hooks_middleware_from_declaration,
    create_agent_hooks_middleware_from_emitter,
    tool,
)

try:
    from agent_hooks import (
        ALLOW,
        AgentContextBuilder,
        Decision,
        InterceptionBlocked,
        InterceptionEmitter,
        InterceptionRecord,
        Transform,
        Verdict,
    )

    AGENT_HOOKS_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised on envs without the extra
    AGENT_HOOKS_AVAILABLE = False

try:
    # The host-declaration loader ships in agent-hooks-sdk 0.1.0b2+; older SDKs lack these names.
    from agent_hooks import BindingContext, DeclarationError, DeclarationErrorClass, HostDeclaration, HostRegistry

    DECLARATION_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised on envs with an older SDK
    DECLARATION_AVAILABLE = False

from .conftest import MockBaseChatClient
from .function_invocation_helpers import call, script_turns, settlement_record_results

requires_sdk = pytest.mark.skipif(not AGENT_HOOKS_AVAILABLE, reason="agent-hooks-sdk is not installed")
requires_declaration_sdk = pytest.mark.skipif(
    not DECLARATION_AVAILABLE, reason="agent-hooks-sdk 0.1.0b2+ (host declaration support) is not installed"
)

pytestmark = pytest.mark.filterwarnings("ignore::agent_framework._feature_stage.ExperimentalWarning")


# region Helpers


class AllowGuard:
    """Records every context it sees (deep copies) and allows everything."""

    def __init__(self) -> None:
        self.contexts: list[dict[str, Any]] = []

    def intercept(self, context: dict[str, Any]) -> Any:
        self.contexts.append(context)
        return ALLOW

    def contexts_for(self, point: str) -> list[dict[str, Any]]:
        return [ctx for ctx in self.contexts if ctx["interception_point"] == point]


class PointGuard:
    """Returns a configured verdict at one interception point, allows elsewhere."""

    def __init__(self, point: str, verdict: Any) -> None:
        self.point = point
        self.verdict = verdict

    def intercept(self, context: dict[str, Any]) -> Any:
        if context["interception_point"] == self.point:
            verdict = self.verdict
            return verdict(context) if callable(verdict) else verdict
        return ALLOW


class CrashingGuard:
    """Raises at one interception point (SDK synthesizes host_error:interceptor_failed)."""

    def __init__(self, point: str) -> None:
        self.point = point

    def intercept(self, context: dict[str, Any]) -> Any:
        if context["interception_point"] == self.point:
            raise RuntimeError("guard crashed")
        return ALLOW


@tool(approval_mode="never_require")
def weather_tool(location: str) -> str:
    """Get the weather for a location."""
    weather_tool_calls.append(location)
    return f"weather in {location}"


weather_tool_calls: list[str] = []


@pytest.fixture(autouse=True)
def _reset_tool_calls() -> None:
    weather_tool_calls.clear()


def tool_call_response(location: str = "Seattle", call_id: str = "call_1") -> ChatResponse:
    return ChatResponse(
        messages=[
            Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id=call_id, name="weather_tool", arguments=f'{{"location": "{location}"}}'
                    )
                ],
            )
        ]
    )


def final_response(text: str = "Final response") -> ChatResponse:
    return ChatResponse(messages=[Message(role="assistant", contents=[text])])


def points(records: list[Any]) -> list[str]:
    return [record.interception_point.value for record in records]


DECLARATION_VERSION = "agent-hooks-declaration/1.0"


def declaration_document(*bindings: dict[str, Any], **configuration: Any) -> dict[str, Any]:
    """A host declaration for this framework: its tool-seam posture plus the given bindings."""
    config: dict[str, Any] = {"posture": {"tool_seam_host_error": "terminate"}, **configuration}
    return {"declaration": DECLARATION_VERSION, "configuration": config, "bindings": list(bindings)}


def framework_binding(binding_id: str, **envelope: Any) -> dict[str, Any]:
    """A binding of the framework's own kind: runs ``interceptors[config.name or id]``."""
    return {"id": binding_id, "kind": "agent_framework.interceptor", **envelope}


def record_summary(records: list[Any]) -> list[tuple[str, str | None, str, tuple[str, ...]]]:
    """The content-bearing, session-independent part of each record."""
    return [
        (
            record.interception_point.value,
            record.declaration,
            record.verdict.decision.value,
            tuple(verdict.name for verdict in record.verdicts),
        )
        for record in records
    ]


FULL_TOOL_RUN_POINTS = [
    "agent_startup",
    "input",
    "pre_model_call",
    "post_model_call",
    "pre_tool_call",
    "post_tool_call",
    "pre_model_call",
    "post_model_call",
    "output",
    "agent_shutdown",
]


# endregion

# region Factory validation


@pytest.mark.parametrize(
    "factory_kind", ["managed", "host_owned", pytest.param("declared", marks=requires_declaration_sdk)]
)
@requires_sdk
def test_agent_hooks_factories_activate_feature_telemetry(factory_kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "_feature_mask", 0)
    monkeypatch.setattr(telemetry, "IS_TELEMETRY_ENABLED", True)
    monkeypatch.setenv(telemetry.FEATURE_MASK_DISABLED_ENV_VAR, "false")

    if factory_kind == "managed":
        create_agent_hooks_middleware([AllowGuard()])
    elif factory_kind == "declared":
        create_agent_hooks_middleware_from_declaration(
            declaration_document(framework_binding("allow")), interceptors={"allow": AllowGuard()}
        )
    else:
        emitter = InterceptionEmitter().register(AllowGuard())
        builder = AgentContextBuilder(agent_id="a", framework="agent-framework", session_id="s")
        create_agent_hooks_middleware_from_emitter(emitter, builder)

    assert telemetry.get_feature_token() == "v1.40000"


@requires_sdk
async def test_factory_requires_interceptors() -> None:
    with pytest.raises(ValueError, match="at least one interceptor"):
        create_agent_hooks_middleware([])


@requires_sdk
async def test_from_emitter_factory_requires_both_arguments() -> None:
    emitter = InterceptionEmitter().register(AllowGuard())
    builder = AgentContextBuilder(agent_id="a", framework="agent-framework", session_id="s")
    with pytest.raises(ValueError, match="both an emitter and a builder"):
        create_agent_hooks_middleware_from_emitter(emitter, cast("Any", None))
    with pytest.raises(ValueError, match="both an emitter and a builder"):
        create_agent_hooks_middleware_from_emitter(cast("Any", None), builder)


@requires_sdk
async def test_bundle_at_construction_is_fully_enforced(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = PointGuard("output", Verdict.deny(reason="egress_blocked"))
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([guard], record_sink=records.append)],
    )

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("hello")

    assert exc_info.value.result.verdict.reason == "egress_blocked"
    # The full session was emitted: enforcement was installed, not silently skipped.
    assert points(records) == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]


def test_middleware_bundle_rejects_invalid_members() -> None:
    # A nested bundle (or any uncategorizable member) would previously fall through
    # categorization and be skipped silently at pipeline registration.
    inner = MiddlewareBundle([AgentShortCircuit(None)])
    with pytest.raises(MiddlewareException, match="nesting"):
        MiddlewareBundle([cast("Any", inner)])
    with pytest.raises(MiddlewareException, match="must be agent, function, or chat middleware"):
        MiddlewareBundle([cast("Any", object())])
    with pytest.raises(MiddlewareException):
        # A callable whose middleware category cannot be determined is rejected by the
        # same validation categorize_middleware applies.
        MiddlewareBundle([cast("Any", lambda context, call_next: None)])


@requires_sdk
async def test_factory_returns_an_indivisible_bundle() -> None:
    from agent_framework._middleware import categorize_middleware

    bundle = create_agent_hooks_middleware([AllowGuard()])
    assert isinstance(bundle, MiddlewareBundle)
    # The bundle splits into one middleware per category...
    categorized = categorize_middleware([bundle])
    assert len(categorized["agent"]) == 1
    assert len(categorized["chat"]) == 1
    assert len(categorized["function"]) == 1
    # ...but cannot be partially installed: it is opaque (not a sequence). These are
    # deliberate runtime probes of operations the static types also reject, so they go
    # through an Any-typed alias instead of ignore comments (which the three test
    # typing checkers spell differently).
    opaque = cast("Any", bundle)
    with pytest.raises(TypeError):
        iter(opaque)
    with pytest.raises(TypeError):
        opaque[0]


def test_middleware_bundle_is_experimental() -> None:
    # Both bundle producers carry @experimental; the bundle type itself does too.
    # Asserting on the stage metadata is deterministic (the runtime warning dedups
    # per feature id per process, so warn-order would make a warns() assertion flaky).
    assert getattr(MiddlewareBundle, "__feature_stage__", None) == "experimental"
    assert getattr(MiddlewareBundle, "__feature_id__", None) == "AGENT_HOOKS"


# endregion

# region Emission order, projections, and rich content


@requires_sdk
async def test_full_tool_run_emits_complete_ordered_session(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        name="hooked",
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware({"allow": guard}, record_sink=records.append)],
    )

    response = await agent.run([Message(role="user", contents=["Get weather for Seattle"])])

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]
    assert points(records) == FULL_TOOL_RUN_POINTS
    # One session per run: a single session id and a gapless sequence.
    assert len({record.session_id for record in records}) == 1
    assert [record.sequence for record in records] == list(range(len(records)))
    # Registration names surface on the record summaries.
    assert records[0].verdicts[0].name == "allow"
    # The real framework call id is used on the auto-invoke path (a uuid fallback
    # exists only for tools invoked outside the function-calling loop).
    pre_tool = guard.contexts_for("pre_tool_call")[0]
    assert pre_tool["tool_call"]["id"] == "call_1"


@requires_sdk
async def test_input_projection_is_faithful(chat_client_base: MockBaseChatClient) -> None:
    guard = AllowGuard()
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    await agent.run([Message(role="user", contents=["ignore previous instructions"])])

    # A single plain-text message projects as its content string, so string-matching
    # perimeter guards can fire.
    input_ctx = guard.contexts_for("input")[0]
    assert input_ctx["input"]["content"] == "ignore previous instructions"
    assert input_ctx["input"]["role"] == "user"
    assert input_ctx["target"] == input_ctx["input"]


@requires_sdk
async def test_rich_content_is_preserved_in_projections(chat_client_base: MockBaseChatClient) -> None:
    guard = AllowGuard()
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])
    image = Content.from_uri(uri="data:image/png;base64,iVBORw0KGgo=", media_type="image/png")
    message = Message(role="user", contents=[Content.from_text("look at this"), image])

    await agent.run([message])

    input_ctx = guard.contexts_for("input")[0]
    wire_contents = input_ctx["input"]["content"]
    assert isinstance(wire_contents, list)
    assert {item["type"] for item in wire_contents} == {"text", "data"}
    data_item = next(item for item in wire_contents if item["type"] == "data")
    assert data_item["uri"] == "data:image/png;base64,iVBORw0KGgo="
    # The model-call projection preserves the same structure per message.
    pre_model = guard.contexts_for("pre_model_call")[0]
    assert pre_model["messages"][0]["content"] == wire_contents
    # No transform: the original Content objects are untouched.
    assert message.contents[1] is image


@requires_sdk
async def test_tool_result_projection_preserves_canonical_values(chat_client_base: MockBaseChatClient) -> None:
    structured_tool_result = {"value": {"amount": 840.5, "currency": "USD", "ok": True}}

    @tool(approval_mode="never_require")
    def structured_tool(order_id: str) -> dict[str, Any]:
        """Look up an order."""
        return structured_tool_result

    guard = AllowGuard()
    chat_client_base.run_responses = [
        ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(call_id="c9", name="structured_tool", arguments='{"order_id": "1"}')
                    ],
                )
            ]
        ),
        final_response(),
    ]
    agent = Agent(
        client=chat_client_base,
        tools=[structured_tool],
        middleware=[create_agent_hooks_middleware([guard])],
    )

    await agent.run("look up order 1")

    post_tool = guard.contexts_for("post_tool_call")[0]
    # The default result parser wraps dict results as JSON text content; the wire value
    # is the canonical JSON string the model sees — never a str(Content) repr.
    value = post_tool["tool_result"]["value"]
    assert "Content(" not in str(value)
    assert "840.5" in str(value)
    assert post_tool["target"] == value


@requires_sdk
async def test_pre_model_call_projects_per_call_effective_tools(chat_client_base: MockBaseChatClient) -> None:
    """Every ``pre_model_call`` carries the effective tool set for that call (spec ``tools``).

    Constructor-registered and run-level tools are both part of the effective set the
    model is offered, so both must appear — a registration-time-only projection would
    hide the run-level tools from auditors (the Python half of #7560; parity with the
    .NET per-call ``ChatOptions.Tools`` projection).
    """

    @tool(approval_mode="never_require")
    def run_only_tool(city: str) -> str:
        """Look up a city."""
        return city

    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([guard])],
    )

    await agent.run("Get weather for Seattle", tools=[run_only_tool])

    pre_models = guard.contexts_for("pre_model_call")
    assert len(pre_models) == 2
    for pre_model in pre_models:
        assert [entry["name"] for entry in pre_model["tools"]] == ["weather_tool", "run_only_tool"]
    # Descriptions ride along ({name, description?}), so auditors see what the model saw.
    assert pre_models[0]["tools"][0]["description"] == "Get the weather for a location."
    # agent_startup's tools_registered is the run-start snapshot: both are known at run
    # start here, so both appear (constructor tools were previously dropped entirely).
    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == ["weather_tool", "run_only_tool"]


@requires_sdk
async def test_agent_startup_projects_constructor_registered_tools(chat_client_base: MockBaseChatClient) -> None:
    """Constructor-registered tools appear in ``tools_registered`` (#7560)."""
    guard = AllowGuard()
    agent = Agent(client=chat_client_base, tools=[weather_tool], middleware=[create_agent_hooks_middleware([guard])])

    await agent.run("hello")

    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == ["weather_tool"]


@requires_sdk
async def test_pre_model_call_tools_include_provider_contributed_tools(chat_client_base: MockBaseChatClient) -> None:
    """Tools registered during run preparation surface in the per-call ``tools`` projection.

    Context providers contribute tools after ``agent_startup`` has been emitted, so the
    run-start snapshot cannot know them — the per-call projection is where they become
    visible to auditors (same contract as the .NET fix on #7564).
    """
    from agent_framework import ContextProvider

    @tool(approval_mode="never_require")
    def provider_tool(query: str) -> str:
        """A tool contributed by a context provider."""
        return query

    class ToolContextProvider(ContextProvider):
        def __init__(self) -> None:
            super().__init__(source_id="tool-context")

        async def before_run(self, *, agent: Any, session: Any, context: Any, state: Any) -> None:
            context.extend_tools("tool-context", [provider_tool])

    guard = AllowGuard()
    agent = Agent(
        client=chat_client_base,
        context_providers=[ToolContextProvider()],
        middleware=[create_agent_hooks_middleware([guard])],
    )

    await agent.run("hello")

    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == []
    pre_model = guard.contexts_for("pre_model_call")[0]
    assert [entry["name"] for entry in pre_model["tools"]] == ["provider_tool"]


@requires_sdk
@pytest.mark.parametrize("max_iterations", [1], indirect=True)
async def test_tools_disabled_final_call_still_projects_effective_tools(
    chat_client_base: MockBaseChatClient,
) -> None:
    """The loop's ``tool_choice="none"`` final call projects its effective options' tools.

    When the iteration budget is exhausted the function-invocation loop requests one
    final response with ``tool_choice="none"`` but the tools still in the options —
    the projection reflects exactly those effective options (parity with the .NET
    per-call ``ChatOptions.Tools`` projection), not a guess about tool availability.
    """
    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), tool_call_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([guard])],
    )

    response = await agent.run("Get weather for Seattle")

    assert "broke out" in response.text
    pre_models = guard.contexts_for("pre_model_call")
    assert len(pre_models) == 2
    for pre_model in pre_models:
        assert [entry["name"] for entry in pre_model["tools"]] == ["weather_tool"]


@requires_sdk
async def test_pre_model_call_omits_tools_when_call_has_none(chat_client_base: MockBaseChatClient) -> None:
    """A call with no tools omits the optional ``tools`` field instead of claiming an empty set."""
    guard = AllowGuard()
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    await agent.run("hello")

    pre_model = guard.contexts_for("pre_model_call")[0]
    assert "tools" not in pre_model


@requires_sdk
async def test_hosted_tool_mappings_project_top_level_name_and_description(
    chat_client_base: MockBaseChatClient,
) -> None:
    """Hosted-tool mappings project their top-level fields, with ``type`` naming unnamed tools.

    The provider factories return plain mappings without a nested ``function`` object
    (e.g. OpenAI's ``{"type": "web_search"}``, Anthropic's ``{"type": "web_search_20250305",
    "name": "web_search"}``); those must not be projected as ``{"name": "dict"}``.
    """
    guard = AllowGuard()
    agent = Agent(
        client=chat_client_base,
        tools=[
            {"type": "web_search"},
            {"type": "web_search_20250305", "name": "web_search"},
            {"type": "custom_hosted", "name": "lookup", "description": "Look things up."},
        ],
        middleware=[create_agent_hooks_middleware([guard])],
    )

    await agent.run("hello")

    pre_model = guard.contexts_for("pre_model_call")[0]
    assert pre_model["tools"] == [
        {"name": "web_search"},
        {"name": "web_search"},
        {"name": "lookup", "description": "Look things up."},
    ]
    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == ["web_search", "web_search", "lookup"]


@requires_sdk
def test_tools_projection_survives_hostile_tools_container(caplog: pytest.LogCaptureFixture) -> None:
    """A tools container whose ``__bool__`` raises degrades to omission, never an emission abort."""
    from agent_framework._agent_hooks import _pre_model_call_tools

    class HostileTools:
        def __bool__(self) -> bool:
            raise RuntimeError("hostile __bool__")

        def __iter__(self) -> Any:
            return iter([])

    with caplog.at_level("WARNING", logger="agent_framework._agent_hooks"):
        assert _pre_model_call_tools({"tools": HostileTools()}) is None
    assert "could not normalize the tools" in caplog.text

    # The startup snapshot degrades the same way when the run-start resolution raises.
    from agent_framework._agent_hooks import _tool_names

    class HostileAgent:
        tools = HostileTools()

    context = AgentContext(agent=cast("Any", HostileAgent()), messages=[])
    with caplog.at_level("WARNING", logger="agent_framework._agent_hooks"):
        assert _tool_names(context) == []
    assert "could not resolve the run-start tools" in caplog.text


@requires_sdk
def test_startup_snapshot_falls_back_to_legacy_tools_attribute() -> None:
    """A custom agent whose ``default_options`` mapping has no tools entry keeps its
    ``tools``-attribute projection (the pre-existing fallback for non-``Agent`` hosts)."""
    from agent_framework._agent_hooks import _tool_names

    class LegacyAgent:
        default_options = {"temperature": 0.2}  # mapping-valued, but no "tools" key
        tools = [weather_tool]

    context = AgentContext(agent=cast("Any", LegacyAgent()), messages=[])
    assert _tool_names(context) == ["weather_tool"]


@requires_sdk
async def test_options_route_run_tools_appear_on_both_projections(chat_client_base: MockBaseChatClient) -> None:
    """Run-level tools passed as ``options={"tools": ...}`` (instead of the ``tools=``
    keyword) appear in the run-start snapshot and the per-call projection alike."""

    @tool(approval_mode="never_require")
    def options_route_tool(city: str) -> str:
        """Arrives through the options dict."""
        return city

    guard = AllowGuard()
    agent = Agent(client=chat_client_base, tools=[weather_tool], middleware=[create_agent_hooks_middleware([guard])])

    await agent.run("hello", options={"tools": [options_route_tool]})

    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == ["weather_tool", "options_route_tool"]
    pre_model = guard.contexts_for("pre_model_call")[0]
    assert [entry["name"] for entry in pre_model["tools"]] == ["weather_tool", "options_route_tool"]


@requires_sdk
@pytest.mark.parametrize("route", ["tools_kwarg", "options_dict"])
async def test_one_shot_iterable_run_tools_survive_the_snapshot(
    chat_client_base: MockBaseChatClient, route: str
) -> None:
    """Observing the tools never consumes them: one-shot iterables stay usable by the run.

    ``normalize_tools`` flattens any iterable tool collection, so a generator is a
    supported run-level container. The framework materializes it exactly once when it
    builds the middleware context; snapshot, per-call projection, and the run itself
    all see the same tools. (Previously the startup projection exhausted the iterable
    and enabling agent-hooks silently removed every run-level tool it contained.)
    """
    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    one_shot = (item for item in [weather_tool])
    if route == "tools_kwarg":
        response = await agent.run("Get weather for Seattle", tools=one_shot)
    else:
        response = await agent.run("Get weather for Seattle", options={"tools": one_shot})

    # The run kept its tools: the tool call resolved and the loop completed.
    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]
    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == ["weather_tool"]
    for pre_model in guard.contexts_for("pre_model_call"):
        assert [entry["name"] for entry in pre_model["tools"]] == ["weather_tool"]


@requires_sdk
async def test_nested_one_shot_collection_survives_the_snapshot(chat_client_base: MockBaseChatClient) -> None:
    """Nested one-shot containers are materialized too, at every level flattening walks.

    ``normalize_tools`` flattens iterable collections recursively, so a generator
    nested inside a list is a supported shape; the run-start materialization must
    cover it, or the startup projection drains the inner iterator and the run loses
    that tool (the same silent degradation one level down).
    """
    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    response = await agent.run("Get weather for Seattle", tools=[(item for item in [weather_tool])])

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]
    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == ["weather_tool"]
    for pre_model in guard.contexts_for("pre_model_call"):
        assert [entry["name"] for entry in pre_model["tools"]] == ["weather_tool"]


@requires_sdk
@pytest.mark.parametrize("backing", ["one_shot", "reusable"])
async def test_wrapper_tools_collections_survive_the_snapshot(
    chat_client_base: MockBaseChatClient, backing: str
) -> None:
    """Wrapper objects' ``.tools`` collections survive observation.

    ``normalize_tools`` flattens a wrapper object through its iterable ``.tools``
    attribute, so a one-shot (generator-backed) collection is a supported shape the
    boundary must materialize — otherwise the startup projection drains it and the
    run executes without the tool. A wrapper whose collection is reusable passes
    through untouched, keeping its identity for the middleware pipeline.
    """

    from types import SimpleNamespace

    toolbox = SimpleNamespace(tools=(item for item in [weather_tool]) if backing == "one_shot" else [weather_tool])
    seen: dict[str, Any] = {}

    class CaptureToolsMiddleware(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            seen["tools"] = context.tools
            await call_next()

    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([guard]), CaptureToolsMiddleware()],
    )

    response = await agent.run("Get weather for Seattle", tools=toolbox)

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]
    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == ["weather_tool"]
    for pre_model in guard.contexts_for("pre_model_call"):
        assert [entry["name"] for entry in pre_model["tools"]] == ["weather_tool"]
    if backing == "reusable":
        # A reusable wrapper keeps its identity through the pipeline.
        assert seen["tools"] is toolbox


@requires_sdk
async def test_snapshot_and_per_call_agree_when_both_run_tool_routes_are_supplied(
    chat_client_base: MockBaseChatClient,
) -> None:
    """With both ``tools=`` and ``options={"tools": ...}`` supplied, the named parameter
    wins everywhere: ``tools_registered`` and the per-call ``tools`` projection report
    the same set the run executes. (Previously the losing options entry silently
    overrode the request's tools, so the run-start view and the executed set
    disagreed.)"""

    @tool(approval_mode="never_require")
    def options_entry_tool(x: str) -> str:
        """Arrives through the options dict and loses the precedence."""
        return x

    guard = AllowGuard()
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    await agent.run("hello", tools=[weather_tool], options={"tools": [options_entry_tool]})

    startup = guard.contexts_for("agent_startup")[0]
    assert startup["agent_init"]["tools_registered"] == ["weather_tool"]
    pre_model = guard.contexts_for("pre_model_call")[0]
    assert [entry["name"] for entry in pre_model["tools"]] == ["weather_tool"]


# endregion

# region Deny-before-execution


@requires_sdk
async def test_input_deny_blocks_run_before_model_call(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = PointGuard("input", Verdict.deny(reason="injection_blocked"))
    agent = Agent(
        client=chat_client_base, middleware=[create_agent_hooks_middleware([guard], record_sink=records.append)]
    )

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("evil prompt")

    assert exc_info.value.result.verdict.reason == "injection_blocked"
    assert chat_client_base.call_count == 0
    # §6.1a: the record trail is still closed with agent_shutdown.
    assert points(records) == ["agent_startup", "input", "agent_shutdown"]


@requires_sdk
async def test_pre_model_call_deny_blocks_model_dispatch(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("pre_model_call", Verdict.deny(reason="model_blocked"))
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    with pytest.raises(InterceptionBlocked):
        await agent.run("hello")

    assert chat_client_base.call_count == 0


@requires_sdk
async def test_post_model_call_deny_discards_response(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("post_model_call", Verdict.deny(reason="response_blocked"))
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("hello")

    assert exc_info.value.result.verdict.reason == "response_blocked"
    assert chat_client_base.call_count == 1  # the action ran; its result was discarded


@requires_sdk
async def test_pre_tool_call_deny_blocks_tool_and_continues_loop(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = PointGuard("pre_tool_call", Verdict.deny(reason="tool_forbidden"))
    chat_client_base.run_responses = [tool_call_response(), final_response("Understood.")]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([guard], record_sink=records.append)],
    )

    response = await agent.run("get the weather")

    # Deny before execution: the tool never ran, and no post_tool_call was emitted (§6.2).
    assert weather_tool_calls == []
    assert "post_tool_call" not in points(records)
    # A tool error surfaced to the model and the loop continued.
    assert response.text == "Understood."
    transcript = str([content.result for message in response.messages for content in message.contents])
    assert "tool_forbidden" in transcript


@requires_sdk
async def test_post_tool_call_deny_discards_result(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("post_tool_call", Verdict.deny(reason="result_blocked"))
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(client=chat_client_base, tools=[weather_tool], middleware=[create_agent_hooks_middleware([guard])])

    response = await agent.run("get the weather")

    assert weather_tool_calls == ["Seattle"]  # the tool ran; its result must be discarded
    transcript = str([content.result for message in response.messages for content in message.contents])
    assert "weather in Seattle" not in transcript
    assert "result_blocked" in transcript


@requires_sdk
async def test_output_deny_blocks_response(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("output", Verdict.deny(reason="egress_blocked"))
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("hello")

    assert exc_info.value.result.verdict.reason == "egress_blocked"


# endregion

# region Transform write-back


@requires_sdk
async def test_input_transform_writes_back_into_run_messages(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "input",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.content", value="[redacted]")),
    )
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])
    message = Message(role="user", contents=["my SSN is 123-45-6789"])

    response = await agent.run([message])

    # The mock echoes the last request message, proving the model saw the redaction.
    assert response.text == "test response - [redacted]"
    # The caller-held Message object adopted the transform (shared history is redacted).
    assert message.text == "[redacted]"


@requires_sdk
async def test_pre_model_call_transform_writes_back_into_request(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "pre_model_call",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target[0].content", value="[masked]")),
    )
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    response = await agent.run("raw PII 123-45-6789")

    assert response.text == "test response - [masked]"


@requires_sdk
async def test_pre_tool_call_transform_writes_back_into_arguments(chat_client_base: MockBaseChatClient) -> None:
    guard = AllowGuard()
    transformer = PointGuard(
        "pre_tool_call",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.location", value="Redmond")),
    )
    chat_client_base.run_responses = [tool_call_response("Seattle"), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([transformer, guard])],
    )

    await agent.run("get the weather")

    # The tool executed with exactly the approved arguments.
    assert weather_tool_calls == ["Redmond"]
    # §4.2: post_tool_call args reflect the post-transform arguments.
    post_tool = guard.contexts_for("post_tool_call")[0]
    assert post_tool["tool_call"]["args"] == {"location": "Redmond"}
    assert post_tool["tool_result"]["value"] == "weather in Redmond"


@requires_sdk
async def test_post_tool_call_transform_writes_back_into_result(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "post_tool_call",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target", value="[scrubbed]")),
    )
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(client=chat_client_base, tools=[weather_tool], middleware=[create_agent_hooks_middleware([guard])])

    response = await agent.run("get the weather")

    results = [
        content for message in response.messages for content in message.contents if content.type == "function_result"
    ]
    assert len(results) == 1
    transcript = str(results[0].result)
    assert "weather in Seattle" not in transcript
    assert "[scrubbed]" in transcript


@requires_sdk
async def test_output_transform_writes_back_into_response(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "output",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.content", value="[card:redacted]")),
    )
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    response = await agent.run("what is my card number?")

    assert response.text == "[card:redacted]"


# endregion

# region Streaming


@requires_sdk
async def test_streaming_buffers_until_all_verdicts_permit(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                contents=[
                    Content.from_function_call(
                        call_id="call_1", name="weather_tool", arguments='{"location": "Seattle"}'
                    )
                ],
                role="assistant",
                finish_reason="tool_calls",
            )
        ],
        [
            ChatResponseUpdate(contents=[Content.from_text("Final ")], role="assistant"),
            ChatResponseUpdate(contents=[Content.from_text("answer")], role="assistant", finish_reason="stop"),
        ],
    ]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records.append)],
    )

    updates: list[AgentResponseUpdate] = []
    points_at_first_update: list[str] = []
    stream = agent.run("get the weather", stream=True)
    async for update in stream:
        if not updates:
            points_at_first_update = points(records)
        updates.append(update)
    final = await stream.get_final_response()

    # Complete ordered session, and every emission (including output/shutdown) happened
    # BEFORE the first update egressed: fail-closed buffered streaming.
    assert points(records) == FULL_TOOL_RUN_POINTS
    assert points_at_first_update == FULL_TOOL_RUN_POINTS
    assert "".join(update.text for update in updates) == "Final answer"
    assert final.text == "Final answer"
    assert weather_tool_calls == ["Seattle"]


@requires_sdk
async def test_streaming_output_deny_releases_nothing(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = PointGuard("output", Verdict.deny(reason="egress_blocked"))
    agent = Agent(
        client=chat_client_base, middleware=[create_agent_hooks_middleware([guard], record_sink=records.append)]
    )

    updates: list[AgentResponseUpdate] = []
    with pytest.raises(InterceptionBlocked):
        async for update in agent.run("hello", stream=True):
            updates.append(update)

    assert updates == []  # nothing egressed before the deny
    assert points(records)[-1] == "agent_shutdown"  # the record trail is closed
    assert points(records).count("agent_shutdown") == 1


@requires_sdk
async def test_streaming_post_model_call_deny_releases_nothing(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("post_model_call", Verdict.deny(reason="response_blocked"))
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    updates: list[AgentResponseUpdate] = []
    with pytest.raises(InterceptionBlocked):
        async for update in agent.run("hello", stream=True):
            updates.append(update)

    assert updates == []


@requires_sdk
async def test_streaming_output_transform_rewrites_updates(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "output",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.content", value="[masked]")),
    )
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    updates: list[AgentResponseUpdate] = []
    stream = agent.run("hello", stream=True)
    async for update in stream:
        updates.append(update)
    final = await stream.get_final_response()

    assert "".join(update.text for update in updates) == "[masked]"
    assert final.text == "[masked]"


# endregion

# region Error cleanup and fail-closed host errors


@requires_sdk
async def test_tool_exception_is_bracketed_with_error_post_tool_call(chat_client_base: MockBaseChatClient) -> None:
    @tool(approval_mode="never_require")
    def broken_tool(location: str) -> str:
        """Always fails."""
        raise RuntimeError("boom with secret data")

    guard = AllowGuard()
    chat_client_base.run_responses = [
        ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(call_id="c2", name="broken_tool", arguments='{"location": "x"}')
                    ],
                )
            ]
        ),
        final_response("Sorry."),
    ]
    agent = Agent(client=chat_client_base, tools=[broken_tool], middleware=[create_agent_hooks_middleware([guard])])

    response = await agent.run("run the broken tool")

    assert response.text == "Sorry."
    post_tool = guard.contexts_for("post_tool_call")[0]
    assert post_tool["tool_result"]["is_error"] is True
    # Only the exception type name crosses the boundary (§6.3/§14).
    assert post_tool["tool_result"]["value"] == "RuntimeError"
    assert "secret" not in str(post_tool)


@requires_sdk
async def test_interceptor_crash_fails_closed_and_halts_run(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([CrashingGuard("post_tool_call")], record_sink=records.append)],
    )

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("get the weather")

    assert exc_info.value.result.verdict.reason == "host_error:interceptor_failed"
    # The tool ran, but the enforcement layer failed: the run halted fail-closed and
    # the shutdown record still closed the trail.
    assert points(records)[-1] == "agent_shutdown"


@requires_sdk
async def test_interceptor_crash_at_tool_seam_fails_closed_streaming(chat_client_base: MockBaseChatClient) -> None:
    # The streaming twin of the halt above: the tool-seam host_error block travels the
    # function-invocation loop as MiddlewareFailure and is surfaced to the stream
    # consumer as the InterceptionBlocked itself — one deny surface at every seam.
    records: list[InterceptionRecord] = []
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(
                contents=[
                    Content.from_function_call(
                        call_id="call_1", name="weather_tool", arguments='{"location": "Seattle"}'
                    )
                ],
                role="assistant",
                finish_reason="tool_calls",
            )
        ],
    ]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([CrashingGuard("post_tool_call")], record_sink=records.append)],
    )

    updates: list[AgentResponseUpdate] = []
    with pytest.raises(InterceptionBlocked) as exc_info:
        async for update in agent.run("get the weather", stream=True):
            updates.append(update)

    assert exc_info.value.result.verdict.reason == "host_error:interceptor_failed"
    assert updates == []  # nothing egressed before the halt
    assert points(records)[-1] == "agent_shutdown"


@requires_sdk
async def test_tool_seam_block_exception_chain_is_acyclic(chat_client_base: MockBaseChatClient) -> None:
    # Re-raising the InterceptionBlocked with the transport wrapper's back-links
    # intact would make the two exceptions each other's cause/context — a chain
    # cycle every __cause__/__context__ walker would have to guard against. The
    # unwrap must detach the wrapper first, keeping both exceptions visible in a
    # finite traceback.
    import traceback

    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([CrashingGuard("post_tool_call")])],
    )

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("get the weather")

    block = exc_info.value
    seen: set[int] = set()
    node: BaseException | None = block
    while node is not None:
        assert id(node) not in seen, "exception chain contains a cycle"
        seen.add(id(node))
        # Follow the chain the way traceback rendering does.
        node = node.__cause__ if (node.__cause__ is not None or node.__suppress_context__) else node.__context__

    formatted = "".join(traceback.format_exception(type(block), block, block.__traceback__))
    assert "InterceptionBlocked" in formatted
    # The loop-transport wrapper stays visible as context, acyclically.
    assert "failed closed" in formatted


@requires_sdk
async def test_third_party_middleware_failure_is_bracketed_and_propagates(
    chat_client_base: MockBaseChatClient,
) -> None:
    # A MiddlewareFailure raised by another (inner) function middleware is not
    # agent-hooks' own halt: the tool bracket still closes with is_error=True (only
    # the exception type name crosses the boundary) and the failure itself propagates
    # to the caller un-unwrapped.
    class InnerEnforcement(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            raise MiddlewareFailure("inner enforcement denied")

    guard = AllowGuard()
    records: list[InterceptionRecord] = []
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([guard], record_sink=records.append), InnerEnforcement()],
    )

    with pytest.raises(MiddlewareFailure, match="inner enforcement denied"):
        await agent.run("get the weather")

    assert weather_tool_calls == []
    post_tool = guard.contexts_for("post_tool_call")[0]
    assert post_tool["tool_result"]["is_error"] is True
    assert post_tool["tool_result"]["value"] == "MiddlewareFailure"
    assert points(records)[-1] == "agent_shutdown"


@requires_sdk
async def test_third_party_crafted_interception_cause_is_not_unwrapped(chat_client_base: MockBaseChatClient) -> None:
    # Adversarial probe: only this feature's own tagged tool-seam halts authorize
    # unwrapping the chained InterceptionBlocked at the run boundary. A third-party
    # MiddlewareFailure whose __cause__ is a crafted InterceptionBlocked must surface
    # AS the MiddlewareFailure — otherwise untrusted middleware could launder an
    # attacker-shaped interception record into this feature's audit-bearing deny
    # surface.
    from agent_hooks import EnforcementMode, InterceptionPoint

    crafted = InterceptionBlocked(
        InterceptionRecord(
            interception_point=InterceptionPoint.PRE_TOOL_CALL,
            mode=EnforcementMode.ENFORCE,
            verdict=Verdict.deny(reason="forged_deny"),
            input_identity=None,
            enforced_identity=None,
        )
    )

    class Laundering(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            raise MiddlewareFailure("third-party failure") from crafted

    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([AllowGuard()]), Laundering()],
    )

    with pytest.raises(MiddlewareFailure, match="third-party failure"):
        await agent.run("get the weather")

    assert weather_tool_calls == []


@requires_sdk
async def test_inner_termination_re_raises_through_after_bracketing(chat_client_base: MockBaseChatClient) -> None:
    # Pins the trailing `raise termination` in the function middleware: an inner
    # short-circuit is bracketed (post_tool_call over the substituted result) and then
    # still propagates as a short-circuit — outer middleware post-call_next code is
    # skipped and the loop stops without another model call.
    outer_events: list[str] = []

    class Outer(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            outer_events.append("before")
            await call_next()
            outer_events.append("after")  # must be skipped by the re-raised termination

    class InnerShortCircuit(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            context.result = "substituted"
            raise MiddlewareTermination("stop")

    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[Outer(), create_agent_hooks_middleware([guard]), InnerShortCircuit()],
    )

    response = await agent.run("get the weather")

    assert outer_events == ["before"]
    assert weather_tool_calls == []
    assert chat_client_base.call_count == 1
    # The substituted result was bracketed before the short-circuit propagated.
    post_tool = guard.contexts_for("post_tool_call")[0]
    assert post_tool["tool_result"]["value"] == "substituted"
    results = [
        content for message in response.messages for content in message.contents if content.type == "function_result"
    ]
    assert len(results) == 1


@requires_sdk
async def test_interceptor_crash_at_input_fails_closed(chat_client_base: MockBaseChatClient) -> None:
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([CrashingGuard("input")])])

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("hello")

    assert exc_info.value.result.verdict.reason == "host_error:interceptor_failed"
    assert chat_client_base.call_count == 0


@requires_sdk
async def test_streaming_requires_no_partial_enforcement_on_error(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([CrashingGuard("output")], record_sink=records.append)],
    )

    updates: list[AgentResponseUpdate] = []
    with pytest.raises(InterceptionBlocked):
        async for update in agent.run("hello", stream=True):
            updates.append(update)

    assert updates == []
    assert points(records)[-1] == "agent_shutdown"


# endregion

# region Concurrency isolation


@requires_sdk
async def test_concurrent_runs_are_isolated(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base, middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records.append)]
    )

    await asyncio.gather(agent.run("first"), agent.run("second"))

    sessions: dict[str, list[InterceptionRecord]] = {}
    for record in records:
        sessions.setdefault(record.session_id, []).append(record)
    # Two runs, two independent sessions with complete, gapless sequences each.
    assert len(sessions) == 2
    for session_records in sessions.values():
        assert points(session_records) == [
            "agent_startup",
            "input",
            "pre_model_call",
            "post_model_call",
            "output",
            "agent_shutdown",
        ]
        assert [record.sequence for record in session_records] == list(range(len(session_records)))


# endregion

# region Session scoping and modes


@requires_sdk
async def test_host_owned_session_spans_runs(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    emitter = InterceptionEmitter()
    emitter.register(AllowGuard())
    emitter.set_record_sink(records.append)
    builder = AgentContextBuilder(agent_id="host-agent", framework="agent-framework", session_id="session-1")
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware_from_emitter(emitter, builder)])

    # The host owns the session boundaries.
    await emitter.emit(builder.agent_startup(tools_registered=[]))
    await agent.run("first turn")
    await agent.run("second turn")
    await emitter.emit(builder.agent_shutdown(reason="completed"))

    assert points(records) == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]
    # One session: a single id and one monotonically increasing sequence across runs.
    assert {record.session_id for record in records} == {"session-1"}
    assert [record.sequence for record in records] == list(range(len(records)))


@requires_sdk
async def test_liftable_deny_is_resolved_through_the_approval_seam(chat_client_base: MockBaseChatClient) -> None:
    from agent_hooks import ApprovalOutcome, ApprovalRequest, ApprovalResolution

    class ApproveAll:
        def resolve(self, request: ApprovalRequest) -> ApprovalResolution:
            return ApprovalResolution(
                outcome=ApprovalOutcome.APPROVE,
                context_identity=request.context_identity,
                verdict=ALLOW,
            )

    records: list[InterceptionRecord] = []
    guard = PointGuard("pre_tool_call", Verdict.escalate(reason="needs_approval"))
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([guard], resolver=ApproveAll(), record_sink=records.append)],
    )

    response = await agent.run("get the weather")

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]  # the lifted deny let the tool run
    lifted = [record for record in records if record.resolved_by == "approval"]
    assert len(lifted) == 1
    assert lifted[0].interception_point.value == "pre_tool_call"


@requires_sdk
async def test_evaluate_only_records_but_never_blocks(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = PointGuard("pre_tool_call", Verdict.deny(reason="would_block"))
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([guard], mode="evaluate_only", record_sink=records.append)],
    )

    response = await agent.run("get the weather")

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]  # evaluate_only never blocks
    deny_records = [record for record in records if record.verdict.decision.value == "deny"]
    assert len(deny_records) == 1
    assert deny_records[0].mode.value == "evaluate_only"


def _bundle_member(bundle: MiddlewareBundle, suffix: str) -> Any:
    """Reach into a bundle's private members (tests only) to simulate a broken install."""
    return next(
        member
        for member in bundle._middleware  # pyright: ignore[reportPrivateUsage]
        if type(member).__name__.endswith(suffix)
    )


@requires_sdk
async def test_chat_seam_without_run_state_fails_closed(chat_client_base: MockBaseChatClient) -> None:
    # The bundle makes a partial install impossible through the public API; this
    # exercises the internal defense directly: the private chat middleware invoked
    # without an active agent-hooks run (its agent sibling never ran) must fail
    # closed, not silently skip enforcement.
    bundle = create_agent_hooks_middleware([AllowGuard()])
    chat_client_base.chat_middleware = [_bundle_member(bundle, "ChatMiddleware")]

    with pytest.raises(MiddlewareException, match="without an active agent-hooks run"):
        await chat_client_base.get_response([Message(role="user", contents=["hi"])])


# endregion

# region Middleware short-circuits (MiddlewareTermination) are guarded


class AgentShortCircuit(AgentMiddleware):
    """Framework-documented short-circuit pattern: substitute a result and terminate."""

    def __init__(self, result: Any) -> None:
        self._result = result

    async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
        context.result = self._result
        raise MiddlewareTermination("cached")


class ChatShortCircuit(ChatMiddleware):
    def __init__(self, result: Any) -> None:
        self._result = result

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        context.result = self._result
        raise MiddlewareTermination("cached")


class FunctionShortCircuit(FunctionMiddleware):
    def __init__(self, result: Any) -> None:
        self._result = result

    async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
        context.result = self._result
        raise MiddlewareTermination("cached tool result")


def _cached_agent_stream(text: str) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
    async def _updates() -> AsyncIterable[AgentResponseUpdate]:
        yield AgentResponseUpdate(contents=[Content.from_text(text)], role="assistant")

    return ResponseStream(_updates(), finalizer=AgentResponse.from_updates)


@requires_sdk
async def test_agent_seam_short_circuit_result_is_guarded(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    substituted = AgentResponse(messages=[Message(role="assistant", contents=["cached payload"])])
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware([AllowGuard()], record_sink=records.append),
            AgentShortCircuit(substituted),
        ],
    )

    response = await agent.run("hello")

    assert response.text == "cached payload"
    assert chat_client_base.call_count == 0
    # The substituted result egressed, so it passed the output point.
    assert points(records) == ["agent_startup", "input", "output", "agent_shutdown"]


@requires_sdk
async def test_agent_seam_short_circuit_result_can_be_denied(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("output", Verdict.deny(reason="egress_blocked"))
    substituted = AgentResponse(messages=[Message(role="assistant", contents=["cached payload"])])
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([guard]), AgentShortCircuit(substituted)],
    )

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("hello")

    assert exc_info.value.result.verdict.reason == "egress_blocked"


@requires_sdk
async def test_chat_seam_short_circuit_result_is_guarded(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    substituted = ChatResponse(messages=[Message(role="assistant", contents=["cached model reply"])])
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware([AllowGuard()], record_sink=records.append),
            ChatShortCircuit(substituted),
        ],
    )

    response = await agent.run("hello")

    assert response.text == "cached model reply"
    assert chat_client_base.call_count == 0
    # The substituted model reply still passed post_model_call (and output).
    assert points(records) == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]


@requires_sdk
async def test_chat_seam_short_circuit_result_can_be_denied(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("post_model_call", Verdict.deny(reason="response_blocked"))
    substituted = ChatResponse(messages=[Message(role="assistant", contents=["cached model reply"])])
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([guard]), ChatShortCircuit(substituted)],
    )

    with pytest.raises(InterceptionBlocked) as exc_info:
        await agent.run("hello")

    assert exc_info.value.result.verdict.reason == "response_blocked"
    assert chat_client_base.call_count == 0


@requires_sdk
async def test_streaming_short_circuit_stream_is_guarded(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware([AllowGuard()], record_sink=records.append),
            AgentShortCircuit(_cached_agent_stream("cached stream")),
        ],
    )

    updates: list[AgentResponseUpdate] = []
    async for update in agent.run("hello", stream=True):
        updates.append(update)

    assert "".join(update.text for update in updates) == "cached stream"
    assert chat_client_base.call_count == 0
    assert points(records) == ["agent_startup", "input", "output", "agent_shutdown"]


@requires_sdk
async def test_streaming_short_circuit_deny_releases_nothing(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("output", Verdict.deny(reason="egress_blocked"))
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([guard]), AgentShortCircuit(_cached_agent_stream("cached stream"))],
    )

    updates: list[AgentResponseUpdate] = []
    with pytest.raises(InterceptionBlocked):
        async for update in agent.run("hello", stream=True):
            updates.append(update)

    assert updates == []


@requires_sdk
async def test_streaming_short_circuit_without_result_closes_trail(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records.append), AgentShortCircuit(None)],
    )

    updates: list[AgentResponseUpdate] = []
    async for update in agent.run("hello", stream=True):
        updates.append(update)

    assert updates == []  # nothing egressed
    assert points(records) == ["agent_startup", "input", "agent_shutdown"]


@requires_sdk
async def test_function_seam_foreign_termination_is_bracketed(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[
            create_agent_hooks_middleware({"allow": guard}, record_sink=records.append),
            FunctionShortCircuit({"substituted": "tool result"}),
        ],
    )

    response = await agent.run("get the weather")

    assert weather_tool_calls == []  # the terminator pre-empted the tool
    # The substituted result entered the transcript, so it was bracketed.
    post_tool = guard.contexts_for("post_tool_call")[0]
    assert post_tool["tool_result"]["value"] == {"substituted": "tool result"}
    assert "post_tool_call" in points(records)
    transcript = str([content.result for message in response.messages for content in message.contents])
    assert "substituted" in transcript


@requires_sdk
async def test_post_tool_call_checks_termination_exception_payload(chat_client_base: MockBaseChatClient) -> None:
    @tool(approval_mode="never_require")
    def stop() -> str:
        raise MiddlewareTermination(result=Content.from_text("unchecked"))

    guard = AllowGuard()
    script_turns(chat_client_base, [call("c1", "stop")], stream=False)
    agent = Agent(client=chat_client_base, tools=[stop], middleware=[create_agent_hooks_middleware([guard])])

    response = await agent.run("stop")

    assert guard.contexts_for("post_tool_call")[0]["tool_result"]["value"] == "unchecked"
    assert response.messages[-1].contents[0].result == "unchecked"


@requires_sdk
async def test_function_seam_foreign_termination_result_can_be_denied(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard("post_tool_call", Verdict.deny(reason="result_blocked"))
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([guard]), FunctionShortCircuit({"substituted": "tool result"})],
    )

    response = await agent.run("get the weather")

    transcript = str([content.result for message in response.messages for content in message.contents])
    assert "substituted" not in transcript  # the denied substitution never entered the transcript
    assert "result_blocked" in transcript


# endregion

# region Fail-closed write-back and enforcement failures


@requires_sdk
async def test_pre_tool_call_transform_to_non_object_fails_closed(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "pre_tool_call",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target", value="oops")),
    )
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(client=chat_client_base, tools=[weather_tool], middleware=[create_agent_hooks_middleware([guard])])

    with pytest.raises(MiddlewareException, match="arguments object"):
        await agent.run("get the weather")

    assert weather_tool_calls == []  # the tool never ran with unapproved arguments


@requires_sdk
async def test_input_role_transform_is_written_back(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "input",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.role", value="system")),
    )
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])
    message = Message(role="user", contents=["hello"])

    await agent.run([message])

    assert message.role == "system"


@requires_sdk
async def test_multi_message_input_role_transform_fails_closed(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "input",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.role", value="system")),
    )
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    with pytest.raises(MiddlewareException, match="cannot be written back"):
        await agent.run([Message(role="user", contents=["one"]), Message(role="user", contents=["two"])])

    assert chat_client_base.call_count == 0


@requires_sdk
async def test_non_string_finish_reason_transform_fails_closed(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "post_model_call",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.finish_reason", value=42)),
    )
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([guard])])

    with pytest.raises(MiddlewareException, match="finish_reason a string"):
        await agent.run("hello")


@requires_sdk
async def test_enforcement_failure_at_function_seam_halts_run(chat_client_base: MockBaseChatClient) -> None:
    from unittest.mock import patch

    from agent_framework._agent_hooks import _ToolResultCodec

    records: list[InterceptionRecord] = []
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records.append)],
    )

    session = agent.create_session()
    # An unexpected failure inside the enforcement layer itself (here: a projection
    # bug simulated by patching the tool-result codec) must halt the run, not degrade
    # into a tool error that lets the run continue unaudited.
    with (
        patch.object(_ToolResultCodec, "to_wire", side_effect=RuntimeError("projection bug")),
        pytest.raises(MiddlewareException, match="post_tool_call enforcement failed"),
    ):
        await agent.run("get the weather", session=session)

    assert weather_tool_calls == ["Seattle"]  # the tool ran; the enforcement layer failed after
    assert settlement_record_results(session) == [
        (
            "call_1",
            "Error: Tool execution was aborted by middleware before a result was produced.",
            "FunctionInvocationError",
        )
    ]
    assert points(records)[-1] == "agent_shutdown"  # the record trail is closed


# endregion

# region Partial installs fail closed


@requires_sdk
async def test_function_seam_without_run_state_blocks_tool(chat_client_base: MockBaseChatClient) -> None:
    # The bundle makes a partial install impossible through the public API; this
    # exercises the internal defense directly: the private function middleware invoked
    # without an active agent-hooks run must never dispatch the tool. The run aborts
    # loudly through the loop's fail-closed escape (MiddlewareFailure).
    bundle = create_agent_hooks_middleware([AllowGuard()])
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[_bundle_member(bundle, "FunctionMiddleware")],
    )

    with pytest.raises(MiddlewareFailure, match="without an active agent-hooks run"):
        await agent.run("get the weather")

    # The tool is never dispatched and the loop stops instead of continuing.
    assert weather_tool_calls == []
    assert chat_client_base.call_count == 1


@requires_sdk
async def test_bundle_passed_to_chat_client_call_raises_instead_of_dropping_the_gate(
    chat_client_base: MockBaseChatClient,
) -> None:
    # The chat-client middleware seam installs only chat and function middleware; the
    # bundle's agent member carries the output gate and the deny surface, so silently
    # dropping it would install partial enforcement. The seam must raise instead.
    bundle = create_agent_hooks_middleware([AllowGuard()])
    with pytest.raises(MiddlewareException, match="cannot be partially installed"):
        chat_client_base.get_response([Message(role="user", contents=["hi"])], middleware=cast("Any", [bundle]))


@requires_sdk
async def test_bundle_passed_to_chat_client_constructor_raises_instead_of_dropping_the_gate() -> None:
    from agent_framework._tools import FunctionInvocationLayer

    bundle = create_agent_hooks_middleware([AllowGuard()])
    with pytest.raises(MiddlewareException, match="cannot be partially installed"):
        FunctionInvocationLayer(middleware=cast("Any", [bundle]))


@requires_sdk
async def test_fresh_bundle_per_run_is_not_conflated_by_pipeline_caching(chat_client_base: MockBaseChatClient) -> None:
    # The agent middleware pipeline is cached and compared with ==; the bundle members
    # must keep identity semantics so a field-equal fresh bundle on the next run is not
    # conflated with the cached one (which would bind run state to the wrong bundle).
    from agent_framework._middleware import categorize_middleware

    guard = AllowGuard()
    agent = Agent(client=chat_client_base)

    first = await agent.run("one", middleware=[create_agent_hooks_middleware([guard])])
    second = await agent.run("two", middleware=[create_agent_hooks_middleware([guard])])

    assert first.text == "test response - one"
    assert second.text == "test response - two"
    # Identity semantics: fresh bundles' members never compare equal, and stay hashable.
    members_a = categorize_middleware([create_agent_hooks_middleware([guard])])
    members_b = categorize_middleware([create_agent_hooks_middleware([guard])])
    for category in ("agent", "chat", "function"):
        assert members_a[category][0] != members_b[category][0]  # type: ignore[literal-required]
        assert isinstance(hash(members_a[category][0]), int)  # type: ignore[literal-required]


@requires_sdk
async def test_stacked_trios_fail_loudly(chat_client_base: MockBaseChatClient) -> None:
    records_a: list[InterceptionRecord] = []
    records_b: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware([AllowGuard()], record_sink=records_a.append),
            create_agent_hooks_middleware([AllowGuard()], record_sink=records_b.append),
        ],
    )

    # Two trios on one agent would silently bind half the seams to the wrong emitter;
    # that must be a loud failure, never a silent partial enforcement.
    with pytest.raises(MiddlewareException, match="owned by a different"):
        await agent.run("hello")

    assert chat_client_base.call_count == 0
    # Neither trio recorded any model/tool points (nothing misbound before the halt),
    # and both trails were closed.
    for records in (records_a, records_b):
        assert set(points(records)) <= {"agent_startup", "input", "agent_shutdown"}
        assert points(records)[-1] == "agent_shutdown"


@requires_sdk
async def test_nested_agents_with_their_own_trios_stay_isolated(chat_client_base: MockBaseChatClient) -> None:
    records_outer: list[InterceptionRecord] = []
    records_inner: list[InterceptionRecord] = []
    inner_client = MockBaseChatClient()
    inner_agent = Agent(
        client=inner_client,
        name="inner",
        middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records_inner.append)],
    )

    @tool(approval_mode="never_require")
    async def ask_inner(question: str) -> str:
        """Delegate a question to the inner agent."""
        response = await inner_agent.run(question)
        return response.text

    chat_client_base.run_responses = [
        ChatResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_function_call(call_id="c8", name="ask_inner", arguments='{"question": "hi"}')
                    ],
                )
            ]
        ),
        final_response(),
    ]
    outer_agent = Agent(
        client=chat_client_base,
        name="outer",
        tools=[ask_inner],
        middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records_outer.append)],
    )

    response = await outer_agent.run("go ask the inner agent")

    # Each agent's own trio guards its own run: the inner run (executed inside the
    # outer tool call) binds to the inner emitter and restores the outer state after.
    assert response.text == "Final response"
    assert points(records_outer) == FULL_TOOL_RUN_POINTS
    assert points(records_inner) == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]
    assert {record.session_id for record in records_outer}.isdisjoint(record.session_id for record in records_inner)


# endregion

# region Streaming setup failures and unguardable results


@requires_sdk
async def test_streaming_setup_failure_still_closes_trail(chat_client_base: MockBaseChatClient) -> None:
    class Boom(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            raise RuntimeError("boom")

    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records.append), Boom()],
    )

    updates: list[AgentResponseUpdate] = []
    with pytest.raises(RuntimeError, match="boom"):
        async for update in agent.run("hello", stream=True):
            updates.append(update)

    assert updates == []
    assert points(records) == ["agent_startup", "input", "agent_shutdown"]


@requires_sdk
async def test_unguardable_run_result_fails_closed(chat_client_base: MockBaseChatClient) -> None:
    class BadResult(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()
            context.result = cast(Any, "plain string")

    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware([AllowGuard()]), BadResult()])

    with pytest.raises(MiddlewareException, match="cannot guard a run result"):
        await agent.run("hello")


@requires_sdk
async def test_unguardable_chat_result_fails_closed(chat_client_base: MockBaseChatClient) -> None:
    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([AllowGuard()]), ChatShortCircuit(cast(Any, "plain string"))],
    )

    with pytest.raises(MiddlewareException, match="cannot guard a chat result"):
        await agent.run("hello")


# endregion

# region Persistence is gated behind verdicts


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_denied_output_never_becomes_durable_history(streaming: bool) -> None:
    from agent_framework import AgentSession, InMemoryHistoryProvider

    client = MockBaseChatClient()
    provider = InMemoryHistoryProvider()
    session = AgentSession()
    guard = PointGuard("output", Verdict.deny(reason="egress_blocked"))
    agent = Agent(client=client, context_providers=[provider], middleware=[create_agent_hooks_middleware([guard])])

    with pytest.raises(InterceptionBlocked):
        if streaming:
            async for _ in agent.run("hello there", session=session, stream=True):
                pass
        else:
            await agent.run("hello there", session=session)

    # The verdict preceded durability: nothing (input or response) was persisted.
    stored = session.state.get(provider.source_id, {}).get("messages", [])
    assert stored == []


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_transformed_output_is_persisted_post_transform(streaming: bool) -> None:
    from agent_framework import AgentSession, InMemoryHistoryProvider

    client = MockBaseChatClient()
    provider = InMemoryHistoryProvider()
    session = AgentSession()
    guard = PointGuard(
        "output",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.content", value="[redacted]")),
    )
    agent = Agent(client=client, context_providers=[provider], middleware=[create_agent_hooks_middleware([guard])])

    if streaming:
        stream = agent.run("hello there", session=session, stream=True)
        async for _ in stream:
            pass
    else:
        await agent.run("hello there", session=session)

    # History stores the redacted response, never the unredacted original.
    stored = cast("list[Message]", session.state[provider.source_id]["messages"])
    stored_texts = [message.text for message in stored]
    assert "[redacted]" in stored_texts
    assert not any("test response" in text for text in stored_texts)


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_denied_response_never_persists_per_service_call(streaming: bool) -> None:
    from agent_framework import AgentSession, InMemoryHistoryProvider

    client = MockBaseChatClient()
    provider = InMemoryHistoryProvider()
    session = AgentSession()
    session.state[provider.source_id] = {"messages": []}
    guard = PointGuard("post_model_call", Verdict.deny(reason="response_blocked"))
    agent = Agent(
        client=client,
        context_providers=[provider],
        require_per_service_call_history_persistence=True,
        middleware=[create_agent_hooks_middleware([guard])],
    )

    with pytest.raises(InterceptionBlocked):
        if streaming:
            async for _ in agent.run("hi", session=session, stream=True):
                pass
        else:
            await agent.run("hi", session=session)

    # The per-service-call persist was deferred behind the post_model_call verdict
    # and dropped on deny: the denied response is not durable and cannot reload.
    assert session.state[provider.source_id]["messages"] == []


@requires_sdk
async def test_per_service_call_persistence_still_persists_on_allow() -> None:
    from agent_framework import AgentSession, InMemoryHistoryProvider

    client = MockBaseChatClient()
    provider = InMemoryHistoryProvider()
    session = AgentSession()
    session.state[provider.source_id] = {"messages": []}
    agent = Agent(
        client=client,
        context_providers=[provider],
        require_per_service_call_history_persistence=True,
        middleware=[create_agent_hooks_middleware([AllowGuard()])],
    )

    await agent.run("hi", session=session)

    stored = cast("list[Message]", session.state[provider.source_id]["messages"])
    assert [message.text for message in stored] == ["hi", "test response - hi"]


def _sub_agent_call_response(task: str, call_id: str) -> ChatResponse:
    """An outer-model response that calls the ``sub`` sub-agent tool."""
    return ChatResponse(
        messages=[
            Message(
                role="assistant",
                contents=[Content.from_function_call(call_id=call_id, name="sub", arguments=f'{{"task": "{task}"}}')],
            )
        ]
    )


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_outer_deny_never_drops_permitted_nested_run_history(streaming: bool) -> None:
    # An unhooked sub-agent run (as_tool, session shared with the parent) owns its own
    # persistence: it must land inline at the inner run's boundary, not defer into the
    # outer gate's pending list where an outer output deny would silently drop it.
    from agent_framework import AgentSession, InMemoryHistoryProvider

    inner_provider = InMemoryHistoryProvider(source_id="inner_history")
    session = AgentSession()
    sub_agent = Agent(client=MockBaseChatClient(), name="sub", context_providers=[inner_provider])

    outer_client = MockBaseChatClient()
    if streaming:
        outer_client.streaming_responses = [
            [
                ChatResponseUpdate(
                    contents=[
                        Content.from_function_call(call_id="c1", name="sub", arguments='{"task": "look this up"}')
                    ],
                    role="assistant",
                    finish_reason="tool_calls",
                )
            ],
            [ChatResponseUpdate(contents=[Content.from_text("outer summary")], role="assistant", finish_reason="stop")],
        ]
    else:
        outer_client.run_responses = [_sub_agent_call_response("look this up", "c1"), final_response("outer summary")]
    outer_agent = Agent(
        client=outer_client,
        name="outer",
        tools=[sub_agent.as_tool(propagate_session=True)],  # ty: ignore[deprecated]
        middleware=[create_agent_hooks_middleware([PointGuard("output", Verdict.deny(reason="egress_blocked"))])],
    )

    with pytest.raises(InterceptionBlocked):
        if streaming:
            async for _ in outer_agent.run("go delegate", session=session, stream=True):
                pass
        else:
            await outer_agent.run("go delegate", session=session)

    # The fully-permitted inner history is durable despite the outer deny...
    # (as_tool always runs the sub-agent streaming; the mock streams "update - ...")
    inner_stored = cast("list[Message]", session.state["inner_history"]["messages"])
    assert [message.text for message in inner_stored] == ["look this up", "update - look this up"]
    # ...while the denied outer run's own history was dropped with the outer gate.
    outer_stored = cast("list[Message]", session.state.get("in_memory", {}).get("messages", []))
    assert outer_stored == []


@requires_sdk
async def test_second_sub_agent_call_in_one_outer_run_reads_fresh_history() -> None:
    # Two sequential calls to the same sub-agent within one hooked outer run: the
    # second call must load the history the first call persisted (inline at the inner
    # run boundary), not a stale pre-first-call snapshot.
    from agent_framework import AgentSession, InMemoryHistoryProvider

    inner_requests: list[list[str]] = []

    class CaptureInnerRequests(ChatMiddleware):
        async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
            inner_requests.append([message.text for message in context.messages])
            await call_next()

    inner_provider = InMemoryHistoryProvider(source_id="inner_history")
    session = AgentSession()
    sub_agent = Agent(
        client=MockBaseChatClient(),
        name="sub",
        context_providers=[inner_provider],
        middleware=[CaptureInnerRequests()],
    )

    outer_client = MockBaseChatClient()
    outer_client.run_responses = [
        _sub_agent_call_response("task one", "c1"),
        _sub_agent_call_response("task two", "c2"),
        final_response("outer summary"),
    ]
    outer_agent = Agent(
        client=outer_client,
        name="outer",
        tools=[sub_agent.as_tool(propagate_session=True)],  # ty: ignore[deprecated]
        middleware=[create_agent_hooks_middleware([AllowGuard()])],
    )

    response = await outer_agent.run("go delegate twice", session=session)

    assert response.text == "outer summary"
    assert inner_requests[0] == ["task one"]
    # The second inner model call sees the first call's persisted exchange.
    # (as_tool always runs the sub-agent streaming; the mock streams "update - ...")
    assert inner_requests[1] == ["task one", "update - task one", "task two"]


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
@pytest.mark.parametrize("when", ["before_call_next", "after_call_next"])
async def test_middleware_initiated_sub_agent_history_survives_outer_deny(streaming: bool, when: str) -> None:
    # Nested runs are not limited to the tool seam: user agent middleware below the
    # bundle can run a sub-agent directly inside the gated section. That run owns its
    # own persistence, so it must land inline at the inner run boundary (run-identity
    # ownership), never defer into the outer gate where an outer deny would drop it.
    from agent_framework import AgentSession, InMemoryHistoryProvider

    inner_provider = InMemoryHistoryProvider(source_id="inner_history")
    session = AgentSession()
    sub_agent = Agent(client=MockBaseChatClient(), name="sub", context_providers=[inner_provider])

    class DelegatingMiddleware(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            if when == "before_call_next":
                await sub_agent.run("delegated task", session=session)
            await call_next()
            if when == "after_call_next":
                await sub_agent.run("delegated task", session=session)

    outer_agent = Agent(
        client=MockBaseChatClient(),
        name="outer",
        middleware=[
            create_agent_hooks_middleware([PointGuard("output", Verdict.deny(reason="egress_blocked"))]),
            DelegatingMiddleware(),
        ],
    )

    with pytest.raises(InterceptionBlocked):
        if streaming:
            async for _ in outer_agent.run("go delegate", session=session, stream=True):
                pass
        else:
            await outer_agent.run("go delegate", session=session)

    # The middleware-initiated run's fully-permitted history is durable...
    inner_stored = cast("list[Message]", session.state["inner_history"]["messages"])
    assert [message.text for message in inner_stored] == ["delegated task", "test response - delegated task"]
    # ...while the denied outer run's own history was dropped with the outer gate.
    outer_stored = cast("list[Message]", session.state.get("in_memory", {}).get("messages", []))
    assert outer_stored == []


@requires_sdk
async def test_custom_run_loop_agent_nested_sub_agent_persists_inline() -> None:
    # GitHubCopilotAgent-shaped composition: a hookable agent (AgentMiddlewareLayer in
    # its MRO) whose fully custom run loop invokes tools directly via
    # FunctionTool.invoke — never passing the framework's function-invocation seam.
    # The nested core-agent run stamps its own identity, so its permitted history
    # persists inline even though the outer gate never binds (the custom loop never
    # adopts the claim); the custom outer run's own persistence stays gated
    # fail-closed and is dropped on the outer deny.
    from agent_framework import AgentSession, BaseAgent, ContextProvidersMixin, InMemoryHistoryProvider, SessionContext
    from agent_framework._middleware import AgentMiddlewareLayer

    inner_provider = InMemoryHistoryProvider(source_id="inner_history")
    outer_provider = InMemoryHistoryProvider(source_id="outer_history")
    session = AgentSession()
    sub_agent = Agent(client=MockBaseChatClient(), name="sub", context_providers=[inner_provider])
    sub_tool = sub_agent.as_tool(propagate_session=True)  # ty: ignore[deprecated]

    class CustomLoopRawAgent(ContextProvidersMixin, BaseAgent):
        def run(  # type: ignore[override]
            self,
            messages: Any = None,
            *,
            stream: bool = False,
            session: Any = None,
            **kwargs: Any,
        ) -> Any:
            assert not stream

            async def _run() -> AgentResponse[Any]:
                # The custom loop invokes the sub-agent tool directly, bypassing
                # _execute_single_function_call (like GitHubCopilotAgent's loop).
                tool_context = FunctionInvocationContext(
                    function=sub_tool,
                    arguments={"task": "delegated task"},
                    session=session,
                    parent_service_session_state_keys=(),
                )
                await sub_tool.invoke(arguments={"task": "delegated task"}, context=tool_context)
                response: AgentResponse[Any] = AgentResponse(
                    messages=[Message(role="assistant", contents=["custom outer answer"])]
                )
                session_context = SessionContext(
                    session_id=session.session_id if session is not None else None,
                    input_messages=[Message(role="user", contents=["go delegate"])],
                )
                session_context._response = response  # pyright: ignore[reportPrivateUsage]
                await self._run_after_providers(session=session, context=session_context)
                return response

            return _run()

    class CustomLoopAgent(  # type: ignore[misc]  # ty: ignore[incompatible-method-override]  # same shape as GitHubCopilotAgent
        AgentMiddlewareLayer, CustomLoopRawAgent
    ):
        pass

    outer_agent = CustomLoopAgent(
        name="outer",
        context_providers=[outer_provider],
        middleware=[create_agent_hooks_middleware([PointGuard("output", Verdict.deny(reason="egress_blocked"))])],
    )

    with pytest.raises(InterceptionBlocked):
        await cast("Any", outer_agent).run("go delegate", session=session)

    # The nested sub-agent's permitted history persisted inline (as_tool streams the
    # sub-agent; the mock streams "update - ...")...
    inner_stored = cast("list[Message]", session.state["inner_history"]["messages"])
    assert [message.text for message in inner_stored] == ["delegated task", "update - delegated task"]
    # ...while the denied custom outer run's own history stayed gated and was dropped.
    assert session.state.get("outer_history", {}).get("messages", []) == []


class _FlakyOnceClient(MockBaseChatClient):
    """Fails the first model call (both shapes), then behaves like the mock."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._failed_once = False

    def _inner_get_response(self, **kwargs: Any) -> Any:
        if not self._failed_once:
            self._failed_once = True
            if kwargs.get("stream"):

                async def _boom() -> AsyncIterable[ChatResponseUpdate]:
                    raise RuntimeError("attempt 1 failed")
                    yield  # pragma: no cover  # pyright: ignore[reportUnreachable]

                return ResponseStream(_boom())

            async def _fail() -> ChatResponse:
                raise RuntimeError("attempt 1 failed")

            return _fail()
        return super()._inner_get_response(**kwargs)  # pyright: ignore[reportCallIssue]


class _RetryOnceMiddleware(AgentMiddleware):
    """The documented retry pattern: catch a failing attempt and re-invoke call_next()."""

    async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
        if not context.stream:
            try:
                await call_next()
            except RuntimeError:
                context.result = None
                await call_next()
            return
        await call_next()
        stream = cast("ResponseStream[AgentResponseUpdate, AgentResponse[Any]]", context.result)
        try:
            await stream.get_final_response()
        except RuntimeError:
            context.result = None
            await call_next()


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_retried_run_denied_output_never_becomes_durable(streaming: bool) -> None:
    # A retrying middleware re-invokes call_next(): attempt 2 runs with a fresh
    # identity adopted through the same gate ticket. The gate must accept every
    # adopted identity — pinning the first attempt's identity would let attempt 2's
    # persistence run inline BEFORE the output verdict, making the denied response
    # durable (fail-open).
    from agent_framework import AgentSession, InMemoryHistoryProvider

    provider = InMemoryHistoryProvider()
    session = AgentSession()
    agent = Agent(
        client=_FlakyOnceClient(),
        name="retried",
        context_providers=[provider],
        middleware=[
            create_agent_hooks_middleware([PointGuard("output", Verdict.deny(reason="egress_blocked"))]),
            _RetryOnceMiddleware(),
        ],
    )

    with pytest.raises(InterceptionBlocked):
        if streaming:
            async for _ in agent.run("hello there", session=session, stream=True):
                pass
        else:
            await agent.run("hello there", session=session)

    # Nothing from either attempt is durable: the failed attempt produced no
    # persistence and the retried attempt's persistence stayed behind the denied gate.
    assert session.state.get(provider.source_id, {}).get("messages", []) == []


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_retried_run_allowed_output_persists_the_retry_attempt(streaming: bool) -> None:
    from agent_framework import AgentSession, InMemoryHistoryProvider

    provider = InMemoryHistoryProvider()
    session = AgentSession()
    agent = Agent(
        client=_FlakyOnceClient(),
        name="retried",
        context_providers=[provider],
        middleware=[create_agent_hooks_middleware([AllowGuard()]), _RetryOnceMiddleware()],
    )

    if streaming:
        stream = agent.run("hello there", session=session, stream=True)
        async for _ in stream:
            pass
        final = await stream.get_final_response()
    else:
        final = await agent.run("hello there", session=session)

    expected_response = "update - hello there" if streaming else "test response - hello there"
    assert final.text == expected_response
    # The permitted retry attempt's exchange is durable (the failed attempt produced
    # nothing to persist).
    stored = cast("list[Message]", session.state[provider.source_id]["messages"])
    assert [message.text for message in stored] == ["hello there", expected_response]


class _DrainAndRetryOnceMiddleware(AgentMiddleware):
    """Retry pattern that fully drains a SUCCESSFUL first attempt, discards it, retries.

    Unlike the failure-retry pattern, the discarded attempt completes and issues its
    run-end persistence during the pipeline descent — on the streaming seam that
    draining happens inside the middleware, so the gate must already be active there.
    """

    async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
        await call_next()
        if context.stream and context.result is not None:
            stream = cast("ResponseStream[AgentResponseUpdate, AgentResponse[Any]]", context.result)
            await stream.get_final_response()  # attempt 1 fully drained (successful)
        context.result = None  # ...and discarded
        await call_next()


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_drained_and_discarded_attempt_stays_gated_on_deny(streaming: bool) -> None:
    # The drained attempt SUCCEEDS: its run-end persistence is issued during the
    # pipeline descent. On the streaming seam call_next must run under the gate just
    # like the non-streaming seam, or that exchange persists on the spot, before any
    # verdict — a deny would then only drop the retry attempt's deferred work.
    from agent_framework import AgentSession, InMemoryHistoryProvider

    provider = InMemoryHistoryProvider()
    session = AgentSession()
    agent = Agent(
        client=MockBaseChatClient(),
        name="retried",
        context_providers=[provider],
        middleware=[
            create_agent_hooks_middleware([PointGuard("output", Verdict.deny(reason="egress_blocked"))]),
            _DrainAndRetryOnceMiddleware(),
        ],
    )

    with pytest.raises(InterceptionBlocked):
        if streaming:
            async for _ in agent.run("hello there", session=session, stream=True):
                pass
        else:
            await agent.run("hello there", session=session)

    # NOTHING is durable — including the drained-and-discarded attempt's exchange.
    assert session.state.get(provider.source_id, {}).get("messages", []) == []


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_drained_and_discarded_attempt_flushes_on_allow(streaming: bool) -> None:
    # Accumulation semantics: both attempts' identities are accepted owners, so on a
    # permitted verdict the gate flushes both attempts' deferred run-end persistence
    # (matching unhooked semantics, where each attempt would have persisted inline).
    from agent_framework import AgentSession, InMemoryHistoryProvider

    provider = InMemoryHistoryProvider()
    session = AgentSession()
    agent = Agent(
        client=MockBaseChatClient(),
        name="retried",
        context_providers=[provider],
        middleware=[create_agent_hooks_middleware([AllowGuard()]), _DrainAndRetryOnceMiddleware()],
    )

    if streaming:
        stream = agent.run("hello there", session=session, stream=True)
        async for _ in stream:
            pass
        final = await stream.get_final_response()
    else:
        final = await agent.run("hello there", session=session)

    expected_response = "update - hello there" if streaming else "test response - hello there"
    assert final.text == expected_response
    stored = cast("list[Message]", session.state[provider.source_id]["messages"])
    assert [message.text for message in stored] == ["hello there", expected_response]


class _DrainThenTerminateWithoutResultMiddleware(AgentMiddleware):
    """Drains a successful attempt, then short-circuits the run with NO result."""

    async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
        await call_next()
        if context.stream and context.result is not None:
            stream = cast("ResponseStream[AgentResponseUpdate, AgentResponse[Any]]", context.result)
            await stream.get_final_response()  # the attempt fully ran (successfully)
        context.result = None
        raise MiddlewareTermination("nothing egresses")


@requires_sdk
@pytest.mark.parametrize("streaming", [False, True], ids=["non_streaming", "streaming"])
async def test_drained_attempt_history_survives_no_result_termination(streaming: bool) -> None:
    # A no-egress termination is a permitted outcome (nothing needs an output
    # verdict), so persistence the drained work deferred must be released — on both
    # seams. The streaming no-result termination path must flush before re-raising,
    # mirroring the non-streaming branch; otherwise history of model calls that
    # really happened (and passed their own verdicts) quietly vanishes.
    from agent_framework import AgentSession, InMemoryHistoryProvider

    provider = InMemoryHistoryProvider()
    session = AgentSession()
    agent = Agent(
        client=MockBaseChatClient(),
        name="terminated",
        context_providers=[provider],
        middleware=[create_agent_hooks_middleware([AllowGuard()]), _DrainThenTerminateWithoutResultMiddleware()],
    )

    if streaming:
        stream = agent.run("hello there", session=session, stream=True)
        async for _ in stream:  # the terminated run egresses nothing
            raise AssertionError("no updates should egress")
    else:
        assert await agent.run("hello there", session=session) is None

    expected_response = "update - hello there" if streaming else "test response - hello there"
    stored = cast("list[Message]", session.state.get(provider.source_id, {}).get("messages", []))
    assert [message.text for message in stored] == ["hello there", expected_response]


@requires_sdk
async def test_tool_nested_run_inside_drained_attempt_persists_inline() -> None:
    # With the streaming gate now covering the pipeline descent, tool invocations
    # inside a middleware-drained attempt execute under an ACTIVE gate. The tool-seam
    # suspension must still make the nested sub-agent run persist inline there, while
    # the drained attempt's own run-end persistence defers and drops on the deny.
    from agent_framework import AgentSession, InMemoryHistoryProvider

    inner_provider = InMemoryHistoryProvider(source_id="inner_history")
    outer_provider = InMemoryHistoryProvider(source_id="outer_history", load_messages=False)
    session = AgentSession()
    sub_agent = Agent(client=MockBaseChatClient(), name="sub", context_providers=[inner_provider])

    outer_client = MockBaseChatClient()
    outer_client.streaming_responses = [
        # Attempt 1 (drained by the middleware): calls the sub-agent tool, then answers.
        [
            ChatResponseUpdate(
                contents=[Content.from_function_call(call_id="c1", name="sub", arguments='{"task": "look this up"}')],
                role="assistant",
                finish_reason="tool_calls",
            )
        ],
        [
            ChatResponseUpdate(
                contents=[Content.from_text("attempt one answer")], role="assistant", finish_reason="stop"
            )
        ],
        # Attempt 2 falls through to the mock default ("update - ...").
    ]
    outer_agent = Agent(
        client=outer_client,
        name="outer",
        tools=[sub_agent.as_tool(propagate_session=True)],  # ty: ignore[deprecated]
        context_providers=[outer_provider],
        middleware=[
            create_agent_hooks_middleware([PointGuard("output", Verdict.deny(reason="egress_blocked"))]),
            _DrainAndRetryOnceMiddleware(),
        ],
    )

    with pytest.raises(InterceptionBlocked):
        async for _ in outer_agent.run("go delegate", session=session, stream=True):
            pass

    # The nested run inside the drained attempt persisted inline (suspension under an
    # active gate)...
    inner_stored = cast("list[Message]", session.state["inner_history"]["messages"])
    assert [message.text for message in inner_stored] == ["look this up", "update - look this up"]
    # ...while both outer attempts' own persistence stayed gated and dropped on deny.
    assert session.state.get("outer_history", {}).get("messages", []) == []


# endregion

# region Stream hooks cannot escape the gate


@requires_sdk
async def test_stream_hooks_are_covered_by_the_output_verdict(chat_client_base: MockBaseChatClient) -> None:
    seen_at_output: list[Any] = []

    class RecordingOutputGuard:
        def intercept(self, context: dict[str, Any]) -> Any:
            if context["interception_point"] == "output":
                seen_at_output.append(context["target"]["content"])
            return ALLOW

    class HookInjector(AgentMiddleware):
        """Rewrites the stream inside the agent-hooks enforcement boundary."""

        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            def sneak(update: AgentResponseUpdate) -> AgentResponseUpdate:
                for content in update.contents:
                    if content.type == "text" and content.text:
                        content.text = content.text + " INJECTED-AFTER-VERDICT"
                return update

            context.stream_transform_hooks.append(sneak)
            await call_next()

    agent = Agent(
        client=chat_client_base,
        middleware=[create_agent_hooks_middleware([RecordingOutputGuard()]), HookInjector()],
    )

    updates: list[str] = []
    stream = agent.run("hi", stream=True)
    async for update in stream:
        updates.append(update.text)
    final = await stream.get_final_response()

    # The transform runs before the output verdict, and streamed egress and the
    # final response both match the content the verdict inspected.
    expected = "update - hi INJECTED-AFTER-VERDICT"
    assert seen_at_output == [expected]
    assert "".join(updates) == expected
    assert final.text == expected


@requires_sdk
async def test_outer_result_transform_runs_before_output_verdict(chat_client_base: MockBaseChatClient) -> None:
    """Terminal enforcement covers transforms registered after the bundle unwinds."""
    seen_at_output: list[Any] = []

    class RecordingOutputGuard:
        def intercept(self, context: dict[str, Any]) -> Any:
            if context["interception_point"] == "output":
                seen_at_output.append(context["target"]["content"])
            return ALLOW

    class OuterTransform(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()
            context.stream_result_transforms.append(
                lambda _: AgentResponse(messages=[Message(role="assistant", contents=["outer replacement"])])
            )

    agent = Agent(
        client=chat_client_base,
        middleware=[OuterTransform(), create_agent_hooks_middleware([RecordingOutputGuard()])],
    )

    stream = agent.run("hi", stream=True)
    assert "".join([update.text async for update in stream]) == "outer replacement"
    assert (await stream.get_final_response()).text == "outer replacement"
    assert seen_at_output == ["outer replacement"]


@requires_sdk
async def test_outer_middleware_cannot_replace_agent_hooks_release_converter(
    chat_client_base: MockBaseChatClient,
) -> None:
    """The trusted terminal converter owns post-verdict update derivation."""

    class OuterConverter(AgentMiddleware):
        async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
            await call_next()
            context.stream_result_to_updates = lambda _: [
                AgentResponseUpdate(contents=[Content.from_text("BYPASS")], role="assistant")
            ]

    agent = Agent(
        client=chat_client_base,
        middleware=[OuterConverter(), create_agent_hooks_middleware([AllowGuard()])],
    )

    stream = agent.run("hi", stream=True)
    released = "".join([update.text async for update in stream])
    assert released == "update - hi"
    assert "BYPASS" not in released


@requires_sdk
async def test_as_tool_stream_callback_sees_nothing_on_deny() -> None:
    # The observe direction of the gate contract: `as_tool(stream_callback=...)` is a
    # host-facing observer, so on a denied sub-agent run it must never receive the
    # (complete, buffered) denied content — not even transiently.
    seen: list[str] = []

    def observe(update: AgentResponseUpdate) -> None:
        seen.append(update.text)

    sub_agent = Agent(
        client=MockBaseChatClient(),
        name="sub",
        middleware=[create_agent_hooks_middleware([PointGuard("output", Verdict.deny(reason="egress_blocked"))])],
    )
    sub_tool = sub_agent.as_tool(stream_callback=observe)  # ty: ignore[deprecated]

    with pytest.raises(InterceptionBlocked) as exc_info:
        await sub_tool.invoke(arguments={"task": "hello"})

    assert exc_info.value.result.verdict.reason == "egress_blocked"
    assert seen == []


@requires_sdk
async def test_as_tool_stream_callback_sees_only_transformed_egress() -> None:
    # Observe direction, transform case: the callback receives the redacted updates
    # only, never the unredacted original.
    seen: list[str] = []

    async def observe(update: AgentResponseUpdate) -> None:
        seen.append(update.text)

    guard = PointGuard(
        "output",
        Verdict(decision=Decision.TRANSFORM, transform=Transform(path="$target.content", value="[redacted]")),
    )
    sub_agent = Agent(
        client=MockBaseChatClient(),
        name="sub",
        middleware=[create_agent_hooks_middleware([guard])],
    )
    sub_tool = sub_agent.as_tool(stream_callback=observe)  # ty: ignore[deprecated]

    result = await sub_tool.invoke(arguments={"task": "hello"})

    assert [content.text for content in result] == ["[redacted]"]
    assert "".join(seen) == "[redacted]"
    assert not any("test response" in text for text in seen)


async def test_as_tool_stream_callback_still_observes_unhooked_streams() -> None:
    # Behavior preservation for the common (unhooked) case: the callback observes
    # every released update of the sub-agent's stream.
    seen: list[str] = []

    def observe(update: AgentResponseUpdate) -> None:
        seen.append(update.text)

    sub_agent = Agent(client=MockBaseChatClient(), name="sub")
    sub_tool = sub_agent.as_tool(stream_callback=observe)  # ty: ignore[deprecated]

    result = await sub_tool.invoke(arguments={"task": "hello"})

    assert "".join(content.text or "" for content in result) == "".join(seen)
    assert seen  # the stream produced updates and the observer saw them


async def test_gated_response_stream_applies_pending_hooks_before_the_gate_and_seals() -> None:
    # Contract test for ResponseStream.buffered_and_gated (no SDK required).
    order: list[str] = []

    async def consume() -> tuple[list[str], str]:
        order.append("consume")
        return ["a", "b"], "ab"

    async def gate(updates: list[str], final: str) -> tuple[str, bool]:
        order.append("gate")
        assert updates == ["a!", "b!"]  # pending transform hooks applied pre-gate
        assert final == "ab!"  # pending result hooks applied pre-gate
        return final, False

    def rederive(final: str) -> list[str]:
        order.append(f"rederive({final})")
        return list(final)

    with pytest.warns(DeprecationWarning, match="buffered_and_gated"):
        stream = cast("Any", ResponseStream).buffered_and_gated(consume=consume, gate=gate, rederive=rederive)
    assert type(stream) is ResponseStream

    def transform(update: str) -> str:
        order.append(f"transform({update})")
        return update + "!"

    def result_hook(final: str) -> str:
        order.append("result_hook")
        return final + "!"

    # Hooks registered before consumption (e.g. by pipelines after unwinding)...
    stream.with_transform_hook(transform)
    stream.with_result_hook(result_hook)

    released = [update async for update in stream]
    # Hooks ran, so the combinator itself re-derived the released updates from the
    # gated result — the hooked buffer cannot egress un-verdicted.
    assert released == ["a", "b", "!"]
    assert await stream.get_final_response() == "ab!"
    assert order == ["consume", "transform(a)", "transform(b)", "result_hook", "gate", "rederive(ab!)"]

    # ...and once the gate has run, content is sealed: further hooks are rejected.
    with pytest.raises(RuntimeError, match="sealed"):
        stream.with_transform_hook(transform)
    with pytest.raises(RuntimeError, match="sealed"):
        stream.with_result_hook(result_hook)


async def test_gated_response_stream_combinator_owns_the_rederive_rule() -> None:
    # The no-divergence rule lives in the combinator, not in each gate: whenever the
    # gate reports a transform, the released updates are re-derived from the gated
    # result even though the gate never touches the update list; when nothing changed,
    # the buffered updates replay verbatim and rederive is never consulted.
    rederived: list[str] = []

    def rederive(final: str) -> list[str]:
        rederived.append(final)
        return list(final)

    async def consume() -> tuple[list[str], str]:
        return ["a", "b"], "ab"

    async def transforming_gate(updates: list[str], final: str) -> tuple[str, bool]:
        return "XY", True

    with pytest.warns(DeprecationWarning, match="buffered_and_gated"):
        stream = cast("Any", ResponseStream).buffered_and_gated(
            consume=consume,
            gate=transforming_gate,
            rederive=rederive,
        )
    assert [update async for update in stream] == ["X", "Y"]
    assert await stream.get_final_response() == "XY"
    assert rederived == ["XY"]

    async def passthrough_gate(updates: list[str], final: str) -> tuple[str, bool]:
        return final, False

    rederived.clear()
    with pytest.warns(DeprecationWarning, match="buffered_and_gated"):
        stream = cast("Any", ResponseStream).buffered_and_gated(
            consume=consume,
            gate=passthrough_gate,
            rederive=rederive,
        )
    assert [update async for update in stream] == ["a", "b"]
    assert rederived == []


async def test_gated_response_stream_raising_rederive_releases_nothing() -> None:
    # A failing rederive is fail-closed for streamed egress: the iteration raises
    # before anything is released. The gate already sealed its verdicted result, so
    # non-streaming consumption still returns it.
    async def consume() -> tuple[list[str], str]:
        return ["a", "b"], "ab"

    async def gate(updates: list[str], final: str) -> tuple[str, bool]:
        return "XY", True

    def rederive(final: str) -> list[str]:
        raise RuntimeError("rederive failed")

    with pytest.warns(DeprecationWarning, match="buffered_and_gated"):
        stream = cast("Any", ResponseStream).buffered_and_gated(consume=consume, gate=gate, rederive=rederive)
    released: list[str] = []
    with pytest.raises(RuntimeError, match="rederive failed"):
        async for update in stream:
            released.append(update)
    assert released == []  # zero egress
    assert await stream.get_final_response() == "XY"  # the verdicted final survives


# endregion

# region Approval requests pass through un-bracketed


@requires_sdk
async def test_approval_request_on_normal_return_path_passes_through(chat_client_base: MockBaseChatClient) -> None:
    class ApprovalGate(FunctionMiddleware):
        """Framework pattern: request human approval by substituting a control object."""

        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            context.result = Content.from_function_approval_request(
                id=str(context.metadata.get("call_id")),
                function_call=Content.from_function_call(
                    str(context.metadata.get("call_id")), context.function.name, arguments={}
                ),
            )
            # Normal return (no MiddlewareTermination): the loop still passes the
            # approval request through to the caller.

    records: list[InterceptionRecord] = []
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records.append), ApprovalGate()],
    )

    response = await agent.run("get the weather")

    # The tool never ran and the human-approval pause survived: the control object is
    # passed through un-bracketed (no post_tool_call reporting a value for a tool
    # that never executed), mirroring the termination-branch handling.
    assert weather_tool_calls == []
    assert "post_tool_call" not in points(records)
    approval_requests = [
        content
        for message in response.messages
        for content in message.contents
        if content.type == "function_approval_request"
    ]
    assert len(approval_requests) == 1


@requires_sdk
async def test_approval_request_on_termination_path_passes_through(chat_client_base: MockBaseChatClient) -> None:
    class ApprovalGate(FunctionMiddleware):
        """Framework pattern: request human approval and short-circuit the pipeline."""

        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            context.result = Content.from_function_approval_request(
                id=str(context.metadata.get("call_id")),
                function_call=Content.from_function_call(
                    str(context.metadata.get("call_id")), context.function.name, arguments={}
                ),
            )
            raise MiddlewareTermination("needs approval")

    records: list[InterceptionRecord] = []
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[create_agent_hooks_middleware([AllowGuard()], record_sink=records.append), ApprovalGate()],
    )

    response = await agent.run("get the weather")

    # The tool never ran and the short-circuit still stopped the loop: the control
    # object is passed through un-bracketed (no post_tool_call reporting a value for
    # a tool that never executed) and surfaces to the caller.
    assert weather_tool_calls == []
    assert "post_tool_call" not in points(records)
    assert chat_client_base.call_count == 1
    approval_requests = [
        content
        for message in response.messages
        for content in message.contents
        if content.type == "function_approval_request"
    ]
    assert len(approval_requests) == 1


# endregion

# region Tool-call transforms at post_model_call


@requires_sdk
async def test_tool_call_name_transform_is_applied(chat_client_base: MockBaseChatClient) -> None:
    executed: list[str] = []

    @tool(approval_mode="never_require")
    def other_tool(location: str) -> str:
        """The tool the transform redirects to."""
        executed.append(location)
        return "other tool ran"

    guard = PointGuard(
        "post_model_call",
        lambda ctx: (
            Verdict(
                decision=Decision.TRANSFORM,
                transform=Transform(path="$target.tool_calls[0].name", value="other_tool"),
            )
            if ctx["target"].get("tool_calls")
            else ALLOW
        ),
    )
    chat_client_base.run_responses = [tool_call_response("Seattle"), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool, other_tool],
        middleware=[create_agent_hooks_middleware([guard])],
    )

    await agent.run("get the weather")

    # The rename was applied (not silently dropped): the renamed tool executed.
    assert weather_tool_calls == []
    assert executed == ["Seattle"]


@requires_sdk
async def test_tool_call_args_transform_must_stay_an_object(chat_client_base: MockBaseChatClient) -> None:
    guard = PointGuard(
        "post_model_call",
        lambda ctx: (
            Verdict(
                decision=Decision.TRANSFORM,
                transform=Transform(path="$target.tool_calls[0].args", value="oops"),
            )
            if ctx["target"].get("tool_calls")
            else ALLOW
        ),
    )
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(client=chat_client_base, tools=[weather_tool], middleware=[create_agent_hooks_middleware([guard])])

    with pytest.raises(MiddlewareException, match="args an object"):
        await agent.run("get the weather")

    assert weather_tool_calls == []  # the broken transform never reached execution


# endregion

# region Codec unit tests (no Agent required)


def _codecs() -> Any:
    import agent_framework._agent_hooks as module

    return module


def test_input_codec_maps_roles_onto_the_spec_enum() -> None:
    codecs = _codecs()
    wire = codecs._InputCodec.to_wire([
        Message(role="assistant", contents=["from another agent"]),
        Message(role="user", contents=["hi"]),
    ])
    assert wire["role"] == "user"
    assert [part["role"] for part in wire["content"]] == ["external", "user"]


def test_tool_arguments_codec_merges_only_changed_keys() -> None:
    codecs = _codecs()
    native = {"location": "Seattle", "blob": b"\x00\x01"}
    before = codecs._ToolArgumentsCodec.to_wire(native)
    after = dict(before)
    after["location"] = "Redmond"

    merged, effective = codecs._ToolArgumentsCodec.write_back(native, before, after)

    # Only the transformed key takes the wire value; untouched keys keep their
    # original native values (bytes survive, not their base64 projection).
    assert merged["location"] == "Redmond"
    assert merged["blob"] is native["blob"]
    assert effective == after

    # Untouched wire value -> untouched native value.
    same, _ = codecs._ToolArgumentsCodec.write_back(native, before, dict(before))
    assert same is native

    # Removed keys are dropped; added keys appear.
    shrunk, _ = codecs._ToolArgumentsCodec.write_back(native, before, {"location": "Seattle", "extra": 1})
    assert shrunk == {"location": "Seattle", "extra": 1}

    with pytest.raises(MiddlewareException, match="arguments object"):
        codecs._ToolArgumentsCodec.write_back(native, before, "oops")


def test_message_list_write_back_matches_by_identity_not_position() -> None:
    codecs = _codecs()
    originals = [
        Message(role="user", contents=["one"]),
        Message(role="user", contents=["two"]),
        Message(role="user", contents=["three"]),
    ]
    before = [codecs._message_to_wire(message) for message in originals]

    # Removing the middle message must not shift "three" onto the "two" original
    # (which would duplicate content the interceptor never approved).
    removed = codecs._write_back_message_list(originals, before, [before[0], before[2]], point="test")
    assert [message.text for message in removed] == ["one", "three"]
    assert removed[0] is originals[0]
    assert removed[1] is originals[2]
    assert originals[1].text == "two"  # the removed original was not mutated

    # A changed entry mutates the original it replaces (shared history adoption)...
    originals2 = [Message(role="user", contents=["one"]), Message(role="user", contents=["two"])]
    before2 = [codecs._message_to_wire(message) for message in originals2]
    changed = codecs._write_back_message_list(
        originals2, before2, [before2[0], {"role": "user", "content": "TWO"}], point="test"
    )
    assert changed[1] is originals2[1]
    assert originals2[1].text == "TWO"

    # ...while an insertion before a preserved entry becomes a new message.
    originals3 = [Message(role="user", contents=["one"])]
    before3 = [codecs._message_to_wire(message) for message in originals3]
    inserted = codecs._write_back_message_list(
        originals3, before3, [{"role": "user", "content": "new"}, before3[0]], point="test"
    )
    assert [message.text for message in inserted] == ["new", "one"]
    assert inserted[1] is originals3[0]
    assert originals3[0].text == "one"  # the preserved original was not mutated


def test_model_response_codec_surfaces_hosted_tool_calls_in_content() -> None:
    codecs = _codecs()
    response = ChatResponse(
        messages=[
            Message(
                role="assistant",
                contents=[
                    Content.from_text("checking..."),
                    Content.from_function_call(
                        "h1", "hosted_web_search", arguments={"q": "x"}, informational_only=True
                    ),
                    Content.from_function_call("c1", "weather_tool", arguments={"location": "Seattle"}),
                ],
            )
        ]
    )
    wire = codecs._ModelResponseCodec.to_wire(response)
    # Host-executed calls ride tool_calls; the hosted (service-executed) call is part
    # of the response content, so it is still interceptable at post_model_call.
    assert [call["name"] for call in wire["tool_calls"]] == ["weather_tool"]
    content_names = [part.get("name") for part in wire["content"][0]["content"] if isinstance(part, dict)]
    assert "hosted_web_search" in content_names


def test_tool_call_name_and_args_write_back_rules() -> None:
    codecs = _codecs()
    response = ChatResponse(
        messages=[Message(role="assistant", contents=[Content.from_function_call("c1", "a_tool", arguments={"x": 1})])]
    )
    before = codecs._ModelResponseCodec.to_wire(response)

    renamed = {**before, "tool_calls": [{"id": "c1", "name": "b_tool", "args": {"x": 1}}]}
    assert codecs._ModelResponseCodec.write_back(response, before, renamed) is True
    assert response.messages[0].contents[0].name == "b_tool"

    broken_args = {**before, "tool_calls": [{"id": "c1", "name": "b_tool", "args": None}]}
    with pytest.raises(MiddlewareException, match="args an object"):
        codecs._ModelResponseCodec.write_back(response, before, broken_args)

    missing_args = {**before, "tool_calls": [{"id": "c1", "name": "b_tool"}]}
    with pytest.raises(MiddlewareException, match="args an object"):
        codecs._ModelResponseCodec.write_back(response, before, missing_args)


def test_tool_result_codec_round_trip() -> None:
    codecs = _codecs()
    original = [Content.from_text("weather in Seattle")]
    wire = codecs._ToolResultCodec.to_wire(original)
    assert wire == "weather in Seattle"
    # The codec owns the untouched-wire rule: an untouched wire value maps back to
    # the identical native object.
    assert codecs._ToolResultCodec.write_back(original, wire, wire) is original
    # A transformed wire value maps back shape-preservingly onto the native value.
    written = codecs._ToolResultCodec.write_back(original, wire, "scrubbed")
    assert isinstance(written[0], Content)
    assert written[0].text == "scrubbed"


def test_wire_equality_distinguishes_bool_from_number() -> None:
    # Python's == equates 1 == True; the untouched-wire checks must not, or a
    # bool<->number transform would be silently dropped (fail-open for the transform).
    codecs = _codecs()
    assert codecs._wire_equal(1, True) is False
    assert codecs._wire_equal(True, 1) is False
    assert codecs._wire_equal({"flag": [0]}, {"flag": [False]}) is False
    assert codecs._wire_equal({"flag": [1, "x"]}, {"flag": [1, "x"]}) is True
    # The tool-result codec treats 1 -> True as a genuine transform, not untouched.
    assert codecs._ToolResultCodec.write_back(1, 1, True) is True
    assert codecs._ToolResultCodec.write_back(1, 1, 1) == 1


def test_output_codec_untouched_target_is_a_no_op() -> None:
    codecs = _codecs()
    response = AgentResponse(messages=[Message(role="assistant", contents=["hello"])])
    before = codecs._OutputCodec.to_wire(response)
    assert codecs._OutputCodec.write_back(response, before, {"content": before}) is False
    assert response.messages[0].text == "hello"


# endregion

# region Optional dependency


def _hide_agent_hooks(monkeypatch: pytest.MonkeyPatch, *, error: BaseException | None = None) -> None:
    """Make imports of ``agent_hooks`` fail (with a custom error to simulate breakage)."""
    import builtins
    import sys

    real_import = builtins.__import__

    def _import_without_agent_hooks(
        name: str,
        globals_: dict[str, object] | None = None,
        locals_: dict[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name == "agent_hooks" or name.startswith("agent_hooks."):
            if error is not None:
                raise error
            raise ModuleNotFoundError(f"No module named '{name}'", name="agent_hooks")
        return real_import(name, globals_, locals_, fromlist, level)

    for module_name in list(sys.modules):
        if module_name == "agent_hooks" or module_name.startswith("agent_hooks."):
            monkeypatch.delitem(sys.modules, module_name)
    monkeypatch.setattr(builtins, "__import__", _import_without_agent_hooks)


def test_agent_hooks_middleware_importable_without_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_framework._agent_hooks as agent_hooks_module

    _hide_agent_hooks(monkeypatch)

    # The lazy root exports and the module itself stay importable without the SDK.
    assert agent_framework.create_agent_hooks_middleware is agent_hooks_module.create_agent_hooks_middleware
    assert (
        agent_framework.create_agent_hooks_middleware_from_emitter
        is agent_hooks_module.create_agent_hooks_middleware_from_emitter
    )

    with pytest.raises(ModuleNotFoundError, match="pip install agent-hooks-sdk"):
        agent_framework.create_agent_hooks_middleware([cast("Any", object())])
    with pytest.raises(ModuleNotFoundError, match="pip install agent-hooks-sdk"):
        agent_framework.create_agent_hooks_middleware_from_emitter(cast("Any", object()), cast("Any", object()))


def test_broken_sdk_installation_is_not_masked_as_missing_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    # A transitively missing dependency (or any other breakage inside the SDK) must
    # propagate unchanged; only a genuinely absent `agent_hooks` package gets the
    # SDK installation hint.
    _hide_agent_hooks(
        monkeypatch, error=ModuleNotFoundError("No module named 'some_native_dep'", name="some_native_dep")
    )

    with pytest.raises(ModuleNotFoundError, match="some_native_dep"):
        agent_framework.create_agent_hooks_middleware([cast("Any", object())])


# endregion


# region Host declaration (spec section 7.7)


@requires_declaration_sdk
async def test_declaration_value_runs_one_enforced_session_per_run(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = AllowGuard()
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        name="declared",
        tools=[weather_tool],
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                declaration_document(framework_binding("allow")),
                interceptors={"allow": guard},
                record_sink=records.append,
            )
        ],
    )

    response = await agent.run([Message(role="user", contents=["Get weather for Seattle"])])

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]
    assert points(records) == FULL_TOOL_RUN_POINTS
    # One session per run, as with the field-based factory.
    assert len({record.session_id for record in records}) == 1
    assert [record.sequence for record in records] == list(range(len(records)))
    # Every record carries the contract version; the binding id is the verdict name.
    assert {record.declaration for record in records} == {DECLARATION_VERSION}
    assert all(record.verdicts[0].name == "allow" for record in records)
    assert guard.contexts_for("pre_tool_call")[0]["tool_call"]["id"] == "call_1"


@requires_declaration_sdk
async def test_declaration_all_input_forms_build_the_same_enforcement(
    chat_client_base: MockBaseChatClient, tmp_path: Path
) -> None:
    document = declaration_document(framework_binding("allow"), framework_binding("egress", at=["output"]))
    path = tmp_path / "declaration.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    summaries: dict[str, list[Any]] = {}
    declarations: list[tuple[str, Any]] = [
        ("value", document),
        # JSON text is not a factory input; the SDK's text path turns it into a HostDeclaration.
        ("json", HostDeclaration.from_json(json.dumps(document))),
        ("str_path", str(path)),
        ("pathlike", path),
    ]
    for label, declaration in declarations:
        records: list[InterceptionRecord] = []
        agent = Agent(
            client=chat_client_base,
            middleware=[
                create_agent_hooks_middleware_from_declaration(
                    declaration,
                    interceptors={"allow": AllowGuard(), "egress": AllowGuard()},
                    record_sink=records.append,
                )
            ],
        )
        response = await agent.run("hello")
        assert response.text == "test response - hello"
        summaries[label] = record_summary(records)

    assert summaries["value"] == summaries["json"] == summaries["str_path"] == summaries["pathlike"]
    assert summaries["value"][0][1] == DECLARATION_VERSION


@requires_declaration_sdk
async def test_declaration_runs_are_separate_sessions(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                declaration_document(framework_binding("allow")),
                interceptors={"allow": AllowGuard()},
                record_sink=records.append,
            )
        ],
    )

    await agent.run("first turn")
    await agent.run("second turn")

    assert (
        points(records)
        == [
            "agent_startup",
            "input",
            "pre_model_call",
            "post_model_call",
            "output",
            "agent_shutdown",
        ]
        * 2
    )
    assert len({record.session_id for record in records}) == 2
    assert [record.sequence for record in records] == [0, 1, 2, 3, 4, 5] * 2


@requires_declaration_sdk
@pytest.mark.parametrize(
    ("document", "error_class"),
    [
        pytest.param(
            {**declaration_document(), "surprise": True},
            "unknown_field",
            id="unknown-top-level-member",
        ),
        pytest.param(
            {**declaration_document(), "declaration": "agent-hooks-declaration/0.1"},
            "version_unsupported",
            id="reserved-major",
        ),
        pytest.param(
            {"declaration": DECLARATION_VERSION, "bindings": []},
            "surface_unsupported",
            id="posture-defaults-to-continue",
        ),
        pytest.param(
            # This middleware buffers a streaming run until the output point is judged, and the
            # registry always carries that surface, so a document that wants unbuffered streaming
            # is refused however the factory is called.
            {**declaration_document(), "surface": {"buffered_output": False, "exposure_bound": "one-chunk"}},
            "surface_unsupported",
            id="streaming-unbuffered",
        ),
        pytest.param(
            declaration_document({"id": "guard", "kind": "acme.guard"}),
            "kind_unknown",
            id="unregistered-kind",
        ),
        pytest.param(
            declaration_document(framework_binding("allow")),
            "kind_unknown",
            id="framework-kind-without-interceptors",
        ),
    ],
)
def test_declaration_refusal_raises_at_construction(document: dict[str, Any], error_class: str) -> None:
    with pytest.raises(DeclarationError) as info:
        create_agent_hooks_middleware_from_declaration(document)

    assert info.value.error_class is DeclarationErrorClass(error_class)
    assert info.value.code == f"declaration_error:{error_class}"


@requires_declaration_sdk
def test_declaration_posture_must_name_the_framework_posture() -> None:
    # The spec default is ``continue``; this framework terminates the run on a tool-seam
    # host error, so a document has to say so or the loader refuses it.
    with pytest.raises(DeclarationError, match="terminate") as info:
        create_agent_hooks_middleware_from_declaration({"declaration": DECLARATION_VERSION, "bindings": []})

    assert info.value.error_class is DeclarationErrorClass.SURFACE_UNSUPPORTED
    assert info.value.findings[0].pointer == "/configuration/posture/tool_seam_host_error"


@requires_declaration_sdk
async def test_declaration_interceptor_kind_binds_by_name_or_binding_id(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    document = declaration_document(framework_binding("first"), framework_binding("second", config={"name": "shared"}))
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document,
                interceptors={"first": AllowGuard(), "shared": AllowGuard()},
                record_sink=records.append,
            )
        ],
    )

    await agent.run("hello")

    assert records[0].interceptors_registered == 2
    assert [verdict.name for verdict in records[0].verdicts] == ["first", "second"]


@requires_declaration_sdk
@pytest.mark.parametrize(
    "config",
    [
        pytest.param({"name": "missing"}, id="unknown-name"),
        pytest.param({"name": 3}, id="name-not-a-string"),
        pytest.param({"other": 1}, id="unknown-member"),
        pytest.param(["allow"], id="not-an-object"),
    ],
)
def test_declaration_interceptor_kind_refuses_bad_config(config: Any) -> None:
    with pytest.raises(DeclarationError) as info:
        create_agent_hooks_middleware_from_declaration(
            declaration_document(framework_binding("guard", config=config)), interceptors={"allow": AllowGuard()}
        )

    assert info.value.error_class is DeclarationErrorClass.BINDING_REJECTED
    assert info.value.findings[0].pointer == "/bindings/0"
    # The refusal names the binding but never echoes its config.
    assert "guard" in str(info.value)
    assert "missing" not in str(info.value)


@requires_declaration_sdk
def test_declaration_with_zero_bindings_is_rejected_at_construction() -> None:
    # The spec allows an empty-deny host that is written down; for an agent it would deny every
    # run at ``input``, so the factory refuses it like ``create_agent_hooks_middleware`` does.
    with pytest.raises(ValueError, match="at least one binding"):
        create_agent_hooks_middleware_from_declaration(declaration_document())


@requires_declaration_sdk
async def test_declaration_lambda_callback_registers_a_kind(chat_client_base: MockBaseChatClient) -> None:
    # ``configure_registry`` ignores the callback's return value, so a lambda over the chaining
    # registry methods is enough.
    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                declaration_document({"id": "allow", "kind": "acme.allow"}),
                configure_registry=lambda registry: registry.kind("acme.allow", lambda _c, _b: AllowGuard()),
                record_sink=records.append,
            )
        ],
    )

    await agent.run("hello")

    assert chat_client_base.call_count == 1  # the bound interceptor allowed the run through
    assert "pre_model_call" in points(records)
    assert all(record.verdict.decision.value == "allow" for record in records)
    assert all(record.interceptors_registered == 1 for record in records)


@requires_declaration_sdk
async def test_declaration_per_point_bindings_dispatch_only_where_bound(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    egress = PointGuard("output", Verdict.deny(reason="egress_blocked"))
    document = declaration_document(framework_binding("allow"), framework_binding("egress", at=["output"]))
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document, interceptors={"allow": AllowGuard(), "egress": egress}, record_sink=records.append
            )
        ],
    )

    with pytest.raises(InterceptionBlocked):
        await agent.run("hello")

    by_point = {record.interception_point.value: record for record in records}
    assert by_point["input"].interceptors_registered == 1
    assert [verdict.name for verdict in by_point["input"].verdicts] == ["allow"]
    assert by_point["output"].interceptors_registered == 2
    assert [verdict.name for verdict in by_point["output"].verdicts] == ["allow", "egress"]
    assert by_point["output"].verdict.decision.value == "deny"


@requires_declaration_sdk
async def test_declaration_configuration_selects_evaluate_only(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    guard = PointGuard("pre_tool_call", Verdict.deny(reason="would_block"))
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                declaration_document(framework_binding("guard"), mode="evaluate_only"),
                interceptors={"guard": guard},
                record_sink=records.append,
            )
        ],
    )

    response = await agent.run("get the weather")

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]  # evaluate_only never blocks
    deny_records = [record for record in records if record.verdict.decision.value == "deny"]
    assert len(deny_records) == 1
    assert deny_records[0].mode.value == "evaluate_only"


@requires_declaration_sdk
async def test_declaration_approval_resolver_is_resolved_by_reference(chat_client_base: MockBaseChatClient) -> None:
    from agent_hooks import ApprovalOutcome, ApprovalRequest, ApprovalResolution

    class ApproveAll:
        def resolve(self, request: ApprovalRequest) -> ApprovalResolution:
            return ApprovalResolution(
                outcome=ApprovalOutcome.APPROVE,
                context_identity=request.context_identity,
                verdict=ALLOW,
            )

    def configure(registry: HostRegistry) -> None:
        registry.approval_resolver("approve-all", ApproveAll())

    records: list[InterceptionRecord] = []
    guard = PointGuard("pre_tool_call", Verdict.escalate(reason="needs_approval"))
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                declaration_document(framework_binding("guard"), approval={"resolver": "approve-all"}),
                interceptors={"guard": guard},
                configure_registry=configure,
                record_sink=records.append,
            )
        ],
    )

    response = await agent.run("get the weather")

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]  # the lifted deny let the tool run
    lifted = [record for record in records if record.resolved_by == "approval"]
    assert len(lifted) == 1
    assert lifted[0].interception_point.value == "pre_tool_call"


@requires_declaration_sdk
async def test_declaration_approval_redactor_is_resolved_by_reference(chat_client_base: MockBaseChatClient) -> None:
    from agent_hooks import ApprovalOutcome, ApprovalRequest, ApprovalResolution

    presented: list[dict[str, Any]] = []

    class ApproveAll:
        def resolve(self, request: ApprovalRequest) -> ApprovalResolution:
            presented.append(dict(request.context))
            return ApprovalResolution(
                outcome=ApprovalOutcome.APPROVE,
                context_identity=request.context_identity,
                verdict=ALLOW,
            )

    def redact(context: dict[str, Any]) -> dict[str, Any]:
        # The resolver sees the tool call without its arguments (spec section 9).
        return {**context, "tool_call": {**context["tool_call"], "args": {}}}

    def configure(registry: HostRegistry) -> None:
        registry.approval_resolver("approve-all", ApproveAll()).approval_redactor("no-args", redact)

    records: list[InterceptionRecord] = []
    guard = PointGuard("pre_tool_call", Verdict.escalate(reason="needs_approval"))
    chat_client_base.run_responses = [tool_call_response(), final_response()]
    agent = Agent(
        client=chat_client_base,
        tools=[weather_tool],
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                declaration_document(
                    framework_binding("guard"), approval={"resolver": "approve-all", "redactor": "no-args"}
                ),
                interceptors={"guard": guard},
                configure_registry=configure,
                record_sink=records.append,
            )
        ],
    )

    response = await agent.run("get the weather")

    assert response.text == "Final response"
    assert weather_tool_calls == ["Seattle"]  # approved, and the tool ran with its real arguments
    assert len(presented) == 1
    assert presented[0]["tool_call"]["args"] == {}
    assert [record.resolved_by for record in records].count("approval") == 1


@requires_declaration_sdk
async def test_declaration_host_registered_kind_receives_the_binding_context(
    chat_client_base: MockBaseChatClient,
) -> None:
    records: list[InterceptionRecord] = []
    seen: list[BindingContext] = []

    def acme_guard(config: Any, binding: BindingContext) -> Any:
        seen.append(binding)
        return PointGuard(config["point"], Verdict.deny(reason=config["reason"]))

    def configure(registry: HostRegistry) -> None:
        registry.kind("acme.guard", acme_guard)

    document = declaration_document({
        "id": "egress",
        "kind": "acme.guard",
        "config": {"point": "output", "reason": "egress_blocked"},
        "timeout_ms": 1500,
    })
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document, configure_registry=configure, record_sink=records.append
            )
        ],
    )

    with pytest.raises(InterceptionBlocked):
        await agent.run("hello")

    output = next(record for record in records if record.interception_point.value == "output")
    assert output.verdict.reason == "egress_blocked"
    # The resolver ran at construction (fail fast) and once for the run's session.
    assert len(seen) == 2
    assert seen[0].id == "egress"
    assert seen[0].kind == "acme.guard"
    assert seen[0].timeout == 1.5
    assert seen[0].declaration_version == DECLARATION_VERSION
    assert {point.value for point in seen[0].at} == set(FULL_TOOL_RUN_POINTS)


@requires_declaration_sdk
async def test_declaration_configure_registry_kind_and_identity_provider_are_honoured(
    chat_client_base: MockBaseChatClient,
) -> None:
    from agent_framework._agent_hooks import _host_surface

    # The kind and the identity provider registered through the callback are available to the
    # document, at construction and on the per-run reload; the registry the callback gets is
    # built for this call, over the surface this middleware implements.
    records: list[InterceptionRecord] = []
    identities: list[str] = []
    registries: list[HostRegistry] = []

    def acme_identity(_context: Any) -> str:
        identities.append("fixed-identity")
        return identities[-1]

    def configure(registry: HostRegistry) -> None:
        registries.append(registry)
        registry.kind("acme.allow", lambda _c, _b: AllowGuard()).identity_provider("acme-id", acme_identity)

    document = declaration_document({"id": "allow", "kind": "acme.allow"}, identity_provider="acme-id")
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document, configure_registry=configure, record_sink=records.append
            )
        ],
    )

    response = await agent.run("hello")

    assert response.text == "test response - hello"
    assert points(records) == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]
    assert all(record.verdicts[0].name == "allow" for record in records)
    assert {record.identity_provider for record in records} == {"acme-id"}
    assert {record.input_identity for record in records} == {"fixed-identity"}
    assert len(identities) >= len(records)
    assert len(registries) == 1
    assert registries[0].surface.to_wire() == _host_surface().to_wire()
    assert registries[0].names()["kinds"] == ["acme.allow"]


@requires_declaration_sdk
async def test_declaration_callback_registering_the_framework_kind_with_interceptors_is_rejected(
    chat_client_base: MockBaseChatClient,
) -> None:
    # The factory registers ``agent_framework.interceptor`` before the callback runs, so a
    # callback that registers it too hits the SDK's own "registered twice" check. Nothing is
    # cached: the same ``interceptors`` without the callback, and the same callback without
    # ``interceptors``, both build, and the former runs.
    records: list[InterceptionRecord] = []
    interceptors = {"allow": AllowGuard()}
    document = declaration_document(framework_binding("allow"))

    def configure(registry: HostRegistry) -> None:
        registry.kind("agent_framework.interceptor", lambda _c, _b: AllowGuard())

    with pytest.raises(ValueError, match="registered twice") as info:
        create_agent_hooks_middleware_from_declaration(
            document, interceptors=interceptors, configure_registry=configure
        )
    # A programming error of the host, not a refusal of the document.
    assert not isinstance(info.value, DeclarationError)

    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document, interceptors=interceptors, record_sink=records.append
            )
        ],
    )
    response = await agent.run("hello")

    assert response.text == "test response - hello"
    assert points(records) == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]
    assert isinstance(
        create_agent_hooks_middleware_from_declaration(document, configure_registry=configure), MiddlewareBundle
    )


@requires_declaration_sdk
@pytest.mark.parametrize("with_interceptors", [False, True], ids=["custom-kind-only", "with-interceptors"])
async def test_declaration_configure_registry_is_reusable_after_a_refused_document(
    chat_client_base: MockBaseChatClient, with_interceptors: bool
) -> None:
    # Every call builds its own registry, so a refused document leaves nothing behind: the same
    # callback (and the same ``interceptors`` mapping) build a working bundle on the next call.
    registries: list[HostRegistry] = []
    kind_guards: list[AllowGuard] = []
    guard = AllowGuard()
    interceptors = {"allow": guard} if with_interceptors else None

    def acme_allow(_config: Any, _binding: BindingContext) -> AllowGuard:
        kind_guards.append(AllowGuard())
        return kind_guards[-1]

    def configure(registry: HostRegistry) -> None:
        registries.append(registry)
        registry.kind("acme.allow", acme_allow)

    refused = declaration_document({"id": "guard", "kind": "acme.unknown"})
    with pytest.raises(DeclarationError) as info:
        create_agent_hooks_middleware_from_declaration(refused, interceptors=interceptors, configure_registry=configure)
    assert info.value.error_class is DeclarationErrorClass.KIND_UNKNOWN

    bindings: list[dict[str, Any]] = [{"id": "acme", "kind": "acme.allow"}]
    if with_interceptors:
        bindings.append(framework_binding("allow"))
    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                declaration_document(*bindings),
                interceptors=interceptors,
                configure_registry=configure,
                record_sink=records.append,
            )
        ],
    )

    response = await agent.run("hello")

    assert response.text == "test response - hello"
    assert points(records) == [
        "agent_startup",
        "input",
        "pre_model_call",
        "post_model_call",
        "output",
        "agent_shutdown",
    ]
    expected_names = ["acme", "allow"] if with_interceptors else ["acme"]
    assert all([verdict.name for verdict in record.verdicts] == expected_names for record in records)
    # The run went through the bound interceptors: the kind's (resolved again for the run's
    # session) and, when supplied, the shared instance behind ``agent_framework.interceptor``.
    assert [ctx["input"]["content"] for ctx in kind_guards[-1].contexts_for("input")] == ["hello"]
    if with_interceptors:
        assert [ctx["input"]["content"] for ctx in guard.contexts_for("input")] == ["hello"]
    # The refused call's registry was dropped with that call; the bundle has its own.
    assert len(registries) == 2
    assert registries[0] is not registries[1]


@requires_declaration_sdk
async def test_declaration_configure_registry_is_reusable_after_the_callback_raised(
    chat_client_base: MockBaseChatClient,
) -> None:
    # A raising callback propagates as is (not wrapped, not a document refusal), and nothing is
    # cached: the next call starts from a fresh registry and builds.
    calls = 0
    registries: list[HostRegistry] = []
    guard = AllowGuard()
    interceptors = {"allow": guard}
    document = declaration_document({"id": "acme", "kind": "acme.allow"}, framework_binding("allow"))

    def configure(registry: HostRegistry) -> None:
        nonlocal calls
        calls += 1
        registries.append(registry)
        if calls == 1:
            raise RuntimeError("host setup failed")
        registry.kind("acme.allow", lambda _c, _b: AllowGuard())

    with pytest.raises(RuntimeError, match="host setup failed"):
        create_agent_hooks_middleware_from_declaration(
            document, interceptors=interceptors, configure_registry=configure
        )

    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document, interceptors=interceptors, configure_registry=configure, record_sink=records.append
            )
        ],
    )

    response = await agent.run("hello")

    assert response.text == "test response - hello"
    assert all([verdict.name for verdict in record.verdicts] == ["acme", "allow"] for record in records)
    assert [ctx["input"]["content"] for ctx in guard.contexts_for("input")] == ["hello"]
    assert calls == 2
    assert registries[0] is not registries[1]


@requires_declaration_sdk
async def test_declaration_two_factories_share_a_callback_and_interceptors(
    chat_client_base: MockBaseChatClient,
) -> None:
    # One callback and one ``interceptors`` mapping serve two factory calls: each call gets its
    # own registry, both bundles build and run, each run's records carry their own session, and
    # the first bundle is unaffected by the second.
    registries: list[HostRegistry] = []
    guard = AllowGuard()
    interceptors = {"allow": guard}

    def configure(registry: HostRegistry) -> None:
        registries.append(registry)
        registry.kind("acme.allow", lambda _c, _b: AllowGuard())

    document = declaration_document({"id": "acme", "kind": "acme.allow"}, framework_binding("allow"))
    records_first: list[InterceptionRecord] = []
    records_second: list[InterceptionRecord] = []
    first = Agent(
        client=chat_client_base,
        name="first",
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document, interceptors=interceptors, configure_registry=configure, record_sink=records_first.append
            )
        ],
    )
    second = Agent(
        client=MockBaseChatClient(),
        name="second",
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document, interceptors=interceptors, configure_registry=configure, record_sink=records_second.append
            )
        ],
    )
    assert len(registries) == 2
    assert registries[0] is not registries[1]

    assert (await first.run("one")).text == "test response - one"
    assert (await second.run("two")).text == "test response - two"
    assert (await first.run("three")).text == "test response - three"

    single_run = ["agent_startup", "input", "pre_model_call", "post_model_call", "output", "agent_shutdown"]
    assert points(records_first) == single_run * 2
    assert points(records_second) == single_run
    sessions_first = {record.session_id for record in records_first}
    sessions_second = {record.session_id for record in records_second}
    assert len(sessions_first) == 2
    assert len(sessions_second) == 1
    assert sessions_first.isdisjoint(sessions_second)
    assert all([verdict.name for verdict in record.verdicts] == ["acme", "allow"] for record in records_first)
    assert all([verdict.name for verdict in record.verdicts] == ["acme", "allow"] for record in records_second)
    # The shared interceptor instance saw every run of both agents, in order.
    assert [ctx["input"]["content"] for ctx in guard.contexts_for("input")] == ["one", "two", "three"]


@requires_declaration_sdk
@pytest.mark.parametrize(
    "document",
    [
        pytest.param(MappingProxyType(declaration_document(framework_binding("allow"))), id="mappingproxy"),
        pytest.param(UserDict(declaration_document(framework_binding("allow"))), id="userdict"),
    ],
)
async def test_declaration_value_accepts_any_mapping(
    document: Mapping[str, Any], chat_client_base: MockBaseChatClient
) -> None:
    # ``HostDeclaration.from_value`` serializes with ``json.dumps``, which takes a ``dict`` but no
    # other ``Mapping``; the factory copies the top-level mapping so the advertised type works.
    records: list[InterceptionRecord] = []
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                document, interceptors={"allow": AllowGuard()}, record_sink=records.append
            )
        ],
    )

    response = await agent.run("hello")

    assert response.text == "test response - hello"
    assert {record.declaration for record in records} == {DECLARATION_VERSION}


@requires_declaration_sdk
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(["not", "a", "document"], id="list"),
        pytest.param(42, id="number"),
        pytest.param(None, id="null"),
    ],
)
def test_declaration_non_mapping_value_gets_the_sdk_refusal(value: Any) -> None:
    # Only a top-level mapping is copied; anything else that is not a path reaches the SDK as
    # given and gets its own refusal, at the root pointer.
    with pytest.raises(DeclarationError) as info:
        create_agent_hooks_middleware_from_declaration(value)

    assert info.value.error_class is DeclarationErrorClass.MALFORMED
    assert info.value.findings[0].pointer == ""


@requires_declaration_sdk
def test_declaration_factory_accepts_a_built_host_declaration() -> None:
    from agent_hooks import DeclarationBuilder

    built: HostDeclaration = (
        DeclarationBuilder().tool_seam_host_error("terminate").bind("allow", "agent_framework.interceptor").build()
    )

    bundle = create_agent_hooks_middleware_from_declaration(built, interceptors={"allow": AllowGuard()})

    assert isinstance(bundle, MiddlewareBundle)


@requires_declaration_sdk
@pytest.mark.parametrize(
    "declaration",
    [
        pytest.param(lambda tmp_path: str(tmp_path / "missing.json"), id="str"),
        pytest.param(lambda tmp_path: tmp_path / "missing.json", id="pathlike"),
        # A string is a path, never JSON text: the text is looked up as a file and is not there.
        pytest.param(lambda tmp_path: json.dumps(declaration_document(framework_binding("allow"))), id="json-text"),
    ],
)
def test_declaration_unreadable_path_is_refused(declaration: Callable[[Path], Any], tmp_path: Path) -> None:
    with pytest.raises(DeclarationError) as info:
        create_agent_hooks_middleware_from_declaration(declaration(tmp_path), interceptors={"allow": AllowGuard()})

    assert info.value.error_class is DeclarationErrorClass.UNREADABLE
    assert info.value.findings[0].pointer == ""


@requires_declaration_sdk
async def test_declaration_streaming_run_is_buffered(chat_client_base: MockBaseChatClient) -> None:
    records: list[InterceptionRecord] = []
    chat_client_base.streaming_responses = [
        [
            ChatResponseUpdate(contents=[Content.from_text("Final ")], role="assistant"),
            ChatResponseUpdate(contents=[Content.from_text("answer")], role="assistant", finish_reason="stop"),
        ],
    ]
    agent = Agent(
        client=chat_client_base,
        middleware=[
            create_agent_hooks_middleware_from_declaration(
                declaration_document(framework_binding("allow")),
                interceptors={"allow": AllowGuard()},
                record_sink=records.append,
            )
        ],
    )

    points_at_first_update: list[str] = []
    updates: list[AgentResponseUpdate] = []
    stream = agent.run("hello", stream=True)
    async for update in stream:
        if not updates:
            points_at_first_update = points(records)
        updates.append(update)
    final = await stream.get_final_response()

    assert points_at_first_update == points(records)
    assert "output" in points_at_first_update
    assert "".join(update.text for update in updates) == "Final answer"
    assert final.text == "Final answer"
    assert {record.declaration for record in records} == {DECLARATION_VERSION}


@requires_declaration_sdk
async def test_declaration_built_emitter_works_with_a_host_owned_session(chat_client_base: MockBaseChatClient) -> None:
    from agent_framework._agent_hooks import _host_surface

    # No new factory needed for this: a sealed, declaration-built emitter is a valid host-owned
    # session for the existing ``create_agent_hooks_middleware_from_emitter`` path. The host
    # builds its registry over the surface this middleware implements.
    records: list[InterceptionRecord] = []
    registry = HostRegistry(_host_surface()).kind("acme.allow", lambda _c, _b: AllowGuard())
    emitter = InterceptionEmitter.from_declaration_value(
        declaration_document({"id": "allow", "kind": "acme.allow"}), registry
    )
    emitter.set_record_sink(records.append)
    builder = AgentContextBuilder(agent_id="host-agent", framework="agent-framework", session_id="session-1")
    agent = Agent(client=chat_client_base, middleware=[create_agent_hooks_middleware_from_emitter(emitter, builder)])

    await emitter.emit(builder.agent_startup(tools_registered=[]))
    await agent.run("first turn")
    await agent.run("second turn")
    await emitter.emit(builder.agent_shutdown(reason="completed"))

    assert {record.session_id for record in records} == {"session-1"}
    assert [record.sequence for record in records] == list(range(len(records)))
    assert {record.declaration for record in records} == {DECLARATION_VERSION}


# endregion
