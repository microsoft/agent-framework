// Copyright (c) Microsoft. All rights reserved.

// Hosted Toolbox Auth Paths — OAuth consent REPL client.
//
// This REPL drives the Hosted-Toolbox-AuthPaths agent and, unlike the plain
// Using-Samples/SimpleAgent client, it understands the OAuth user-consent path.
//
// When a toolbox tool source is fronted by a per-user OAuth connection (for example a
// delegated Microsoft Graph or a Logic Apps connector), the Foundry toolbox proxy cannot
// call the tool until the end user has consented. The hosted agent surfaces that as an
// oauth_consent_request output item carrying a consent link, and marks the response
// incomplete. FoundryChatClient surfaces that item as a typed
// FoundryOAuthConsentRequestContent (distinct from mcp_approval_request /
// ToolApprovalRequestContent, which is the generic approve/deny tool gate). This client:
//   1. Reads FoundryOAuthConsentRequestContent items directly from the response contents.
//   2. PRINTS the consent link and waits for the user to press Enter once they have completed
//      the OAuth flow out of band. It never auto-opens a browser, so it works in headless,
//      SSH, container, and other non-GUI environments.
//   3. RE-SENDS the original prompt on the same session. The proxy now holds the user's
//      delegated token, so the retried tool call succeeds.
//
// Important: an OAuth consent request is resumed by RE-SENDING the prompt, NOT by replying
// with an approval item. Function-tool approvals use ToolApprovalResponseContent; hosted MCP
// approvals use the native OpenAI mcp_approval_response item.
//
// Required environment variables:
//   FOUNDRY_PROJECT_ENDPOINT   - Foundry project endpoint, or the local dev server base
//                                (e.g. http://localhost:8088/api/projects/local).
//   AZURE_AI_AGENT_NAME        - The registered server-side agent name
//                                (default: hosted-toolbox-auth-paths-agent).

using System.ClientModel;
using System.ClientModel.Primitives;
using Azure.AI.Extensions.OpenAI;
using Azure.Core;
using Azure.Identity;
using DotNetEnv;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Foundry;
using Microsoft.Extensions.AI;
using OpenAI.Responses;

// Load .env file if present (for local development)
Env.TraversePath().Load();

Uri projectEndpoint = new(Environment.GetEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT")
    ?? throw new InvalidOperationException("FOUNDRY_PROJECT_ENDPOINT is not set."));

string agentName = Environment.GetEnvironmentVariable("AZURE_AI_AGENT_NAME")
    ?? "hosted-toolbox-auth-paths-agent";

// Derive the per-agent OpenAI endpoint that hosted Foundry agents require.
Uri agentEndpoint = new($"{projectEndpoint}/agents/{agentName}/endpoint/protocols/openai");

var options = new ProjectOpenAIClientOptions();

if (projectEndpoint.Scheme == "http")
{
    // For local HTTP dev: present HTTPS to satisfy BearerTokenPolicy's TLS check, then swap
    // the request to the local server's standard /responses route before transport.
    Uri localResponsesEndpoint = new(projectEndpoint, "/responses");
    agentEndpoint = new UriBuilder(agentEndpoint) { Scheme = "https", Port = agentEndpoint.Port }.Uri;
    options.AddPolicy(new HttpSchemeRewritePolicy(localResponsesEndpoint), PipelinePosition.BeforeTransport);
}

FoundryAgent agent = new(
    agentEndpoint,
    new TokenCredentialProvider(new AzureCliCredential(), "https://ai.azure.com/.default"),
    options);

AgentSession session = await agent.CreateSessionAsync();

Console.ForegroundColor = ConsoleColor.Cyan;
Console.WriteLine($"""
    ══════════════════════════════════════════════════════════
    Hosted Toolbox Auth Paths — OAuth consent client
    Connected to: {agentEndpoint}
    Ask something that needs the OAuth-protected tool to trigger consent.
    Type a message or 'quit' to exit.
    ══════════════════════════════════════════════════════════
    """);
Console.ResetColor();
Console.WriteLine();

while (true)
{
    Console.ForegroundColor = ConsoleColor.Green;
    Console.Write("You> ");
    Console.ResetColor();

    string? input = Console.ReadLine();

    if (string.IsNullOrWhiteSpace(input)) { continue; }
    if (input.Equals("quit", StringComparison.OrdinalIgnoreCase)) { break; }

    try
    {
        AgentResponse response = await agent.RunAsync(input, session);

        // Resolve any consent or approval requests before showing the final answer. Each
        // round-trip either re-sends (OAuth consent) or replies with an approval decision
        // (function tools).
        while (true)
        {
            List<AIContent> contents = response.Messages
                .SelectMany(m => m.Contents)
                .ToList();

            // FoundryChatClient surfaces oauth_consent_request items as typed
            // FoundryOAuthConsentRequestContent instances carrying the validated HTTPS
            // ConsentLink, ServerLabel, RequestId, and ResponseId. It is resumed by RE-SENDING
            // the prompt (no reply item), because the proxy stores the user's delegated token
            // server-side keyed to the user.
            List<FoundryOAuthConsentRequestContent> consentRequests = contents
                .OfType<FoundryOAuthConsentRequestContent>()
                .DistinctBy(c => c.ConsentLink.AbsoluteUri, StringComparer.Ordinal)
                .ToList();

            if (consentRequests.Count > 0)
            {
                Console.ForegroundColor = ConsoleColor.Magenta;
                Console.WriteLine();
                Console.WriteLine("The agent needs your OAuth consent before it can call a tool on your behalf.");
                Console.WriteLine("Open the link(s) below in any browser and complete the sign-in / consent:");
                foreach (FoundryOAuthConsentRequestContent consent in consentRequests)
                {
                    Console.WriteLine();
                    if (!string.IsNullOrWhiteSpace(consent.ServerLabel))
                    {
                        Console.WriteLine($"[{consent.ServerLabel}]");
                    }

                    Console.WriteLine(consent.ConsentLink);
                }
                Console.WriteLine();
                Console.ResetColor();

                // Wait for the user to finish consent out of band. They can press Enter once done.
                // The value is not needed to resume — the proxy stores the delegated token
                // server-side keyed to the user.
                Console.Write("After completing consent, press Enter to continue... ");
                _ = Console.ReadLine();

                // Re-send the SAME prompt on the SAME session. The proxy now holds the user's
                // delegated token, so the retried tool call succeeds. Do NOT CreateResponse here.
                response = await agent.RunAsync(input, session);
                continue;
            }

            // Function-tool approval path (Y/N), included so the client also handles agents
            // that mix human-in-the-loop function approvals with OAuth consent.
            List<ToolApprovalRequestContent> approvals = contents
                .OfType<ToolApprovalRequestContent>()
                .ToList();

            if (approvals.Count == 0)
            {
                break;
            }

            List<ChatMessage> decisions = approvals.ConvertAll(approval =>
            {
                string name = approval.ToolCall switch
                {
                    FunctionCallContent functionCall => functionCall.Name,
                    McpServerToolCallContent mcpCall => mcpCall.Name,
                    _ => "tool",
                };
                Console.ForegroundColor = ConsoleColor.Yellow;
                Console.Write($"Approve tool call '{name}'? [Y/N] ");
                Console.ResetColor();
                bool approved = Console.ReadLine()?.Trim().Equals("Y", StringComparison.OrdinalIgnoreCase) ?? false;
                // Hosted MCP approval IDs use the mcpr_ wire prefix. They need the native OpenAI
                // response item; CreateResponse produces the Agent Framework function-tool shape.
                // When rejecting a function tool, tell the model not to retry the call.
                AIContent decision = approval.RequestId.StartsWith("mcpr_", StringComparison.Ordinal)
                    ? new AIContent
                    {
                        RawRepresentation = new McpToolCallApprovalResponseItem(approval.RequestId, approved),
                    }
                    : approved
                        ? approval.CreateResponse(approved: true)
                        : approval.CreateResponse(approved: false, reason: "The user rejected this tool call. Do not retry it.");
                return new ChatMessage(ChatRole.User, [decision]);
            });

            // Reuse the AgentSession so the client sends the same conversation id. An approval
            // response belongs to that explicit conversation; previous_response_id alone selects
            // the separate implicit-chain path, and the Responses API rejects sending both.
            response = await agent.RunAsync(decisions, session);
        }

        Console.ForegroundColor = ConsoleColor.Yellow;
        Console.WriteLine($"Agent> {response}");
        Console.ResetColor();
    }
    catch (Exception ex)
    {
        Console.ForegroundColor = ConsoleColor.Red;
        Console.WriteLine($"Error: {ex.Message}");
        Console.ResetColor();
    }

    Console.WriteLine();
}

Console.WriteLine("Goodbye!");

// ── Helpers ─────────────────────────────────────────────────────────────────────

/// <summary>
/// For Local Development Only.
/// Routes the per-agent HTTPS request to the local server's HTTP <c>/responses</c> endpoint while
/// satisfying the bearer-token policy's TLS check during pipeline construction.
/// </summary>
internal sealed class HttpSchemeRewritePolicy(Uri localResponsesEndpoint) : PipelinePolicy
{
    public override void Process(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
    {
        this.RewriteRequestUri(message);
        ProcessNext(message, pipeline, currentIndex);
    }

    public override async ValueTask ProcessAsync(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
    {
        this.RewriteRequestUri(message);
        await ProcessNextAsync(message, pipeline, currentIndex).ConfigureAwait(false);
    }

    private void RewriteRequestUri(PipelineMessage message) =>
        message.Request.Uri = localResponsesEndpoint;
}

// Adapts an Azure.Core TokenCredential to the System.ClientModel provider used by FoundryAgent's
// per-agent endpoint constructor.
internal sealed class TokenCredentialProvider(TokenCredential credential, string scope) : AuthenticationTokenProvider
{
    private readonly TokenRequestContext _tokenRequestContext = new([scope]);

    public override GetTokenOptions? CreateTokenOptions(IReadOnlyDictionary<string, object> properties) =>
        new(new Dictionary<string, object>());

    public override AuthenticationToken GetToken(GetTokenOptions options, CancellationToken cancellationToken)
    {
        AccessToken token = credential.GetToken(this._tokenRequestContext, cancellationToken);
        return new AuthenticationToken(token.Token, "Bearer", token.ExpiresOn);
    }

    public override async ValueTask<AuthenticationToken> GetTokenAsync(
        GetTokenOptions options,
        CancellationToken cancellationToken)
    {
        AccessToken token = await credential.GetTokenAsync(this._tokenRequestContext, cancellationToken).ConfigureAwait(false);
        return new AuthenticationToken(token.Token, "Bearer", token.ExpiresOn);
    }
}
