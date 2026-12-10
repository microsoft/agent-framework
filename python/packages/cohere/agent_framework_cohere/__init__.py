# Copyright (c) Microsoft. All rights reserved.

import importlib.metadata

from ._embedding_client import (
    CohereEmbeddingClient,
    CohereEmbeddingInput,
    CohereEmbeddingOptions,
    CohereEmbeddingSettings,
    RawCohereEmbeddingClient,
)
from ._foundry_client import (
    CohereFoundryEmbeddingClient,
    CohereFoundrySettings,
    RawCohereFoundryEmbeddingClient,
)

try:
    __version__ = importlib.metadata.version(__name__)
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"  # Fallback for development mode

__all__ = [
    "CohereEmbeddingClient",
    "CohereEmbeddingInput",
    "CohereEmbeddingOptions",
    "CohereEmbeddingSettings",
    "CohereFoundryEmbeddingClient",
    "CohereFoundrySettings",
    "RawCohereEmbeddingClient",
    "RawCohereFoundryEmbeddingClient",
    "__version__",
]
