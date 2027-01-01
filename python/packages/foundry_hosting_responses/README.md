# Get Started with Microsoft Agent Framework Foundry Hosting - Responses

Host Agent Framework agents and native workflows on Microsoft Foundry Hosted Agents with the Foundry Responses
protocol (`azure-ai-agentserver-responses`).

```bash
pip install agent-framework-foundry-hosting-responses --pre
```

The package provides `ResponsesHostServer` for agents and `ResponsesWorkflowHostServer` for native workflows. Import
them from `agent_framework.foundry`:

```python
from agent_framework.foundry import ResponsesHostServer

ResponsesHostServer(agent).run()
```

Shared hosting concepts, such as state stores, user isolation, sessions, checkpoints, approvals and the security
model, live in the [`agent-framework-foundry-hosting` README](../foundry_hosting/README.md). Its Responses sections
document the [route prefix](../foundry_hosting/README.md#responses-route-prefix), request parsing, history and
storage options, citations, and request failures.

## Relationship to `agent-framework-hosting-responses`

This package does not reuse the converters from the generic `agent-framework-hosting-responses` package. The
Responses protocol served by the Foundry AgentServer differs in small ways from the common OpenAI-compatible
Responses protocol that `agent-framework-hosting-responses` implements. Bridging those differences would cost more
than sharing the converters saves today. We will revisit sharing converters if the two protocols converge and
`agent-framework-hosting-responses` becomes stable.

## Samples

See the [Responses samples](../../samples/04-hosting/foundry-hosted-agents/README.md#responses-api).
