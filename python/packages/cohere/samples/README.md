# Cohere embedding samples

`cohere_multimodal_embeddings.py` embeds text, an image, and a combined text-and-image input with a Cohere
embedding model. It calls the Cohere API when `COHERE_API_KEY` is set. Otherwise, it calls a Cohere model deployed in
Microsoft Foundry and reads `COHERE_FOUNDRY_RESOURCE` (or `COHERE_FOUNDRY_BASE_URL`), `COHERE_FOUNDRY_API_KEY`, and
`COHERE_EMBEDDING_MODEL`.

Run it from `python/`:

```bash
uv run --package agent-framework-cohere python packages/cohere/samples/cohere_multimodal_embeddings.py
```
