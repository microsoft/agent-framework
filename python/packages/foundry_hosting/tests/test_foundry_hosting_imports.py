# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import inspect
import subprocess
import sys
import textwrap
from typing import Any, cast
from unittest.mock import patch

import agent_framework_foundry_hosting_invocations as invocations
import agent_framework_foundry_hosting_responses as responses
import pytest

import agent_framework_foundry_hosting as hosting

_PROTOCOL_PACKAGES: dict[str, Any] = {"Responses": responses, "Invocations": invocations}


def _host(name: str) -> Any:
    return getattr(_PROTOCOL_PACKAGES["Responses" if name.startswith("Responses") else "Invocations"], name)


def test_package_import_is_lazy() -> None:
    code = textwrap.dedent(
        """
        import sys

        import agent_framework_foundry_hosting

        assert "agent_framework_foundry_hosting_invocations._invocations_agent" not in sys.modules
        assert "agent_framework_foundry_hosting_invocations._invocations_shared" not in sys.modules
        assert "agent_framework_foundry_hosting_invocations._invocations_workflow" not in sys.modules
        assert "agent_framework_foundry_hosting_responses._responses_agent" not in sys.modules
        assert "agent_framework_foundry_hosting_responses._responses_shared" not in sys.modules
        assert "agent_framework_foundry_hosting_responses._responses_workflow" not in sys.modules
        assert "agent_framework_foundry._toolbox" not in sys.modules
        assert "agent_framework_foundry_hosting._shared" not in sys.modules
        assert "azure.ai.agentserver.responses" not in sys.modules
        assert "azure.ai.agentserver.invocations" not in sys.modules
        """
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True)


def test_allowed_request_field_exports_do_not_load_protocol_modules() -> None:
    code = textwrap.dedent(
        """
        import sys

        from agent_framework_foundry_hosting_invocations import (
            INVOCATIONS_ALLOWED_REQUEST_FIELDS,
        )
        from agent_framework_foundry_hosting_responses import (
            RESPONSES_ALLOWED_REQUEST_FIELDS,
        )

        assert isinstance(INVOCATIONS_ALLOWED_REQUEST_FIELDS, frozenset)
        assert isinstance(RESPONSES_ALLOWED_REQUEST_FIELDS, frozenset)
        assert {"messages", "stream"} <= INVOCATIONS_ALLOWED_REQUEST_FIELDS
        assert {"input", "stream"} <= RESPONSES_ALLOWED_REQUEST_FIELDS
        assert "agent_framework_foundry_hosting._shared" not in sys.modules
        assert "agent_framework_foundry_hosting_invocations._invocations_agent" not in sys.modules
        assert "agent_framework_foundry_hosting_responses._responses_agent" not in sys.modules
        """
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True)


@pytest.mark.parametrize("protocol", ["Responses", "Invocations"])
@pytest.mark.parametrize("workflow_first", [False, True])
def test_protocol_hosts_import_independently_in_either_order(protocol: str, workflow_first: bool) -> None:
    agent = f"{protocol}HostServer"
    workflow = f"{protocol}WorkflowHostServer"
    names = (workflow, agent) if workflow_first else (agent, workflow)
    other_module = "agent" if workflow_first else "workflow"
    base = "ResponsesAgentServerHost" if protocol == "Responses" else "InvocationAgentServerHost"
    sdk_module = "responses.hosting" if protocol == "Responses" else "invocations"
    package = f"agent_framework_foundry_hosting_{protocol.lower()}"
    code = textwrap.dedent(
        f"""
        import sys

        from {package} import {names[0]}
        assert "{package}._{protocol.lower()}_{other_module}" not in sys.modules
        from {package} import {names[1]}
        from azure.ai.agentserver.{sdk_module} import {base}

        assert {agent}.__bases__ == ({base},)
        assert {workflow}.__bases__ == ({base},)
        """
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True)


@pytest.mark.parametrize(
    ("package", "names"),
    [
        (
            hosting,
            (
                "AgentSessionConflictError",
                "AgentSessionStoreProvider",
                "CheckpointStoreProvider",
                "ContextScopedStoreProvider",
                "FoundryAgentSessionStore",
                "FoundryCheckpointStore",
                "FoundryRequestScope",
                "ParsedHostedAgentRequest",
                "StoreProvider",
                "WorkflowTurn",
                "WorkflowSource",
                "InvalidHostedRequest",
                "DEFAULT_OAUTH_CONSENT_ORIGINS",
            ),
        ),
        (
            responses,
            (
                "ResponsesHostServer",
                "ResponsesRequest",
                "ResponsesWorkflowHostServer",
                "RESPONSES_ALLOWED_REQUEST_FIELDS",
            ),
        ),
        (
            invocations,
            ("InvocationsHostServer", "InvocationsWorkflowHostServer", "INVOCATIONS_ALLOWED_REQUEST_FIELDS"),
        ),
    ],
    ids=["shared", "responses", "invocations"],
)
def test_package_exports_match_runtime_and_typing_namespace(package: Any, names: tuple[str, ...]) -> None:
    import agent_framework.foundry as foundry

    for name in names:
        assert name in package.__all__
        assert name in dir(package)
        assert name in dir(foundry)
        assert getattr(foundry, name) is getattr(package, name)


def test_shared_package_does_not_export_protocol_hosts() -> None:
    for name in ("ResponsesHostServer", "InvocationsHostServer", "ResponsesRequest", "FoundryToolbox"):
        assert name not in hosting.__all__
        with pytest.raises(AttributeError, match=name):
            getattr(hosting, name)


@pytest.mark.parametrize("protocol", ["Responses", "Invocations"])
def test_host_signatures_expose_only_the_selected_execution_model(protocol: str) -> None:
    agent_host = getattr(_PROTOCOL_PACKAGES[protocol], f"{protocol}HostServer")
    workflow_host = getattr(_PROTOCOL_PACKAGES[protocol], f"{protocol}WorkflowHostServer")
    agent_parameters = inspect.signature(agent_host).parameters
    workflow_parameters = inspect.signature(workflow_host).parameters
    parser = "parse_input"

    assert agent_parameters["agent"].default is inspect.Parameter.empty
    assert "workflow" not in agent_parameters
    assert workflow_parameters["workflow"].default is inspect.Parameter.empty
    assert workflow_parameters[parser].default is inspect.Parameter.empty
    assert workflow_parameters[parser].kind is inspect.Parameter.KEYWORD_ONLY
    for legacy in ("parse_response", "parse_request"):
        assert legacy not in agent_parameters
        assert legacy not in workflow_parameters
    assert "checkpoint_store_provider" in workflow_parameters
    assert "checkpoint_store_provider" not in agent_parameters
    for name in ("agent", "agent_session_store_provider", "history_source", "background_source", "extra_fields"):
        assert name not in workflow_parameters
    assert agent_parameters[parser].default is None
    assert agent_parameters["extra_fields"].default == "warn"
    for removed in ("prepare_options", "unsupported_options"):
        assert removed not in agent_parameters
        assert removed not in workflow_parameters
    for parameters in (agent_parameters, workflow_parameters):
        for name in ("log_level", "agent_server_kwargs"):
            assert parameters[name].default is None
            assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert all(parameter.kind is not inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
    if protocol == "Responses":
        assert "response_store" in agent_parameters
        assert "store" not in agent_parameters


@pytest.mark.parametrize("protocol", ["Responses", "Invocations"])
@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="zero-argument"),
        pytest.param(lambda model="gpt-4": None, id="optional-configuration"),
        pytest.param(lambda **request: None, id="variadic-keyword-request"),
        pytest.param(lambda request, dependency: None, id="required-positional-dependency"),
        pytest.param(lambda request, *, dependency: None, id="required-keyword-dependency"),
        pytest.param(dict, id="uninspectable"),
    ],
)
def test_agent_hosts_reject_ambiguous_factories_before_sdk_construction(protocol: str, factory: Any) -> None:
    host = getattr(_PROTOCOL_PACKAGES[protocol], f"{protocol}HostServer")
    base = (
        "azure.ai.agentserver.responses.hosting.ResponsesAgentServerHost"
        if protocol == "Responses"
        else "azure.ai.agentserver.invocations.InvocationAgentServerHost"
    )
    with patch(f"{base}.__init__", return_value=None) as initialize:
        with pytest.raises(TypeError, match="agent factory must accept the request"):
            host(agent=factory)
        initialize.assert_not_called()


@pytest.mark.parametrize(
    ("protocol", "setting"),
    [
        ("Responses", "agent"),
        ("Responses", "agent_session_store_provider"),
        ("Responses", "function_approval_store_provider"),
        ("Responses", "history_source"),
        ("Responses", "background_source"),
        ("Responses", "extra_fields"),
        ("Responses", "prepare_options"),
        ("Responses", "store"),
        ("Invocations", "agent"),
        ("Invocations", "agent_session_store_provider"),
        ("Invocations", "extra_fields"),
        ("Invocations", "prepare_options"),
    ],
)
def test_workflow_hosts_reject_agent_settings_before_sdk_construction(protocol: str, setting: str) -> None:
    workflow_host = getattr(_PROTOCOL_PACKAGES[protocol], f"{protocol}WorkflowHostServer")
    parser = "parse_input"
    values: dict[str, Any] = {parser: lambda _: None, setting: None}
    base = (
        "azure.ai.agentserver.responses.hosting.ResponsesAgentServerHost"
        if protocol == "Responses"
        else "azure.ai.agentserver.invocations.InvocationAgentServerHost"
    )
    with patch(f"{base}.__init__", return_value=None) as initialize:
        with pytest.raises(TypeError, match=setting):
            workflow_host(workflow=lambda _: None, **values)
        initialize.assert_not_called()


@pytest.mark.parametrize("protocol", ["Responses", "Invocations"])
def test_workflow_hosts_validate_factories_and_parsers_at_construction(protocol: str) -> None:
    workflow_host = getattr(_PROTOCOL_PACKAGES[protocol], f"{protocol}WorkflowHostServer")
    parser = "parse_input"
    with pytest.raises(TypeError, match=parser):
        workflow_host(workflow=lambda _: None, **{parser: None})
    with pytest.raises(TypeError, match="workflow factory must accept the request"):
        workflow_host(workflow=lambda: None, **{parser: lambda _: None})


def test_legacy_responses_request_name_is_not_exported() -> None:
    assert "HostedResponseRequest" not in responses.__all__
    assert "HostedResponseRequest" not in dir(responses)
    with pytest.raises(AttributeError, match="HostedResponseRequest"):
        responses.__getattr__("HostedResponseRequest")


def test_responses_lazy_export_preserves_import_failure_cause() -> None:
    cause = AttributeError("missing dependency export")
    with (
        patch.object(responses.importlib, "import_module", side_effect=cause),
        pytest.raises(ImportError, match="Failed to resolve public export") as exc_info,
    ):
        responses.__getattr__("ResponsesHostServer")

    assert exc_info.value.__cause__ is cause


@pytest.mark.parametrize(
    ("name", "legacy"),
    [
        ("ResponsesWorkflowHostServer", "parse_response"),
        ("InvocationsHostServer", "parse_request"),
        ("InvocationsWorkflowHostServer", "parse_request"),
    ],
)
def test_legacy_parser_names_are_not_silently_forwarded_to_sdk(name: str, legacy: str) -> None:
    host = _host(name)
    source = "workflow" if "Workflow" in name else "agent"
    values = {source: lambda _: None, "parse_input": lambda _: None, legacy: lambda _: None}
    base = (
        "azure.ai.agentserver.responses.hosting.ResponsesAgentServerHost"
        if name.startswith("Responses")
        else "azure.ai.agentserver.invocations.InvocationAgentServerHost"
    )
    with patch(f"{base}.__init__", return_value=None) as initialize:
        with pytest.raises(TypeError, match=legacy):
            host(**values)
        initialize.assert_not_called()


@pytest.mark.parametrize("protocol", ["Responses", "Invocations"])
@pytest.mark.parametrize("removed", ["prepare_options", "unsupported_options"])
def test_agent_hosts_reject_removed_option_settings(protocol: str, removed: str) -> None:
    host = getattr(_PROTOCOL_PACKAGES[protocol], f"{protocol}HostServer")
    with pytest.raises(TypeError, match=removed):
        host(agent=lambda request: None, **{removed: None})


def test_responses_workflow_host_rejects_removed_options() -> None:
    with pytest.raises(TypeError, match="options"):
        cast(Any, responses.ResponsesWorkflowHostServer)(
            workflow=lambda _: None,
            parse_input=lambda _: None,
            options=None,
        )
