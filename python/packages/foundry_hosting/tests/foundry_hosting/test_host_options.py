# Copyright (c) Microsoft. All rights reserved.

"""Verify explicit framework settings and the unvalidated AgentServer constructor boundary."""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

import pytest
from agent_framework import Workflow
from azure.ai.agentserver.core import AgentConfig
from azure.ai.agentserver.responses import ResponsesServerOptions

from agent_framework_foundry_hosting import InvocationsWorkflowHostServer, ResponsesWorkflowHostServer, WorkflowTurn
from agent_framework_foundry_hosting._shared import resolve_agent

from .host_consistency_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    ACCEPTED_FACTORY_FORMS,
    REJECTED_FACTORIES,
    MinimalAgent,
    build_host,
    build_minimal_workflow,
    make_factory,
)


def _construct_with_factory(host_type: type[Any], factory: Any) -> Any:
    if "Workflow" in host_type.__name__:
        return host_type(factory, parse_input=lambda request: WorkflowTurn(input="x"))
    return host_type(factory)


@pytest.mark.parametrize("form", ACCEPTED_FACTORY_FORMS)
async def test_every_host_passes_the_request_to_each_accepted_factory_form(host_type: type[Any], form: str) -> None:
    received: list[object] = []
    request = object()
    if "Workflow" in host_type.__name__:
        host = _construct_with_factory(host_type, make_factory(form, build_minimal_workflow, received))
        built = await host._workflow_resolver.resolve(request)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(built, Workflow)
    else:
        host = _construct_with_factory(host_type, make_factory(form, MinimalAgent, received))
        built = await resolve_agent(host._agent_source, request)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(built, MinimalAgent)
    assert received == [request]


@pytest.mark.parametrize("form", sorted(REJECTED_FACTORIES))
def test_every_host_rejects_a_factory_that_cannot_receive_the_request(host_type: type[Any], form: str) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises(TypeError, match="factory must accept the request"),
    ):
        _construct_with_factory(host_type, REJECTED_FACTORIES[form])
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["ResponsesHostServer"], indirect=True)
def test_removed_approval_store_keyword_fails_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises(TypeError, match="function_approval_store_provider"),
    ):
        host_constructor(function_approval_store_provider=None)
    initialize.assert_not_called()


@pytest.mark.parametrize(
    "settings",
    [
        None,
        {},
        MappingProxyType({}),
        {"default_model": "sdk-owned", "custom_sdk_setting": {"value": object()}},
        MappingProxyType({"steerable_conversations": True, "custom_sdk_setting": object()}),
    ],
)
def test_agent_server_kwargs_are_forwarded_without_validation_or_mutation(
    host_type: type[Any], host_constructor: partial[Any], settings: Mapping[str, Any] | None
) -> None:
    before = dict(settings or {})
    sdk_host = host_type.__bases__[0]
    with (
        patch.object(sdk_host, "__init__", side_effect=RuntimeError("SDK construction failed")) as initialize,
        pytest.raises(RuntimeError, match="SDK construction failed"),
    ):
        host_constructor(agent_server_kwargs=settings)
    initialize.assert_called_once()
    forwarded = initialize.call_args.kwargs
    assert "agent_server_kwargs" not in forwarded
    for key, value in before.items():
        assert forwarded[key] is value
    assert dict(settings or {}) == before


@pytest.mark.parametrize("log_level", [None, "DEBUG"])
def test_log_level_is_forwarded_unchanged_to_agent_server(
    host_type: type[Any], host_constructor: partial[Any], log_level: str | None
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__", side_effect=RuntimeError("SDK boundary")) as initialize,
        pytest.raises(RuntimeError, match="SDK boundary"),
    ):
        host_constructor(log_level=log_level)
    assert initialize.call_args.kwargs["log_level"] == log_level


@pytest.mark.parametrize("interval", [True, 1.5, "5", 0, -1])
def test_invalid_explicit_heartbeats_fail_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any], interval: Any
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises((TypeError, ValueError), match="sse_keep_alive_interval_seconds"),
    ):
        host_constructor(sse_keep_alive_interval_seconds=interval)
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["ResponsesHostServer", "ResponsesWorkflowHostServer"], indirect=True)
@pytest.mark.parametrize(
    "settings",
    [
        {"shutdown_grace_period_seconds": True},
        {"shutdown_grace_period_seconds": 0},
        {"shutdown_grace_period_seconds": -1},
        {"background_recovery": None},
        {"background_recovery": 1},
    ],
)
def test_invalid_responses_settings_fail_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any], settings: dict[str, Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises((TypeError, ValueError), match=next(iter(settings))),
    ):
        host_constructor(**settings)
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["ResponsesHostServer", "ResponsesWorkflowHostServer"], indirect=True)
def test_removed_resilient_background_host_setting_is_rejected(
    host_type: type[Any], host_constructor: partial[Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises(TypeError, match="resilient_background"),
    ):
        host_constructor(resilient_background=True)
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["ResponsesHostServer"], indirect=True)
@pytest.mark.parametrize("limit", [None, 3])
def test_history_limit_inherits_sdk_default_or_sets_an_explicit_cap(
    host_type: type[Any], host_constructor: partial[Any], monkeypatch: pytest.MonkeyPatch, limit: int | None
) -> None:
    monkeypatch.setenv("DEFAULT_FETCH_HISTORY_ITEM_COUNT", "7")
    with (
        patch.object(host_type.__bases__[0], "__init__", side_effect=RuntimeError("SDK boundary")) as initialize,
        pytest.raises(RuntimeError, match="SDK boundary"),
    ):
        host_constructor(max_history_items=limit)
    options = initialize.call_args.kwargs["options"]
    expected = ResponsesServerOptions().default_fetch_history_count if limit is None else limit
    assert options.default_fetch_history_count == expected
    assert options.default_model is None
    assert options.steerable_conversations is False


@pytest.mark.parametrize("host_type", ["ResponsesHostServer", "ResponsesWorkflowHostServer"], indirect=True)
def test_response_operational_settings_reach_the_sdk(host_type: type[Any], host_constructor: partial[Any]) -> None:
    settings: dict[str, Any] = {
        "sse_keep_alive_interval_seconds": 3,
        "shutdown_grace_period_seconds": 2,
        "background_recovery": True,
    }
    if host_type.__name__ == "ResponsesHostServer":
        settings.update(history_source="inference_service", background_source="inference_service")
    with (
        patch.object(host_type.__bases__[0], "__init__", side_effect=RuntimeError("SDK boundary")) as initialize,
        pytest.raises(RuntimeError, match="SDK boundary"),
    ):
        host_constructor(**settings)
    options = initialize.call_args.kwargs["options"]
    assert options.sse_keep_alive_interval_seconds == 3
    assert options.shutdown_grace_period_seconds == 2
    assert options.resilient_background is True


@pytest.mark.parametrize("host_type", ["InvocationsHostServer", "InvocationsWorkflowHostServer"], indirect=True)
@pytest.mark.parametrize("environment, explicit", [(None, None), ("0", None), ("3", None), ("3", 5)])
def test_invocations_heartbeat_configuration_is_per_host(
    host_constructor: partial[Any],
    monkeypatch: pytest.MonkeyPatch,
    environment: str | None,
    explicit: int | None,
) -> None:
    if environment is None:
        monkeypatch.delenv("SSE_KEEPALIVE_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("SSE_KEEPALIVE_INTERVAL", environment)
    inherited_interval = AgentConfig.from_env().sse_keepalive_interval
    if environment is not None:
        assert inherited_interval == int(environment)
    configured = host_constructor(sse_keep_alive_interval_seconds=explicit)
    inherited = host_constructor()
    assert configured.config.sse_keepalive_interval == (explicit if explicit is not None else inherited_interval)
    assert inherited.config.sse_keepalive_interval == inherited_interval
    assert configured.config is not inherited.config


@pytest.mark.parametrize("host_type", ["ResponsesHostServer"], indirect=True)
@pytest.mark.parametrize(
    "settings",
    [
        {"max_history_items": True},
        {"max_history_items": 1.5},
        {"max_history_items": 0},
        {"max_history_items": -1},
        {"max_history_items": 3, "history_source": "agent_managed"},
        {"max_history_items": 3, "history_source": "inference_service"},
        {"background_recovery": True},
    ],
)
def test_agent_setting_applicability_fails_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any], settings: dict[str, Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises((TypeError, ValueError), match=next(iter(settings))),
    ):
        host_constructor(**settings)
    initialize.assert_not_called()


async def test_shutdown_handlers_chain_after_on_shutdown_on_every_host(
    host_type: type[Any], host_constructor: partial[Any]
) -> None:
    calls: list[str] = []
    host = host_constructor(on_shutdown=lambda: calls.append("on_shutdown"))

    async def first() -> None:
        calls.append("first")

    async def second() -> None:
        calls.append("second")

    host.shutdown_handler(first)
    host.shutdown_handler(second)
    await host._dispatch_shutdown()  # pyright: ignore[reportPrivateUsage]

    assert calls == ["on_shutdown", "first", "second"]


@pytest.mark.parametrize("host_type", ["InvocationsHostServer", "InvocationsWorkflowHostServer"], indirect=True)
@pytest.mark.parametrize("wait", [None, 7])
def test_invocations_shutdown_wait_reaches_the_sdk_only_when_supplied(
    host_type: type[Any], host_constructor: partial[Any], wait: int | None
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__", side_effect=RuntimeError("SDK boundary")) as initialize,
        pytest.raises(RuntimeError, match="SDK boundary"),
    ):
        host_constructor(shutdown_grace_period_seconds=wait)
    forwarded = initialize.call_args.kwargs
    if wait is None:
        assert "graceful_shutdown_timeout" not in forwarded
    else:
        assert forwarded["graceful_shutdown_timeout"] == wait
        # The installed SDK accepts the keyword.
        host_constructor(shutdown_grace_period_seconds=wait)


@pytest.mark.parametrize("host_type", ["InvocationsHostServer", "InvocationsWorkflowHostServer"], indirect=True)
@pytest.mark.parametrize(
    "settings",
    [
        {"shutdown_grace_period_seconds": True},
        {"shutdown_grace_period_seconds": 1.5},
        {"shutdown_grace_period_seconds": 0},
        {"shutdown_grace_period_seconds": -1},
        {"on_shutdown": "not callable"},
    ],
)
def test_invalid_invocations_shutdown_settings_fail_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any], settings: dict[str, Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises((TypeError, ValueError), match=next(iter(settings))),
    ):
        host_constructor(**settings)
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["InvocationsHostServer", "InvocationsWorkflowHostServer"], indirect=True)
def test_invocations_shutdown_wait_collides_with_the_same_sdk_keyword(host_constructor: partial[Any]) -> None:
    with pytest.raises(TypeError, match="graceful_shutdown_timeout"):
        host_constructor(shutdown_grace_period_seconds=5, agent_server_kwargs={"graceful_shutdown_timeout": 9})


WORKFLOW_HOSTS = [ResponsesWorkflowHostServer, InvocationsWorkflowHostServer]


@pytest.mark.parametrize("workflow_host", WORKFLOW_HOSTS)
@pytest.mark.parametrize("value", [1, "true", None])
def test_workflow_hosts_reject_a_reclaim_setting_that_is_not_a_boolean(workflow_host: type[Any], value: Any) -> None:
    with (
        patch.object(workflow_host.__bases__[0], "__init__") as initialize,
        pytest.raises(TypeError, match="reclaim_superseded_state must be a boolean"),
    ):
        build_host(workflow_host, reclaim_superseded_state=value)
    initialize.assert_not_called()


@pytest.mark.parametrize("workflow_host", WORKFLOW_HOSTS)
def test_workflow_hosts_keep_superseded_state_by_default(workflow_host: type[Any]) -> None:
    assert build_host(workflow_host)._reclaim_superseded_state is False  # pyright: ignore[reportPrivateUsage]
    reclaiming = build_host(workflow_host, reclaim_superseded_state=True)
    assert reclaiming._reclaim_superseded_state is True  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("workflow_host", WORKFLOW_HOSTS)
@pytest.mark.parametrize(
    ("value", "error"),
    [(0, ValueError), (-1, ValueError), (True, TypeError), ("4096", TypeError), (1.5, TypeError), (None, TypeError)],
)
def test_workflow_hosts_reject_an_invalid_stored_output_limit(
    workflow_host: type[Any], value: Any, error: type[Exception]
) -> None:
    with (
        patch.object(workflow_host.__bases__[0], "__init__") as initialize,
        pytest.raises(error, match="max_stored_output_bytes"),
    ):
        build_host(workflow_host, max_stored_output_bytes=value)
    initialize.assert_not_called()
