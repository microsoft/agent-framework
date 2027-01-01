# Hosted-WorkIQ

A Foundry hosted agent that connects to Microsoft 365 **Work IQ** (Microsoft Teams and Outlook Calendar MCP tools) through a Foundry Toolbox using delegated per-user authentication, and can optionally be published to Microsoft Teams and Microsoft 365 Copilot.

This sample deploys to Foundry **directly from source (code / ZIP upload)**: the platform builds and runs your code with no container image, so there is no Dockerfile to author or container registry to manage. Source deploy is the default for .NET.

## Prerequisites

- [.NET 10 SDK](https://dotnet.microsoft.com/download/dotnet/10.0)
- An **existing** Microsoft Foundry project with an **existing** model deployment (for example `gpt-5.4-mini`).
  This sample's `azure.yaml` declares no `deployments:` block, so `azd` connects to a project and
  deployment you already have rather than creating them.
- **Work IQ project connections and toolbox** in the Foundry project (see [Configure Work IQ connections and toolbox](#configure-work-iq-connections-and-toolbox)).
- **Microsoft 365 Copilot license (`M365_COPILOT_BUSINESS_CHAT`) on the calling Microsoft Entra user.**
  Connector-backed Work IQ Teams and Calendar tools execute in the signed-in user's context and
  enforce licensing on the caller. Calling the agent with an admin or alt account that lacks the
  `M365_COPILOT_BUSINESS_CHAT` service plan discovers the toolbox tools, then fails tool execution
  with `WorkIQ license check failed. Required service plan(s): [M365_COPILOT_BUSINESS_CHAT]`.
- **Foundry User** role on the Foundry project for the calling user (and **Foundry Project Manager** if creating new connections or toolboxes).
- Azure CLI logged in (`az login`) as the licensed Microsoft Entra user.
- Azure Developer CLI (`azd`) with the Foundry extension: `azd ext install microsoft.foundry`

## Files

| File | Purpose |
|------|---------|
| `Program.cs` | The agent: registers the Work IQ Foundry Toolbox and hosts the agent with the Responses protocol. |
| `azure.yaml` | The `azd` project file. Declares the Foundry project and hosted agent with `codeConfiguration` (source/ZIP deploy). |
| `.agentignore` | Controls which files are excluded from the code-deploy ZIP upload (`.gitignore` syntax). |
| `HostedWorkIQ.csproj` | Self-contained project: single target framework and explicit package versions. Opts out of the repository's central package management so local builds match Foundry's remote build. |
| `.env.example` | Template for local configuration. |
| `../../scripts/Add-LocalFrameworkFeed.ps1`, `../../scripts/add-local-framework-feed.sh` | Contributor-only helpers, see [Deploy your local framework changes](#deploy-your-local-framework-changes-contributors). |

## How authentication works

Authentication is configured on the **Foundry project connections**, not in agent code:

- **Agent-to-toolbox boundary:** the hosted agent authenticates to the Foundry Toolboxes MCP proxy with its Microsoft Entra identity (`DefaultAzureCredential` -> managed identity in Foundry, Azure CLI locally) and forwards the platform per-request call ID (`x-agent-foundry-call-id`).
- **Tool-to-Work IQ boundary (`UserEntraToken`):** for the Microsoft-owned Work IQ Teams (`mcp_TeamsServer`) and Calendar (`mcp_CalendarTools`) connectors, `UserEntraToken` uses Foundry on-behalf-of-user delegation when requests arrive on the Foundry audience. Foundry exchanges the signed-in caller's Entra context without prompting for a separate in-conversation OAuth sign-in card.
- **In-conversation OAuth (`OAuth2`):** if your toolbox includes an `OAuth2` connection (such as a managed OAuth MCP connector or a custom BYO Entra app registration targeting Work IQ), the hosting layer surfaces `oauth_consent_request` with `response.incomplete` on the first turn. Use [`Using-Samples/Hosted-Toolbox-AuthPaths-Client`](../Using-Samples/Hosted-Toolbox-AuthPaths-Client/) (which authenticates to the Foundry audience) to complete consent and resume on the same conversation. Note that Foundry enumerates all tool sources in a single toolbox together during `tools/list`, so keep `OAuth2` tools in a separate toolbox if you do not want unconsented `OAuth2` tools to gate `UserEntraToken` tools.
- **Agent identity on-behalf-of-user (`AgentOnBehalfOfUser`, preview):** when connecting to a tool that requires `AgentOnBehalfOfUser` (such as the GA Work IQ MCP endpoint `https://workiq.svc.cloud.microsoft/mcp` without custom `OAuth2`), the agent endpoint must be configured with the `AgentBlueprint` authorization scheme and called with a blueprint-audience token. [`Using-Samples/Hosted-Toolbox-AuthPaths-Client`](../Using-Samples/Hosted-Toolbox-AuthPaths-Client/) acquires a Foundry-audience (`https://ai.azure.com/.default`) token and cannot exercise `AgentOnBehalfOfUser` unchanged; see [Configure user delegation for tools in Microsoft Foundry](https://learn.microsoft.com/azure/foundry/agents/how-to/configure-user-delegation) for endpoint and client setup.

For the full delegation matrix and supported Work IQ scopes, see:

- [Configure user delegation for tools in Microsoft Foundry](https://learn.microsoft.com/azure/foundry/agents/how-to/configure-user-delegation)
- [Toolbox authentication in Microsoft Foundry](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/tool-authentication)
- [Connect agents to Microsoft 365 with Work IQ](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/work-iq)

## Configure Work IQ connections and toolbox

Ensure your Foundry project has the two Work IQ connections and a toolbox (for example `teams-tools`) referencing both:

| Connection | Auth type | Target | Audience | Delegated scope |
| --- | --- | --- | --- | --- |
| `workiq-teams-conn` | `UserEntraToken` | `https://agent365.svc.cloud.microsoft/agents/servers/mcp_TeamsServer` | `ea9ffc3e-8a23-4a7d-836d-234d7c7565c1` | `api://ea9ffc3e-8a23-4a7d-836d-234d7c7565c1/McpServers.Teams.All` |
| `workiq-calendar-conn` | `UserEntraToken` | `https://agent365.svc.cloud.microsoft/agents/servers/mcp_CalendarTools` | `ea9ffc3e-8a23-4a7d-836d-234d7c7565c1` | `api://ea9ffc3e-8a23-4a7d-836d-234d7c7565c1/McpServers.Calendar.All` |

You can create them in the Foundry portal (or declaratively in `azure.yaml` using `host: azure.ai.connection` and `host: azure.ai.toolbox`), then set `TOOLBOX_NAME=teams-tools`.

> **GA Work IQ MCP note:** for new agents that need unified Microsoft 365 grounding (emails, files, chats, meetings) via the GA Work IQ MCP endpoint (`https://workiq.svc.cloud.microsoft/mcp`, scope `api://workiq.svc.cloud.microsoft/WorkIQAgent.Ask`), attach that MCP connection to your toolbox and point `TOOLBOX_NAME` at it — no C# code changes are required.

## Configuration

Copy the template and fill in your project endpoint:

PowerShell:

```powershell
copy .env.example .env
```

Bash:

```bash
cp .env.example .env
```

```env
FOUNDRY_PROJECT_ENDPOINT=https://<your-account>.services.ai.azure.com/api/projects/<your-project>
FOUNDRY_MODEL=gpt-5.4-mini
TOOLBOX_NAME=teams-tools
ASPNETCORE_URLS=http://+:8088
AZURE_TOKEN_CREDENTIALS=dev
```

> `.env` is gitignored. The `.env.example` template is checked in as a reference.

> **Windows note:** write `.env` as UTF-8 **without** a byte order mark. `azd` reads the file
> during `azd ai agent init` and fails with `unexpected character` when a mark is present.

> **Local development on a machine without a managed identity:** set `AZURE_TOKEN_CREDENTIALS=dev`.
> `Program.cs` authenticates with `DefaultAzureCredential`. On a developer machine with no
> managed identity, `DefaultAzureCredential` probes the Azure Instance Metadata Service (IMDS,
> `169.254.169.254`) and blocks for a long time before every model call. `AZURE_TOKEN_CREDENTIALS=dev`
> restricts it to developer credentials (Azure CLI, Visual Studio, `azd`) and skips that probe.
> Only for local runs; the deployed agent uses the platform-injected managed identity.

## Run and test locally (hosting smoke test)

Local runs use two terminals: one hosts the agent, the other sends Responses requests to it.

> **Scope of local testing:** `SimpleAgent --local` sends requests directly to `http://localhost:8088` with a dummy API key and no Foundry caller context (`x-agent-foundry-call-id`). Locally, the host's `DefaultAzureCredential` authenticates to the Foundry Toolboxes MCP proxy as your own `az login` developer identity rather than delegating an incoming caller's identity. Use this step as a hosting and tool-discovery smoke test, and validate per-caller downstream user delegation (`UserEntraToken` / `OAuth2`) against the deployed Foundry hosted agent below.

**Terminal 1 — host the agent:**

```powershell
cd dotnet/samples/04-hosting/FoundryHostedAgents/responses/Hosted-WorkIQ
az login
dotnet run
```

The agent starts on `http://localhost:8088`.

**Terminal 2 — smoke-test the local host:**

PowerShell:

```powershell
cd dotnet/samples/04-hosting/FoundryHostedAgents/responses/Using-Samples/SimpleAgent
$env:AZURE_AI_AGENT_NAME = "hosted-workiq"
dotnet run -- --local
```

Bash:

```bash
cd dotnet/samples/04-hosting/FoundryHostedAgents/responses/Using-Samples/SimpleAgent
export AZURE_AI_AGENT_NAME="hosted-workiq"
dotnet run -- --local
```

Try:
- `List the Work IQ tools you have available.`

To exercise end-to-end downstream user delegation with meeting and chat queries, deploy to Foundry and invoke the hosted agent in the next section.

## Deploy to Foundry (source / ZIP)

`azd` scaffolds the project into a working folder, so every step below runs from an **empty
directory outside the repository**, and `-t` points at this sample's `azure.yaml`.

### Step 1: create the working directory and enter it

PowerShell:

```powershell
$work = Join-Path $env:TEMP "hosted-workiq-work"
mkdir $work
cd $work
```

### Step 2: scaffold the project

`azd ai agent init` copies the sample into a subfolder named `hosted-workiq` (the top-level `name:`
in `azure.yaml`) and writes the adopted `azure.yaml` and the `azd` environment there. It prompts
you to pick the Foundry project; `-d` is the name of an existing model deployment in that project.

PowerShell:

```powershell
$sample = "<repo>/dotnet/samples/04-hosting/FoundryHostedAgents/responses/Hosted-WorkIQ/azure.yaml"

azd auth login
azd ai agent init -t $sample -d <model-deployment>
```

### Step 3: deploy and invoke

Contributors changing the Agent Framework source: do the extra step in
[Deploy your local framework changes](#deploy-your-local-framework-changes-contributors) now,
before the commands below. Everyone else can ignore it.

```powershell
cd hosted-workiq
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME <model-deployment>
azd env set TOOLBOX_NAME teams-tools
azd deploy
azd ai agent invoke "How many meetings do I have tomorrow?"
azd ai agent invoke "List my recent Microsoft Teams chats." --new-conversation
```

`azd` packages the source into a ZIP (honoring `.agentignore`), uploads it, and Foundry runs
`dotnet restore` + `dotnet publish` on it during provisioning (`dependencyResolution: remote_build`
in `azure.yaml`). No Dockerfile, no container registry.

> Use `--output raw` on `azd ai agent invoke` to verify the underlying Work IQ tool calls
> (`workiq-calendar___ListCalendarView`, `workiq-teams___ListChats`) and confirm `isError` is `false`.

### Step 4: publish to Microsoft Teams and Microsoft 365 (optional)

1. Open the deployed agent in the Microsoft Foundry portal.
2. Select **Publish** -> **Teams and Microsoft Copilot** and follow [Publish agents to Microsoft Copilot and Microsoft Teams](https://learn.microsoft.com/azure/foundry/agents/how-to/publish-copilot).
3. Foundry registers the messaging endpoint automatically; end users sign in the first time they interact with the agent.

### Step 5: clean up

Delete only the test hosted agent when you are finished (do not run `azd down` against a shared Foundry project):

```bash
az rest --method delete \
  --url "<project-endpoint>/agents/hosted-workiq" \
  --url-parameters api-version=v1 force=true \
  --resource https://ai.azure.com
```

Then delete the temporary working directory.

## Deploy your local framework changes (contributors)

**Skip this section unless you are changing the Agent Framework itself.** The project restores the
**published** Agent Framework packages, and Foundry restores from nuget.org when it builds the
upload, so editing framework source in this repository changes nothing about the deployed agent.

The helper script packs your local framework source into NuGet packages and puts them **inside the
upload**, together with a `nuget.config` that points the restore at them. Run it in the flow above,
**between step 2 and step 3**:

PowerShell:

```powershell
cd $work
<repo>/dotnet/samples/04-hosting/FoundryHostedAgents/scripts/Add-LocalFrameworkFeed.ps1 -Path ./hosted-workiq
```

Bash:

```bash
cd "$WORK"
<repo>/dotnet/samples/04-hosting/FoundryHostedAgents/scripts/add-local-framework-feed.sh ./hosted-workiq
```

## Troubleshooting

- **`WorkIQ license check failed. Required service plan(s): [M365_COPILOT_BUSINESS_CHAT]`**:
  You are signed in with an Entra identity (such as an Azure admin or alt account) that does not
  have an M365 Copilot license. Sign in to Azure CLI (`az login`) and `azd` (`azd auth login`) with
  a licensed corporate account that has `Foundry User` access on the Foundry project.
- **`404 not_found: Conversation '<id>' not found`**:
  `azd` reuses the saved conversation per agent. After redeploying or deleting an agent, pass
  `--new-conversation` (and `--new-session` if needed).
- **For full hosted-agent deployment details**, see [Deploy a hosted agent from source code](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent-code).
