# Get Started with Microsoft Agent Framework Cohere

An alpha Cohere embedding integration for Microsoft Agent Framework. Please install this package:

```bash
pip install agent-framework-cohere --pre
```

and see the [README](https://github.com/microsoft/agent-framework/tree/main/python/README.md) for more information.

See the [Cohere samples](samples/README.md) for a runnable example.

## Embedding clients

The package has two embedding clients. Both use the Cohere v2 embed API through the official
[`cohere`](https://pypi.org/project/cohere/) SDK, and both accept text, images, and combined
text-and-image inputs.

| Client | Service |
|---|---|
| `CohereEmbeddingClient` | The Cohere API, or any Cohere-compatible endpoint |
| `CohereFoundryEmbeddingClient` | Cohere models deployed in Microsoft Foundry |

### Inputs

Each value passed to `get_embeddings` produces one vector:

- A `str` or text `Content` is embedded as text.
- An image `Content`, from `Content.from_data(...)` or a base64 `data:` URI with an `image/*`
  media type, is embedded as an image. Remote image URLs are not supported.
- A list of these parts is embedded as one combined input, for example a product photo with its
  description.

Embed v4 and newer accept text, images, and combined inputs in the same call. Embed v3 requires
`input_type="image"` and accepts one image per request, separate from text requests. Model limits are
enforced by the service; unsupported requests raise an integration error.

```python
from agent_framework import Content
from agent_framework_cohere import CohereEmbeddingClient

# Using environment variables (COHERE_API_KEY, COHERE_EMBEDDING_MODEL)
async with CohereEmbeddingClient(model="embed-v4.0") as client:
    image = Content.from_data(data=image_bytes, media_type="image/png")
    result = await client.get_embeddings([
        "A red bicycle",
        image,
        ["A red bicycle", image],
    ])
```

### Microsoft Foundry

`CohereFoundryEmbeddingClient` sends requests to the Foundry resource's
`https://<resource>.services.ai.azure.com/providers/cohere` route. Use the deployment name as the model.

For Microsoft Entra ID authentication, install `azure-identity` and `aiohttp`:

```bash
pip install azure-identity aiohttp
```

```python
from agent_framework_cohere import CohereFoundryEmbeddingClient
from azure.identity.aio import DefaultAzureCredential, get_bearer_token_provider

async with DefaultAzureCredential() as credential:
    token_provider = get_bearer_token_provider(credential, "https://cognitiveservices.azure.com/.default")
    async with CohereFoundryEmbeddingClient(
        model="embed-v-4-0",
        resource="my-foundry-resource",
        azure_ad_token_provider=token_provider,
    ) as client:
        result = await client.get_embeddings(["Hello, world!"])
```

Synchronous token providers run in a worker thread and must not require a running event loop. They
are serialized per client, so a synchronous provider shared across clients must be thread-safe.

### Configuration

| Environment Variable | Client | Description |
|---|---|---|
| `COHERE_EMBEDDING_MODEL` | Both | Embedding model or Foundry deployment name |
| `COHERE_API_KEY` | `CohereEmbeddingClient` | Cohere API key |
| `COHERE_BASE_URL` | `CohereEmbeddingClient` | Optional endpoint override |
| `COHERE_FOUNDRY_RESOURCE` | `CohereFoundryEmbeddingClient` | Foundry resource name |
| `COHERE_FOUNDRY_BASE_URL` | `CohereFoundryEmbeddingClient` | Full base URL, used instead of the resource name |
| `COHERE_FOUNDRY_API_KEY` | `CohereFoundryEmbeddingClient` | Foundry API key, used when no token provider is passed |

### Options

`CohereEmbeddingOptions` adds Cohere fields to the standard embedding options:

| Option | Values | Purpose |
|---|---|---|
| `input_type` | `"search_document"` (default), `"search_query"`, `"classification"`, `"clustering"`, `"image"` | How the vectors are used |
| `dimensions` | e.g. `256`, `512`, `1024`, `1536` | Sent as `output_dimension`; Embed v4 and newer |
| `truncate` | `"NONE"`, `"START"`, `"END"` | How over-long input is handled |
| `max_tokens` | `int` | Maximum tokens embedded per input |

For retrieval, embed stored documents with `input_type="search_document"` and search text with
`input_type="search_query"`.
