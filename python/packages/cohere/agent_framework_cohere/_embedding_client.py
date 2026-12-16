# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from typing import Any, ClassVar, Generic, Literal, NoReturn, TypedDict

import httpx
from agent_framework import (
    BaseEmbeddingClient,
    Content,
    Embedding,
    EmbeddingGenerationOptions,
    GeneratedEmbeddings,
    UsageDetails,
    load_settings,
)
from agent_framework._settings import SecretString
from agent_framework._telemetry import IS_TELEMETRY_ENABLED, USER_AGENT_KEY, get_user_agent, mark_feature_used
from agent_framework.exceptions import (
    IntegrationException,
    IntegrationInvalidAuthException,
    IntegrationInvalidRequestException,
    IntegrationInvalidResponseException,
)
from agent_framework.observability import EmbeddingTelemetryLayer
from cohere import AsyncClientV2, EmbedContent, EmbedImageUrl, EmbedInput, ImageUrlEmbedContent, TextEmbedContent
from cohere.core.api_error import ApiError

from ._feature_usage import FeatureIndex

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover


COHERE_API_BASE_URL = "https://api.cohere.com"
COHERE_MAX_INPUTS_PER_REQUEST = 96

CohereEmbeddingInput = Content | str | Sequence[Content | str]
"""One embedding input.

A ``str`` or text ``Content`` is embedded as text. An image ``Content`` (``data`` or ``uri`` with an
``image/*`` media type) is embedded as an image. A sequence of these parts is embedded as one
combined multimodal input that produces a single vector.
"""

CohereApiKeyProvider = Callable[[], str]


class CohereEmbeddingOptions(EmbeddingGenerationOptions, total=False):
    """Cohere-specific embedding options.

    ``dimensions`` is sent as Cohere's ``output_dimension``. Embed v4 and newer models support it.

    Examples:
        .. code-block:: python

            from agent_framework_cohere import CohereEmbeddingOptions

            options: CohereEmbeddingOptions = {
                "input_type": "search_query",
                "dimensions": 1024,
            }
    """

    input_type: Literal["search_document", "search_query", "classification", "clustering", "image"]
    """How the vectors are used. Defaults to ``"search_document"``."""

    truncate: Literal["NONE", "START", "END"]
    """How inputs over the model's token limit are handled."""

    max_tokens: int
    """The maximum number of tokens embedded per input."""


CohereEmbeddingOptionsT = TypeVar(
    "CohereEmbeddingOptionsT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="CohereEmbeddingOptions",
    covariant=True,
)


class CohereEmbeddingSettings(TypedDict, total=False):
    """Cohere embedding settings.

    Fields:
        api_key: Cohere API key. Resolved from ``COHERE_API_KEY``.
        embedding_model: Embedding model name. Resolved from ``COHERE_EMBEDDING_MODEL``.
        base_url: Optional base URL override. Resolved from ``COHERE_BASE_URL``.
    """

    api_key: SecretString | None
    embedding_model: str | None
    base_url: str | None


def _create_http_client(*, auth: httpx.Auth | None = None) -> httpx.AsyncClient:
    """Create an HTTP client that adds the Agent Framework user agent to every request.

    ``AsyncClientV2`` does not accept custom headers, so the user agent is set by a request hook.
    """

    async def _add_user_agent(request: httpx.Request) -> None:  # ruff: ignore[unused-async] - httpx.AsyncClient hooks must be async
        if not IS_TELEMETRY_ENABLED:
            return
        sdk_user_agent = request.headers.get(USER_AGENT_KEY)
        user_agent = get_user_agent()
        request.headers[USER_AGENT_KEY] = f"{user_agent} {sdk_user_agent}" if sdk_user_agent else user_agent

    return httpx.AsyncClient(timeout=300, follow_redirects=True, auth=auth, event_hooks={"request": [_add_user_agent]})


def create_cohere_client(
    *, api_key: str | CohereApiKeyProvider, base_url: str, auth: httpx.Auth | None = None
) -> AsyncClientV2:
    """Create a Cohere ``AsyncClientV2`` that the embedding client owns."""
    return AsyncClientV2(
        api_key=api_key,
        base_url=base_url,
        client_name="agent-framework",
        httpx_client=_create_http_client(auth=auth),
    )


def _to_content_part(value: Content | str, index: int) -> EmbedContent:
    if isinstance(value, str):
        return TextEmbedContent(text=value)
    if not isinstance(value, Content):
        raise ValueError(f"Unsupported input type {type(value).__name__} at index {index}.")
    if value.type == "text" and value.text is not None:
        return TextEmbedContent(text=value.text)
    if value.type in ("data", "uri") and value.media_type and value.media_type.startswith("image/"):
        if not value.uri or not value.uri.startswith("data:"):
            raise ValueError(
                f"Image Content at index {index} must be a base64 data URI. "
                "Use Content.from_data() to embed image bytes."
            )
        return ImageUrlEmbedContent(image_url=EmbedImageUrl(url=value.uri))
    raise ValueError(
        f"Unsupported Content type '{value.type}' with media_type '{value.media_type}' at index {index}. "
        "Expected text content or image content (media_type starting with 'image/')."
    )


def _to_embed_input(value: CohereEmbeddingInput, index: int) -> EmbedInput:
    if isinstance(value, (str, Content)):
        return EmbedInput(content=[_to_content_part(value, index)])
    if not isinstance(value, Sequence):
        raise ValueError(f"Unsupported input type {type(value).__name__} at index {index}.")
    parts = [_to_content_part(part, index) for part in value]
    if not parts:
        raise ValueError(f"The combined input at index {index} has no parts.")
    return EmbedInput(content=parts)


class RawCohereEmbeddingClient(
    BaseEmbeddingClient[CohereEmbeddingInput, list[float], CohereEmbeddingOptionsT],
    Generic[CohereEmbeddingOptionsT],
):
    """Raw Cohere embedding client without telemetry.

    Uses the Cohere v2 embed API through the official ``cohere`` SDK. Text, image, and combined
    text-and-image inputs are supported, so multimodal models such as ``embed-v4.0`` can place
    them in one vector space.

    Keyword Args:
        model: The Cohere embedding model (e.g. "embed-v4.0").
            Can also be set via environment variable ``COHERE_EMBEDDING_MODEL``.
        api_key: Cohere API key. Defaults to the ``COHERE_API_KEY`` environment variable.
        base_url: Optional base URL override. Defaults to the ``COHERE_BASE_URL`` environment variable,
            or the Cohere API. Ignored when ``client`` is provided.
        client: Optional pre-configured ``cohere.AsyncClientV2``. When provided, ``api_key`` is not
            required, and the client is not closed by ``close()``.
        additional_properties: Additional properties stored on the client instance.
        env_file_path: Path to ``.env`` file for settings.
        env_file_encoding: Encoding for ``.env`` file.
    """

    INJECTABLE: ClassVar[set[str]] = {"client"}

    def __init__(
        self,
        *,
        model: str | None = None,
        api_key: str | SecretString | None = None,
        base_url: str | None = None,
        client: AsyncClientV2 | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a raw Cohere embedding client."""
        settings = load_settings(
            CohereEmbeddingSettings,
            env_prefix="COHERE_",
            required_fields=["embedding_model"] if client is not None else ["embedding_model", "api_key"],
            api_key=api_key,
            embedding_model=model,
            base_url=base_url,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
        self.model: str = settings["embedding_model"]  # type: ignore[assignment]
        self._owns_client = client is None
        if client is None:
            api_key_secret = settings.get("api_key")
            self.base_url = settings.get("base_url") or COHERE_API_BASE_URL
            client = create_cohere_client(
                api_key=api_key_secret.get_secret_value(),  # type: ignore[union-attr]
                base_url=self.base_url,
            )
        else:
            self.base_url = client._client_wrapper.get_base_url()  # type: ignore[reportPrivateUsage]
        self.client = client
        super().__init__(additional_properties=additional_properties)

    async def close(self) -> None:
        """Close the internally created Cohere SDK client."""
        if self._owns_client:
            await self.client._client_wrapper.httpx_client.httpx_client.aclose()  # type: ignore[reportPrivateUsage]

    async def __aenter__(self) -> RawCohereEmbeddingClient[CohereEmbeddingOptionsT]:
        """Enter the async context manager."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Exit the async context manager and close the owned client."""
        await self.close()

    def service_url(self) -> str:
        """Get the URL of the service."""
        return self.base_url

    @staticmethod
    def _raise_api_error(ex: ApiError) -> NoReturn:
        status_code = ex.status_code
        message = f"Cohere embeddings request failed with status {status_code}: {str(ex.body)[:2000]}"
        if status_code in (401, 403):
            raise IntegrationInvalidAuthException(message, inner_exception=ex) from ex
        if status_code is not None and 400 <= status_code < 500:
            raise IntegrationInvalidRequestException(message, inner_exception=ex) from ex
        raise IntegrationException(message, inner_exception=ex) from ex

    async def get_embeddings(
        self,
        values: Sequence[CohereEmbeddingInput],
        *,
        options: CohereEmbeddingOptionsT | None = None,
    ) -> GeneratedEmbeddings[list[float], CohereEmbeddingOptionsT]:
        """Generate embeddings with the Cohere v2 embed API.

        Args:
            values: The inputs to embed. Each value is a ``str``, a text or image ``Content``,
                or a sequence of those parts that is embedded as one combined input.
            options: Optional embedding generation options.

        Returns:
            One float embedding per input, in input order, with usage metadata.

        Raises:
            ValueError: If no model is configured, or an input is not text or image content.
            IntegrationInvalidAuthException: If Cohere rejects the configured credentials.
            IntegrationInvalidRequestException: If Cohere rejects the request.
            IntegrationInvalidResponseException: If Cohere returns an invalid response.
            IntegrationException: If the request fails for another reason.
        """
        if not values:
            return GeneratedEmbeddings([], options=options)

        opts: dict[str, Any] = dict(options) if options else {}
        model = opts.get("model") or self.model
        if not model:
            raise ValueError("model is required")
        inputs = [_to_embed_input(value, index) for index, value in enumerate(values)]

        mark_feature_used(FeatureIndex.COHERE)
        request: dict[str, Any] = {
            "model": model,
            "input_type": opts.get("input_type") or "search_document",
            "embedding_types": ["float"],
        }
        if dimensions := opts.get("dimensions"):
            request["output_dimension"] = dimensions
        if truncate := opts.get("truncate"):
            request["truncate"] = truncate
        if max_tokens := opts.get("max_tokens"):
            request["max_tokens"] = max_tokens

        vectors: list[list[float]] = []
        input_tokens: int | None = None
        image_tokens: int | None = None
        for start in range(0, len(inputs), COHERE_MAX_INPUTS_PER_REQUEST):
            batch = inputs[start : start + COHERE_MAX_INPUTS_PER_REQUEST]
            try:
                response = await self.client.embed(**request, inputs=batch)
            except ApiError as ex:
                self._raise_api_error(ex)
            except Exception as ex:
                raise IntegrationException(f"Cohere embeddings request failed: {ex}", inner_exception=ex) from ex

            batch_vectors = response.embeddings.float_ if response.embeddings else None
            if batch_vectors is None or len(batch_vectors) != len(batch):
                received = "no" if batch_vectors is None else str(len(batch_vectors))
                raise IntegrationInvalidResponseException(
                    f"Cohere returned {received} float embeddings for {len(batch)} inputs."
                )
            vectors.extend(batch_vectors)
            billed_units = response.meta.billed_units if response.meta else None
            if billed_units is not None:
                if billed_units.input_tokens is not None:
                    input_tokens = (input_tokens or 0) + int(billed_units.input_tokens)
                if billed_units.image_tokens is not None:
                    image_tokens = (image_tokens or 0) + int(billed_units.image_tokens)

        embeddings = [
            Embedding(vector=[float(value) for value in vector], dimensions=len(vector), model=model)
            for vector in vectors
        ]
        usage: UsageDetails | None = None
        if input_tokens is not None or image_tokens is not None:
            # Cohere bills text and image tokens separately; both are model input.
            usage = {"input_token_count": (input_tokens or 0) + (image_tokens or 0)}
        return GeneratedEmbeddings(embeddings, options=options, usage=usage or None)


class CohereEmbeddingClient(
    EmbeddingTelemetryLayer[CohereEmbeddingInput, list[float], CohereEmbeddingOptionsT],
    RawCohereEmbeddingClient[CohereEmbeddingOptionsT],
    Generic[CohereEmbeddingOptionsT],
):
    """Cohere embedding client with telemetry support.

    Keyword Args:
        model: The Cohere embedding model (e.g. "embed-v4.0").
            Can also be set via environment variable ``COHERE_EMBEDDING_MODEL``.
        api_key: Cohere API key. Defaults to the ``COHERE_API_KEY`` environment variable.
        base_url: Optional base URL override. Defaults to the ``COHERE_BASE_URL`` environment variable.
        client: Optional pre-configured ``cohere.AsyncClientV2``.
        otel_provider_name: Optional telemetry provider name override.
        additional_properties: Additional properties stored on the client instance.
        env_file_path: Path to ``.env`` file for settings.
        env_file_encoding: Encoding for ``.env`` file.

    Examples:
        .. code-block:: python

            from agent_framework import Content
            from agent_framework_cohere import CohereEmbeddingClient

            # Set COHERE_API_KEY and COHERE_EMBEDDING_MODEL=embed-v4.0
            async with CohereEmbeddingClient() as client:
                image = Content.from_data(data=image_bytes, media_type="image/png")
                result = await client.get_embeddings([
                    "A photo of a red bicycle",
                    image,
                    ["A product photo", image],  # one combined text-and-image vector
                ])
    """

    OTEL_PROVIDER_NAME: ClassVar[str] = "cohere"

    def __init__(
        self,
        *,
        model: str | None = None,
        api_key: str | SecretString | None = None,
        base_url: str | None = None,
        client: AsyncClientV2 | None = None,
        otel_provider_name: str | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a Cohere embedding client."""
        super().__init__(
            model=model,
            api_key=api_key,
            base_url=base_url,
            client=client,
            otel_provider_name=otel_provider_name,
            additional_properties=additional_properties,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
