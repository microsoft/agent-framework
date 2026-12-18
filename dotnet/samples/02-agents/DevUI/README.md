# DevUI Samples

This folder contains samples demonstrating how to use the DevUI in ASP.NET Core applications.

## What is DevUI?

The DevUI provides an interactive web interface for testing and debugging AI agents during development.

## Samples

### [DevUI_Step01_BasicUsage](./DevUI_Step01_BasicUsage)

Shows how to add DevUI to an ASP.NET Core application with multiple agents and workflows.

**Run the sample:**
```bash
cd DevUI_Step01_BasicUsage
dotnet run
```
Then navigate to: https://localhost:50516/devui

### [DevUI_Step02_McpApprovals](./DevUI_Step02_McpApprovals)

Shows how to use hosted Model Context Protocol (MCP) tools (`HostedMcpServerTool`) and tool approvals (`AlwaysRequire`, `NeverRequire`, and `ApprovalRequiredAIFunction`) in DevUI with the Azure OpenAI Responses API and an in-memory session store.

**Run the sample:**
```bash
cd DevUI_Step02_McpApprovals
dotnet run
```
Then navigate to: https://localhost:50526/devui

## Requirements

- .NET 10.0 or later
- ASP.NET Core
- Azure OpenAI credentials

## Quick Start

To add DevUI to your application:

```csharp
var builder = WebApplication.CreateBuilder(args);

// Set up the chat client
builder.Services.AddChatClient(chatClient);

// Register your agents
builder.AddChatClientAgent("my-agent", "You are a helpful assistant.");

// Register services for OpenAI responses and conversations (also required for DevUI)
builder.Services.AddOpenAIResponses();
builder.Services.AddOpenAIConversations();

if (builder.Environment.IsDevelopment())
{
    builder.AddDevUI();
}

var app = builder.Build();

// Map endpoints for OpenAI responses and conversations (also required for DevUI)
app.MapOpenAIResponses();
app.MapOpenAIConversations();

if (builder.Environment.IsDevelopment())
{
    // Map DevUI endpoint to /devui
    app.MapDevUI();
}

app.Run();
```

Then navigate to `/devui` in your browser.
