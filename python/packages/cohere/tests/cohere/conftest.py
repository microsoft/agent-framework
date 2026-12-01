# Copyright (c) Microsoft. All rights reserved.

import json
import threading
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from cohere import AsyncClientV2


@pytest.fixture(autouse=True)
def clear_cohere_env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's real Cohere settings out of the unit tests."""
    if request.node.get_closest_marker("integration"):
        return
    for name in (
        "COHERE_API_KEY",
        "COHERE_EMBEDDING_MODEL",
        "COHERE_BASE_URL",
        "COHERE_FOUNDRY_API_KEY",
        "COHERE_FOUNDRY_RESOURCE",
        "COHERE_FOUNDRY_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def embed_requests() -> list[httpx.Request]:
    """Requests captured by the mocked Cohere transport."""
    return []


@pytest.fixture
def cohere_transport(embed_requests: list[httpx.Request]) -> Callable[..., httpx.MockTransport]:
    """Create a transport that records requests and returns one vector per input."""

    def factory(
        *, status_code: int = 200, vectors: list[list[float]] | None = None, error_message: str = "failed"
    ) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            embed_requests.append(request)
            if status_code != 200:
                return httpx.Response(status_code, json={"message": error_message})
            body = json.loads(request.content)
            result = vectors if vectors is not None else [[0.1 * (i + 1), 0.2] for i in range(len(body["inputs"]))]
            payload: dict[str, Any] = {
                "id": "embed-1",
                "response_type": "embeddings_by_type",
                "embeddings": {"float": result},
                "meta": {"billed_units": {"input_tokens": 3, "image_tokens": 5, "images": 1}},
            }
            return httpx.Response(200, json=payload)

        return httpx.MockTransport(handler)

    return factory


@pytest.fixture
def recording_token_provider() -> tuple[Callable[[], str], list[int]]:
    """Provide a synchronous token provider and its invocation threads."""
    threads: list[int] = []

    def provider() -> str:
        threads.append(threading.get_ident())
        return "entra-token"

    return provider, threads


@pytest.fixture
def blocking_token_provider() -> tuple[Callable[[], str], threading.Event, threading.Event, threading.Event]:
    """Provide a token provider whose first call waits until released."""
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()

    def provider() -> str:
        if not first_started.is_set():
            first_started.set()
            if not release_first.wait(timeout=5):
                raise TimeoutError("Timed out waiting to release the token provider.")
        else:
            second_started.set()
        return "entra-token"

    return provider, first_started, release_first, second_started


@pytest.fixture
def cohere_sdk_client(cohere_transport: Callable[..., httpx.MockTransport]) -> Callable[..., AsyncClientV2]:
    """Create a Cohere SDK client backed by the mocked transport."""

    def factory(**kwargs: Any) -> AsyncClientV2:
        return AsyncClientV2(
            api_key="test-key",
            base_url="https://cohere.test",
            max_retries=0,
            httpx_client=httpx.AsyncClient(transport=cohere_transport(**kwargs)),
        )

    return factory
