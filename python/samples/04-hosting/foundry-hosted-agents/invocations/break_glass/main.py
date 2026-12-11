# Copyright (c) Microsoft. All rights reserved.

import json
import logging
import os
from collections.abc import AsyncGenerator

from agent_framework import Agent, AgentSession
from agent_framework.foundry import FoundryChatClient, FoundryChatOptions
from azure.ai.agentserver.core import get_request_context
from azure.ai.agentserver.invocations import InvocationAgentServerHost
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

# Load environment variables from .env file
load_dotenv()

logger = logging.getLogger(__name__)


# In-memory session store — keyed by session and user IDs when a user is present.
# WARNING: This is lost on restart. Use durable storage in production.
_sessions: dict[str | tuple[str, str], AgentSession] = {}

# Create the agent
client = FoundryChatClient(
    project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
    model=os.environ.get("FOUNDRY_MODEL") or os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
    credential=DefaultAzureCredential(),
)

agent = Agent[FoundryChatOptions](
    client=client,
    instructions="You are a friendly assistant. Keep your answers brief.",
    # History will be managed by the hosting infrastructure, thus there
    # is no need to store history by the service. Learn more at:
    # https://developers.openai.com/api/reference/resources/responses/methods/create
    default_options={"store": False},
)

app = InvocationAgentServerHost()


def get_session_partition_key() -> str | tuple[str, str]:
    """Get the partition key for the current request.

    A partition key is a tuple containing the session ID and user ID when a user ID
    is present, preserving their boundaries. Otherwise, the key is just the session ID. In the
    Foundry hosted environment, the partition key is used to maintain isolation between
    different sessions and users, such that one user cannot access another user's sessions.

    Returns:
        The partition key for the current request.
    """
    context = get_request_context()
    if context.session_id is None:
        raise RuntimeError(
            "The request context is missing session_id. Please ensure that the request is a valid request."
        )
    if context.user_id is not None:
        return context.session_id, context.user_id
    return context.session_id


def sse_event(event: str, data: dict[str, object]) -> str:
    """Frame one Server-Sent Event: an event name, one JSON data line and a blank line."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def error_body(message: str, code: str, status: int) -> dict[str, object]:
    return {"message": message, "code": code, "status": status}


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    """Handle multi-turn chat with JSON or SSE output, written directly against the AgentServer SDK."""
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("message"), str) or not data["message"]:
        # Validation errors are returned before any stream starts, so a plain JSON 400 is correct for both modes.
        message = "Request body must be JSON with a nonempty string 'message'."
        return JSONResponse({"error": error_body(message, "invalid_request", 400)}, status_code=400)
    stream = data.get("stream") is True
    user_message: str = data["message"]

    partition_key = get_session_partition_key()
    session = _sessions.get(partition_key)
    if session is None:
        session_id = (
            json.dumps(partition_key, separators=(",", ":")) if isinstance(partition_key, tuple) else partition_key
        )
        session = AgentSession(session_id=session_id)
        _sessions[partition_key] = session
    agent_session_id = get_request_context().session_id

    if stream:

        async def stream_response() -> AsyncGenerator[str]:
            try:
                async for update in agent.run(user_message, session=session, stream=True):
                    if update.text:
                        yield sse_event("delta", {"text": update.text})
            except Exception:
                logger.exception("Streaming agent run failed.")
                # Headers are already sent, so report the failure as a terminal SSE event.
                yield sse_event("error", error_body("The agent run failed.", "server_error", 500))
                return
            yield sse_event("done", {"session_id": agent_session_id})

        return StreamingResponse(
            stream_response(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    try:
        response = await agent.run(user_message, session=session)
    except Exception:
        logger.exception("Agent run failed.")
        return JSONResponse({"error": error_body("The agent run failed.", "server_error", 500)}, status_code=500)
    return JSONResponse({"response": response.text})


if __name__ == "__main__":
    app.run()
