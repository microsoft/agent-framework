# Copyright (c) Microsoft. All rights reserved.

"""Host an Invocations agent with an application JSON parser and persisted MAF history."""

from __future__ import annotations

import json
import os
from typing import Any

from agent_framework import Agent, InMemoryHistoryProvider
from agent_framework.foundry import (
    FoundryChatClient,
    FoundryChatOptions,
    InvalidHostedRequest,
    InvocationsHostServer,
    ParsedHostedAgentRequest,
)
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from starlette.requests import Request

load_dotenv()

ALLOWED_OPTIONS = {"temperature", "max_tokens"}


# 1. Map the application's JSON payload to typed MAF inputs and explicit run options.
async def parse_input(request: Request) -> ParsedHostedAgentRequest[FoundryChatOptions]:
    """Map application-specific JSON to a validated agent turn."""
    try:
        payload: Any = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidHostedRequest("Request body must be valid JSON.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("prompt"), str):
        raise InvalidHostedRequest("prompt must be a string.")
    raw_options = payload.get("options", {})
    if not isinstance(raw_options, dict):
        raise InvalidHostedRequest("options must be an object.")
    # 2. Allow only caller-controlled generation settings; keep storage developer-owned.
    unknown = set(raw_options) - ALLOWED_OPTIONS
    if unknown:
        raise InvalidHostedRequest(f"Unsupported options: {', '.join(sorted(unknown))}.")
    options: FoundryChatOptions = {}
    if "temperature" in raw_options:
        options["temperature"] = raw_options["temperature"]
    if "max_tokens" in raw_options:
        options["max_tokens"] = raw_options["max_tokens"]
    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise InvalidHostedRequest("stream must be a boolean.")
    return ParsedHostedAgentRequest[FoundryChatOptions](messages=payload["prompt"], options=options, stream=stream)


# 3. Persist the agent's own conversation history without provider-managed storage.
def main() -> None:
    client = FoundryChatClient(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        model=os.environ.get("FOUNDRY_MODEL") or os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
        credential=DefaultAzureCredential(),
    )

    agent = Agent[FoundryChatOptions](
        client=client,
        instructions="You are a friendly assistant. Keep your answers brief.",
        context_providers=[InMemoryHistoryProvider()],
        default_options={"store": False},
    )

    server = InvocationsHostServer(
        agent,
        parse_input=parse_input,
    )
    server.run()


if __name__ == "__main__":
    main()

# Expected non-streaming response: {"response": "<agent reply>"}
# Streaming emits event: delta frames, then event: done after the MAF session is saved.
