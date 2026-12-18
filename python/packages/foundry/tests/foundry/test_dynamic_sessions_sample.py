# Copyright (c) Microsoft. All rights reserved.

"""Run the Container Apps Dynamic Sessions sample without Azure credentials or a model.

The test lives with the Foundry package because the pull request unit-test job collects only package tests.
"""

import importlib.util
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from agent_framework import (
    BaseChatClient,
    ChatMiddlewareLayer,
    ChatResponse,
    Content,
    FunctionInvocationLayer,
    Message,
)

SAMPLE_PATH = Path(__file__).parents[4] / "samples" / "02-agents" / "tools" / "container_apps_dynamic_sessions.py"
POOL_PATH = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/sessionPools/pool"
POOL_ENDPOINT = f"https://eastus.dynamicsessions.io{POOL_PATH}"
EXECUTION_RESULT = {"stdout": "63", "stderr": "", "executionResult": None}


class _Token:
    token = "secret-token"


class _Credential:
    def __init__(self) -> None:
        self.scopes: list[str] = []

    async def __aenter__(self) -> "_Credential":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get_token(self, *scopes: str) -> _Token:
        self.scopes.extend(scopes)
        return _Token()


class _ToolCallingClient(FunctionInvocationLayer[Any], ChatMiddlewareLayer[Any], BaseChatClient[Any]):
    """Request one tool call, then record the messages the model receives next."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[list[Message]] = []

    def _inner_get_response(self, *, messages: Sequence[Message], **kwargs: Any) -> Awaitable[ChatResponse]:  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
        async def _respond() -> ChatResponse:
            self.requests.append(list(messages))
            if len(self.requests) == 1:
                call = Content.from_function_call("call-1", "execute_python", arguments={"code": "print(63)"})
                return ChatResponse(messages=Message("assistant", [call]))
            return ChatResponse(messages=Message("assistant", ["done"]))

        return _respond()


@pytest.fixture
def sample(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    # Keep a developer's .env file out of the test process.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://account.services.ai.azure.com/api/projects/project")
    monkeypatch.setenv("FOUNDRY_MODEL", "model")
    monkeypatch.setenv("POOL_MANAGEMENT_ENDPOINT", POOL_ENDPOINT)
    spec = importlib.util.spec_from_file_location("container_apps_dynamic_sessions_sample", SAMPLE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _run_sample(
    sample: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[str, httpx.Request, _Credential]:
    """Run the sample and return the tool result sent to the model, the pool request, and the credential."""
    client = _ToolCallingClient()
    credential = _Credential()
    requests: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_record))
    monkeypatch.setattr(sample, "AzureCliCredential", lambda: credential)
    monkeypatch.setattr(sample, "FoundryChatClient", lambda **kwargs: client)
    monkeypatch.setattr(sample.httpx, "AsyncClient", lambda **kwargs: http_client)
    await sample.main()

    results = [
        content for message in client.requests[1] for content in message.contents if content.type == "function_result"
    ]
    assert len(results) == 1
    assert len(requests) == 1
    return str(results[0].result), requests[0], credential


def _assert_no_session_metadata(result: str, request: httpx.Request) -> None:
    assert request.url.params["identifier"] not in result
    assert "dynamicsessions.io" not in result
    assert "secret-token" not in result


async def test_success_returns_only_status_and_result(sample: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def _succeed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "identifier": request.url.params["identifier"],
                "id": "private-operation-id",
                "status": "Succeeded",
                "result": EXECUTION_RESULT,
            },
        )

    result, request, credential = await _run_sample(sample, monkeypatch, _succeed)

    assert "Succeeded" in result
    assert "63" in result
    assert "private-operation-id" not in result
    _assert_no_session_metadata(result, request)
    assert request.url.host == "eastus.dynamicsessions.io"
    assert request.headers["Authorization"] == "Bearer secret-token"
    assert credential.scopes == ["https://dynamicsessions.io/.default"]


@pytest.mark.parametrize("status_code", [403, 429])
async def test_http_error_status_reaches_the_model(
    sample: ModuleType, monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    result, request, _ = await _run_sample(sample, monkeypatch, lambda _: httpx.Response(status_code))

    assert f"HTTP {status_code}" in result
    _assert_no_session_metadata(result, request)


async def test_transport_error_is_sanitized(sample: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Cannot connect to {request.url}", request=request)

    result, request, _ = await _run_sample(sample, monkeypatch, _fail)

    assert "could not be reached" in result
    _assert_no_session_metadata(result, request)


@pytest.mark.parametrize(
    "endpoint",
    [
        f"http://eastus.dynamicsessions.io{POOL_PATH}",
        f"https://example.com{POOL_PATH}",
        f"https://dynamicsessions.io{POOL_PATH}",
        f"https://eastus.dynamicsessions.io.example.com{POOL_PATH}",
        f"https://eastusdynamicsessions.io{POOL_PATH}",
        f"https://example.com\\.dynamicsessions.io{POOL_PATH}",
        f"https://example.com/.dynamicsessions.io{POOL_PATH}",
        f"https://eastus.dynamicsessions.io@example.com{POOL_PATH}",
        f"https://user:password@eastus.dynamicsessions.io{POOL_PATH}",
        f"https://eastus.dynamicsessions.io:8443{POOL_PATH}",
        f"{POOL_ENDPOINT}?identifier=other",
        f"{POOL_ENDPOINT}#fragment",
        "https://eastus.dynamicsessions.io",
    ],
)
async def test_untrusted_endpoint_is_rejected_before_credentials_are_created(
    sample: ModuleType, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    monkeypatch.setenv("POOL_MANAGEMENT_ENDPOINT", endpoint)
    monkeypatch.setattr(sample, "AzureCliCredential", lambda: pytest.fail("A credential was created."))

    with pytest.raises(ValueError, match="POOL_MANAGEMENT_ENDPOINT"):
        await sample.main()
