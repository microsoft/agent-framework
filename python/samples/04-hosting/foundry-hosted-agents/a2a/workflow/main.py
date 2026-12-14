# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "agent-framework-foundry-hosting-a2a",
# ]
# ///
# Copyright (c) Microsoft. All rights reserved.

"""Host a deterministic workflow with the experimental Foundry A2A workflow host.

Each A2A task runs a freshly built workflow once. The single text part of the message becomes the
workflow input, and the workflow outputs become one task artifact. This sample needs no model.
"""

from __future__ import annotations

from a2a.server.agent_execution import RequestContext
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from agent_framework import Executor, Workflow, WorkflowBuilder, WorkflowContext, handler
from agent_framework.foundry import A2AWorkflowHostServer
from typing_extensions import Never


class Shout(Executor):
    """Upper-case the text input."""

    @handler
    async def shout(self, text: str, ctx: WorkflowContext[str]) -> None:
        await ctx.send_message(text.upper())


class Punctuate(Executor):
    """Yield the final output."""

    @handler
    async def punctuate(self, text: str, ctx: WorkflowContext[Never, str]) -> None:
        await ctx.yield_output(f"{text}!")


# 1. Build a fresh workflow for every task; the host never shares workflow instances between tasks.
def build_workflow(request: RequestContext) -> Workflow:
    shout = Shout(id="shout")
    punctuate = Punctuate(id="punctuate")
    return WorkflowBuilder(name="shouter", start_executor=shout).add_edge(shout, punctuate).build()


def main() -> None:
    # 2. The card's default input and output modes are enforced for every task.
    card = AgentCard(
        name="shouter",
        description="Shouts the text it receives.",
        version="1.0.0",
        default_input_modes=["text"],
        default_output_modes=["text"],
        capabilities=AgentCapabilities(streaming=False),
        supported_interfaces=[
            AgentInterface(url="http://localhost:8088/a2a", protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        skills=[AgentSkill(id="shout", name="Shout", description="Upper-cases text.", tags=["text"])],
    )
    A2AWorkflowHostServer(build_workflow, agent_card=card).run()


if __name__ == "__main__":
    main()
