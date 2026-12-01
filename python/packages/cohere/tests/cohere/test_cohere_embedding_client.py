# Copyright (c) Microsoft. All rights reserved.

import asyncio
import json
import threading
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from agent_framework import Content
from agent_framework.exceptions import (
    IntegrationException,
    IntegrationInvalidAuthException,
    IntegrationInvalidRequestException,
    IntegrationInvalidResponseException,
)
from cohere import AsyncClientV2

from agent_framework_cohere import (
    CohereEmbeddingClient,
    CohereFoundryEmbeddingClient,
    RawCohereEmbeddingClient,
    RawCohereFoundryEmbeddingClient,
)
from agent_framework_cohere._embedding_client import (  # pyright: ignore[reportPrivateUsage]
    COHERE_API_BASE_URL,
    _create_http_client,  # pyright: ignore[reportPrivateUsage]
)
from agent_framework_cohere._feature_usage import FeatureIndex  # pyright: ignore[reportPrivateUsage]

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake"


def _body(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


# region construction


def test_requires_model() -> None:
    with pytest.raises(Exception, match="embedding_model"):
        RawCohereEmbeddingClient(api_key="k")


def test_requires_api_key_without_client() -> None:
    with pytest.raises(Exception, match="api_key"):
        RawCohereEmbeddingClient(model="embed-v4.0")


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COHERE_API_KEY", "env-key")
    monkeypatch.setenv("COHERE_EMBEDDING_MODEL", "embed-v4.0")
    monkeypatch.setenv("COHERE_BASE_URL", "https://custom.cohere.test")

    client = CohereEmbeddingClient()

    assert client.model == "embed-v4.0"
    assert client.service_url() == "https://custom.cohere.test"
    assert client.client._client_wrapper.get_headers()["Authorization"] == "Bearer env-key"


def test_default_base_url_and_provider_name() -> None:
    client = CohereEmbeddingClient(model="embed-v4.0", api_key="k")

    assert client.service_url() == COHERE_API_BASE_URL
    assert CohereEmbeddingClient.OTEL_PROVIDER_NAME == "cohere"


async def test_injected_client_is_not_closed(cohere_sdk_client: Callable[..., AsyncClientV2]) -> None:
    sdk_client = cohere_sdk_client()

    async with RawCohereEmbeddingClient(model="embed-v4.0", client=sdk_client) as client:
        assert client.service_url() == "https://cohere.test"

    assert not sdk_client._client_wrapper.httpx_client.httpx_client.is_closed


async def test_owned_client_is_closed() -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", api_key="k")
    http_client = client.client._client_wrapper.httpx_client.httpx_client

    await client.close()

    assert http_client.is_closed


@pytest.mark.parametrize(
    ("telemetry_enabled", "expected"),
    [(True, "agent-framework-python/1 cohere/7.3.2"), (False, "cohere/7.3.2")],
)
async def test_user_agent_hook_respects_telemetry_opt_out(telemetry_enabled: bool, expected: str) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200)

    http_client = _create_http_client()
    http_client._transport = httpx.MockTransport(handler)
    with (
        patch("agent_framework_cohere._embedding_client.IS_TELEMETRY_ENABLED", telemetry_enabled),
        patch("agent_framework_cohere._embedding_client.get_user_agent", return_value="agent-framework-python/1"),
    ):
        await http_client.get("https://cohere.test", headers={"User-Agent": "cohere/7.3.2"})
    await http_client.aclose()

    assert seen == [expected]


# region get_embeddings


async def test_text_image_and_combined_inputs(
    cohere_sdk_client: Callable[..., AsyncClientV2], embed_requests: list[httpx.Request]
) -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", client=cohere_sdk_client())
    image = Content.from_data(data=PNG_BYTES, media_type="image/png")

    with patch("agent_framework_cohere._embedding_client.mark_feature_used") as mark_feature_used:
        result = await client.get_embeddings([
            "plain text",
            Content.from_text("text content"),
            image,
            ["caption", image],
        ])

    mark_feature_used.assert_called_once_with(FeatureIndex.COHERE)
    assert len(result) == 4
    assert result[0].vector == pytest.approx([0.1, 0.2])
    assert result[0].dimensions == 2
    assert result[0].model == "embed-v4.0"
    assert result.usage == {"input_token_count": 8}

    body = _body(embed_requests[0])
    assert embed_requests[0].url.path == "/v2/embed"
    assert body["model"] == "embed-v4.0"
    assert body["input_type"] == "search_document"
    assert body["embedding_types"] == ["float"]
    assert [item["content"] for item in body["inputs"]] == [
        [{"type": "text", "text": "plain text"}],
        [{"type": "text", "text": "text content"}],
        [{"type": "image_url", "image_url": {"url": image.uri}}],
        [{"type": "text", "text": "caption"}, {"type": "image_url", "image_url": {"url": image.uri}}],
    ]
    assert image.uri is not None and image.uri.startswith("data:image/png;base64,")


async def test_large_input_is_split_into_batches(
    cohere_sdk_client: Callable[..., AsyncClientV2], embed_requests: list[httpx.Request]
) -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", client=cohere_sdk_client())

    result = await client.get_embeddings([f"text {index}" for index in range(97)])

    assert [len(_body(request)["inputs"]) for request in embed_requests] == [96, 1]
    assert len(result) == 97
    assert result[96].vector == pytest.approx([0.1, 0.2])
    assert result.usage == {"input_token_count": 16}


async def test_older_model_image_limit_is_reported_by_service(
    cohere_sdk_client: Callable[..., AsyncClientV2], embed_requests: list[httpx.Request]
) -> None:
    client = RawCohereEmbeddingClient(
        model="custom-deployment",
        client=cohere_sdk_client(status_code=400, error_message="total number of images must be at most 1"),
    )
    image = Content.from_data(data=PNG_BYTES, media_type="image/png")

    with pytest.raises(IntegrationInvalidRequestException, match="total number of images must be at most 1"):
        await client.get_embeddings([image, image], options={"input_type": "image"})

    assert len(embed_requests) == 1
    body = _body(embed_requests[0])
    assert body["input_type"] == "image"
    assert len(body["inputs"]) == 2


async def test_remote_image_url_raises(
    cohere_sdk_client: Callable[..., AsyncClientV2], embed_requests: list[httpx.Request]
) -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", client=cohere_sdk_client())

    with pytest.raises(ValueError, match="base64 data URI"):
        await client.get_embeddings([Content.from_uri(uri="https://example.com/cat.jpg", media_type="image/jpeg")])

    assert embed_requests == []


async def test_options_are_mapped(
    cohere_sdk_client: Callable[..., AsyncClientV2], embed_requests: list[httpx.Request]
) -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", client=cohere_sdk_client())

    await client.get_embeddings(
        ["query"],
        options={
            "model": "embed-other",
            "input_type": "search_query",
            "dimensions": 256,
            "truncate": "END",
            "max_tokens": 128,
        },
    )

    body = _body(embed_requests[0])
    assert body["model"] == "embed-other"
    assert body["input_type"] == "search_query"
    assert body["output_dimension"] == 256
    assert body["truncate"] == "END"
    assert body["max_tokens"] == 128


async def test_empty_values_skip_request(
    cohere_sdk_client: Callable[..., AsyncClientV2], embed_requests: list[httpx.Request]
) -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", client=cohere_sdk_client())

    result = await client.get_embeddings([])

    assert len(result) == 0
    assert embed_requests == []


@pytest.mark.parametrize(
    "value",
    [
        Content.from_data(data=b"%PDF", media_type="application/pdf"),
        Content.from_uri(uri="https://example.com/doc.pdf", media_type="application/pdf"),
        [],
        42,
    ],
)
async def test_unsupported_inputs_raise_before_request(
    value: Any, cohere_sdk_client: Callable[..., AsyncClientV2], embed_requests: list[httpx.Request]
) -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", client=cohere_sdk_client())

    with pytest.raises(ValueError, match="index 0"):
        await client.get_embeddings([value])

    assert embed_requests == []


async def test_count_mismatch_raises(cohere_sdk_client: Callable[..., AsyncClientV2]) -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", client=cohere_sdk_client(vectors=[[0.1]]))

    with pytest.raises(IntegrationInvalidResponseException, match="1 float embeddings for 2 inputs"):
        await client.get_embeddings(["a", "b"])


@pytest.mark.parametrize(
    ("status_code", "exception_type"),
    [
        (401, IntegrationInvalidAuthException),
        (403, IntegrationInvalidAuthException),
        (400, IntegrationInvalidRequestException),
        (500, IntegrationException),
    ],
)
async def test_api_errors_are_mapped(
    status_code: int, exception_type: type[Exception], cohere_sdk_client: Callable[..., AsyncClientV2]
) -> None:
    client = RawCohereEmbeddingClient(model="embed-v4.0", client=cohere_sdk_client(status_code=status_code))

    with pytest.raises(exception_type, match=f"status {status_code}") as exc_info:
        await client.get_embeddings(["a"])

    assert type(exc_info.value) is exception_type


# region Foundry


def test_foundry_resource_builds_base_url() -> None:
    client = CohereFoundryEmbeddingClient(model="embed-v-4-0", resource="my-resource", api_key="foundry-key")

    assert client.service_url() == "https://my-resource.services.ai.azure.com/providers/cohere"
    assert client.client._client_wrapper.get_headers()["Authorization"] == "Bearer foundry-key"
    assert client._owns_client
    assert CohereFoundryEmbeddingClient.OTEL_PROVIDER_NAME == "azure.ai.foundry"


def test_foundry_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COHERE_EMBEDDING_MODEL", "embed-v-4-0")
    monkeypatch.setenv("COHERE_FOUNDRY_RESOURCE", "ignored")
    monkeypatch.setenv("COHERE_FOUNDRY_BASE_URL", "https://custom.services.ai.azure.com/providers/cohere")
    monkeypatch.setenv("COHERE_FOUNDRY_API_KEY", "env-key")

    client = RawCohereFoundryEmbeddingClient()

    assert client.model == "embed-v-4-0"
    assert client.service_url() == "https://custom.services.ai.azure.com/providers/cohere"


async def test_foundry_sync_token_provider_runs_off_event_loop_and_takes_precedence(
    recording_token_provider: tuple[Callable[[], str], list[int]],
    cohere_transport: Callable[..., httpx.MockTransport],
    embed_requests: list[httpx.Request],
) -> None:
    token_provider, threads = recording_token_provider
    event_loop_thread = threading.get_ident()

    async with RawCohereFoundryEmbeddingClient(
        model="embed-v-4-0", resource="r", api_key="unused", azure_ad_token_provider=token_provider
    ) as client:
        client.client._client_wrapper.httpx_client.httpx_client._transport = cohere_transport()
        await client.get_embeddings(["hello"])

    assert embed_requests[0].headers["Authorization"] == "Bearer entra-token"
    assert len(threads) == 1 and threads[0] != event_loop_thread


async def test_cancelled_request_does_not_overlap_sync_token_provider_calls(
    blocking_token_provider: tuple[Callable[[], str], threading.Event, threading.Event, threading.Event],
    cohere_transport: Callable[..., httpx.MockTransport],
) -> None:
    token_provider, first_started, release_first, second_started = blocking_token_provider

    async with RawCohereFoundryEmbeddingClient(
        model="embed-v-4-0", resource="r", azure_ad_token_provider=token_provider
    ) as client:
        client.client._client_wrapper.httpx_client.httpx_client._transport = cohere_transport()
        first_request = asyncio.create_task(client.get_embeddings(["first"]))
        second_request: asyncio.Task[Any] | None = None
        try:
            assert await asyncio.to_thread(first_started.wait, 5)
            first_request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first_request

            second_request = asyncio.create_task(client.get_embeddings(["second"]))
            assert not await asyncio.to_thread(second_started.wait, 0.2)
        finally:
            release_first.set()
            if not first_request.done():
                await asyncio.wait_for(first_request, 5)
            if second_request is not None:
                await asyncio.wait_for(second_request, 5)

    assert second_started.is_set()


async def test_cancelled_queued_request_does_not_call_sync_token_provider(
    blocking_token_provider: tuple[Callable[[], str], threading.Event, threading.Event, threading.Event],
    cohere_transport: Callable[..., httpx.MockTransport],
) -> None:
    token_provider, first_started, release_first, second_started = blocking_token_provider

    async with RawCohereFoundryEmbeddingClient(
        model="embed-v-4-0", resource="r", azure_ad_token_provider=token_provider
    ) as client:
        client.client._client_wrapper.httpx_client.httpx_client._transport = cohere_transport()
        first_request = asyncio.create_task(client.get_embeddings(["first"]))
        second_request: asyncio.Task[Any] | None = None
        try:
            assert await asyncio.to_thread(first_started.wait, 5)
            second_request = asyncio.create_task(client.get_embeddings(["second"]))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(second_request), 0.2)
            second_request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second_request
        finally:
            release_first.set()
            await asyncio.wait_for(first_request, 5)
            if second_request is not None and not second_request.done():
                second_request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await second_request

        assert not await asyncio.to_thread(second_started.wait, 0.2)


async def test_foundry_async_token_provider(
    cohere_transport: Callable[..., httpx.MockTransport], embed_requests: list[httpx.Request]
) -> None:
    token_provider = AsyncMock(return_value="entra-token")

    async with RawCohereFoundryEmbeddingClient(
        model="embed-v-4-0", resource="r", azure_ad_token_provider=token_provider
    ) as client:
        client.client._client_wrapper.httpx_client.httpx_client._transport = cohere_transport()
        await client.get_embeddings(["hello"])

    token_provider.assert_awaited_once()
    assert embed_requests[0].headers["Authorization"] == "Bearer entra-token"


async def test_foundry_token_provider_failure_does_not_send_request(
    cohere_transport: Callable[..., httpx.MockTransport], embed_requests: list[httpx.Request]
) -> None:
    token_provider = AsyncMock(side_effect=RuntimeError("token acquisition failed"))

    async with RawCohereFoundryEmbeddingClient(
        model="embed-v-4-0", resource="r", azure_ad_token_provider=token_provider
    ) as client:
        client.client._client_wrapper.httpx_client.httpx_client._transport = cohere_transport()
        with pytest.raises(IntegrationException, match="token acquisition failed"):
            await client.get_embeddings(["hello"])

    assert embed_requests == []


async def test_foundry_token_provider_rejects_http(
    cohere_transport: Callable[..., httpx.MockTransport], embed_requests: list[httpx.Request]
) -> None:
    token_provider = AsyncMock(return_value="entra-token")

    async with RawCohereFoundryEmbeddingClient(
        model="embed-v-4-0", base_url="http://example.test", azure_ad_token_provider=token_provider
    ) as client:
        client.client._client_wrapper.httpx_client.httpx_client._transport = cohere_transport()
        with pytest.raises(IntegrationException, match="requires an HTTPS endpoint"):
            await client.get_embeddings(["hello"])

    token_provider.assert_not_awaited()
    assert embed_requests == []


async def test_foundry_token_is_not_sent_on_cross_origin_redirect() -> None:
    token_provider = AsyncMock(return_value="entra-token")
    handler = MagicMock(
        side_effect=[
            httpx.Response(307, headers={"Location": "https://other.example/v2/embed"}),
            httpx.Response(
                200,
                json={"id": "embed-1", "response_type": "embeddings_by_type", "embeddings": {"float": [[0.1]]}},
            ),
        ]
    )

    async with RawCohereFoundryEmbeddingClient(
        model="embed-v-4-0", resource="r", azure_ad_token_provider=token_provider
    ) as client:
        client.client._client_wrapper.httpx_client.httpx_client._transport = httpx.MockTransport(handler)
        await client.get_embeddings(["hello"])

    first_request = handler.call_args_list[0].args[0]
    redirected_request = handler.call_args_list[1].args[0]
    assert first_request.headers["Authorization"] == "Bearer entra-token"
    assert "Authorization" not in redirected_request.headers
    token_provider.assert_awaited_once()


def test_foundry_requires_endpoint() -> None:
    with pytest.raises(ValueError, match="resource"):
        RawCohereFoundryEmbeddingClient(model="embed-v-4-0", api_key="k")


def test_foundry_requires_credential() -> None:
    with pytest.raises(ValueError, match="azure_ad_token_provider"):
        RawCohereFoundryEmbeddingClient(model="embed-v-4-0", resource="r")


async def test_foundry_injected_client(
    cohere_sdk_client: Callable[..., AsyncClientV2], embed_requests: list[httpx.Request]
) -> None:
    sdk_client = cohere_sdk_client()

    async with RawCohereFoundryEmbeddingClient(model="embed-v-4-0", client=sdk_client) as client:
        result = await client.get_embeddings([Content.from_data(data=PNG_BYTES, media_type="image/png")])

    assert len(result) == 1
    assert _body(embed_requests[0])["model"] == "embed-v-4-0"
    assert not client._owns_client
    assert not sdk_client._client_wrapper.httpx_client.httpx_client.is_closed
