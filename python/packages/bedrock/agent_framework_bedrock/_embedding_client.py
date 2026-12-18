# Copyright (c) Microsoft. All rights reserved.
# type: ignore
# Because the Bedrock client does not have typing, we are ignoring type issues in this module.
from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Sequence
from typing import Any, ClassVar, Generic, TypedDict

from agent_framework import (
    BaseEmbeddingClient,
    Embedding,
    EmbeddingGenerationOptions,
    GeneratedEmbeddings,
    SecretString,
    UsageDetails,
    load_settings,
)
from agent_framework._telemetry import get_user_agent, mark_feature_used
from agent_framework.observability import EmbeddingTelemetryLayer
from boto3.session import Session as Boto3Session
from botocore.client import BaseClient
from botocore.config import Config as BotoConfig

from ._feature_usage import FeatureIndex

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover
if sys.version_info >= (3, 12):
    from typing import override  # pragma: no cover
else:
    from typing_extensions import override  # pragma: no cover


logger = logging.getLogger("agent_framework.bedrock")
DEFAULT_REGION = "us-east-1"


class BedrockEmbeddingSettings(TypedDict, total=False):
    """Bedrock embedding settings."""

    region: str | None
    embedding_model: str | None
    access_key: SecretString | None
    secret_key: SecretString | None
    session_token: SecretString | None


class BedrockEmbeddingOptions(EmbeddingGenerationOptions, total=False):
    """Bedrock-specific embedding options.

    Extends EmbeddingGenerationOptions with Bedrock-specific fields.

    Examples:
        .. code-block:: python

            from agent_framework_bedrock import BedrockEmbeddingOptions

            options: BedrockEmbeddingOptions = {
                "model": "amazon.titan-embed-text-v2:0",
                "dimensions": 1024,
                "normalize": True,
            }
    """

    normalize: bool


BedrockEmbeddingOptionsT = TypeVar(
    "BedrockEmbeddingOptionsT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="BedrockEmbeddingOptions",
    covariant=True,
)


class RawBedrockEmbeddingClient(
    BaseEmbeddingClient[str, list[float], BedrockEmbeddingOptionsT],
    Generic[BedrockEmbeddingOptionsT],
):
    """Raw Bedrock embedding client without telemetry.

    Keyword Args:
        model: The Bedrock embedding model ID (e.g. "amazon.titan-embed-text-v2:0").
            Can also be set via environment variable BEDROCK_EMBEDDING_MODEL.
        region: AWS region. If not set, the region of ``boto3_session`` is used, then the
            BEDROCK_REGION env var. Without a session the regular Boto3 configuration/loading
            applies (which may include other env vars, config files, or instance metadata).
            Falls back to us-east-1. A supplied ``client`` keeps its own region.
        access_key: AWS access key for manual credential injection.
        secret_key: AWS secret key paired with access_key.
        session_token: AWS session token for temporary credentials.
        client: Preconfigured Bedrock runtime client.
        boto3_session: Custom boto3 session used to build the runtime client.
        env_file_path: Path to .env file for settings.
        env_file_encoding: Encoding for .env file.
    """

    def __init__(
        self,
        *,
        region: str | None = None,
        model: str | None = None,
        access_key: str | SecretString | None = None,
        secret_key: str | SecretString | None = None,
        session_token: str | SecretString | None = None,
        client: BaseClient | None = None,
        boto3_session: Boto3Session | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a raw Bedrock embedding client."""
        settings = load_settings(
            BedrockEmbeddingSettings,
            env_prefix="BEDROCK_",
            required_fields=["embedding_model"],
            region=region,
            embedding_model=model,
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
        resolved_region = settings.get("region") or DEFAULT_REGION

        self._owns_client = client is None
        # Set as soon as close() is requested: the owned runtime client rejects
        # further requests from then on, even while its teardown is still queued.
        self._close_requested = False
        # The teardown itself. It is tracked apart from the request gate so that
        # a cancelled caller cannot drop a close that has not run yet, and every
        # later close() waits for that same attempt and sees its outcome.
        self._close_task: asyncio.Task[None] | None = None
        # SDK calls that are queued or running. Clearing the connection pools while
        # one of them is still in flight lets it open a new connection afterwards that
        # no later close() would clear, so the teardown waits for this set to empty.
        self._sdk_calls: set[asyncio.Task[Any]] = set()
        if client:
            self._bedrock_client = client
            client_region = getattr(getattr(client, "meta", None), "region_name", None)
            if isinstance(client_region, str):
                resolved_region = client_region
        else:
            if not boto3_session:
                session_kwargs: dict[str, Any] = {}
                if settings_region := settings.get("region"):
                    session_kwargs["region_name"] = settings_region
                if (access_key := settings.get("access_key")) and (secret_key := settings.get("secret_key")):
                    session_kwargs["aws_access_key_id"] = access_key.get_secret_value()
                    session_kwargs["aws_secret_access_key"] = secret_key.get_secret_value()
                if session_token := settings.get("session_token"):
                    session_kwargs["aws_session_token"] = session_token.get_secret_value()
                boto3_session = Boto3Session(**session_kwargs)
            resolved_region = region or boto3_session.region_name or settings.get("region") or DEFAULT_REGION
            self._bedrock_client = boto3_session.client(
                "bedrock-runtime",
                region_name=resolved_region,
                config=BotoConfig(user_agent_extra=get_user_agent()),
            )

        self.model: str = settings["embedding_model"]  # type: ignore[assignment]
        self.region = resolved_region
        super().__init__(additional_properties=additional_properties)

    @override
    async def close(self) -> None:
        """Close the owned runtime connection without closing caller-owned sessions.

        Closing a botocore client only clears its connection pools; a later call
        would open new ones that a repeated ``close()`` then skips. The owned
        client therefore rejects further requests as soon as ``close()`` is
        requested, and the pools are cleared only once the calls already made
        have returned, including those a failed or cancelled batch left behind.
        Whether the teardown has been carried out is tracked separately: it
        runs in its own task, so cancelling a caller leaves a close that is
        still waiting in place, and every later ``close()`` waits for that same
        attempt and raises if it failed rather than reporting success. Only a
        teardown that was itself cancelled before reaching the SDK is started
        again.
        """
        if not self._owns_client:
            return
        self._close_requested = True
        if self._close_task is None or self._close_task.cancelled():
            self._close_task = asyncio.get_running_loop().create_task(self._close_runtime_client())
        await asyncio.shield(self._close_task)

    async def _close_runtime_client(self) -> None:
        """Wait for the owned SDK calls to return, then clear the connection pools."""
        while self._sdk_calls:
            # asyncio.wait leaves the calls in place if this teardown itself is cancelled.
            await asyncio.wait(tuple(self._sdk_calls))
        await asyncio.to_thread(self._bedrock_client.close)

    def _raise_if_closed(self) -> None:
        """Reject a request made after ``close()`` was requested on the owned client."""
        if self._close_requested:
            raise RuntimeError(
                "The Bedrock runtime client owned by this embedding client is closed. "
                "Create a new client to send more requests."
            )

    def _forget_sdk_call(self, call: asyncio.Task[Any]) -> None:
        """Stop tracking a finished SDK call and take over its exception if nobody awaits it."""
        self._sdk_calls.discard(call)
        if not call.cancelled():
            call.exception()

    async def _invoke_model(self, request: dict[str, Any]) -> Any:
        """Run one SDK call in a task that is tracked until its thread has returned.

        Cancelling ``asyncio.to_thread`` directly drops a call that is still queued and
        forgets one whose thread keeps running, so ``close()`` could no longer account
        for it. The task is therefore shielded from its waiter; a batch item that is
        cancelled stops waiting, while the call stays tracked until it is done.
        """
        call = asyncio.create_task(asyncio.to_thread(self._bedrock_client.invoke_model, **request))
        self._sdk_calls.add(call)
        call.add_done_callback(self._forget_sdk_call)
        return await asyncio.shield(call)

    def service_url(self) -> str:
        """Get the URL of the service."""
        return str(self._bedrock_client.meta.endpoint_url)

    async def get_embeddings(
        self,
        values: Sequence[str],
        *,
        options: BedrockEmbeddingOptionsT | None = None,
    ) -> GeneratedEmbeddings[list[float], BedrockEmbeddingOptionsT]:
        """Call the Bedrock invoke_model API for embeddings.

        Uses the Amazon Titan Embeddings model format. Each value is embedded
        individually since Titan's invoke_model API accepts one input at a time.

        Args:
            values: The text values to generate embeddings for.
            options: Optional embedding generation options.

        Returns:
            Generated embeddings with usage metadata.

        Raises:
            ValueError: If model is not provided or values is empty.
            RuntimeError: If the runtime client owned by this instance has been closed.
        """
        self._raise_if_closed()
        if not values:
            return GeneratedEmbeddings([], options=options)

        opts: dict[str, Any] = dict(options) if options else {}
        model = opts.get("model") or self.model
        if not model:
            raise ValueError("model is required")

        mark_feature_used(FeatureIndex.BEDROCK)
        embedding_results = await asyncio.gather(
            *(self._generate_embedding_for_text(opts, model, text) for text in values)
        )
        embeddings: list[Embedding[list[float]]] = []
        total_input_tokens = 0
        for embedding, input_tokens in embedding_results:
            embeddings.append(embedding)
            total_input_tokens += input_tokens

        usage_dict: UsageDetails | None = None
        if total_input_tokens > 0:
            usage_dict = {"input_token_count": total_input_tokens}

        return GeneratedEmbeddings(embeddings, options=options, usage=usage_dict)

    async def _generate_embedding_for_text(
        self,
        opts: dict[str, Any],
        model: str,
        text: str,
    ) -> tuple[Embedding[list[float]], int]:
        # A batch item can get its first step after close() was requested.
        self._raise_if_closed()
        body: dict[str, Any] = {"inputText": text}
        if dimensions := opts.get("dimensions"):
            body["dimensions"] = dimensions
        if (normalize := opts.get("normalize")) is not None:
            body["normalize"] = normalize

        response = await self._invoke_model({
            "modelId": model,
            "contentType": "application/json",
            "accept": "application/json",
            "body": json.dumps(body),
        })
        response_body = json.loads(response["body"].read())
        embedding = Embedding(
            vector=response_body["embedding"],
            dimensions=len(response_body["embedding"]),
            model=model,
        )
        input_tokens = int(response_body.get("inputTextTokenCount", 0))
        return embedding, input_tokens


class BedrockEmbeddingClient(
    EmbeddingTelemetryLayer[str, list[float], BedrockEmbeddingOptionsT],
    RawBedrockEmbeddingClient[BedrockEmbeddingOptionsT],
    Generic[BedrockEmbeddingOptionsT],
):
    """Bedrock embedding client with telemetry support.

    Uses the Amazon Titan Embeddings model via Bedrock's invoke_model API.

    Keyword Args:
        model: The Bedrock embedding model ID (e.g. "amazon.titan-embed-text-v2:0").
            Can also be set via environment variable BEDROCK_EMBEDDING_MODEL.
        region: AWS region. If not set, the region of ``boto3_session`` is used, then the
            environment variable BEDROCK_REGION, or without a session the regular Boto3
            configuration. Defaults to "us-east-1". A supplied ``client`` keeps its own region.
        access_key: AWS access key for manual credential injection.
        secret_key: AWS secret key paired with access_key.
        session_token: AWS session token for temporary credentials.
        client: Preconfigured Bedrock runtime client.
        boto3_session: Custom boto3 session used to build the runtime client.
        env_file_path: Path to .env file for settings.
        env_file_encoding: Encoding for .env file.

    Examples:
        .. code-block:: python

            from agent_framework_bedrock import BedrockEmbeddingClient

            # Using default AWS credentials
            client = BedrockEmbeddingClient(
                model="amazon.titan-embed-text-v2:0",
            )

            # Generate embeddings
            result = await client.get_embeddings(["Hello, world!"])
            print(result[0].vector)
    """

    OTEL_PROVIDER_NAME: ClassVar[str] = "aws.bedrock"

    def __init__(
        self,
        *,
        region: str | None = None,
        model: str | None = None,
        access_key: str | SecretString | None = None,
        secret_key: str | SecretString | None = None,
        session_token: str | SecretString | None = None,
        client: BaseClient | None = None,
        boto3_session: Boto3Session | None = None,
        otel_provider_name: str | None = None,
        additional_properties: dict[str, Any] | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a Bedrock embedding client."""
        super().__init__(
            region=region,
            model=model,
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            client=client,
            boto3_session=boto3_session,
            additional_properties=additional_properties,
            otel_provider_name=otel_provider_name,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
