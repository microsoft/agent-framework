# Copyright (c) Microsoft. All rights reserved.

"""Verify that the four hosts report each class of request failure in one consistent way.

Responses hosts report a failure inside the response (``response.failed`` with a code). Invocations hosts
report an HTTP status and one error object, ``{"message", "code", "status"}``, in a JSON body or an SSE event.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_framework_foundry_hosting import (
    AgentSessionConflictError,
    InvalidHostedRequest,
    InvocationsHostServer,
    InvocationsWorkflowHostServer,
)
from agent_framework_foundry_hosting._shared import WorkflowConflictError

from .host_consistency_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    build_host,
    failed_turn,
    is_responses_host,
    is_workflow_host,
    post_turn,
)

SECRET = "library detail that the caller must not see"


def _factory_runs_in_the_stream(host_type: type[Any], stream: bool) -> bool:
    """Whether a factory failure of this Invocations host is an SSE ``error`` event and not a JSON error.

    The agent host calls the parser, which selects the transport, before the factory. The workflow host
    calls the factory first, so its factory failure is always a JSON error.
    """
    return stream and not is_workflow_host(host_type)


@pytest.mark.parametrize("stream", [False, True])
async def test_every_host_reports_input_that_the_parser_rejects_with_its_reason(
    host_type: type[Any], stream: bool
) -> None:
    def parse(request: Any) -> Any:
        raise InvalidHostedRequest("The ticket ID is missing.")

    failure = await failed_turn(build_host(host_type, parse_input=parse), stream=stream)

    assert failure.message == "The ticket ID is missing."
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "invalid_prompt")
    else:
        # The parser decides the transport, so a rejected request is always a JSON error.
        assert (failure.http_status, failure.code, failure.status) == (400, "invalid_request", 400)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error_type", [ValueError, TypeError, KeyError, RuntimeError])
async def test_every_host_hides_an_exception_that_the_parser_raises(
    host_type: type[Any], error_type: type[Exception], stream: bool
) -> None:
    def parse(request: Any) -> Any:
        raise error_type(SECRET)

    failure = await failed_turn(build_host(host_type, parse_input=parse), stream=stream)

    assert SECRET not in failure.text
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "server_error")
    else:
        assert (failure.http_status, failure.code, failure.status) == (500, "request_preparation_failed", 500)
        assert failure.message == "Failed to prepare invocation request."


@pytest.mark.parametrize("stream", [False, True])
async def test_every_host_reports_a_parser_result_of_the_wrong_type_as_a_host_error(
    host_type: type[Any], stream: bool
) -> None:
    failure = await failed_turn(build_host(host_type, parse_input=lambda request: {"input": "x"}), stream=stream)

    expected = "WorkflowTurn" if is_workflow_host(host_type) else "ParsedHostedAgentRequest"
    assert failure.message == f"parse_input must return {expected}."
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "server_error")
    else:
        assert (failure.http_status, failure.code, failure.status) == (500, "request_preparation_failed", 500)


@pytest.mark.parametrize("stream", [False, True])
async def test_every_host_reports_a_request_that_the_factory_rejects_with_its_reason(
    host_type: type[Any], stream: bool
) -> None:
    def create(request: Any) -> Any:
        raise InvalidHostedRequest("This tenant has no agent.")

    failure = await failed_turn(build_host(host_type, source=create), stream=stream)

    assert failure.message == "This tenant has no agent."
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "invalid_prompt")
    else:
        assert (failure.code, failure.status) == ("invalid_request", 400)
        assert failure.http_status == (200 if _factory_runs_in_the_stream(host_type, stream) else 400)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error_type", [ValueError, WorkflowConflictError, AgentSessionConflictError])
async def test_every_host_hides_an_exception_that_the_factory_raises(
    host_type: type[Any], error_type: type[Exception], stream: bool
) -> None:
    def create(request: Any) -> Any:
        # A developer exception of a type that the host also uses must not select a caller-visible code.
        raise error_type(SECRET)

    failure = await failed_turn(build_host(host_type, source=create), stream=stream)

    assert SECRET not in failure.text
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "server_error")
    else:
        assert (failure.code, failure.status) == ("request_preparation_failed", 500)
        assert failure.http_status == (200 if _factory_runs_in_the_stream(host_type, stream) else 500)
        assert failure.message == "Failed to prepare invocation request."


@pytest.mark.parametrize(
    ("invocations_host", "custom_parser"),
    [
        (InvocationsHostServer, False),
        (InvocationsHostServer, True),
        # A workflow host has no default parser.
        (InvocationsWorkflowHostServer, True),
    ],
)
async def test_invocations_hosts_report_a_body_that_is_not_json(
    invocations_host: type[Any], custom_parser: bool
) -> None:
    async def parse(request: Any) -> Any:
        # A developer parser reads the raw body itself; its decoding error is the caller's malformed body.
        return json.loads(await request.body())

    host = build_host(invocations_host, parse_input=parse if custom_parser else None)
    failure = await failed_turn(host, content=b'{"messages": "hello", ')

    assert (failure.http_status, failure.code, failure.status) == (400, "invalid_request", 400)
    assert failure.message == "The request body is not valid JSON."


@pytest.mark.parametrize("stream", [False, True])
async def test_successful_turn_has_no_error_member(host_type: type[Any], stream: bool) -> None:
    # The control for every failure test in this module: the same host and request succeed without the fault.
    response = await post_turn(build_host(host_type), stream=stream)

    assert response.status_code == 200
    if stream:
        assert "event: error" not in response.text
        assert "response.failed" not in response.text
    else:
        assert not response.json().get("error")
