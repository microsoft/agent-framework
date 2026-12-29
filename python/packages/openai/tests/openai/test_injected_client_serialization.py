# Copyright (c) Microsoft. All rights reserved.

from unittest.mock import patch

import pytest
from agent_framework import Message
from agent_framework.exceptions import ChatClientException
from agent_framework.openai import OpenAIChatClient, OpenAIChatCompletionClient, OpenAIEmbeddingClient
from openai import AsyncAzureOpenAI, AsyncOpenAI

OpenAIClientType = type[OpenAIChatClient] | type[OpenAIChatCompletionClient] | type[OpenAIEmbeddingClient]
OpenAIChatClientType = type[OpenAIChatClient] | type[OpenAIChatCompletionClient]

CLIENT_TYPES: tuple[OpenAIClientType, ...] = (
    OpenAIChatClient,
    OpenAIChatCompletionClient,
    OpenAIEmbeddingClient,
)

# Layer and telemetry metadata are serialized but are not constructor settings for a round trip.
CLIENT_SERIALIZATION_EXCLUDES = {
    "function_middleware",
    "function_invocation_configuration",
    "chat_middleware",
    "otel_provider_name",
    "OTEL_PROVIDER_NAME",
}


@pytest.mark.parametrize("client_type", CLIENT_TYPES)
async def test_injected_openai_client_round_trip_omits_unused_wrapper_settings(
    client_type: OpenAIClientType,
    openai_unit_test_env: dict[str, str],
) -> None:
    injected_url = "https://injected.example/v1"
    wrapper_url = "https://wrapper.example/v1"
    injected_header = {"X-Injected": "injected"}
    wrapper_header = {"X-Wrapper": "ignored"}
    async_client = AsyncOpenAI(api_key="injected-test-key", base_url=injected_url, default_headers=injected_header)
    client = client_type(
        model="test-model",
        async_client=async_client,
        org_id="wrapper-org",
        base_url=wrapper_url,
        default_headers=wrapper_header,
    )

    try:
        serialized = client.to_dict(exclude=CLIENT_SERIALIZATION_EXCLUDES)

        assert serialized["model"] == "test-model"
        assert "org_id" not in serialized
        assert "base_url" not in serialized
        assert "default_headers" not in serialized
        assert str(async_client.base_url) == f"{injected_url}/"
        assert async_client.default_headers["X-Injected"] == "injected"

        # Middleware and telemetry metadata are not accepted by the layered chat constructors.
        restored = client_type.from_dict(serialized)
        try:
            assert restored.client is not async_client
            assert str(restored.client.base_url) != f"{wrapper_url}/"
            assert "X-Wrapper" not in restored.client.default_headers
        finally:
            await restored.client.close()
    finally:
        await async_client.close()


@pytest.mark.parametrize("client_type", CLIENT_TYPES)
async def test_injected_azure_client_round_trip_omits_unused_wrapper_settings(
    client_type: OpenAIClientType,
    azure_openai_unit_test_env: dict[str, str],
) -> None:
    injected_endpoint = "https://injected.openai.azure.com"
    wrapper_endpoint = "https://wrapper.openai.azure.com"
    wrapper_url = "https://wrapper.example/v1"
    injected_header = {"X-Injected": "injected"}
    wrapper_header = {"X-Wrapper": "ignored"}
    async_client = AsyncAzureOpenAI(
        api_key="injected-test-key",
        azure_endpoint=injected_endpoint,
        api_version="2025-01-01-preview",
        default_headers=injected_header,
    )
    client = client_type(
        model="test-deployment",
        async_client=async_client,
        azure_endpoint=wrapper_endpoint,
        api_version="2026-01-01-preview",
        base_url=wrapper_url,
        default_headers=wrapper_header,
    )

    try:
        serialized = client.to_dict(exclude=CLIENT_SERIALIZATION_EXCLUDES)

        assert serialized["model"] == "test-deployment"
        assert "azure_endpoint" not in serialized
        assert "api_version" not in serialized
        assert "base_url" not in serialized
        assert "default_headers" not in serialized
        assert str(async_client.base_url).startswith(injected_endpoint)
        assert async_client.default_headers["X-Injected"] == "injected"

        restored = client_type.from_dict(serialized)
        try:
            assert restored.client is not async_client
            assert wrapper_endpoint not in str(restored.client.base_url)
            assert wrapper_url not in str(restored.client.base_url)
            assert "X-Wrapper" not in restored.client.default_headers
        finally:
            await restored.client.close()
    finally:
        await async_client.close()


@pytest.mark.parametrize("client_type", CLIENT_TYPES)
async def test_framework_created_client_keeps_its_serialized_settings(
    client_type: OpenAIClientType,
    openai_unit_test_env: dict[str, str],
) -> None:
    base_url = "https://configured.example/v1"
    headers = {"X-Configured": "used"}
    client = client_type(
        model="test-model",
        api_key="configured-test-key",
        org_id="configured-org",
        base_url=base_url,
        default_headers=headers,
    )

    try:
        serialized = client.to_dict()

        assert serialized["model"] == "test-model"
        assert serialized["org_id"] == "configured-org"
        assert serialized["base_url"] == base_url
        assert serialized["default_headers"]["X-Configured"] == "used"
    finally:
        await client.client.close()


@pytest.mark.parametrize("client_type", (OpenAIChatClient, OpenAIChatCompletionClient))
async def test_injected_client_retains_azure_error_guidance(client_type: OpenAIChatClientType) -> None:
    endpoint = "https://resource.openai.azure.com/openai/v1"
    async_client = AsyncOpenAI(api_key="injected-test-key")
    client = client_type(model="test-model", async_client=async_client, azure_endpoint=endpoint)

    try:
        request = async_client.responses if client_type is OpenAIChatClient else async_client.chat.completions
        with (
            patch.object(request, "create", side_effect=RuntimeError("request failed")),
            pytest.raises(ChatClientException, match="Azure OpenAI key auth"),
        ):
            await client.get_response([Message(role="user", contents=["test"])])
    finally:
        await async_client.close()
