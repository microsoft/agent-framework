# Copyright (c) Microsoft. All rights reserved.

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

The demo at the bottom uses a scripted in-memory chat client, so it runs without an LLM.
"""

from __future__ import annotations

import asyncio
import re
import warnings
from collections.abc import Awaitable, Mapping, Sequence
from typing import Any

# The harness is experimental; silence the warning for this sample.
warnings.filterwarnings("ignore", message=r"\[HARNESS\]")

from agent_framework import (  # noqa: E402
    Agent,
    AgentLoopMiddleware,
    AgentResponse,
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    Message,
)

LOOP_EXIT_REASON_KEY = "loop_exit_reason"
SIGNAL_INSTRUCTIONS = (
    "When the task is done, start a line with TASK_COMPLETE: and add a summary. "
    "If you need the user to answer a question, start a line with NEED_INPUT: and add the question. "
    "Put the signal outside quotations and code blocks."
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


def signal_should_continue(*, last_result: AgentResponse, **kwargs: Any) -> tuple[bool, str | None]:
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


class ScriptedChatClient(BaseChatClient[ChatOptions[None]]):
    """Minimal chat client that replays scripted texts, then echoes a filler reply."""

    def __init__(self, texts: list[str]) -> None:
        super().__init__()
        self._texts = list(texts)

    def _inner_get_response(
        self, *, messages: Sequence[Message], stream: bool = False, options: Mapping[str, Any], **kwargs: Any
    ) -> Awaitable[ChatResponse]:
        if stream:
            raise NotImplementedError("This scripted client supports non-streaming runs only.")

        async def _get() -> ChatResponse:
            text = self._texts.pop(0) if self._texts else "still working"
            return ChatResponse(messages=Message(role="assistant", contents=[text]))

        return _get()


async def main() -> None:
    # Scenario 1: the agent signals completion on the first pass.
    agent = Agent(
        client=ScriptedChatClient(["TASK_COMPLETE: all steps finished"]),
        instructions=SIGNAL_INSTRUCTIONS,
        middleware=[AgentLoopMiddleware(signal_should_continue, max_iterations=10)],
    )
    response = await agent.run("complete the task")
    reason = response.additional_properties.get(LOOP_EXIT_REASON_KEY)
    print(f"Exit reason: {reason}")
    assert reason == "completed"

    # Scenario 2: the agent asks the user a question.
    agent = Agent(
        client=ScriptedChatClient(["NEED_INPUT: which file should I edit?"]),
        instructions=SIGNAL_INSTRUCTIONS,
        middleware=[AgentLoopMiddleware(signal_should_continue, max_iterations=10)],
    )
    response = await agent.run("edit the file")
    reason = response.additional_properties.get(LOOP_EXIT_REASON_KEY)
    print(f"Exit reason: {reason}")
    assert reason == "need_input"

    # Scenario 3: quoted and fenced examples do not stop the loop. A real signal on
    # the last allowed pass needs explicit classification because the cap wins.
    agent = Agent(
        client=ScriptedChatClient([
            "> TASK_COMPLETE: quoted\n`NEED_INPUT: quoted`\n```text\nTASK_COMPLETE: example\nNEED_INPUT: example\n```",
            "TASK_COMPLETE: finished on the last pass",
        ]),
        instructions=SIGNAL_INSTRUCTIONS,
        middleware=[AgentLoopMiddleware(signal_should_continue, max_iterations=2, return_final_only=True)],
    )
    response = await agent.run("complete the task")
    reason = response.additional_properties.get(LOOP_EXIT_REASON_KEY)
    print(f"Exit reason: {reason}")
    assert reason == "iteration_cap_reached"
    signal = _find_signal(response) if reason == "iteration_cap_reached" else None
    assert signal == ("completed", "finished on the last pass")
    print(f"Final signal: {signal}")


if __name__ == "__main__":
    asyncio.run(main())

# Expected output:
# Exit reason: completed
# Exit reason: need_input
# Exit reason: iteration_cap_reached
# Final signal: ('completed', 'finished on the last pass')
