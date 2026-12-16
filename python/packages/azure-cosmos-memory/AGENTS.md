# Azure Cosmos DB Memory Package (agent-framework-azure-cosmos-memory)

Long-term semantic memory for agents, backed by Azure Cosmos DB via the
[Azure Cosmos DB Agent Memory Toolkit](https://github.com/AzureCosmosDB/AgentMemoryToolkit).

## Main Classes

- **`CosmosMemoryContextProvider`** - Context provider that integrates Cosmos DB-backed
  semantic memory (facts, procedural/episodic memories, and user/thread summaries) into agents.

## Usage

```python
from azure.identity.aio import DefaultAzureCredential
from agent_framework_azure_cosmos_memory import CosmosMemoryContextProvider

provider = CosmosMemoryContextProvider(
    cosmos_endpoint="https://<account>.documents.azure.com:443/",
    cosmos_database="ai_memory",
    foundry_endpoint="https://<account>.services.ai.azure.com/api/projects/<project>",
    credential=DefaultAzureCredential(),
)
```

## Import Path

```python
from agent_framework_azure_cosmos_memory import CosmosMemoryContextProvider
```

## Notes

- Requires the `azure-cosmos-agent-memory` toolkit and an AI Foundry endpoint (used for both
  embeddings and fact extraction).
- Documentation and examples that show a literal Foundry project endpoint must use the full project-scoped form
  `https://your-account.services.ai.azure.com/api/projects/your-project`, including the `/api/projects/your-project`
  path.
- Set a stable `user_id` in the provider-scoped state for long-term, cross-session memory:
  `session.state.setdefault(provider.source_id, {})["user_id"] = "user-123"`.
  Without it, memory scopes to the ephemeral session id.
- A caller-supplied `memory_client` is used as-is: initialize it with `create_memory_store()` or `connect_cosmos()`
  before entering the provider, which only checks it with `validate_topology()` and never closes it.
- Background fact extraction runs out-of-band after each turn. Call `provider.flush()` before
  shutdown so in-flight extraction completes before the client closes.
- See `README.md` for full configuration, authentication, and processor-tuning options.
