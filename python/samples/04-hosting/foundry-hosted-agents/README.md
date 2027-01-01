# Foundry Hosted Agent Samples

This directory contains samples that demonstrate how to use hosted [Agent Framework](https://github.com/microsoft/agent-framework) agents with different capabilities and configurations on Foundry using the Foundry Hosting Agent service. Each sample includes a README with instructions on how to set up, run, and interact with the agent.

> [IMPORTANT] Migrating from Protocol version 1.0.0 to 2.0.0: Foundry Hosting Agents service has been updated to use Protocol version 2.0.0. Migrate your deployment configuration to `azure.yaml`, set its protocol version to 2.0.0, and upgrade to the latest Foundry hosting packages. `agent-framework-foundry-hosting==1.0.0a260625` is the last version that supports Protocol version 1.0.0.
>
> Each protocol now ships in its own package: `agent-framework-foundry-hosting-responses`, `agent-framework-foundry-hosting-invocations`, and the experimental `agent-framework-foundry-hosting-a2a`. All three depend on the shared `agent-framework-foundry-hosting` package, and every host is still imported from `agent_framework.foundry`. Protocol 1.0.0 and 2.0.0 are incompatible. See the [Python migration guide](../../../packages/foundry_hosting/MIGRATION.md) for the code and configuration changes.
## Samples

### Responses API

| # | Sample | Description |
|---|--------|-------------|
| 1 | [Basic](responses/basic/) | A minimal agent demonstrating basic request/response interaction and multi-turn conversations using `previous_response_id`. |
| 2 | [Tools](responses/tools/) | An agent with local tools (e.g., weather lookup), demonstrating how to register and invoke custom tool functions alongside the LLM. |
| 3 | [MCP](responses/mcp/) | An agent connected to a remote MCP server (GitHub), demonstrating external MCP tool provider integration. |
| 4 | [Foundry Toolbox](responses/foundry_toolbox/) | An agent using Azure Foundry Toolbox, demonstrating toolbox provisioning and querying available tools at runtime. |
| 5 | [Native Workflows](responses/workflows/) | Typed native Responses workflows, including exact checkpoint continuation and approval resume without `.as_agent()`. |
| 6 | [Files](responses/files/) | Bounded, symlink-safe reads of explicitly uploaded files under the current sandbox's home, with local staging and hosted upload guidance. |
| 7 | [Observability](responses/observability/) | A sample demonstrating how to enable observability for the agent deployed to Foundry. |
| 8 | [Azure AI Search RAG](responses/azure_search_rag/) | An agent with Retrieval Augmented Generation (RAG) capabilities backed by Azure AI Search, grounding answers in documents indexed in a pre-provisioned search index. |
| 9 | [Foundry Memory](responses/foundry_memory/) | An agent with persistent semantic memory backed by a Microsoft Foundry Memory Store, using `FoundryMemoryProvider` to remember user facts across sessions. |
| 10 | [Monty CodeAct](responses/monty_codeact/) | An agent with a Monty-backed CodeAct context provider, exposing a single `execute_code` tool that runs Python in a [pydantic-monty](https://github.com/pydantic/monty) interpreter and invokes typed host tools (`compute`, `fetch_data`) from inside the sandbox. Uses the beta `agent-framework-monty` package. |
| 11 | [Foundry Toolbox MCP Skills](responses/foundry_toolbox_mcp_skills/) | An agent that discovers MCP-based skills attached to a Foundry Toolbox and serves them via `SkillsProvider(MCPSkillsSource(...))`, fetching `SKILL.md` bodies and supplementary resources on demand. |
| 12 | [Declarative Customer Support](responses/declarative_customer_support/) | A hosted declarative customer-support workflow. |
| 13 | [Custom Storage](responses/custom_storage/) | Trusted user-and-sandbox session snapshots with create-only/ETag writes and managed-identity Cosmos authentication; local snapshots need no account. |
| 14 | [Resilient Long-Running Workflow](responses/resilient_long_running_workflow/) | A model-free native background workflow that pairs each outer response snapshot with its exact scoped checkpoint for crash recovery. |
| 15 | [Long-Running Agent (steering gated)](responses/steerable_long_running_agent/) | A working long-running Responses agent with ordinary background polling; steering currently fails at host construction until a patched AgentServer SDK is published and verified. |
| 16 | [Using deployed agent](responses/using_deployed_agent.py) | Invoke an agent already deployed to Foundry with streaming and non-streaming calls, using either a service-created or user-created hosted session, then delete the session after use. |
| 17 | [Input parsing](responses/input_parsing/) | Focused `parse_input` callables: accept everything, accept `assistant` but not `system` messages, and reject file IDs and URLs. No deployment files. |
| 18 | [Request hooks](responses/request_hooks/) | Read forwarded `x-client-*` headers and the recovery flag in a request-aware factory, and wrap each run with agent middleware and `ResponseStream` hooks. No deployment files. |
| 19 | [Caller-run tools](responses/caller_run_tools/) | A declaration-only function tool that the caller runs: the host opts in to `function_call_output` with a narrow `parse_input`, and a client continues the turn with the tool result. No deployment files. |
| 20 | [Conversation lock](conversation_lock/) | A model-free demo of HTTP 400 `conversation_locked` for overlapping turns on one named conversation, a safe resend, and how it differs from storage conflicts. Also covers Invocations. |

The integration examples use **request-owned factories** and the current
`history_source="host_managed"` API. Use the current workspace, or a hosting
release containing that API; before the coordinated beta is published, older
PyPI wheels are not evidence that the examples include these behaviors.
Toolbox/skills connections inherit the current request's call ID and are closed
afterward. Files and custom MAF state are sandbox-specific; Foundry Memory
intentionally shares long-term memories across the **same user's** sandboxes.
Their READMEs document the external resource/permission boundaries. GitHub MCP
PAT/OAuth and Telegram/Key Vault require separate setup; the
[Hyperlight container example](../container/hyperlight_codeact/) requires a
hypervisor unavailable in the default Foundry runtime. Offline checks do not
claim any of those deployments or credential-gated integrations ran.

## Running a sample locally

Run these samples locally only as one developer testing one agent on your own machine. Outside Foundry the
host has no authentication, accepts the user and session identity as the client sends it, shares stored agent
sessions between all callers, and listens on all network interfaces (`0.0.0.0:8088`) by default. Do not expose
a locally run host to other users or to a network you do not control. See the
[security model](../../../packages/foundry_hosting/README.md#security-model) of the hosting package.

## Session Identifiers

Foundry hosted agents use multiple session-related values for different purposes. They are stored together on an
Agent Framework `AgentSession`, but they are not interchangeable.

| Value | Owner | Purpose | Lifecycle |
|-------|-------|---------|-----------|
| `AgentSession` | Agent Framework | A lightweight application-side container that keeps identifiers and mutable state together across agent runs. | Create one per logical application conversation and pass it to each `agent.run(...)` call. It can be serialized if the application needs to persist it. |
| `AgentSession.session_id` | Agent Framework/application | Identifies the local `AgentSession`, including lookup in an Agent Framework session store. It does not identify a Foundry resource. | Generated locally by default, or supplied by the application. Deleting a Foundry session does not delete this local identifier. |
| `AgentSession.service_session_id` | Responses API | Continues the model-side response or conversation chain. For Foundry agents, this may be a response ID sent as `previous_response_id` or a conversation ID sent as `conversation`. | Agent Framework updates and reuses it automatically. It is not the Foundry hosted-agent session ID and is not passed to `project_client.agents.delete_session(...)`. |
| Foundry `agent_session_id` | Foundry Agent Service | Identifies the hosted-agent [runtime session](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents#isolation-model) used by the deployed agent. Foundry can create it on the first request, or the application can create it explicitly with `project_client.agents.create_session(...)`. | Agent Framework stores it in `AgentSession.state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY]` and sends it as `extra_body["agent_session_id"]` on later requests. Delete it with `project_client.agents.delete_session(agent_name, agent_session_id)` when finished. |

During a hosted-agent conversation, one `AgentSession` can therefore contain both remote values:

```python
# Response or conversation continuation handle
session.service_session_id

# Foundry hosted-agent session ID
session.state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY]
```

Keep the same `AgentSession` across turns so Agent Framework can forward both values correctly. When cleaning up,
read the Foundry `agent_session_id` from `session.state` and pass that value to the Foundry session deletion API.
See [Using deployed agent](responses/using_deployed_agent.py) for service-created and user-created lifecycle examples.

On the **hosted server**, response/conversation IDs may be canonical store
lookup keys for snapshots whose inner `AgentSession.session_id` is different.
The custom store must preserve that inner ID while isolating each lookup key
by trusted platform user **and** sandbox, with per-key conditional writes.
An opaque call ID correlates one request; it is not a storage namespace.

### Invocations API

| # | Sample | Description |
|---|--------|-------------|
| 1 | [Basic](invocations/basic/) | An Invocations agent with a custom JSON parser, durable MAF history, and JSON/SSE responses. |
| 2 | [Break Glass](invocations/break_glass/) | An agent demonstrating a "break glass" scenario where customizations of the API behaviors are needed, allowing for more direct control over how requests and responses are handled by the hosting layer. |
| 3 | [Telegram](invocations/telegram/) | A Telegram bot routed through API Management to a direct-code hosted agent, with streaming responses and durable Cosmos DB history. |
| 4 | [Native Workflow](invocations/basic/README.md#native-workflow-with-typed-tickets) | An explicit JSON parser maps typed tickets and pending review replies to a freshly built native workflow, with scoped exact-checkpoint continuation and JSON/SSE output. |
| 5 | [Conversation lock](conversation_lock/) | The same model-free demo, for overlapping turns in one Invocations sandbox session. |

### A2A (experimental)

> [!WARNING]
> `agent-framework-foundry-hosting-a2a` is an alpha package built on the preview `azure-ai-agentserver-a2a` SDK.
> Its API and wire behavior may change. These samples run locally; Foundry deployment configuration for A2A is not
> included yet.

| # | Sample | Description |
|---|--------|-------------|
| 1 | [Basic](a2a/README.md#basic-agent) | An agent with a streamed text artifact, MAF session continuity per A2A context, and an approval-gated tool that pauses the task with `input-required`. |
| 2 | [Workflow](a2a/README.md#workflow) | A model-free workflow that runs once per A2A task and returns its outputs as one artifact. |

## Running the Agent Host Locally

Samples are run in one of three ways. Check the selected sample's files to see which applies:

| Sample files | How to run locally | Examples |
|--------------|--------------------|----------|
| No `requirements.txt` and no PEP 723 header | **Workspace only.** Sync the repository's Python workspace once, then `uv run --no-sync python <script>.py`. | [Input parsing](responses/input_parsing/) (except `options_handling.py`), [Request hooks](responses/request_hooks/) |
| A `# /// script` (PEP 723) header | The workspace, as above, or, with a published hosting release that contains the current API, `uv run --script --prerelease=allow <script>.py`, which resolves the header's dependencies. | [Native Workflows](responses/workflows/), [Tools](responses/tools/), [Invocations native workflow](invocations/basic/workflow.py) |
| A `requirements.txt` (deployable samples) | The workspace, as above, or a separate virtual environment with `uv pip install --prerelease=allow -r requirements.txt` ([Using python](#using-python)). The container image also installs it. | [Basic](responses/basic/), [Invocations Basic](invocations/basic/), [Break Glass](invocations/break_glass/) |

Until the coordinated hosting beta is published, use the workspace: published wheels may predate
the API that these samples use. From a fresh checkout:

```bash
git clone https://github.com/microsoft/agent-framework.git
cd agent-framework/python
uv sync --all-extras --all-groups
cd samples/04-hosting/foundry-hosted-agents/responses/basic
uv run --no-sync python main.py
```

`uv run --no-sync` finds the workspace environment from any sample directory and does not modify it.
Do not add sample-only dependencies to workspace, package or sample `pyproject.toml` files.

### Using `azd`

#### Prerequisites

1. **Azure Developer CLI (`azd`)**

    - [Install azd](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd) 1.36.0 or later and the Foundry extensions: `azd ext install microsoft.foundry`
    - Authenticated: `azd auth login`

2. **Azure Subscription**

#### Create a new project

**No cloning required.** Create an empty folder and initialize the Basic sample from its unified `azure.yaml`:

```bash
mkdir hosted-agent-framework-agent && cd hosted-agent-framework-agent

# Initialize the project in this folder
azd ai agent init -t https://github.com/microsoft/agent-framework/blob/main/python/samples/04-hosting/foundry-hosted-agents/responses/basic/azure.yaml --src .
```

For another sample, replace `responses/basic` in the URL with its directory, such as `invocations/basic` or
`responses/files`. Follow the initialization prompts. To reuse an existing project and model deployment, add
`--model-deployment <deployment-name>` and select that project. Use `--agent-name <unique-name>` to avoid creating a
new version of an existing agent with the same name. The selected model deployment is stored in the azd environment as
`AZURE_AI_MODEL_DEPLOYMENT_NAME`; the sample's `azure.yaml` passes it to the agent.

Run subsequent `azd` commands from the directory containing the initialized `azure.yaml`. The
[azure.yaml reference](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/azure-yaml-reference)
describes the project and agent services.

The templates' `.azdignore` files exclude local environment files, virtual environments, caches, and azd state
while retaining `.env.example`. The corresponding `.dockerignore` or `.agentignore` files protect the deployment
package. Review these rules before adding other files containing credentials.

#### Provision Azure Resources

> Review the `ai-project` service before provisioning. A declared model deployment can create resources and incur
> charges even when using an existing project. Skip this step when the required resources already exist.

Run the following command to provision the necessary Azure resources:

```bash
azd provision
```

This will create the following Azure resources:

- A new resource group named `rg-[project_name]-dev`. In this guide, `[project_name]` will be `hosted-agent-framework-agent`.
- Within the resource group, among other resources, the most important ones are:
  - A new Foundry instance
  - A new Foundry project, within which a new model deployment will be created
  - An Application Insights instance
  - A container registry, which will be used to store the container images for the hosted agent

#### Set Environment Variables

Initialization configures the selected Foundry project and model in the azd environment. To change the model
deployment after initialization, set the value used by `azure.yaml`:

```bash
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "<your-model-deployment-name>"
```

Set any additional sample-specific variables with `azd env set <name> <value>` as described in that sample's README.
For direct Python runs, use `FOUNDRY_PROJECT_ENDPOINT` and `FOUNDRY_MODEL` in the shell or the sample's `.env` file.
Container samples use Azure Container Registry remote builds; the deploying identity needs permission to run ACR Tasks.
Set `docker.remoteBuild` to `false` in `azure.yaml` to build locally with Docker instead.

#### Running the Agent Host

```bash
azd ai agent run
```

Right now, the agent host should be running on `http://localhost:8088`

#### Invoking the Agent

Open another terminal, **navigate to the project directory**, and run the following command to invoke the agent:

```bash
azd ai agent invoke --local "Hello!"
```

Or you can in another terminal, without navigating to the project directory, run the following command to invoke the agent:

```bash
curl -X POST http://localhost:8088/responses -H "Content-Type: application/json" -d '{"input": "Hello!"}'
```

Or in PowerShell:

```powershell
(Invoke-WebRequest -Uri http://localhost:8088/responses -Method POST -ContentType "application/json" -Body '{"input": "Hello!"}').Content
```

### Using `python`

#### Prerequisites

1. An existing Foundry project
2. A deployed model in your Foundry project
3. Azure CLI installed and authenticated
4. Python 3.11–3.15, subject to the selected sample's dependency requirements

#### Running the Agent Host with Python

Clone the repository containing the sample code and change directory to the selected sample (here we use `/responses/basic`):

```bash
git clone https://github.com/microsoft/agent-framework.git
cd agent-framework/python/samples/04-hosting/foundry-hosted-agents/responses/basic
```

#### Environment setup

1. Navigate to the sample directory you want to explore. Create and activate a virtual environment using [uv](https://docs.astral.sh/uv/) (recommended):

   ```bash
   uv venv .venv
   ```

   ```bash
   # Windows (PowerShell)
   .venv\Scripts\Activate.ps1

   # Windows (Command Prompt)
   .venv\Scripts\activate.bat

   # macOS/Linux
   source .venv/bin/activate
   ```

   > **Note:** `python -m venv .venv` also works, but can hang indefinitely on Windows with Microsoft Store Python due to a known `ensurepip` issue. Use `uv venv .venv` to avoid this.

2. Install dependencies. The `--prerelease=allow` flag is required while the hosting packages are in preview:

   ```bash
   uv pip install --prerelease=allow -r requirements.txt
   ```

   This path applies only to samples with a `requirements.txt`, and only with a published hosting release
   that contains the sample's API. For other samples, or to run against the current source, use the
   workspace instead; see [Running the Agent Host Locally](#running-the-agent-host-locally).

3. Create a `.env` file with your Foundry configuration following the `.env.example` file in the sample.

4. Make sure you are logged in with the Azure CLI:

   ```bash
   az login
   ```

#### Running the Agent Host

```bash
python main.py
```

Right now, the agent host should be running on `http://localhost:8088`

#### Invoking the Agent

On another terminal, run the following command to invoke the agent:

```bash
# Windows Command Prompt
curl.exe -X POST http://localhost:8088/responses -H "Content-Type: application/json" -d "{\"input\":\"Hello!\"}"

# macOS/Linux
curl -X POST http://localhost:8088/responses -H "Content-Type: application/json" -d '{"input": "Hello!"}'
```

Or in PowerShell:

```powershell
(Invoke-WebRequest -Uri http://localhost:8088/responses -Method POST -ContentType "application/json" -Body '{"input": "Hello!"}').Content
```

## Deploying the Agent to Foundry

Once you've tested locally, deploy to Microsoft Foundry.

### With an Existing Foundry Project

If you already have a Foundry project and the necessary Azure resources provisioned, you can skip the setup steps and proceed directly to deploying the agent.

Initialize the selected sample with `azd ai agent init -t <azure.yaml> --src .`, adding
`--model-deployment <deployment-name>` to reuse a model in the existing project. Review the project and model
configuration before provisioning or deploying.

### Setting Up a New Foundry Project

Follow the steps in [Using `azd`](#using-azd) to set up the project and provision the necessary Azure resources for your Foundry deployment.

### Deploying the Agent

Once the project is setup and resources are provisioned, you can deploy the agent to Foundry by running:

```bash
azd deploy
```

> The Foundry hosting infrastructure injects the following environment variables into your agent at runtime:
>
> - `FOUNDRY_PROJECT_ENDPOINT`: The endpoint URL for the Foundry project where the agent is deployed.
> - `APPLICATIONINSIGHTS_CONNECTION_STRING`: The connection string for Application Insights to enable telemetry for your agent.
>
> The sample's `azure.yaml` supplies `AZURE_AI_MODEL_DEPLOYMENT_NAME` from the azd environment. Sample code prefers
> `FOUNDRY_MODEL` for local runs and falls back to this hosted value.

This will package your agent and deploy it to the Foundry environment, making it accessible through the Foundry project endpoint. Once it's deployed, you can also access the agent through the Foundry UI.

For the full deployment guide, see the [official deployment guide](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/deploy-hosted-agent).

Once deployed, learn more about how to manage deployed agents in the [official management guide](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/manage-hosted-agent).
