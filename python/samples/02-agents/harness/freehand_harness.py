# Copyright (c) Microsoft. All rights reserved.

# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "agent-framework-foundry",
#     "agent-framework-tools",
#     "python-dotenv",
# ]
# ///
# Run with any PEP 723 compatible runner, e.g.:
#   uv run samples/02-agents/harness/freehand_harness.py

"""A minimal "Freehand" harness: a shell, its own memory, and a meter.

Based on "Freehand: The Bitter Lesson Comes to Agent Harnesses"
(arXiv:2612.02442; https://microsoft.github.io/FreeHand/).
The paper argues that frontier models do better (and cheaper) when the harness decides
as little as possible. Freehand gives the model three levers and nothing else:

1. A shell: one ``bash(command, timeout_s)`` tool. The model picks the timeout per command,
   so it can wait for long jobs instead of polling, and it writes its own scripts instead
   of chaining many small tools.
2. Its own memory: the active conversation is a JSON Lines file (``transcript.jsonl``)
   in the working directory. The model can read, prune, or condense it with the shell. Edits
   take effect on the next model call. There is no automatic compaction.
3. A meter: every tool result ends with a status line (turn, context size, native token
   counts, cost, elapsed time). Rates are keyed by usage field, so reported cache and
   reasoning tokens can have separate prices.

The prompt only describes this runtime. It prescribes no workflow.
The host keeps only the boundaries: a sandbox, a default command timeout, a cap on command
output, a context limit, and a total cost budget. The limits are deliberately tight, so the
model must manage its own context and spending.

This sample is about the concepts, not a production harness. It is intentionally not
defensive: for example, an invalid edit to ``transcript.jsonl`` will fail the run.

Differences from the paper:
- The transcript uses Agent Framework's ``Message`` JSON format, one message per line.
- The context size in the meter is the input token count of the previous model call.
- Commands have a default timeout of 600 seconds; the paper's shell has no timeout.

Environment variables:
    FOUNDRY_PROJECT_ENDPOINT - Microsoft Foundry project endpoint.
    FOUNDRY_MODEL - Model deployment name.

Requirements:
- Docker, used as the sandbox for every command.
- A POSIX environment with host UID/GID support. On Windows, run in WSL with Docker.
- ``az login`` for ``AzureCliCredential``.

Security notes:
- The sandbox ends at the workspace folder, which is mounted writable and kept after the
  run so you can inspect it. Its files are model-written: run them in a container, not on
  your host.
- If the process is killed, the container can stay behind. Find it with
  ``docker ps --filter name=af-shell-`` and remove it with ``docker rm -f``.

The demo task (an expense ledger with a dozen bugs, a 150,000-row export with undocumented quirks, and noisy
test output) is created by ``freehand_scenario/create_scenario.py``, so this file only shows the harness.
"""

import asyncio
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any

from agent_framework import (
    Agent,
    AgentSession,
    ChatContext,
    ChatMiddleware,
    ChatResponse,
    ContextProvider,
    FileHistoryProvider,
    Message,
    SessionContext,
    SupportsAgentRun,
    UsageDetails,
    add_usage_details,
    tool,
)
from agent_framework.foundry import FoundryChatClient
from agent_framework.tools import DockerShellTool
from azure.identity.aio import AzureCliCredential
from dotenv import load_dotenv
from freehand_scenario.create_scenario import create_scenario
from pydantic import Field

load_dotenv()

BUDGET_USD = 1.00
CONTEXT_LIMIT_TOKENS = 32_000
OUTPUT_LIMIT_BYTES = 16_000  # per stream (stdout and stderr) of each command
DEFAULT_TIMEOUT_S = 600  # for commands where the model does not set a timeout
# gpt-6-astra: OpenAI Standard USD per 1M tokens, checked 2026-12-07.
# Source: https://developers.openai.com/api/docs/pricing
# Assumes <=272K input tokens and 30-minute cache writes (12-hour writes cost $25/M).
# Longer requests cost $20/M input, $75/M output, $2/M cache reads, $25/M 30m writes.
# These are public OpenAI rates; adjust for your Foundry deployment and pricing tier.
# These keys match UsageDetails; cache and reasoning counts are subsets of input/output.
# If a provider omits a breakdown, those tokens use the base input/output rate.
DEFAULT_COSTS_PER_MILLION = {
    "default": 10.00,
    "input_token_count": 10.00,
    "output_token_count": 50.00,
    "cache_creation_input_token_count": 12.50,
    "cache_read_input_token_count": 1.00,
    # Reasoning tokens are included in output and billed at the output rate.
    # https://developers.openai.com/api/docs/guides/reasoning
    "reasoning_output_token_count": 50.00,
}

TRANSCRIPT_SESSION_ID = "transcript"
TRANSCRIPT = f"{TRANSCRIPT_SESSION_ID}.jsonl"


def get_container_user() -> str:
    """Use the host IDs so the container can write the mounted workspace."""
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if not callable(getuid) or not callable(getgid):
        raise RuntimeError("This sample requires POSIX UID/GID support. On Windows, run it in WSL with Docker.")
    return f"{getuid()}:{getgid()}"


# A ~200 word description of the runtime. Note what is missing: no workflow, no rules,
# no tool preferences, no reminders.
FREEHAND_PROMPT = f"""\
You are running inside a minimal agent runtime.

How the runtime works:
- You have one tool, `bash`, which runs a command in a persistent shell in your working
  directory. The default timeout is {DEFAULT_TIMEOUT_S} seconds; a larger `timeout_s`
  overrides it. A timeout interrupts the tool call but may not stop a process left running
  inside Docker. Variables and the current directory persist between calls. Output above
  {OUTPUT_LIMIT_BYTES:,} bytes per stream is cut in the middle.
- Each turn, the runtime sends your context to the model and runs the tool calls you make.
  When you reply without calling a tool, the run ends and that reply is your final answer.
- Your context is the JSON Lines file `{TRANSCRIPT}` in your working directory. Each line
  is a message (role + contents). The assistant's tool-call message is saved before bash
  runs. If you edit the transcript while a tool is running, that pending call is not added
  back; preserve it so the tool result is not left without its call. When shortening the
  transcript, keep unresolved tool calls and both sides of every retained call/result pair.
  The runtime loads your edited version before the next model call.
- Every tool result ends with a status line: turn number, context size in tokens against
  the context limit, cumulative input/output tokens, cost so far against the budget, and
  elapsed time. The run stops when the budget is used up, or before a model call whose
  context would be larger than the context limit.

Nothing else is decided for you. How you approach the task, which commands and scripts you
write, and how you use your context are all yours to manage.
"""


class Meter(ChatMiddleware):
    """Tracks model usage and stops the agent when it reaches the budget or the context limit."""

    def __init__(self, costs: dict[str, float] | None = None) -> None:
        self.started = time.monotonic()
        self.turn = 0
        self.context_tokens = 0
        self.usage = UsageDetails()
        self.costs = (
            dict(costs) if costs is not None else dict(DEFAULT_COSTS_PER_MILLION)
        )
        self.costs.setdefault("default", DEFAULT_COSTS_PER_MILLION["default"])

    @property
    def input_tokens(self) -> int:
        return self.usage.get("input_token_count") or 0

    @property
    def output_tokens(self) -> int:
        return self.usage.get("output_token_count") or 0

    def record_usage(self, usage: UsageDetails) -> None:
        self.usage = add_usage_details(self.usage, usage)
        self.context_tokens = usage.get("input_token_count") or 0

    @property
    def cost(self) -> float:
        cache_creation = self.usage.get("cache_creation_input_token_count") or 0
        cache_read = self.usage.get("cache_read_input_token_count") or 0
        reasoning = self.usage.get("reasoning_output_token_count") or 0
        billable_tokens = {
            "input_token_count": max(
                0, self.input_tokens - cache_creation - cache_read
            ),
            "output_token_count": max(0, self.output_tokens - reasoning),
            "cache_creation_input_token_count": cache_creation,
            "cache_read_input_token_count": cache_read,
            "reasoning_output_token_count": reasoning,
        }
        return sum(
            count * self.costs.get(key, self.costs["default"])
            for key, count in billable_tokens.items()
        ) / (1_000_000)

    def status_line(self) -> str:
        elapsed = int(time.monotonic() - self.started)
        cache_creation = self.usage.get("cache_creation_input_token_count") or 0
        cache_read = self.usage.get("cache_read_input_token_count") or 0
        reasoning = self.usage.get("reasoning_output_token_count") or 0
        return (
            f"[turn {self.turn} | context {self.context_tokens:,} of {CONTEXT_LIMIT_TOKENS:,} tok | "
            f"in {self.input_tokens:,} (cache read {cache_read:,}, write {cache_creation:,}) / "
            f"out {self.output_tokens:,} (reasoning {reasoning:,}) tok | "
            f"${self.cost:.2f} of ${BUDGET_USD:.2f} | {elapsed // 60}m{elapsed % 60:02d}s]"
        )

    async def process(
        self,
        context: ChatContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        if self.cost >= BUDGET_USD:
            context.result = ChatResponse(
                messages=[Message(role="assistant", contents=["Budget limit reached."])]
            )
            return
        # The exact size is only known after the call, so estimate the pending context
        # (about four characters per token) and stop before sending a call that is too large.
        pending = str(context.options or {}) + "".join(
            str(message.to_dict()) for message in context.messages
        )
        if len(pending) // 4 > CONTEXT_LIMIT_TOKENS:
            context.result = ChatResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=["Context limit reached before the model call."],
                    )
                ]
            )
            return

        await call_next()

        usage = (context.result.usage_details if context.result else None) or {}
        self.turn += 1
        self.record_usage(usage)


class FreehandContextProvider(ContextProvider):
    """Provide the bash tool and run the meter after local history is reconstructed."""

    def __init__(self, shell: DockerShellTool, meter: Meter) -> None:
        super().__init__("freehand")
        self.meter = meter
        self.bash_tool = self._create_bash_tool(shell)

    def _create_bash_tool(self, shell: DockerShellTool) -> Any:
        """Create the only tool; each result ends with the meter."""

        # Docker is the sandbox, so the model can run commands without console approval.
        @tool(approval_mode="never_require")
        async def bash(
            command: Annotated[
                str, Field(description="The bash command or script to run.")
            ],
            timeout_s: Annotated[
                float | None,
                Field(
                    description=(
                        f"Tool-call timeout in seconds. Default: {DEFAULT_TIMEOUT_S}; larger values are allowed."
                    )
                ),
            ] = None,
        ) -> str:
            """Run a command in a persistent bash shell in the working directory."""
            print(f"\n$ {command}" + (f"   (timeout {timeout_s}s)" if timeout_s else ""))
            result = await shell.run(command, timeout=timeout_s)
            output = result.format_for_model()
            print(output[:500] + ("..." if len(output) > 500 else ""))
            return f"{output}\n{self.meter.status_line()}"

        return bash

    async def before_run(
        self,
        *,
        agent: SupportsAgentRun,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        context.extend_tools(self.source_id, [self.bash_tool])
        context.extend_middleware(self.source_id, self.meter)


async def main() -> None:
    container_user = get_container_user()
    workspace = Path(tempfile.mkdtemp(prefix="freehand-"))
    task = create_scenario(workspace)
    print(f"Workspace: {workspace}")

    # The sandbox is a host boundary: no network, no host environment, only the workspace.
    # The model decides the timeout per command; the default limits forgotten tool calls.
    shell = DockerShellTool(
        docker_binary=shutil.which("docker") or "docker",
        image="python:3.14-slim",
        host_workdir=workspace,
        mount_readonly=False,  # the model must be able to edit its own transcript
        user=container_user,  # so the container can write the mounted folder
        timeout=DEFAULT_TIMEOUT_S,
        unsafe_extra_run_args=[
            "--cpus",
            "2",
        ],  # a CPU limit; it does not weaken the sandbox
        max_stdout_bytes=OUTPUT_LIMIT_BYTES,
        max_stderr_bytes=OUTPUT_LIMIT_BYTES,
    )

    # For one rate across all token types, pass only a default, e.g. Meter(costs={"default": 10.00}).
    meter = Meter()

    async with (
        shell,
        AzureCliCredential() as credential,
        FoundryChatClient(
            project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            model=os.environ["FOUNDRY_MODEL"],
            credential=credential,
        ) as client,
    ):
        # The default iteration cap forces the model to stop calling tools. Freehand lets the
        # model decide when it is done, and stops on budget or context size instead.
        client.function_invocation_configuration["max_iterations"] = 500

        agent = Agent(
            client=client,
            name="Freehand",
            instructions=FREEHAND_PROMPT,
            context_providers=[
                FileHistoryProvider(workspace),
                FreehandContextProvider(shell, meter),
            ],
            # Reload history for every service call so edits from the previous tool call take effect.
            require_per_service_call_history_persistence=True,
            # store=False: the service must not keep its own copy of the conversation,
            # otherwise the model's edits to the history file would have no effect.
            default_options={"store": False},
        )
        session = AgentSession(session_id=TRANSCRIPT_SESSION_ID)
        result = await agent.run(task, session=session)

    print(f"\nFreehand: {result.text}")
    print(meter.status_line())
    # The workspace is kept for inspection. Its files are model-written: do not run them on the host.
    print(f"Final transcript: {workspace / TRANSCRIPT}")


if __name__ == "__main__":
    asyncio.run(main())

"""
Sample output (gpt-6-astra, abbreviated; model behavior varies). Instead of reading the
150,000-row export, the model wrote a script that profiles the data formats:

Workspace: /tmp/freehand-a01imuxe

$ ls -la; python -m unittest   (timeout 200.0s)
stderr: DEBUG:ledger:parsed row {'id': 't0', 'date': '2025-02-09', ...} ...

$ cat README.md; find ledger tests -type f ...; cat ledger/*.py tests/*.py; head -c 3000 data/*
...

$ python - <<'PY'
import csv, re, collections
rows=list(csv.DictReader(open('data/transactions.csv')))
for col in ['date','amount','currency']:
 c=collections.Counter(re.sub(r'\\d','D',r[col]) if col!='currency' else r[col] for r in rows)
 print(col,c.most_common(30))
PY
date [('DDDD-DD-DD', 127566), ('DDDD/DD/DD', 14975), ('DD.DD.DDDD', 7459)]
amount [('DDDD.DD', 60179), ('DDD.DD', 51209), ('D,DDD.DD', 25569), ..., ('(DDDD.DD)', 1227), ...]
...

$ python - <<'PY' ... PY
python -m unittest
Ran 10 tests in 1.569s
OK

Freehand: Fixed the ledger code without changing tests or data:
- Date and amount formats, refunds, and duplicate handling
- Category and currency normalization
- Monthly exchange rates and half-up rounding
- Report totals, category rankings, and annual budget comparisons
- Removed global debug logging configuration

Verified: `python -m unittest` - all 10 tests pass.
[turn 5 | context 8,977 of 32,000 tok | in 27,178 (cache read 17,747, write 8,974) /
 out 1,002 (reasoning 10) tok | $0.18 of $1.00 | 0m25s]
Final transcript: /tmp/freehand-a01imuxe/transcript.jsonl
"""
