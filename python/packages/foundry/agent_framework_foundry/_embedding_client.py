# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import base64
import logging
import struct
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Any, ClassVar, Generic, TypedDict
from urllib.parse import urlsplit, urlunsplit

from agent_framework import (
    BaseEmbeddingClient,
    Content,
    Embedding,
    EmbeddingGenerationOptions,
    GeneratedEmbeddings,
    SecretString,
    UsageDetails,
    load_settings,
)
from agent_framework._telemetry import IS_TELEMETRY_ENABLED, USER_AGENT_KEY, get_user_agent, mark_feature_used
from agent_framework.exceptions import IntegrationInvalidResponseException
from agent_framework.observability import EmbeddingTelemetryLayer
from azure.core.credentials import AzureKeyCredential
from azure.core.credentials_async import AsyncTokenCredential

from ._feature_usage import (
    FeatureIndex,
    create_feature_usage_policy,
    create_foundry_feature_usage_http_client,
)

if TYPE_CHECKING:
    from azure.ai.projects.aio import AIProjectClient
    from openai import AsyncOpenAI

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover


logger = logging.getLogger("agent_framework.foundry")


def _get_openai_model_base_url(endpoint: str) -> str:
    """Get the documented resource-scoped OpenAI model URL from a Foundry endpoint."""
    parts = urlsplit(endpoint)
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"Invalid Foundry endpoint: {endpoint!r}")
    openai_netloc = parts.netloc.replace(".services.ai.", ".openai.", 1)
    return urlunsplit((parts.scheme, openai_netloc, "/openai/v1/", "", ""))


def _get_models_openai_base_url(endpoint: str) -> str:
    """Get the OpenAI-compatible ``/openai/v1/`` URL for a Foundry Models endpoint.

    Foundry resource hosts use the resource-scoped route. Other hosts, such as API gateways in front of a
    Foundry resource, keep their path, without a trailing ``/models`` segment.
    """
    parts = urlsplit(endpoint)
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"Invalid Foundry endpoint: {endpoint!r}")
    host = (parts.hostname or "").lower()
    if host.endswith((".inference.ai.azure.com", ".models.ai.azure.com")):
        raise ValueError(
            f"Serverless endpoint {endpoint!r} is not supported by FoundryEmbeddingClient. Use the Foundry resource "
            "endpoint (https://<resource>.services.ai.azure.com) instead, or CohereEmbeddingClient from "
            "agent-framework-cohere for Cohere serverless deployments."
        )
    path = parts.path.rstrip("/")
    if path.endswith("/openai/v1"):
        return urlunsplit((parts.scheme, parts.netloc, f"{path}/", "", ""))
    if any(marker in host for marker in (".services.ai.azure.", ".openai.azure.", ".cognitiveservices.azure.")):
        return _get_openai_model_base_url(endpoint)
    path = path.removesuffix("/models")
    return urlunsplit((parts.scheme, parts.netloc, f"{path}/openai/v1/", "", ""))


_COGNITIVE_SERVICES_SCOPE = "https://cognitiveservices.azure.com/.default"


def _token_provider(credential: AsyncTokenCredential) -> Callable[[], Awaitable[str]]:
    """Return an OpenAI SDK ``api_key`` callable that gets a bearer token from an async credential."""

    async def _get_token() -> str:
        return (await credential.get_token(_COGNITIVE_SERVICES_SCOPE)).token

    return _get_token


def _is_image_content(value: Content) -> bool:
    return value.type in ("data", "uri") and bool(value.media_type and value.media_type.startswith("image/"))


class FoundryEmbeddingOptions(EmbeddingGenerationOptions, total=False):
    """Foundry-specific embedding options.

    Extends ``EmbeddingGenerationOptions`` with Foundry-specific fields.

    Examples:
        .. code-block:: python

            from agent_framework_foundry import FoundryEmbeddingOptions

            options: FoundryEmbeddingOptions = {
                "model": "text-embedding-3-small",
                "dimensions": 1536,
                "input_type": "document",
                "encoding_format": "float",
            }
    """

    input_type: str
    """Input type hint for the model. Common values: ``"text"``, ``"query"``, ``"document"``."""

    encoding_format: str
    """Output encoding format.

    Common values: ``"float"``, ``"base64"``, ``"int8"``, ``"uint8"``,
    ``"binary"``, ``"ubinary"``.
    """

    extra_parameters: dict[str, Any]
    """Additional model-specific parameters passed directly to the API."""


FoundryEmbeddingOptionsT = TypeVar(
    "FoundryEmbeddingOptionsT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="FoundryEmbeddingOptions",
    covariant=True,
)


class FoundryEmbeddingSettings(TypedDict, total=False):
    """Foundry embedding settings."""

    project_endpoint: str | None
    models_endpoint: str | None
    models_api_key: SecretString | None
    embedding_model: str | None


class RawFoundryEmbeddingClient(
    BaseEmbeddingClient[Content | str, list[float], FoundryEmbeddingOptionsT],
    Generic[FoundryEmbeddingOptionsT],
):
    """Raw Foundry embedding client without telemetry.

    Text embeddings are generated through the OpenAI-compatible ``/openai/v1``
    route of a Foundry resource, reached either through a Foundry project or
    through a Foundry Models endpoint. Image embeddings are not supported by this
    client; use ``CohereFoundryEmbeddingClient`` from ``agent-framework-cohere``
    for multimodal Cohere embedding models.

    Keyword Args:
        model: The text embedding model (e.g. "text-embedding-3-small").
            Can also be set via environment variable FOUNDRY_EMBEDDING_MODEL.
        project_endpoint: The Foundry project endpoint URL used for OpenAI
            embedding deployments. Can also be set via environment variable
            FOUNDRY_PROJECT_ENDPOINT.
        project_client: An existing ``AIProjectClient``. If provided, its
            OpenAI-compatible client is used for text embeddings.
        endpoint: The Foundry Models endpoint URL. Requests are sent to the
            resource's ``/openai/v1`` route. Can also be set via environment
            variable FOUNDRY_MODELS_ENDPOINT.
        api_key: API key for authentication.
            Can also be set via environment variable FOUNDRY_MODELS_API_KEY.
        credential: Async Azure credential. Required when using
            ``project_endpoint`` without a ``project_client``. For a Foundry
            Models endpoint, it can be used instead of ``api_key``.
        allow_preview: Enables preview opt-in on an internally created
            ``AIProjectClient``.
        default_headers: Additional HTTP headers for project OpenAI requests.
        env_file_path: Path to .env file for settings.
        env_file_encoding: Encoding for .env file.
    """

    INJECTABLE: ClassVar[set[str]] = {"project_client"}

    def __init__(
        self,
        *,
        model: str | None = None,
        endpoint: str | None = None,
        project_endpoint: str | None = None,
        project_client: AIProjectClient | None = None,
        api_key: str | SecretString | None = None,
        credential: AzureKeyCredential | AsyncTokenCredential | None = None,
        allow_preview: bool | None = None,
        default_headers: Mapping[str, str] | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a raw Foundry embedding client."""
        if project_endpoint is not None:
            project_endpoint = project_endpoint.strip() or None
        if endpoint is not None:
            endpoint = endpoint.strip() or None
        if (isinstance(api_key, str) and not api_key.strip()) or (
            isinstance(api_key, SecretString) and not api_key.get_secret_value().strip()
        ):
            api_key = None

        explicit_project_source = project_client is not None or project_endpoint is not None
        explicit_models_source = endpoint is not None or api_key is not None
        if explicit_project_source and explicit_models_source:
            raise ValueError(
                "Foundry project embedding configuration cannot be combined with Foundry Models "
                "'endpoint' or 'api_key' configuration."
            )

        settings = load_settings(
            FoundryEmbeddingSettings,
            env_prefix="FOUNDRY_",
            required_fields=["embedding_model"],
            project_endpoint=project_endpoint,
            models_endpoint=endpoint,
            models_api_key=api_key,
            embedding_model=model,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )

        self.model = settings["embedding_model"]  # type: ignore[reportTypedDictNotRequiredAccess]
        resolved_models_endpoint = settings.get("models_endpoint") or None
        resolved_project_endpoint = settings.get("project_endpoint") or None
        use_project_client = explicit_project_source or (
            not explicit_models_source and resolved_models_endpoint is None and resolved_project_endpoint is not None
        )

        self.project_client: AIProjectClient | None = project_client if use_project_client else None
        self._project_endpoint = resolved_project_endpoint if use_project_client else None
        self._project_credential = credential
        self._project_allow_preview = allow_preview
        self._project_default_headers = default_headers
        self._owns_project_client = False
        self._openai_client: AsyncOpenAI | None = None
        self.default_headers = (
            {key: value for key, value in default_headers.items() if key != USER_AGENT_KEY} if default_headers else None
        )

        if use_project_client:
            self._endpoint = str(self._ensure_openai_client().base_url)
        else:
            if not resolved_models_endpoint:
                raise ValueError(
                    "Either 'project_endpoint', 'project_client', or 'endpoint' is required. "
                    "Set a Foundry project endpoint via 'FOUNDRY_PROJECT_ENDPOINT' or a Foundry Models "
                    "endpoint via 'FOUNDRY_MODELS_ENDPOINT'."
                )
            openai_api_key: str | Callable[[], Awaitable[str]]
            if isinstance(credential, AzureKeyCredential):
                openai_api_key = credential.key
            elif credential is not None:
                openai_api_key = _token_provider(credential)
            elif models_api_key := settings.get("models_api_key"):
                openai_api_key = models_api_key.get_secret_value()
            else:
                raise ValueError("Either 'api_key' or 'credential' must be provided for a Foundry Models endpoint.")

            from openai import AsyncOpenAI

            self._openai_client = AsyncOpenAI(
                base_url=_get_models_openai_base_url(resolved_models_endpoint),
                api_key=openai_api_key,
                default_headers=self.default_headers,
                http_client=create_foundry_feature_usage_http_client(),
            )
            self._endpoint = str(self._openai_client.base_url)

        super().__init__(additional_properties=additional_properties)

    async def close(self) -> None:
        """Close the underlying SDK clients and release resources."""
        if self._openai_client is not None:
            with suppress(Exception):
                await self._openai_client.close()
        if self._owns_project_client and self.project_client is not None:
            with suppress(Exception):
                await self.project_client.close()

    async def __aenter__(self) -> RawFoundryEmbeddingClient[FoundryEmbeddingOptionsT]:
        """Enter the async context manager."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Exit the async context manager and close clients."""
        await self.close()

    def service_url(self) -> str:
        """Get the URL of the service."""
        return self._endpoint

    def _ensure_openai_client(self) -> AsyncOpenAI:
        """Return the project text transport, initializing it from retained settings when needed."""
        if self._openai_client is not None:
            return self._openai_client
        project_client = self.project_client
        if project_client is None:
            if not self._project_endpoint:
                raise ValueError(
                    "Foundry project endpoint is required. Set via 'project_endpoint' parameter "
                    "or 'FOUNDRY_PROJECT_ENDPOINT' environment variable."
                )
            if self._project_credential is None:
                raise ValueError("Azure credential is required when using project_endpoint without a project_client.")
            if isinstance(self._project_credential, AzureKeyCredential):
                raise ValueError("A token credential is required when using a Foundry project endpoint.")

            from azure.ai.projects.aio import AIProjectClient

            project_client_kwargs: dict[str, Any] = {
                "endpoint": self._project_endpoint,
                "credential": self._project_credential,
                "per_retry_policies": [create_feature_usage_policy()],
            }
            if IS_TELEMETRY_ENABLED:
                project_client_kwargs["user_agent"] = get_user_agent()
            if self._project_allow_preview is not None:
                project_client_kwargs["allow_preview"] = self._project_allow_preview
            project_client = AIProjectClient(**project_client_kwargs)
            self.project_client = project_client
            self._owns_project_client = True

        openai_kwargs: dict[str, Any] = {}
        if self._project_default_headers:
            openai_kwargs["default_headers"] = self._project_default_headers
        if self._owns_project_client:
            openai_kwargs["http_client"] = create_foundry_feature_usage_http_client()

        openai_client = project_client.get_openai_client(**openai_kwargs)
        openai_client.base_url = _get_openai_model_base_url(str(openai_client.base_url))
        self._openai_client = openai_client
        return openai_client

    async def get_embeddings(
        self,
        values: Sequence[Content | str],
        *,
        options: FoundryEmbeddingOptionsT | None = None,
    ) -> GeneratedEmbeddings[list[float], FoundryEmbeddingOptionsT]:
        """Generate embeddings for text inputs.

        Args:
            values: A sequence of text strings or text ``Content`` instances.
            options: Optional embedding generation options.

        Returns:
            Generated embeddings with usage metadata, in the same order as the input.

        Raises:
            ValueError: If model is not provided, or an image or other unsupported input is encountered.
                Image embeddings are available through ``CohereFoundryEmbeddingClient`` in
                ``agent-framework-cohere``.
        """
        if not values:
            return GeneratedEmbeddings([], options=options)

        text_inputs: list[str] = []
        for idx, value in enumerate(values):
            if isinstance(value, str):
                text_inputs.append(value)
            elif isinstance(value, Content):
                if value.type == "text" and value.text is not None:
                    text_inputs.append(value.text)
                elif _is_image_content(value):
                    raise ValueError(
                        f"Image Content at index {idx} is not supported by FoundryEmbeddingClient. "
                        "Use CohereFoundryEmbeddingClient from the agent-framework-cohere package "
                        "for multimodal Cohere embedding models deployed in Foundry."
                    )
                else:
                    raise ValueError(
                        f"Unsupported Content type '{value.type}' with media_type "
                        f"'{value.media_type}' at index {idx}. Expected text content."
                    )
            else:
                raise ValueError(f"Unsupported input type {type(value).__name__} at index {idx}.")

        opts: dict[str, Any] = dict(options) if options else {}
        if not (text_model := opts.get("model") or self.model):
            raise ValueError("A model is required, either in the client or options.")
        mark_feature_used(FeatureIndex.FOUNDRY_EMBEDDING)

        openai_kwargs: dict[str, Any] = {
            "input": text_inputs,
            "model": text_model,
        }
        if dimensions := opts.get("dimensions"):
            openai_kwargs["dimensions"] = dimensions
        if encoding_format := opts.get("encoding_format"):
            openai_kwargs["encoding_format"] = encoding_format

        extra_body = dict(opts.get("extra_parameters") or {})
        if input_type := opts.get("input_type"):
            extra_body["input_type"] = input_type
        if extra_body:
            openai_kwargs["extra_body"] = extra_body

        openai_response = await self._ensure_openai_client().embeddings.create(**openai_kwargs)
        encoding = openai_kwargs.get("encoding_format", "float")
        embeddings: list[Embedding[list[float]]] = []
        for item in sorted(openai_response.data, key=lambda value: value.index):
            if encoding == "base64" and isinstance(item.embedding, str):
                # base64.b64decode raises binascii.Error for bad padding/alphabet and
                # UnicodeEncodeError for non-ASCII input; both are ValueError subclasses.
                try:
                    raw = base64.b64decode(item.embedding)
                except ValueError as exc:
                    raise IntegrationInvalidResponseException(
                        f"The base64 embedding returned for input index {item.index} could not be decoded: {exc}"
                    ) from exc
                if len(raw) % 4 != 0:
                    # struct.unpack would fail with a bare "unpack requires a buffer of N bytes",
                    # which says nothing about which input broke or why.
                    raise IntegrationInvalidResponseException(
                        f"The base64 embedding returned for input index {item.index} decoded to "
                        f"{len(raw)} bytes, which is not a multiple of the 4 bytes a float32 value occupies."
                    )
                vector = list(struct.unpack(f"<{len(raw) // 4}f", raw))
            else:
                vector = [float(value) for value in item.embedding]
            embeddings.append(
                Embedding(
                    vector=vector,
                    dimensions=len(vector),
                    model=openai_response.model or text_model,
                )
            )
        usage_details: UsageDetails = {}
        if openai_response.usage:
            usage_details["input_token_count"] = openai_response.usage.prompt_tokens
            usage_details["total_token_count"] = openai_response.usage.total_tokens
        return GeneratedEmbeddings(embeddings, options=options, usage=usage_details)


class FoundryEmbeddingClient(
    EmbeddingTelemetryLayer[Content | str, list[float], FoundryEmbeddingOptionsT],
    RawFoundryEmbeddingClient[FoundryEmbeddingOptionsT],
    Generic[FoundryEmbeddingOptionsT],
):
    """Foundry embedding client with telemetry support.

    Supports text embedding deployments through a Foundry project or a Foundry
    Models endpoint, using the resource's OpenAI-compatible ``/openai/v1`` route.
    For multimodal Cohere embedding models, use ``CohereFoundryEmbeddingClient``
    from ``agent-framework-cohere``.

    Keyword Args:
        model: The text embedding model (e.g. "text-embedding-3-small").
            Can also be set via environment variable FOUNDRY_EMBEDDING_MODEL.
        project_endpoint: The Foundry project endpoint URL used for OpenAI
            embedding deployments. Can also be set via environment variable
            FOUNDRY_PROJECT_ENDPOINT.
        project_client: An existing ``AIProjectClient``.
        endpoint: The Foundry Models endpoint URL. Requests are sent to the
            resource's ``/openai/v1`` route. Can also be set via environment
            variable FOUNDRY_MODELS_ENDPOINT.
        api_key: API key for authentication.
            Can also be set via environment variable FOUNDRY_MODELS_API_KEY.
        credential: Async Azure credential.
        allow_preview: Enables preview opt-in on an internally created
            ``AIProjectClient``.
        default_headers: Additional HTTP headers for project OpenAI requests.
        otel_provider_name: Override for the OpenTelemetry provider name.
        env_file_path: Path to .env file for settings.
        env_file_encoding: Encoding for .env file.

    Examples:
        .. code-block:: python

            from agent_framework_foundry import FoundryEmbeddingClient

            # OpenAI embedding deployment in a Foundry project
            # Set FOUNDRY_PROJECT_ENDPOINT=https://your-resource.services.ai.azure.com/api/projects/your-project
            # Set FOUNDRY_EMBEDDING_MODEL=text-embedding-3-small
            client = FoundryEmbeddingClient(credential=azure_credential)

            # Foundry Models endpoint, using the resource's /openai/v1 route
            # Set FOUNDRY_MODELS_ENDPOINT=https://your-resource.services.ai.azure.com
            # Set FOUNDRY_MODELS_API_KEY=your-key
            models_client = FoundryEmbeddingClient()

            result = await client.get_embeddings(["Hello, world!"])
    """

    OTEL_PROVIDER_NAME: ClassVar[str] = "azure.ai.foundry"

    def __init__(
        self,
        *,
        model: str | None = None,
        endpoint: str | None = None,
        project_endpoint: str | None = None,
        project_client: AIProjectClient | None = None,
        api_key: str | SecretString | None = None,
        credential: AzureKeyCredential | AsyncTokenCredential | None = None,
        allow_preview: bool | None = None,
        default_headers: Mapping[str, str] | None = None,
        otel_provider_name: str | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a Foundry embedding client."""
        super().__init__(
            model=model,
            endpoint=endpoint,
            project_endpoint=project_endpoint,
            project_client=project_client,
            api_key=api_key,
            credential=credential,
            allow_preview=allow_preview,
            default_headers=default_headers,
            additional_properties=additional_properties,
            otel_provider_name=otel_provider_name,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
