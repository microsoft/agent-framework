# Copyright (c) Microsoft. All rights reserved.

"""Helpers for Foundry Hosting attachment URI policy tests."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from agent_framework_foundry_hosting import ParsedHostedAgentRequest, ResponsesRequest
from agent_framework_foundry_hosting._shared import (
    _validate_workflow_reply_uri_schemes,  # pyright: ignore[reportPrivateUsage]
)


def parse_input_allowing_gs(request: ResponsesRequest) -> ParsedHostedAgentRequest[Any]:
    return ParsedHostedAgentRequest(
        messages=request.get_input_messages(allowed_uri_schemes={"gs"}),
        options={},
    )


def validate_workflow_reply_items(items: Sequence[Any], allowed_uri_schemes: Collection[str] | None) -> dict[str, Any]:
    _validate_workflow_reply_uri_schemes(items, allowed_uri_schemes)
    return {}
