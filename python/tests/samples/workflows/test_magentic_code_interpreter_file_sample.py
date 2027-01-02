# Copyright (c) Microsoft. All rights reserved.

"""Tests for the file handoff in the Magentic Code Interpreter file sample.

The sample's `main()` runs with the real FoundryChatClient, agents, and Magentic workflow. Only the
HTTP transport is fake, so the assertions check the requests that the service would receive.
"""

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from agent_framework import ResponseStream
from agent_framework.exceptions import ChatClientException
from agent_framework.foundry import FoundryChatClient
from openai import AsyncOpenAI

_SAMPLE_PATH = (
    Path(__file__).parents[3] / "samples" / "03-workflows" / "orchestrations" / "magentic_with_code_interpreter_file.py"
)
_FILE_ID = "file-uploaded-1"


def _load_sample_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("magentic_with_code_interpreter_file", _SAMPLE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sample_module = _load_sample_module()


class _FakeService:
    """Scripted Files and Responses endpoints: producer, analyst twice, then done."""

    def __init__(self, *, fail_analyst: bool = False, fail_delete: bool = False) -> None:
        self.fail_analyst = fail_analyst
        self.fail_delete = fail_delete
        self.uploads: list[bytes] = []
        self.delete_requests: list[str] = []
        self.analyst_requests: list[dict[str, Any]] = []
        self.other_requests: list[dict[str, Any]] = []
        self._next_speakers = iter(["DataProducerAgent", "DataAnalystAgent", "DataAnalystAgent", None])

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/files") and request.method == "POST":
            self.uploads.append(request.content)
            return httpx.Response(
                200,
                json={
                    "id": _FILE_ID,
                    "object": "file",
                    "bytes": len(request.content),
                    "created_at": 1,
                    "filename": "sales.csv",
                    "purpose": "assistants",
                    "status": "processed",
                },
            )
        if "/files/" in path and request.method == "DELETE":
            file_id = path.rsplit("/", 1)[1]
            self.delete_requests.append(file_id)
            if self.fail_delete:
                return httpx.Response(403, json={"error": {"message": "delete denied"}})
            return httpx.Response(200, json={"id": file_id, "object": "file", "deleted": True})

        assert path.endswith("/responses"), f"Unexpected request: {request.method} {path}"
        assert not self.delete_requests, "The file was deleted while the workflow was still running."
        body = json.loads(request.content)
        text = json.dumps(body)
        if "Use the python tool to analyze" in text:
            self.analyst_requests.append(body)
            if self.fail_analyst:
                return httpx.Response(400, json={"error": {"message": "analyst failed"}})
            return self._respond(body, self._message("South has the highest revenue."))

        self.other_requests.append(body)
        if any(tool.get("name") == "generate_sales_data" for tool in body.get("tools") or []):
            if "function_call_output" in text:
                return self._respond(body, self._message("sales.csv is ready."))
            return self._respond(
                body,
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "generate_sales_data",
                    "arguments": "{}",
                    "status": "completed",
                },
            )
        if "is_request_satisfied" in text:
            speaker = next(self._next_speakers)
            answers = {
                "is_request_satisfied": speaker is None,
                "is_in_loop": False,
                "is_progress_being_made": True,
                "next_speaker": speaker or "DataAnalystAgent",
                "instruction_or_question": "Continue.",
            }
            ledger = {key: {"reason": "scripted", "answer": answer} for key, answer in answers.items()}
            return self._respond(body, self._message(json.dumps(ledger)))
        return self._respond(body, self._message("Scripted manager reply."))

    @staticmethod
    def _message(text: str) -> dict[str, Any]:
        return {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }

    @staticmethod
    def _respond(body: dict[str, Any], item: dict[str, Any]) -> httpx.Response:
        response = {
            "id": "resp_1",
            "object": "response",
            "created_at": 1,
            "status": "completed",
            "model": "test-model",
            "output": [item],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        }
        if not body.get("stream"):
            return httpx.Response(200, json=response)

        is_call = item["type"] == "function_call"
        started = {**item, "arguments": ""} if is_call else {**item, "content": []}
        delta: dict[str, Any] = (
            {"type": "response.function_call_arguments.delta", "delta": item["arguments"]}
            if is_call
            else {
                "type": "response.output_text.delta",
                "content_index": 0,
                "delta": item["content"][0]["text"],
                "logprobs": [],
            }
        )
        events: list[dict[str, Any]] = [
            {"type": "response.created", "response": {**response, "output": [], "status": "in_progress"}},
            {"type": "response.output_item.added", "output_index": 0, "item": started},
            {**delta, "output_index": 0, "item_id": item["id"]},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": response},
        ]
        stream = "".join(
            f"event: {event['type']}\ndata: {json.dumps({**event, 'sequence_number': number})}\n\n"
            for number, event in enumerate(events)
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=stream)


def _use_service(monkeypatch: pytest.MonkeyPatch, service: _FakeService) -> None:
    class FakeProjectClient:
        def get_openai_client(self, **kwargs: Any) -> AsyncOpenAI:
            return AsyncOpenAI(
                api_key="test",
                base_url="https://service.test/v1",
                max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(service.handle)),
            )

    def create_client(**kwargs: Any) -> FoundryChatClient:
        return FoundryChatClient(project_client=FakeProjectClient(), model="test-model")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]

    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://service.test/api/projects/test")
    monkeypatch.setenv("FOUNDRY_MODEL", "test-model")
    monkeypatch.setattr(sample_module, "FoundryChatClient", create_client)


def _assert_file_handoff(service: _FakeService) -> None:
    """Only the analyst's Code Interpreter gets the file ID, and no model request has CSV rows."""
    csv_content: bytes = sample_module.generate_sales_csv()
    assert len(service.uploads) == 1
    assert csv_content in service.uploads[0]

    for request in service.analyst_requests:
        assert request["tools"] == [{"type": "code_interpreter", "container": {"type": "auto", "file_ids": [_FILE_ID]}}]
    for request in service.other_requests:
        assert _FILE_ID not in json.dumps(request)

    rows = csv_content.decode().splitlines()[1:]
    for request in [*service.analyst_requests, *service.other_requests]:
        text = json.dumps(request)
        assert not [row for row in rows if row in text]


async def test_file_id_reaches_only_the_analyst_and_upload_is_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeService()
    _use_service(monkeypatch, service)

    await sample_module.main()

    assert len(service.analyst_requests) == 2  # The ID is attached again on a later invocation.
    _assert_file_handoff(service)
    assert service.delete_requests == [_FILE_ID]


async def test_upload_is_deleted_when_the_workflow_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeService(fail_analyst=True)
    _use_service(monkeypatch, service)

    with pytest.raises(ChatClientException, match="analyst failed"):
        await sample_module.main()

    assert len(service.analyst_requests) == 1
    _assert_file_handoff(service)
    assert service.delete_requests == [_FILE_ID]


async def test_failed_deletion_reports_the_file_id(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service = _FakeService(fail_delete=True)
    _use_service(monkeypatch, service)

    await sample_module.main()

    assert service.delete_requests == [_FILE_ID]
    assert f"Could not delete {_FILE_ID}; delete it manually" in capsys.readouterr().out


async def test_every_upload_is_deleted_before_results_are_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeService()
    _use_service(monkeypatch, service)
    files = sample_module.CodeInterpreterFiles(sample_module.FoundryChatClient())
    files._uploaded_file_ids = ["file-1", "file-2"]

    def broken_print(*args: Any, **kwargs: Any) -> None:
        raise BrokenPipeError

    monkeypatch.setattr(sample_module, "print", broken_print, raising=False)

    with pytest.raises(BrokenPipeError):
        await files.delete_uploads()

    assert sorted(service.delete_requests) == ["file-1", "file-2"]


async def test_workflow_stream_is_closed_before_uploads_are_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeService()
    _use_service(monkeypatch, service)
    order: list[str] = []
    close_stream = ResponseStream.close
    delete_uploads = sample_module.CodeInterpreterFiles.delete_uploads

    async def record_close(self: Any, exc: BaseException | None = None) -> None:
        await close_stream(self, exc)
        order.append("closed")

    async def record_delete(self: Any) -> None:
        order.append("deleting")
        await delete_uploads(self)

    def fail_on_agent_output(*args: Any, **kwargs: Any) -> None:
        if args and "DataProducerAgent" in str(args[0]):
            order.append("output failed")
            raise BrokenPipeError

    monkeypatch.setattr(ResponseStream, "close", record_close)
    monkeypatch.setattr(sample_module.CodeInterpreterFiles, "delete_uploads", record_delete)
    monkeypatch.setattr(sample_module, "print", fail_on_agent_output, raising=False)

    with pytest.raises(BrokenPipeError):
        await sample_module.main()

    assert "closed" in order[order.index("output failed") : order.index("deleting")]
    assert service.delete_requests == [_FILE_ID]
