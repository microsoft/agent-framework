# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import inspect
from typing import Any, ClassVar, Generic, TypedDict

from agent_framework._settings import SecretString, load_settings
from agent_framework.observability import EmbeddingTelemetryLayer
from cohere import AsyncClientV2

from ._embedding_client import (
    CohereApiKeyProvider,
    CohereEmbeddingInput,
    CohereEmbeddingOptionsT,
    RawCohereEmbeddingClient,
    create_cohere_client,
)

CohereFoundryAzureADTokenProvider = CohereApiKeyProvider
"""A synchronous callable that returns a Microsoft Entra ID bearer token for the Foundry resource."""


class CohereFoundrySettings(TypedDict, total=False):
    """Resolved settings for Cohere models deployed in Microsoft Foundry."""

    cohere_foundry_api_key: SecretString | None
    cohere_foundry_resource: str | None
    cohere_foundry_base_url: str | None
    cohere_embedding_model: str | None


def _foundry_base_url(resource: str) -> str:
    return f"https://{resource}.services.ai.azure.com/providers/cohere"


class RawCohereFoundryEmbeddingClient(
    RawCohereEmbeddingClient[CohereEmbeddingOptionsT],
    Generic[CohereEmbeddingOptionsT],
):
    """Raw Cohere embedding client for Microsoft Foundry deployments, without telemetry.

    Requests go to the Foundry resource's ``/providers/cohere`` route, which serves the Cohere v2
    embed API, so text, image, and combined inputs work the same as with ``RawCohereEmbeddingClient``.
    """

    OTEL_PROVIDER_NAME: ClassVar[str] = "azure.ai.foundry"

    def __init__(
        self,
        *,
        model: str | None = None,
        resource: str | None = None,
        api_key: str | SecretString | None = None,
        azure_ad_token_provider: CohereFoundryAzureADTokenProvider | None = None,
        base_url: str | None = None,
        client: AsyncClientV2 | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a raw Cohere Foundry embedding client.

        Keyword Args:
            model: The Cohere model deployment name (e.g. "embed-v-4-0").
                Can also be set via environment variable ``COHERE_EMBEDDING_MODEL``.
            resource: The Foundry resource name. The base URL becomes
                ``https://{resource}.services.ai.azure.com/providers/cohere``.
                Can also be set via environment variable ``COHERE_FOUNDRY_RESOURCE``.
            api_key: The Foundry resource API key.
                Can also be set via environment variable ``COHERE_FOUNDRY_API_KEY``.
            azure_ad_token_provider: Synchronous Microsoft Entra ID token provider, for example
                ``azure.identity.get_bearer_token_provider(credential, "https://cognitiveservices.azure.com/.default")``.
                Used instead of ``api_key``.
            base_url: Full Cohere-compatible Foundry base URL, ending in ``/providers/cohere``.
                Takes precedence over ``resource``.
                Can also be set via environment variable ``COHERE_FOUNDRY_BASE_URL``.
            client: Existing ``cohere.AsyncClientV2`` configured for Foundry. It is not closed by ``close()``.
            additional_properties: Additional properties stored on the client instance.
            env_file_path: Path to environment file for loading settings.
            env_file_encoding: Encoding of the environment file.
        """
        settings = load_settings(
            CohereFoundrySettings,
            env_prefix="",
            required_fields=["cohere_embedding_model"],
            cohere_foundry_api_key=api_key,
            cohere_foundry_resource=resource,
            cohere_foundry_base_url=base_url,
            cohere_embedding_model=model,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
        owns_client = client is None
        if client is None:
            resource_setting = settings.get("cohere_foundry_resource")
            base_url_setting = settings.get("cohere_foundry_base_url")
            if base_url_setting is None and resource_setting is None:
                raise ValueError(
                    "Cohere Foundry requires either `resource`/`COHERE_FOUNDRY_RESOURCE` "
                    "or `base_url`/`COHERE_FOUNDRY_BASE_URL`."
                )
            api_key_secret = settings.get("cohere_foundry_api_key")
            credential: str | CohereApiKeyProvider
            if azure_ad_token_provider is not None:
                if inspect.iscoroutinefunction(azure_ad_token_provider):
                    raise TypeError(
                        "`azure_ad_token_provider` must be synchronous because the Cohere SDK calls it "
                        "synchronously. Use azure.identity.get_bearer_token_provider with a sync credential."
                    )
                credential = azure_ad_token_provider
            elif api_key_secret is not None:
                credential = api_key_secret.get_secret_value()
            else:
                raise ValueError(
                    "Cohere Foundry requires `api_key`/`COHERE_FOUNDRY_API_KEY` or `azure_ad_token_provider`."
                )
            client = create_cohere_client(
                api_key=credential,
                base_url=base_url_setting or _foundry_base_url(resource_setting),  # type: ignore[arg-type]
            )

        super().__init__(
            model=settings["cohere_embedding_model"],  # type: ignore[reportTypedDictNotRequiredAccess]
            client=client,
            additional_properties=additional_properties,
        )
        self._owns_client = owns_client


class CohereFoundryEmbeddingClient(
    EmbeddingTelemetryLayer[CohereEmbeddingInput, list[float], CohereEmbeddingOptionsT],
    RawCohereFoundryEmbeddingClient[CohereEmbeddingOptionsT],
    Generic[CohereEmbeddingOptionsT],
):
    """Cohere embedding client for Microsoft Foundry deployments, with telemetry support.

    Examples:
        .. code-block:: python

            from agent_framework import Content
            from agent_framework_cohere import CohereFoundryEmbeddingClient
            from azure.identity import DefaultAzureCredential, get_bearer_token_provider

            token_provider = get_bearer_token_provider(
                DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default"
            )
            async with CohereFoundryEmbeddingClient(
                model="embed-v-4-0",
                resource="my-foundry-resource",
                azure_ad_token_provider=token_provider,
            ) as client:
                image = Content.from_data(data=image_bytes, media_type="image/png")
                result = await client.get_embeddings(["A red bicycle", image])
    """

    def __init__(
        self,
        *,
        model: str | None = None,
        resource: str | None = None,
        api_key: str | SecretString | None = None,
        azure_ad_token_provider: CohereFoundryAzureADTokenProvider | None = None,
        base_url: str | None = None,
        client: AsyncClientV2 | None = None,
        otel_provider_name: str | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a Cohere Foundry embedding client.

        Keyword Args:
            model: The Cohere model deployment name (e.g. "embed-v-4-0").
            resource: The Foundry resource name.
            api_key: The Foundry resource API key.
            azure_ad_token_provider: Synchronous Microsoft Entra ID token provider.
            base_url: Full Cohere-compatible Foundry base URL, ending in ``/providers/cohere``.
            client: Existing ``cohere.AsyncClientV2`` configured for Foundry.
            otel_provider_name: Optional telemetry provider name override.
            additional_properties: Additional properties stored on the client instance.
            env_file_path: Path to environment file for loading settings.
            env_file_encoding: Encoding of the environment file.
        """
        super().__init__(
            model=model,
            resource=resource,
            api_key=api_key,
            azure_ad_token_provider=azure_ad_token_provider,
            base_url=base_url,
            client=client,
            otel_provider_name=otel_provider_name,
            additional_properties=additional_properties,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
