# Copyright (c) Microsoft. All rights reserved.

# /// script
# dependencies = ["agent-framework-core", "agent-framework-foundry", "azure-identity"]
# ///

"""Bound a parent agent loop, show its usage to the model, and meter child work separately.

The parent budget uses ``cost_for_usage`` to price each completed pass by the model that served it.
Use ``costs_per_million`` instead when one flat rate map is enough.

Set FOUNDRY_PROJECT_ENDPOINT and FOUNDRY_MODEL, then run ``az login``.
All prices are illustrative USD estimates. Replace them with your deployment's rates.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from agent_framework import Agent, AgentBudget, AgentLoopMiddleware, AgentResponse, tool
from agent_framework.foundry import FoundryChatClient
from azure.identity.aio import AzureCliCredential

# Illustrative USD rates per million (input, output) tokens, keyed by model name prefix.
# Providers may report a versioned name, such as "gpt-6-astra-2026-09-03".
MODEL_RATES = {"gpt-6-astra": (10.0, 50.0), "gpt-5.4-nano": (0.2, 1.25)}
FALLBACK_RATES = (1.0, 4.0)


def price_response(response: AgentResponse) -> float:
    """Price one completed pass from its model and usage. Must return a finite, non-negative amount."""
    model = response.model or ""
    input_rate, output_rate = next(
        (rates for prefix, rates in MODEL_RATES.items() if model.startswith(prefix)), FALLBACK_RATES
    )
    usage = response.usage_details or {}
    inputs = usage.get("input_token_count") or 0
    outputs = usage.get("output_token_count") or 0
    return (inputs * input_rate + outputs * output_rate) / 1_000_000


async def main() -> None:
    async with AzureCliCredential() as credential, FoundryChatClient(credential=credential) as client:
        # Install exactly one loop for this run. The seeds represent prior parent spend.
        budget = AgentBudget(
            max_tokens=4_000,
            max_cost=0.05,
            max_duration=30,
            current_tokens=200,
            current_cost=0.001,
            cost_for_usage=price_response,
            inject_status_message=True,
        )

        # Record the child's estimate outside the parent loop.
        child = Agent(client=client, name="idea_generator", instructions="Propose one original idea in one sentence.")
        child_costs: list[float | None] = []

        @tool
        async def suggest_idea(topic: Annotated[str, "The topic for the new idea."]) -> str:
            """Ask the child agent for one idea."""
            result = await child.run(topic)
            usage = result.usage_details or {}
            tokens = usage.get("total_token_count")
            inputs = usage.get("input_token_count")
            outputs = usage.get("output_token_count")
            if tokens is None and inputs is not None and outputs is not None:
                tokens = inputs + outputs
            child_costs.append(None if tokens is None else tokens * 2.0 / 1_000_000)
            return result.text

        parent = Agent(
            client=client,
            name="workshop_planner",
            instructions=(
                "Use suggest_idea to propose a workshop activity and improve it on request. "
                "End with DONE when you have an activity and a clear learning outcome."
            ),
            tools=[suggest_idea],
        )

        def needs_work(*, last_result: AgentResponse, **_: object) -> bool:
            return not last_result.text.rstrip().endswith("DONE")

        result = await parent.run(
            "Plan a short workshop activity about local biodiversity.",
            middleware=[AgentLoopMiddleware(needs_work, budget=budget, max_iterations=3, return_final_only=True)],
        )

        # Carry forward only known deltas. The parent report does not include child estimates.
        print(result.text)
        report = result.additional_properties["loop_budget"]
        print(f"Parent run: {report['run_tokens']} tokens, estimated USD {report['run_cost']}")
        print(f"Child estimates in USD (None means unknown): {child_costs}")


if __name__ == "__main__":
    asyncio.run(main())


# Example (values vary by model):
# Parent run: 727 tokens, estimated USD 0.02059
# Child estimates in USD (None means unknown): [0.000582]
