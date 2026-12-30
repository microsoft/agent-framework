# Copyright (c) Microsoft. All rights reserved.

"""
Sample: Sub-Workflow Delegation (parent/child hand-off with human input)

What it does:
- A parent coordinator answers routine questions through an FAQ specialist and delegates only damage claims to a
  child workflow.
- The child's specialists talk to the customer directly. Each reply goes back to the specialist that asked, and the
  specialists hand work to each other, including back for a revision, without involving the coordinator.
- The process "restarts" in the middle of the claim. A new workflow instance resumes from a checkpoint and continues
  with the specialist that was waiting.
- The child returns to the coordinator exactly once, when the whole claim is complete.

    coordinator <──> faq_specialist
        │  ▲
        │  └─────────── ClaimResult (once) ───────────┐
        ▼                                             │
      claim_workflow [ claim_intake <──> claim_review ]
                            ▲                 ▲
                            └──── customer ───┘

Use this pattern when you want nested hand-offs. `HandoffBuilder` participants are agents, so a workflow can't be passed
to it as a participant. `WorkflowBuilder` and `WorkflowExecutor` make the same routing explicit instead.

The specialists are plain executors so that the routing is easy to follow and the output is repeatable. In a real
application each of them could call an agent.

Related samples:
- sub_workflow_request_interception.py: the parent answers the child's requests instead of passing them through.
- ../checkpoint/sub_workflow_checkpoint.py: checkpoint details, with a parent that relays the child's requests.

Prerequisites:
- No external services required.
"""

import asyncio
from dataclasses import dataclass, field
from tempfile import TemporaryDirectory
from typing import Never

from agent_framework import (
    Executor,
    FileCheckpointStorage,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowExecutor,
    handler,
    response_handler,
)


# 1. Define the messages. The type of a message says which side of the parent/child boundary it belongs to.
@dataclass
class FaqQuestion:
    """Coordinator -> FAQ specialist."""

    text: str


@dataclass
class FaqAnswer:
    """FAQ specialist -> coordinator."""

    text: str


@dataclass
class ClaimDraft:
    """Coordinator -> child workflow, and between the specialists inside the child."""

    request: str
    answers: dict[str, str] = field(default_factory=dict[str, str])


@dataclass
class ClaimResult:
    """Child workflow -> coordinator. Sent once, when the claim is complete."""

    request: str
    answers: dict[str, str]


@dataclass
class CustomerPrompt:
    """Child specialist -> customer.

    The prompt carries the draft, so a specialist needs no state of its own: the draft is saved in the checkpoint
    with the pending request and handed back together with the reply.
    """

    specialist: str
    text: str
    draft: ClaimDraft
    field_name: str = ""


# 2. Define the child workflow's specialists.
CLAIM_QUESTIONS = {
    "damage": "What is damaged?",
    "resolution": "Would you like a refund or a replacement?",
}


class ClaimIntake(Executor):
    """Collects the claim details, one question at a time."""

    def __init__(self) -> None:
        super().__init__(id="claim_intake")

    @handler
    async def collect(self, draft: ClaimDraft, ctx: WorkflowContext[ClaimDraft]) -> None:
        """Start a new claim, or take one back from the reviewer for a revision."""
        for field_name, question in CLAIM_QUESTIONS.items():
            if field_name not in draft.answers:
                # This handler ends here. The workflow goes idle, and on_reply continues when the customer replies.
                await ctx.request_info(CustomerPrompt(self.id, question, draft, field_name), str)
                return

        # Nothing is missing, so hand off to the next specialist inside the child.
        await ctx.send_message(draft, target_id="claim_review")

    @response_handler
    async def on_reply(self, prompt: CustomerPrompt, reply: str, ctx: WorkflowContext[ClaimDraft]) -> None:
        """Receive the reply here, not in the coordinator, and carry on with the claim."""
        draft = prompt.draft
        await self.collect(ClaimDraft(draft.request, {**draft.answers, prompt.field_name: reply}), ctx)


class ClaimReview(Executor):
    """Asks the customer to confirm the claim. Only this specialist can complete the child workflow."""

    def __init__(self) -> None:
        super().__init__(id="claim_review")

    @handler
    async def review(self, draft: ClaimDraft, ctx: WorkflowContext[ClaimDraft, ClaimResult]) -> None:
        summary = ", ".join(f"{name}={answer}" for name, answer in draft.answers.items())
        text = f"Please check: {summary}. Reply 'confirm' or 'change <field>'."
        await ctx.request_info(CustomerPrompt(self.id, text, draft), str)

    @response_handler
    async def on_reply(self, prompt: CustomerPrompt, reply: str, ctx: WorkflowContext[ClaimDraft, ClaimResult]) -> None:
        draft = prompt.draft
        command = reply.strip().lower()

        if command == "confirm":
            # The child's only output. WorkflowExecutor sends it to the coordinator as a message.
            await ctx.yield_output(ClaimResult(draft.request, draft.answers))
            return

        field_name = command.removeprefix("change ")
        if field_name not in draft.answers:
            # Not a reply we understand: ask again.
            await self.review(draft, ctx)
            return

        # Local return: drop the answer and hand back to intake. The coordinator doesn't see this.
        print(f"  [claim_review] handing back to claim_intake to change '{field_name}'")
        kept = {name: answer for name, answer in draft.answers.items() if name != field_name}
        await ctx.send_message(ClaimDraft(draft.request, kept), target_id="claim_intake")


# 3. Define the parent workflow's executors.
class FaqSpecialist(Executor):
    """Answers routine questions and always returns to the coordinator."""

    def __init__(self) -> None:
        super().__init__(id="faq_specialist")

    @handler
    async def answer(self, question: FaqQuestion, ctx: WorkflowContext[FaqAnswer]) -> None:
        await ctx.send_message(FaqAnswer("We're open 9:00-17:00, Monday to Friday."))


class Coordinator(Executor):
    """Decides who handles each request and gives the customer the final answer."""

    def __init__(self) -> None:
        super().__init__(id="coordinator")

    @handler
    async def route(self, request: str, ctx: WorkflowContext[FaqQuestion | ClaimDraft]) -> None:
        # A real coordinator could ask an agent to classify the request here.
        if "damaged" in request.lower():
            print("  [coordinator] delegating to claim_workflow")
            await ctx.send_message(ClaimDraft(request), target_id="claim_workflow")
        else:
            print("  [coordinator] asking faq_specialist")
            await ctx.send_message(FaqQuestion(request), target_id="faq_specialist")

    @handler
    async def on_faq_answer(self, answer: FaqAnswer, ctx: WorkflowContext[Never, str]) -> None:
        await ctx.yield_output(answer.text)

    @handler
    async def on_claim_result(self, result: ClaimResult, ctx: WorkflowContext[Never, str]) -> None:
        print("  [coordinator] claim_workflow returned its result")
        await ctx.yield_output(f"Your {result.answers['resolution']} for the {result.answers['damage']} is on its way.")


# 4. Build the workflows.
def build_claim_workflow() -> Workflow:
    """Build the child. The edges in both directions let the specialists hand work back and forth."""
    intake = ClaimIntake()
    review = ClaimReview()
    return (
        WorkflowBuilder(name="claim", start_executor=intake, output_from=[review])
        .add_edge(intake, review)
        .add_edge(review, intake)
        .build()
    )


def build_support_workflow(storage: FileCheckpointStorage) -> Workflow:
    """Build the parent. Only the parent has checkpoint storage: its checkpoints include the child's state."""
    coordinator = Coordinator()
    faq = FaqSpecialist()
    # propagate_request=True sends the child's prompts straight to the caller, and the replies straight back to the
    # child. Without it, each prompt is sent to the parent's executors as a SubWorkflowRequestMessage, and the
    # coordinator would need a handler to answer or relay it (see sub_workflow_request_interception.py).
    claim = WorkflowExecutor(build_claim_workflow(), id="claim_workflow", propagate_request=True)
    return (
        # The fixed name lets a new instance find the checkpoints of an earlier one.
        WorkflowBuilder(
            name="support", start_executor=coordinator, checkpoint_storage=storage, output_from=[coordinator]
        )
        .add_edge(coordinator, faq)
        .add_edge(faq, coordinator)
        .add_edge(coordinator, claim)
        .add_edge(claim, coordinator)
        .build()
    )


# 5. Run a routine request, then a delegated one.
async def main() -> None:
    # A real application would keep the checkpoints in a durable location.
    with TemporaryDirectory() as checkpoint_dir:
        # File checkpoints load only the application types listed here.
        storage = FileCheckpointStorage(
            checkpoint_dir,
            allowed_checkpoint_types=[
                f"{message_type.__module__}:{message_type.__qualname__}"
                for message_type in (FaqQuestion, FaqAnswer, ClaimDraft, ClaimResult, CustomerPrompt)
            ],
        )
        workflow = build_support_workflow(storage)

        print("=== Routine request ===")
        request = "When are you open?"
        print(f"Customer: {request}")
        result = await workflow.run(request)
        print(f"Final answer: {result.get_outputs()[0]}")

        print("\n=== Delegated request ===")
        request = "My order arrived damaged."
        print(f"Customer: {request}")
        result = await workflow.run(request)
        final_answers = result.get_outputs()

        # Scripted customer replies. A real application would wait for the customer instead.
        replies = ["blue mug", "refund", "change resolution", "replacement", "confirm"]
        for turn, reply in enumerate(replies, start=1):
            prompt_event = result.get_request_info_events()[0]
            print(f"{prompt_event.data.specialist}: {prompt_event.data.text}")

            checkpoint_id: str | None = None
            if turn == 4:
                # Simulate a restart while intake waits for the revised answer: discard the workflow, build a new one
                # and resume it from the latest checkpoint. The reply is delivered in the same call.
                checkpoint = await storage.get_latest(workflow_name=workflow.name)
                if checkpoint is None:
                    raise RuntimeError("No checkpoint found.")
                checkpoint_id = checkpoint.checkpoint_id
                workflow = build_support_workflow(storage)
                print("--- restarted: resuming from the latest checkpoint ---")

            print(f"Customer: {reply}")
            result = await workflow.run(responses={prompt_event.request_id: reply}, checkpoint_id=checkpoint_id)
            final_answers.extend(result.get_outputs())

        # However many turns the child took, the parent finishes the request once.
        if len(final_answers) != 1:
            raise RuntimeError(f"Expected one final answer, got {len(final_answers)}.")
        print(f"Final answer: {final_answers[0]}")


if __name__ == "__main__":
    asyncio.run(main())

"""
Sample output:

=== Routine request ===
Customer: When are you open?
  [coordinator] asking faq_specialist
Final answer: We're open 9:00-17:00, Monday to Friday.

=== Delegated request ===
Customer: My order arrived damaged.
  [coordinator] delegating to claim_workflow
claim_intake: What is damaged?
Customer: blue mug
claim_intake: Would you like a refund or a replacement?
Customer: refund
claim_review: Please check: damage=blue mug, resolution=refund. Reply 'confirm' or 'change <field>'.
Customer: change resolution
  [claim_review] handing back to claim_intake to change 'resolution'
claim_intake: Would you like a refund or a replacement?
--- restarted: resuming from the latest checkpoint ---
Customer: replacement
claim_review: Please check: damage=blue mug, resolution=replacement. Reply 'confirm' or 'change <field>'.
Customer: confirm
  [coordinator] claim_workflow returned its result
Final answer: Your replacement for the blue mug is on its way.
"""
