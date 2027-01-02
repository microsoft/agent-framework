# Copyright (c) Microsoft. All rights reserved.

"""Magentic orchestration: pass a generated file to another agent's hosted Code Interpreter.

What it does:
- DataProducerAgent calls a backend (local) tool that generates a small synthetic CSV and
  uploads it through the *receiving* agent's client.
- DataAnalystAgent analyzes the CSV with the hosted Code Interpreter tool. A context provider
  adds the tool, configured with the uploaded file ID, each time the agent is invoked.
- The Magentic manager decides who speaks next. The handoff itself adds no CSV content to messages.

Why it is built this way:
- Workflow state and local files live in your process. The hosted Code Interpreter cannot read
  them, so the file must be uploaded and listed in the `file_ids` of its tool configuration.
- File IDs belong to the service and project that issued them. Upload with the client of the
  agent that will read the file, especially when the agents use different providers.
- The file ID does not exist when the workflow is built, so it cannot be a fixed `tools=` value.
  Resolving it per invocation also keeps working after Magentic resets its participants.
- The producer tool returns a short status, not the CSV, so the handoff keeps the file content out
  of the workflow messages.
- This does not hide the data from the analyst's model. The Python it writes can return raw rows in
  the tool output, and its replies are shared with the other agents. The instruction not to print
  rows is not a safeguard. If rows must never reach a model, aggregate them in your backend code
  and share only the aggregates.

File lifetime and cleanup:
- The uploaded file is a project resource. It outlives the workflow run and the process until it
  is deleted. This sample tries to delete each file ID it received in a `finally` block, whether
  the workflow succeeds or fails.
- Cleanup is best effort. If a deletion fails or the process is killed first, delete the file
  yourself by using the printed file ID. If an upload request fails without returning an ID, the
  service may still have stored the file, so check the project's files for a leftover `sales.csv`.
- Keep the file until the workflow finishes, because the manager can invoke the analyst again.
- This sample does not support checkpoint resume: the file ID is kept only in memory, and cleanup
  runs when the run ends. To add it, save the file ID, restore it into the provider before
  resuming, and postpone deletion until the resumed run completes.
- The Code Interpreter container is separate and temporary. The service expires it, together with
  any files created in it, so download generated files that you want to keep.

Prerequisites:
- pip install agent-framework-foundry agent-framework-orchestrations
- FOUNDRY_PROJECT_ENDPOINT must be your Microsoft Foundry Agent Service (V2) project endpoint.
- FOUNDRY_MODEL must be a model deployment that supports the Code Interpreter tool.
- Run `az login` before executing the sample. Your identity must be able to upload and delete files.
"""

import asyncio
import csv
import io
import os
import random
from typing import Any, cast

from agent_framework import (
    Agent,
    AgentResponseUpdate,
    AgentSession,
    ContextProvider,
    SessionContext,
    SupportsAgentRun,
    tool,
)
from agent_framework.foundry import FoundryChatClient
from agent_framework.orchestrations import MagenticBuilder
from azure.identity import AzureCliCredential
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()


def generate_sales_csv() -> bytes:
    """Generate a small, deterministic CSV. Replace this with your own backend logic."""
    rng = random.Random(42)  # noqa: S311  # Synthetic data, not used for security.
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["order_id", "region", "units", "unit_price"])
    for order_id in range(1, 201):
        writer.writerow([
            order_id,
            rng.choice(["North", "South", "East", "West"]),
            rng.randint(1, 20),
            rng.randint(5, 50),
        ])
    return buffer.getvalue().encode("utf-8")


class CodeInterpreterFiles(ContextProvider):
    """Uploads files with the receiving agent's client and attaches them to its Code Interpreter."""

    def __init__(self, client: FoundryChatClient) -> None:
        super().__init__(source_id="code_interpreter_files")
        self._client = client
        self._current_file_id: str | None = None
        self._uploaded_file_ids: list[str] = []

    async def upload(self, filename: str, content: bytes) -> None:
        """Upload a file and make it the one that the next invocation receives."""
        uploaded = await self._client.client.files.create(
            file=(filename, content),
            purpose="assistants",  # Required for Code Interpreter.
        )
        # Remember every upload: the manager may ask the producer to run more than once.
        self._uploaded_file_ids.append(uploaded.id)
        self._current_file_id = uploaded.id
        print(f"\n[Uploaded {filename} ({len(content)} bytes) as {uploaded.id}]")

    async def before_run(
        self,
        *,
        agent: SupportsAgentRun,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        """Add Code Interpreter with the current file ID to this invocation only."""
        if self._current_file_id is None:
            context.extend_instructions(
                self.source_id, "No data file is available yet. Say so, and do not invent results."
            )
            return
        context.extend_tools(self.source_id, [self._client.get_code_interpreter_tool(file_ids=[self._current_file_id])])

    async def delete_uploads(self) -> None:
        """Try to delete each known upload, reporting failures so they can be deleted manually."""
        self._current_file_id = None
        file_ids, self._uploaded_file_ids = self._uploaded_file_ids, []
        # Attempt every deletion before printing, so an output error cannot skip the remaining files.
        results = await asyncio.gather(
            *(self._client.client.files.delete(file_id) for file_id in file_ids), return_exceptions=True
        )
        for file_id, result in zip(file_ids, results, strict=True):
            if isinstance(result, BaseException):
                print(f"[Could not delete {file_id}; delete it manually: {result}]")
            else:
                print(f"[Deleted uploaded file {file_id}]")


async def main() -> None:
    """Run the workflow, then clean up the uploaded files."""
    # 1. Create the client. All agents share it here. If yours use different clients, give
    #    CodeInterpreterFiles the one that the analyst uses.
    client = FoundryChatClient(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        model=os.environ["FOUNDRY_MODEL"],
        credential=AzureCliCredential(),
    )
    analyst_files = CodeInterpreterFiles(client)

    # 2. Define the producer's backend tool. It hands the bytes to the analyst's provider and
    #    returns only a short status for the model and the workflow messages.
    @tool(approval_mode="never_require")
    async def generate_sales_data() -> str:
        """Generate the sales CSV and make it available to DataAnalystAgent."""
        await analyst_files.upload("sales.csv", generate_sales_csv())
        return "sales.csv is ready for DataAnalystAgent. Columns: order_id, region, units, unit_price."

    producer_agent = Agent(
        name="DataProducerAgent",
        description="Generates the sales CSV and makes it available to DataAnalystAgent.",
        instructions="Call generate_sales_data once, then report its status in one sentence. Do not analyze the data.",
        client=client,
        tools=generate_sales_data,
    )

    # 3. Attach the provider to the receiving agent. It has no fixed Code Interpreter tool.
    analyst_agent = Agent(
        name="DataAnalystAgent",
        description="Analyzes the generated CSV with Python. Needs DataProducerAgent to run first.",
        instructions=(
            "Use the python tool to analyze the CSV file in /mnt/data. List the directory to find it. "
            "Report only aggregated results, and never print raw rows."
        ),
        client=client,
        context_providers=[analyst_files],
    )

    manager_agent = Agent(
        name="MagenticManager",
        description="Orchestrator that coordinates data generation and analysis",
        instructions="You coordinate a team to complete tasks efficiently.",
        client=client,
    )

    # 4. Build the Magentic workflow.
    workflow = MagenticBuilder(
        participants=[producer_agent, analyst_agent],
        intermediate_output_from=[producer_agent, analyst_agent],
        manager_agent=manager_agent,
        max_round_count=10,
        max_stall_count=3,
        max_reset_count=2,
    ).build()

    task = (
        "Generate the sales data, then calculate total revenue (units * unit_price) per region "
        "and tell me which region has the highest revenue."
    )
    print(f"Task: {task}")

    # 5. Run the workflow. The `async with` block closes the stream before cleanup starts, even if
    #    reading it fails, so the local run is asked to stop before the uploads are deleted.
    try:
        last_executor_id: str | None = None
        async with workflow.run(task, stream=True) as stream:
            async for event in stream:
                if event.type in ("intermediate", "output"):
                    if event.executor_id != last_executor_id:
                        print(f"\n- {event.executor_id}: ", end="", flush=True)
                        last_executor_id = event.executor_id
                    print(cast(AgentResponseUpdate, event.data).text, end="", flush=True)
        print()
    finally:
        try:
            await analyst_files.delete_uploads()
        finally:
            await client.close()


if __name__ == "__main__":
    asyncio.run(main())

"""
Expected output (abridged; IDs and model wording vary, the totals do not):
Task: Generate the sales data, then calculate total revenue (units * unit_price) per region and tell me ...

[Uploaded sales.csv (3117 bytes) as assistant-abc123]

- DataProducerAgent: sales.csv is ready for DataAnalystAgent.
- DataAnalystAgent: Revenue per region: South 16,961; East 14,413; North 12,393; West 11,529.
- magentic_orchestrator: South has the highest revenue, with a total of 16,961.
[Deleted uploaded file assistant-abc123]
"""
