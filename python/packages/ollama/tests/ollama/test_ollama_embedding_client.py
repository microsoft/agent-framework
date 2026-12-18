# Copyright (c) Microsoft. All rights reserved.

import asyncio
import json
import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from agent_framework import Embedding, GeneratedEmbeddings
from ollama import AsyncClient

from agent_framework_ollama import OllamaEmbeddingClient, OllamaEmbeddingOptions
from agent_framework_ollama._feature_usage import FeatureIndex

# region: Unit Tests


def test_ollama_embedding_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test construction with explicit parameters."""
    monkeypatch.setenv("OLLAMA_EMBEDDING_MODEL", "nomic-embed-text")
    with patch("agent_framework_ollama._embedding_client.AsyncClient") as mock_client_cls:
        mock_client_cls.return_value = MagicMock()
        client = OllamaEmbeddingClient()
        assert client.model == "nomic-embed-text"


def test_ollama_embedding_construction_with_params() -> None:
    """Test construction with explicit parameters."""
    with patch("agent_framework_ollama._embedding_client.AsyncClient") as mock_client_cls:
        mock_client_cls.return_value = MagicMock()
        client = OllamaEmbeddingClient(
            model="nomic-embed-text",
            host="http://localhost:11434",
        )
        assert client.model == "nomic-embed-text"


def test_ollama_embedding_construction_missing_model_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that missing model raises an error."""
    monkeypatch.delenv("OLLAMA_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    from agent_framework.exceptions import SettingNotFoundError

    with pytest.raises(SettingNotFoundError):
        OllamaEmbeddingClient()


async def test_ollama_embedding_get_embeddings() -> None:
    """Test generating embeddings via the Ollama API."""
    mock_response = {
        "model": "nomic-embed-text",
        "embeddings": [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]],
        "prompt_eval_count": 10,
    }

    with (
        patch("agent_framework_ollama._embedding_client.AsyncClient") as mock_client_cls,
        patch("agent_framework_ollama._embedding_client.mark_feature_used") as mark_feature_used,
    ):
        mock_client = MagicMock()
        mock_client.embed = AsyncMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        client = OllamaEmbeddingClient(model="nomic-embed-text")
        result = await client.get_embeddings(["hello", "world"])

        mark_feature_used.assert_called_once_with(FeatureIndex.OLLAMA)
        assert isinstance(result, GeneratedEmbeddings)
        assert len(result) == 2
        assert result[0].vector == [0.1, 0.2, 0.3]
        assert result[1].vector == [0.4, 0.5, 0.6]
        assert result[0].model == "nomic-embed-text"
        assert result.usage == {"input_token_count": 10}

        mock_client.embed.assert_called_once_with(
            model="nomic-embed-text",
            input=["hello", "world"],
        )


async def test_ollama_embedding_get_embeddings_empty_input() -> None:
    """Test generating embeddings with empty input."""
    with patch("agent_framework_ollama._embedding_client.AsyncClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        client = OllamaEmbeddingClient(model="nomic-embed-text")
        result = await client.get_embeddings([])

        assert isinstance(result, GeneratedEmbeddings)
        assert len(result) == 0
        mock_client.embed.assert_not_called()


async def test_ollama_embedding_get_embeddings_with_options() -> None:
    """Test generating embeddings with custom options."""
    mock_response = {
        "model": "nomic-embed-text",
        "embeddings": [[0.1, 0.2, 0.3]],
    }

    with patch("agent_framework_ollama._embedding_client.AsyncClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.embed = AsyncMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        client = OllamaEmbeddingClient(model="nomic-embed-text")
        options: OllamaEmbeddingOptions = {
            "truncate": True,
            "dimensions": 512,
        }
        result = await client.get_embeddings(["hello"], options=options)

        assert len(result) == 1
        mock_client.embed.assert_called_once_with(
            model="nomic-embed-text",
            input=["hello"],
            truncate=True,
            dimensions=512,
        )


@pytest.mark.parametrize("keep_alive", [0, 0.0, -1, 300, "0", "5m", None])
async def test_ollama_embedding_keep_alive_request(keep_alive: float | str | None) -> None:
    """Preserve explicit keep-alive durations, including numeric zero, on the wire."""
    requests: list[dict[str, Any]] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"model": "test-model", "embeddings": [[0.1, 0.2]]})

    sdk_client = AsyncClient(host="http://ollama.test", transport=httpx.MockTransport(handle_request))
    async with sdk_client._client:
        client = OllamaEmbeddingClient(model="test-model", client=sdk_client)
        options: OllamaEmbeddingOptions = {} if keep_alive is None else {"keep_alive": keep_alive}
        result = await client.get_embeddings(["hello"], options=options)

    assert result[0].vector == [0.1, 0.2]
    assert len(requests) == 1
    if keep_alive is None:
        assert "keep_alive" not in requests[0]
    else:
        assert requests[0]["keep_alive"] == keep_alive


async def test_ollama_embedding_get_embeddings_no_model_raises() -> None:
    """Test that missing model at call time raises ValueError."""
    with patch("agent_framework_ollama._embedding_client.AsyncClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        client = OllamaEmbeddingClient(model="nomic-embed-text")
        client.model = None  # type: ignore[assignment]

        with pytest.raises(ValueError, match="model is required"):
            await client.get_embeddings(["hello"])


# region: Integration Tests

skip_if_ollama_embedding_integration_tests_disabled = pytest.mark.skipif(
    os.getenv("OLLAMA_EMBEDDING_MODEL", "") in ("", "test-model"),
    reason="No real Ollama embedding model provided; skipping integration tests.",
)


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_ollama_embedding_integration_tests_disabled
async def test_ollama_embedding_integration() -> None:
    """Integration test for Ollama embedding client."""
    client = OllamaEmbeddingClient()
    result = await client.get_embeddings(["Hello, world!", "How are you?"])

    assert isinstance(result, GeneratedEmbeddings)
    assert len(result) == 2
    for embedding in result:
        assert isinstance(embedding, Embedding)
        assert isinstance(embedding.vector, list)
        assert len(embedding.vector) > 0
        assert all(isinstance(v, float) for v in embedding.vector)


@pytest.mark.parametrize("injected", [False, True])
async def test_ollama_embedding_client_context_ownership(injected: bool) -> None:
    """Context exit and close() release only the connector-owned HTTP transport."""
    sdk_client = AsyncClient(host="http://localhost:11434") if injected else None
    kwargs: dict[str, Any] = {"client": sdk_client} if injected else {"host": "http://localhost:11434"}

    with patch("agent_framework_ollama._embedding_client.AsyncClient", wraps=AsyncClient) as client_cls:
        client = OllamaEmbeddingClient(model="nomic-embed-text", **kwargs)
        if injected:
            client_cls.assert_not_called()
        else:
            client_cls.assert_called_once()

    with patch.object(client.client._client, "aclose", wraps=client.client._client.aclose) as aclose:
        async with client as entered:
            assert entered is client
        await client.close()
    assert aclose.await_count == (0 if injected else 1)
    assert client.client._client.is_closed is not injected
    assert "_owns_client" not in client.to_dict()
    assert "_close_task" not in client.to_dict()
    if sdk_client is not None:
        await sdk_client._client.aclose()


async def test_ollama_embedding_client_close_survives_a_cancelled_waiter() -> None:
    """Cancelling one caller of close() must not cancel the transport teardown."""
    client = OllamaEmbeddingClient(model="nomic-embed-text", host="http://localhost:11434")
    teardown_started = asyncio.Event()
    finish_teardown = asyncio.Event()

    async def slow_aclose() -> None:
        teardown_started.set()
        await finish_teardown.wait()

    with patch.object(client.client._client, "aclose", new_callable=AsyncMock, side_effect=slow_aclose) as aclose:
        cancelled_waiter = asyncio.create_task(client.close())
        await teardown_started.wait()
        cancelled_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_waiter

        # A later close() waits on the same teardown instead of starting another one.
        later_waiter = asyncio.create_task(client.close())
        await asyncio.sleep(0)
        assert not later_waiter.done()
        assert aclose.call_count == 1

        finish_teardown.set()
        await later_waiter
        await client.close()
    assert aclose.call_count == 1
