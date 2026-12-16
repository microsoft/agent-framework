// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Linq;
using System.Text.Json;
using Azure.AI.AgentServer.Responses;
using Azure.AI.AgentServer.Responses.Models;
using Microsoft.Extensions.AI;
using OpenAI.Responses;
using MeaiTextContent = Microsoft.Extensions.AI.TextContent;
using OpenAIContext = OpenAI.OpenAIContext;

#pragma warning disable OPENAI001 // Experimental Responses API surfaces

namespace Microsoft.Agents.AI.Foundry.Hosting.Responses.UnitTests;

public class InputConverterTests
{
    [Fact]
    public void ConvertInputToMessages_EmptyRequest_ReturnsEmptyList()
    {
        var request = CreateRequestWithInput(Array.Empty<object>());

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Empty(messages);
    }

    [Fact]
    public void ConvertInputToMessages_UserTextMessage_ReturnsUserMessage()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_001",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_text", text = "Hello, agent!" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Equal(ChatRole.User, messages[0].Role);
        Assert.Contains(messages[0].Contents, c => c is MeaiTextContent tc && tc.Text == "Hello, agent!");
    }

    [Fact]
    public void ConvertInputToMessages_FunctionCallOutput_ReturnsToolMessage()
    {
        var input = new[]
        {
            new
            {
                type = "function_call_output",
                id = "fc_out_001",
                call_id = "call_123",
                output = "42"
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Equal(ChatRole.Tool, messages[0].Role);
        var funcResult = messages[0].Contents.OfType<FunctionResultContent>().FirstOrDefault();
        Assert.NotNull(funcResult);
        Assert.Equal("call_123", funcResult.CallId);
    }

    [Fact]
    public void ConvertInputToMessages_FunctionToolCall_ReturnsAssistantMessage()
    {
        var input = new[]
        {
            new
            {
                type = "function_call",
                id = "fc_001",
                call_id = "call_456",
                name = "get_weather",
                arguments = "{\"location\": \"Seattle\"}"
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Equal(ChatRole.Assistant, messages[0].Role);
        var funcCall = messages[0].Contents.OfType<FunctionCallContent>().FirstOrDefault();
        Assert.NotNull(funcCall);
        Assert.Equal("call_456", funcCall.CallId);
        Assert.Equal("get_weather", funcCall.Name);
    }

    [Fact]
    public void ConvertInputToMessages_MultipleItems_ReturnsAllMessages()
    {
        var input = new object[]
        {
            new
            {
                type = "message",
                id = "msg_001",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_text", text = "What's the weather?" } }
            },
            new
            {
                type = "function_call",
                id = "fc_001",
                call_id = "call_789",
                name = "get_weather",
                arguments = "{}"
            },
            new
            {
                type = "function_call_output",
                id = "fc_out_001",
                call_id = "call_789",
                output = "Sunny, 72°F"
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Equal(3, messages.Count);
        Assert.Equal(ChatRole.User, messages[0].Role);
        Assert.Equal(ChatRole.Assistant, messages[1].Role);
        Assert.Equal(ChatRole.Tool, messages[2].Role);
    }

    [Fact]
    public void ConvertToChatOptions_SetsTemperatureAndTopP()
    {
        var request = new CreateResponseOptions { Temperature = 0.7f, TopP = 0.9f, MaxOutputTokenCount = 1000, Model = "gpt-4o" };

        var options = InputConverter.ConvertToChatOptions(request);

        Assert.Equal(0.7f, options.Temperature);
        Assert.Equal(0.9f, options.TopP);
        Assert.Equal(1000, options.MaxOutputTokens);
        Assert.Null(options.ModelId);
    }

    [Fact]
    public void ConvertToChatOptions_NullValues_SetsNulls()
    {
        var request = new CreateResponseOptions();

        var options = InputConverter.ConvertToChatOptions(request);

        Assert.Null(options.Temperature);
        Assert.Null(options.TopP);
        Assert.Null(options.MaxOutputTokens);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_OutputMessage_ReturnsAssistantMessage()
    {
        var outputMsg = ResponseItem.CreateAssistantMessageItem("Hello from assistant");
        outputMsg.Id = "out_001";

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        Assert.Single(messages);
        Assert.Equal(ChatRole.Assistant, messages[0].Role);
        Assert.Contains(messages[0].Contents, c => c is MeaiTextContent tc && tc.Text == "Hello from assistant");
    }

    /// <summary>Instruction messages retain their role and the order of their attachments when replayed.</summary>
    [Theory]
    [InlineData(MessageRole.Developer, "developer")]
    [InlineData(MessageRole.System, "system")]
    public void ConvertOutputItemsToMessages_InstructionMessageWithAttachments_PreservesRoleAndContentOrder(MessageRole role, string expectedRole)
    {
        // Arrange
        var imageUri = new Uri("https://example.com/chart.png");
        ResponseContentPart[] parts =
        [
            ResponseContentPart.CreateInputTextPart("Review these attachments."),
            ResponseContentPart.CreateInputImagePart(imageUri, ResponseImageDetailLevel.Auto),
            ResponseContentPart.CreateInputFilePart(BinaryData.FromBytes("%PDF"u8.ToArray()), "application/pdf", "report.pdf"),
        ];
        var outputMessage = role == MessageRole.Developer
            ? ResponseItem.CreateDeveloperMessageItem(parts)
            : ResponseItem.CreateSystemMessageItem(parts);
        outputMessage.Id = "out_attachments";

        // Act
        var message = Assert.Single(InputConverter.ConvertOutputItemsToMessages([outputMessage]));

        // Assert
        Assert.Equal(new ChatRole(expectedRole), message.Role);
        Assert.Collection(
            message.Contents,
            content => Assert.Equal("Review these attachments.", Assert.IsType<MeaiTextContent>(content).Text),
            content => Assert.Equal(imageUri, Assert.IsType<UriContent>(content).Uri),
            content =>
            {
                var file = Assert.IsType<DataContent>(content);
                Assert.Equal("%PDF"u8.ToArray(), file.Data.ToArray());
                Assert.NotNull(file.AdditionalProperties);
                Assert.Equal("report.pdf", file.AdditionalProperties["filename"]);
            });
    }

    [Fact]
    public void ConvertOutputItemsToMessages_FunctionToolCall_ReturnsAssistantMessage()
    {
        var funcCall = new FunctionCallResponseItem(
            callId: "call_abc",
            functionName: "search",
            functionArguments: BinaryData.FromString("{\"query\": \"test\"}"));

        var messages = InputConverter.ConvertOutputItemsToMessages([funcCall]);

        Assert.Single(messages);
        Assert.Equal(ChatRole.Assistant, messages[0].Role);
        var content = messages[0].Contents.OfType<FunctionCallContent>().FirstOrDefault();
        Assert.NotNull(content);
        Assert.Equal("call_abc", content.CallId);
        Assert.Equal("search", content.Name);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_FunctionToolCallOutput_ReturnsToolMessage()
    {
        var funcOutput = new FunctionCallOutputResponseItem(
            callId: "call_def",
            functionOutput: "result data");

        var messages = InputConverter.ConvertOutputItemsToMessages([funcOutput]);

        Assert.Single(messages);
        Assert.Equal(ChatRole.Tool, messages[0].Role);
        var result = messages[0].Contents.OfType<FunctionResultContent>().FirstOrDefault();
        Assert.NotNull(result);
        Assert.Equal("call_def", result.CallId);
        Assert.Equal("result data", result.Result as string);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_FunctionToolCallOutput_LegacyRawJsonArray_PassesThrough()
    {
        var funcOutput = new FunctionCallOutputResponseItem(
            callId: "call_legacy",
            functionOutput: "[{\"id\":1}]");

        var messages = InputConverter.ConvertOutputItemsToMessages([funcOutput]);

        var result = messages[0].Contents.OfType<FunctionResultContent>().FirstOrDefault();
        Assert.NotNull(result);
        Assert.Equal("[{\"id\":1}]", result.Result as string);
    }

    [Theory]
    [InlineData("")]
    [InlineData("First line\nSecond line")]
    public void ConvertOutputItemsToMessages_FunctionToolCallOutput_PreservesLegacyLiteralText(string payload)
    {
        // Arrange
        var output = new FunctionCallOutputResponseItem(
            callId: "call_legacy",
            functionOutput: payload);

        // Act
        var message = Assert.Single(InputConverter.ConvertOutputItemsToMessages([output]));

        // Assert
        Assert.Equal(ChatRole.Tool, message.Role);
        var result = Assert.IsType<FunctionResultContent>(Assert.Single(message.Contents));
        Assert.Equal("call_legacy", result.CallId);
        Assert.Equal(payload, Assert.IsType<string>(result.Result));
    }

    /// <summary>A stored, incomplete tool result retains its correlation ID even when no payload was saved.</summary>
    [Fact]
    public void ConvertOutputItemsToMessages_FunctionToolCallOutputWithoutPayload_RestoresEmptyResult()
    {
        // Arrange
        var output = ReadOutputItem("""{"type":"function_call_output","id":"fco_inventory","call_id":"call_inventory"}""");

        // Act
        var message = Assert.Single(InputConverter.ConvertOutputItemsToMessages([output]));

        // Assert
        Assert.Equal(ChatRole.Tool, message.Role);
        var result = Assert.IsType<FunctionResultContent>(Assert.Single(message.Contents));
        Assert.Equal("call_inventory", result.CallId);
        Assert.Equal(string.Empty, Assert.IsType<string>(result.Result));
    }

    [Fact]
    public void ConvertOutputItemsToMessages_LocalToolboxMcpCall_RestoresFunctionTranscript()
    {
        // Arrange
        var stateBag = new AgentSessionStateBag();
        LocalMcpCallIdMap.Record(
            stateBag,
            "mcp_wire_1",
            "call_inner_1",
            "search",
            "search",
            "agent-tools");
        var mcpCall = NewMcpCall(
            "mcp_wire_1",
            "agent-tools",
            "search",
            "{\"q\":\"weather\"}",
            "sunny",
            McpToolCallStatus.Completed);

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([mcpCall], stateBag);

        // Assert
        Assert.Equal(2, messages.Count);
        var functionCall = Assert.IsType<FunctionCallContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("call_inner_1", functionCall.CallId);
        Assert.Equal("search", functionCall.Name);
        Assert.Equal("weather", Assert.IsType<JsonElement>(functionCall.Arguments!["q"]).GetString());
        var functionResult = Assert.IsType<FunctionResultContent>(Assert.Single(messages[1].Contents));
        Assert.Equal("call_inner_1", functionResult.CallId);
        Assert.Equal("sunny", functionResult.Result);
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, false)]
    [InlineData(true, true)]
    public void ConvertOutputItemsToMessages_ProviderMcpCall_RestoresResultOnlyWhenComplete(bool completed, bool hasSavedCalls)
    {
        // Arrange
        var stateBag = hasSavedCalls ? new AgentSessionStateBag() : null;
        if (stateBag is not null)
        {
            NativeMcpCallIdMap.Record(stateBag, "mcp_wire_other", "other_call", "lookup", "remote-server");
        }

        var mcpCall = NewMcpCall(
            "mcp_wire_2",
            "remote-server",
            "search",
            "{\"q\":\"weather\"}",
            completed ? "sunny" : string.Empty,
            completed ? McpToolCallStatus.Completed : McpToolCallStatus.InProgress);

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([mcpCall], stateBag);

        // Assert
        Assert.Equal(completed ? 2 : 1, messages.Count);
        Assert.Equal(ChatRole.Assistant, messages[0].Role);
        var call = Assert.IsType<McpServerToolCallContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("mcp_wire_2", call.CallId);
        Assert.Equal("remote-server", call.ServerName);
        Assert.Equal("search", call.Name);
        if (completed)
        {
            Assert.Equal(ChatRole.Tool, messages[1].Role);
            var result = Assert.IsType<McpServerToolResultContent>(Assert.Single(messages[1].Contents));
            Assert.Equal("mcp_wire_2", result.CallId);
            Assert.Equal("sunny", Assert.IsType<MeaiTextContent>(Assert.Single(result.Outputs!)).Text);
        }
    }

    [Theory]
    [InlineData(McpToolCallStatus.Failed)]
    [InlineData(McpToolCallStatus.Incomplete)]
    public void ConvertOutputItemsToMessages_LocalMcpNonSuccess_PreservesFailure(
        McpToolCallStatus status)
    {
        // Arrange
        var stateBag = new AgentSessionStateBag();
        LocalMcpCallIdMap.Record(
            stateBag,
            "mcp_wire_failure",
            "call_failure",
            "local_search",
            "search",
            "local-mcp");
        var mcpCall = NewMcpCall(
            "mcp_wire_failure",
            "local-mcp",
            "search",
            "{}",
            "partial output",
            status,
            BinaryData.FromString("""{"message":"tool failed"}"""));

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([mcpCall], stateBag);

        // Assert
        FunctionResultContent result = Assert.IsType<FunctionResultContent>(
            Assert.Single(messages[1].Contents));
        Assert.NotNull(result.Exception);
        Assert.Contains("tool failed", result.Exception!.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(McpToolCallStatus.Failed)]
    [InlineData(McpToolCallStatus.Incomplete)]
    public void ConvertOutputItemsToMessages_NativeMcpNonSuccess_PreservesFailure(
        McpToolCallStatus status)
    {
        // Arrange
        var mcpCall = NewMcpCall(
            "mcp_native_failure",
            "remote-server",
            "search",
            "{}",
            "partial output",
            status,
            BinaryData.FromString("""{"message":"tool failed"}"""));

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([mcpCall]);

        // Assert
        McpServerToolResultContent result = Assert.IsType<McpServerToolResultContent>(
            Assert.Single(messages[1].Contents));
        ErrorContent error = Assert.IsType<ErrorContent>(Assert.Single(result.Outputs!));
        Assert.Contains("tool failed", error.Message, StringComparison.Ordinal);
    }

    /// <summary>Incomplete provider error details still produce a correlated error on transcript replay.</summary>
    [Theory]
    [InlineData(null)]
    [InlineData("""{"message":""}""")]
    [InlineData("""{"code":"timeout"}""")]
    [InlineData("incomplete provider message")]
    public void ConvertOutputItemsToMessages_NativeMcpNonSuccess_FallsBackToStatus(string? providerError)
    {
        // Arrange
        var mcpCall = NewMcpCall(
            "mcp_timeout",
            "remote-server",
            "lookup",
            "{}",
            "partial output",
            McpToolCallStatus.Incomplete,
            providerError is null ? null : BinaryData.FromString(providerError));

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([mcpCall]);

        // Assert
        Assert.Collection(messages,
            call =>
            {
                Assert.Equal(ChatRole.Assistant, call.Role);
                Assert.Equal("mcp_timeout", Assert.IsType<McpServerToolCallContent>(Assert.Single(call.Contents)).CallId);
            },
            tool =>
            {
                Assert.Equal(ChatRole.Tool, tool.Role);
                var result = Assert.IsType<McpServerToolResultContent>(Assert.Single(tool.Contents));
                Assert.Equal("mcp_timeout", result.CallId);
                Assert.NotNull(result.Outputs);
                var error = Assert.IsType<ErrorContent>(Assert.Single(result.Outputs));
                Assert.Contains("Incomplete", error.Message, StringComparison.OrdinalIgnoreCase);
            });
    }

    [Fact]
    public void ConvertOutputItemsToMessages_LocalToolboxMcpCall_MismatchedIdentityThrows()
    {
        // Arrange
        var stateBag = new AgentSessionStateBag();
        LocalMcpCallIdMap.Record(
            stateBag,
            "mcp_wire_3",
            "call_inner_3",
            "search",
            "search",
            "agent-tools");
        var mcpCall = NewMcpCall(
            "mcp_wire_3",
            "different-server",
            "search",
            "{}",
            "sunny",
            McpToolCallStatus.Completed);

        // Act
        var exception = Assert.Throws<InvalidOperationException>(
            () => InputConverter.ConvertOutputItemsToMessages([mcpCall], stateBag));

        // Assert
        Assert.Contains("does not match", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void ConvertInputToMessages_FunctionCallOutput_JsonStringPayload_Unwraps()
    {
        // Spec-compliant inbound payload — a JSON string literal — must be unwrapped so
        // FunctionResultContent.Result is the original tool result text, not the JSON-encoded form.
        var input = new[]
        {
            new
            {
                type = "function_call_output",
                id = "fc_out_002",
                call_id = "call_456",
                output = "sunny"
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        var funcResult = messages[0].Contents.OfType<FunctionResultContent>().FirstOrDefault();
        Assert.NotNull(funcResult);
        Assert.Equal("sunny", funcResult.Result as string);
    }

    /// <summary>Structured JSON-shaped payloads stored in function_call_output retain their text on replay.</summary>
    [Theory]
    [InlineData("""{"stock":3}""", """{"stock":3}""")]
    [InlineData("""["notebook","pencil"]""", """["notebook","pencil"]""")]
    [InlineData("null", "null")]
    public void ConvertInputToMessages_FunctionCallOutput_ReplaysLegacyPayload(string outputText, string expected)
    {
        // Arrange
        var request = new CreateResponseOptions();
        request.InputItems.Add(new FunctionCallOutputResponseItem("inventory", outputText) { Id = "fc_out" });

        // Act
        var messages = InputConverter.ConvertInputToMessages(request);

        // Assert
        var message = Assert.Single(messages);
        Assert.Equal(ChatRole.Tool, message.Role);
        var result = Assert.IsType<FunctionResultContent>(Assert.Single(message.Contents));
        Assert.Equal("inventory", result.CallId);
        Assert.Equal(expected, result.Result);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_ReasoningItem_ReturnsNull()
    {
        var reasoning = ReadOutputItem("""{"type":"reasoning","id":"reason_001","summary":[]}""");

        var messages = InputConverter.ConvertOutputItemsToMessages([reasoning]);

        Assert.Empty(messages);
    }

    // ── Image Content Tests (B-03 through B-06) ──

    [Fact]
    public void ConvertInputToMessages_ImageContentWithHttpUrl_ReturnsUriContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_image", image_url = "https://example.com/img.png" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Contains(messages[0].Contents, c => c is UriContent);
    }

    [Fact]
    public void ConvertInputToMessages_ImageContentWithDataUri_ReturnsDataContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_image", image_url = "data:image/png;base64,iVBORw0KGgo=" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Contains(messages[0].Contents, c => c is DataContent);
    }

    [Fact]
    public void ConvertInputToMessages_ImageContentWithFileId_ReturnsHostedFileContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_image", file_id = "file_abc123" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Contains(messages[0].Contents, c => c is HostedFileContent);
    }

    [Fact]
    public void ConvertInputToMessages_ImageContentNoUrlOrFileId_ProducesNoContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_image" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Single(messages[0].Contents);
    }

    // ── File Content Tests (B-07 through B-11) ──

    [Fact]
    public void ConvertInputToMessages_FileContentWithUrl_ReturnsUriContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_file", file_url = "https://example.com/doc.pdf" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Contains(messages[0].Contents, c => c is UriContent);
    }

    [Fact]
    public void ConvertInputToMessages_FileContentWithInlineData_ReturnsDataContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_file", file_data = "data:application/pdf;base64,iVBORw0KGgo=" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Contains(messages[0].Contents, c => c is DataContent);
    }

    [Fact]
    public void ConvertInputToMessages_FileContentWithFileId_ReturnsHostedFileContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_file", file_id = "file_xyz789" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Contains(messages[0].Contents, c => c is HostedFileContent);
    }

    [Fact]
    public void ConvertInputToMessages_FileContentWithFilenameOnly_ReturnsFallbackText()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_file", filename = "report.pdf" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Contains(messages[0].Contents, c => c is MeaiTextContent tc && tc.Text!.Contains("report.pdf"));
    }

    [Fact]
    public void ConvertInputToMessages_FileContentWithNothing_ProducesNoContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_file" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Single(messages[0].Contents);
    }

    // ── Mixed Content / Edge Cases (B-15 through B-18) ──

    [Fact]
    public void ConvertInputToMessages_MixedContentInSingleMessage_ReturnsAllContentTypes()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new object[]
                {
                    new { type = "input_text", text = "Look at this:" },
                    new { type = "input_image", image_url = "https://example.com/img.png" }
                }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Equal(2, messages[0].Contents.Count);
    }

    [Fact]
    public void ConvertInputToMessages_EmptyMessageContent_ReturnsFallbackTextContent()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = Array.Empty<object>()
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        var textContent = Assert.IsType<MeaiTextContent>(Assert.Single(messages[0].Contents));
        Assert.Equal(string.Empty, textContent.Text);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_OutputMessageRefusal_ReturnsRefusalText()
    {
        var outputMsg = ResponseItem.CreateAssistantMessageItem([ResponseContentPart.CreateRefusalPart("I cannot help with that")]);
        outputMsg.Id = "out_1";

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        Assert.Single(messages);
        Assert.Contains(messages[0].Contents, c => c is MeaiTextContent tc && tc.Text!.Contains("[Refusal:"));
        Assert.Contains(messages[0].Contents, c => c is MeaiTextContent tc && tc.Text!.Contains("I cannot help with that"));
    }

    [Fact]
    public void ConvertInputToMessages_ItemReferenceParam_IsSkipped()
    {
        var input = new object[]
        {
            new { type = "item_reference", id = "ref_001" },
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_text", text = "Hello" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
    }

    // ── Role Mapping Tests (C-01 through C-05) ──

    [Fact]
    public void ConvertInputToMessages_UserRole_ReturnsChatRoleUser()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_1",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_text", text = "Hi" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.Single(messages);
        Assert.Equal(ChatRole.User, messages[0].Role);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_AssistantRole_ReturnsChatRoleAssistant()
    {
        var outputMsg = ResponseItem.CreateAssistantMessageItem("Hi");
        outputMsg.Id = "msg_1";

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        Assert.Single(messages);
        Assert.Equal(ChatRole.Assistant, messages[0].Role);
    }

    // ── History Conversion Edge Cases (D-02 through D-12) ──

    [Fact]
    public void ConvertOutputItemsToMessages_OutputMessageWithRefusal_ReturnsRefusalText()
    {
        var outputMsg = ResponseItem.CreateAssistantMessageItem([ResponseContentPart.CreateRefusalPart("Not allowed")]);
        outputMsg.Id = "out_1";

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        Assert.Single(messages);
        Assert.Equal(ChatRole.Assistant, messages[0].Role);
        Assert.Contains(messages[0].Contents, c => c is MeaiTextContent tc && tc.Text!.Contains("[Refusal:"));
        Assert.Contains(messages[0].Contents, c => c is MeaiTextContent tc && tc.Text!.Contains("Not allowed"));
    }

    [Fact]
    public void ConvertOutputItemsToMessages_OutputMessageWithEmptyContent_ReturnsFallbackText()
    {
        var outputMsg = ResponseItem.CreateAssistantMessageItem(Array.Empty<ResponseContentPart>());
        outputMsg.Id = "out_1";

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        Assert.Single(messages);
        var textContent = Assert.IsType<MeaiTextContent>(Assert.Single(messages[0].Contents));
        Assert.Equal(string.Empty, textContent.Text);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_FunctionToolCallWithMalformedArgs_UsesRawFallback()
    {
        var funcCall = new FunctionCallResponseItem(
            callId: "call_1",
            functionName: "test",
            functionArguments: BinaryData.FromString("not-json{{{"));

        var messages = InputConverter.ConvertOutputItemsToMessages([funcCall]);

        Assert.Single(messages);
        var content = messages[0].Contents.OfType<FunctionCallContent>().FirstOrDefault();
        Assert.NotNull(content);
        Assert.NotNull(content.Arguments);
        Assert.True(content.Arguments.ContainsKey("_raw"));
    }

    [Fact]
    public void ConvertOutputItemsToMessages_UnknownOutputItemType_IsSkipped()
    {
        var messages = InputConverter.ConvertOutputItemsToMessages([]);

        Assert.Empty(messages);
    }

    [Fact]
    public void ConvertToChatOptions_ModelId_NotSetFromRequest()
    {
        var request = new CreateResponseOptions { Model = "my-model" };

        var options = InputConverter.ConvertToChatOptions(request);

        // Model from the request is intentionally NOT propagated — the hosted agent uses its own model.
        Assert.Null(options.ModelId);
    }

    // === Tool-approval (HITL) wire-format coverage ===

    [Fact]
    public void ConvertItemsToMessages_McpApprovalRequest_ProducesToolApprovalRequest()
    {
        // Arrange
        const string AfRequestId = "ficc_call_weather";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_weather",
            "get_weather",
            "{\"city\":\"Seattle\"}");
        var item = new McpToolCallApprovalRequestItem(
            id: wireId,
            serverLabel: "agent_framework",
            toolName: "get_weather",
            toolArguments: BinaryData.FromString("{\"city\":\"Seattle\"}"));

        // Act
        var messages = InputConverter.ConvertItemsToMessages([item], stateBag);

        // Assert
        var content = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(messages[0].Contents));
        Assert.Equal(AfRequestId, content.RequestId);
        var fc = Assert.IsType<FunctionCallContent>(content.ToolCall);
        Assert.Equal("call_weather", fc.CallId);
        Assert.Equal("get_weather", fc.Name);
        Assert.NotNull(fc.Arguments);
        Assert.Equal("Seattle", fc.Arguments!["city"]?.ToString());
    }

    /// <summary>A decision without a saved request lacks the tool metadata needed to restore the call.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ConvertItemsToMessages_McpApprovalResponse_ThrowsWhenNoMapping(bool hasSession)
    {
        // Arrange
        var wireId = "mcpr_" + new string('a', 50);
        var item = new McpToolCallApprovalResponseItem(approvalRequestId: wireId, approved: true);
        var stateBag = hasSession ? new AgentSessionStateBag() : null;

        // Act
        var ex = Assert.Throws<InvalidOperationException>(() => InputConverter.ConvertItemsToMessages([item], stateBag));

        // Assert
        Assert.Contains(wireId, ex.Message);
        Assert.Null(ToolApprovalIdMap.ResolveEntry(stateBag, wireId));
    }

    [Fact]
    public void ConvertItemsToMessages_McpApprovalResponse_ResolvesAfRequestIdFromStateBag()
    {
        const string AfRequestId = "ficc_call_xyz";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_xyz",
            "issue_refund",
            "{\"order_id\":123}");

        var item = new McpToolCallApprovalResponseItem(approvalRequestId: wireId, approved: false);

        var messages = InputConverter.ConvertItemsToMessages([item], stateBag);

        var content = Assert.IsType<ToolApprovalResponseContent>(Assert.Single(messages[0].Contents));
        Assert.Equal(AfRequestId, content.RequestId);
        Assert.False(content.Approved);

        // Verify the original FunctionCallContent is reconstructed losslessly:
        // - CallId matches the model-issued id (without FICC's "ficc_" prefix), so the
        //   resulting function_call_output pairs with Azure's stored function_call.
        // - Name matches the original tool, so FICC can invoke the right function on resume.
        // - Arguments are preserved.
        var fcc = Assert.IsType<FunctionCallContent>(content.ToolCall);
        Assert.Equal("call_xyz", fcc.CallId);
        Assert.Equal("issue_refund", fcc.Name);
        Assert.NotNull(fcc.Arguments);
        Assert.Equal(123, ((JsonElement)fcc.Arguments!["order_id"]!).GetInt32());
        Assert.False(ToolApprovalIdMap.ResolveEntry(stateBag, wireId)!.Approved);
    }

    [Theory]
    [InlineData(true, true)]
    [InlineData(false, false)]
    [InlineData(false, true)]
    public void ConvertItemsToMessages_McpApprovalResponse_ReplayedDecisionThrows(
        bool firstDecision,
        bool replayedDecision)
    {
        // Arrange
        const string AfRequestId = "ficc_call_replay";
        string wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_replay",
            "delete_resource",
            "{\"target\":\"db\"}",
            "agent-tools",
            "delete_resource");
        _ = InputConverter.ConvertItemsToMessages(
            [new McpToolCallApprovalResponseItem(approvalRequestId: wireId, approved: firstDecision)],
            stateBag);

        // Act
        var exception = Assert.Throws<InvalidOperationException>(() =>
            InputConverter.ConvertItemsToMessages(
                [new McpToolCallApprovalResponseItem(approvalRequestId: wireId, approved: replayedDecision)],
                stateBag));

        // Assert
        Assert.Contains("already been decided", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_McpApprovalRequest_ProducesToolApprovalRequest()
    {
        // Arrange
        const string AfRequestId = "ficc_call_delete";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_delete",
            "delete_file",
            "{}");
        var item = new McpToolCallApprovalRequestItem(
            id: wireId,
            serverLabel: "agent_framework",
            toolName: "delete_file",
            toolArguments: BinaryData.FromString("{}"));

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([item], stateBag);

        // Assert
        var content = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(messages[0].Contents));
        Assert.Equal(AfRequestId, content.RequestId);
        var functionCall = Assert.IsType<FunctionCallContent>(content.ToolCall);
        Assert.Equal("call_delete", functionCall.CallId);
        Assert.Equal("delete_file", functionCall.Name);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_McpApprovalRequest_CustomPublicName_RestoresLocalFunctionName()
    {
        // Arrange
        const string AfRequestId = "ficc_call_local_search";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_local_search",
            "local_search",
            """{"query":"weather"}""",
            "local-mcp",
            "remote_search");
        var item = new McpToolCallApprovalRequestItem(
            id: wireId,
            serverLabel: "local-mcp",
            toolName: "remote_search",
            toolArguments: BinaryData.FromString("""{"query":"weather"}"""));

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([item], stateBag);

        // Assert
        var approval = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(messages[0].Contents));
        var functionCall = Assert.IsType<FunctionCallContent>(approval.ToolCall);
        Assert.Equal("local_search", functionCall.Name);
        Assert.Equal("call_local_search", functionCall.CallId);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_McpApprovalRequest_ResolvesAfRequestFromStateBag()
    {
        const string AfRequestId = "ficc_call_history";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_history",
            "delete_file",
            "{\"path\":\"/tmp/x\"}");

        var item = new McpToolCallApprovalRequestItem(
            id: wireId,
            serverLabel: "agent_framework",
            toolName: "delete_file",
            toolArguments: BinaryData.FromString("{\"path\":\"/tmp/x\"}"));

        var messages = InputConverter.ConvertOutputItemsToMessages([item], stateBag);

        var content = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(messages[0].Contents));
        Assert.Equal(AfRequestId, content.RequestId);

        var fcc = Assert.IsType<FunctionCallContent>(content.ToolCall);
        Assert.Equal("call_history", fcc.CallId);
        Assert.Equal("delete_file", fcc.Name);
        Assert.NotNull(fcc.Arguments);
        Assert.Equal("/tmp/x", ((JsonElement)fcc.Arguments!["path"]!).GetString());
    }

    [Fact]
    public void ConvertOutputItemsToMessages_McpApprovalRequest_ThrowsWhenMappedMetadataDisagrees()
    {
        const string AfRequestId = "ficc_reused_call";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "reused_call",
            "new_tool",
            "{\"value\":2}");

        var replayedItem = new McpToolCallApprovalRequestItem(
            id: wireId,
            serverLabel: "agent_framework",
            toolName: "old_tool",
            toolArguments: BinaryData.FromString("{\"value\":1}"));

        var ex = Assert.Throws<InvalidOperationException>(() => InputConverter.ConvertOutputItemsToMessages([replayedItem], stateBag));
        Assert.Contains(wireId, ex.Message);
        Assert.Contains("does not match", ex.Message);
    }

    [Fact]
    public void ConvertOutputAndInputItems_McpApprovalRoundTrip_UsesSameAfRequestId()
    {
        const string AfRequestId = "ficc_call_roundtrip";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_roundtrip",
            "get_monster",
            "{\"slug\":\"goblin\"}");

        var historyItem = new McpToolCallApprovalRequestItem(
            id: wireId,
            serverLabel: "agent_framework",
            toolName: "get_monster",
            toolArguments: BinaryData.FromString("{\"slug\":\"goblin\"}"));
        var approvalResponse = new McpToolCallApprovalResponseItem(approvalRequestId: wireId, approved: true);

        var historyMessages = InputConverter.ConvertOutputItemsToMessages([historyItem], stateBag);
        var inputMessages = InputConverter.ConvertItemsToMessages([approvalResponse], stateBag);

        var request = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(historyMessages[0].Contents));
        var response = Assert.IsType<ToolApprovalResponseContent>(Assert.Single(inputMessages[0].Contents));
        Assert.Equal(request.RequestId, response.RequestId);
        Assert.Equal(AfRequestId, request.RequestId);

        Assert.Equal("call_roundtrip", Assert.IsType<FunctionCallContent>(request.ToolCall).CallId);
        Assert.Equal("call_roundtrip", Assert.IsType<FunctionCallContent>(response.ToolCall).CallId);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_McpApprovalResponse_ProducesToolApprovalResponse()
    {
        const string AfRequestId = "ficc_call_history";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_history",
            "delete_file",
            "{\"path\":\"/tmp/x\"}");

        var item = new McpToolCallApprovalResponseItem(
            approvalRequestId: wireId,
            approved: true)
        {
            Id = "ar_history_id",
        };

        var messages = InputConverter.ConvertOutputItemsToMessages([item], stateBag);

        var content = Assert.IsType<ToolApprovalResponseContent>(Assert.Single(messages[0].Contents));
        Assert.Equal(AfRequestId, content.RequestId);
        Assert.True(content.Approved);

        var fcc = Assert.IsType<FunctionCallContent>(content.ToolCall);
        Assert.Equal("call_history", fcc.CallId);
        Assert.Equal("delete_file", fcc.Name);
    }

    /// <summary>History for a denied ordinary function contains the decision, not a synthetic MCP result.</summary>
    [Fact]
    public void ConvertOutputItemsToMessages_DeniedFunctionApproval_RestoresOnlyDecision()
    {
        // Arrange
        const string RequestId = "ficc_call_catalog";
        string wireId = ToolApprovalIdMap.ComputeWireId(RequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(stateBag, wireId, RequestId, "call_catalog", "search_catalog", "{}");
        ToolApprovalIdMap.RecordDecision(stateBag, wireId, approved: false);
        var response = new McpToolCallApprovalResponseItem(wireId, approved: false) { Id = "ar_history" };

        // Act
        var message = Assert.Single(InputConverter.ConvertOutputItemsToMessages([response], stateBag));

        // Assert
        Assert.Equal(ChatRole.User, message.Role);
        var decision = Assert.IsType<ToolApprovalResponseContent>(Assert.Single(message.Contents));
        Assert.Equal(RequestId, decision.RequestId);
        Assert.False(decision.Approved);
        var call = Assert.IsType<FunctionCallContent>(decision.ToolCall);
        Assert.Equal("call_catalog", call.CallId);
        Assert.Equal("search_catalog", call.Name);
    }

    /// <summary>Older native MCP approval entries can use their saved name without a separate public alias.</summary>
    [Fact]
    public void ConvertOutputItemsToMessages_NativeApprovalWithoutAlias_RestoresArgumentlessCall()
    {
        // Arrange
        const string RequestId = "mstc_call_catalog_status";
        const string CallId = "call_catalog_status";
        const string ToolName = "catalog_status";
        const string Server = "remote-catalog";
        string wireId = ToolApprovalIdMap.ComputeWireId(RequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(stateBag, wireId, RequestId, CallId, ToolName, string.Empty, Server, isMcpToolCall: true);
        ToolApprovalIdMap.RecordDecision(stateBag, wireId, approved: true);
        ResponseItem[] history =
        [
            new McpToolCallApprovalRequestItem(wireId, Server, ToolName, BinaryData.FromString(string.Empty)),
            new McpToolCallApprovalResponseItem(wireId, approved: true) { Id = "ar_history" },
        ];

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages(history, stateBag);

        // Assert
        Assert.Collection(
            messages,
            message =>
            {
                Assert.Equal(ChatRole.Assistant, message.Role);
                var request = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(message.Contents));
                Assert.Equal(RequestId, request.RequestId);
                AssertCall(request.ToolCall);
            },
            message =>
            {
                Assert.Equal(ChatRole.User, message.Role);
                var response = Assert.IsType<ToolApprovalResponseContent>(Assert.Single(message.Contents));
                Assert.Equal(RequestId, response.RequestId);
                Assert.True(response.Approved);
                AssertCall(response.ToolCall);
            });

        static void AssertCall(ToolCallContent content)
        {
            var call = Assert.IsType<McpServerToolCallContent>(content);
            Assert.Equal(CallId, call.CallId);
            Assert.Equal(Server, call.ServerName);
            Assert.Equal(ToolName, call.Name);
            Assert.Null(call.Arguments);
        }
    }

    /// <summary>A denied tool call restores a rejection in the transcript appropriate to its tool type.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ConvertOutputItemsToMessages_RejectedMcpApproval_RestoresSyntheticResult(bool nativeMcp)
    {
        // Arrange
        const string Rejection = "Tool call invocation was rejected by the approver and must not be retried.";
        const string CallId = "call_rejected";
        const string ToolName = "lookup_book";
        const string Arguments = """{"title":"The Odyssey"}""";
        string afRequestId = nativeMcp ? "mstc_call_rejected" : "ficc_call_rejected";
        string serverLabel = nativeMcp ? "remote-catalog" : "local-catalog";
        var wireId = ToolApprovalIdMap.ComputeWireId(afRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            afRequestId,
            CallId,
            ToolName,
            Arguments,
            serverLabel,
            ToolName,
            isMcpToolCall: nativeMcp);
        ToolApprovalIdMap.RecordDecision(stateBag, wireId, approved: false);
        ResponseItem[] items =
        [
            new McpToolCallApprovalRequestItem(
                id: wireId,
                serverLabel: serverLabel,
                toolName: ToolName,
                toolArguments: BinaryData.FromString(Arguments)),
            new McpToolCallApprovalResponseItem(
                approvalRequestId: wireId,
                approved: false)
            {
                Id = "ar_rejected",
            },
        ];

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages(items, stateBag);

        // Assert
        var output = Assert.Single(messages, message => message.Role == ChatRole.Tool);
        if (nativeMcp)
        {
            var result = Assert.IsType<McpServerToolResultContent>(Assert.Single(output.Contents));
            Assert.Equal(CallId, result.CallId);
            Assert.NotNull(result.Outputs);
            Assert.Equal(Rejection, Assert.IsType<ErrorContent>(Assert.Single(result.Outputs)).Message);
        }
        else
        {
            var result = Assert.IsType<FunctionResultContent>(Assert.Single(output.Contents));
            Assert.Equal(CallId, result.CallId);
            Assert.Equal(Rejection, result.Result);
        }
    }

    [Fact]
    public void ConvertItemsToMessages_McpApprovalRequest_MalformedArguments_PreservesRaw()
    {
        // Arrange
        const string AfRequestId = "ficc_call_noisy";
        const string Arguments = "not valid json";
        var wireId = ToolApprovalIdMap.ComputeWireId(AfRequestId);
        var stateBag = new AgentSessionStateBag();
        ToolApprovalIdMap.Record(
            stateBag,
            wireId,
            AfRequestId,
            "call_noisy",
            "noisy",
            Arguments);
        var item = new McpToolCallApprovalRequestItem(
            id: wireId,
            serverLabel: "agent_framework",
            toolName: "noisy",
            toolArguments: BinaryData.FromString(Arguments));

        // Act
        var messages = InputConverter.ConvertItemsToMessages([item], stateBag);

        // Assert
        var content = Assert.IsType<ToolApprovalRequestContent>(Assert.Single(messages[0].Contents));
        Assert.Equal(AfRequestId, content.RequestId);
        var fc = Assert.IsType<FunctionCallContent>(content.ToolCall);
        Assert.Equal("call_noisy", fc.CallId);
        Assert.NotNull(fc.Arguments);
        Assert.Equal(Arguments, fc.Arguments!["_raw"]?.ToString());
    }

    [Fact]
    public void ToolApprovalIdMap_Record_EmptyCallId_IsNoOp()
    {
        var stateBag = new AgentSessionStateBag();
        var wireId = "mcpr_" + new string('d', 50);

        ToolApprovalIdMap.Record(stateBag, wireId, "ficc_x", callId: string.Empty, name: "tool", argumentsJson: "{}");

        Assert.Null(ToolApprovalIdMap.ResolveEntry(stateBag, wireId));
    }

    [Fact]
    public void ToolApprovalIdMap_Record_EmptyName_IsNoOp()
    {
        var stateBag = new AgentSessionStateBag();
        var wireId = "mcpr_" + new string('e', 50);

        ToolApprovalIdMap.Record(stateBag, wireId, "ficc_x", callId: "call_xyz", name: string.Empty, argumentsJson: "{}");

        Assert.Null(ToolApprovalIdMap.ResolveEntry(stateBag, wireId));
    }

    // ── input_file data-URI decoding (TryDecodeTextDataUri) ──

    [Fact]
    public void ConvertInputToMessages_FileContentWithTextDataUri_DecodesToTextContent()
    {
        var encoded = Convert.ToBase64String(System.Text.Encoding.UTF8.GetBytes("hello world"));
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_text_uri",
                status = "completed",
                role = "user",
                content = new[] { new { type = "input_file", file_data = $"data:text/plain;base64,{encoded}" } }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        var text = Assert.IsType<MeaiTextContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("hello world", text.Text);
    }

    [Fact]
    public void ConvertInputToMessages_FileContentWithTextDataUriAndFilename_PrefixesFilenameInDecodedText()
    {
        var encoded = Convert.ToBase64String(System.Text.Encoding.UTF8.GetBytes("body"));
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_text_uri_name",
                status = "completed",
                role = "user",
                content = new[]
                {
                    new
                    {
                        type = "input_file",
                        filename = "notes.txt",
                        file_data = $"data:text/plain;base64,{encoded}"
                    }
                }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        var text = Assert.IsType<MeaiTextContent>(Assert.Single(messages[0].Contents));
        Assert.StartsWith("[File: notes.txt]", text.Text, StringComparison.Ordinal);
        Assert.Contains("body", text.Text, StringComparison.Ordinal);
    }

    [Fact]
    public void ConvertInputToMessages_FileContentWithNonTextDataUri_RemainsDataContent()
    {
        // image/png data URIs must NOT be decoded as text — only text/* is decoded inline.
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_image_uri",
                status = "completed",
                role = "user",
                content = new[]
                {
                    new { type = "input_file", file_data = "data:image/png;base64,iVBORw0KGgo=" }
                }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        Assert.IsType<DataContent>(Assert.Single(messages[0].Contents));
    }

    /// <summary>An inline text attachment with invalid UTF-8 bytes falls back to DataContent.</summary>
    [Fact]
    public void ConvertItemsToMessages_InvalidUtf8TextFileBytes_FallsBackToDataContent()
    {
        // Arrange
        var attachment = ResponseContentPart.CreateInputFilePart(
            BinaryData.FromBytes([0xFF, 0xFE, 0x80]),
            "text/plain",
            "bad-utf8.txt");
        var message = ResponseItem.CreateUserMessageItem([attachment]);

        // Act
        var messages = InputConverter.ConvertItemsToMessages([message]);

        // Assert
        var data = Assert.IsType<DataContent>(Assert.Single(messages[0].Contents));
        Assert.Equal([0xFF, 0xFE, 0x80], data.Data.ToArray());
        Assert.NotNull(data.AdditionalProperties);
        Assert.Equal("bad-utf8.txt", data.AdditionalProperties["filename"]);
    }

    [Fact]
    public void ConvertInputToMessages_FileContentWithFileUrlAndFilename_PropagatesFilename()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_url_name",
                status = "completed",
                role = "user",
                content = new[]
                {
                    new
                    {
                        type = "input_file",
                        file_url = "https://example.com/doc.pdf",
                        filename = "doc.pdf"
                    }
                }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        var uri = Assert.IsType<UriContent>(Assert.Single(messages[0].Contents));
        Assert.NotNull(uri.AdditionalProperties);
        Assert.Equal("doc.pdf", uri.AdditionalProperties!["filename"]);
    }

    [Fact]
    public void ConvertInputToMessages_FileContentWithFileIdAndFilename_PropagatesFilename()
    {
        var input = new[]
        {
            new
            {
                type = "message",
                id = "msg_id_name",
                status = "completed",
                role = "user",
                content = new[]
                {
                    new
                    {
                        type = "input_file",
                        file_id = "file_abc123",
                        filename = "doc.pdf"
                    }
                }
            }
        };

        var request = CreateRequestWithInput(input);

        var messages = InputConverter.ConvertInputToMessages(request);

        var hosted = Assert.IsType<HostedFileContent>(Assert.Single(messages[0].Contents));
        Assert.NotNull(hosted.AdditionalProperties);
        Assert.Equal("doc.pdf", hosted.AdditionalProperties!["filename"]);
    }

    // ── C2: Legacy/extended wire content parts passing through MessageResponseItem ──

    [Fact]
    public void ConvertItemsToMessages_SdkTextContent_ProducesTextContent()
    {
        var msg = ReadOutputItem("""{"type":"message","role":"user","content":[{"type":"text","text":"plain text"}]}""");

        var messages = InputConverter.ConvertItemsToMessages([msg]);

        var text = Assert.IsType<MeaiTextContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("plain text", text.Text);
    }

    [Fact]
    public void ConvertItemsToMessages_SummaryTextContent_ProducesTextContent()
    {
        var msg = ReadOutputItem("""{"type":"message","role":"assistant","content":[{"type":"summary_text","text":"a summary"}]}""");

        var messages = InputConverter.ConvertItemsToMessages([msg]);

        var text = Assert.IsType<MeaiTextContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("a summary", text.Text);
    }

    [Fact]
    public void ConvertItemsToMessages_ReasoningTextContent_ProducesTextReasoningContent()
    {
        var msg = ReadOutputItem("""{"type":"message","role":"assistant","content":[{"type":"reasoning_text","text":"internal reasoning"}]}""");

        var messages = InputConverter.ConvertItemsToMessages([msg]);

        var reasoning = Assert.IsType<TextReasoningContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("internal reasoning", reasoning.Text);
    }

    [Fact]
    public void ConvertItemsToMessages_ComputerScreenshotContent_HttpUrl_ProducesUriContent()
    {
        var msg = ReadOutputItem("""{"type":"message","role":"user","content":[{"type":"computer_screenshot","image_url":"https://example.com/screen.png"}]}""");

        var messages = InputConverter.ConvertItemsToMessages([msg]);

        var uri = Assert.IsType<UriContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("https://example.com/screen.png", uri.Uri.ToString());
    }

    [Fact]
    public void ConvertItemsToMessages_ComputerScreenshotContent_DataUri_ProducesDataContent()
    {
        var msg = ReadOutputItem("""{"type":"message","role":"user","content":[{"type":"computer_screenshot","image_url":"data:image/png;base64,iVBORw0KGgo="}]}""");

        var messages = InputConverter.ConvertItemsToMessages([msg]);

        var data = Assert.IsType<DataContent>(Assert.Single(messages[0].Contents));
        Assert.StartsWith("data:image", data.Uri);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_SummaryTextContent_ProducesTextContent()
    {
        var outputMsg = ReadOutputItem("""{"type":"message","id":"out_summary","role":"assistant","status":"completed","content":[{"type":"summary_text","text":"output summary"}]}""");

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        var text = Assert.IsType<MeaiTextContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("output summary", text.Text);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_ReasoningTextContent_ProducesTextReasoningContent()
    {
        var outputMsg = ReadOutputItem("""{"type":"message","id":"out_reasoning","role":"assistant","status":"completed","content":[{"type":"reasoning_text","text":"output reasoning"}]}""");

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        var reasoning = Assert.IsType<TextReasoningContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("output reasoning", reasoning.Text);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_ComputerScreenshotContent_ProducesUriContent()
    {
        var outputMsg = ReadOutputItem("""{"type":"message","id":"out_screenshot","role":"assistant","status":"completed","content":[{"type":"computer_screenshot","image_url":"https://example.com/output-screen.png"}]}""");

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        var uri = Assert.IsType<UriContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("https://example.com/output-screen.png", uri.Uri.ToString());
    }

    [Fact]
    public void ConvertOutputItemsToMessages_SdkTextContent_ProducesTextContent()
    {
        var outputMsg = ReadOutputItem("""{"type":"message","id":"out_text","role":"assistant","status":"completed","content":[{"type":"text","text":"sdk text"}]}""");

        var messages = InputConverter.ConvertOutputItemsToMessages([outputMsg]);

        var text = Assert.IsType<MeaiTextContent>(Assert.Single(messages[0].Contents));
        Assert.Equal("sdk text", text.Text);
    }

    [Fact]
    public void ConvertInputToMessages_OversizedTextDataUri_FallsBackToDataContent()
    {
        // The decoder must reject oversized inline text payloads so a malicious or
        // misconfigured client cannot trigger an unbounded UTF-8 string allocation.
        const int OverLimit = (12 * 1024 * 1024) + 4;
        var bytes = new byte[OverLimit];
        Array.Fill(bytes, (byte)'A');
        var request = new CreateResponseOptions();
        request.InputItems.Add(ResponseItem.CreateUserMessageItem(
            [ResponseContentPart.CreateInputFilePart(BinaryData.FromBytes(bytes), "text/plain", "huge.txt")]));

        var messages = InputConverter.ConvertInputToMessages(request);

        // Should NOT have decoded into a TextContent (which would have allocated).
        Assert.DoesNotContain(messages[0].Contents, c => c is MeaiTextContent t && t.Text.Length > 1024);
        // Should have fallen back to DataContent (carrying the original opaque blob).
        Assert.Contains(messages[0].Contents, c => c is DataContent);
    }

    // --- Computer tool items (GA batched actions and preview single action) ---

    // Shape the service returns for the GA tool: an ordered actions batch, and neither "action" nor "pending_safety_checks".
    private const string GaComputerCallJson =
        "{\"type\":\"computer_call\",\"id\":\"cu_input_1\",\"call_id\":\"call_cu_1\"," +
        "\"actions\":[{\"type\":\"click\",\"button\":\"left\",\"x\":10,\"y\":20},{\"type\":\"type\",\"text\":\"penguin\"}]," +
        "\"status\":\"completed\"}";

    private const string ComputerCallOutputJson =
        "{\"type\":\"computer_call_output\",\"call_id\":\"call_cu_1\"," +
        "\"output\":{\"type\":\"computer_screenshot\",\"image_url\":\"data:image/png;base64,iVBORw0KGgo=\",\"detail\":\"original\"}}";

    [Fact]
    public void ConvertInputToMessages_GaComputerCall_ProducesAssistantToolCallCarryingOpenAIItem()
    {
        // Arrange
        var request = CreateRequestWithRawInputJson("[" + GaComputerCallJson + "]");

        // Act
        var messages = InputConverter.ConvertInputToMessages(request);

        // Assert
        var message = Assert.Single(messages);
        Assert.Equal(ChatRole.Assistant, message.Role);
        var toolCall = Assert.Single(message.Contents);
        Assert.Equal(typeof(ToolCallContent), toolCall.GetType());
        Assert.Equal("call_cu_1", ((ToolCallContent)toolCall).CallId);

        var item = Assert.IsAssignableFrom<ComputerCallResponseItem>(toolCall.RawRepresentation);
        Assert.Equal("cu_input_1", item.Id);
        Assert.Equal("call_cu_1", item.CallId);

        using var json = JsonDocument.Parse(ModelReaderWriter.Write(item, ModelReaderWriterOptions.Json).ToString());
        var actions = json.RootElement.GetProperty("actions").EnumerateArray().ToList();
        Assert.Equal(2, actions.Count);
        Assert.Equal("click", actions[0].GetProperty("type").GetString());
        Assert.Equal("penguin", actions[1].GetProperty("text").GetString());
    }

    [Fact]
    public void ConvertInputToMessages_ComputerCallOutput_ProducesToolResultCarryingOpenAIItem()
    {
        // Arrange
        var request = CreateRequestWithRawInputJson("[" + ComputerCallOutputJson + "]");

        // Act
        var messages = InputConverter.ConvertInputToMessages(request);

        // Assert
        var message = Assert.Single(messages);
        Assert.Equal(ChatRole.Tool, message.Role);
        var toolResult = Assert.Single(message.Contents);
        Assert.Equal(typeof(ToolResultContent), toolResult.GetType());
        Assert.Equal("call_cu_1", ((ToolResultContent)toolResult).CallId);

        var item = Assert.IsType<ComputerCallOutputResponseItem>(toolResult.RawRepresentation);
        Assert.Equal("call_cu_1", item.CallId);

        using var json = JsonDocument.Parse(ModelReaderWriter.Write(item, ModelReaderWriterOptions.Json).ToString());
        var screenshot = json.RootElement.GetProperty("output");
        Assert.Equal("computer_screenshot", screenshot.GetProperty("type").GetString());
        Assert.Equal("data:image/png;base64,iVBORw0KGgo=", screenshot.GetProperty("image_url").GetString());

        // "detail" is not typed by either SDK yet; it must still survive as additional data.
        Assert.Equal("original", screenshot.GetProperty("detail").GetString());
    }

    [Fact]
    public void ConvertInputToMessages_PreviewComputerCall_KeepsSingleAction()
    {
        // Arrange
        var request = CreateRequestWithRawInputJson(
            "[{\"type\":\"computer_call\",\"id\":\"cu_preview_1\",\"call_id\":\"call_preview_1\"," +
            "\"action\":{\"type\":\"click\",\"button\":\"left\",\"x\":10,\"y\":20}," +
            "\"pending_safety_checks\":[],\"status\":\"completed\"}]");

        // Act
        var messages = InputConverter.ConvertInputToMessages(request);

        // Assert
        var toolCall = Assert.Single(Assert.Single(messages).Contents);
        var item = Assert.IsAssignableFrom<ComputerCallResponseItem>(toolCall.RawRepresentation);
        Assert.Equal("call_preview_1", item.CallId);
        Assert.Equal(ComputerCallActionKind.Click, item.Action.Kind);

        // A preview call is resent with its single action, not rewritten to the GA shape.
        string json = ModelReaderWriter.Write(item, ModelReaderWriterOptions.Json).ToString();
        Assert.Contains("\"action\":{\"type\":\"click\"", json);
        Assert.DoesNotContain("\"actions\"", json);
    }

    /// <summary>A preview computer call in persisted history preserves both its action and pending checks.</summary>
    [Fact]
    public void ConvertOutputItemsToMessages_PreviewComputerCall_PreservesPendingSafetyChecks()
    {
        // Arrange
        var history = ReadOutputItem("""
            {
                "type":"computer_call","id":"cu_preview_1","call_id":"call_preview_1","status":"completed",
                "action":{"type":"click","button":"left","x":10,"y":20},
                "pending_safety_checks":[{"id":"check_1","code":"confirmation","message":"Confirm the next step."}]
            }
            """);

        // Act
        var message = Assert.Single(InputConverter.ConvertOutputItemsToMessages([history]));

        // Assert
        Assert.Equal(ChatRole.Assistant, message.Role);
        var toolCall = Assert.IsType<ToolCallContent>(Assert.Single(message.Contents));
        Assert.Equal("call_preview_1", toolCall.CallId);
        var item = Assert.IsAssignableFrom<ComputerCallResponseItem>(toolCall.RawRepresentation);
        Assert.Equal(ComputerCallActionKind.Click, item.Action.Kind);
        using var wire = JsonDocument.Parse(ModelReaderWriter.Write(item, ModelReaderWriterOptions.Json).ToString());
        var check = Assert.Single(wire.RootElement.GetProperty("pending_safety_checks").EnumerateArray());
        Assert.Equal("check_1", check.GetProperty("id").GetString());
        Assert.Equal("Confirm the next step.", check.GetProperty("message").GetString());
    }

    [Fact]
    public void ConvertOutputItemsToMessages_HistoryComputerCall_DropsAgentServerEnvelopeFields()
    {
        // Arrange: AgentServer adds response_id and agent_reference to stored output items. They are not part of the
        // model's item schema, and the model API rejects unknown input parameters.
        var history = ReadOutputItem(
            GaComputerCallJson.Replace(
                "\"status\":\"completed\"",
                "\"status\":\"completed\",\"response_id\":\"resp_previous\",\"agent_reference\":{\"type\":\"agent_reference\",\"name\":\"computer-agent\"}"));
        Assert.IsType<ComputerCallResponseItem>(history);

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([history]);

        // Assert
        var message = Assert.Single(messages);
        Assert.Equal(ChatRole.Assistant, message.Role);
        var item = Assert.IsAssignableFrom<ComputerCallResponseItem>(Assert.Single(message.Contents).RawRepresentation);
        Assert.Equal("cu_input_1", item.Id);

        string json = ModelReaderWriter.Write(item, ModelReaderWriterOptions.Json).ToString();
        Assert.DoesNotContain("response_id", json);
        Assert.DoesNotContain("agent_reference", json);
        Assert.Contains("\"actions\":[{\"type\":\"click\"", json);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_HistoryComputerCallOutput_ProducesToolResultWithoutEnvelopeFields()
    {
        // Arrange
        var history = ReadOutputItem(
            ComputerCallOutputJson.Replace(
                "\"type\":\"computer_call_output\",",
                "\"type\":\"computer_call_output\",\"id\":\"cuo_history_1\",\"response_id\":\"resp_previous\","));
        Assert.IsType<ComputerCallOutputResponseItem>(history);

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([history]);

        // Assert
        var message = Assert.Single(messages);
        Assert.Equal(ChatRole.Tool, message.Role);
        var toolResult = Assert.Single(message.Contents);
        Assert.Equal("call_cu_1", Assert.IsType<ToolResultContent>(toolResult).CallId);
        var item = Assert.IsType<ComputerCallOutputResponseItem>(toolResult.RawRepresentation);

        string json = ModelReaderWriter.Write(item, ModelReaderWriterOptions.Json).ToString();
        Assert.DoesNotContain("response_id", json);
        Assert.Contains("\"detail\":\"original\"", json);
    }

    [Fact]
    public void ConvertOutputItemsToMessages_GaComputerCall_ReplaysWithoutNullAction()
    {
        // Arrange
        var history = ReadOutputItem(GaComputerCallJson);

        // Act
        var messages = InputConverter.ConvertOutputItemsToMessages([history]);

        // Assert: OpenAI .NET 2.13.0 models only the preview item and would write "action": null next to "actions",
        // which the Responses API rejects ("Computer call input must include exactly one of `action` or `actions`.").
        // The resent item keeps the typed surface of the SDK item but writes the GA shape.
        var item = Assert.IsAssignableFrom<ComputerCallResponseItem>(Assert.Single(Assert.Single(messages).Contents).RawRepresentation);
        Assert.Equal("cu_input_1", item.Id);
        Assert.Equal("call_cu_1", item.CallId);
        Assert.Equal(ComputerCallStatus.Completed, item.Status);
        Assert.Null(item.Action);

        string json = ModelReaderWriter.Write(item, ModelReaderWriterOptions.Json).ToString();
        Assert.DoesNotContain("\"action\"", json);
        Assert.Contains("\"actions\":[{\"type\":\"click\"", json);
    }

    private static CreateResponseOptions CreateRequestWithInput(object input) =>
        ModelReaderWriter.Read<CreateResponseOptions>(
            BinaryData.FromObjectAsJson(new { input }),
            ModelReaderWriterOptions.Json,
            OpenAIContext.Default)!;

    private static CreateResponseOptions CreateRequestWithRawInputJson(string inputJson) =>
        ModelReaderWriter.Read<CreateResponseOptions>(
            BinaryData.FromString($$"""{"input":{{inputJson}}}"""),
            ModelReaderWriterOptions.Json,
            OpenAIContext.Default)!;

    private static McpToolCallItem NewMcpCall(
        string id,
        string serverLabel,
        string toolName,
        string arguments,
        string output,
        McpToolCallStatus status,
        BinaryData? error = null)
    {
        var item = new McpToolCallItem(serverLabel, toolName, BinaryData.FromString(arguments))
        {
            Id = id,
            ToolOutput = output,
            Error = error,
        };
        item.Status = status;
        return item;
    }

    private static ResponseItem ReadOutputItem(string json) =>
        ModelReaderWriter.Read<ResponseItem>(BinaryData.FromString(json), ModelReaderWriterOptions.Json, OpenAIContext.Default)!;
}
