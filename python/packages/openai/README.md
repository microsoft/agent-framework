# agent-framework-openai

OpenAI integration for Microsoft Agent Framework.

This package provides:

- `OpenAIChatClient` for the OpenAI Responses API
- `OpenAIChatCompletionClient` for the Chat Completions API
- `OpenAIEmbeddingClient` for embeddings

## Installation

```bash
pip install agent-framework-openai
```

## Which chat client should I use?

Use `OpenAIChatClient` for new work unless you specifically need the Chat Completions API.

- `OpenAIChatClient` uses the Responses API and is the preferred general-purpose chat client.
- `OpenAIChatCompletionClient` uses the Chat Completions API and is mainly for compatibility with
  existing Chat Completions-based integrations.

The previous deprecated Responses alias has been removed. Use `OpenAIChatClient` directly.

## Citations and annotations

`OpenAIChatClient` exposes Responses API URL, file, file-path, and container-file citations through
`Content.annotations`, using the provider-neutral `Annotation(type="citation", ...)` representation.
URL citations retain their title, URL, and text-span indices, including SharePoint grounding citations.

Inspect `content.annotations` in response messages or streaming `update.contents`. Annotations can arrive
in an update whose `content.text` is empty: completed content parts and output messages supply citations
without repeating text that was already streamed. Annotation-added and completion events are deduplicated
by item, content part, and annotation position, so separate references to the same source remain distinct.
Foundry clients that inherit the Responses parser receive the same behavior.

## Azure content-filter results

For completed Azure Responses API results, `OpenAIChatClient` maps any `content_filters` entry whose
`blocked` value is `true` to `finish_reason="content_filter"`. Unblocked filter annotations do not
change the finish reason. The complete provider response remains available as
`ChatResponse.raw_representation`; with the OpenAI Python SDK, Azure's extension fields can be read
from its `model_extra`, including the original `content_filters` entries and their `source_type`.
Streaming terminal updates use the same finish-reason mapping and retain the provider event in
`ChatResponseUpdate.raw_representation`. If a blocked result accompanies local function calls, both streaming and
non-streaming execution raise `ResponseInvalidatedException` before those calls can run.

## Native search history

File-search and web-search calls remain native search content in responses and saved framework history.
Without service-side continuation, replay combines each call and result into one provider item. If file-search
results are unavailable (missing or `None`), the client instead sends the known search metadata as JSON in
assistant text. This avoids a lookup of a provider item that was never stored, without inventing empty results.
Known-empty or populated file-search results and web-search actions retain their native replay form.
Service-side continuation does not resend these search items.
Web-search history without a valid provider action is omitted during stateless replay.

A search call that follows a reasoning item is replayed only together with that reasoning item, as function calls
already are. That requires the item's encrypted reasoning content (`Content.protected_data`) in the saved history;
the client requests it on every request that does not use service-side continuation. If the history no longer holds
it, for example because it was saved by a store that drops the field, the client raises
`ChatClientInvalidRequestException` before sending anything. Earlier versions sent that request without the search
call. To continue such a conversation, use service-side continuation or exclude the complete reasoning/tool-call
group from replay, including the reasoning item and all associated calls and results.

## Hosted function results

`OpenAIChatClient` parses hosted `function_call_output` items in both streaming and non-streaming responses.
Each result retains its `call_id` for correlation with the corresponding function call.
Outputs explicitly marked `in_progress` are deferred without claiming their deduplication ID, so an empty
or partial `.added` placeholder cannot suppress a later `.done` result. Completed empty results remain valid.

Rich output parts are available through the function result's `items`; the backward-compatible `result`
field contains only their text. Image and file parts retain their explicit provider type in OpenAI replay,
including hosted file references, extensionless image URLs, and files whose names have image extensions.

The ordinary AG-UI `TOOL_CALL_RESULT` emitter currently reads only `result`, not `items`. It emits the text
for mixed text/attachment outputs and empty event content for image/file-only outputs. Preserving rich parts
in framework content and OpenAI replay does not provide frontend attachment display; that is a separate
transport/frontend capability, outside this parser's scope.

## Environment variables

### OpenAI

These variables are used when the client is configured for OpenAI:

| Variable | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | OpenAI API key |
| `OPENAI_ORG_ID` | OpenAI organization ID |
| `OPENAI_BASE_URL` | Custom OpenAI-compatible base URL |
| `OPENAI_MODEL` | Generic fallback model |
| `OPENAI_CHAT_MODEL` | Preferred model for `OpenAIChatClient` |
| `OPENAI_CHAT_COMPLETION_MODEL` | Preferred model for `OpenAIChatCompletionClient` |
| `OPENAI_EMBEDDING_MODEL` | Preferred model for `OpenAIEmbeddingClient` |

Model lookup order:

- `OpenAIChatClient`: `OPENAI_CHAT_MODEL` -> `OPENAI_MODEL`
- `OpenAIChatCompletionClient`: `OPENAI_CHAT_COMPLETION_MODEL` -> `OPENAI_MODEL`
- `OpenAIEmbeddingClient`: `OPENAI_EMBEDDING_MODEL` -> `OPENAI_MODEL`

These model variables are only consulted when you do not pass `model=` directly. In other words,
`OpenAIChatClient(model="...")` ignores `OPENAI_CHAT_MODEL`, and
`OpenAIChatCompletionClient(model="...")` ignores `OPENAI_CHAT_COMPLETION_MODEL`.

### Azure OpenAI

These variables are used when the client is configured for Azure OpenAI:

| Variable | Purpose |
| --- | --- |
| `AZURE_OPENAI_ENDPOINT` | Azure OpenAI resource endpoint |
| `AZURE_OPENAI_BASE_URL` | Full Azure OpenAI base URL (`.../openai/v1`) |
| `AZURE_OPENAI_API_KEY` | Azure OpenAI API key |
| `AZURE_OPENAI_API_VERSION` | Azure OpenAI API version |
| `AZURE_OPENAI_MODEL` | Generic fallback deployment |
| `AZURE_OPENAI_CHAT_MODEL` | Preferred deployment for `OpenAIChatClient` |
| `AZURE_OPENAI_CHAT_COMPLETION_MODEL` | Preferred deployment for `OpenAIChatCompletionClient` |
| `AZURE_OPENAI_EMBEDDING_MODEL` | Preferred deployment for `OpenAIEmbeddingClient` |

Deployment lookup order:

- `OpenAIChatClient`: `AZURE_OPENAI_CHAT_MODEL` -> `AZURE_OPENAI_MODEL`
- `OpenAIChatCompletionClient`: `AZURE_OPENAI_CHAT_COMPLETION_MODEL` -> `AZURE_OPENAI_MODEL`
- `OpenAIEmbeddingClient`: `AZURE_OPENAI_EMBEDDING_MODEL` -> `AZURE_OPENAI_MODEL`

For Azure routing, the same rule applies: the client-specific deployment variable is checked first,
then the generic `AZURE_OPENAI_MODEL` fallback. Passing `model=` overrides both environment variables
and the deployment configured on an injected client.

When `model=` is omitted and an `AsyncAzureOpenAI` client is injected, that client's configured
deployment is used instead of the `AZURE_OPENAI_*` model variables. A plain `AsyncOpenAI` client
has no Azure deployment, so the OpenAI model variables above still apply. The injected client
stays caller-owned.

When both OpenAI and Azure environment variables are present, the generic clients prefer OpenAI
when `OPENAI_API_KEY` is configured. To use Azure explicitly, pass `azure_endpoint` or
`credential`.

## OpenAI example

```python
from agent_framework.openai import OpenAIChatClient

client = OpenAIChatClient(model="gpt-4.1")
```

## Azure OpenAI example

```python
from azure.identity.aio import AzureCliCredential

from agent_framework.openai import OpenAIChatClient

client = OpenAIChatClient(
    model="my-responses-deployment",
    azure_endpoint="https://my-resource.openai.azure.com",
    credential=AzureCliCredential(),
)
```

## ChatClient vs ChatCompletionClient

Use `OpenAIChatClient` when you want the Responses API as your default chat surface.

Use `OpenAIChatCompletionClient` when you specifically need the Chat Completions API:

```python
from agent_framework.openai import OpenAIChatCompletionClient

client = OpenAIChatCompletionClient(model="gpt-4o-mini")
```

## Concurrent reuse

This contract applies to the Responses API `OpenAIChatClient`, not the `OpenAIChatCompletionClient` shown above.
An `OpenAIChatClient` instance can be shared by concurrent asynchronous calls on the same event loop. Streaming,
non-streaming, and mixed calls are supported. Keep mutable run state isolated by creating a separate `Agent` and
`AgentSession` for each concurrent run and by passing separate messages and options.

This guarantee does not extend to user-supplied middleware, tools, or callbacks unless those implementations are
also safe for concurrent use. Do not share one client across OS threads or event loops, and do not mutate its
configuration while calls are active.
