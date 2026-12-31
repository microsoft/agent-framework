# Copyright (c) Microsoft. All rights reserved.

"""Synthetic OpenAI Responses payloads and events for structured-output tests."""

import json
from typing import Any


def structured_response_payload(
    text: str,
    *,
    filtered: bool = False,
    incomplete_reason: str | None = None,
    phase: str | None = None,
) -> dict[str, Any]:
    """Build a synthetic Responses payload for structured-output parsing tests."""
    if filtered:
        incomplete_reason = "content_filter"
    output_item: dict[str, Any] = {
        "id": "msg_structured",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    if phase is not None:
        output_item["phase"] = phase
    response: dict[str, Any] = {
        "id": "resp_structured",
        "object": "response",
        "created_at": 1,
        "model": "test-model",
        "status": "incomplete" if incomplete_reason else "completed",
        "output": [output_item],
    }
    if incomplete_reason:
        response["incomplete_details"] = {"reason": incomplete_reason}
    return response


def structured_response_sse(payload: dict[str, Any]) -> str:
    """Build synthetic Responses SSE events for one structured output message."""
    output_item = payload["output"][0]
    response_created = {
        **payload,
        "status": "in_progress",
        "output": [],
    }
    output_item_added = {
        **output_item,
        "status": "in_progress",
        "content": [],
    }
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": response_created},
        {"type": "response.output_item.added", "output_index": 0, "item": output_item_added},
    ]
    for content_index, content in enumerate(output_item["content"]):
        text = content["text"]
        events.extend([
            {
                "type": "response.content_part.added",
                "item_id": output_item["id"],
                "output_index": 0,
                "content_index": content_index,
                "part": {"type": "output_text", "text": "", "annotations": []},
            },
            {
                "type": "response.output_text.delta",
                "item_id": output_item["id"],
                "output_index": 0,
                "content_index": content_index,
                "delta": text,
                "logprobs": [],
            },
            {
                "type": "response.output_text.done",
                "item_id": output_item["id"],
                "output_index": 0,
                "content_index": content_index,
                "text": text,
                "logprobs": [],
            },
            {
                "type": "response.content_part.done",
                "item_id": output_item["id"],
                "output_index": 0,
                "content_index": content_index,
                "part": content,
            },
        ])
    events.extend([
        {"type": "response.output_item.done", "output_index": 0, "item": output_item},
        {
            "type": "response.incomplete" if payload["status"] == "incomplete" else "response.completed",
            "response": payload,
        },
    ])
    return "".join(
        f"data: {json.dumps({**event, 'sequence_number': number})}\n\n" for number, event in enumerate(events)
    )
