# /// script
# dependencies = ["agent-framework-foundry-hosting-responses", "pydantic"]
# ///
# Copyright (c) Microsoft. All rights reserved.

"""Pause a native typed workflow for approval; simulate publication without external side effects."""

import uuid

from agent_framework import (
    Content,
    Executor,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    handler,
    response_handler,
)
from agent_framework.foundry import (
    CheckpointStoreProvider,
    InvalidHostedRequest,
    ResponsesRequest,
    ResponsesWorkflowHostServer,
    WorkflowTurn,
)
from pydantic import BaseModel, Field, ValidationError


class PublicationRequest(BaseModel):
    summary: str = Field(min_length=1)


class PublicationResult(BaseModel):
    summary: str
    approved: bool


class PublicationExecutor(Executor):
    def __init__(self) -> None:
        super().__init__(id="publication")

    @handler
    async def review(self, request: PublicationRequest, ctx: WorkflowContext[str, PublicationResult]) -> None:
        ctx.set_state("summary", request.summary)
        request_id = uuid.uuid4().hex
        call = Content.from_function_call(
            uuid.uuid4().hex,
            "publish_summary",
            arguments={"summary": request.summary},
            id=request_id,
        )
        await ctx.request_info(Content.from_function_approval_request(request_id, call), Content)

    @response_handler
    async def decide(self, request: Content, response: Content, ctx: WorkflowContext[str, PublicationResult]) -> None:
        await ctx.yield_output(PublicationResult(summary=ctx.get_state("summary"), approved=response.approved is True))


def build_workflow(request: ResponsesRequest) -> Workflow:
    return WorkflowBuilder(name="approved-publication-v1", start_executor=PublicationExecutor()).build()


def parse_input(request: ResponsesRequest) -> WorkflowTurn[PublicationRequest]:
    items = request.get_input_items()
    if any(item.get("type") == "mcp_approval_response" for item in items):
        return WorkflowTurn(responses=request.get_workflow_responses())
    try:
        publication_request = PublicationRequest.model_validate_json(request.get_input_text() or "")
    except ValidationError as ex:
        # InvalidHostedRequest becomes a caller-visible `invalid_prompt`; other exceptions are `server_error`.
        raise InvalidHostedRequest('Input must be JSON text such as {"summary": "Q3 results"}.') from ex
    return WorkflowTurn(input=publication_request)


def main() -> None:
    ResponsesWorkflowHostServer(
        workflow=build_workflow,
        parse_input=parse_input,
        checkpoint_store_provider=CheckpointStoreProvider(
            allowed_checkpoint_types=[f"{PublicationRequest.__module__}:{PublicationRequest.__qualname__}"],
        ),
    ).run()


if __name__ == "__main__":
    main()
