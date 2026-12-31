# Copyright (c) Microsoft. All rights reserved.

import sys
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

from openai import AsyncAzureOpenAI
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pytest import FixtureRequest, fixture, skip

# Lets tests import helper modules by name when pytest runs with --import-mode=importlib.
# Appended, not inserted first: other packages import their own ``conftest`` by name in the same run.
_TEST_DIR = str(Path(__file__).parent)
if _TEST_DIR not in sys.path:
    sys.path.append(_TEST_DIR)

# Temporarily skips every OpenAI integration test while the CI OpenAI API key is rejected.
# Set to None to run the OpenAI integration tests again.
OPENAI_INTEGRATION_TESTS_SKIP_REASON: str | None = (
    "OpenAI integration tests are temporarily disabled: the CI OpenAI API key is invalid."
)


@fixture(autouse=True)
def _skip_openai_integration_tests(request: FixtureRequest) -> None:
    """Skip OpenAI integration tests while OPENAI_INTEGRATION_TESTS_SKIP_REASON is set."""
    # Azure-marked tests use Azure OpenAI credentials, not the broken OpenAI key, and have their own skip switch.
    if (
        OPENAI_INTEGRATION_TESTS_SKIP_REASON
        and request.node.get_closest_marker("integration") is not None
        and request.node.get_closest_marker("azure") is None
    ):
        skip(OPENAI_INTEGRATION_TESTS_SKIP_REASON)


def _reset_env(monkeypatch, env_names: list[str]) -> None:  # type: ignore
    for env_name in env_names:
        monkeypatch.delenv(env_name, raising=False)  # type: ignore


# region Connector Settings fixtures
@fixture
def exclude_list(request: Any) -> list[str]:
    """Fixture that returns a list of environment variables to exclude."""
    return request.param if hasattr(request, "param") else []


@fixture
def override_env_param_dict(request: Any) -> dict[str, str]:
    """Fixture that returns a dict of environment variables to override."""
    return request.param if hasattr(request, "param") else {}


@fixture()
def openai_unit_test_env(monkeypatch, exclude_list, override_env_param_dict):  # type: ignore
    """Fixture to set environment variables for OpenAISettings."""
    if exclude_list is None:
        exclude_list = []

    if override_env_param_dict is None:
        override_env_param_dict = {}

    _reset_env(
        monkeypatch,
        [
            "OPENAI_API_KEY",
            "OPENAI_ORG_ID",
            "OPENAI_PROJECT_ID",
            "OPENAI_MODEL",
            "OPENAI_EMBEDDING_MODEL",
            "OPENAI_CHAT_COMPLETION_MODEL",
            "OPENAI_CHAT_MODEL",
            "OPENAI_API_VERSION",
            "OPENAI_BASE_URL",
            "AZURE_OPENAI_ENDPOINT",
            "AZURE_OPENAI_BASE_URL",
            "AZURE_OPENAI_API_KEY",
            "AZURE_OPENAI_CHAT_COMPLETION_MODEL",
            "AZURE_OPENAI_CHAT_MODEL",
            "AZURE_OPENAI_EMBEDDING_MODEL",
            "AZURE_OPENAI_MODEL",
            "AZURE_OPENAI_API_VERSION",
        ],
    )

    env_vars = {
        "OPENAI_API_KEY": "test-dummy-key",
        "OPENAI_ORG_ID": "test_org_id",
        "OPENAI_MODEL": "test_model",
        "OPENAI_EMBEDDING_MODEL": "test_embedding_model",
    }

    env_vars.update(override_env_param_dict)  # type: ignore

    for key, value in env_vars.items():
        if key in exclude_list:
            monkeypatch.delenv(key, raising=False)  # type: ignore
            continue
        monkeypatch.setenv(key, value)  # type: ignore

    return env_vars


@fixture()
def azure_openai_unit_test_env(monkeypatch, exclude_list, override_env_param_dict):  # type: ignore
    """Fixture to set environment variables for Azure-backed OpenAI tests."""
    if exclude_list is None:
        exclude_list = []

    if override_env_param_dict is None:
        override_env_param_dict = {}

    _reset_env(
        monkeypatch,
        [
            "OPENAI_API_KEY",
            "OPENAI_ORG_ID",
            "OPENAI_PROJECT_ID",
            "OPENAI_MODEL",
            "OPENAI_EMBEDDING_MODEL",
            "OPENAI_CHAT_COMPLETION_MODEL",
            "OPENAI_CHAT_MODEL",
            "OPENAI_API_VERSION",
            "OPENAI_BASE_URL",
            "AZURE_OPENAI_ENDPOINT",
            "AZURE_OPENAI_BASE_URL",
            "AZURE_OPENAI_API_KEY",
            "AZURE_OPENAI_CHAT_COMPLETION_MODEL",
            "AZURE_OPENAI_CHAT_MODEL",
            "AZURE_OPENAI_EMBEDDING_MODEL",
            "AZURE_OPENAI_MODEL",
            "AZURE_OPENAI_API_VERSION",
        ],
    )

    env_vars = {
        "AZURE_OPENAI_ENDPOINT": "https://test-endpoint.openai.azure.com",
        "AZURE_OPENAI_CHAT_COMPLETION_MODEL": "test_chat_deployment",
        "AZURE_OPENAI_CHAT_MODEL": "test_responses_deployment",
        "AZURE_OPENAI_EMBEDDING_MODEL": "test_embedding_deployment",
        "AZURE_OPENAI_MODEL": "test_deployment",
        "AZURE_OPENAI_API_KEY": "test_api_key",
        "AZURE_OPENAI_API_VERSION": "2024-12-01-preview",
    }

    env_vars.update(override_env_param_dict)  # type: ignore

    for key, value in env_vars.items():
        if key in exclude_list:
            monkeypatch.delenv(key, raising=False)  # type: ignore
            continue
        monkeypatch.setenv(key, value)  # type: ignore

    return env_vars


@fixture
def azure_sdk_client_factory() -> Callable[[str | None], AsyncAzureOpenAI]:
    """Return a factory for dummy AsyncAzureOpenAI clients with an optional deployment."""

    def create_client(deployment: str | None) -> AsyncAzureOpenAI:
        kwargs: dict[str, Any] = {
            "api_key": "dummy",
            "azure_endpoint": "https://example.openai.azure.com",
            "api_version": "2025-01-01-preview",
        }
        if deployment is not None:
            kwargs["azure_deployment"] = deployment
        return AsyncAzureOpenAI(**kwargs)

    return create_client


@fixture
def terminal_response_factory() -> Callable[[str, str, str, str | None, str, list[dict[str, Any]] | None], MagicMock]:
    """Build raw Responses API results for tool-loop tests."""

    def create_response(
        response_id: str,
        output_type: str,
        status: str,
        incomplete_reason: str | None,
        call_status: str,
        azure_content_filters: list[dict[str, Any]] | None,
    ) -> MagicMock:
        response = MagicMock()
        response.id = response_id
        response.conversation = None
        response.model = "test-model"
        response.created_at = 1_700_000_000
        response.usage = None
        response.status = status
        response.incomplete_details = MagicMock(reason=incomplete_reason) if incomplete_reason else None
        response.metadata = {}
        if output_type == "function_call":
            item = MagicMock(
                type="function_call", call_id="call_1", arguments='{"to": "bob"}', id="fc_1", status=call_status
            )
            item.name = "send_email"
        else:
            item = MagicMock(
                type="message",
                content=[MagicMock(type="output_text", text="Email sent.", annotations=[], logprobs=None)],
            )
        response.output = [item]
        response.parse = MagicMock(return_value=response)
        response.headers = {}
        if azure_content_filters is not None:
            response.model_extra = {"content_filters": azure_content_filters}
        return response

    return create_response


# region Observability fixtures
@fixture
def enable_instrumentation(request: Any) -> bool:
    """Fixture that returns a boolean indicating if Otel is enabled."""
    return request.param if hasattr(request, "param") else True


@fixture
def enable_sensitive_data(request: Any) -> bool:
    """Fixture that returns a boolean indicating if sensitive data is enabled."""
    return request.param if hasattr(request, "param") else True


@fixture
def span_exporter(monkeypatch, enable_instrumentation: bool, enable_sensitive_data: bool) -> Generator[SpanExporter]:
    """Fixture to remove environment variables for ObservabilitySettings."""
    env_vars = [
        "ENABLE_INSTRUMENTATION",
        "ENABLE_SENSITIVE_DATA",
        "ENABLE_CONSOLE_EXPORTERS",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
        "OTEL_SERVICE_NAME",
        "OTEL_SERVICE_VERSION",
        "OTEL_RESOURCE_ATTRIBUTES",
    ]

    for key in env_vars:
        monkeypatch.delenv(key, raising=False)  # type: ignore
    monkeypatch.setenv("ENABLE_INSTRUMENTATION", str(enable_instrumentation))  # type: ignore
    if not enable_instrumentation:
        enable_sensitive_data = False
    monkeypatch.setenv("ENABLE_SENSITIVE_DATA", str(enable_sensitive_data))  # type: ignore
    import importlib

    import agent_framework.observability as observability
    from opentelemetry import trace

    importlib.reload(observability)

    observability_settings = observability.ObservabilitySettings()

    if enable_instrumentation or enable_sensitive_data:
        from opentelemetry.sdk.trace import TracerProvider

        tracer_provider = TracerProvider(resource=cast(Any, observability_settings)._resource)
        trace.set_tracer_provider(tracer_provider)

    monkeypatch.setattr(observability, "OBSERVABILITY_SETTINGS", observability_settings, raising=False)  # type: ignore

    with (
        patch("agent_framework.observability.OBSERVABILITY_SETTINGS", observability_settings),
        patch("agent_framework.observability.configure_otel_providers"),
    ):
        exporter = InMemorySpanExporter()
        if enable_instrumentation or enable_sensitive_data:
            current_tracer_provider = trace.get_tracer_provider()
            if not hasattr(current_tracer_provider, "add_span_processor"):
                raise RuntimeError("Tracer provider does not support adding span processors.")

            current_tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))  # type: ignore

        yield exporter
        exporter.clear()
