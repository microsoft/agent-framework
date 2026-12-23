# Copyright (c) Microsoft. All rights reserved.

# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "agent-framework-foundry",
#     "python-dotenv",
# ]
# ///

"""Signal-protocol sample: agent signals task completion via TASK_COMPLETE: / NEED_INPUT:.

This sample shows how to implement a signal protocol as a ``should_continue`` callback
for :class:`~agent_framework.AgentLoopMiddleware`. The parsing logic lives here in the
application rather than in the framework core, which lets you customize the tokens, the
matching rules, and the exit-reason values for your own use case.

How it works:
1. The agent emits ``TASK_COMPLETE: <summary>`` or ``NEED_INPUT: <question>`` at the
   start of a line when it wants to stop.
2. The ``signal_should_continue`` callback detects these tokens and sets
   ``response.additional_properties["loop_exit_reason"]`` before returning ``False``.
3. The caller reads the exit reason from ``response.additional_properties`` directly.

Iteration-cap precedence:
   ``AgentLoopMiddleware`` checks ``max_iterations`` before calling ``should_continue``.
   The cap skips the callback and records ``"iteration_cap_reached"``. If the application
   wants to recognize a signal on that iteration, it must classify the final response
   explicitly. Use ``return_final_only=True`` to classify only the last iteration.
   Keep the framework reason intact and treat the signal as a separate application outcome.

Environment variables:
    FOUNDRY_PROJECT_ENDPOINT - Microsoft Foundry project endpoint.
    FOUNDRY_MODEL - Model deployment name.

Authentication:
    Run ``az login`` before running this sample.
"""

from __future__ import annotations

import asyncio
import re

from agent_framework import Agent, AgentLoopMiddleware, AgentResponse
from agent_framework.foundry import FoundryChatClient
from azure.identity.aio import AzureCliCredential
from dotenv import load_dotenv

LOOP_EXIT_REASON_KEY = "loop_exit_reason"
SIGNAL_INSTRUCTIONS = (
    "When the task is done, start a line with TASK_COMPLETE: and add a summary. "
    "If you need the user to answer a question, start a line with NEED_INPUT: and add the question. "
    "Keep the summary or question on the same line as the signal, outside quotations and code blocks."
)
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")


def _find_signal(response: AgentResponse) -> tuple[str, str] | None:
    """Scan assistant-role messages for a terminal signal token.

    Only assistant messages are scanned: user-role nudges injected by the loop between
    iterations must not trigger false positives. ``TASK_COMPLETE:`` wins over ``NEED_INPUT:``.

    Returns:
        ``(exit_reason, text_after_token)`` or ``None`` when no signal is present.
    """
    fence = ""
    need_input = None
    for message in response.messages:
        if message.role != "assistant":
            continue
        for line in message.text.splitlines():
            line = line.lstrip(" \t")
            marker = _FENCE.fullmatch(line)
            if fence:
                if marker and marker[1].startswith(fence) and not marker[2].strip():
                    fence = ""
                continue
            if marker:
                fence = marker[1]
                continue
            if line.startswith("TASK_COMPLETE:"):
                return "completed", line.removeprefix("TASK_COMPLETE:").strip()
            if need_input is None and line.startswith("NEED_INPUT:"):
                need_input = ("need_input", line.removeprefix("NEED_INPUT:").strip())
    return need_input


def signal_should_continue(*, last_result: AgentResponse, **kwargs: object) -> tuple[bool, str | None]:
    """``should_continue`` callback for :class:`~agent_framework.AgentLoopMiddleware`.

    Returns ``(False, text)`` when the agent emits a terminal signal and ``(True, None)``
    otherwise. On a signal it also stamps ``last_result.additional_properties["loop_exit_reason"]``
    so callers can read the exit reason without re-parsing the response text.
    """
    signal = _find_signal(last_result)
    if signal is None:
        return True, None
    reason, text = signal
    last_result.additional_properties[LOOP_EXIT_REASON_KEY] = reason
    return False, text or None


async def main() -> None:
    load_dotenv()

    # 1. Use one Foundry chat client for all three examples.
    task = "Give me one tip for taking useful meeting notes."
    async with AzureCliCredential() as credential, FoundryChatClient(credential=credential) as client:
        # 2. Run a task that can finish, one that needs input, and the first task with a cap of one.
        for prompt, max_iterations in (
            (task, 3),
            ("Draft a meeting invitation, but ask me for the meeting date before you draft it.", 3),
            (task, 1),
        ):
            agent = Agent(
                client=client,
                instructions=SIGNAL_INSTRUCTIONS,
                middleware=[
                    AgentLoopMiddleware(signal_should_continue, max_iterations=max_iterations, return_final_only=True)
                ],
            )
            response = await agent.run(prompt, session=agent.create_session())
            reason = response.additional_properties.get(LOOP_EXIT_REASON_KEY)
            print(f"Exit reason: {reason}")
            print(response.text)

            # 3. The cap skipped the callback. Classify the last response without changing the exit reason.
            if reason == "iteration_cap_reached":
                print(f"Final signal: {_find_signal(response)}")


if __name__ == "__main__":
    asyncio.run(main())

# Example output (the model's replies may vary):
# Exit reason: completed
# TASK_COMPLETE: Record each action item with its owner and due date.
# Exit reason: need_input
# NEED_INPUT: What date is the meeting?
# Exit reason: iteration_cap_reached
# TASK_COMPLETE: Record each action item with its owner and due date.
# Final signal: ('completed', 'Record each action item with its owner and due date.')
