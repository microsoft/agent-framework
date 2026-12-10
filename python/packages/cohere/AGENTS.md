# Cohere Package (agent-framework-cohere)

Integration with Cohere for multimodal embedding generation.

## Implementation Notes

- The clients use the official `cohere` SDK `AsyncClientV2` and the v2 `embed` API with `inputs`,
  so one request can hold text, image, and combined text-and-image inputs. Each input produces one
  vector. Only `float` embeddings are requested.
- Images are sent as `image_url` parts. `Content.from_data` produces a data URI, which Cohere accepts
  directly.
- `AsyncClientV2` does not accept custom headers, so the Agent Framework user agent is added by an
  httpx request hook on the owned HTTP client when user-agent telemetry is enabled.
- `CohereFoundryEmbeddingClient` mirrors `AnthropicFoundryClient`: separate settings with
  `COHERE_FOUNDRY_*` variables, `resource` or `base_url`, and an API key or an asynchronous or
  synchronous Microsoft Entra token provider. An httpx authentication flow supplies bearer tokens
  without blocking the event loop.
- A client passed in by the caller is never closed by `close()`.

## Main Classes

- **`CohereEmbeddingClient`** - Embedding client for the Cohere API, with telemetry
- **`RawCohereEmbeddingClient`** - The same client without the telemetry layer
- **`CohereFoundryEmbeddingClient`** - Embedding client for Cohere models in Microsoft Foundry, with telemetry
- **`RawCohereFoundryEmbeddingClient`** - The Foundry client without the telemetry layer
- **`CohereEmbeddingOptions`** - Options TypedDict for Cohere-specific embedding parameters
- **`CohereEmbeddingSettings`** / **`CohereFoundrySettings`** - TypedDict settings

## Import Path

The package is alpha, so there is no `agent_framework.cohere` namespace in core yet.

```python
from agent_framework_cohere import CohereEmbeddingClient, CohereFoundryEmbeddingClient
```
