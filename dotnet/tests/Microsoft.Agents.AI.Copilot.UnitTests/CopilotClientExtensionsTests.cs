// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using Microsoft.Copilot;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Copilot.UnitTests;

/// <summary>
/// Unit tests for the <see cref="CopilotClientExtensions"/> class.
/// </summary>
public sealed class CopilotClientExtensionsTests
{
    private static CopilotClient CreateCopilotClient() =>
        new(new CopilotClientOptions { Mode = CopilotClientMode.CodingAgent });

    [Fact]
    public void AsAIAgent_WithAllParameters_ReturnsMicrosoftCopilotAgentWithSpecifiedProperties()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();

        const string TestId = "test-agent-id";
        const string TestName = "Test Agent";
        const string TestDescription = "This is a test agent description";

        // Act
        var agent = copilotClient.AsAIAgent(ownsClient: false, id: TestId, name: TestName, description: TestDescription, tools: null);

        // Assert
        Assert.NotNull(agent);
        Assert.IsType<MicrosoftCopilotAgent>(agent);
        Assert.Equal(TestId, agent.Id);
        Assert.Equal(TestName, agent.Name);
        Assert.Equal(TestDescription, agent.Description);
    }

    [Fact]
    public void AsAIAgent_WithMinimalParameters_ReturnsMicrosoftCopilotAgent()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = copilotClient.AsAIAgent(ownsClient: false, tools: null);

        // Assert
        Assert.NotNull(agent);
        Assert.IsType<MicrosoftCopilotAgent>(agent);
    }

    [Fact]
    public void AsAIAgent_WithNullClient_ThrowsArgumentNullException()
    {
        // Arrange
        CopilotClient? copilotClient = null;

        // Act & Assert
        Assert.Throws<ArgumentNullException>(() => copilotClient!.AsAIAgent(sessionOptions: null));
    }

    [Fact]
    public void AsAIAgent_WithOwnsClient_ReturnsAgentThatOwnsClient()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = copilotClient.AsAIAgent(ownsClient: true, tools: null);

        // Assert
        Assert.NotNull(agent);
        Assert.IsType<MicrosoftCopilotAgent>(agent);
    }

    [Fact]
    public void AsAIAgent_WithTools_ReturnsAgentWithTools()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();
        List<AIFunctionDeclaration> tools = [AIFunctionFactory.Create(() => "test", "TestFunc", "Test function")];

        // Act
        var agent = copilotClient.AsAIAgent(tools: tools);

        // Assert
        Assert.NotNull(agent);
        Assert.IsType<MicrosoftCopilotAgent>(agent);
    }
}
