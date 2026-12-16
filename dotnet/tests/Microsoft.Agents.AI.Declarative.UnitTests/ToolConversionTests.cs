// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Text.Json.Nodes;
using Microsoft.Agents.ObjectModel;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Declarative.UnitTests;

/// <summary>Tests conversion of declarative tool definitions into chat tools.</summary>
public sealed class ToolConversionTests
{
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void AsHostedMcpServerToolApprovalMode_PreservesGlobalPolicy(bool alwaysRequiresApproval)
    {
        // Arrange
        McpServerToolApprovalMode mode = alwaysRequiresApproval
            ? new McpServerToolAlwaysRequireApprovalMode.Builder().Build()
            : new McpServerToolNeverRequireApprovalMode.Builder().Build();

        // Act
        var hosted = mode.AsHostedMcpServerToolApprovalMode();

        // Assert
        Assert.Equal(alwaysRequiresApproval ? HostedMcpServerToolApprovalMode.AlwaysRequire : HostedMcpServerToolApprovalMode.NeverRequire, hosted);
    }

    [Fact]
    public void CreateHostedMcpTool_PreservesPerToolPolicyAndAllowedTools()
    {
        // Arrange
        var agent = AgentBotElementYaml.FromYaml(PromptAgents.AgentWithEverything);
        var toolBuilder = Assert.Single(agent.Tools.OfType<McpServerTool>()).ToBuilder();
        toolBuilder.ApprovalMode = new McpServerToolRequireSpecificApprovalMode.Builder
        {
            AlwaysRequireApprovalToolNames = ArrayExpression<string>.Literal(["UpdatePersonInfo", "DeletePersonInfo"]),
            NeverRequireApprovalToolNames = ArrayExpression<string>.Literal(["GetPersonInfo"])
        };

        // Act
        var hosted = toolBuilder.Build().CreateHostedMcpTool();

        // Assert
        Assert.Equal("PersonInfoTool", hosted.ServerName);
        Assert.Equal("https://my-mcp-endpoint.com/api", hosted.ServerAddress);
        Assert.Equal("Get information about a person.", hosted.ServerDescription);
        Assert.Equal(["GetPersonInfo", "UpdatePersonInfo", "DeletePersonInfo"], hosted.AllowedTools);
        var approval = Assert.IsType<HostedMcpServerToolRequireSpecificApprovalMode>(hosted.ApprovalMode);
        Assert.Equal(["UpdatePersonInfo", "DeletePersonInfo"], approval.AlwaysRequireApprovalToolNames);
        Assert.Equal(["GetPersonInfo"], approval.NeverRequireApprovalToolNames);
    }

    [Fact]
    public void CreateHostedMcpTool_LeavesOmittedMetadataUnset()
    {
        // Arrange
        var tool = new McpServerTool.Builder
        {
            ServerName = "review",
            Connection = new AnonymousConnection.Builder { Endpoint = "https://example.invalid/mcp" },
            ApprovalMode = new McpServerToolAlwaysRequireApprovalMode.Builder()
        }.Build();

        // Act
        var hosted = tool.CreateHostedMcpTool();

        // Assert
        Assert.Null(hosted.ServerDescription);
        Assert.Null(hosted.AllowedTools);
        Assert.Equal(HostedMcpServerToolApprovalMode.AlwaysRequire, hosted.ApprovalMode);
    }

    [Fact]
    public void AsHostedMcpServerToolApprovalMode_OmittedListsDoNotAddTools()
    {
        // Arrange
        var mode = new McpServerToolRequireSpecificApprovalMode.Builder().Build();

        // Act
        var hosted = mode.AsHostedMcpServerToolApprovalMode();

        // Assert
        var approval = Assert.IsType<HostedMcpServerToolRequireSpecificApprovalMode>(hosted);
        Assert.NotNull(approval.AlwaysRequireApprovalToolNames);
        Assert.NotNull(approval.NeverRequireApprovalToolNames);
        Assert.Empty(approval.AlwaysRequireApprovalToolNames);
        Assert.Empty(approval.NeverRequireApprovalToolNames);
    }

    [Theory]
    [InlineData("RemoteConnection", "https://example.invalid/mcp", typeof(ArgumentException), "tool")]
    [InlineData("AnonymousConnection", "''", typeof(ArgumentNullException), "Endpoint")]
    public void CreateHostedMcpTool_RejectsInvalidConnection(string connectionKind, string endpoint, Type exceptionType, string parameter)
    {
        // Arrange
        var agent = AgentBotElementYaml.FromYaml($"""
            kind: Prompt
            name: Review
            tools:
              - kind: mcp
                serverName: review
                connection:
                  kind: {connectionKind}
                  endpoint: {endpoint}
            """);
        var tool = Assert.Single(agent.Tools.OfType<McpServerTool>());

        // Act
        var exception = (ArgumentException)Assert.Throws(exceptionType, () => tool.CreateHostedMcpTool());

        // Assert
        Assert.Equal(parameter, exception.ParamName);
    }

    [Fact]
    public void CreateOrGetAITool_ReusesMatchingFunctionOtherwiseCreatesDeclaration()
    {
        // Arrange
        var definition = new InvokeClientTaskAction.Builder { Name = "Lookup", Description = "Find a report" }.Build();
        var matching = AIFunctionFactory.Create(() => "match", "Lookup");
        var other = AIFunctionFactory.Create(() => "other", "Other");

        // Act
        var registered = definition.CreateOrGetAITool([other, matching]);
        var fallback = Assert.IsAssignableFrom<AIFunctionDeclaration>(definition.CreateOrGetAITool([other]));

        // Assert
        Assert.Same(matching, registered);
        Assert.Equal("Lookup", fallback.Name);
        Assert.Equal("Find a report", fallback.Description);
        Assert.True(JsonNode.DeepEquals(
            JsonNode.Parse("""{"type":"object","properties":{},"additionalProperties":false}"""),
            JsonNode.Parse(fallback.JsonSchema.GetRawText())));
    }

    [Fact]
    public void CreateOrGetAITool_PreservesDeclaredInputSchema()
    {
        // Arrange
        var definition = new InvokeClientTaskAction.Builder
        {
            Name = "Lookup",
            ClientActionInputSchema = new RecordDataType.Builder
            {
                Properties = { ["id"] = new PropertyInfo.Builder { Type = DataType.Number, Description = "Report ID" } }
            }
        }.Build();

        // Act
        var declaration = Assert.IsAssignableFrom<AIFunctionDeclaration>(definition.CreateOrGetAITool(null));

        // Assert
        var id = declaration.JsonSchema.GetProperty("properties").GetProperty("id");
        Assert.Equal("number", id.GetProperty("type").GetString());
        Assert.Equal("Report ID", id.GetProperty("description").GetString());
    }

    [Fact]
    public void CreateFileSearchTool_OmittedOptionsDoNotSetProviderConstraints()
    {
        // Arrange
        var tool = new FileSearchTool.Builder().Build();

        // Act
        var hosted = tool.CreateFileSearchTool();

        // Assert
        Assert.Null(hosted.MaximumResultCount);
        Assert.Null(hosted.Inputs);
    }

    [Fact]
    public void CreateFileSearchTool_ForwardsLimitAndVectorStoreOrder()
    {
        // Arrange
        var tool = new FileSearchTool.Builder
        {
            MaximumResultCount = 5,
            VectorStoreIds = ArrayExpression<string>.Literal(["store-two", "store-one"])
        }.Build();

        // Act
        var hosted = tool.CreateFileSearchTool();

        // Assert
        Assert.Equal(5, hosted.MaximumResultCount);
        Assert.NotNull(hosted.Inputs);
        Assert.Collection(hosted.Inputs,
            input => Assert.Equal("store-two", Assert.IsType<HostedVectorStoreContent>(input).VectorStoreId),
            input => Assert.Equal("store-one", Assert.IsType<HostedVectorStoreContent>(input).VectorStoreId));
    }
}
