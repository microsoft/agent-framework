// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
using System.Text.Json;
using Microsoft.Copilot;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Copilot.UnitTests;

/// <summary>
/// Unit tests for tool execution event projection in <see cref="MicrosoftCopilotAgent"/>.
/// </summary>
public sealed class ToolExecutionEventProjectionTests
{
    private static JsonElement ParseJson(string json) => JsonDocument.Parse(json).RootElement;

    private static MicrosoftCopilotAgent CreateAgent(string? id = null) =>
        new(new CopilotClient(new CopilotClientOptions { Mode = CopilotClientMode.CodingAgent }), ownsClient: false, id: id, tools: null);

    /// <summary>Explicitly missing SDK arguments do not create an argument dictionary.</summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void ConvertToAgentResponseUpdate_MissingJsonArgumentsRemainAbsent(bool explicitNull)
    {
        // Arrange
        var agent = CreateAgent("catalog");
        JsonElement arguments = explicitNull ? ParseJson("null") : default;
        var start = new ToolExecutionStartEvent
        {
            Data = new ToolExecutionStartData { ToolCallId = "call-search", ToolName = "searchCatalog", Arguments = arguments },
        };

        // Act
        var update = agent.ConvertToAgentResponseUpdate(start);

        // Assert
        Assert.Equal("catalog", update.AgentId);
        Assert.Equal(ChatRole.Assistant, update.Role);
        var call = Assert.IsType<FunctionCallContent>(Assert.Single(update.Contents));
        Assert.Equal("call-search", call.CallId);
        Assert.Equal("searchCatalog", call.Name);
        Assert.Null(call.Arguments);
        Assert.Same(start, call.RawRepresentation);
    }

    /// <summary>Older SDK events with scalar arguments keep the reported value for display.</summary>
    [Fact]
    public void ConvertToAgentResponseUpdate_ScalarArgumentRetainsDisplayValue()
    {
        // Arrange
        var agent = CreateAgent();
        var start = new ToolExecutionStartEvent
        {
            Data = new ToolExecutionStartData { ToolCallId = "call-search", ToolName = "searchCatalog", Arguments = ParseJson("\"notebooks\"") },
        };

        // Act
        var update = agent.ConvertToAgentResponseUpdate(start);

        // Assert
        var call = Assert.IsType<FunctionCallContent>(Assert.Single(update.Contents));
        Assert.Equal("call-search", call.CallId);
        Assert.NotNull(call.Arguments);
        Assert.Equal(new KeyValuePair<string, object?>("value", "notebooks"), Assert.Single(call.Arguments));
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionStartEvent_ProducesFunctionCallContent()
    {
        // Arrange
        var agent = CreateAgent("agent-1");

        var startEvent = new ToolExecutionStartEvent
        {
            Data = new ToolExecutionStartData
            {
                ToolCallId = "call-123",
                ToolName = "readFile",
                Arguments = ParseJson("{\"path\":\"/tmp/test.txt\"}")
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(startEvent);

        // Assert
        Assert.Equal(ChatRole.Assistant, result.Role);
        Assert.Equal("agent-1", result.AgentId);

        var content = Assert.Single(result.Contents);
        var functionCall = Assert.IsType<FunctionCallContent>(content);
        Assert.Equal("call-123", functionCall.CallId);
        Assert.Equal("readFile", functionCall.Name);
        Assert.NotNull(functionCall.Arguments);
        Assert.Equal("/tmp/test.txt", functionCall.Arguments!["path"]?.ToString());
        Assert.Same(startEvent, functionCall.RawRepresentation);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionStartEvent_WithNullArguments_ProducesNullArguments()
    {
        // Arrange
        var agent = CreateAgent();

        var startEvent = new ToolExecutionStartEvent
        {
            Data = new ToolExecutionStartData
            {
                ToolCallId = "call-456",
                ToolName = "listTools",
                Arguments = null
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(startEvent);

        // Assert
        var content = Assert.Single(result.Contents);
        var functionCall = Assert.IsType<FunctionCallContent>(content);
        Assert.Equal("call-456", functionCall.CallId);
        Assert.Equal("listTools", functionCall.Name);
        Assert.Null(functionCall.Arguments);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionStartEvent_WithNullData_ProducesEmptyFunctionCall()
    {
        // Arrange
        var agent = CreateAgent();

        var startEvent = new ToolExecutionStartEvent { Data = null! };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(startEvent);

        // Assert
        var content = Assert.Single(result.Contents);
        var functionCall = Assert.IsType<FunctionCallContent>(content);
        Assert.Equal(string.Empty, functionCall.CallId);
        Assert.Equal(string.Empty, functionCall.Name);
        Assert.Null(functionCall.Arguments);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionCompleteEvent_WithSuccess_ProducesFunctionResultContent()
    {
        // Arrange
        var agent = CreateAgent("agent-2");

        var completeEvent = new ToolExecutionCompleteEvent
        {
            Data = new ToolExecutionCompleteData
            {
                ToolCallId = "call-123",
                Success = true,
                Result = new ToolExecutionCompleteResult
                {
                    Content = "{\"users\":[{\"name\":\"Alice\"}]}"
                }
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(completeEvent);

        // Assert
        Assert.Equal(ChatRole.Tool, result.Role);
        Assert.Equal("agent-2", result.AgentId);

        var content = Assert.Single(result.Contents);
        var functionResult = Assert.IsType<FunctionResultContent>(content);
        Assert.Equal("call-123", functionResult.CallId);
        Assert.Equal("{\"users\":[{\"name\":\"Alice\"}]}", functionResult.Result);
        Assert.Same(completeEvent, functionResult.RawRepresentation);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionCompleteEvent_WithError_ProducesErrorResult()
    {
        // Arrange
        var agent = CreateAgent();

        var completeEvent = new ToolExecutionCompleteEvent
        {
            Data = new ToolExecutionCompleteData
            {
                ToolCallId = "call-789",
                Success = false,
                Error = new ToolExecutionCompleteError
                {
                    Code = "PERMISSION_DENIED",
                    Message = "Access denied to resource"
                }
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(completeEvent);

        // Assert
        Assert.Equal(ChatRole.Tool, result.Role);

        var content = Assert.Single(result.Contents);
        var functionResult = Assert.IsType<FunctionResultContent>(content);
        Assert.Equal("call-789", functionResult.CallId);
        Assert.Equal("Access denied to resource", functionResult.Result);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionCompleteEvent_WithFailureNoError_ProducesDefaultErrorMessage()
    {
        // Arrange
        var agent = CreateAgent();

        var completeEvent = new ToolExecutionCompleteEvent
        {
            Data = new ToolExecutionCompleteData
            {
                ToolCallId = "call-000",
                Success = false,
                Error = null
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(completeEvent);

        // Assert
        var content = Assert.Single(result.Contents);
        var functionResult = Assert.IsType<FunctionResultContent>(content);
        Assert.Equal("call-000", functionResult.CallId);
        Assert.Equal("Tool execution failed", functionResult.Result);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionCompleteEvent_WithNullData_ProducesEmptyResult()
    {
        // Arrange
        var agent = CreateAgent();

        var completeEvent = new ToolExecutionCompleteEvent { Data = null! };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(completeEvent);

        // Assert
        var content = Assert.Single(result.Contents);
        var functionResult = Assert.IsType<FunctionResultContent>(content);
        Assert.Equal(string.Empty, functionResult.CallId);
        Assert.Equal("Tool execution failed", functionResult.Result);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionStartEvent_WithMultipleArguments_ParsesAll()
    {
        // Arrange
        var agent = CreateAgent();

        var startEvent = new ToolExecutionStartEvent
        {
            Data = new ToolExecutionStartData
            {
                ToolCallId = "call-multi",
                ToolName = "queryTable",
                Arguments = ParseJson("{\"table\":\"incidents\",\"limit\":10,\"filter\":\"active=true\"}")
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(startEvent);

        // Assert
        var content = Assert.Single(result.Contents);
        var functionCall = Assert.IsType<FunctionCallContent>(content);
        Assert.Equal("call-multi", functionCall.CallId);
        Assert.Equal("queryTable", functionCall.Name);
        Assert.NotNull(functionCall.Arguments);
        Assert.Equal("incidents", functionCall.Arguments!["table"]?.ToString());
        Assert.Equal("10", functionCall.Arguments!["limit"]?.ToString());
        Assert.Equal("active=true", functionCall.Arguments!["filter"]?.ToString());
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionCompleteEvent_WithSuccessButNullResult_ProducesNullResult()
    {
        // Arrange
        var agent = CreateAgent();

        var completeEvent = new ToolExecutionCompleteEvent
        {
            Data = new ToolExecutionCompleteData
            {
                ToolCallId = "call-null-result",
                Success = true,
                Result = null
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(completeEvent);

        // Assert
        var content = Assert.Single(result.Contents);
        var functionResult = Assert.IsType<FunctionResultContent>(content);
        Assert.Equal("call-null-result", functionResult.CallId);
        Assert.Null(functionResult.Result);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionStartEvent_WithEmptyObjectArguments_ProducesEmptyDictionary()
    {
        // Arrange
        var agent = CreateAgent();

        var startEvent = new ToolExecutionStartEvent
        {
            Data = new ToolExecutionStartData
            {
                ToolCallId = "call-empty",
                ToolName = "noArgsTool",
                Arguments = ParseJson("{}")
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(startEvent);

        // Assert
        var content = Assert.Single(result.Contents);
        var functionCall = Assert.IsType<FunctionCallContent>(content);
        Assert.Equal("call-empty", functionCall.CallId);
        Assert.NotNull(functionCall.Arguments);
        Assert.Empty(functionCall.Arguments!);
    }

    /// <summary>
    /// Verifies tool-call projection for JSON arguments without named properties.
    /// </summary>
    [Theory]
    [InlineData("null", null)]
    [InlineData("\"north\"", "north")]
    [InlineData("[1,2]", "[1,2]")]
    public void ConvertToAgentResponseUpdate_NonObjectJsonArguments_PreservesValueWhenPresent(string json, string? expectedValue)
    {
        // Arrange
        var agent = CreateAgent();
        using var document = JsonDocument.Parse(json);
        var startEvent = new ToolExecutionStartEvent
        {
            Data = new ToolExecutionStartData
            {
                ToolCallId = "call-1",
                ToolName = "summarize",
                Arguments = document.RootElement,
            },
        };

        // Act
        AgentResponseUpdate update = agent.ConvertToAgentResponseUpdate(startEvent);

        // Assert
        var call = Assert.IsType<FunctionCallContent>(Assert.Single(update.Contents));
        if (expectedValue is null)
        {
            Assert.Null(call.Arguments);
        }
        else
        {
            Assert.NotNull(call.Arguments);
            var argument = Assert.Single(call.Arguments);
            Assert.Equal("value", argument.Key);
            Assert.Equal(expectedValue, argument.Value);
        }
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_ToolExecutionStartEvent_WithNestedJsonArguments_ParsesTopLevel()
    {
        // Arrange
        var agent = CreateAgent();

        var startEvent = new ToolExecutionStartEvent
        {
            Data = new ToolExecutionStartData
            {
                ToolCallId = "call-nested",
                ToolName = "complexTool",
                Arguments = ParseJson("{\"config\":{\"timeout\":30},\"name\":\"test\"}")
            }
        };

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(startEvent);

        // Assert
        var content = Assert.Single(result.Contents);
        var functionCall = Assert.IsType<FunctionCallContent>(content);
        Assert.Equal("call-nested", functionCall.CallId);
        Assert.NotNull(functionCall.Arguments);
        Assert.Equal("test", functionCall.Arguments!["name"]?.ToString());
        Assert.NotNull(functionCall.Arguments!["config"]);
    }
}
