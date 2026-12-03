# Copyright (c) Microsoft. All rights reserved.

import asyncio
import os
from pathlib import Path

from agent_framework import Content
from dotenv import load_dotenv

from agent_framework_cohere import CohereEmbeddingClient, CohereFoundryEmbeddingClient

load_dotenv()

"""
Generate multimodal embeddings with Cohere models.

The sample embeds text, an image, and combined text-and-image inputs. It uses
the Cohere API when ``COHERE_API_KEY`` is set. Otherwise, it uses a Cohere model
deployed in Microsoft Foundry.

Cohere API:
    - COHERE_API_KEY: Your Cohere API key.
    - COHERE_EMBEDDING_MODEL: Optional, defaults to embed-v4.0.

Microsoft Foundry:
    - COHERE_FOUNDRY_RESOURCE: Your Foundry resource name, or COHERE_FOUNDRY_BASE_URL.
    - COHERE_FOUNDRY_API_KEY: Your Foundry API key.
    - COHERE_EMBEDDING_MODEL: Your Cohere embedding deployment, for example embed-v-4-0.
"""

SAMPLE_IMAGE = Path(__file__).parents[3] / "samples" / "shared" / "sample_assets" / "sample_image.jpg"


def create_client() -> CohereEmbeddingClient | CohereFoundryEmbeddingClient:
    """Create a Cohere API client or a Foundry client from the environment."""
    if os.getenv("COHERE_API_KEY"):
        return CohereEmbeddingClient(model=os.getenv("COHERE_EMBEDDING_MODEL", "embed-v4.0"))
    return CohereFoundryEmbeddingClient()


async def main() -> None:
    """Embed text, an image, and a combined text-and-image input."""
    image = Content.from_data(data=SAMPLE_IMAGE.read_bytes(), media_type="image/jpeg")

    async with create_client() as client:
        # 1. Embed text and an image in one request.
        result = await client.get_embeddings(["A photo of a house", image])
        for embedding in result:
            print(f"Dimensions: {embedding.dimensions}, first values: {embedding.vector[:3]}")

        # 2. Embed text and an image together as one fused input.
        fused = await client.get_embeddings([[Content.from_text("A house with a garden"), image]])
        print(f"Fused embedding dimensions: {fused[0].dimensions}")

        # 3. Embed a search query with a reduced output dimension.
        query = await client.get_embeddings(
            ["Which image shows a house?"],
            options={"input_type": "search_query", "dimensions": 256},
        )
        print(f"Query embedding dimensions: {query[0].dimensions}")
        print(f"Usage: {query.usage}")


if __name__ == "__main__":
    asyncio.run(main())

"""
Sample output:
Dimensions: 1536, first values: [0.012, -0.034, 0.051]
Dimensions: 1536, first values: [0.027, -0.011, 0.043]
Fused embedding dimensions: 1536
Query embedding dimensions: 256
Usage: {'input_token_count': 8}
"""
