# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "agent-framework-foundry",
#     "python-dotenv",
# ]
# ///
# Run with any PEP 723 compatible runner, e.g.:
#   uv run samples/02-agents/harness/harness_shared_memory.py

# Copyright (c) Microsoft. All rights reserved.

"""Harness agent with file memory shared across sessions.

By default, ``create_harness_agent`` adds a ``FileMemoryProvider`` that isolates
memory per session: each session reads and writes its own files, and the default
memory instructions tell the model exactly that. Per-session isolation is the
safe default and remains the recommended configuration.

Some scenarios need memory that outlives a single session. This sample models an
overnight operations team: each night runs in a new session, and a handover note
written on one night must reach the next night's session. To share memory, the
sample:

1. Disables the built-in provider with ``disable_file_memory=True``.
2. Resolves a shared scope through an explicit authorization check. The scope
   is an opaque storage key, not a security boundary: anyone who can choose the
   scope can read and write every memory in it, so the application must decide
   which callers may use which scope.
3. Adds its own ``FileMemoryProvider`` with that ``scope`` through
   ``context_providers``.
4. Replaces the provider's default instructions, which describe session-scoped,
   isolated memory, with instructions that accurately tell the model its notes
   are shared with later sessions.

The sample uses an ``InMemoryAgentFileStore`` so it is self-contained. Use a
durable store such as ``FileSystemAgentFileStore`` to share memory across
processes. If several sessions can write to the same scope at the same time,
design the shared notes so that concurrent updates are safe.

Environment variables:
    FOUNDRY_PROJECT_ENDPOINT — Microsoft Foundry project endpoint URL
    FOUNDRY_MODEL            — Model deployment name

Authentication:
    Run ``az login`` before running this sample.
"""

import asyncio

from agent_framework import FileMemoryProvider, InMemoryAgentFileStore, create_harness_agent
from agent_framework.foundry import FoundryChatClient
from azure.identity import AzureCliCredential
from dotenv import load_dotenv

# Which operators may use which shared memory scope. In a real application this
# check belongs to your identity and authorization system.
AUTHORIZED_SCOPES: dict[str, set[str]] = {
    "night-shift-operator": {"contoso-operations"},
}

SHARED_MEMORY_INSTRUCTIONS = (
    "## Shared File Memory\n"
    "You have a file-based memory via the `file_memory_*` tools. "
    "These files are shared with other sessions in the same team scope: earlier shifts wrote "
    "notes here, and later shifts will read what you write. "
    "Write only what later shifts should know, and do not store secrets or personal data.\n\n"
    "- At the start of a shift, use file_memory_ls and file_memory_read to check for handover notes.\n"
    '- Keep one handover file, "handover.md", and overwrite it when its information changes.\n'
    "- Include a description when writing a file to help with future discovery."
)

OPERATIONS_INSTRUCTIONS = """\
You are an overnight network operations assistant. Answer briefly and state which
handover notes, if any, informed your answer.
"""


def resolve_shared_scope(operator_id: str, requested_scope: str) -> str:
    """Return the shared memory scope after checking that the operator may use it."""
    if requested_scope not in AUTHORIZED_SCOPES.get(operator_id, set()):
        raise PermissionError(f"Operator {operator_id!r} is not authorized for memory scope {requested_scope!r}.")
    return requested_scope


async def main() -> None:
    load_dotenv()

    # 1. Create the chat client.
    # For authentication, run `az login` in terminal or replace AzureCliCredential
    # with your preferred authentication option.
    client = FoundryChatClient(credential=AzureCliCredential())

    # 2. Resolve the shared scope only after an explicit authorization check.
    scope = resolve_shared_scope("night-shift-operator", "contoso-operations")

    # 3. Build a FileMemoryProvider that shares the scope across sessions and whose
    #    instructions describe the shared memory accurately.
    shared_memory = FileMemoryProvider(
        InMemoryAgentFileStore(),
        scope=scope,
        instructions=SHARED_MEMORY_INSTRUCTIONS,
    )

    # 4. Disable the built-in session-scoped file memory and add the shared provider.
    #    Unused harness features are disabled to keep the sample focused.
    agent = create_harness_agent(
        client=client,
        name="NightShiftAgent",
        agent_instructions=OPERATIONS_INSTRUCTIONS,
        disable_file_memory=True,
        disable_todo=True,
        disable_mode=True,
        disable_web_search=True,
        context_providers=[shared_memory],
    )

    async with agent:
        # 5. Night 1: a new session records a handover note in shared memory.
        night_1 = agent.create_session()
        query = (
            "Tonight the backup link to the Oslo site flapped three times between 01:00 and 03:00. "
            "The vendor says a planned fiber repair will cause flaps again tomorrow night, "
            "and these flaps should not be escalated. Record this in the handover note."
        )
        print(f"Night 1 user: {query}")
        print(f"Night 1 agent: {await agent.run(query, session=night_1)}\n")

        # 6. Night 2: a different session in the same scope reads the note.
        night_2 = agent.create_session()
        query = "The Oslo backup link just flapped at 01:30. Should I escalate it?"
        print(f"Night 2 user: {query}")
        print(f"Night 2 agent: {await agent.run(query, session=night_2)}")


if __name__ == "__main__":
    asyncio.run(main())

"""
Sample output:
Night 1 user: Tonight the backup link to the Oslo site flapped three times between 01:00 and 03:00. ...
Night 1 agent: Recorded in handover.md: the Oslo backup link flapped three times tonight, and the vendor's
planned fiber repair will cause flaps tomorrow night that should not be escalated.

Night 2 user: The Oslo backup link just flapped at 01:30. Should I escalate it?
Night 2 agent: No. According to the handover note from the previous shift, the vendor's planned fiber
repair is expected to cause Oslo backup link flaps tonight, and they should not be escalated.
"""
