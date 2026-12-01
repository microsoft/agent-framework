# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from importlib import import_module
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import agent_framework._telemetry as telemetry
import pytest
from agent_framework import Content, SecretString
from agent_framework._telemetry import USER_AGENT_KEY, get_user_agent
from agent_framework.exceptions import IntegrationInvalidResponseException
from azure.core.credentials import AccessToken, AzureKeyCredential
from azure.core.credentials_async import AsyncTokenCredential
from azure.identity.aio import AzureCliCredential
from openai import DefaultAsyncHttpxClient

from agent_framework_foundry import (
    FoundryEmbeddingClient,
    FoundryEmbeddingOptions,
    RawFoundryEmbeddingClient,
)

_OPENAI_HTTPX = cast(Any, import_module(DefaultAsyncHttpxClient.__mro__[1].__module__.partition(".")[0]))


def _make_embed_response(
    embeddings: Sequence[list[float]],
    model: str = "test-model",
    prompt_tokens: int = 10,
    indices: Sequence[int] | None = None,
) -> MagicMock:
    """Create a mock EmbeddingsResult."""
    data = []
    for position, emb in enumerate(embeddings):
        item = MagicMock()
        item.embedding = emb
        item.index = indices[position] if indices is not None else position
        data.append(item)

    usage = MagicMock()
    usage.prompt_tokens = prompt_tokens
    usage.completion_tokens = 0
    usage.total_tokens = prompt_tokens

    result = MagicMock()
    result.data = data
    result.model = model
    result.usage = usage
    return result


def _make_openai_client(
    embeddings: Sequence[list[float]] = ([0.1, 0.2, 0.3],),
    *,
    indices: Sequence[int] | None = None,
) -> MagicMock:
    """Create a mock OpenAI client exposed by AIProjectClient."""
    client = MagicMock()
    client.base_url = "https://test.services.ai.azure.com/api/projects/test/openai/v1/"
    client.embeddings.create = AsyncMock(return_value=_make_embed_response(embeddings, indices=indices))
    client.close = AsyncMock()
    return client


@pytest.fixture
def mock_openai_client() -> MagicMock:
    """Create a mock OpenAI client for a Foundry Models endpoint."""
    client = _make_openai_client()
    client.base_url = "https://test.openai.azure.com/openai/v1/"
    return client


@pytest.fixture
def raw_client(mock_openai_client: MagicMock) -> RawFoundryEmbeddingClient[Any]:
    """Create a RawFoundryEmbeddingClient for a Foundry Models endpoint."""
    with patch("openai.AsyncOpenAI", return_value=mock_openai_client):
        return RawFoundryEmbeddingClient(
            model="test-model",
            endpoint="https://test.services.ai.azure.com/models",
            api_key="test-key",
        )


@pytest.fixture
def client(mock_openai_client: MagicMock) -> FoundryEmbeddingClient[Any]:
    """Create a FoundryEmbeddingClient for a Foundry Models endpoint."""
    with patch("openai.AsyncOpenAI", return_value=mock_openai_client):
        return FoundryEmbeddingClient(
            model="test-model",
            endpoint="https://test.services.ai.azure.com/models",
            api_key="test-key",
        )


class TestRawFoundryEmbeddingClient:
    """Tests for the raw Foundry embedding client."""

    async def test_text_embeddings(
        self, raw_client: RawFoundryEmbeddingClient[Any], mock_openai_client: MagicMock
    ) -> None:
        """Text inputs are sent to the OpenAI-compatible embeddings route."""
        result = await raw_client.get_embeddings(["hello", Content.from_text("world")])
        assert result is not None
        call_kwargs = mock_openai_client.embeddings.create.call_args
        assert call_kwargs.kwargs["input"] == ["hello", "world"]
        assert call_kwargs.kwargs["model"] == "test-model"

    @pytest.mark.parametrize(
        ("endpoint", "expected_base_url"),
        [
            ("https://test.services.ai.azure.com/models", "https://test.openai.azure.com/openai/v1/"),
            ("https://test.openai.azure.com/", "https://test.openai.azure.com/openai/v1/"),
            ("https://test.cognitiveservices.azure.com", "https://test.cognitiveservices.azure.com/openai/v1/"),
            ("https://gateway.azure-api.net/foundry/models", "https://gateway.azure-api.net/foundry/openai/v1/"),
            ("https://gateway.azure-api.net/foundry/openai/v1", "https://gateway.azure-api.net/foundry/openai/v1/"),
        ],
    )
    def test_models_endpoint_uses_openai_v1_route(self, endpoint: str, expected_base_url: str) -> None:
        """Foundry Models endpoints are mapped to the OpenAI-compatible /openai/v1 route."""
        with patch("openai.AsyncOpenAI") as openai_type:
            openai_type.return_value.base_url = expected_base_url
            client = RawFoundryEmbeddingClient(model="test-model", endpoint=endpoint, api_key="test-key")

        assert openai_type.call_args.kwargs["base_url"] == expected_base_url
        assert openai_type.call_args.kwargs["api_key"] == "test-key"
        assert client.service_url() == expected_base_url

    @pytest.mark.parametrize(
        "endpoint", ["https://my-endpoint.inference.ai.azure.com", "https://cohere-embed.eastus.models.ai.azure.com"]
    )
    def test_serverless_endpoint_raises(self, endpoint: str) -> None:
        """Serverless endpoints do not serve the /openai/v1 route, so they fail at construction."""
        with patch("openai.AsyncOpenAI") as openai_type, pytest.raises(ValueError, match="Serverless endpoint"):
            RawFoundryEmbeddingClient(model="test-model", endpoint=endpoint, api_key="test-key")

        openai_type.assert_not_called()

    @pytest.mark.parametrize(("expires_in", "expected_tokens"), [(3600, ["first", "first"]), (1, ["first", "second"])])
    async def test_models_endpoint_token_credential_caches_and_refreshes(
        self, expires_in: int, expected_tokens: list[str]
    ) -> None:
        """The bearer token provider reuses valid tokens and refreshes expiring tokens."""
        credential = MagicMock(spec=AsyncTokenCredential)
        credential.get_token = AsyncMock(
            side_effect=[
                AccessToken("first", int(time.time()) + expires_in),
                AccessToken("second", int(time.time()) + 3600),
            ]
        )
        with patch("openai.AsyncOpenAI") as openai_type:
            RawFoundryEmbeddingClient(
                model="test-model", endpoint="https://test.services.ai.azure.com", credential=credential
            )

        token_provider = openai_type.call_args.kwargs["api_key"]
        assert [await token_provider(), await token_provider()] == expected_tokens
        assert credential.get_token.await_count == len(set(expected_tokens))
        credential.get_token.assert_awaited_with("https://cognitiveservices.azure.com/.default")

    @pytest.mark.parametrize("telemetry_enabled", [True, False])
    @pytest.mark.parametrize("user_agent_header", ["User-Agent", "user-agent"])
    async def test_models_endpoint_user_agent_on_wire(self, telemetry_enabled: bool, user_agent_header: str) -> None:
        """Models requests preserve custom headers and respect the User-Agent opt-out."""
        handler = MagicMock(
            return_value=_OPENAI_HTTPX.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"object": "embedding", "embedding": [0.1, 0.2], "index": 0}],
                    "model": "test-model",
                    "usage": {"prompt_tokens": 1, "total_tokens": 1},
                },
            )
        )
        with patch.object(telemetry, "IS_TELEMETRY_ENABLED", telemetry_enabled):
            client = RawFoundryEmbeddingClient(
                model="test-model",
                endpoint="https://test.services.ai.azure.com",
                api_key="test-key",
                default_headers={"X-Test": "value", user_agent_header: "custom/1.0"},
            )
            openai_client = client._openai_client
            assert openai_client is not None
            openai_client._client._transport = _OPENAI_HTTPX.MockTransport(handler)
            try:
                await client.get_embeddings(["hello"])
            finally:
                await client.close()

        request = handler.call_args.args[0]
        assert request.headers["X-Test"] == "value"
        assert "custom/1.0" in request.headers["User-Agent"]
        assert ("agent-framework-python/" in request.headers["User-Agent"]) is telemetry_enabled

    def test_models_endpoint_requires_credential(self) -> None:
        """A Foundry Models endpoint requires an API key or credential."""
        with patch.dict(os.environ, {}, clear=True), pytest.raises(ValueError, match="'api_key' or 'credential'"):
            RawFoundryEmbeddingClient(model="test-model", endpoint="https://test.services.ai.azure.com")

    async def test_image_content_raises(
        self, raw_client: RawFoundryEmbeddingClient[Any], mock_openai_client: MagicMock
    ) -> None:
        """Image inputs point to the Cohere package without sending a request."""
        image = Content.from_data(data=b"\x89PNG", media_type="image/png")
        with pytest.raises(ValueError, match="CohereFoundryEmbeddingClient"):
            await raw_client.get_embeddings(["hello", image])

        mock_openai_client.embeddings.create.assert_not_awaited()

    async def test_empty_input(self, raw_client: RawFoundryEmbeddingClient[Any]) -> None:
        """Empty input returns empty result."""
        result = await raw_client.get_embeddings([])
        assert len(result) == 0

    async def test_options_passed_through(
        self, raw_client: RawFoundryEmbeddingClient[Any], mock_openai_client: MagicMock
    ) -> None:
        """Options are passed through to the SDK."""
        options: FoundryEmbeddingOptions = {
            "model": "custom-model",
            "dimensions": 512,
            "input_type": "document",
            "encoding_format": "float",
            "extra_parameters": {"truncate": "END"},
        }
        await raw_client.get_embeddings(["hello"], options=options)

        call_kwargs = mock_openai_client.embeddings.create.call_args.kwargs
        assert call_kwargs["model"] == "custom-model"
        assert call_kwargs["dimensions"] == 512
        assert call_kwargs["encoding_format"] == "float"
        assert call_kwargs["extra_body"] == {"truncate": "END", "input_type": "document"}

    async def test_unsupported_content_type_raises(self, raw_client: RawFoundryEmbeddingClient[Any]) -> None:
        """Non-text, non-image Content raises ValueError."""
        error_content = Content("error", message="fail")
        with pytest.raises(ValueError, match="Unsupported Content type"):
            await raw_client.get_embeddings([error_content])

    async def test_usage_metadata(
        self, raw_client: RawFoundryEmbeddingClient[Any], mock_openai_client: MagicMock
    ) -> None:
        """Usage metadata is populated from the response."""
        mock_openai_client.embeddings.create.return_value = _make_embed_response([[0.1, 0.2]], prompt_tokens=42)
        result = await raw_client.get_embeddings(["hello"])
        assert result.usage is not None
        assert result.usage["input_token_count"] == 42

    async def test_models_client_is_closed(
        self, raw_client: RawFoundryEmbeddingClient[Any], mock_openai_client: MagicMock
    ) -> None:
        """The OpenAI client created for a Models endpoint is closed with the embedding client."""
        await raw_client.close()
        mock_openai_client.close.assert_awaited_once()

    async def test_project_client_text_embeddings(self) -> None:
        """OpenAI deployments are called through an existing project client."""
        openai_client = _make_openai_client()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client
        project_client.close = AsyncMock()
        client = RawFoundryEmbeddingClient(
            model="text-embedding-3-small",
            project_client=project_client,
        )

        result = await client.get_embeddings(["hello"])

        project_client.get_openai_client.assert_called_once_with()
        openai_client.embeddings.create.assert_awaited_once_with(
            input=["hello"],
            model="text-embedding-3-small",
        )
        assert result[0].vector == [0.1, 0.2, 0.3]
        assert result[0].dimensions == 3
        assert result[0].model == "test-model"
        assert result.usage == {"input_token_count": 10, "total_token_count": 10}
        assert client.service_url() == "https://test.openai.azure.com/openai/v1/"
        assert str(openai_client.base_url) == "https://test.openai.azure.com/openai/v1/"

        await client.close()
        openai_client.close.assert_awaited_once()
        project_client.close.assert_not_called()

    async def test_project_client_options_and_response_order(self) -> None:
        """Project requests pass options through and restore response ordering."""
        openai_client = _make_openai_client([[0.3], [0.1]], indices=[1, 0])
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client
        client = RawFoundryEmbeddingClient(
            model="text-embedding-3-small",
            project_client=project_client,
        )

        result = await client.get_embeddings(
            ["first", "second"],
            options={
                "model": "text-embedding-3-large",
                "dimensions": 256,
                "encoding_format": "float",
                "input_type": "document",
                "extra_parameters": {"custom": "value"},
            },
        )

        openai_client.embeddings.create.assert_awaited_once_with(
            input=["first", "second"],
            model="text-embedding-3-large",
            dimensions=256,
            encoding_format="float",
            extra_body={"custom": "value", "input_type": "document"},
        )
        assert [embedding.vector for embedding in result] == [[0.1], [0.3]]

    async def test_project_client_base64_rejects_length_that_is_not_a_multiple_of_four(self) -> None:
        """A truncated base64 payload must name the input, not escape as a bare struct.error."""
        import base64
        import struct

        # One float plus a stray byte: 5 bytes, so no whole number of float32 values fits.
        b64_str = base64.b64encode(struct.pack("<1f", 0.5) + b"\x00").decode()

        item = MagicMock()
        item.embedding = b64_str
        item.index = 0
        response = MagicMock()
        response.data = [item]
        response.model = "test-model"
        response.usage = None

        openai_client = MagicMock()
        openai_client.base_url = "https://test.services.ai.azure.com/api/projects/test/openai/v1/"
        openai_client.embeddings.create = AsyncMock(return_value=response)
        openai_client.close = AsyncMock()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client

        client = RawFoundryEmbeddingClient(model="text-embedding-3-small", project_client=project_client)

        with pytest.raises(IntegrationInvalidResponseException, match="input index 0") as exc_info:
            await client.get_embeddings(["hello"], options={"encoding_format": "base64"})

        assert "5 bytes" in str(exc_info.value)

    async def test_project_client_base64_rejects_undecodable_payload(self) -> None:
        """A payload that cannot be decoded must name the input rather than raise binascii.Error."""
        item = MagicMock()
        item.embedding = "!!!not-base64!!!"
        item.index = 0
        response = MagicMock()
        response.data = [item]
        response.model = "test-model"
        response.usage = None

        openai_client = MagicMock()
        openai_client.base_url = "https://test.services.ai.azure.com/api/projects/test/openai/v1/"
        openai_client.embeddings.create = AsyncMock(return_value=response)
        openai_client.close = AsyncMock()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client

        client = RawFoundryEmbeddingClient(model="text-embedding-3-small", project_client=project_client)

        with pytest.raises(IntegrationInvalidResponseException, match="input index 0") as exc_info:
            await client.get_embeddings(["hello"], options={"encoding_format": "base64"})

        assert exc_info.value.__cause__ is not None

    async def test_project_mode_rejects_images_before_sending_text(self) -> None:
        """Project OpenAI embedding deployments reject image inputs without partial requests."""
        openai_client = _make_openai_client()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client
        client = RawFoundryEmbeddingClient(
            model="text-embedding-3-small",
            project_client=project_client,
        )
        image = Content.from_data(data=b"\x89PNG", media_type="image/png")

        with pytest.raises(ValueError, match="CohereFoundryEmbeddingClient"):
            await client.get_embeddings(["hello", image])

        openai_client.embeddings.create.assert_not_awaited()

    async def test_owned_project_client_is_closed(self) -> None:
        """A project client created by the embedding client is closed with it."""
        openai_client = _make_openai_client()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client
        project_client.close = AsyncMock()

        with patch("azure.ai.projects.aio.AIProjectClient", return_value=project_client):
            client = RawFoundryEmbeddingClient(
                model="text-embedding-3-small",
                project_endpoint="https://test.services.ai.azure.com/api/projects/test",
                credential=MagicMock(),
            )

        await client.close()

        openai_client.close.assert_awaited_once()
        project_client.close.assert_awaited_once()

    def test_project_endpoint_from_env_ignores_empty_models_endpoint(self) -> None:
        """Empty Models settings do not override a configured project endpoint."""
        openai_client = _make_openai_client()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client
        credential = MagicMock()
        default_headers = {"X-Test": "value"}

        with (
            patch.dict(
                os.environ,
                {
                    "FOUNDRY_PROJECT_ENDPOINT": "https://test.services.ai.azure.com/api/projects/test",
                    "FOUNDRY_MODELS_ENDPOINT": "",
                    "FOUNDRY_MODELS_API_KEY": "",
                    "FOUNDRY_EMBEDDING_MODEL": "text-embedding-3-small",
                },
                clear=True,
            ),
            patch(
                "azure.ai.projects.aio.AIProjectClient",
                return_value=project_client,
            ) as project_client_type,
        ):
            client = RawFoundryEmbeddingClient(
                credential=credential,
                allow_preview=True,
                default_headers=default_headers,
            )

        assert client.project_client is project_client
        assert project_client_type.call_args.kwargs["endpoint"] == (
            "https://test.services.ai.azure.com/api/projects/test"
        )
        assert project_client_type.call_args.kwargs["credential"] is credential
        assert project_client_type.call_args.kwargs["allow_preview"] is True
        assert ("user_agent" in project_client_type.call_args.kwargs) is telemetry.IS_TELEMETRY_ENABLED
        if telemetry.IS_TELEMETRY_ENABLED:
            assert project_client_type.call_args.kwargs["user_agent"] == get_user_agent()
        project_client.get_openai_client.assert_called_once_with(
            default_headers=default_headers,
            http_client=ANY,
        )

    def test_project_endpoint_requires_credential(self) -> None:
        """Creating a project client requires a token credential."""
        with patch.dict(
            os.environ,
            {
                "FOUNDRY_PROJECT_ENDPOINT": "https://test.services.ai.azure.com/api/projects/test",
                "FOUNDRY_EMBEDDING_MODEL": "text-embedding-3-small",
            },
            clear=True,
        ):
            with pytest.raises(ValueError, match="Azure credential is required"):
                RawFoundryEmbeddingClient()

            with pytest.raises(ValueError, match="A token credential is required"):
                RawFoundryEmbeddingClient(credential=AzureKeyCredential("test-key"))

    @pytest.mark.parametrize("project_source", ["project_endpoint", "project_client"])
    @pytest.mark.parametrize(
        ("models_source", "models_value"),
        [("endpoint", "https://test.services.ai.azure.com/models"), ("api_key", "test-key")],
    )
    def test_explicit_project_and_models_sources_raise(
        self, project_source: str, models_source: str, models_value: str
    ) -> None:
        """Explicit project and Models settings still conflict without an injected SDK client."""
        kwargs: dict[str, Any] = {
            project_source: MagicMock()
            if project_source == "project_client"
            else "https://test.services.ai.azure.com/api/projects/test",
            models_source: models_value,
        }
        with (
            patch.dict(os.environ, {}, clear=True),
            pytest.raises(ValueError, match="cannot be combined with Foundry Models"),
        ):
            RawFoundryEmbeddingClient(
                model="text-embedding-3-small",
                **kwargs,
            )

    @pytest.mark.parametrize(("endpoint", "api_key"), [("", ""), ("   ", "   ")])
    def test_blank_explicit_models_values_do_not_conflict_with_project_client(
        self,
        endpoint: str,
        api_key: str,
    ) -> None:
        """Blank explicit Models settings are absent when selecting project mode."""
        openai_client = _make_openai_client()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client

        client = RawFoundryEmbeddingClient(
            model="text-embedding-3-small",
            project_client=project_client,
            endpoint=endpoint,
            api_key=api_key,
        )

        assert client.project_client is project_client
        project_client.get_openai_client.assert_called_once_with()

    def test_legacy_models_endpoint_wins_when_both_env_endpoints_are_set(self) -> None:
        """Existing Models configuration remains preferred when both endpoints come from env."""
        with (
            patch.dict(
                os.environ,
                {
                    "FOUNDRY_PROJECT_ENDPOINT": "https://test.services.ai.azure.com/api/projects/test",
                    "FOUNDRY_MODELS_ENDPOINT": "https://test.services.ai.azure.com/models",
                    "FOUNDRY_MODELS_API_KEY": "test-key",
                    "FOUNDRY_EMBEDDING_MODEL": "text-embedding-3-small",
                },
                clear=True,
            ),
            patch("azure.ai.projects.aio.AIProjectClient") as project_client_type,
            patch("openai.AsyncOpenAI") as openai_type,
        ):
            RawFoundryEmbeddingClient()

        project_client_type.assert_not_called()
        openai_type.assert_called_once()

    def test_settings_from_env(self) -> None:
        """Settings are loaded from environment variables."""
        with (
            patch.dict(
                os.environ,
                {
                    "FOUNDRY_MODELS_ENDPOINT": "https://env.services.ai.azure.com/models",
                    "FOUNDRY_MODELS_API_KEY": "env-key",
                    "FOUNDRY_EMBEDDING_MODEL": "env-model",
                },
                clear=True,
            ),
            patch.object(telemetry, "IS_TELEMETRY_ENABLED", True),
            patch("openai.AsyncOpenAI") as openai_type,
        ):
            client = RawFoundryEmbeddingClient()

        assert client.model == "env-model"
        openai_type.assert_called_once_with(
            base_url="https://env.openai.azure.com/openai/v1/",
            api_key="env-key",
            default_headers={USER_AGENT_KEY: get_user_agent()},
            http_client=ANY,
        )


class TestFoundryEmbeddingClient:
    """Tests for the telemetry-enabled Foundry embedding client."""

    async def test_text_embeddings(self, client: FoundryEmbeddingClient[Any]) -> None:
        """Text embeddings work through the telemetry layer."""
        result = await client.get_embeddings(["hello"])
        assert len(result) == 1
        assert result[0].vector == [0.1, 0.2, 0.3]

    @pytest.mark.parametrize("api_key", [SecretString("test-key"), AzureKeyCredential("test-key")])
    def test_accepts_secret_string_or_key_credential(self, api_key: SecretString | AzureKeyCredential) -> None:
        kwargs: dict[str, Any] = (
            {"credential": api_key} if isinstance(api_key, AzureKeyCredential) else {"api_key": api_key}
        )
        with patch("openai.AsyncOpenAI") as openai_type:
            FoundryEmbeddingClient(model="test-model", endpoint="https://test.services.ai.azure.com", **kwargs)

        openai_api_key = openai_type.call_args.kwargs["api_key"]
        assert type(openai_api_key) is str
        assert openai_api_key == "test-key"

    async def test_otel_provider_name_default(self) -> None:
        """Default OTEL provider name is azure.ai.foundry."""
        assert FoundryEmbeddingClient.OTEL_PROVIDER_NAME == "azure.ai.foundry"

    async def test_otel_provider_name_override(self, mock_openai_client: MagicMock) -> None:
        """OTEL provider name can be overridden."""
        with patch("openai.AsyncOpenAI", return_value=mock_openai_client):
            client = FoundryEmbeddingClient(
                model="test-model",
                endpoint="https://test.services.ai.azure.com",
                api_key="test-key",
                otel_provider_name="custom-provider",
            )
        assert client.otel_provider_name == "custom-provider"

    def test_project_otel_provider_name(self) -> None:
        """Project-backed embeddings use the Foundry telemetry provider name."""
        openai_client = _make_openai_client()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client

        client = FoundryEmbeddingClient(
            model="text-embedding-3-small",
            project_client=project_client,
        )

        assert client.otel_provider_name == "azure.ai.foundry"

    def test_project_client_serialization_round_trip(self) -> None:
        """Project-backed clients serialize without leaking an unsupported telemetry field."""
        openai_client = _make_openai_client()
        project_client = MagicMock()
        project_client.get_openai_client.return_value = openai_client
        default_headers = {
            "X-Test": "value",
            USER_AGENT_KEY: "custom-user-agent",
        }
        client = FoundryEmbeddingClient(
            model="text-embedding-3-small",
            project_client=project_client,
            default_headers=default_headers,
        )

        serialized = client.to_dict()

        assert "OTEL_PROVIDER_NAME" not in serialized
        assert "project_client" not in serialized
        assert serialized["default_headers"] == {"X-Test": "value"}
        assert serialized["otel_provider_name"] == "azure.ai.foundry"

        restored_openai_client = _make_openai_client()
        restored_project_client = MagicMock()
        restored_project_client.get_openai_client.return_value = restored_openai_client
        restored = FoundryEmbeddingClient.from_dict(
            serialized,
            dependencies={
                "foundry_embedding_client": {
                    "project_client": restored_project_client,
                }
            },
        )

        assert restored.project_client is restored_project_client
        assert restored.otel_provider_name == "azure.ai.foundry"
        restored_project_client.get_openai_client.assert_called_once_with(default_headers={"X-Test": "value"})


_SKIP_REASON = "Foundry Models embedding integration tests disabled"


def _foundry_integration_tests_enabled() -> bool:
    return bool(
        os.environ.get("FOUNDRY_MODELS_ENDPOINT")
        and os.environ.get("FOUNDRY_MODELS_API_KEY")
        and os.environ.get("FOUNDRY_EMBEDDING_MODEL")
    )


skip_if_foundry_models_integration_tests_disabled = pytest.mark.skipif(
    not _foundry_integration_tests_enabled(),
    reason=_SKIP_REASON,
)


class TestFoundryEmbeddingIntegration:
    """Integration tests requiring a live Foundry Models endpoint."""

    @pytest.mark.skip(reason="Flaky in merge queue, blocking unrelated PRs. Tracked in #5553.")
    @pytest.mark.flaky
    @pytest.mark.integration
    @skip_if_foundry_models_integration_tests_disabled
    async def test_text_embedding_live(self) -> None:
        """Generate text embeddings against a live endpoint."""
        client = FoundryEmbeddingClient()
        result = await client.get_embeddings(["Hello, world!"])
        assert len(result) == 1
        assert len(result[0].vector) > 0
        assert result[0].model is not None


skip_if_foundry_project_embedding_integration_tests_disabled = pytest.mark.skipif(
    not os.environ.get("FOUNDRY_PROJECT_ENDPOINT") or not os.environ.get("FOUNDRY_EMBEDDING_MODEL"),
    reason="No FOUNDRY_PROJECT_ENDPOINT or FOUNDRY_EMBEDDING_MODEL provided; skipping integration test.",
)


class TestFoundryProjectEmbeddingIntegration:
    """Integration tests for OpenAI embedding deployments in a Foundry project."""

    @pytest.mark.flaky
    @pytest.mark.integration
    @skip_if_foundry_project_embedding_integration_tests_disabled
    async def test_text_embedding_live(self) -> None:
        """Generate text embeddings through a Foundry project endpoint."""
        async with (
            AzureCliCredential() as credential,
            FoundryEmbeddingClient(
                project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
                credential=cast(Any, credential),
            ) as client,
        ):
            result = await client.get_embeddings(["Hello, world!"])

        assert len(result) == 1
        assert len(result[0].vector) > 0
        assert result[0].model is not None
