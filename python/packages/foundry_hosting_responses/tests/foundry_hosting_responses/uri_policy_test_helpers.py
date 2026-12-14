# Copyright (c) Microsoft. All rights reserved.

"""Helpers for Foundry Hosting attachment URI policy tests."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from agent_framework import Content, Executor, Message, WorkflowContext, handler, response_handler
from agent_framework_foundry_hosting import (
    ParsedHostedAgentRequest,
    WorkflowTurn,
)
from pydantic import BaseModel, ConfigDict

from agent_framework_foundry_hosting_responses import (
    ResponsesRequest,
)


@dataclass
class DataclassAttachmentReply:
    attachment: Content


@dataclass(slots=True)
class SlotsAttachmentReply:
    attachments: tuple[Content, ...]


class _SlotsSerializationReplyBase:
    __slots__ = ("attachment",)


class SlotsSerializationReply(_SlotsSerializationReplyBase):
    __slots__ = ("unset",)

    def __init__(self, attachment: Content) -> None:
        self.attachment = attachment

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SlotsSerializationReply:
        attachment = data["attachment"]
        if not isinstance(attachment, Content):
            attachment = Content.from_dict(attachment)
        return cls(attachment)


class ModelAttachmentReply(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="allow")

    attachment: Content | None = None


@dataclass(eq=False)
class CyclicReply:
    attachment: Content
    parent: CyclicReply | None = None

    def __post_init__(self) -> None:
        self.parent = self


def parse_input_allowing_gs(request: ResponsesRequest) -> ParsedHostedAgentRequest[Any]:
    return ParsedHostedAgentRequest[Any](
        messages=request.get_input_messages(allowed_uri_schemes={"gs"}),
        options={},
    )


def parse_workflow_with_uri_policy(
    request: ResponsesRequest, *, allowed_uri_schemes: Collection[str] | None
) -> WorkflowTurn[Any]:
    if any(item.get("type") == "function_call_output" for item in request.get_input_items()):
        return WorkflowTurn(responses=request.get_workflow_responses(allowed_uri_schemes=allowed_uri_schemes))
    return WorkflowTurn(input=request.get_input_text())


class UriPolicyReplyExecutor(Executor):
    def __init__(self, response_type: Any, observed: list[Any]) -> None:
        super().__init__("uri_policy_reply")
        self.response_type = response_type
        self.observed = observed

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str, Any]) -> None:
        await ctx.request_info(message, self.response_type, request_id="attachment")

    @response_handler
    async def resume(
        self,
        request: str,
        response: Content
        | list[Content]
        | Message
        | DataclassAttachmentReply
        | SlotsSerializationReply
        | dict[str, Any],
        ctx: WorkflowContext[str, str],
    ) -> None:
        self.observed.append(response)
        await ctx.yield_output("received")
