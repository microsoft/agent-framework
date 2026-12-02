# Copyright (c) Microsoft. All rights reserved.

"""Client-safe MCP tool error results."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from agent_framework.observability import OBSERVABILITY_SETTINGS
from mcp import types

logger = logging.getLogger("agent_framework.hosting.mcp")


def json_path(location: Sequence[int | str]) -> str:
    """Format a validation location as a JSON path without input values."""
    return "$" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in location)


def tool_error_result(text: str) -> types.CallToolResult:
    """Return an MCP tool result that reports an execution failure to the client."""
    return types.CallToolResult(is_error=True, content=[types.TextContent(type="text", text=text)])


def tool_execution_error(tool_name: str, exc: Exception) -> types.CallToolResult:
    """Log an unexpected tool failure and return a generic result for the client.

    Exception text can contain provider error bodies, endpoints, deployment names,
    or file paths, so it goes only to the application log, and only under the
    framework's sensitive-data policy.
    """
    if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
        logger.error(
            "MCP tool failed (tool=%s, error_type=%s).",
            tool_name,
            type(exc).__name__,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
    else:
        logger.error("MCP tool failed (tool=%s, error_type=%s).", tool_name, type(exc).__name__)
    return tool_error_result(f"Error executing tool {tool_name}")
