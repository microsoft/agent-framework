# Copyright (c) Microsoft. All rights reserved.

"""Declarative types must survive restricted checkpoint deserialization."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from agent_framework import FileCheckpointStorage, WorkflowCheckpoint
from agent_framework_declarative._workflows import (
    ActionComplete,
    ActionTrigger,
    AgentExternalInputRequest,
    AgentExternalInputResponse,
    ExternalInputRequest,
    ExternalInputResponse,
    ExternalLoopState,
    LoopControl,
    LoopIterationResult,
    MCPToolApprovalRequest,
    ToolApprovalRequest,
    ToolApprovalResponse,
    WorkflowFactory,
)
from agent_framework_declarative._workflows._declarative_base import ConditionResult


def _checkpoint_payloads() -> list[tuple[str, Any]]:
    """Return populated instances of declarative types crossing checkpoint boundaries."""
    return [
        ("ActionTrigger", ActionTrigger(data={"action": "start"})),
        ("ActionComplete", ActionComplete(result={"completed": True})),
        ("ConditionResult", ConditionResult(matched=True, branch_index=0, value={"condition": "matched"})),
        ("LoopIterationResult", LoopIterationResult(has_next=True, current_item={"value": 1}, current_index=0)),
        ("LoopControl", LoopControl(action="break")),
        (
            "ExternalInputRequest",
            ExternalInputRequest(request_id="external-request", message="Continue?", metadata={"source": "test"}),
        ),
        ("ExternalInputResponse", ExternalInputResponse(user_input="yes", value={"approved": True})),
        (
            "AgentExternalInputRequest",
            AgentExternalInputRequest(
                request_id="agent-request",
                agent_name="reviewer",
                agent_response="Need clarification",
                iteration=1,
            ),
        ),
        ("AgentExternalInputResponse", AgentExternalInputResponse(user_input="continue")),
        (
            "ToolApprovalRequest",
            ToolApprovalRequest(request_id="tool-request", function_name="send", arguments={"to": "user"}),
        ),
        ("ToolApprovalResponse", ToolApprovalResponse(approved=True, reason="reviewed")),
        (
            "MCPToolApprovalRequest",
            MCPToolApprovalRequest(
                request_id="mcp-request",
                tool_name="lookup",
                server_url="https://example.test/mcp",
                server_label="test",
                arguments={"query": "status"},
            ),
        ),
        (
            "ExternalLoopState",
            ExternalLoopState(
                agent_name="reviewer",
                iteration=1,
                external_loop_when="continue",
                messages_var=None,
                response_obj_var=None,
                result_property=None,
                auto_send=True,
            ),
        ),
    ]


@pytest.mark.parametrize(
    ("name", "payload"),
    _checkpoint_payloads(),
    ids=[name for name, _ in _checkpoint_payloads()],
)
async def test_declarative_checkpoint_type_round_trips_without_allowlist(
    tmp_path: Path, name: str, payload: Any
) -> None:
    """Importing declarative workflows permits their built-in checkpoint payloads."""
    storage = FileCheckpointStorage(tmp_path)
    checkpoint_id = f"declarative-{name}"
    await storage.save(
        WorkflowCheckpoint(
            workflow_name="declarative",
            graph_signature_hash="test-hash",
            checkpoint_id=checkpoint_id,
            state={"payload": payload},
        )
    )

    restored = await storage.load(checkpoint_id)
    restored_payload = restored.state["payload"]

    assert type(restored_payload) is type(payload)
    assert vars(restored_payload) == vars(payload)


async def test_declarative_workflow_restores_file_checkpoints_without_allowlist(tmp_path: Path) -> None:
    """A paused declarative workflow resumes from its latest file checkpoint."""
    yaml = """
name: declarative-checkpoint-registration
actions:
  - kind: SetValue
    path: Local.greeting
    value: Hello
  - kind: RequestExternalInput
    id: ask
    prompt: Approve?
    variable: Local.answer
  - kind: SendActivity
    activity:
      text: Done
"""
    storage = FileCheckpointStorage(tmp_path)
    workflow = WorkflowFactory(checkpoint_storage=storage).create_workflow_from_yaml(yaml)

    paused = await workflow.run({})
    request = paused.get_request_info_events()[0]

    files = sorted(tmp_path.glob("*.json"))
    assert len(files) > 1
    checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
    assert {checkpoint.checkpoint_id for checkpoint in checkpoints} == {path.stem for path in files}
    for path in files:
        await storage.load(path.stem)

    paused_checkpoint = next(
        checkpoint for checkpoint in checkpoints if request.request_id in checkpoint.pending_request_info_events
    )
    latest_checkpoint = await storage.get_latest(workflow_name=workflow.name)
    assert latest_checkpoint is not None
    assert latest_checkpoint.checkpoint_id == paused_checkpoint.checkpoint_id

    restored_workflow = WorkflowFactory(checkpoint_storage=storage).create_workflow_from_yaml(yaml)
    resumed = await restored_workflow.run(
        checkpoint_id=paused_checkpoint.checkpoint_id,
        responses={request.request_id: ExternalInputResponse(user_input="yes")},
    )

    assert resumed.get_outputs() == ["Done"]
