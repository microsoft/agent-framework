# Copyright (c) Microsoft. All rights reserved.

"""Run the host's caller-side tool locally and continue the turn with its result.

Start `main.py` first. This client sends a question, runs `get_device_battery` for each
`function_call` item in the response, and returns the results as `function_call_output` items with
`previous_response_id`, until the response has no more calls.

Environment variables:
    AGENT_BASE_URL: The host's base URL. Defaults to http://localhost:8088.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from openai import AsyncOpenAI


def get_device_battery(device: str) -> dict[str, Any]:
    """A harmless stand-in for a function that only the caller can run."""
    return {"device": device, "battery_percent": 87, "charging": False}


LOCAL_TOOLS = {"get_device_battery": get_device_battery}


def ensure_completed(response: Any) -> None:
    """Reject failed, cancelled or otherwise unfinished responses before using their output."""
    if response.status == "completed":
        return
    error = response.error
    detail = f": {error.message}" if error is not None and error.message else ""
    raise RuntimeError(f"Agent response ended with status {response.status!r}{detail}")


async def main() -> None:
    # The local host does not authenticate; the OpenAI client requires some API key.
    client = AsyncOpenAI(base_url=os.environ.get("AGENT_BASE_URL", "http://localhost:8088"), api_key="local")
    async with client:
        response = await client.responses.create(input="How charged is my phone?", store=True)
        while True:
            ensure_completed(response)
            calls = [item for item in response.output if item.type == "function_call"]
            if not calls:
                break
            outputs: list[Any] = []
            for call in calls:
                result = LOCAL_TOOLS[call.name](**json.loads(call.arguments))
                print(f"Caller ran {call.name}({call.arguments}) -> {result}")
                outputs.append({"type": "function_call_output", "call_id": call.call_id, "output": json.dumps(result)})
            response = await client.responses.create(input=outputs, previous_response_id=response.id, store=True)
        print(f"Agent: {response.output_text}")


if __name__ == "__main__":
    asyncio.run(main())

"""
Sample output:
Caller ran get_device_battery({"device":"phone"}) -> {'device': 'phone', 'battery_percent': 87, 'charging': False}
Agent: Your phone is at 87% and is not charging.
"""
