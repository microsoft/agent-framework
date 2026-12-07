// Copyright (c) Microsoft. All rights reserved.

// Hosted Work IQ Agent — A Foundry hosted agent that connects to Microsoft 365 Work IQ
// (Microsoft Teams and Outlook Calendar MCP tools) through a Foundry Toolbox using
// delegated per-user authentication.
//
// Required environment variables:
//   FOUNDRY_PROJECT_ENDPOINT           - Foundry project endpoint. The Foundry hosted
//                                       runtime auto-injects it; set it locally for `dotnet run`.
//
// Optional:
//   FOUNDRY_MODEL (or AZURE_AI_MODEL_DEPLOYMENT_NAME)
//                                     - Model deployment name (default: gpt-5.4-mini)
//   TOOLBOX_NAME                      - Name of the Work IQ Foundry Toolbox to load
//                                       (default: teams-tools).
//                                       NOTE: All FOUNDRY_* and AGENT_* env-var prefixes (other
//                                       than the platform-injected ones above) are reserved by the
//                                       Foundry container platform and rejected at agent-create.
//                                       Use TOOLBOX_NAME, not FOUNDRY_TOOLBOX_NAME, for the
//                                       sample-owned toolbox name so it survives deployment.
//   AGENT_NAME                        - Defaults to "hosted-workiq".

using Azure.AI.Projects;
using Azure.Identity;
using DotNetEnv;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Foundry.Hosting;

// Load .env file if present (for local development) without overwriting real environment variables.
Env.NoClobber().TraversePath().Load();

string endpoint = System.Environment.GetEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT")
    ?? throw new InvalidOperationException("FOUNDRY_PROJECT_ENDPOINT is not set.");
string deploymentName = FirstNonBlank(
    System.Environment.GetEnvironmentVariable("FOUNDRY_MODEL"),
    System.Environment.GetEnvironmentVariable("AZURE_AI_MODEL_DEPLOYMENT_NAME"),
    "gpt-5.4-mini")!;
string toolboxName = FirstNonBlank(
    System.Environment.GetEnvironmentVariable("TOOLBOX_NAME"),
    "teams-tools")!;
string agentName = FirstNonBlank(
    System.Environment.GetEnvironmentVariable("AGENT_NAME"),
    "hosted-workiq")!;

// WARNING: DefaultAzureCredential is convenient for development but requires careful consideration in production.
// In production, consider using a specific credential (e.g., ManagedIdentityCredential) to avoid
// latency issues, unintended credential probing, and potential security risks from fallback mechanisms.
var credential = new DefaultAzureCredential();

// ── Create agent ─────────────────────────────────────────────────────────────

AIAgent agent = new AIProjectClient(new Uri(endpoint), credential)
    .AsAIAgent(
        model: deploymentName,
        instructions: """
            You are a helpful assistant with access to Microsoft Foundry Work IQ toolbox tools
            for Microsoft Teams and Outlook Calendar. Use the available tools to answer user
            questions concisely. If a tool reports a permission or license error, explain the
            error clearly to the user.
            """,
        name: agentName,
        description: "Hosted agent backed by Microsoft 365 Work IQ Teams and Calendar tools via Foundry Toolbox.");

// ── Build the host ────────────────────────────────────────────────────────────

var builder = WebApplication.CreateBuilder(args);

// Register the agent and Responses protocol handler.
builder.AddFoundryResponses(agent);

// Register the Work IQ Foundry Toolbox. The hosting layer connects to the project's managed
// toolbox MCP proxy and forwards the per-request call context so Work IQ runs in the signed-in
// caller's identity (UserEntraToken or OAuth2, as configured on the project connections).
#if USE_LOCAL_AGENT_FRAMEWORK_SOURCE
builder.Services.AddFoundryToolboxService(credential, toolboxName);
#else
// Published 1.28 uses the previous extension name. Remove this branch after the next release.
builder.Services.AddFoundryToolboxes(credential, toolboxName);
#endif

var app = builder.Build();
app.MapFoundryResponses();

app.Run();

static string? FirstNonBlank(params string?[] candidates) =>
    Array.Find(candidates, candidate => !string.IsNullOrWhiteSpace(candidate));
