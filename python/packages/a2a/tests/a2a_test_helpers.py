# Copyright (c) Microsoft. All rights reserved.

"""Helpers shared by A2A package tests."""

from a2a.types import Role, Task


def agent_texts(task: Task) -> list[str]:
    """Return text parts from agent messages in an A2A task's history."""
    return [
        part.text
        for message in task.history
        if message.role == Role.ROLE_AGENT
        for part in message.parts
        if part.WhichOneof("content") == "text"
    ]
