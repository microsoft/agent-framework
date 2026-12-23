# Copyright (c) Microsoft. All rights reserved.

"""Built-in declarative workflow types must survive a checkpoint round trip.

Checkpoint restore runs pickle through a restricted unpickler. Its default allowlist
trusts ``agent_framework.`` and ``agent_framework_orchestrations.`` but not
``agent_framework_declarative``, so framework-owned declarative types have to opt in by
name. Importing the package is what registers them.

These tests use a ``FileCheckpointStorage`` built with **no** ``allowed_checkpoint_types``,
because the bug was that users had to supply framework-internal module paths themselves.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_framework import (
    AgentResponse,
    Content,
    FileCheckpointStorage,
    Message,
    Workflow,
    WorkflowCheckpoint,
    WorkflowCheckpointException,
    WorkflowRunResult,
)
from agent_framework._workflows._checkpoint import _encode_checkpoint_for_storage
from agent_framework._workflows._checkpoint_encoding import (
    _FRAMEWORK_MODULE_PREFIXES,
    _REGISTERED_CHECKPOINT_TYPE_KEYS,
    decode_checkpoint_value,
    encode_checkpoint_value,
)

from agent_framework_declarative import ExternalInputResponse, WorkflowFactory
from agent_framework_declarative._workflows import (
    ActionComplete,
    ActionTrigger,
    AgentExternalInputRequest,
    AgentExternalInputResponse,
    ExternalInputRequest,
    ExternalLoopState,
    LoopControl,
    LoopIterationResult,
    MCPToolApprovalRequest,
    MCPToolInvocation,
    MCPToolResult,
    ToolApprovalRequest,
    ToolApprovalResponse,
)
from agent_framework_declarative._workflows._declarative_base import ConditionResult
from agent_framework_declarative._workflows._executors_agents import AgentResult

try:
    import powerfx  # noqa: F401

    _powerfx_available = True
except (ImportError, RuntimeError):
    _powerfx_available = False


def _payloads() -> list[tuple[str, Any]]:
    """One populated instance of every declarative type that crosses a checkpoint."""
    message = Message(role="assistant", contents=["Which city?"])
    return [
        ("ActionTrigger", ActionTrigger(data={"input": "hello"})),
        ("ActionComplete", ActionComplete(result={"value": 1})),
        ("ConditionResult", ConditionResult(matched=True, branch_index=0, value=True)),
        ("LoopIterationResult", LoopIterationResult(has_next=True, current_item="a", current_index=0)),
        ("LoopControl", LoopControl(action="break")),
        ("ExternalInputRequest", ExternalInputRequest(request_id="r1", message="Approve?", metadata={"k": "v"})),
        ("ExternalInputResponse", ExternalInputResponse(user_input="yes", value={"approved": True})),
        (
            "AgentExternalInputRequest",
            AgentExternalInputRequest(
                request_id="r2",
                agent_name="planner",
                agent_response="Which city?",
                iteration=1,
                messages=[message],
                function_calls=[Content.from_function_call(call_id="c1", name="lookup", arguments={"q": "x"})],
            ),
        ),
        (
            "AgentExternalInputResponse",
            AgentExternalInputResponse(
                user_input="Seattle",
                messages=[Message(role="user", contents=["Seattle"])],
                function_results={"c1": Content.from_function_result(call_id="c1", result="ok")},
            ),
        ),
        ("ToolApprovalRequest", ToolApprovalRequest(request_id="r3", function_name="send", arguments={"to": "a"})),
        ("ToolApprovalResponse", ToolApprovalResponse(approved=False, reason="not now")),
        (
            "MCPToolApprovalRequest",
            MCPToolApprovalRequest(
                request_id="r4",
                tool_name="search",
                server_url="https://example.com/mcp",
                server_label="docs",
                arguments={"query": "agents"},
                header_names=["Authorization"],
                metadata={"source": "test"},
            ),
        ),
        (
            "ExternalLoopState",
            ExternalLoopState(
                agent_name="planner",
                iteration=2,
                external_loop_when="=true",
                messages_var="Local.messages",
                response_obj_var=None,
                result_property=None,
                auto_send=True,
            ),
        ),
    ]


@pytest.mark.parametrize(("name", "payload"), _payloads(), ids=[name for name, _ in _payloads()])
async def test_declarative_type_survives_checkpoint_round_trip(tmp_path: Path, name: str, payload: Any) -> None:
    """Saving and restoring a built-in declarative payload needs no user allowlist."""
    storage = FileCheckpointStorage(tmp_path)  # deliberately no allowed_checkpoint_types
    await storage.save(
        WorkflowCheckpoint(
            workflow_name="declarative",
            graph_signature_hash="test-hash",
            checkpoint_id=f"ck-{name}",
            state={"payload": payload},
        )
    )

    restored = await storage.load(f"ck-{name}")

    restored_payload = restored.state["payload"]
    assert type(restored_payload) is type(payload)
    assert vars(restored_payload).keys() == vars(payload).keys()


@pytest.mark.parametrize("payload", [payload for _, payload in _payloads()], ids=[name for name, _ in _payloads()])
def test_declarative_type_survives_the_codec_shared_with_cosmos(payload: Any) -> None:
    """``CosmosCheckpointStorage`` keeps the same encoding in a JSON document, so no container is needed here."""
    checkpoint = WorkflowCheckpoint(
        workflow_name="declarative", graph_signature_hash="test-hash", state={"payload": payload}
    )

    document = json.loads(json.dumps(_encode_checkpoint_for_storage(checkpoint, frozenset())))
    restored = WorkflowCheckpoint.from_dict(decode_checkpoint_value(document, allowed_types=frozenset()))

    assert type(restored.state["payload"]) is type(payload)


def test_only_checkpointed_types_are_registered() -> None:
    """Each registration widens what every restricted decoder accepts, so pin the exact set.

    The expected set comes from ``_payloads``, so a new registration also needs a round-trip case.
    """
    registered = {key for key in _REGISTERED_CHECKPOINT_TYPE_KEYS if key.startswith("agent_framework_declarative.")}

    assert registered == {f"{type(payload).__module__}:{type(payload).__qualname__}" for _, payload in _payloads()}


def test_unregistered_declarative_type_is_rejected() -> None:
    """Declarative types are trusted by name; the package prefix is not."""
    assert not AgentResult.__module__.startswith(_FRAMEWORK_MODULE_PREFIXES)
    encoded = encode_checkpoint_value(AgentResult(success=True, response="done", agent_name="planner"))

    with pytest.raises(WorkflowCheckpointException, match="_executors_agents:AgentResult"):
        decode_checkpoint_value(encoded, allowed_types=frozenset())


def test_unrelated_package_sharing_the_name_prefix_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A distribution is not trusted for being named ``agent_framework_*``."""
    module = ModuleType("agent_framework_foo")
    foo_type = type("Foo", (), {"__module__": module.__name__})
    monkeypatch.setattr(module, "Foo", foo_type, raising=False)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    encoded = encode_checkpoint_value(foo_type())

    with pytest.raises(WorkflowCheckpointException, match="agent_framework_foo:Foo"):
        decode_checkpoint_value(encoded, allowed_types=frozenset())


class _RecordingStorage(FileCheckpointStorage):
    """File storage that keeps the save errors, which a workflow run only logs."""

    def __init__(self, storage_path: Path) -> None:
        super().__init__(storage_path)  # deliberately no allowed_checkpoint_types
        self.errors: list[Exception] = []

    async def save(self, checkpoint: WorkflowCheckpoint) -> str:
        try:
            return await super().save(checkpoint)
        except Exception as ex:
            self.errors.append(ex)
            raise


async def _resume_from_disk(
    storage: _RecordingStorage, build_workflow: Callable[[], Workflow], response: Any
) -> tuple[Any, WorkflowRunResult]:
    """Run until the workflow pauses, then answer the request in a fresh workflow restored from disk.

    Returns the request as it was restored and the result of the resumed run.
    """
    paused_workflow = build_workflow()
    [request] = (await paused_workflow.run({})).get_request_info_events()
    assert storage.errors == []

    latest = await storage.get_latest(workflow_name=paused_workflow.name)
    assert latest is not None
    workflow = build_workflow()
    [restored_request] = (await workflow.run(checkpoint_id=latest.checkpoint_id)).get_request_info_events()
    assert restored_request.request_id == request.request_id

    result = await workflow.run(responses={request.request_id: response})
    assert storage.errors == []
    return restored_request.data, result


@pytest.mark.skipif(not _powerfx_available, reason="PowerFx engine not available")
@pytest.mark.parametrize(
    "ask", [{"kind": "RequestExternalInput", "prompt": "Approve?"}, {"kind": "Question", "question": "Approve?"}]
)
async def test_external_input_resumes_from_file_checkpoint(tmp_path: Path, ask: dict[str, Any]) -> None:
    """State set before the pause and the answer given after it both reach the next action."""
    storage = _RecordingStorage(tmp_path)
    definition = {
        "name": "external-input",
        "actions": [
            {"kind": "SetValue", "path": "Local.greeting", "value": "Hello"},
            {**ask, "id": "ask", "variable": "Local.answer"},
            {"kind": "SendActivity", "activity": {"text": '=Concatenate(Local.greeting, " - answer ", Local.answer)'}},
        ],
    }

    request, result = await _resume_from_disk(
        storage,
        lambda: WorkflowFactory(checkpoint_storage=storage).create_workflow_from_definition(definition),
        ExternalInputResponse(user_input="yes"),
    )

    assert isinstance(request, ExternalInputRequest)
    assert request.message == "Approve?"
    assert result.get_outputs() == ["Hello - answer yes"]


async def test_function_tool_approval_resumes_from_file_checkpoint(tmp_path: Path) -> None:
    """The approved call runs after a restart, with the arguments the reviewer saw."""
    storage = _RecordingStorage(tmp_path)
    recipients: list[str] = []

    def send_report(recipient: str) -> str:
        recipients.append(recipient)
        return f"sent to {recipient}"

    definition = {
        "name": "function-approval",
        "actions": [
            {
                "kind": "InvokeFunctionTool",
                "id": "send",
                "functionName": "send_report",
                "arguments": {"recipient": "ops"},
                "requireApproval": True,
            }
        ],
    }

    request, result = await _resume_from_disk(
        storage,
        lambda: (
            WorkflowFactory(checkpoint_storage=storage)
            .register_tool("send_report", send_report)
            .create_workflow_from_definition(definition)
        ),
        ToolApprovalResponse(approved=True),
    )

    assert isinstance(request, ToolApprovalRequest)
    assert request.arguments == {"recipient": "ops"}
    assert recipients == ["ops"]
    assert result.get_outputs() == ["sent to ops"]


async def test_mcp_tool_approval_resumes_from_file_checkpoint(tmp_path: Path) -> None:
    """The approved MCP call runs after a restart, with the operation the reviewer saw."""
    storage = _RecordingStorage(tmp_path)
    invocations: list[MCPToolInvocation] = []

    class Handler:
        async def invoke_tool(self, invocation: MCPToolInvocation) -> MCPToolResult:
            invocations.append(invocation)
            return MCPToolResult(outputs=[Content.from_text("2 results")])

    definition = {
        "name": "mcp-approval",
        "actions": [
            {
                "kind": "InvokeMcpTool",
                "id": "search",
                "serverUrl": "https://example.com/mcp",
                "toolName": "search",
                "arguments": {"query": "agents"},
                "requireApproval": True,
            }
        ],
    }

    request, result = await _resume_from_disk(
        storage,
        lambda: WorkflowFactory(checkpoint_storage=storage, mcp_tool_handler=Handler()).create_workflow_from_definition(
            definition
        ),
        ToolApprovalResponse(approved=True),
    )

    assert isinstance(request, MCPToolApprovalRequest)
    assert request.server_url == "https://example.com/mcp"
    [invocation] = invocations
    assert (invocation.tool_name, invocation.arguments) == ("search", {"query": "agents"})
    assert result.get_outputs() == ["2 results"]


async def test_agent_external_loop_resumes_from_file_checkpoint(tmp_path: Path) -> None:
    """The loop continues after a restart; without its ``ExternalLoopState`` the agent is not called again."""
    storage = _RecordingStorage(tmp_path)

    def reply(messages: list[Message], **_: Any) -> AgentResponse:
        return AgentResponse(messages=[Message(role="assistant", contents=[f"You said: {messages[-1].text}"])])

    agent = MagicMock(run=AsyncMock(side_effect=reply))
    definition = {
        "name": "agent-loop",
        "actions": [
            {
                "kind": "InvokeAzureAgent",
                "id": "plan",
                "agent": "planner",
                "input": {"messages": "Plan a trip", "externalLoop": {"when": "true", "maxIterations": 1}},
            }
        ],
    }

    request, result = await _resume_from_disk(
        storage,
        lambda: WorkflowFactory(checkpoint_storage=storage, agents={"planner": agent}).create_workflow_from_definition(
            definition
        ),
        AgentExternalInputResponse(user_input="Seattle"),
    )

    assert isinstance(request, AgentExternalInputRequest)
    assert request.agent_response == "You said: Plan a trip"
    assert [message.text for message in request.messages] == ["You said: Plan a trip"]
    assert agent.run.await_count == 2
    assert result.get_outputs() == ["You said: Seattle"]
