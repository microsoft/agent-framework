# Get Started with Microsoft Agent Framework Foundry Hosting - A2A

> [!WARNING]
> This package is **experimental** (alpha). It is built on the preview `azure-ai-agentserver-a2a` SDK, and its
> API and wire behavior may change in any release.

Host Agent Framework agents and workflows on Microsoft Foundry Hosted Agents with the
[Agent2Agent (A2A) protocol](https://a2a-protocol.org/) v1.0.

```bash
pip install agent-framework-foundry-hosting-a2a --pre
```

The package provides `A2AHostServer` for agents and `A2AWorkflowHostServer` for workflows. Import them from
`agent_framework.foundry`. Both hosts take a native `a2a.types.AgentCard`:

```python
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from agent_framework.foundry import A2AHostServer

card = AgentCard(
    name="assistant",
    description="A helpful assistant.",
    version="1.0.0",
    default_input_modes=["text"],
    default_output_modes=["text"],
    capabilities=AgentCapabilities(streaming=True),
    supported_interfaces=[
        AgentInterface(url="http://localhost:8088/a2a", protocol_binding="JSONRPC", protocol_version="1.0")
    ],
    skills=[AgentSkill(id="chat", name="Chat", description="General chat.", tags=["chat"])],
)
A2AHostServer(agent, agent_card=card).run()
```

The AgentServer serves JSON-RPC at `POST /a2a` and the card at `GET /a2a/.well-known/agent-card.json`. Requests must
send `A2A-Version: 1.0`. When the agent is hosted, Foundry rewrites the public card.

Message and artifact conversion reuses the converters from
[`agent-framework-hosting-a2a`](../hosting-a2a/README.md). Shared Foundry hosting concepts, such as state stores,
user isolation and the security model, are described in the
[`agent-framework-foundry-hosting` README](../foundry_hosting/README.md).

## Agents

- **Conversation.** Each A2A `contextId` maps to one MAF `AgentSession` per caller. The default store is the
  `agent_sessions` store with an `a2a/` key prefix: local files when run locally, Foundry state storage when hosted.
- **Agent identity.** The default session namespace is scoped to the caller and context, not the Foundry agent
  identity. If hosted agents share the same backing store, provide agent-specific session storage to prevent their
  sessions from overlapping.
- **Tasks.** Native tasks use Foundry task storage when hosted and in-memory storage locally, unless you pass
  `task_store=`. Tasks and sessions are scoped to the trusted caller identity. When hosted, a request without the
  platform user and call IDs is rejected.
- **Output.** Text streams into one artifact per execution, published as replacing snapshots at most every 0.25
  seconds. The card's default input and output modes are enforced on every message.
- **One turn at a time.** A second message for a context that is already running is rejected. This lock is per
  process; across replicas, the session store's conditional write detects the conflict.
- **Failures.** A failed turn ends the task as `failed` with a generic message. Exception text is logged, not sent.

`A2AHostServer` accepts an agent instance or a factory. The factory runs once per request to construct or configure
the same logical agent. Routing among multiple logical agents is not supported, and the host does not check whether a
factory returns a different agent. If an application does this, it must provide session storage that isolates each
agent.

Inbound URL attachments allow `https` and `data` by default. Set `allowed_uri_schemes` to replace this allowlist,
or pass an empty collection to reject all URL attachments. Enable `file` only for callers who are authorized to
access local files. For data URIs, a declared media type must match the embedded media type before the host
checks the card's input modes. This policy does not validate remote destinations or attachment bytes.

### Approvals

When a tool needs approval, the task ends in `input-required`. A text part explains the reply contract, and one data
part per pending call contains `{"type": "function_approval_request", "request_id": ..., "function_call": {"name":
..., "arguments": ...}}`.

Reply on the **same task** with one data part that decides every pending request:

```json
{"responses": {"<request_id>": {"approved": true}}}
```

An invalid reply keeps the task in `input-required` and adds a notice. A newer task in the same context supersedes
the pending approvals; replying to the superseded task fails that task.

### OAuth consent

When a tool needs OAuth consent, the task ends in `auth-required` with a data part containing
`{"type": "oauth_consent_request", "consent_link": ...}`. Complete the consent, then send the request again on the same
task. Consent links are limited to `allowed_oauth_consent_origins`, which defaults to the known Foundry origins.

### Interrupted tasks

`interrupted_task_timeout_seconds` releases the in-process state of a task that waits in `input-required` or
`auth-required`. A later message reloads the task and its conversation from storage. A continuation can omit
`contextId` when it supplies `taskId`.

With the default hosted task store or another unversioned shared store, route requests for the same task to one
replica. A replica that cannot confirm local execution rejects cancellation, including for parked tasks. Send a
continuation only after the task requests input or consent. The default local in-memory store keeps the SDK's
cancellation behavior.

## Workflows

`A2AWorkflowHostServer` takes a request-aware factory that builds a fresh workflow for every task. The message must
contain exactly one part compatible with the workflow's start-executor input type. The workflow runs once, and its
outputs become one artifact. A workflow that requests information fails the task, and workflow tasks cannot be
continued.

## Not supported

- Push notifications and the authenticated extended agent card. A card that enables either is rejected.
- Tools that the caller runs.
- Resuming an unfinished provider operation from a continuation token. The task fails unless the agent has
  issued an approval or OAuth consent request that the host can handle.
- Foundry deployment configuration for A2A. The samples run locally.

## Tracing

The native `a2a-sdk` emits generic implementation-level spans in addition to the AgentServer's semantic A2A spans.
To avoid duplicate server spans, set `OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false` before `a2a` is imported.

## Samples

See the [A2A samples](../../samples/04-hosting/foundry-hosted-agents/a2a/README.md).
