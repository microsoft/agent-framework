# Get Started with Microsoft Agent Framework Foundry Hosting - Invocations

Host Agent Framework agents and native workflows on Microsoft Foundry Hosted Agents with the Invocations protocol
(`azure-ai-agentserver-invocations`).

```bash
pip install agent-framework-foundry-hosting-invocations --pre
```

The package provides `InvocationsHostServer` for agents and `InvocationsWorkflowHostServer` for native workflows.
Import them from `agent_framework.foundry`:

```python
from agent_framework.foundry import InvocationsHostServer

InvocationsHostServer(agent, parse_input=parse_input).run()
```

Shared hosting concepts, such as state stores, user isolation, sessions, checkpoints, approvals and the security
model, live in the [`agent-framework-foundry-hosting` README](../foundry_hosting/README.md). Its
[Invocations agent requests](../foundry_hosting/README.md#invocations-agent-requests-and-wire-compatibility) and
[native Invocations workflows](../foundry_hosting/README.md#native-invocations-workflows) sections document the wire
format.

## Samples

See the [Invocations samples](../../samples/04-hosting/foundry-hosted-agents/README.md#invocations-api).
