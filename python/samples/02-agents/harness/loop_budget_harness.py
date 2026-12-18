# Copyright (c) Microsoft. All rights reserved.

# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "agent-framework-core",
#     "agent-framework-foundry",
#     "agent-framework-tools",
#     "azure-identity",
#     "python-dotenv",
# ]
# ///

"""Run the Freehand scenario with a built-in outer-loop budget.

The agent gets one Docker-backed shell tool and a model-editable transcript.
Unlike Freehand's per-call meter, AgentBudget checks completed outer passes and
optionally adds status to the next pass as a user message.

Requires Docker and POSIX UID/GID support (use WSL with Docker on Windows).
Set FOUNDRY_PROJECT_ENDPOINT and FOUNDRY_MODEL, then run ``az login``.
The workspace is kept for inspection. Run model-written files only in the sandbox.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

from agent_framework import Agent, AgentBudget, AgentLoopMiddleware, AgentSession, FileHistoryProvider
from agent_framework.foundry import FoundryChatClient
from agent_framework.tools import DockerShellTool
from azure.identity.aio import AzureCliCredential
from freehand_harness import (
    DEFAULT_COSTS_PER_MILLION,
    DEFAULT_TIMEOUT_S,
    OUTPUT_LIMIT_BYTES,
    TRANSCRIPT,
    TRANSCRIPT_SESSION_ID,
    get_container_user,
)
from freehand_scenario.create_scenario import create_scenario


async def main() -> None:
    # 1. Give the agent the same sandbox and editable workspace as Freehand.
    container_user = get_container_user()
    workspace = Path(tempfile.mkdtemp(prefix="freehand-loop-budget-"))
    task = create_scenario(workspace)
    print(f"Workspace: {workspace}")
    shell = DockerShellTool(
        docker_binary=shutil.which("docker") or "docker",
        image="python:3.14-slim",
        host_workdir=workspace,
        mount_readonly=False,
        user=container_user,
        timeout=DEFAULT_TIMEOUT_S,
        unsafe_extra_run_args=["--cpus", "2"],
        max_stdout_bytes=OUTPUT_LIMIT_BYTES,
        max_stderr_bytes=OUTPUT_LIMIT_BYTES,
        approval_mode="never_require",  # Docker is the sandbox, so commands run without console approval.
    )
    # kind=None exposes a plain function tool. The native shell kind needs the original provider
    # item for replay, which local FileHistoryProvider history with store=False does not keep.
    bash = shell.as_function(name="bash", kind=None)

    # 2. Configure one meter for both enforcement and the optional status message.
    budget = AgentBudget(
        max_tokens=32_000,
        max_cost=1.00,
        max_duration=120,
        costs_per_million=DEFAULT_COSTS_PER_MILLION,  # Adjust for your deployment.
        inject_status_message=True,  # Set to False to enforce limits without adding a message.
    )
    # This sample uses one fixed budget for one run, so attach the loop at agent construction.
    # Use run-level middleware when the budget or loop configuration must vary per invocation.
    loop = AgentLoopMiddleware(
        lambda **_: True,
        max_iterations=10,
        next_message=lambda **_: "Continue from your findings. Finish the task and summarize what changed.",
        inject_progress=False,  # FileHistoryProvider already carries the preceding messages.
        budget=budget,
    )

    # 3. Reload local history on each model call so transcript edits take effect.
    async with shell, AzureCliCredential() as credential, FoundryChatClient(credential=credential) as client:
        # A pass may run several tools before the outer budget is checked.
        client.function_invocation_configuration["max_iterations"] = 8
        agent = Agent(
            client=client,
            name="FreehandLoopBudget",
            instructions=(
                "Use bash to work in the sandbox. First inspect the task and summarize your findings. "
                "When asked to continue, finish the work. "
                f"Your conversation is stored in {TRANSCRIPT}. You can edit it between model calls. "
                "Keep unresolved tool calls and both sides of any retained call/result pair."
            ),
            tools=[bash],
            middleware=[loop],
            context_providers=[FileHistoryProvider(workspace)],
            require_per_service_call_history_persistence=True,
            default_options={"store": False},
        )
        result = await agent.run(
            task,
            session=AgentSession(session_id=TRANSCRIPT_SESSION_ID),
        )

    # 4. Print the injected status, if any, and where to inspect the full transcript.
    for message in result.messages:
        if message.role == "user" and message.text.startswith("Loop budget:"):
            print(message.text)
    report = result.additional_properties["loop_budget"]
    print(f"Stop reason: {result.additional_properties['loop_exit_reason']}")
    print(f"Run usage: {report['run_tokens']} tokens; estimated USD {report['run_cost']:.6g}")
    print(f"Final transcript: {workspace / TRANSCRIPT}")


if __name__ == "__main__":
    asyncio.run(main())


# Sample output (gpt-6-astra; model behavior and numbers vary):
# Workspace: /tmp/freehand-loop-budget-26l3xpbr
# Loop budget: tokens 11568 / 32000; estimated cost 0.091364 / 1; elapsed seconds 16.35 / 120.
# Loop budget: tokens 23488 / 32000; estimated cost 0.154855 / 1; elapsed seconds 30.16 / 120.
# Stop reason: token_budget_exceeded
# Run usage: 35841 tokens; estimated USD 0.175507
# Final transcript: /tmp/freehand-loop-budget-26l3xpbr/transcript.jsonl
