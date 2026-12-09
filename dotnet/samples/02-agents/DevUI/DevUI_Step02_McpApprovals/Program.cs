// Copyright (c) Microsoft. All rights reserved.

// This sample demonstrates hosted Model Context Protocol (MCP) tools and human-in-the-loop tool approvals in DevUI.

using System.ClientModel.Primitives;
using System.ComponentModel;
using Azure.Identity;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.DevUI;
using Microsoft.Agents.AI.Hosting;
using Microsoft.Extensions.AI;
using OpenAI;

#pragma warning disable MEAI001 // HostedMcpServerTool and ApprovalRequiredAIFunction are experimental.
#pragma warning disable OPENAI001 // OpenAI Responses client is experimental.

namespace DevUI_Step02_McpApprovals;

/// <summary>
/// Sample demonstrating hosted MCP tools and tool approval continuation in DevUI.
/// </summary>
/// <remarks>
/// This sample shows how to:
/// 1. Configure an Azure OpenAI Responses client (required for <see cref="HostedMcpServerTool"/>)
/// 2. Register hosted MCP agents with both approval-required and auto-approved tools
/// 3. Register a local <see cref="ApprovalRequiredAIFunction"/> agent for side-by-side comparison
/// 4. Configure <c>WithInMemorySessionStore</c> so DevUI can resume approvals across HTTP requests
/// </remarks>
internal static class Program
{
    private const string MicrosoftLearnMcpServerName = "microsoft_learn";
    private const string MicrosoftLearnMcpServerUrl = "https://learn.microsoft.com/api/mcp";
    private const string MicrosoftDocsSearchToolName = "microsoft_docs_search";

    /// <summary>
    /// Entry point that starts an ASP.NET Core web server with DevUI and MCP approval agents.
    /// </summary>
    /// <param name="args">Command line arguments.</param>
    private static void Main(string[] args)
    {
        var builder = WebApplication.CreateBuilder(args);

        // Set up the Azure OpenAI Responses client. HostedMcpServerTool requires the Responses API.
        Uri endpoint = AzureOpenAIEndpoint.From(
            builder.Configuration["AZURE_OPENAI_ENDPOINT"])
            ?? throw new InvalidOperationException("AZURE_OPENAI_ENDPOINT is not set.");
        var deploymentName = builder.Configuration["AZURE_OPENAI_DEPLOYMENT_NAME"] ?? "gpt-5.4-mini";

        // WARNING: DefaultAzureCredential is convenient for development but requires careful consideration in production.
        // In production, consider using a specific credential (e.g., ManagedIdentityCredential) to avoid
        // latency issues, unintended credential probing, and potential security risks from fallback mechanisms.
        IChatClient responsesChatClient = new OpenAIClient(
            new BearerTokenPolicy(new DefaultAzureCredential(), "https://ai.azure.com/.default"),
            new OpenAIClientOptions { Endpoint = endpoint })
            .GetResponsesClient()
            .AsIChatClient(deploymentName);

        builder.Services.AddChatClient(responsesChatClient);

        // Agent 1: Hosted MCP tool requiring human approval before execution.
        // A session store is required so the server preserves the pending approval request
        // and session state across the separate approval HTTP request from DevUI.
        builder.AddAIAgent("mcp-docs-approval", (sp, name) =>
        {
            var mcpToolWithApproval = new HostedMcpServerTool(
                serverName: MicrosoftLearnMcpServerName,
                serverAddress: MicrosoftLearnMcpServerUrl)
            {
                AllowedTools = [MicrosoftDocsSearchToolName],
                ApprovalMode = HostedMcpServerToolApprovalMode.AlwaysRequire
            };

            return new ChatClientAgent(
                name: name,
                instructions: "You answer technical questions by searching Microsoft Learn documentation using your MCP tool.",
                tools: [mcpToolWithApproval],
                chatClient: sp.GetRequiredService<IChatClient>(),
                services: sp);
        })
        // By default, the session store requires an isolation key and rejects every request without one.
        // This sample is a single-user local DevUI demo with no IsolationKeyProvider, so it allows
        // requests without a key. For multi-user hosting, configure an IsolationKeyProvider and a
        // persistent AgentSessionStore and remove AllowMissingIsolationKey.
        .WithInMemorySessionStore(configureIsolation: o => o.AllowMissingIsolationKey = true);

        // Agent 2: Hosted MCP tool with automatic approval (demonstrates mcp_call streaming and storage).
        builder.AddAIAgent("mcp-docs-auto", (sp, name) =>
        {
            var mcpToolAutoApproved = new HostedMcpServerTool(
                serverName: MicrosoftLearnMcpServerName,
                serverAddress: MicrosoftLearnMcpServerUrl)
            {
                AllowedTools = [MicrosoftDocsSearchToolName],
                ApprovalMode = HostedMcpServerToolApprovalMode.NeverRequire
            };

            return new ChatClientAgent(
                name: name,
                instructions: "You answer technical questions by searching Microsoft Learn documentation using your MCP tool.",
                tools: [mcpToolAutoApproved],
                chatClient: sp.GetRequiredService<IChatClient>(),
                services: sp);
        });

        // Agent 3: Local function tool requiring approval (for comparison with hosted MCP approvals).
        builder.AddAIAgent("local-function-approval", (sp, name) =>
        {
            AIFunction weatherTool = new ApprovalRequiredAIFunction(
                AIFunctionFactory.Create(GetWeather, name: "get_weather"));

            return new ChatClientAgent(
                name: name,
                instructions: "You are a helpful assistant. Use the weather tool when asked about weather.",
                tools: [weatherTool],
                chatClient: sp.GetRequiredService<IChatClient>(),
                services: sp);
        })
        .WithInMemorySessionStore(configureIsolation: o => o.AllowMissingIsolationKey = true);

        builder.Services.AddOpenAIResponses();
        builder.Services.AddOpenAIConversations();

        if (builder.Environment.IsDevelopment())
        {
            builder.AddDevUI();
        }

        var app = builder.Build();

        app.MapOpenAIResponses();
        app.MapOpenAIConversations();

        if (builder.Environment.IsDevelopment())
        {
            app.MapDevUI();
        }

        Console.WriteLine("DevUI is available at: https://localhost:50526/devui");
        Console.WriteLine("OpenAI Responses API is available at: https://localhost:50526/v1/responses");
        Console.WriteLine("Press Ctrl+C to stop the server.");

        app.Run();
    }

    [Description("Get the weather for a given location.")]
    private static string GetWeather([Description("The location to get the weather for.")] string location)
        => $"The weather in {location} is cloudy with a high of 15°C.";
}
