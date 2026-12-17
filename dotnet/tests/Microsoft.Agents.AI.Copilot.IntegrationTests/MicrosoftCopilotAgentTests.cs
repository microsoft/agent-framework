// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading.Tasks;
using Microsoft.Copilot;
using Microsoft.Copilot.Rpc;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Copilot.IntegrationTests;

[Trait("Category", "Integration")]
public class MicrosoftCopilotAgentTests
{
    private static CopilotClient CreateCopilotClient() =>
        new(new CopilotClientOptions { Mode = CopilotClientMode.CodingAgent });

    private static void SkipIfCopilotNotConfigured()
    {
        bool actionsAuth =
            string.Equals(Environment.GetEnvironmentVariable("GITHUB_ACTIONS"), "true", StringComparison.OrdinalIgnoreCase) &&
            !string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable("GITHUB_TOKEN"));
        bool localOptIn =
            string.Equals(
                Environment.GetEnvironmentVariable("RUN_COPILOT_INTEGRATION_TESTS"),
                "true",
                StringComparison.OrdinalIgnoreCase);

        if (!actionsAuth && !localOptIn)
        {
            Assert.Skip(
                "GitHub Actions auth is unavailable and RUN_COPILOT_INTEGRATION_TESTS is not true; " +
                "skipping Microsoft Copilot integration tests.");
        }
    }

    private static Task<PermissionDecision> OnPermissionRequestAsync(PermissionRequest request, PermissionInvocation invocation)
        => Task.FromResult(PermissionDecision.ApproveOnce());

    [Fact]
    public async Task RunAsync_WithSimplePrompt_ReturnsResponseAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        await using MicrosoftCopilotAgent agent = new(client, sessionOptions: null);
        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act
            AgentResponse response = await agent.RunAsync("What is 2 + 2? Answer with just the number.", session);

            // Assert
            Assert.NotNull(response);
            Assert.NotEmpty(response.Messages);
            Assert.Contains("4", response.Text);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    [Fact]
    public async Task RunStreamingAsync_WithSimplePrompt_ReturnsUpdatesAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        await using MicrosoftCopilotAgent agent = new(client, sessionOptions: null);
        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act
            List<AgentResponseUpdate> updates = [];
            await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("What is 2 + 2? Answer with just the number.", session))
            {
                updates.Add(update);
            }

            // Assert
            Assert.NotEmpty(updates);
            string fullText = string.Join("", updates.Select(u => u.Text));
            Assert.Contains("4", fullText);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    [Fact]
    public async Task RunAsync_WithFunctionTool_InvokesToolAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        bool toolInvoked = false;

        AIFunction weatherTool = AIFunctionFactory.Create((string location) =>
        {
            toolInvoked = true;
            return $"The weather in {location} is sunny with a high of 25C.";
        }, "GetWeather", "Get the weather for a given location.");

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        CreateSessionOptions sessionOptions = new()
        {
            Tools = new() { Definitions = [weatherTool] },
            Permissions = new() { OnRequest = OnPermissionRequestAsync },
            SystemMessage = new SystemMessageConfig
            {
                Mode = SystemMessageMode.Append,
                Content = "You are a weather assistant. Always use the GetWeather tool to answer weather questions.",
            },
        };

        await using MicrosoftCopilotAgent agent = new(client, sessionOptions);
        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act
            AgentResponse response = await agent.RunAsync("What's the weather like in Seattle?", session);

            // Assert
            Assert.NotNull(response);
            Assert.NotEmpty(response.Messages);
            Assert.True(toolInvoked);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    [Fact]
    public async Task RunAsync_WithApprovalRequiredTool_AsksAndExecutesWhenPermissionApprovesAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        bool toolInvoked = false;
        bool permissionRequested = false;

        AIFunction weatherTool = AIFunctionFactory.Create((string location) =>
        {
            toolInvoked = true;
            return $"The weather in {location} is sunny with a high of 25C.";
        }, "GetWeather", "Get the weather for a given location.");
        ApprovalRequiredAIFunction approvalRequiredTool = new(weatherTool);

        Task<PermissionDecision> OnPermissionRequestRecordingAsync(PermissionRequest request, PermissionInvocation invocation)
        {
            permissionRequested = true;
            return Task.FromResult(PermissionDecision.ApproveOnce());
        }

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        CreateSessionOptions sessionOptions = new()
        {
            Tools = new() { Definitions = [approvalRequiredTool] },
            Permissions = new() { OnRequest = OnPermissionRequestRecordingAsync },
            SystemMessage = new SystemMessageConfig
            {
                Mode = SystemMessageMode.Append,
                Content = "You are a weather assistant. Always use the GetWeather tool to answer weather questions.",
            },
        };

        await using MicrosoftCopilotAgent agent = new(client, sessionOptions);
        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act
            AgentResponse response = await agent.RunAsync("What's the weather like in Seattle?", session);

            // Assert - the provider-installed OnPreToolUse returns "ask" for the approval-required tool, routing the
            // decision to Permissions.OnRequest; the tool only runs because the permission handler approved it.
            Assert.NotNull(response);
            Assert.NotEmpty(response.Messages);
            Assert.True(permissionRequested);
            Assert.True(toolInvoked);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    [Fact]
    public async Task RunAsync_WithSession_MaintainsContextAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        await using MicrosoftCopilotAgent agent = new(
            client,
            instructions: "You are a helpful assistant. Keep your answers short.");

        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act - First turn
            AgentResponse response1 = await agent.RunAsync("My name is Alice.", session);
            Assert.NotNull(response1);

            // Act - Second turn using same session
            AgentResponse response2 = await agent.RunAsync("What is my name?", session);

            // Assert
            Assert.NotNull(response2);
            Assert.Contains("Alice", response2.Text, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    [Fact]
    public async Task RunAsync_WithSessionResume_ContinuesConversationAsync()
    {
        // Arrange - First agent instance starts a conversation
        SkipIfCopilotNotConfigured();

        string? sessionId = null;

        await using CopilotClient client1 = CreateCopilotClient();
        await client1.StartAsync();

        await using MicrosoftCopilotAgent agent1 = new(
            client1,
            instructions: "You are a helpful assistant. Keep your answers short.");

        AgentSession session1 = await agent1.CreateSessionAsync();

        try
        {
            await agent1.RunAsync("Remember this number: 42.", session1);

            sessionId = ((MicrosoftCopilotAgentSession)session1).SessionId;
            Assert.NotNull(sessionId);

            // Act - Second agent instance resumes the session
            await using CopilotClient client2 = CreateCopilotClient();
            await client2.StartAsync();

            await using MicrosoftCopilotAgent agent2 = new(
                client2,
                instructions: "You are a helpful assistant. Keep your answers short.");

            AgentSession session2 = await agent2.CreateSessionAsync(sessionId);
            AgentResponse response = await agent2.RunAsync("What number did I ask you to remember?", session2);

            // Assert
            Assert.NotNull(response);
            Assert.Contains("42", response.Text);
        }
        finally
        {
            if (sessionId is not null)
            {
                await client1.DeleteSessionAsync(sessionId);
            }
        }
    }

    [Fact]
    public async Task RunAsync_WithShellPermissions_ExecutesCommandAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        CreateSessionOptions sessionOptions = new()
        {
            Permissions = new() { OnRequest = OnPermissionRequestAsync },
        };

        await using MicrosoftCopilotAgent agent = new(client, sessionOptions);
        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act
            AgentResponse response = await agent.RunAsync("Run a shell command to print 'hello world'", session);

            // Assert
            Assert.NotNull(response);
            Assert.NotEmpty(response.Messages);
            Assert.Contains("hello", response.Text, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    [Fact]
    public async Task RunAsync_WithUrlPermissions_FetchesContentAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        CreateSessionOptions sessionOptions = new()
        {
            Permissions = new() { OnRequest = OnPermissionRequestAsync },
        };

        await using MicrosoftCopilotAgent agent = new(client, sessionOptions);
        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act
            AgentResponse response = await agent.RunAsync(
                "Fetch https://learn.microsoft.com/agent-framework/tutorials/quick-start and summarize its contents in one sentence", session);

            // Assert
            Assert.NotNull(response);
            Assert.Contains("Agent Framework", response.Text, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    [Fact]
    public async Task RunAsync_WithLocalMcpServer_UsesServerToolsAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        CreateSessionOptions sessionOptions = new()
        {
            Permissions = new() { OnRequest = OnPermissionRequestAsync },
            Mcp = new()
            {
                Servers = new Dictionary<string, McpServerConfig>
                {
                    ["filesystem"] = new McpStdioServerConfig
                    {
                        Command = "npx",
                        Args = ["-y", "@modelcontextprotocol/server-filesystem", "."],
                        Tools = ["*"],
                    },
                },
            },
        };

        await using MicrosoftCopilotAgent agent = new(client, sessionOptions);
        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act
            AgentResponse response = await agent.RunAsync("List the files in the current directory", session);

            // Assert
            Assert.NotNull(response);
            Assert.NotEmpty(response.Messages);
            Assert.NotEmpty(response.Text);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    [Fact]
    [Trait("Category", "IntegrationDisabled")]
    public async Task RunAsync_WithRemoteMcpServer_UsesServerToolsAsync()
    {
        // Arrange
        SkipIfCopilotNotConfigured();

        await using CopilotClient client = CreateCopilotClient();
        await client.StartAsync();

        CreateSessionOptions sessionOptions = new()
        {
            Permissions = new() { OnRequest = OnPermissionRequestAsync },
            Mcp = new()
            {
                Servers = new Dictionary<string, McpServerConfig>
                {
                    ["microsoft-learn"] = new McpHttpServerConfig
                    {
                        Url = "https://learn.microsoft.com/api/mcp",
                        Tools = ["*"],
                    },
                },
            },
        };

        await using MicrosoftCopilotAgent agent = new(client, sessionOptions);
        AgentSession session = await agent.CreateSessionAsync();

        try
        {
            // Act
            AgentResponse response = await agent.RunAsync("Search Microsoft Learn for 'Azure Functions' and summarize the top result", session);

            // Assert
            Assert.NotNull(response);
            Assert.Contains("Azure Functions", response.Text, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            await DeleteSessionAsync(client, session);
        }
    }

    private static async Task DeleteSessionAsync(CopilotClient client, AgentSession session)
    {
        if (session is MicrosoftCopilotAgentSession { SessionId: { } sessionId })
        {
            await client.DeleteSessionAsync(sessionId);
        }
    }
}
